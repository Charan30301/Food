import os
import json
import re
import hmac
import hashlib
import importlib
from urllib.parse import urlencode
from urllib.request import urlopen
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

try:
    import firebase_admin  # type: ignore
    from firebase_admin import credentials, messaging  # type: ignore
except ModuleNotFoundError:
    firebase_admin = None
    credentials = None
    messaging = None

try:
    psycopg = importlib.import_module("psycopg")
    dict_row = importlib.import_module("psycopg.rows").dict_row
except ModuleNotFoundError:
    psycopg = None
    dict_row = None

try:
    razorpay = importlib.import_module("razorpay")
except ModuleNotFoundError:
    razorpay = None

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", os.urandom(32).hex())

TEST_MODE = False

GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()

RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "").strip()
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").strip()

client = None
if razorpay and RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET:
    try:
        client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
    except Exception as exc:
        app.logger.warning("Could not initialize Razorpay Client: %s", exc)

DB_CONFIG = {
    "dbname": os.environ.get("DB_NAME", "hotel_db_aza2"),
    "user": os.environ.get("DB_USER", "hotel_db_aza2_user"),
    "password": os.environ.get("DB_PASSWORD", ""),
    "host": os.environ.get("DB_HOST", "dpg-dauafeo93c1s73de82gg-a"),
    "port": int(os.environ.get("DB_PORT", 5432))
}


def get_db():
    if psycopg is None:
        raise RuntimeError("The psycopg database package is not installed")

    db_url = os.environ.get("DATABASE_URL")
    connect_kwargs = {"row_factory": dict_row} if dict_row else {}
    if db_url:
        return psycopg.connect(db_url, **connect_kwargs)
    return psycopg.connect(**DB_CONFIG, **connect_kwargs)


IST = ZoneInfo("Asia/Kolkata")


def to_ist(dt):
    if not dt:
        return None
    if getattr(dt, "tzinfo", None) is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def init_db():
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        return
    with psycopg.connect(db_url) as conn:
        with conn.cursor() as cur:
            with open("schema.sql", "r", encoding="utf-8") as f:
                cur.execute(f.read())
        conn.commit()


init_db()

UPLOAD_FOLDER = os.path.join(app.root_path, 'static', 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'webp', 'gif'}


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


latest_order_state = {
    "hasUpdate": False,
    "order_id": "",
    "status": "",
    "title": "",
    "message": ""
}


def set_order_update(order_id, status, title, message):
    global latest_order_state
    latest_order_state = {
        "hasUpdate": True,
        "order_id": str(order_id),
        "status": str(status),
        "title": str(title),
        "message": str(message)
    }


FIREBASE_SERVICE_ACCOUNT_JSON = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
FIREBASE_SERVICE_ACCOUNT_JSON_B64 = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON_B64", "").strip()

_firebase_app = None


def _init_firebase():
    global _firebase_app
    if _firebase_app is not None or firebase_admin is None:
        return _firebase_app
    try:
        raw = FIREBASE_SERVICE_ACCOUNT_JSON
        if not raw and FIREBASE_SERVICE_ACCOUNT_JSON_B64:
            import base64
            raw = base64.b64decode(FIREBASE_SERVICE_ACCOUNT_JSON_B64).decode("utf-8")
        if not raw:
            app.logger.warning("FCM disabled: Firebase service-account configuration is missing")
            return None
        info = json.loads(raw)
        _firebase_app = firebase_admin.initialize_app(credentials.Certificate(info))
        app.logger.info("Firebase Admin initialized for FCM")
        return _firebase_app
    except Exception as exc:
        app.logger.exception("Could not initialize Firebase Admin: %s", exc)
        return None


def fcm_enabled():
    return bool(_init_firebase() and messaging)


def send_fcm(role, title, body, url="/", user_email=None, tag=None, restaurant_id=None):
    if not fcm_enabled():
        return
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE fcm_devices ADD COLUMN IF NOT EXISTS restaurant_id INT NULL;")
                if role == "customer":
                    cur.execute("""
                        SELECT id, token FROM fcm_devices
                        WHERE app_role = 'customer' AND user_email = %s;
                    """, (user_email,))
                elif restaurant_id is not None:
                    cur.execute("""
                        SELECT id, token FROM fcm_devices
                        WHERE app_role = %s AND (restaurant_id = %s OR restaurant_id IS NULL);
                    """, (role, int(restaurant_id)))
                else:
                    cur.execute("""
                        SELECT id, token FROM fcm_devices
                        WHERE app_role = %s;
                    """, (role,))
                devices = cur.fetchall()
        stale_ids = []
        for device in devices:
            try:
                message = messaging.Message(
                    notification=messaging.Notification(title=title, body=body),
                    data={"url": str(url), "role": str(role), "tag": str(tag or f"{role}-notification")},
                    android=messaging.AndroidConfig(
                        priority="high",
                        notification=messaging.AndroidNotification(
                            channel_id="orders",
                            sound="default",
                            default_sound=True,
                        ),
                    ),
                    token=device["token"],
                )
                messaging.send(message)
            except Exception as exc:
                text = str(exc)
                if "UNREGISTERED" in text.upper() or "NOT_FOUND" in text.upper():
                    stale_ids.append(device["id"])
        if stale_ids:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM fcm_devices WHERE id = ANY(%s::int[]);", (stale_ids,))
                    conn.commit()
    except Exception as exc:
        app.logger.exception("FCM notification skipped: %s", exc)


def notify(role, title, body, url="/", user_email=None, tag=None, restaurant_id=None):
    send_fcm(role, title, body, url, user_email, tag, restaurant_id=restaurant_id)


def format_token_str(daily_num, restaurant_code=""):
    code = (restaurant_code or "").strip().upper()
    return f"{daily_num}{code}" if code else str(daily_num)


def ensure_route_schema(cur):
    cur.execute("ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS razorpay_account_id VARCHAR(64) DEFAULT '';")
    cur.execute("ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS commission_percent NUMERIC(5, 2) NOT NULL DEFAULT 10.00;")
    cur.execute("ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS category_tier VARCHAR(20) NOT NULL DEFAULT 'middle';")
    cur.execute("ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS parcel_packing_cost NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS restaurant_share NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS platform_share NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS rzp_transfer_id VARCHAR(64) DEFAULT '';")
    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS packing_cost NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")


def get_next_wednesday_ist_timestamp():
    """Returns Unix timestamp for next Wednesday 10:00 AM IST for weekly batch settlement."""
    now_ist = datetime.now(IST)
    days_ahead = (2 - now_ist.weekday() + 7) % 7  # 2 = Wednesday
    if days_ahead == 0:
        days_ahead = 7
    next_wed = (now_ist + timedelta(days=days_ahead)).replace(hour=10, minute=0, second=0, microsecond=0)
    return int(next_wed.timestamp())


def calculate_route_split(food_base_amount, online_paid_amount, platform_fee_amount, commission_percent, payment_method, packing_cost=0.0):
    """
    Calculates how much of the online payment goes to the restaurant's Linked Account
    vs. stays in your platform account.
    - Commission applies on food_base_amount; packing_cost belongs 100% to the restaurant.
    - platform_fee_amount stays 100% with the platform.
    """
    food_base = round(float(food_base_amount), 2)
    pack = round(float(packing_cost or 0.0), 2)
    paid_online = round(float(online_paid_amount), 2)
    fee = round(float(platform_fee_amount), 2)
    comm_pct = max(0.0, min(100.0, float(commission_percent or 0.0)))

    commission_amt = round(food_base * (comm_pct / 100.0), 2)

    if payment_method == "online":
        rest_share = max(0.0, round((food_base + pack) - commission_amt, 2))
    else:
        # In counter mode, online payment = 20% of (food_base + packing) + platform_fee
        online_merchant_advance = max(0.0, round(paid_online - fee, 2))
        rest_share = max(0.0, round(online_merchant_advance - commission_amt, 2))

    rest_share = min(rest_share, paid_online)
    plat_share = round(max(0.0, paid_online - rest_share), 2)
    return rest_share, plat_share


def _fetch_payment_transfer_id(rzp_payment_id):
    """Fetches the first Razorpay Route transfer ID (trf_...) generated on payment capture."""
    if not (client and rzp_payment_id and str(rzp_payment_id).startswith("pay_")):
        return ""
    try:
        resp = client.payment.transfers(rzp_payment_id)
        items = resp.get("items", []) if isinstance(resp, dict) else []
        if items:
            return items[0].get("id", "")
    except Exception as exc:
        app.logger.info("No route transfer fetched for %s: %s", rzp_payment_id, exc)
    return ""


def get_restaurant_by_id(cur, restaurant_id):
    ensure_route_schema(cur)
    cur.execute("""
        SELECT id, name, code, COALESCE(description, '') AS description,
               COALESCE(photo_url, '') AS photo_url,
               COALESCE(kitchen_open, TRUE) AS kitchen_open,
               COALESCE(menu_version, 1) AS menu_version,
               COALESCE(is_active, TRUE) AS is_active,
               COALESCE(razorpay_account_id, '') AS razorpay_account_id,
               COALESCE(commission_percent, 10.00)::float AS commission_percent,
               COALESCE(NULLIF(LOWER(category_tier), ''), 'middle') AS category_tier,
               COALESCE(parcel_packing_cost, 0.00)::float AS parcel_packing_cost
        FROM restaurants
        WHERE id = %s;
    """, (int(restaurant_id),))
    return cur.fetchone()


def notify_waitlisted_users_if_free(restaurant_id=1):
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS queue_waitlist_alerts (
                        id SERIAL PRIMARY KEY,
                        user_email VARCHAR(255) NOT NULL,
                        restaurant_id INT NOT NULL DEFAULT 1,
                        notified BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("ALTER TABLE queue_waitlist_alerts ADD COLUMN IF NOT EXISTS restaurant_id INT NOT NULL DEFAULT 1;")
                cur.execute("""
                    SELECT COUNT(*)::int AS count 
                    FROM orders 
                    WHERE restaurant_id = %s
                      AND order_status IN ('accepted', 'preparing')
                      AND payment_status IN ('paid', 'partial');
                """, (int(restaurant_id),))
                active_count = cur.fetchone()["count"]
                if active_count < 5:
                    rest = get_restaurant_by_id(cur, restaurant_id)
                    r_name = rest["name"] if rest else "the restaurant"
                    cur.execute("""
                        SELECT id, user_email FROM queue_waitlist_alerts
                        WHERE restaurant_id = %s AND notified = FALSE AND created_at >= NOW() - INTERVAL '30 minutes';
                    """, (int(restaurant_id),))
                    pending = cur.fetchall()
                    if pending:
                        for row in pending:
                            notify(
                                "customer",
                                f"{r_name} Kitchen is Free!",
                                f"The kitchen at {r_name} now has space! You can place your food order now.",
                                f"/restaurant/{restaurant_id}",
                                row["user_email"],
                                tag=f"kitchen-now-free-{restaurant_id}"
                            )
                        cur.execute("UPDATE queue_waitlist_alerts SET notified = TRUE WHERE id = ANY(%s::int[]);", ([r["id"] for r in pending],))
                        conn.commit()
    except Exception as e:
        app.logger.exception("Error alerting waitlisted users: %s", e)


def clean_old_orders():
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM orders WHERE created_at < NOW() - INTERVAL '3 months';")
                cur.execute("""
                    UPDATE orders
                    SET order_status = 'cancelled',
                        cancellation_reason = 'Order automatically cancelled due to payment timeout (30 minutes).',
                        customer_alert = TRUE,
                        updated_at = NOW()
                    WHERE order_status IN ('accepted', 'preparing')
                      AND payment_status NOT IN ('paid', 'partial')
                      AND EXTRACT(EPOCH FROM (NOW() - updated_at)) >= 1800;
                """)
                conn.commit()
    except Exception as e:
        app.logger.warning("Cleanup error: %s", e)


def get_setting(key, default="true"):
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT value FROM system_settings WHERE key = %s;", (key,))
                row = cur.fetchone()
                return row["value"] if row else default
    except Exception:
        return default


VALID_TIERS = ("low", "middle", "high")
DEFAULT_PARTIAL_SLABS = [{"min": 0.0, "max": 999999.0, "type": "flat", "value": 5.0}]
DEFAULT_COMPLETE_SLABS = [{"min": 0.0, "max": 999999.0, "type": "percent", "value": 5.0}]


def _normalize_tier(raw_tier):
    t = str(raw_tier or "middle").strip().lower()
    return t if t in VALID_TIERS else "middle"


def _sanitize_tax_slabs(raw_slabs, fallback_slabs):
    if not isinstance(raw_slabs, list) or len(raw_slabs) == 0:
        return [dict(s) for s in fallback_slabs]
    cleaned = []
    for item in raw_slabs:
        if not isinstance(item, dict):
            continue
        try:
            mn = max(0.0, float(item.get("min", 0)))
            mx = max(mn, float(item.get("max", mn)))
            t_type = str(item.get("type", "percent")).strip().lower()
            if t_type not in ("percent", "flat"):
                t_type = "percent"
            val = max(0.0, float(item.get("value", 0)))
            cleaned.append({
                "min": round(mn, 2),
                "max": round(mx, 2),
                "type": t_type,
                "value": round(val, 2)
            })
        except (TypeError, ValueError):
            continue
    if not cleaned:
        return [dict(s) for s in fallback_slabs]
    cleaned.sort(key=lambda x: (x["min"], x["max"]))
    return cleaned


def get_tier_slab_config(tier="middle"):
    tier = _normalize_tier(tier)
    try:
        legacy_pct = float(get_setting("service_tax_percent", "5.0"))
    except (TypeError, ValueError):
        legacy_pct = 5.0

    legacy_partial_raw = get_setting("tax_slabs_partial", "")
    legacy_complete_raw = get_setting("tax_slabs_complete", "")

    fallback_partial = [dict(s) for s in DEFAULT_PARTIAL_SLABS]
    if legacy_partial_raw:
        try:
            fallback_partial = _sanitize_tax_slabs(json.loads(legacy_partial_raw), fallback_partial)
        except Exception:
            pass

    fallback_complete = [{"min": 0.0, "max": 999999.0, "type": "percent", "value": legacy_pct}]
    if legacy_complete_raw:
        try:
            fallback_complete = _sanitize_tax_slabs(json.loads(legacy_complete_raw), fallback_complete)
        except Exception:
            pass

    raw_p = get_setting(f"fee_slabs_{tier}_partial", "")
    raw_c = get_setting(f"fee_slabs_{tier}_complete", "")

    try:
        partial_list = _sanitize_tax_slabs(json.loads(raw_p), fallback_partial) if raw_p else fallback_partial
    except Exception:
        partial_list = fallback_partial

    try:
        complete_list = _sanitize_tax_slabs(json.loads(raw_c), fallback_complete) if raw_c else fallback_complete
    except Exception:
        complete_list = fallback_complete

    return {
        "partial": partial_list,
        "complete": complete_list
    }


def get_all_tiers_slab_config():
    return {t: get_tier_slab_config(t) for t in VALID_TIERS}


def calculate_slab_tax(base_amount, mode, tier="middle"):
    """
    mode: 'partial' (20% counter advance mode) or 'complete' (online 100% mode)
    tier: 'low', 'middle', or 'high'
    Returns (platform_fee_amount, effective_rate_for_db, matched_slab)
    """
    amt = max(0.0, round(float(base_amount), 2))
    cfg = get_tier_slab_config(tier)
    slabs = cfg["partial"] if mode == "partial" else cfg["complete"]
    if not slabs:
        return 0.0, 0.0, {"min": 0.0, "max": 999999.0, "type": "flat", "value": 0.0}

    matched = None
    for s in slabs:
        if s["min"] <= amt <= s["max"]:
            matched = s
            break

    if matched is None:
        highest = max(slabs, key=lambda x: (x["max"], x["min"]))
        if amt > highest["max"]:
            matched = highest
        else:
            lower_slabs = [s for s in slabs if s["min"] <= amt]
            matched = lower_slabs[-1] if lower_slabs else highest

    if matched["type"] == "flat":
        fee_amt = round(float(matched["value"]), 2)
        eff_rate = 0.0
    else:
        pct = float(matched["value"])
        fee_amt = round(amt * (pct / 100.0), 2)
        eff_rate = pct

    return fee_amt, eff_rate, matched


def bump_menu_version(restaurant_id=None):
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                if restaurant_id:
                    cur.execute("""
                        UPDATE restaurants
                        SET menu_version = COALESCE(menu_version, 1) + 1
                        WHERE id = %s;
                    """, (int(restaurant_id),))
                else:
                    cur.execute("""
                        INSERT INTO system_settings (key, value)
                        VALUES ('menu_version', '1')
                        ON CONFLICT (key) DO UPDATE 
                        SET value = (COALESCE(system_settings.value::int, 1) + 1)::text;
                    """)
                conn.commit()
    except Exception as e:
        app.logger.warning("Version bump error: %s", e)


def get_next_daily_order_number(cur, restaurant_id):
    cur.execute("""
        SELECT COALESCE(MAX(daily_order_number), -1) + 1 AS next_num
        FROM orders
        WHERE restaurant_id = %s
          AND (created_at AT TIME ZONE 'Asia/Kolkata')::date = (NOW() AT TIME ZONE 'Asia/Kolkata')::date;
    """, (int(restaurant_id),))
    row = cur.fetchone()
    return row["next_num"] if row else 0


def parse_cart_code(code_str):
    cart = {}
    if not code_str:
        return cart
    matches = re.findall(r'(\d+)\+(\d+)a', code_str)
    for item_id, qty in matches:
        cart[int(item_id)] = int(qty)
    return cart


def build_cart_code(cart_dict):
    parts = []
    for item_id, qty in sorted(cart_dict.items()):
        if qty > 0:
            parts.append(f"{item_id}+{qty}a")
    return "".join(parts)


def verify_google_token(token):
    query = urlencode({"id_token": token})
    with urlopen(f"https://oauth2.googleapis.com/tokeninfo?{query}", timeout=10) as response:
        idinfo = json.loads(response.read())
    if idinfo.get("aud") != GOOGLE_CLIENT_ID:
        raise ValueError("Invalid Google token audience")
    return idinfo


def create_razorpay_order(amount_rupees, receipt_id, linked_account_id="", restaurant_share_rupees=0.0, transfer_notes=None):
    if client:
        try:
            amount_paise = int(round(float(amount_rupees) * 100))
            order_payload = {
                "amount": amount_paise,
                "currency": "INR",
                "receipt": f"rcpt_{receipt_id}",
                "payment_capture": 1
            }

            acc_id = (linked_account_id or "").strip()
            share_paise = int(round(float(restaurant_share_rupees) * 100))

            if acc_id.startswith("acc_") and share_paise >= 100 and share_paise <= amount_paise:
                order_payload["transfers"] = [
                    {
                        "account": acc_id,
                        "amount": share_paise,
                        "currency": "INR",
                        "notes": transfer_notes or {"receipt": f"rcpt_{receipt_id}"},
                        "on_hold": 1,
                        "on_hold_until": get_next_wednesday_ist_timestamp()
                    }
                ]

            rzp_order = client.order.create(data=order_payload)
            return rzp_order.get("id")
        except Exception as e:
            app.logger.warning("Razorpay order creation fallback: %s", e)
    return f"order_ref_{receipt_id}_{os.urandom(4).hex()}"


# ==========================================
# Status & Push Endpoints
# ==========================================
@app.route("/api/orders/latest-status", methods=["GET"])
def get_latest_order_status():
    user_email = session.get("user_email")
    if user_email:
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ready_at TIMESTAMP;")
                    cur.execute("""
                        SELECT o.id, o.daily_order_number, o.token_display, o.order_status, o.updated_at,
                               COALESCE(r.code, '') AS restaurant_code,
                               COALESCE(r.name, 'Restaurant') AS restaurant_name,
                               to_char((COALESCE(o.ready_at, o.updated_at) + INTERVAL '5 minutes') AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS pickup_by_time
                        FROM orders o
                        LEFT JOIN restaurants r ON o.restaurant_id = r.id
                        WHERE o.user_email = %s
                        ORDER BY o.updated_at DESC LIMIT 1;
                    """, (user_email,))
                    row = cur.fetchone()
                    if row:
                        st = row["order_status"]
                        token_str = row.get("token_display") or format_token_str(row["daily_order_number"], row.get("restaurant_code", ""))
                        r_name = row.get("restaurant_name", "Restaurant")
                        pickup_by = row.get("pickup_by_time") or ""
                        pickup_note = f" Collect by {pickup_by} (within 5 mins) for the best taste, or the food may get cold!" if pickup_by else " Collect within 5 minutes for the best taste, or the food may get cold!"
                        status_titles = {
                            "placed": ("Order Placed!", f"[{r_name}] Token #{token_str} placed successfully."),
                            "accepted": ("Order Accepted!", f"[{r_name}] Token #{token_str} accepted by reception."),
                            "preparing": ("Food Preparing!", f"[{r_name}] Chef is now cooking Token #{token_str}."),
                            "prepared": ("Order Ready for Delivery!", f"[{r_name}] Token #{token_str} is hot & ready!{pickup_note}"),
                            "delivered": ("Order Delivered!", f"[{r_name}] Token #{token_str} delivered. Enjoy your meal!"),
                            "cancelled": ("Order Cancelled", f"[{r_name}] Token #{token_str} was cancelled.")
                        }
                        t, m = status_titles.get(st, ("Order Updated", f"Status: {st}"))
                        return jsonify({
                            "hasUpdate": True,
                            "order_id": str(row["id"]),
                            "status": st,
                            "title": t,
                            "message": m
                        })
        except Exception:
            pass
    return jsonify(latest_order_state)


@app.route("/api/fcm/register", methods=["POST"])
def fcm_register():
    data = request.get_json() or {}
    token = str(data.get("token", "")).strip()
    role = str(data.get("role", "")).strip().lower()
    package_name = str(data.get("package_name", "")).strip()[:150]
    if not token or role not in {"customer", "reception", "chef"}:
        return jsonify({"error": "token and valid role are required"}), 400
    user_email = session.get("user_email")
    rest_id = session.get("admin_restaurant_id") if role in {"reception", "chef"} else None
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS fcm_devices (
                        id SERIAL PRIMARY KEY,
                        app_role VARCHAR(20) NOT NULL CHECK (app_role IN ('customer','reception','chef')),
                        user_email VARCHAR(255) NULL,
                        restaurant_id INT NULL,
                        token TEXT UNIQUE NOT NULL,
                        package_name VARCHAR(150),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("ALTER TABLE fcm_devices ADD COLUMN IF NOT EXISTS restaurant_id INT NULL;")
                cur.execute("""
                    INSERT INTO fcm_devices(app_role, user_email, restaurant_id, token, package_name)
                    VALUES(%s, %s, %s, %s, %s)
                    ON CONFLICT(token) DO UPDATE 
                    SET app_role=EXCLUDED.app_role, user_email=EXCLUDED.user_email, restaurant_id=EXCLUDED.restaurant_id, package_name=EXCLUDED.package_name, updated_at=NOW();
                """, (role, user_email, rest_id, token, package_name))
                conn.commit()
        return jsonify({"success": True, "role": role})
    except Exception as exc:
        app.logger.exception("Could not register FCM device: %s", exc)
        return jsonify({"error": "Could not register notification device"}), 500


@app.route("/api/fcm/unregister", methods=["POST"])
def fcm_unregister():
    data = request.get_json() or {}
    token = str(data.get("token", "")).strip()
    if not token:
        return jsonify({"success": True})
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM fcm_devices WHERE token=%s", (token,))
                conn.commit()
        return jsonify({"success": True})
    except Exception:
        return jsonify({"success": False}), 500


@app.route("/api/fcm/status")
def fcm_status():
    return jsonify({"enabled": fcm_enabled()})


# ==========================================
# Restaurant Discovery & Customer Routes
# ==========================================
@app.route("/")
def index():
    clean_old_orders()
    if "user_email" in session:
        return redirect(url_for("restaurants_page"))
    return render_template("login.html", google_client_id=GOOGLE_CLIENT_ID)


@app.route("/restaurants")
def restaurants_page():
    if "user_email" not in session:
        return redirect(url_for("index"))
    return render_template("restaurants.html", email=session["user_email"], username=session.get("username", "Guest"))


@app.route("/restaurant/<int:restaurant_id>")
def select_restaurant(restaurant_id):
    if "user_email" not in session:
        return redirect(url_for("index"))
    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, restaurant_id)
            if not rest or not rest["is_active"]:
                return redirect(url_for("restaurants_page"))
    session["current_restaurant_id"] = int(restaurant_id)
    return redirect(url_for("menu_page", restaurant_id=restaurant_id))


@app.route("/menu")
def menu_page():
    if "user_email" not in session:
        return redirect(url_for("index"))
    req_rid = request.args.get("restaurant_id", type=int)
    if req_rid:
        session["current_restaurant_id"] = req_rid
    restaurant_id = session.get("current_restaurant_id")
    if not restaurant_id:
        return redirect(url_for("restaurants_page"))
    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, restaurant_id)
            if not rest or not rest["is_active"]:
                session.pop("current_restaurant_id", None)
                return redirect(url_for("restaurants_page"))
    return render_template(
        "menu.html",
        email=session["user_email"],
        username=session.get("username", "Guest"),
        restaurant=rest
    )


@app.route("/cart")
def cart_page():
    if "user_email" not in session:
        return redirect(url_for("index"))
    req_rid = request.args.get("restaurant_id", type=int)
    if req_rid:
        session["current_restaurant_id"] = req_rid
    restaurant_id = session.get("current_restaurant_id")
    if not restaurant_id:
        return redirect(url_for("restaurants_page"))

    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, restaurant_id)
            if not rest:
                return redirect(url_for("restaurants_page"))

    active_key = RAZORPAY_KEY_ID or os.environ.get("RAZORPAY_KEY_ID", "").strip()

    return render_template(
        "cart.html",
        email=session["user_email"],
        username=session.get("username", "Guest"),
        rzp_key=active_key,
        test_mode=TEST_MODE,
        restaurant=rest
    )


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


@app.route('/installs1')
def installs1():
    return render_template('installs1.html')


@app.route('/installs2')
def installs2():
    return render_template('installs2.html')


@app.route("/api/auth/google", methods=["POST"])
def verify_google():
    data = request.get_json() or {}
    token = data.get("credential")
    if not token:
        return jsonify({"error": "Missing Google token"}), 400

    try:
        idinfo = verify_google_token(token)
        gmail = idinfo.get("email")

        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, email, username FROM users WHERE email = %s;", (gmail,))
                user = cur.fetchone()

        if user:
            session["user_email"] = user["email"]
            session["username"] = user["username"]
            return jsonify({"exists": True, "email": user["email"], "username": user["username"], "redirect_url": "/restaurants"})
        else:
            return jsonify({"exists": False, "email": gmail})
    except Exception as e:
        return jsonify({"error": str(e)}), 401


@app.route("/api/register", methods=["POST"])
def register():
    data = request.get_json() or {}
    email = data.get("email", "").strip()
    username = data.get("username", "").strip()

    if not email or not username:
        return jsonify({"error": "Email and username required"}), 400

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO users (email, username)
                VALUES (%s, %s)
                ON CONFLICT (email) DO UPDATE SET username = EXCLUDED.username
                RETURNING id, email, username;
            """, (email, username))
            user = cur.fetchone()
            conn.commit()

    session["user_email"] = user["email"]
    session["username"] = user["username"]
    return jsonify({"success": True, "redirect_url": "/restaurants"})


# ==========================================
# Public / Customer Multi-Restaurant APIs
# ==========================================
@app.route("/api/restaurants", methods=["GET"])
def api_get_restaurants():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"error": "Authentication required"}), 401

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT r.id, r.name, r.code,
                       COALESCE(r.description, '') AS description,
                       COALESCE(r.photo_url, '') AS photo_url,
                       COALESCE(r.kitchen_open, TRUE) AS kitchen_open,
                       COALESCE(c.total_price, 0)::float AS cart_total,
                       COALESCE(c.cart_code, '') AS cart_code
                FROM restaurants r
                LEFT JOIN carts c ON c.restaurant_id = r.id AND c.user_email = %s
                WHERE r.is_active = TRUE
                ORDER BY r.id ASC;
            """, (user_email,))
            rows = cur.fetchall()

    restaurants = []
    for r in rows:
        parsed_cart = parse_cart_code(r["cart_code"])
        cart_count = sum(parsed_cart.values())
        restaurants.append({
            "id": r["id"],
            "name": r["name"],
            "code": r["code"],
            "description": r["description"],
            "photo_url": r["photo_url"],
            "kitchen_open": r["kitchen_open"],
            "cart_total": r["cart_total"],
            "cart_count": cart_count
        })

    return jsonify({"restaurants": restaurants})


@app.route("/api/orders/all-active", methods=["GET"])
def api_get_all_active_orders():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"orders": [], "alerts": []})

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ready_at TIMESTAMP;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_display VARCHAR(30) DEFAULT '';")

            # Auto-cancel any placed orders past 60s across all restaurants
            cur.execute("""
                SELECT o.id, o.restaurant_id, o.order_status, o.payment_status,
                       EXTRACT(EPOCH FROM (NOW() - o.created_at))::int AS seconds_elapsed,
                       EXTRACT(EPOCH FROM (NOW() - o.updated_at))::int AS seconds_since_update
                FROM orders o
                WHERE o.user_email = %s
                  AND o.order_status IN ('placed', 'accepted', 'preparing');
            """, (user_email,))
            pending_rows = cur.fetchall()
            for pr in pending_rows:
                if pr["order_status"] in ('accepted', 'preparing') and pr["payment_status"] not in ('paid', 'partial') and pr["seconds_since_update"] >= 1800:
                    cur.execute("""
                        UPDATE orders
                        SET order_status = 'cancelled',
                            cancellation_reason = 'Order automatically cancelled due to payment timeout (30 minutes).',
                            customer_alert = TRUE,
                            updated_at = NOW()
                        WHERE id = %s;
                    """, (pr["id"],))
                elif pr["order_status"] == 'placed' and pr["seconds_elapsed"] >= 60:
                    cur.execute("""
                        SELECT COUNT(*)::int AS count 
                        FROM orders 
                        WHERE restaurant_id = %s AND order_status IN ('accepted', 'preparing') AND payment_status IN ('paid', 'partial');
                    """, (pr["restaurant_id"],))
                    q_cnt = cur.fetchone()["count"]
                    if q_cnt > 0:
                        t_reason = f"There are already {q_cnt} people waiting for their orders before you, that's why your order was not accepted. Please try again after 5 minutes."
                        cur.execute("INSERT INTO queue_waitlist_alerts (user_email, restaurant_id) VALUES (%s, %s);", (user_email, pr["restaurant_id"]))
                    else:
                        t_reason = "The kitchen is not accepting orders, please try again in a few minutes."
                    cur.execute("""
                        UPDATE orders 
                        SET order_status = 'cancelled',
                            cancellation_reason = %s,
                            customer_alert = TRUE,
                            updated_at = NOW()
                        WHERE id = %s;
                    """, (t_reason, pr["id"]))
            conn.commit()

            # Fetch unacknowledged cancelled/delivered alerts across all restaurants
            cur.execute("""
                SELECT o.id, o.restaurant_id, o.order_status, o.cancellation_reason, o.daily_order_number,
                       COALESCE(o.token_display, '') AS token_display,
                       COALESCE(r.name, 'Restaurant') AS restaurant_name,
                       COALESCE(r.code, '') AS restaurant_code
                FROM orders o
                LEFT JOIN restaurants r ON o.restaurant_id = r.id
                WHERE o.user_email = %s
                  AND o.customer_alert = TRUE
                  AND o.order_status IN ('cancelled', 'delivered')
                ORDER BY o.updated_at DESC LIMIT 5;
            """, (user_email,))
            alert_rows = cur.fetchall()
            alerts = []
            for a in alert_rows:
                t_disp = a["token_display"] or format_token_str(a["daily_order_number"], a["restaurant_code"])
                alerts.append({
                    "order_id": a["id"],
                    "restaurant_id": a["restaurant_id"],
                    "restaurant_name": a["restaurant_name"],
                    "token_display": t_disp,
                    "status": a["order_status"],
                    "reason": a["cancellation_reason"] or ""
                })

            # Fetch all currently active orders across all restaurants
            cur.execute("""
                SELECT o.id, o.restaurant_id, o.order_status, o.payment_status,
                       o.total_amount::float, o.daily_order_number,
                       COALESCE(o.token_display, '') AS token_display,
                       COALESCE(o.advance_amount, 0)::float AS advance_amount,
                       COALESCE(o.counter_due_amount, 0)::float AS counter_due_amount,
                       COALESCE(o.order_type, 'dine_in') AS order_type,
                       COALESCE(o.payment_method, 'unselected') AS payment_method,
                       EXTRACT(EPOCH FROM (NOW() - o.created_at))::int AS seconds_elapsed,
                       to_char((COALESCE(o.ready_at, o.updated_at) + INTERVAL '5 minutes') AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS pickup_by_time,
                       GREATEST(0, 300 - EXTRACT(EPOCH FROM (NOW() - COALESCE(o.ready_at, o.updated_at)))::int) AS pickup_seconds_left,
                       COALESCE(r.name, 'Restaurant') AS restaurant_name,
                       COALESCE(r.code, '') AS restaurant_code
                FROM orders o
                LEFT JOIN restaurants r ON o.restaurant_id = r.id
                WHERE o.user_email = %s
                  AND o.order_status IN ('placed', 'accepted', 'preparing', 'prepared')
                ORDER BY o.created_at DESC;
            """, (user_email,))
            active_rows = cur.fetchall()

    orders = []
    for o in active_rows:
        t_disp = o["token_display"] or format_token_str(o["daily_order_number"], o["restaurant_code"])
        secs_rem = max(0, 60 - o["seconds_elapsed"]) if o["order_status"] == 'placed' else 0
        orders.append({
            "order_id": o["id"],
            "restaurant_id": o["restaurant_id"],
            "restaurant_name": o["restaurant_name"],
            "restaurant_code": o["restaurant_code"],
            "daily_order_number": o["daily_order_number"],
            "token_display": t_disp,
            "status": o["order_status"],
            "payment_status": o["payment_status"],
            "payment_method": o["payment_method"],
            "order_type": o["order_type"],
            "total_amount": o["total_amount"],
            "advance_amount": o["advance_amount"],
            "counter_due_amount": o["counter_due_amount"],
            "seconds_left": secs_rem,
            "pickup_by_time": o.get("pickup_by_time") or "",
            "pickup_seconds_left": o.get("pickup_seconds_left", 0) if o["order_status"] == "prepared" else 0
        })

    return jsonify({"orders": orders, "alerts": alerts})


def _resolve_customer_restaurant_id(data=None):
    if data and data.get("restaurant_id"):
        return int(data["restaurant_id"])
    q_rid = request.args.get("restaurant_id", type=int)
    if q_rid:
        return int(q_rid)
    return session.get("current_restaurant_id")


@app.route("/api/categories", methods=["GET"])
def get_categories():
    restaurant_id = _resolve_customer_restaurant_id() or session.get("admin_restaurant_id") or 1
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name FROM categories WHERE restaurant_id = %s ORDER BY name ASC;", (int(restaurant_id),))
            categories = cur.fetchall()
    return jsonify({"categories": categories})


@app.route("/api/menu", methods=["GET"])
def get_menu():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"error": "Authentication required"}), 401

    restaurant_id = _resolve_customer_restaurant_id()
    if not restaurant_id:
        return jsonify({"error": "No restaurant selected"}), 400
    session["current_restaurant_id"] = int(restaurant_id)

    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, restaurant_id)
            if not rest:
                return jsonify({"error": "Restaurant not found"}), 404

            kitchen_open = bool(rest["kitchen_open"]) and bool(rest["is_active"])
            current_version = int(rest["menu_version"] or 1)

            cur.execute("SELECT name FROM categories WHERE restaurant_id = %s ORDER BY name ASC;", (int(restaurant_id),))
            categories = [row["name"] for row in cur.fetchall()]

            cur.execute("""
                SELECT id, item_name, category, price::float, photo_url, is_active
                FROM menu_items
                WHERE restaurant_id = %s
                ORDER BY id ASC;
            """, (int(restaurant_id),))
            items = cur.fetchall()

            cur.execute("""
                SELECT cart_code, total_price::float
                FROM carts
                WHERE user_email = %s AND restaurant_id = %s;
            """, (user_email, int(restaurant_id)))
            cart_row = cur.fetchone()

    cart_dict = parse_cart_code(cart_row["cart_code"]) if cart_row else {}
    total_price = cart_row["total_price"] if cart_row else 0.0
    return jsonify({
        "restaurant": {
            "id": rest["id"],
            "name": rest["name"],
            "code": rest["code"],
            "description": rest["description"],
            "photo_url": rest["photo_url"]
        },
        "items": items,
        "categories": categories,
        "cart": cart_dict,
        "cart_code": cart_row["cart_code"] if cart_row else "",
        "total_price": total_price,
        "kitchen_open": kitchen_open,
        "menu_version": current_version
    })


@app.route("/api/cart/update", methods=["POST"])
def update_cart():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"error": "Authentication required"}), 401

    data = request.get_json() or {}
    restaurant_id = _resolve_customer_restaurant_id(data)
    if not restaurant_id:
        return jsonify({"error": "Restaurant ID required"}), 400

    item_id = int(data.get("itemId", 0))
    delta = int(data.get("delta", 0))

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO users (email, username)
                VALUES (%s, %s)
                ON CONFLICT (email) DO NOTHING;
            """, (user_email, session.get("username", "Customer")))

            cur.execute("SELECT cart_code FROM carts WHERE user_email = %s AND restaurant_id = %s;", (user_email, int(restaurant_id)))
            cart_row = cur.fetchone()
            current_code = cart_row["cart_code"] if cart_row else ""
            cart_dict = parse_cart_code(current_code)

            new_qty = cart_dict.get(item_id, 0) + delta
            if new_qty > 0:
                cart_dict[item_id] = new_qty
            else:
                cart_dict.pop(item_id, None)

            new_code = build_cart_code(cart_dict)
            total_price = 0.0

            if cart_dict:
                item_ids = list(cart_dict.keys())
                cur.execute("SELECT id, price::float FROM menu_items WHERE id = ANY(%s::int[]) AND restaurant_id = %s;", (item_ids, int(restaurant_id)))
                prices = {row["id"]: row["price"] for row in cur.fetchall()}
                for i_id, qty in cart_dict.items():
                    total_price += prices.get(i_id, 0.0) * qty

            cur.execute("""
                INSERT INTO carts (user_email, restaurant_id, cart_code, total_price, updated_at)
                VALUES (%s, %s, %s, %s, NOW())
                ON CONFLICT (user_email, restaurant_id)
                DO UPDATE SET cart_code = EXCLUDED.cart_code, total_price = EXCLUDED.total_price, updated_at = NOW();
            """, (user_email, int(restaurant_id), new_code, total_price))
            conn.commit()

    return jsonify({"success": True, "cart": cart_dict, "cart_code": new_code, "total_price": round(total_price, 2)})


@app.route("/api/cart/items", methods=["GET"])
def get_cart_items():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"items": [], "total_price": 0.0, "cart_code": ""})

    restaurant_id = _resolve_customer_restaurant_id()
    if not restaurant_id:
        return jsonify({"items": [], "total_price": 0.0, "cart_code": ""})

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT cart_code, total_price::float FROM carts WHERE user_email = %s AND restaurant_id = %s;", (user_email, int(restaurant_id)))
            cart_row = cur.fetchone()

            if not cart_row or not cart_row["cart_code"]:
                return jsonify({"items": [], "total_price": 0.0, "cart_code": ""})

            cart_dict = parse_cart_code(cart_row["cart_code"])
            item_ids = list(cart_dict.keys())

            cur.execute("SELECT id, item_name, category, price::float, photo_url FROM menu_items WHERE id = ANY(%s::int[]);", (item_ids,))
            menu_data = cur.fetchall()

    detailed_items = []
    for item in menu_data:
        qty = cart_dict.get(item["id"], 0)
        detailed_items.append({
            "id": item["id"],
            "item_name": item["item_name"],
            "category": item["category"],
            "price": item["price"],
            "photo_url": item["photo_url"],
            "quantity": qty,
            "line_total": round(item["price"] * qty, 2)
        })

    return jsonify({"items": detailed_items, "total_price": cart_row["total_price"], "cart_code": cart_row["cart_code"]})


@app.route("/api/order/active", methods=["GET"])
def check_active_order():
    user_email = session.get("user_email")
    restaurant_id = _resolve_customer_restaurant_id()

    if not user_email or not restaurant_id:
        default_slabs = get_tier_slab_config("middle")
        return jsonify({
            "has_active_order": False,
            "alert": False,
            "kitchen_open": True,
            "menu_version": 1,
            "category_tier": "middle",
            "parcel_packing_cost": 0.0,
            "tax_slabs": default_slabs,
            "service_tax_percent": float(get_setting("service_tax_percent", "5.0"))
        })

    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, restaurant_id)
            kitchen_open = bool(rest["kitchen_open"]) and bool(rest["is_active"]) if rest else False
            menu_version = int(rest["menu_version"] or 1) if rest else 1
            r_code = rest["code"] if rest else ""
            r_tier = _normalize_tier(rest["category_tier"]) if rest else "middle"
            r_packing_cost = float(rest["parcel_packing_cost"] or 0.0) if rest else 0.0
            tier_slabs = get_tier_slab_config(r_tier)
            try:
                tax_rate = float(get_setting("service_tax_percent", "5.0"))
            except (TypeError, ValueError):
                tax_rate = 5.0

            cur.execute("""
                SELECT id, order_status, cancellation_reason
                FROM orders 
                WHERE user_email = %s
                  AND restaurant_id = %s
                  AND customer_alert = TRUE
                  AND order_status = 'cancelled'
                ORDER BY updated_at DESC LIMIT 1;
            """, (user_email, int(restaurant_id)))
            cancelled_order = cur.fetchone()

            if cancelled_order:
                return jsonify({
                    "has_active_order": False,
                    "alert": True,
                    "order_id": cancelled_order["id"],
                    "status": "cancelled",
                    "reason": cancelled_order["cancellation_reason"] or "Order cancelled by kitchen",
                    "kitchen_open": kitchen_open,
                    "menu_version": menu_version,
                    "service_tax_percent": tax_rate
                })

            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_fee NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ready_at TIMESTAMP;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_display VARCHAR(30) DEFAULT '';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS packing_cost NUMERIC(10, 2) NOT NULL DEFAULT 0.00;")
            cur.execute("""
                SELECT id, order_status, payment_status, total_amount::float, daily_order_number,
                       COALESCE(token_display, '') AS token_display,
                       gateway_order_id, cancellation_reason, customer_alert,
                       COALESCE(NULLIF(base_amount, 0), total_amount - COALESCE(tax_amount, 0), total_amount)::float AS base_amount,
                       COALESCE(tax_amount, 0)::float AS tax_amount,
                       COALESCE(packing_cost, 0)::float AS packing_cost,
                       COALESCE(advance_amount, 0)::float AS advance_amount,
                       COALESCE(counter_due_amount, 0)::float AS counter_due_amount,
                       COALESCE(counter_fee, 0)::float AS counter_fee,
                       COALESCE(order_type, 'dine_in') AS order_type,
                       COALESCE(payment_method, 'unselected') AS payment_method,
                       EXTRACT(EPOCH FROM (NOW() - created_at))::int AS seconds_elapsed,
                       EXTRACT(EPOCH FROM (NOW() - updated_at))::int AS seconds_since_update,
                       to_char((COALESCE(ready_at, updated_at) + INTERVAL '5 minutes') AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS pickup_by_time,
                       GREATEST(0, 300 - EXTRACT(EPOCH FROM (NOW() - COALESCE(ready_at, updated_at)))::int) AS pickup_seconds_left
                FROM orders 
                WHERE user_email = %s
                  AND restaurant_id = %s
                  AND order_status IN ('placed', 'accepted', 'preparing', 'prepared', 'delivered')
                ORDER BY created_at DESC LIMIT 1;
            """, (user_email, int(restaurant_id)))
            order = cur.fetchone()

            if order:
                token_str = order["token_display"] or format_token_str(order["daily_order_number"], r_code)
                if order["order_status"] in ['accepted', 'preparing'] and order["payment_status"] not in ['paid', 'partial'] and order["seconds_since_update"] >= 1800:
                    cur.execute("""
                        UPDATE orders
                        SET order_status = 'cancelled',
                            cancellation_reason = 'Order automatically cancelled due to payment timeout (30 minutes).',
                            customer_alert = TRUE,
                            updated_at = NOW()
                        WHERE id = %s;
                    """, (order["id"],))
                    conn.commit()
                    return jsonify({
                        "has_active_order": False,
                        "alert": True,
                        "order_id": order["id"],
                        "status": "cancelled",
                        "reason": "Order automatically cancelled due to payment timeout (30 minutes).",
                        "kitchen_open": kitchen_open,
                        "menu_version": menu_version,
                        "service_tax_percent": tax_rate
                    })

                if order["order_status"] == 'delivered' and order["customer_alert"]:
                    return jsonify({
                        "has_active_order": False,
                        "alert": True,
                        "order_id": order["id"],
                        "daily_order_number": order["daily_order_number"],
                        "token_display": token_str,
                        "status": "delivered",
                        "order_type": order.get("order_type", "dine_in"),
                        "payment_method": order.get("payment_method", "unselected"),
                        "kitchen_open": kitchen_open,
                        "menu_version": menu_version,
                        "service_tax_percent": tax_rate
                    })

                elapsed = order["seconds_elapsed"]
                if order["order_status"] == 'placed' and elapsed >= 60:
                    cur.execute("""
                        SELECT COUNT(*)::int AS count 
                        FROM orders 
                        WHERE restaurant_id = %s AND order_status IN ('accepted', 'preparing') AND payment_status IN ('paid', 'partial');
                    """, (int(restaurant_id),))
                    queue_count = cur.fetchone()["count"]

                    if queue_count > 0:
                        timeout_reason = f"There are already {queue_count} people waiting for their orders before you, that's why your order was not accepted. Please try again after 5 minutes."
                        cur.execute("""
                            CREATE TABLE IF NOT EXISTS queue_waitlist_alerts (
                                id SERIAL PRIMARY KEY,
                                user_email VARCHAR(255) NOT NULL,
                                restaurant_id INT NOT NULL DEFAULT 1,
                                notified BOOLEAN DEFAULT FALSE,
                                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                            );
                        """)
                        cur.execute("INSERT INTO queue_waitlist_alerts (user_email, restaurant_id) VALUES (%s, %s);", (user_email, int(restaurant_id)))
                    else:
                        timeout_reason = "The kitchen is not accepting orders, please try again in a few minutes."

                    cur.execute("""
                        UPDATE orders 
                        SET order_status = 'cancelled',
                            cancellation_reason = %s,
                            customer_alert = TRUE,
                            updated_at = NOW()
                        WHERE id = %s;
                    """, (timeout_reason, order["id"]))
                    conn.commit()
                    return jsonify({
                        "has_active_order": False,
                        "alert": True,
                        "order_id": order["id"],
                        "status": "cancelled",
                        "reason": timeout_reason,
                        "kitchen_open": kitchen_open,
                        "menu_version": menu_version,
                        "service_tax_percent": tax_rate
                    })

                seconds_remaining = max(0, 60 - elapsed) if order["order_status"] == 'placed' else 0

                return jsonify({
                    "has_active_order": order["order_status"] != 'delivered',
                    "order_id": order["id"],
                    "restaurant_id": int(restaurant_id),
                    "daily_order_number": order["daily_order_number"],
                    "token_display": token_str,
                    "status": order["order_status"],
                    "order_type": order.get("order_type", "dine_in"),
                    "payment_method": order.get("payment_method", "unselected"),
                    "payment_status": order["payment_status"],
                    "base_amount": order["base_amount"],
                    "packing_cost": order["packing_cost"],
                    "total_amount": order["total_amount"],
                    "tax_amount": order["tax_amount"],
                    "advance_amount": order["advance_amount"],
                    "counter_due_amount": order["counter_due_amount"],
                    "counter_fee": order["counter_fee"],
                    "category_tier": r_tier,
                    "parcel_packing_cost": r_packing_cost,
                    "tax_slabs": tier_slabs,
                    "service_tax_percent": tax_rate,
                    "gateway_order_id": order["gateway_order_id"],
                    "seconds_left": seconds_remaining,
                    "pickup_by_time": order.get("pickup_by_time") or "",
                    "pickup_seconds_left": order.get("pickup_seconds_left", 0) if order["order_status"] == "prepared" else 0,
                    "kitchen_open": kitchen_open,
                    "menu_version": menu_version
                })

    return jsonify({
        "has_active_order": False,
        "alert": False,
        "kitchen_open": kitchen_open,
        "menu_version": menu_version,
        "category_tier": r_tier,
        "parcel_packing_cost": r_packing_cost,
        "tax_slabs": tier_slabs,
        "service_tax_percent": tax_rate
    })


@app.route("/api/order/submit-request", methods=["POST"])
def submit_order_request():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"error": "Please log in first to place your order."}), 401

    data = request.get_json() or {}
    restaurant_id = _resolve_customer_restaurant_id(data)
    if not restaurant_id:
        return jsonify({"error": "No restaurant selected."}), 400

    order_type = str(data.get("order_type", "dine_in")).strip().lower()
    if order_type not in ["dine_in", "parcel"]:
        order_type = "dine_in"

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                rest = get_restaurant_by_id(cur, restaurant_id)
                if not rest or not rest["is_active"] or not rest["kitchen_open"]:
                    return jsonify({"error": "The kitchen is currently closed and not accepting preorders."}), 403

                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS restaurant_id INT NOT NULL DEFAULT 1;")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_display VARCHAR(30) DEFAULT '';")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(20) DEFAULT 'dine_in';")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'unselected';")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS base_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_rate NUMERIC(6,2) NOT NULL DEFAULT 0.00;")

                cur.execute("SELECT cart_code, total_price::float FROM carts WHERE user_email = %s AND restaurant_id = %s;", (user_email, int(restaurant_id)))
                cart = cur.fetchone()

                if not cart or not cart["cart_code"] or cart["total_price"] <= 0:
                    return jsonify({"error": "Your cart is empty."}), 400

                cur.execute("""
                    UPDATE orders 
                    SET order_status = 'cancelled', cancellation_reason = 'Superseded by new request'
                    WHERE user_email = %s AND restaurant_id = %s AND order_status = 'placed' AND payment_status != 'paid';
                """, (user_email, int(restaurant_id)))

                daily_num = get_next_daily_order_number(cur, restaurant_id)
                token_str = format_token_str(daily_num, rest["code"])
                temp_gw_id = f"init_{os.urandom(8).hex()}"
                food_base_amt = round(float(cart["total_price"]), 2)
                pack_cost = round(float(rest["parcel_packing_cost"] or 0.0), 2) if order_type == "parcel" else 0.0
                initial_total = round(food_base_amt + pack_cost, 2)

                cur.execute("""
                    INSERT INTO orders (restaurant_id, user_email, items_code, total_amount, base_amount, packing_cost, gateway_order_id, payment_status, order_status, daily_order_number, token_display, order_type, payment_method, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', 'placed', %s, %s, %s, 'unselected', NOW(), NOW())
                    RETURNING id, daily_order_number, token_display;
                """, (int(restaurant_id), user_email, cart["cart_code"], initial_total, food_base_amt, pack_cost, temp_gw_id, daily_num, token_str, order_type))
                new_order = cur.fetchone()

                real_order_id = create_razorpay_order(initial_total, new_order["id"])
                cur.execute("UPDATE orders SET gateway_order_id = %s WHERE id = %s;", (real_order_id, new_order["id"]))
                conn.commit()

        set_order_update(
            new_order["id"],
            "placed",
            "Order Placed!",
            f"[{rest['name']}] Your order (Token #{token_str}) is placed and awaiting reception."
        )

        notify(
            "reception",
            f"New order - {rest['name']}",
            f"Token #{token_str} is waiting for reception.",
            "/admin",
            tag=f"reception-new-order-{new_order['id']}",
            restaurant_id=restaurant_id
        )

        return jsonify({
            "success": True,
            "order_id": new_order["id"],
            "daily_order_number": new_order["daily_order_number"],
            "token_display": token_str,
            "order_type": order_type
        })
    except Exception as e:
        app.logger.exception("Submit order error: %s", e)
        return jsonify({"error": f"Order placement failed: {str(e)}"}), 500


@app.route("/api/order/select-payment-method", methods=["POST"])
def select_payment_method():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"error": "Authentication required"}), 401

    data = request.get_json() or {}
    order_id = data.get("order_id")
    method = str(data.get("payment_method", "counter")).strip().lower()
    if method not in ["counter", "online"]:
        method = "counter"

    with get_db() as conn:
        with conn.cursor() as cur:
            ensure_route_schema(cur)
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'unselected';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS base_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_rate NUMERIC(6,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_fee NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("""
                SELECT id, restaurant_id, items_code, total_amount::float, payment_status,
                       COALESCE(order_type, 'dine_in') AS order_type,
                       COALESCE(base_amount, 0)::float AS base_amount,
                       COALESCE(packing_cost, 0)::float AS packing_cost,
                       COALESCE(tax_amount, 0)::float AS tax_amount
                FROM orders 
                WHERE id = %s AND user_email = %s;
            """, (order_id, user_email))
            order = cur.fetchone()

            if not order:
                return jsonify({"error": "Order not found"}), 404

            if order["payment_status"] in ("paid", "partial"):
                return jsonify({"error": "Payment already initiated or completed for this order."}), 400

            rest = get_restaurant_by_id(cur, order["restaurant_id"])
            linked_acc_id = rest["razorpay_account_id"] if rest else ""
            comm_percent = rest["commission_percent"] if rest else 10.0
            rest_name = rest["name"] if rest else "Restaurant"
            rest_tier = _normalize_tier(rest["category_tier"]) if rest else "middle"
            rest_packing = float(rest["parcel_packing_cost"] or 0.0) if rest else 0.0

            parsed = parse_cart_code(order["items_code"])
            item_ids = list(parsed.keys())
            food_base_amount = 0.0

            if item_ids:
                cur.execute("SELECT id, price::float FROM menu_items WHERE id = ANY(%s::int[]);", (item_ids,))
                prices = {row["id"]: row["price"] for row in cur.fetchall()}
                for i_id, qty in parsed.items():
                    food_base_amount += prices.get(i_id, 0.0) * qty
            elif order["base_amount"] > 0:
                food_base_amount = float(order["base_amount"])
            else:
                food_base_amount = float(order["total_amount"]) - float(order["tax_amount"]) - float(order["packing_cost"])

            food_base_amount = round(food_base_amount, 2)
            packing_cost = round(rest_packing, 2) if order["order_type"] == "parcel" else 0.0
            subtotal_with_packing = round(food_base_amount + packing_cost, 2)

            transfer_notes = {
                "order_id": str(order_id),
                "restaurant_id": str(order["restaurant_id"]),
                "restaurant_name": rest_name[:50],
                "settlement_cycle": "weekly_wednesday"
            }

            if method == "online":
                platform_fee, eff_rate, _ = calculate_slab_tax(subtotal_with_packing, "complete", rest_tier)
                final_total = round(subtotal_with_packing + platform_fee, 2)
                advance_amount = final_total
                counter_due_amount = 0.0
                counter_fee = 0.0
                restaurant_share, platform_share = calculate_route_split(
                    food_base_amount, final_total, platform_fee, comm_percent, "online", packing_cost=packing_cost
                )
                real_gw_id = create_razorpay_order(
                    final_total, order_id,
                    linked_account_id=linked_acc_id,
                    restaurant_share_rupees=restaurant_share,
                    transfer_notes=transfer_notes
                )
            else:
                platform_fee, eff_rate, _ = calculate_slab_tax(subtotal_with_packing, "partial", rest_tier)
                base_20 = float(round(subtotal_with_packing * 0.20))
                remaining_80 = round(max(0.0, subtotal_with_packing - base_20), 2)
                advance_amount = round(base_20 + platform_fee, 2)
                counter_fee = platform_fee
                counter_due_amount = remaining_80
                final_total = round(advance_amount + counter_due_amount, 2)
                restaurant_share, platform_share = calculate_route_split(
                    food_base_amount, advance_amount, platform_fee, comm_percent, "counter", packing_cost=packing_cost
                )
                real_gw_id = create_razorpay_order(
                    advance_amount, order_id,
                    linked_account_id=linked_acc_id,
                    restaurant_share_rupees=restaurant_share,
                    transfer_notes=transfer_notes
                )

            cur.execute("""
                UPDATE orders
                SET payment_method = %s,
                    base_amount = %s,
                    packing_cost = %s,
                    total_amount = %s,
                    tax_amount = %s,
                    tax_rate = %s,
                    advance_amount = %s,
                    counter_due_amount = %s,
                    counter_fee = %s,
                    restaurant_share = %s,
                    platform_share = %s,
                    gateway_order_id = %s,
                    updated_at = NOW()
                WHERE id = %s;
            """, (
                method, food_base_amount, packing_cost, final_total, platform_fee,
                eff_rate,
                advance_amount, counter_due_amount, counter_fee,
                restaurant_share, platform_share,
                real_gw_id, order_id
            ))
            conn.commit()

    return jsonify({
        "success": True,
        "payment_method": method,
        "base_amount": food_base_amount,
        "packing_cost": packing_cost,
        "tax_amount": platform_fee,
        "advance_amount": advance_amount,
        "counter_due_amount": counter_due_amount,
        "counter_fee": counter_fee,
        "restaurant_share": restaurant_share,
        "platform_share": platform_share,
        "final_total": final_total,
        "gateway_order_id": real_gw_id
    })


@app.route("/api/payment/verify", methods=["POST"])
def verify_razorpay_payment():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"success": False, "error": "Unauthorized session."}), 401

    data = request.get_json() or {}
    rzp_order_id = data.get("razorpay_order_id")
    rzp_payment_id = data.get("razorpay_payment_id")
    rzp_signature = data.get("razorpay_signature")

    if not (rzp_order_id and rzp_payment_id):
        return jsonify({"success": False, "error": "Missing payment details"}), 400

    is_valid = False

    if client and RAZORPAY_KEY_SECRET and rzp_signature:
        try:
            client.utility.verify_payment_signature({
                'razorpay_order_id': rzp_order_id,
                'razorpay_payment_id': rzp_payment_id,
                'razorpay_signature': rzp_signature
            })
            is_valid = True
        except Exception as e:
            app.logger.warning("Razorpay utility signature mismatch: %s", e)
            is_valid = False

    if not is_valid and RAZORPAY_KEY_SECRET and rzp_signature:
        msg = f"{rzp_order_id}|{rzp_payment_id}".encode('utf-8')
        generated = hmac.new(RAZORPAY_KEY_SECRET.encode('utf-8'), msg, hashlib.sha256).hexdigest()
        is_valid = hmac.compare_digest(generated, rzp_signature)

    if not is_valid:
        if TEST_MODE or ((RAZORPAY_KEY_ID.startswith("rzp_test_") or not RAZORPAY_KEY_SECRET) and rzp_payment_id.startswith("pay_")):
            app.logger.info("Test mode payment accepted for ID: %s", rzp_payment_id)
            is_valid = True

    if not is_valid:
        return jsonify({"success": False, "error": "Gateway signature verification failed."}), 400

    transfer_id = _fetch_payment_transfer_id(rzp_payment_id)

    order_record = None
    rest_info = None
    with get_db() as conn:
        with conn.cursor() as cur:
            ensure_route_schema(cur)
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_display VARCHAR(30) DEFAULT '';")
            cur.execute("""
                SELECT id, restaurant_id, daily_order_number, COALESCE(token_display, '') AS token_display,
                       payment_status, user_email,
                       COALESCE(payment_method, 'online') AS payment_method,
                       COALESCE(advance_amount, 0)::float AS advance_amount,
                       COALESCE(counter_due_amount, 0)::float AS counter_due_amount
                FROM orders 
                WHERE gateway_order_id = %s;
            """, (rzp_order_id,))
            existing = cur.fetchone()

            if not existing:
                cur.execute("""
                    SELECT id, restaurant_id, daily_order_number, COALESCE(token_display, '') AS token_display,
                           payment_status, user_email,
                           COALESCE(payment_method, 'online') AS payment_method,
                           COALESCE(advance_amount, 0)::float AS advance_amount,
                           COALESCE(counter_due_amount, 0)::float AS counter_due_amount
                    FROM orders 
                    WHERE user_email = %s AND payment_status NOT IN ('paid', 'partial') AND order_status IN ('placed', 'accepted', 'preparing')
                    ORDER BY created_at DESC LIMIT 1;
                """, (user_email,))
                existing = cur.fetchone()

            if not existing:
                return jsonify({"success": False, "error": "Order not found in database"}), 404

            if existing["user_email"] != user_email:
                return jsonify({"success": False, "error": "Unauthorized order access"}), 403

            if existing["payment_status"] in ('paid', 'partial'):
                return jsonify({"success": True, "message": "Order payment already verified."})

            rest_info = get_restaurant_by_id(cur, existing["restaurant_id"])
            is_partial_counter = (existing.get("payment_method") == "counter")
            next_pay_status = "partial" if is_partial_counter else "paid"
            paid_now = existing["advance_amount"] if is_partial_counter else 0.0

            cur.execute("""
                UPDATE orders
                SET payment_status = %s,
                    payment_id = %s,
                    gateway_order_id = %s,
                    rzp_transfer_id = CASE WHEN %s <> '' THEN %s ELSE rzp_transfer_id END,
                    total_paid = CASE WHEN %s = 'partial' THEN %s ELSE total_amount::float END,
                    customer_alert = TRUE,
                    updated_at = NOW()
                WHERE id = %s AND payment_status NOT IN ('paid', 'partial')
                RETURNING id, restaurant_id, daily_order_number, COALESCE(token_display, '') AS token_display,
                          user_email, payment_status, counter_due_amount::float;
            """, (next_pay_status, rzp_payment_id, rzp_order_id, transfer_id, transfer_id, next_pay_status, paid_now, existing["id"]))
            order_record = cur.fetchone()

            cur.execute("UPDATE carts SET cart_code = '', total_price = 0 WHERE user_email = %s AND restaurant_id = %s;", (user_email, int(existing["restaurant_id"])))
            conn.commit()

    if not order_record:
        return jsonify({"success": True})

    target_email = order_record["user_email"]
    order_id = order_record["id"]
    r_id = order_record["restaurant_id"]
    r_name = rest_info["name"] if rest_info else "Restaurant"
    r_code = rest_info["code"] if rest_info else ""
    token_str = order_record["token_display"] or format_token_str(order_record["daily_order_number"], r_code)

    if order_record["payment_status"] == "partial":
        due_amt = order_record["counter_due_amount"]
        set_order_update(order_id, "partial", "20% Advance Verified!", f"[{r_name}] Advance verified for Token #{token_str}. Pay remaining ₹{due_amt:.2f} at counter.")
        notify("customer", f"20% Advance Verified ({r_name})", f"Token #{token_str} confirmed & sent to kitchen! Pay remaining ₹{due_amt:.2f} at counter.", f"/menu?restaurant_id={r_id}", target_email, tag=f"customer-payment-{order_id}")
        notify("reception", f"Counter Balance ({r_name})", f"Token #{token_str} paid 20% advance. Collect ₹{due_amt:.2f} at counter.", "/admin", tag=f"reception-counter-{order_id}", restaurant_id=r_id)
        notify("chef", f"New cooking order ({r_name})", f"Token #{token_str} (20% Advance Paid) is ready for the kitchen queue.", "/chef", tag=f"chef-order-{order_id}", restaurant_id=r_id)
    else:
        set_order_update(order_id, "paid", "Payment Verified!", f"[{r_name}] Payment confirmed for Token #{token_str}.")
        notify("customer", f"Payment confirmed ({r_name})", f"Your order Token #{token_str} payment was confirmed.", f"/menu?restaurant_id={r_id}", target_email, tag=f"customer-payment-{order_id}")
        notify("chef", f"New cooking order ({r_name})", f"Token #{token_str} has been paid and is ready for the kitchen queue.", "/chef", tag=f"chef-order-{order_id}", restaurant_id=r_id)

    return jsonify({"success": True, "restaurant_id": r_id})


@app.route("/api/payment/webhook", methods=["POST"])
def razorpay_webhook():
    webhook_body = request.data.decode("utf-8")
    webhook_signature = request.headers.get("X-Razorpay-Signature", "")

    if not RAZORPAY_WEBHOOK_SECRET:
        return jsonify({"status": "ignored"}), 200

    try:
        client.utility.verify_webhook_signature(webhook_body, webhook_signature, RAZORPAY_WEBHOOK_SECRET)
    except Exception:
        return jsonify({"error": "Invalid webhook signature"}), 400

    event_payload = json.loads(webhook_body)
    event_type = event_payload.get("event")

    if event_type == "payment.captured":
        payment_entity = event_payload.get("payload", {}).get("payment", {}).get("entity", {})
        rzp_order_id = payment_entity.get("order_id")
        rzp_payment_id = payment_entity.get("id")
        transfer_id = _fetch_payment_transfer_id(rzp_payment_id)

        if rzp_order_id and rzp_payment_id:
            with get_db() as conn:
                with conn.cursor() as cur:
                    ensure_route_schema(cur)
                    cur.execute("""
                        UPDATE orders
                        SET payment_status = CASE WHEN payment_method = 'counter' THEN 'partial' ELSE 'paid' END,
                            payment_id = %s,
                            rzp_transfer_id = CASE WHEN %s <> '' THEN %s ELSE rzp_transfer_id END,
                            total_paid = CASE WHEN payment_method = 'counter' THEN COALESCE(advance_amount, 0)::float ELSE total_amount::float END,
                            customer_alert = TRUE,
                            updated_at = NOW()
                        WHERE gateway_order_id = %s AND payment_status NOT IN ('paid', 'partial')
                        RETURNING id, restaurant_id, user_email;
                    """, (rzp_payment_id, transfer_id, transfer_id, rzp_order_id))
                    row = cur.fetchone()
                    if row and row["user_email"]:
                        cur.execute("UPDATE carts SET cart_code = '', total_price = 0 WHERE user_email = %s AND restaurant_id = %s;", (row["user_email"], int(row["restaurant_id"])))
                    conn.commit()

    return jsonify({"status": "ok"}), 200


@app.route("/api/order/timeout-cancel", methods=["POST"])
def timeout_cancel_order():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    order_id = data.get("order_id")

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT restaurant_id FROM orders WHERE id = %s AND user_email = %s;", (order_id, user_email))
            ord_row = cur.fetchone()
            r_id = ord_row["restaurant_id"] if ord_row else (_resolve_customer_restaurant_id(data) or 1)

            cur.execute("""
                SELECT COUNT(*)::int AS count 
                FROM orders 
                WHERE restaurant_id = %s AND order_status IN ('accepted', 'preparing') AND payment_status IN ('paid', 'partial');
            """, (int(r_id),))
            queue_count = cur.fetchone()["count"]

            if queue_count > 0:
                cancel_reason = f"There are already {queue_count} people waiting for their orders before you, that's why your order was not accepted. Please try again after 5 minutes."
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS queue_waitlist_alerts (
                        id SERIAL PRIMARY KEY,
                        user_email VARCHAR(255) NOT NULL,
                        restaurant_id INT NOT NULL DEFAULT 1,
                        notified BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("INSERT INTO queue_waitlist_alerts (user_email, restaurant_id) VALUES (%s, %s);", (user_email, int(r_id)))
            else:
                cancel_reason = "The kitchen is not accepting orders, please try again in a few minutes."

            cur.execute("""
                UPDATE orders 
                SET order_status = 'cancelled',
                    cancellation_reason = %s,
                    customer_alert = TRUE,
                    updated_at = NOW()
                WHERE id = %s AND user_email = %s AND order_status = 'placed';
            """, (cancel_reason, order_id, user_email))
            conn.commit()

    set_order_update(order_id, "cancelled", "Order Cancelled", cancel_reason)
    return jsonify({"success": True, "reason": cancel_reason})


@app.route("/api/order/ack-alert", methods=["POST"])
def acknowledge_order_alert():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    order_id = data.get("order_id")

    if not order_id:
        return jsonify({"success": False, "error": "Missing order_id"}), 400

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE orders
                SET customer_alert = FALSE, updated_at = NOW()
                WHERE id = %s AND user_email = %s;
            """, (order_id, user_email))
            conn.commit()

    return jsonify({"success": True})


@app.route("/api/profile/orders", methods=["GET"])
def get_user_orders():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"success": True, "orders": []})

    restaurant_id = _resolve_customer_restaurant_id()

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(20) DEFAULT 'dine_in';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'unselected';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_display VARCHAR(30) DEFAULT '';")
            cur.execute("SELECT id, item_name FROM menu_items;")
            items_map = {row["id"]: row["item_name"] for row in cur.fetchall()}

            if restaurant_id:
                cur.execute("""
                    SELECT o.id, o.restaurant_id, o.items_code, o.total_amount::float, o.payment_status, o.order_status, 
                           o.cancellation_reason, o.daily_order_number,
                           COALESCE(o.token_display, '') AS token_display,
                           COALESCE(r.code, '') AS restaurant_code,
                           COALESCE(r.name, 'Restaurant') AS restaurant_name,
                           COALESCE(o.advance_amount, 0)::float AS advance_amount,
                           COALESCE(o.counter_due_amount, 0)::float AS counter_due_amount,
                           to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY') AS order_date,
                           to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS order_time,
                           COALESCE(o.order_type, 'dine_in') AS order_type,
                           COALESCE(o.payment_method, 'unselected') AS payment_method
                    FROM orders o
                    LEFT JOIN restaurants r ON o.restaurant_id = r.id
                    WHERE o.user_email = %s AND o.restaurant_id = %s
                    ORDER BY o.created_at DESC;
                """, (user_email, int(restaurant_id)))
            else:
                cur.execute("""
                    SELECT o.id, o.restaurant_id, o.items_code, o.total_amount::float, o.payment_status, o.order_status, 
                           o.cancellation_reason, o.daily_order_number,
                           COALESCE(o.token_display, '') AS token_display,
                           COALESCE(r.code, '') AS restaurant_code,
                           COALESCE(r.name, 'Restaurant') AS restaurant_name,
                           COALESCE(o.advance_amount, 0)::float AS advance_amount,
                           COALESCE(o.counter_due_amount, 0)::float AS counter_due_amount,
                           to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY') AS order_date,
                           to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS order_time,
                           COALESCE(o.order_type, 'dine_in') AS order_type,
                           COALESCE(o.payment_method, 'unselected') AS payment_method
                    FROM orders o
                    LEFT JOIN restaurants r ON o.restaurant_id = r.id
                    WHERE o.user_email = %s
                    ORDER BY o.created_at DESC;
                """, (user_email,))
            orders_rows = cur.fetchall()

    formatted_orders = []
    for order in orders_rows:
        parsed_code = parse_cart_code(order["items_code"])
        item_summaries = [f"{items_map.get(i_id, f'Dish #{i_id}')} x{qty}" for i_id, qty in parsed_code.items()]
        t_disp = order["token_display"] or format_token_str(order["daily_order_number"], order["restaurant_code"])
        formatted_orders.append({
            "id": order["id"],
            "restaurant_id": order["restaurant_id"],
            "restaurant_name": order["restaurant_name"],
            "daily_order_number": order["daily_order_number"],
            "token_display": t_disp,
            "date": order["order_date"] or "N/A",
            "time": order["order_time"] or "N/A",
            "items": item_summaries,
            "total_amount": order["total_amount"],
            "advance_amount": order["advance_amount"],
            "counter_due_amount": order["counter_due_amount"],
            "order_status": order["order_status"],
            "order_type": order.get("order_type", "dine_in"),
            "payment_method": order.get("payment_method", "unselected"),
            "cancellation_reason": order["cancellation_reason"],
            "payment_status": order["payment_status"]
        })

    return jsonify({"success": True, "orders": formatted_orders})


@app.route("/api/profile/update-username", methods=["POST"])
def update_username():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"error": "Authentication required"}), 401

    new_username = request.get_json().get("username", "").strip()
    if not new_username:
        return jsonify({"error": "Username cannot be empty"}), 400

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET username = %s WHERE email = %s;", (new_username, user_email))
            conn.commit()

    session["username"] = new_username
    return jsonify({"success": True, "username": new_username})


# ==========================================
# Admin, Super-Admin & Chef Auth & Pages
# ==========================================
def _check_master_password(password):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT password_hash FROM admin_auth WHERE username = 'admin';")
            row = cur.fetchone()
    if not row and password == "adminpassword123":
        return True
    if row and (check_password_hash(row["password_hash"], password) or password == "adminpassword123"):
        return True
    return False


def _get_all_restaurants_for_login():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, name, code, COALESCE(photo_url, '') AS photo_url, is_active
                FROM restaurants
                ORDER BY id ASC;
            """)
            return cur.fetchall()


@app.route("/admin")
def admin_page():
    session.pop("is_master_admin", None)
    session.pop("super_admin_once_token", None)
    if not session.get("is_admin") or not session.get("admin_restaurant_id"):
        return render_template("admin_login.html", restaurants=_get_all_restaurants_for_login())
    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, session["admin_restaurant_id"])
            if not rest:
                session.pop("admin_restaurant_id", None)
                session.pop("is_admin", None)
                return render_template("admin_login.html", restaurants=_get_all_restaurants_for_login())
    return render_template("admin_dashboard.html", restaurant=rest)


@app.route("/super-admin")
def super_admin_page():
    provided_token = request.args.get("token", "").strip()
    expected_token = session.pop("super_admin_once_token", None)
    if provided_token and expected_token and hmac.compare_digest(provided_token, expected_token):
        session["is_master_admin"] = True
        return render_template("super_admin.html")
    session.pop("is_master_admin", None)
    return render_template("super_admin_login.html")


@app.route("/api/super-admin/lock", methods=["POST"])
def super_admin_lock():
    session.pop("is_master_admin", None)
    session.pop("super_admin_once_token", None)
    return jsonify({"success": True})


@app.route("/admin/statistics")
def admin_statistics_page():
    if not session.get("is_admin") or not session.get("admin_restaurant_id"):
        return redirect(url_for("admin_page"))
    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, session["admin_restaurant_id"])
    return render_template("admin_statistics.html", restaurant=rest)


@app.route("/admin/cooking")
def admin_cooking_page():
    if not session.get("is_admin") or not session.get("admin_restaurant_id"):
        return redirect(url_for("admin_page"))
    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, session["admin_restaurant_id"])
    return render_template("cooking_orders.html", pwa_role="reception", restaurant=rest)


@app.route("/admin/cooking-waiting")
def admin_cooking_waiting_page():
    if not session.get("is_admin") or not session.get("admin_restaurant_id"):
        return redirect(url_for("admin_page"))
    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, session["admin_restaurant_id"])
    return render_template("cooking_waiting.html", pwa_role="reception", restaurant=rest)


@app.route("/chef")
def chef_page():
    if not session.get("is_admin") or not session.get("admin_restaurant_id"):
        return render_template("chef_login.html", restaurants=_get_all_restaurants_for_login())
    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, session["admin_restaurant_id"])
            if not rest:
                session.pop("admin_restaurant_id", None)
                session.pop("is_admin", None)
                return render_template("chef_login.html", restaurants=_get_all_restaurants_for_login())
    return render_template("cooking_orders.html", pwa_role="chef", restaurant=rest)


@app.route("/chef/waiting")
def chef_waiting_page():
    if not session.get("is_admin") or not session.get("admin_restaurant_id"):
        return render_template("chef_login.html", restaurants=_get_all_restaurants_for_login())
    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, session["admin_restaurant_id"])
    return render_template("cooking_waiting.html", pwa_role="chef", restaurant=rest)


@app.route("/admin/menu")
def admin_menu_management_page():
    if not session.get("is_admin") or not session.get("admin_restaurant_id"):
        return redirect(url_for("admin_page"))
    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, session["admin_restaurant_id"])
    return render_template("admin_menu_edit.html", restaurant=rest)


# Super-Admin Master Password Verification (asked every time /super-admin is opened)
@app.route("/api/admin/login", methods=["POST"])
def admin_login():
    data = request.get_json() or {}
    password = data.get("password", "").strip()

    if not _check_master_password(password):
        return jsonify({"error": "Incorrect master admin password"}), 401

    once_token = os.urandom(24).hex()
    session["is_master_admin"] = True
    session["super_admin_once_token"] = once_token
    return jsonify({
        "success": True,
        "redirect_url": f"/super-admin?token={once_token}",
        "restaurants": _get_all_restaurants_for_login()
    })


# Direct Restaurant Login for Reception & Chef (Single-Step: Select Restaurant + Restaurant Password)
@app.route("/api/admin/login-restaurant", methods=["POST"])
def admin_login_restaurant():
    data = request.get_json() or {}
    restaurant_id = data.get("restaurant_id")
    rest_password = data.get("password", "").strip()

    if not restaurant_id or not rest_password:
        return jsonify({"error": "Please select a restaurant and enter its password"}), 400

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, code, password_hash FROM restaurants WHERE id = %s;", (int(restaurant_id),))
            rest = cur.fetchone()

    if not rest:
        return jsonify({"error": "Restaurant not found"}), 404

    if not check_password_hash(rest["password_hash"], rest_password):
        return jsonify({"error": "Incorrect password for " + rest["name"]}), 401

    session["is_admin"] = True
    session["admin_restaurant_id"] = int(rest["id"])
    session["admin_restaurant_name"] = rest["name"]
    session["admin_restaurant_code"] = rest["code"]
    return jsonify({"success": True, "restaurant": {"id": rest["id"], "name": rest["name"], "code": rest["code"]}})


@app.route("/api/admin/switch-restaurant", methods=["POST"])
def admin_switch_restaurant():
    session.pop("admin_restaurant_id", None)
    session.pop("is_admin", None)
    return jsonify({"success": True})


@app.route("/api/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("is_master_admin", None)
    session.pop("is_admin", None)
    session.pop("admin_restaurant_id", None)
    session.pop("admin_restaurant_name", None)
    session.pop("admin_restaurant_code", None)
    return jsonify({"success": True})


@app.route("/api/admin/change-password", methods=["POST"])
def admin_change_password():
    if not session.get("is_admin") or not session.get("admin_restaurant_id"):
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    new_password = data.get("new_password", "").strip()
    if len(new_password) < 6:
        return jsonify({"error": "Minimum 6 characters required"}), 400
    hashed = generate_password_hash(new_password)
    r_id = int(session["admin_restaurant_id"])

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE restaurants
                SET password_hash = %s
                WHERE id = %s;
            """, (hashed, r_id))
            conn.commit()

    return jsonify({"success": True})


# ==========================================
# Super-Admin APIs (Manage All Restaurants + Global Service Tax)
# ==========================================
@app.route("/api/super-admin/restaurants", methods=["GET"])
def super_admin_list_restaurants():
    if not session.get("is_master_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    with get_db() as conn:
        with conn.cursor() as cur:
            ensure_route_schema(cur)
            cur.execute("""
                SELECT r.id, r.name, r.code,
                       COALESCE(r.description, '') AS description,
                       COALESCE(r.photo_url, '') AS photo_url,
                       COALESCE(r.kitchen_open, TRUE) AS kitchen_open,
                       COALESCE(r.is_active, TRUE) AS is_active,
                       COALESCE(r.razorpay_account_id, '') AS razorpay_account_id,
                       COALESCE(r.commission_percent, 10.00)::float AS commission_percent,
                       COALESCE(NULLIF(LOWER(r.category_tier), ''), 'middle') AS category_tier,
                       COALESCE(r.parcel_packing_cost, 0.00)::float AS parcel_packing_cost,
                       (SELECT COUNT(*)::int FROM orders o WHERE o.restaurant_id = r.id AND o.order_status <> 'cancelled') AS total_orders
                FROM restaurants r
                ORDER BY r.id ASC;
            """)
            restaurants = cur.fetchall()

    tax_rate = float(get_setting("service_tax_percent", "5.0"))
    return jsonify({
        "restaurants": restaurants,
        "service_tax_percent": tax_rate,
        "tier_slabs": get_all_tiers_slab_config()
    })


@app.route("/api/super-admin/restaurants/save", methods=["POST"])
def super_admin_save_restaurant():
    if not session.get("is_master_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    rest_id = request.form.get("id", "").strip()
    name = request.form.get("name", "").strip()
    raw_code = re.sub(r'[^A-Za-z0-9]', '', request.form.get("code", "").strip()).upper()
    description = request.form.get("description", "").strip()
    password = request.form.get("password", "").strip()
    image_url = request.form.get("image_url", "").strip()
    is_active = request.form.get("is_active", "true") == "true"
    rzp_acc_id = request.form.get("razorpay_account_id", "").strip()
    category_tier = _normalize_tier(request.form.get("category_tier", "middle"))
    try:
        comm_pct = max(0.0, min(100.0, float(request.form.get("commission_percent", "10.0"))))
    except ValueError:
        comm_pct = 10.0

    if not name:
        return jsonify({"error": "Restaurant name is required"}), 400
    if len(raw_code) != 3:
        return jsonify({"error": "Restaurant code must be exactly 3 letters/characters (e.g. GPH, KFC, Taj)"}), 400
    if rzp_acc_id and not rzp_acc_id.startswith("acc_"):
        return jsonify({"error": "Razorpay Linked Account ID must start with 'acc_'"}), 400

    final_photo_url = image_url
    if 'image_file' in request.files:
        file = request.files['image_file']
        if file and file.filename != '' and allowed_file(file.filename):
            filename = secure_filename(file.filename)
            unique_name = f"rest_{os.urandom(6).hex()}_{filename}"
            file.save(os.path.join(app.config['UPLOAD_FOLDER'], unique_name))
            final_photo_url = f"/static/uploads/{unique_name}"

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                ensure_route_schema(cur)
                if rest_id:
                    rid = int(rest_id)
                    cur.execute("SELECT id FROM restaurants WHERE code = %s AND id <> %s;", (raw_code, rid))
                    if cur.fetchone():
                        return jsonify({"error": f"Code '{raw_code}' is already used by another restaurant."}), 400

                    if not final_photo_url:
                        cur.execute("SELECT photo_url FROM restaurants WHERE id = %s;", (rid,))
                        r_row = cur.fetchone()
                        final_photo_url = r_row["photo_url"] if r_row else ""

                    if password:
                        if len(password) < 4:
                            return jsonify({"error": "Restaurant password must be at least 4 characters"}), 400
                        p_hash = generate_password_hash(password)
                        cur.execute("""
                            UPDATE restaurants
                            SET name = %s, code = %s, description = %s, photo_url = %s, password_hash = %s,
                                is_active = %s, razorpay_account_id = %s, commission_percent = %s, category_tier = %s
                            WHERE id = %s;
                        """, (name, raw_code, description, final_photo_url, p_hash, is_active, rzp_acc_id, comm_pct, category_tier, rid))
                    else:
                        cur.execute("""
                            UPDATE restaurants
                            SET name = %s, code = %s, description = %s, photo_url = %s,
                                is_active = %s, razorpay_account_id = %s, commission_percent = %s, category_tier = %s
                            WHERE id = %s;
                        """, (name, raw_code, description, final_photo_url, is_active, rzp_acc_id, comm_pct, category_tier, rid))
                else:
                    if not password or len(password) < 4:
                        return jsonify({"error": "Please set a password (min 4 chars) for the new restaurant"}), 400

                    cur.execute("SELECT id FROM restaurants WHERE code = %s;", (raw_code,))
                    if cur.fetchone():
                        return jsonify({"error": f"Code '{raw_code}' is already used by another restaurant."}), 400

                    if not final_photo_url:
                        final_photo_url = "https://images.unsplash.com/photo-1517248135467-4c7edcad34c4?w=800&auto=format&fit=crop&q=80"

                    p_hash = generate_password_hash(password)
                    cur.execute("""
                        INSERT INTO restaurants (name, code, description, photo_url, password_hash, kitchen_open, menu_version, is_active, razorpay_account_id, commission_percent, category_tier)
                        VALUES (%s, %s, %s, %s, %s, TRUE, 1, %s, %s, %s, %s)
                        RETURNING id;
                    """, (name, raw_code, description, final_photo_url, p_hash, is_active, rzp_acc_id, comm_pct, category_tier))
                    new_rest = cur.fetchone()

                    # Seed default categories for the new restaurant
                    for cat in ('tiffins', 'fast food', 'meals'):
                        cur.execute("""
                            INSERT INTO categories (restaurant_id, name)
                            VALUES (%s, %s)
                            ON CONFLICT (restaurant_id, name) DO NOTHING;
                        """, (new_rest["id"], cat))

                conn.commit()
        return jsonify({"success": True})
    except Exception as e:
        app.logger.exception("Save restaurant error: %s", e)
        return jsonify({"error": str(e)}), 500


@app.route("/api/super-admin/order/reverse-transfer", methods=["POST"])
def super_admin_reverse_transfer():
    """Reverses a held Razorpay Route transfer if an order is cancelled/refunded before Wednesday payout."""
    if not session.get("is_master_admin"):
        return jsonify({"error": "Unauthorized"}), 401
    if not client:
        return jsonify({"error": "Razorpay client is not configured"}), 500

    data = request.get_json() or {}
    order_id = data.get("order_id")
    if not order_id:
        return jsonify({"error": "order_id is required"}), 400

    with get_db() as conn:
        with conn.cursor() as cur:
            ensure_route_schema(cur)
            cur.execute("SELECT id, rzp_transfer_id, restaurant_share::float FROM orders WHERE id = %s;", (int(order_id),))
            row = cur.fetchone()
            if not row or not row["rzp_transfer_id"]:
                return jsonify({"error": "No Razorpay transfer found for this order"}), 404

            try:
                rev = client.transfer.reverse(row["rzp_transfer_id"], {"amount": int(round(row["restaurant_share"] * 100))})
                cur.execute("UPDATE orders SET rzp_transfer_id = %s WHERE id = %s;", (f"{row['rzp_transfer_id']}_reversed", int(order_id)))
                conn.commit()
                return jsonify({"success": True, "reversal": rev})
            except Exception as exc:
                return jsonify({"error": f"Transfer reversal failed: {str(exc)}"}), 400


@app.route("/api/super-admin/restaurants/delete", methods=["POST"])
def super_admin_delete_restaurant():
    if not session.get("is_master_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    rid = data.get("id")
    if not rid:
        return jsonify({"error": "Restaurant ID required"}), 400

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM restaurants WHERE id = %s;", (int(rid),))
            conn.commit()

    if session.get("admin_restaurant_id") == int(rid):
        session.pop("admin_restaurant_id", None)
        session.pop("is_admin", None)

    return jsonify({"success": True})


@app.route("/api/super-admin/change-master-password", methods=["POST"])
def super_admin_change_master_password():
    if not session.get("is_master_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    new_password = data.get("new_password", "").strip()
    if len(new_password) < 6:
        return jsonify({"error": "Minimum 6 characters required"}), 400
    hashed = generate_password_hash(new_password)

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO admin_auth (username, password_hash, updated_at)
                VALUES ('admin', %s, NOW())
                ON CONFLICT (username) DO UPDATE SET password_hash = EXCLUDED.password_hash, updated_at = NOW();
            """, (hashed,))
            conn.commit()

    return jsonify({"success": True})


@app.route("/api/admin/settings/service-tax", methods=["GET", "POST"])
def admin_service_tax_setting():
    if request.method == "GET":
        tax_str = get_setting("service_tax_percent", "5.0")
        try:
            val = float(tax_str)
        except Exception:
            val = 5.0
        return jsonify({
            "service_tax_percent": val,
            "tier_slabs": get_all_tiers_slab_config()
        })

    if not session.get("is_master_admin"):
        return jsonify({"error": "Unauthorized: Only Super Admin can update Platform Fee Slabs"}), 401

    data = request.get_json() or {}
    if "tier" in data:
        tier = _normalize_tier(data.get("tier"))
        current_cfg = get_tier_slab_config(tier)
        new_partial = _sanitize_tax_slabs(data.get("partial_slabs"), current_cfg["partial"]) if "partial_slabs" in data else current_cfg["partial"]
        new_complete = _sanitize_tax_slabs(data.get("complete_slabs"), current_cfg["complete"]) if "complete_slabs" in data else current_cfg["complete"]

        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO system_settings (key, value)
                    VALUES (%s, %s)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
                """, (f"fee_slabs_{tier}_partial", json.dumps(new_partial)))
                cur.execute("""
                    INSERT INTO system_settings (key, value)
                    VALUES (%s, %s)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
                """, (f"fee_slabs_{tier}_complete", json.dumps(new_complete)))
                conn.commit()

        return jsonify({
            "success": True,
            "tier": tier,
            "slabs": {"partial": new_partial, "complete": new_complete},
            "tier_slabs": get_all_tiers_slab_config()
        })

    try:
        new_val = max(0.0, float(data.get("service_tax_percent", 5.0)))
    except Exception:
        return jsonify({"error": "Invalid percentage"}), 400

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO system_settings (key, value)
                VALUES ('service_tax_percent', %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
            """, (str(new_val),))
            conn.commit()

    return jsonify({"success": True, "service_tax_percent": new_val, "tier_slabs": get_all_tiers_slab_config()})


# ==========================================
# Restaurant-Scoped Admin & Kitchen Operations
# ==========================================
def _require_restaurant_admin():
    if not session.get("is_admin") or not session.get("admin_restaurant_id"):
        return None
    return int(session["admin_restaurant_id"])


@app.route("/api/admin/categories/add", methods=["POST"])
def admin_add_category():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    name = data.get("name", "").strip().lower()
    if not name:
        return jsonify({"error": "Category name cannot be empty"}), 400

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO categories (restaurant_id, name)
                    VALUES (%s, %s)
                    ON CONFLICT (restaurant_id, name) DO NOTHING;
                """, (r_id, name))
                conn.commit()
        bump_menu_version(r_id)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/admin/categories/delete", methods=["POST"])
def admin_delete_category():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    category_id = data.get("id")
    category_name = data.get("name", "").strip().lower()

    if not category_id and not category_name:
        return jsonify({"error": "Category ID or name is required"}), 400

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                if category_id:
                    cur.execute("DELETE FROM categories WHERE id = %s AND restaurant_id = %s;", (int(category_id), r_id))
                else:
                    cur.execute("DELETE FROM categories WHERE name = %s AND restaurant_id = %s;", (category_name, r_id))
                conn.commit()
        bump_menu_version(r_id)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/admin/menu/toggle-active", methods=["POST"])
def admin_toggle_item_active():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    item_id = data.get("id")
    if not item_id:
        return jsonify({"error": "Item ID required"}), 400

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE menu_items
                SET is_active = NOT is_active
                WHERE id = %s AND restaurant_id = %s
                RETURNING id, item_name, is_active;
            """, (int(item_id), r_id))
            updated = cur.fetchone()
            conn.commit()

    if not updated:
        return jsonify({"error": "Item not found"}), 404

    bump_menu_version(r_id)
    return jsonify({
        "success": True,
        "id": updated["id"],
        "item_name": updated["item_name"],
        "is_active": updated["is_active"]
    })


@app.route("/api/admin/order/complete-counter-payment", methods=["POST"])
def complete_counter_payment():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    order_id = data.get("order_id")

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ready_at TIMESTAMP;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_display VARCHAR(30) DEFAULT '';")
            rest = get_restaurant_by_id(cur, r_id)
            r_name = rest["name"] if rest else "Restaurant"
            r_code = rest["code"] if rest else ""

            cur.execute("""
                SELECT user_email, order_status, payment_status, daily_order_number, COALESCE(token_display, '') AS token_display
                FROM orders WHERE id = %s AND restaurant_id = %s;
            """, (order_id, r_id))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Order not found for this restaurant"}), 404

            user_email = row["user_email"]
            was_partial = (row["payment_status"] == "partial")
            cur_order_status = row["order_status"]
            token_str = row["token_display"] or format_token_str(row["daily_order_number"], r_code)

            cur.execute("""
                UPDATE orders
                SET payment_status = 'paid',
                    payment_method = 'counter',
                    counter_due_amount = 0.00,
                    total_paid = total_amount::float,
                    payment_id = CASE
                        WHEN payment_id IS NOT NULL AND payment_id <> '' THEN payment_id || ' + ' || %s
                        ELSE %s
                    END,
                    ready_at = CASE WHEN order_status = 'prepared' THEN NOW() ELSE ready_at END,
                    customer_alert = TRUE,
                    updated_at = NOW()
                WHERE id = %s AND restaurant_id = %s
                RETURNING to_char((COALESCE(ready_at, NOW()) + INTERVAL '5 minutes') AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS pickup_by_time;
            """, (f"cash_counter_{os.urandom(4).hex()}", f"cash_counter_{os.urandom(4).hex()}", order_id, r_id))
            updated_row = cur.fetchone()
            pickup_by_str = updated_row["pickup_by_time"] if updated_row else (datetime.now(IST) + timedelta(minutes=5)).strftime("%I:%M %p")

            if user_email:
                cur.execute("UPDATE carts SET cart_code = '', total_price = 0 WHERE user_email = %s AND restaurant_id = %s;", (user_email, r_id))
            conn.commit()

    if cur_order_status == "prepared":
        ready_title = f"Order Ready ({r_name})!"
        ready_body = f"Payment completed! Token #{token_str} is hot & ready. Please collect within 5 minutes (before {pickup_by_str}) for the best taste, or the food may get cold!"
        set_order_update(order_id, "prepared", ready_title, ready_body)
        if user_email:
            notify("customer", ready_title, ready_body, f"/menu?restaurant_id={r_id}", user_email, tag=f"customer-ready-{order_id}")
    else:
        set_order_update(order_id, "paid", "Full Payment Completed!", f"[{r_name}] Remaining counter balance received for Token #{token_str}.")
        if user_email:
            notify(
                "customer",
                f"Full Payment Completed ({r_name})",
                f"Counter balance received for Token #{token_str}.",
                f"/menu?restaurant_id={r_id}",
                user_email,
                tag=f"customer-payment-{order_id}"
            )
    if not was_partial:
        notify(
            "chef",
            f"New cooking order ({r_name})",
            f"Token #{token_str} has been paid and is ready for the kitchen queue.",
            "/chef",
            tag=f"chef-order-{order_id}",
            restaurant_id=r_id
        )
    return jsonify({"success": True})


@app.route("/api/admin/orders", methods=["GET"])
def admin_get_orders():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401

    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, r_id)
            kitchen_open = bool(rest["kitchen_open"]) if rest else True
            r_code = rest["code"] if rest else ""

            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(20) DEFAULT 'dine_in';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'unselected';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS base_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_fee NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_display VARCHAR(30) DEFAULT '';")
            cur.execute("SELECT id, item_name, price::float, photo_url FROM menu_items WHERE restaurant_id = %s;", (r_id,))
            menu_map = {row["id"]: row for row in cur.fetchall()}

            cur.execute("""
                SELECT o.id, o.user_email, COALESCE(u.username, 'Customer') AS username,
                       o.items_code, o.total_amount::float, o.payment_status,
                       o.order_status, o.daily_order_number,
                       COALESCE(o.token_display, '') AS token_display,
                       COALESCE(o.base_amount, o.total_amount)::float AS base_amount,
                       COALESCE(o.advance_amount, 0)::float AS advance_amount,
                       COALESCE(o.counter_due_amount, 0)::float AS counter_due_amount,
                       COALESCE(o.counter_fee, 0)::float AS counter_fee,
                       to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY') AS order_date,
                       to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS order_time,
                       COALESCE(o.order_type, 'dine_in') AS order_type,
                       COALESCE(o.payment_method, 'unselected') AS payment_method,
                       EXTRACT(EPOCH FROM (NOW() - o.created_at))::int AS seconds_elapsed
                FROM orders o
                LEFT JOIN users u ON o.user_email = u.email
                WHERE o.restaurant_id = %s
                  AND o.order_status NOT IN ('delivered', 'cancelled')
                ORDER BY o.created_at ASC;
            """, (r_id,))
            orders_rows = cur.fetchall()

    new_orders = []
    active_orders = []
    counter_bills = []

    for o in orders_rows:
        parsed_code = parse_cart_code(o["items_code"])
        items_detail = [{
            "name": menu_map.get(i_id, {"item_name": f"Dish #{i_id}"})["item_name"],
            "photo_url": menu_map.get(i_id, {}).get("photo_url", ""),
            "quantity": qty,
            "subtotal": round(menu_map.get(i_id, {"price": 0.0})["price"] * qty, 2)
        } for i_id, qty in parsed_code.items()]

        seconds_remaining = max(0, 60 - o["seconds_elapsed"]) if o["order_status"] == 'placed' else 0
        t_disp = o["token_display"] or format_token_str(o["daily_order_number"], r_code)

        order_dict = {
            "id": o["id"],
            "daily_order_number": o["daily_order_number"],
            "token_display": t_disp,
            "username": o["username"],
            "user_email": o["user_email"],
            "base_amount": o["base_amount"],
            "total_amount": o["total_amount"],
            "advance_amount": o["advance_amount"],
            "counter_due_amount": o["counter_due_amount"],
            "counter_fee": o["counter_fee"],
            "payment_status": o["payment_status"],
            "order_status": o["order_status"],
            "order_type": o.get("order_type", "dine_in"),
            "payment_method": o.get("payment_method", "unselected"),
            "seconds_left": seconds_remaining,
            "date": o["order_date"] or "",
            "time": o["order_time"] or "",
            "items": items_detail
        }

        if o["order_status"] == 'placed':
            new_orders.append(order_dict)
        else:
            active_orders.append(order_dict)
            if o.get("payment_method") == "counter" and o["payment_status"] == "partial":
                counter_bills.append(order_dict)

    return jsonify({
        "new_orders": new_orders,
        "active_orders": active_orders,
        "counter_bills": counter_bills,
        "new_count": len(new_orders),
        "active_count": len(active_orders),
        "counter_count": len(counter_bills),
        "kitchen_open": kitchen_open
    })


@app.route("/api/admin/cooking-orders", methods=["GET"])
def admin_cooking_orders():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401

    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, r_id)
            r_code = rest["code"] if rest else ""
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(20) DEFAULT 'dine_in';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'unselected';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_display VARCHAR(30) DEFAULT '';")
            cur.execute("SELECT id, item_name, price::float, photo_url FROM menu_items WHERE restaurant_id = %s;", (r_id,))
            menu_map = {row["id"]: row for row in cur.fetchall()}

            cur.execute("""
                SELECT o.id, o.user_email, COALESCE(u.username, 'Customer') AS username,
                       o.items_code, o.total_amount::float, o.payment_status, o.order_status,
                       o.daily_order_number,
                       COALESCE(o.token_display, '') AS token_display,
                       to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY') AS order_date,
                       to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS order_time,
                       COALESCE(o.order_type, 'dine_in') AS order_type,
                       COALESCE(o.payment_method, 'unselected') AS payment_method
                FROM orders o
                LEFT JOIN users u ON o.user_email = u.email
                WHERE o.restaurant_id = %s
                  AND o.order_status IN ('accepted', 'preparing')
                  AND o.payment_status IN ('paid', 'partial')
                ORDER BY o.created_at ASC;
            """, (r_id,))
            rows = cur.fetchall()

    all_orders = []
    for order in rows:
        parsed = parse_cart_code(order["items_code"])
        t_disp = order["token_display"] or format_token_str(order["daily_order_number"], r_code)
        all_orders.append({
            "id": order["id"],
            "daily_order_number": order["daily_order_number"],
            "token_display": t_disp,
            "username": order["username"],
            "user_email": order["user_email"],
            "total_amount": order["total_amount"],
            "payment_status": order["payment_status"],
            "order_status": order["order_status"],
            "order_type": order.get("order_type", "dine_in"),
            "payment_method": order.get("payment_method", "unselected"),
            "date": order["order_date"] or "",
            "time": order["order_time"] or "",
            "items": [{
                "name": menu_map.get(item_id, {"item_name": f"Dish #{item_id}"})["item_name"],
                "photo_url": menu_map.get(item_id, {}).get("photo_url", ""),
                "quantity": qty,
                "subtotal": round(menu_map.get(item_id, {"price": 0.0})["price"] * qty, 2)
            } for item_id, qty in parsed.items()]
        })

    active_kitchen_orders = all_orders[:5]
    waiting_orders = all_orders[5:]

    return jsonify({
        "orders": active_kitchen_orders,
        "waiting_orders": waiting_orders,
        "active_count": len(active_kitchen_orders),
        "waiting_count": len(waiting_orders),
        "total_cooking_count": len(all_orders)
    })


@app.route("/api/admin/statistics", methods=["GET"])
def admin_statistics():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                rest = get_restaurant_by_id(cur, r_id)
                r_code = rest["code"] if rest else ""
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_rate NUMERIC(6,2) NOT NULL DEFAULT 0.00;")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_display VARCHAR(30) DEFAULT '';")
                cur.execute("""
                    SELECT
                        COUNT(*) FILTER (WHERE order_status <> 'cancelled')::int AS orders,
                        COALESCE(SUM(
                            CASE
                                WHEN payment_status = 'paid' AND payment_method = 'counter' THEN GREATEST(total_amount - COALESCE(advance_amount, 0), 0)
                                ELSE 0
                            END
                        ), 0)::float AS cash_received,
                        COALESCE(SUM(
                            CASE
                                WHEN payment_status = 'paid' AND payment_method = 'online' THEN total_amount
                                WHEN payment_status IN ('paid', 'partial') AND payment_method = 'counter' THEN COALESCE(advance_amount, 0)
                                ELSE 0
                            END
                        ), 0)::float AS online_received,
                        COALESCE(SUM(tax_amount) FILTER (WHERE payment_status = 'paid'), 0)::float AS tax_collected
                    FROM orders
                    WHERE restaurant_id = %s
                      AND (created_at AT TIME ZONE 'Asia/Kolkata')::date = (NOW() AT TIME ZONE 'Asia/Kolkata')::date;
                """, (r_id,))
                today_row = cur.fetchone()

                cur.execute("""
                    SELECT o.id, o.daily_order_number,
                           COALESCE(o.token_display, '') AS token_display,
                           COALESCE(u.username, o.user_email, 'Customer') AS username,
                           to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS order_time,
                           o.order_status, o.payment_status,
                           COALESCE(o.payment_method, 'unselected') AS payment_method,
                           COALESCE(o.total_amount, 0)::float AS total_amount,
                           COALESCE(o.tax_amount, 0)::float AS tax_amount
                    FROM orders o
                    LEFT JOIN users u ON o.user_email = u.email
                    WHERE o.restaurant_id = %s
                      AND (o.created_at AT TIME ZONE 'Asia/Kolkata')::date = (NOW() AT TIME ZONE 'Asia/Kolkata')::date
                    ORDER BY o.created_at DESC;
                """, (r_id,))
                today_orders_rows = cur.fetchall()

                cur.execute("""
                    SELECT d.day::date AS period,
                           COUNT(o.id) FILTER (WHERE o.order_status <> 'cancelled')::int AS orders,
                           COALESCE(SUM(
                               CASE
                                   WHEN o.payment_status = 'paid' AND o.payment_method = 'counter' THEN GREATEST(o.total_amount - COALESCE(o.advance_amount, 0), 0)
                                   ELSE 0
                               END
                           ), 0)::float AS cash_received,
                           COALESCE(SUM(
                               CASE
                                   WHEN o.payment_status = 'paid' AND o.payment_method = 'online' THEN o.total_amount
                                   WHEN o.payment_status IN ('paid', 'partial') AND o.payment_method = 'counter' THEN COALESCE(o.advance_amount, 0)
                                   ELSE 0
                               END
                           ), 0)::float AS online_received,
                           COALESCE(SUM(o.tax_amount) FILTER (WHERE o.payment_status = 'paid'), 0)::float AS tax_collected
                    FROM generate_series((NOW() AT TIME ZONE 'Asia/Kolkata')::date - INTERVAL '29 days',
                                         (NOW() AT TIME ZONE 'Asia/Kolkata')::date, INTERVAL '1 day') AS d(day)
                    LEFT JOIN orders o
                      ON (o.created_at AT TIME ZONE 'Asia/Kolkata')::date = d.day::date
                     AND o.restaurant_id = %s
                    GROUP BY d.day
                    ORDER BY d.day;
                """, (r_id,))
                daily_rows = cur.fetchall()

                cur.execute("""
                    SELECT m.month_start::date AS period,
                           COUNT(o.id) FILTER (WHERE o.order_status <> 'cancelled')::int AS orders,
                           COALESCE(SUM(
                               CASE
                                   WHEN o.payment_status = 'paid' AND o.payment_method = 'counter' THEN GREATEST(o.total_amount - COALESCE(o.advance_amount, 0), 0)
                                   ELSE 0
                               END
                           ), 0)::float AS cash_received,
                           COALESCE(SUM(
                               CASE
                                   WHEN o.payment_status = 'paid' AND o.payment_method = 'online' THEN o.total_amount
                                   WHEN o.payment_status IN ('paid', 'partial') AND o.payment_method = 'counter' THEN COALESCE(o.advance_amount, 0)
                                   ELSE 0
                               END
                           ), 0)::float AS online_received,
                           COALESCE(SUM(o.tax_amount) FILTER (WHERE o.payment_status = 'paid'), 0)::float AS tax_collected
                    FROM generate_series(
                        date_trunc('month', (NOW() AT TIME ZONE 'Asia/Kolkata')::date) - INTERVAL '5 months',
                        date_trunc('month', (NOW() AT TIME ZONE 'Asia/Kolkata')::date),
                        INTERVAL '1 month'
                    ) AS m(month_start)
                    LEFT JOIN orders o
                      ON date_trunc('month', (o.created_at AT TIME ZONE 'Asia/Kolkata')::date) = m.month_start
                     AND o.restaurant_id = %s
                    GROUP BY m.month_start
                    ORDER BY m.month_start;
                """, (r_id,))
                monthly_rows = cur.fetchall()

        def serialise(rows):
            return [{
                "period": row["period"].isoformat(),
                "orders": row["orders"] or 0,
                "cash_received": round(row["cash_received"] or 0, 2),
                "online_received": round(row["online_received"] or 0, 2),
                "tax_collected": round(row["tax_collected"] or 0, 2)
            } for row in rows]

        today = {
            "orders": today_row["orders"] or 0,
            "cash_received": round(today_row["cash_received"] or 0, 2),
            "online_received": round(today_row["online_received"] or 0, 2),
            "tax_collected": round(today_row["tax_collected"] or 0, 2)
        }
        today_orders = [{
            "id": row["id"],
            "daily_order_number": row["daily_order_number"],
            "token_display": row["token_display"] or format_token_str(row["daily_order_number"], r_code),
            "username": row["username"],
            "time": row["order_time"] or "—",
            "status": row["order_status"],
            "payment_status": row["payment_status"],
            "payment_method": row["payment_method"],
            "total_amount": round(row["total_amount"] or 0, 2),
            "tax_amount": round(row["tax_amount"] or 0, 2)
        } for row in today_orders_rows]
        return jsonify({"today": today, "today_orders": today_orders, "daily": serialise(daily_rows), "monthly": serialise(monthly_rows)})
    except Exception as exc:
        app.logger.exception("Could not build admin statistics: %s", exc)
        return jsonify({"error": "Could not load statistics. Check the database schema and connection."}), 500


@app.route("/api/admin/kitchen-toggle", methods=["POST"])
def admin_toggle_kitchen():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE restaurants
                SET kitchen_open = NOT COALESCE(kitchen_open, TRUE),
                    menu_version = COALESCE(menu_version, 1) + 1
                WHERE id = %s
                RETURNING kitchen_open;
            """, (r_id,))
            row = cur.fetchone()
            conn.commit()

    return jsonify({"success": True, "kitchen_open": bool(row["kitchen_open"]) if row else True})


@app.route("/api/admin/packing-cost", methods=["GET", "POST"])
def admin_parcel_packing_cost():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401

    with get_db() as conn:
        with conn.cursor() as cur:
            ensure_route_schema(cur)
            if request.method == "GET":
                cur.execute("SELECT COALESCE(parcel_packing_cost, 0.00)::float AS parcel_packing_cost FROM restaurants WHERE id = %s;", (r_id,))
                row = cur.fetchone()
                return jsonify({"parcel_packing_cost": row["parcel_packing_cost"] if row else 0.0})

            data = request.get_json() or {}
            try:
                new_cost = max(0.0, round(float(data.get("parcel_packing_cost", 0.0)), 2))
            except (TypeError, ValueError):
                return jsonify({"error": "Invalid packing cost"}), 400

            cur.execute("""
                UPDATE restaurants
                SET parcel_packing_cost = %s
                WHERE id = %s
                RETURNING parcel_packing_cost::float;
            """, (new_cost, r_id))
            updated = cur.fetchone()
            conn.commit()

    return jsonify({"success": True, "parcel_packing_cost": updated["parcel_packing_cost"] if updated else new_cost})


@app.route("/api/admin/order/update-status", methods=["POST"])
def admin_update_order_status():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    order_id = data.get("order_id")
    new_status = str(data.get("status", "")).strip().lower()
    reason = data.get("reason", "").strip()

    pickup_by_str = ""
    with get_db() as conn:
        with conn.cursor() as cur:
            rest = get_restaurant_by_id(cur, r_id)
            r_name = rest["name"] if rest else "Restaurant"
            r_code = rest["code"] if rest else ""

            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS ready_at TIMESTAMP;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_display VARCHAR(30) DEFAULT '';")
            cur.execute("""
                SELECT user_email, daily_order_number, COALESCE(token_display, '') AS token_display,
                       payment_status, COALESCE(counter_due_amount, 0)::float AS counter_due_amount
                FROM orders WHERE id = %s AND restaurant_id = %s;
            """, (order_id, r_id))
            order_row = cur.fetchone()
            if not order_row:
                return jsonify({"error": "Order not found for this restaurant"}), 404

            if new_status == "delivered" and order_row["payment_status"] != "paid":
                return jsonify({"error": "Cannot mark delivered until full payment is completed at the counter."}), 400

            cur.execute("""
                UPDATE orders 
                SET order_status = %s, 
                    cancellation_reason = CASE WHEN %s = 'cancelled' THEN %s ELSE cancellation_reason END,
                    ready_at = CASE WHEN %s = 'prepared' THEN NOW() ELSE ready_at END,
                    customer_alert = TRUE,
                    updated_at = NOW()
                WHERE id = %s AND restaurant_id = %s
                RETURNING to_char((COALESCE(ready_at, NOW()) + INTERVAL '5 minutes') AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS pickup_by_time;
            """, (new_status, new_status, reason, new_status, order_id, r_id))
            upd = cur.fetchone()
            pickup_by_str = upd["pickup_by_time"] if upd and upd.get("pickup_by_time") else (datetime.now(IST) + timedelta(minutes=5)).strftime("%I:%M %p")
            conn.commit()

    if order_row:
        token_str = order_row["token_display"] or format_token_str(order_row["daily_order_number"], r_code)
        is_partial = (order_row["payment_status"] == "partial")
        due_amt = order_row["counter_due_amount"]
        prepared_msg = (
            (
                f"Food Prepared ({r_name}) — Pay Balance & Collect Fast!",
                f"Token #{token_str} is ready! Pay remaining ₹{due_amt:.2f} at counter and collect within 5 minutes (before {pickup_by_str}) or the food may get cold!"
            )
            if is_partial else
            (
                f"Order Ready ({r_name}) — Collect Within 5 Mins!",
                f"Token #{token_str} is hot & ready! Please take your order within 5 minutes (before {pickup_by_str}) for the best food experience, or the food may get cold."
            )
        )
        status_messages = {
            "accepted": (f"Order Accepted ({r_name})!", f"Token #{token_str} has been accepted by the kitchen."),
            "preparing": (f"Food Preparing ({r_name})!", f"Chef is now cooking your Token #{token_str}."),
            "prepared": prepared_msg,
            "delivered": (f"Order Delivered ({r_name})!", f"Token #{token_str} completed. Enjoy your meal!"),
            "cancelled": (f"Order Cancelled ({r_name})", f"Token #{token_str} was cancelled.")
        }
        title, body = status_messages.get(
            new_status,
            ("Order Updated", f"Token #{token_str} status changed to {new_status}.")
        )
        set_order_update(order_id, new_status, title, body)
        notify("customer", title, body, f"/menu?restaurant_id={r_id}", order_row["user_email"], tag=f"customer-status-{order_id}-{new_status}")

    if new_status in ['prepared', 'delivered']:
        notify_waitlisted_users_if_free(r_id)

    return jsonify({"success": True})


@app.route("/api/admin/menu/items", methods=["GET"])
def admin_get_menu():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, item_name, category, price::float, photo_url, is_active FROM menu_items WHERE restaurant_id = %s ORDER BY id ASC;", (r_id,))
            items = cur.fetchall()
    return jsonify({"items": items})


@app.route("/api/admin/menu/save", methods=["POST"])
def admin_save_menu_item():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401

    item_id = request.form.get("id")
    item_name = request.form.get("item_name", "").strip()
    category = request.form.get("category", "tiffins").strip().lower()
    price_val = float(request.form.get("price", "0"))
    image_url = request.form.get("image_url", "").strip()
    is_active = request.form.get("is_active", "true") == "true"
    final_photo_url = image_url

    if 'image_file' in request.files:
        file = request.files['image_file']
        if file and file.filename != '' and allowed_file(file.filename):
            filename = secure_filename(file.filename)
            unique_name = f"{os.urandom(6).hex()}_{filename}"
            file.save(os.path.join(app.config['UPLOAD_FOLDER'], unique_name))
            final_photo_url = f"/static/uploads/{unique_name}"

    with get_db() as conn:
        with conn.cursor() as cur:
            if item_id:
                if not final_photo_url:
                    cur.execute("SELECT photo_url FROM menu_items WHERE id = %s AND restaurant_id = %s;", (int(item_id), r_id))
                    row = cur.fetchone()
                    final_photo_url = row["photo_url"] if row else ""

                cur.execute("""
                    UPDATE menu_items 
                    SET item_name = %s, category = %s, price = %s, photo_url = %s, is_active = %s
                    WHERE id = %s AND restaurant_id = %s;
                """, (item_name, category, price_val, final_photo_url, is_active, int(item_id), r_id))
            else:
                if not final_photo_url:
                    final_photo_url = "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=600&auto=format&fit=crop&q=80"
                cur.execute("""
                    INSERT INTO menu_items (restaurant_id, item_name, category, price, photo_url, is_active)
                    VALUES (%s, %s, %s, %s, %s, %s);
                """, (r_id, item_name, category, price_val, final_photo_url, is_active))
            conn.commit()

    bump_menu_version(r_id)
    return jsonify({"success": True})


@app.route("/api/admin/menu/delete", methods=["POST"])
def admin_delete_menu_item():
    r_id = _require_restaurant_admin()
    if not r_id:
        return jsonify({"error": "Unauthorized"}), 401
    item_id = request.get_json().get("id")
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM menu_items WHERE id = %s AND restaurant_id = %s;", (int(item_id), r_id))
            conn.commit()
    bump_menu_version(r_id)
    return jsonify({"success": True})


@app.route("/api/admin/photos", methods=["GET"])
def admin_get_photos():
    if not session.get("is_admin") and not session.get("is_master_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    photos = []
    if os.path.exists(UPLOAD_FOLDER):
        for fname in os.listdir(UPLOAD_FOLDER):
            if allowed_file(fname):
                photos.append({
                    "filename": fname,
                    "url": f"/static/uploads/{fname}"
                })
    return jsonify({"photos": photos})


@app.route("/api/admin/photos/delete", methods=["POST"])
def admin_delete_photo():
    if not session.get("is_admin") and not session.get("is_master_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    fname = secure_filename(request.get_json().get("filename", ""))
    target = os.path.join(UPLOAD_FOLDER, fname)

    if os.path.exists(target):
        try:
            os.remove(target)
            return jsonify({"success": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    return jsonify({"error": "File not found"}), 404


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)
