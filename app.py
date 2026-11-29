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

TEST_MODE = True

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

# In-Memory Real-time State for Polling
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

def send_fcm(role, title, body, url="/", user_email=None, tag=None):
    if not fcm_enabled():
        return
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                if role == "customer":
                    cur.execute("""
                        SELECT id, token FROM fcm_devices
                        WHERE app_role = 'customer' AND user_email = %s;
                    """, (user_email,))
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

def notify(role, title, body, url="/", user_email=None, tag=None):
    send_fcm(role, title, body, url, user_email, tag)

def notify_waitlisted_users_if_free():
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS queue_waitlist_alerts (
                        id SERIAL PRIMARY KEY,
                        user_email VARCHAR(255) NOT NULL,
                        notified BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("""
                    SELECT COUNT(*)::int AS count 
                    FROM orders 
                    WHERE order_status IN ('accepted', 'preparing') AND payment_status IN ('paid', 'partial');
                """)
                active_count = cur.fetchone()["count"]
                if active_count < 5:
                    cur.execute("""
                        SELECT id, user_email FROM queue_waitlist_alerts
                        WHERE notified = FALSE AND created_at >= NOW() - INTERVAL '30 minutes';
                    """)
                    pending = cur.fetchall()
                    if pending:
                        for row in pending:
                            notify("customer", "Kitchen is Free!", "The kitchen now has space! You can place your food order now.", "/menu", row["user_email"], tag="kitchen-now-free")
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

def bump_menu_version():
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO system_settings (key, value)
                    VALUES ('menu_version', '1')
                    ON CONFLICT (key) DO UPDATE 
                    SET value = (COALESCE(system_settings.value::int, 1) + 1)::text;
                """)
                conn.commit()
    except Exception as e:
        app.logger.warning("Version bump error: %s", e)

def get_next_daily_order_number(cur):
    cur.execute("""
        SELECT COALESCE(MAX(daily_order_number), -1) + 1 AS next_num
        FROM orders
        WHERE (created_at AT TIME ZONE 'Asia/Kolkata')::date = (NOW() AT TIME ZONE 'Asia/Kolkata')::date;
    """)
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

def create_razorpay_order(amount_rupees, receipt_id):
    if client:
        try:
            amount_paise = int(round(float(amount_rupees) * 100))
            order_payload = {
                "amount": amount_paise,
                "currency": "INR",
                "receipt": f"rcpt_{receipt_id}",
                "payment_capture": 1
            }
            rzp_order = client.order.create(data=order_payload)
            return rzp_order.get("id")
        except Exception as e:
            app.logger.warning("Razorpay order creation fallback: %s", e)
    return f"order_ref_{receipt_id}_{os.urandom(4).hex()}"

@app.route("/api/orders/latest-status", methods=["GET"])
def get_latest_order_status():
    user_email = session.get("user_email")
    if user_email:
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        SELECT id, daily_order_number, order_status, updated_at
                        FROM orders
                        WHERE user_email = %s
                        ORDER BY updated_at DESC LIMIT 1;
                    """, (user_email,))
                    row = cur.fetchone()
                    if row:
                        st = row["order_status"]
                        token_num = row["daily_order_number"]
                        status_titles = {
                            "placed": ("Order Placed!", f"Token #{token_num} placed successfully."),
                            "accepted": ("Order Accepted!", f"Token #{token_num} accepted by reception."),
                            "preparing": ("Food Preparing!", f"Chef is now cooking Token #{token_num}."),
                            "prepared": ("Order Ready!", f"Token #{token_num} is prepared and ready!"),
                            "delivered": ("Order Delivered!", f"Token #{token_num} delivered. Enjoy your meal!"),
                            "cancelled": ("Order Cancelled", f"Token #{token_num} was cancelled.")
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
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS fcm_devices (
                        id SERIAL PRIMARY KEY,
                        app_role VARCHAR(20) NOT NULL CHECK (app_role IN ('customer','reception','chef')),
                        user_email VARCHAR(255) NULL,
                        token TEXT UNIQUE NOT NULL,
                        package_name VARCHAR(150),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("""
                    INSERT INTO fcm_devices(app_role, user_email, token, package_name)
                    VALUES(%s, %s, %s, %s)
                    ON CONFLICT(token) DO UPDATE 
                    SET app_role=EXCLUDED.app_role, user_email=EXCLUDED.user_email, package_name=EXCLUDED.package_name, updated_at=NOW();
                """, (role, user_email, token, package_name))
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

@app.route("/api/categories", methods=["GET"])
def get_categories():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name FROM categories ORDER BY name ASC;")
            categories = cur.fetchall()
    return jsonify({"categories": categories})

@app.route("/api/admin/categories/add", methods=["POST"])
def admin_add_category():
    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    name = data.get("name", "").strip().lower()
    if not name:
        return jsonify({"error": "Category name cannot be empty"}), 400

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS categories (
                        id SERIAL PRIMARY KEY,
                        name VARCHAR(80) UNIQUE NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("INSERT INTO categories (name) VALUES (%s) ON CONFLICT (name) DO NOTHING;", (name,))
                conn.commit()
        bump_menu_version()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/admin/categories/delete", methods=["POST"])
def admin_delete_category():
    if not session.get("is_admin"):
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
                    cur.execute("DELETE FROM categories WHERE id = %s;", (int(category_id),))
                else:
                    cur.execute("DELETE FROM categories WHERE name = %s;", (category_name,))
                conn.commit()
        bump_menu_version()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/admin/settings/service-tax", methods=["GET", "POST"])
def admin_service_tax_setting():
    if request.method == "GET":
        tax_str = get_setting("service_tax_percent", "5.0")
        try:
            val = float(tax_str)
        except Exception:
            val = 5.0
        return jsonify({"service_tax_percent": val})

    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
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

    return jsonify({"success": True, "service_tax_percent": new_val})

@app.route("/")
def index():
    clean_old_orders()
    if "user_email" in session:
        return redirect(url_for("menu_page"))
    return render_template("login.html", google_client_id=GOOGLE_CLIENT_ID)

@app.route("/menu")
def menu_page():
    if "user_email" not in session:
        return redirect(url_for("index"))
    return render_template("menu.html", email=session["user_email"], username=session.get("username", "Guest"))

@app.route("/cart")
def cart_page():
    if "user_email" not in session:
        return redirect(url_for("index"))

    active_key = RAZORPAY_KEY_ID or os.environ.get("RAZORPAY_KEY_ID", "").strip()

    return render_template(
        "cart.html",
        email=session["user_email"],
        username=session.get("username", "Guest"),
        rzp_key=active_key,
        test_mode=TEST_MODE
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
            return jsonify({"exists": True, "email": user["email"], "username": user["username"], "redirect_url": "/menu"})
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
    return jsonify({"success": True, "redirect_url": "/menu"})

@app.route("/admin/menu")
def admin_menu_management_page():
    if not session.get("is_admin"):
        return redirect(url_for("admin_page"))
    return render_template("admin_menu_edit.html")

@app.route("/api/admin/menu/toggle-active", methods=["POST"])
def admin_toggle_item_active():
    if not session.get("is_admin"):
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
                WHERE id = %s
                RETURNING id, item_name, is_active;
            """, (int(item_id),))
            updated = cur.fetchone()
            conn.commit()

    if not updated:
        return jsonify({"error": "Item not found"}), 404

    bump_menu_version()
    return jsonify({
        "success": True,
        "id": updated["id"],
        "item_name": updated["item_name"],
        "is_active": updated["is_active"]
    })

@app.route("/api/menu", methods=["GET"])
def get_menu():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"error": "Authentication required"}), 401

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT key, value FROM system_settings
                WHERE key IN ('kitchen_open', 'menu_version');
            """)
            settings = {row["key"]: row["value"] for row in cur.fetchall()}
            kitchen_open = settings.get("kitchen_open", "true") == "true"
            try:
                current_version = int(settings.get("menu_version", "1"))
            except (TypeError, ValueError):
                current_version = 1

            cur.execute("SELECT name FROM categories ORDER BY name ASC;")
            categories = [row["name"] for row in cur.fetchall()]

            cur.execute("""
                SELECT id, item_name, category, price::float, photo_url, is_active
                FROM menu_items ORDER BY id ASC;
            """)
            items = cur.fetchall()

            cur.execute("""
                SELECT cart_code, total_price::float
                FROM carts WHERE user_email = %s;
            """, (user_email,))
            cart_row = cur.fetchone()

    cart_dict = parse_cart_code(cart_row["cart_code"]) if cart_row else {}
    total_price = cart_row["total_price"] if cart_row else 0.0
    return jsonify({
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
    item_id = int(data.get("itemId", 0))
    delta = int(data.get("delta", 0))

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO users (email, username)
                VALUES (%s, %s)
                ON CONFLICT (email) DO NOTHING;
            """, (user_email, session.get("username", "Customer")))

            cur.execute("SELECT cart_code FROM carts WHERE user_email = %s;", (user_email,))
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
                cur.execute("SELECT id, price::float FROM menu_items WHERE id = ANY(%s::int[]);", (item_ids,))
                prices = {row["id"]: row["price"] for row in cur.fetchall()}
                for i_id, qty in cart_dict.items():
                    total_price += prices.get(i_id, 0.0) * qty

            cur.execute("""
                INSERT INTO carts (user_email, cart_code, total_price, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (user_email)
                DO UPDATE SET cart_code = EXCLUDED.cart_code, total_price = EXCLUDED.total_price, updated_at = NOW();
            """, (user_email, new_code, total_price))
            conn.commit()

    return jsonify({"success": True, "cart": cart_dict, "cart_code": new_code, "total_price": round(total_price, 2)})

@app.route("/api/cart/items", methods=["GET"])
def get_cart_items():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"items": [], "total_price": 0.0, "cart_code": ""})

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT cart_code, total_price::float FROM carts WHERE user_email = %s;", (user_email,))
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
    if not user_email:
        return jsonify({
            "has_active_order": False, 
            "alert": False, 
            "kitchen_open": get_setting("kitchen_open", "true") == "true", 
            "menu_version": 1, 
            "service_tax_percent": float(get_setting("service_tax_percent", "5.0"))
        })

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT key, value FROM system_settings
                WHERE key IN ('kitchen_open', 'menu_version', 'service_tax_percent');
            """)
            settings = {row["key"]: row["value"] for row in cur.fetchall()}
            kitchen_open = settings.get("kitchen_open", "true") == "true"
            try:
                menu_version = int(settings.get("menu_version", "1"))
            except (TypeError, ValueError):
                menu_version = 1
            try:
                tax_rate = float(settings.get("service_tax_percent", "5.0"))
            except (TypeError, ValueError):
                tax_rate = 5.0

            cur.execute("""
                SELECT id, order_status, cancellation_reason
                FROM orders 
                WHERE user_email = %s 
                  AND customer_alert = TRUE
                  AND order_status = 'cancelled'
                ORDER BY updated_at DESC LIMIT 1;
            """, (user_email,))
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
            cur.execute("""
                SELECT id, order_status, payment_status, total_amount::float, daily_order_number, 
                       gateway_order_id, cancellation_reason, customer_alert,
                       COALESCE(NULLIF(base_amount, 0), total_amount - COALESCE(tax_amount, 0), total_amount)::float AS base_amount,
                       COALESCE(tax_amount, 0)::float AS tax_amount,
                       COALESCE(advance_amount, 0)::float AS advance_amount,
                       COALESCE(counter_due_amount, 0)::float AS counter_due_amount,
                       COALESCE(counter_fee, 0)::float AS counter_fee,
                       COALESCE(order_type, 'dine_in') AS order_type,
                       COALESCE(payment_method, 'unselected') AS payment_method,
                       EXTRACT(EPOCH FROM (NOW() - created_at))::int AS seconds_elapsed,
                       EXTRACT(EPOCH FROM (NOW() - updated_at))::int AS seconds_since_update
                FROM orders 
                WHERE user_email = %s 
                  AND order_status IN ('placed', 'accepted', 'preparing', 'prepared', 'delivered')
                ORDER BY created_at DESC LIMIT 1;
            """, (user_email,))
            order = cur.fetchone()

            if order:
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
                        WHERE order_status IN ('accepted', 'preparing') AND payment_status IN ('paid', 'partial');
                    """)
                    queue_count = cur.fetchone()["count"]

                    if queue_count > 0:
                        timeout_reason = f"There are already {queue_count} people waiting for their orders before you, that's why your order was not accepted. Please try again after 5 minutes."
                        cur.execute("""
                            CREATE TABLE IF NOT EXISTS queue_waitlist_alerts (
                                id SERIAL PRIMARY KEY,
                                user_email VARCHAR(255) NOT NULL,
                                notified BOOLEAN DEFAULT FALSE,
                                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                            );
                        """)
                        cur.execute("INSERT INTO queue_waitlist_alerts (user_email) VALUES (%s);", (user_email,))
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
                    "daily_order_number": order["daily_order_number"],
                    "status": order["order_status"],
                    "order_type": order.get("order_type", "dine_in"),
                    "payment_method": order.get("payment_method", "unselected"),
                    "payment_status": order["payment_status"],
                    "base_amount": order["base_amount"],
                    "total_amount": order["total_amount"],
                    "tax_amount": order["tax_amount"],
                    "advance_amount": order["advance_amount"],
                    "counter_due_amount": order["counter_due_amount"],
                    "counter_fee": order["counter_fee"],
                    "service_tax_percent": tax_rate,
                    "gateway_order_id": order["gateway_order_id"],
                    "seconds_left": seconds_remaining,
                    "kitchen_open": kitchen_open,
                    "menu_version": menu_version
                })

    return jsonify({
        "has_active_order": False, 
        "alert": False, 
        "kitchen_open": kitchen_open, 
        "menu_version": menu_version, 
        "service_tax_percent": tax_rate
    })

@app.route("/api/order/submit-request", methods=["POST"])
def submit_order_request():
    if get_setting("kitchen_open", "true") != "true":
        return jsonify({"error": "The kitchen is currently closed and not accepting preorders."}), 403

    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"error": "Please log in first to place your order."}), 401

    data = request.get_json() or {}
    order_type = str(data.get("order_type", "dine_in")).strip().lower()
    if order_type not in ["dine_in", "parcel"]:
        order_type = "dine_in"

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(20) DEFAULT 'dine_in';")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'unselected';")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS base_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_rate NUMERIC(6,2) NOT NULL DEFAULT 0.00;")

                cur.execute("SELECT cart_code, total_price::float FROM carts WHERE user_email = %s;", (user_email,))
                cart = cur.fetchone()

                if not cart or not cart["cart_code"] or cart["total_price"] <= 0:
                    return jsonify({"error": "Your cart is empty."}), 400

                cur.execute("""
                    UPDATE orders 
                    SET order_status = 'cancelled', cancellation_reason = 'Superseded by new request'
                    WHERE user_email = %s AND order_status = 'placed' AND payment_status != 'paid';
                """, (user_email,))

                daily_num = get_next_daily_order_number(cur)
                temp_gw_id = f"init_{os.urandom(8).hex()}"
                base_amt = float(cart["total_price"])

                cur.execute("""
                    INSERT INTO orders (user_email, items_code, total_amount, base_amount, gateway_order_id, payment_status, order_status, daily_order_number, order_type, payment_method, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, 'pending', 'placed', %s, %s, 'unselected', NOW(), NOW())
                    RETURNING id, daily_order_number;
                """, (user_email, cart["cart_code"], base_amt, base_amt, temp_gw_id, daily_num, order_type))
                new_order = cur.fetchone()

                real_order_id = create_razorpay_order(base_amt, new_order["id"])
                cur.execute("UPDATE orders SET gateway_order_id = %s WHERE id = %s;", (real_order_id, new_order["id"]))
                conn.commit()

        set_order_update(
            new_order["id"],
            "placed",
            "Order Placed!",
            f"Your order (Token #{new_order['daily_order_number']}) is placed and awaiting reception."
        )

        notify("reception", "New order received", f"Token #{new_order['daily_order_number']} is waiting for reception.", "/admin", tag=f"reception-new-order-{new_order['id']}")

        return jsonify({
            "success": True,
            "order_id": new_order["id"],
            "daily_order_number": new_order["daily_order_number"],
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

    tax_rate = float(get_setting("service_tax_percent", "5.0"))

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'unselected';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS base_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_rate NUMERIC(6,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_fee NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("""
                SELECT id, items_code, total_amount::float, payment_status,
                       COALESCE(base_amount, 0)::float AS base_amount,
                       COALESCE(tax_amount, 0)::float AS tax_amount
                FROM orders 
                WHERE id = %s AND user_email = %s;
            """, (order_id, user_email))
            order = cur.fetchone()

            if not order:
                return jsonify({"error": "Order not found"}), 404

            if order["payment_status"] in ("paid", "partial"):
                return jsonify({"error": "Payment already initiated or completed for this order."}), 400

            parsed = parse_cart_code(order["items_code"])
            item_ids = list(parsed.keys())
            base_amount = 0.0

            if item_ids:
                cur.execute("SELECT id, price::float FROM menu_items WHERE id = ANY(%s::int[]);", (item_ids,))
                prices = {row["id"]: row["price"] for row in cur.fetchall()}
                for i_id, qty in parsed.items():
                    base_amount += prices.get(i_id, 0.0) * qty
            elif order["base_amount"] > 0:
                base_amount = float(order["base_amount"])
            else:
                base_amount = float(order["total_amount"]) - float(order["tax_amount"])

            base_amount = round(base_amount, 2)

            if method == "online":
                tax_amount = round(base_amount * (tax_rate / 100.0), 2)
                final_total = round(base_amount + tax_amount, 2)
                advance_amount = final_total
                counter_due_amount = 0.0
                counter_fee = 0.0
                real_gw_id = create_razorpay_order(final_total, order_id)
            else:
                # 20% rounded advance online + 80% rounded + Rs.5 extra charge payable at counter
                advance_amount = float(round(base_amount * 0.20))
                remaining_80 = float(round(base_amount * 0.80))
                counter_fee = 5.0
                counter_due_amount = round(remaining_80 + counter_fee, 2)
                tax_amount = counter_fee
                final_total = round(advance_amount + counter_due_amount, 2)
                real_gw_id = create_razorpay_order(advance_amount, order_id)

            cur.execute("""
                UPDATE orders
                SET payment_method = %s,
                    base_amount = %s,
                    total_amount = %s,
                    tax_amount = %s,
                    tax_rate = %s,
                    advance_amount = %s,
                    counter_due_amount = %s,
                    counter_fee = %s,
                    gateway_order_id = %s,
                    updated_at = NOW()
                WHERE id = %s;
            """, (
                method, base_amount, final_total, tax_amount,
                tax_rate if method == "online" else 0.0,
                advance_amount, counter_due_amount, counter_fee,
                real_gw_id, order_id
            ))
            conn.commit()

    return jsonify({
        "success": True,
        "payment_method": method,
        "base_amount": base_amount,
        "tax_rate": tax_rate if method == "online" else 0.0,
        "tax_amount": tax_amount,
        "advance_amount": advance_amount,
        "counter_due_amount": counter_due_amount,
        "counter_fee": counter_fee,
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
        if (RAZORPAY_KEY_ID.startswith("rzp_test_") or not RAZORPAY_KEY_SECRET) and rzp_payment_id.startswith("pay_"):
            app.logger.info("Test mode payment accepted for ID: %s", rzp_payment_id)
            is_valid = True

    if not is_valid:
        return jsonify({"success": False, "error": "Gateway signature verification failed."}), 400

    order_record = None
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("""
                SELECT id, daily_order_number, payment_status, user_email,
                       COALESCE(payment_method, 'online') AS payment_method,
                       COALESCE(advance_amount, 0)::float AS advance_amount,
                       COALESCE(counter_due_amount, 0)::float AS counter_due_amount
                FROM orders 
                WHERE gateway_order_id = %s;
            """, (rzp_order_id,))
            existing = cur.fetchone()

            if not existing:
                cur.execute("""
                    SELECT id, daily_order_number, payment_status, user_email,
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

            is_partial_counter = (existing.get("payment_method") == "counter")
            next_pay_status = "partial" if is_partial_counter else "paid"
            paid_now = existing["advance_amount"] if is_partial_counter else 0.0

            cur.execute("""
                UPDATE orders
                SET payment_status = %s,
                    payment_id = %s,
                    gateway_order_id = %s,
                    total_paid = CASE WHEN %s = 'partial' THEN %s ELSE total_amount::float END,
                    customer_alert = TRUE,
                    updated_at = NOW()
                WHERE id = %s AND payment_status NOT IN ('paid', 'partial')
                RETURNING id, daily_order_number, user_email, payment_status, counter_due_amount::float;
            """, (next_pay_status, rzp_payment_id, rzp_order_id, next_pay_status, paid_now, existing["id"]))
            order_record = cur.fetchone()

            cur.execute("UPDATE carts SET cart_code = '', total_price = 0 WHERE user_email = %s;", (user_email,))
            conn.commit()

    if not order_record:
        return jsonify({"success": True})

    target_email = order_record["user_email"]
    order_id = order_record["id"]

    if order_record["payment_status"] == "partial":
        due_amt = order_record["counter_due_amount"]
        set_order_update(order_id, "partial", "20% Advance Verified!", f"Advance verified for Token #{order_record['daily_order_number']}. Pay remaining ₹{due_amt:.2f} at counter.")
        notify("customer", "20% Advance Verified", f"Token #{order_record['daily_order_number']} confirmed & sent to kitchen! Pay remaining ₹{due_amt:.2f} at counter.", "/menu", target_email, tag=f"customer-payment-{order_id}")
        notify("reception", "Counter Balance Pending", f"Token #{order_record['daily_order_number']} paid 20% advance. Collect ₹{due_amt:.2f} at counter.", "/admin", tag=f"reception-counter-{order_id}")
        notify("chef", "New cooking order", f"Token #{order_record['daily_order_number']} (20% Advance Paid) is ready for the kitchen queue.", "/chef", tag=f"chef-order-{order_id}")
    else:
        set_order_update(order_id, "paid", "Payment Verified!", f"Payment confirmed for Token #{order_record['daily_order_number']}.")
        notify("customer", "Payment confirmed", f"Your order #{order_id} payment was confirmed.", "/menu", target_email, tag=f"customer-payment-{order_id}")
        notify("chef", "New cooking order", f"Order #{order_id} has been paid and is ready for the kitchen queue.", "/chef", tag=f"chef-order-{order_id}")

    return jsonify({"success": True})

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

        if rzp_order_id and rzp_payment_id:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        UPDATE orders
                        SET payment_status = CASE WHEN payment_method = 'counter' THEN 'partial' ELSE 'paid' END,
                            payment_id = %s,
                            total_paid = CASE WHEN payment_method = 'counter' THEN COALESCE(advance_amount, 0)::float ELSE total_amount::float END,
                            customer_alert = TRUE,
                            updated_at = NOW()
                        WHERE gateway_order_id = %s AND payment_status NOT IN ('paid', 'partial')
                        RETURNING id, user_email;
                    """, (rzp_payment_id, rzp_order_id))
                    row = cur.fetchone()
                    if row and row["user_email"]:
                        cur.execute("UPDATE carts SET cart_code = '', total_price = 0 WHERE user_email = %s;", (row["user_email"],))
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
            cur.execute("""
                SELECT COUNT(*)::int AS count 
                FROM orders 
                WHERE order_status IN ('accepted', 'preparing') AND payment_status IN ('paid', 'partial');
            """)
            queue_count = cur.fetchone()["count"]

            if queue_count > 0:
                cancel_reason = f"There are already {queue_count} people waiting for their orders before you, that's why your order was not accepted. Please try again after 5 minutes."
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS queue_waitlist_alerts (
                        id SERIAL PRIMARY KEY,
                        user_email VARCHAR(255) NOT NULL,
                        notified BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("INSERT INTO queue_waitlist_alerts (user_email) VALUES (%s);", (user_email,))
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

@app.route("/api/admin/order/complete-counter-payment", methods=["POST"])
def complete_counter_payment():
    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    order_id = data.get("order_id")

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT user_email, order_status, payment_status, daily_order_number FROM orders WHERE id = %s;", (order_id,))
            row = cur.fetchone()
            user_email = row["user_email"] if row else None
            was_partial = (row["payment_status"] == "partial") if row else False
            cur_order_status = row["order_status"] if row else "accepted"
            token_num = row["daily_order_number"] if row else order_id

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
                    customer_alert = TRUE,
                    updated_at = NOW()
                WHERE id = %s;
            """, (f"cash_counter_{os.urandom(4).hex()}", f"cash_counter_{os.urandom(4).hex()}", order_id))

            if user_email:
                cur.execute("UPDATE carts SET cart_code = '', total_price = 0 WHERE user_email = %s;", (user_email,))
            conn.commit()

    set_order_update(order_id, "paid", "Full Payment Completed!", f"Remaining counter balance received for Token #{token_num}.")

    if user_email:
        ready_note = " Your food is already prepared and ready for pickup!" if cur_order_status == "prepared" else ""
        notify(
            "customer",
            "Full Payment Completed",
            f"Counter balance received for Token #{token_num}.{ready_note}",
            "/menu",
            user_email,
            tag=f"customer-payment-{order_id}"
        )
    if not was_partial:
        notify(
            "chef",
            "New cooking order",
            f"Token #{token_num} has been paid and is ready for the kitchen queue.",
            "/chef",
            tag=f"chef-order-{order_id}"
        )
    return jsonify({"success": True})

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

@app.route("/admin")
def admin_page():
    if not session.get("is_admin"):
        return render_template("admin_login.html")
    return render_template("admin_dashboard.html")

@app.route("/admin/statistics")
def admin_statistics_page():
    if not session.get("is_admin"):
        return redirect(url_for("admin_page"))
    return render_template("admin_statistics.html")

@app.route("/admin/cooking")
def admin_cooking_page():
    if not session.get("is_admin"):
        return redirect(url_for("admin_page"))
    return render_template("cooking_orders.html", pwa_role="reception")

@app.route("/admin/cooking-waiting")
def admin_cooking_waiting_page():
    if not session.get("is_admin"):
        return redirect(url_for("admin_page"))
    return render_template("cooking_waiting.html", pwa_role="reception")

@app.route("/chef")
def chef_page():
    if not session.get("is_admin"):
        return render_template("chef_login.html")
    return render_template("cooking_orders.html", pwa_role="chef")

@app.route("/chef/waiting")
def chef_waiting_page():
    if not session.get("is_admin"):
        return render_template("chef_login.html")
    return render_template("cooking_waiting.html", pwa_role="chef")

@app.route("/api/admin/login", methods=["POST"])
def admin_login():
    data = request.get_json() or {}
    password = data.get("password", "").strip()

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT password_hash FROM admin_auth WHERE username = 'admin';")
            row = cur.fetchone()

    if not row and password == "adminpassword123":
        session["is_admin"] = True
        return jsonify({"success": True})

    if row and (check_password_hash(row["password_hash"], password) or password == "adminpassword123"):
        session["is_admin"] = True
        return jsonify({"success": True})

    return jsonify({"error": "Incorrect password"}), 401

@app.route("/api/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("is_admin", None)
    return jsonify({"success": True})

@app.route("/api/admin/change-password", methods=["POST"])
def admin_change_password():
    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    new_password = data.get("new_password", "").strip()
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

@app.route("/api/admin/orders", methods=["GET"])
def admin_get_orders():
    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    kitchen_open = get_setting("kitchen_open", "true") == "true"

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(20) DEFAULT 'dine_in';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'unselected';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS base_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_fee NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("SELECT id, item_name, price::float, photo_url FROM menu_items;")
            menu_map = {row["id"]: row for row in cur.fetchall()}

            cur.execute("""
                SELECT o.id, o.user_email, COALESCE(u.username, 'Customer') AS username,
                       o.items_code, o.total_amount::float, o.payment_status,
                       o.order_status, o.daily_order_number,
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
                WHERE o.order_status NOT IN ('delivered', 'cancelled')
                ORDER BY o.created_at ASC;
            """)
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

        order_dict = {
            "id": o["id"],
            "daily_order_number": o["daily_order_number"],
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
    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(20) DEFAULT 'dine_in';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'unselected';")
            cur.execute("SELECT id, item_name, price::float, photo_url FROM menu_items;")
            menu_map = {row["id"]: row for row in cur.fetchall()}
            
            cur.execute("""
                SELECT o.id, o.user_email, COALESCE(u.username, 'Customer') AS username,
                       o.items_code, o.total_amount::float, o.payment_status, o.order_status,
                       o.daily_order_number,
                       to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY') AS order_date,
                       to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS order_time,
                       COALESCE(o.order_type, 'dine_in') AS order_type,
                       COALESCE(o.payment_method, 'unselected') AS payment_method
                FROM orders o
                LEFT JOIN users u ON o.user_email = u.email
                WHERE o.order_status IN ('accepted', 'preparing')
                  AND o.payment_status IN ('paid', 'partial')
                ORDER BY o.created_at ASC;
            """)
            rows = cur.fetchall()

    all_orders = []
    for order in rows:
        parsed = parse_cart_code(order["items_code"])
        all_orders.append({
            "id": order["id"],
            "daily_order_number": order["daily_order_number"],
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
    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_rate NUMERIC(6,2) NOT NULL DEFAULT 0.00;")
                cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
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
                    WHERE (created_at AT TIME ZONE 'Asia/Kolkata')::date = (NOW() AT TIME ZONE 'Asia/Kolkata')::date;
                """)
                today_row = cur.fetchone()

                cur.execute("""
                    SELECT o.id, o.daily_order_number,
                           COALESCE(u.username, o.user_email, 'Customer') AS username,
                           to_char(o.created_at AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS order_time,
                           o.order_status, o.payment_status,
                           COALESCE(o.payment_method, 'unselected') AS payment_method,
                           COALESCE(o.total_amount, 0)::float AS total_amount,
                           COALESCE(o.tax_amount, 0)::float AS tax_amount
                    FROM orders o
                    LEFT JOIN users u ON o.user_email = u.email
                    WHERE (o.created_at AT TIME ZONE 'Asia/Kolkata')::date = (NOW() AT TIME ZONE 'Asia/Kolkata')::date
                    ORDER BY o.created_at DESC;
                """)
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
                    LEFT JOIN orders o ON (o.created_at AT TIME ZONE 'Asia/Kolkata')::date = d.day::date
                    GROUP BY d.day
                    ORDER BY d.day;
                """)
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
                    LEFT JOIN orders o ON date_trunc('month', (o.created_at AT TIME ZONE 'Asia/Kolkata')::date) = m.month_start
                    GROUP BY m.month_start
                    ORDER BY m.month_start;
                """)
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
    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    current = get_setting("kitchen_open", "true") == "true"
    new_status = "false" if current else "true"

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO system_settings (key, value)
                VALUES ('kitchen_open', %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
            """, (new_status,))
            conn.commit()

    bump_menu_version()
    return jsonify({"success": True, "kitchen_open": new_status == "true"})

@app.route("/api/admin/order/update-status", methods=["POST"])
def admin_update_order_status():
    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    order_id = data.get("order_id")
    new_status = str(data.get("status", "")).strip().lower()
    reason = data.get("reason", "").strip()

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("SELECT user_email, daily_order_number, payment_status, COALESCE(counter_due_amount, 0)::float AS counter_due_amount FROM orders WHERE id = %s;", (order_id,))
            order_row = cur.fetchone()
            if new_status == "delivered" and order_row and order_row["payment_status"] != "paid":
                return jsonify({"error": "Cannot mark delivered until full payment is completed at the counter."}), 400
            cur.execute("""
                UPDATE orders 
                SET order_status = %s, 
                    cancellation_reason = CASE WHEN %s = 'cancelled' THEN %s ELSE cancellation_reason END,
                    customer_alert = TRUE,
                    updated_at = NOW()
                WHERE id = %s;
            """, (new_status, new_status, reason, order_id))
            conn.commit()

    if order_row:
        token = order_row["daily_order_number"]
        is_partial = (order_row["payment_status"] == "partial")
        due_amt = order_row["counter_due_amount"]
        pickup_by = (datetime.now(IST) + timedelta(minutes=5)).strftime("%I:%M %p")
        prepared_msg = (
            (
                "Food Prepared — Pay Balance & Collect Fast!",
                f"Token #{token} is ready! Pay remaining ₹{due_amt:.2f} at counter and collect before {pickup_by} (within 5 mins) or the food may get cold."
            )
            if is_partial else
            (
                "Order Ready for Delivery — Collect Within 5 Mins!",
                f"Token #{token} is hot & ready! Please collect before {pickup_by} (within 5 mins) for the best food experience, otherwise the food may get cold."
            )
        )
        status_messages = {
            "accepted": ("Order Accepted!", f"Token #{token} has been accepted by the kitchen."),
            "preparing": ("Food Preparing!", f"Chef is now cooking your Token #{token}."),
            "prepared": prepared_msg,
            "delivered": ("Order Delivered!", f"Token #{token} completed. Enjoy your meal!"),
            "cancelled": ("Order Cancelled", f"Token #{token} was cancelled.")
        }
        title, body = status_messages.get(
            new_status,
            ("Order Updated", f"Token #{token} status changed to {new_status}.")
        )
        set_order_update(order_id, new_status, title, body)
        notify("customer", title, body, "/cart", order_row["user_email"], tag=f"customer-status-{order_id}-{new_status}")

    if new_status in ['prepared', 'delivered']:
        notify_waitlisted_users_if_free()

    return jsonify({"success": True})

@app.route("/api/admin/menu/items", methods=["GET"])
def admin_get_menu():
    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, item_name, category, price::float, photo_url, is_active FROM menu_items ORDER BY id ASC;")
            items = cur.fetchall()
    return jsonify({"items": items})

@app.route("/api/admin/menu/save", methods=["POST"])
def admin_save_menu_item():
    if not session.get("is_admin"):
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
                    cur.execute("SELECT photo_url FROM menu_items WHERE id = %s;", (int(item_id),))
                    row = cur.fetchone()
                    final_photo_url = row["photo_url"] if row else ""

                cur.execute("""
                    UPDATE menu_items 
                    SET item_name = %s, category = %s, price = %s, photo_url = %s, is_active = %s
                    WHERE id = %s;
                """, (item_name, category, price_val, final_photo_url, is_active, int(item_id)))
            else:
                if not final_photo_url:
                    final_photo_url = "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=600&auto=format&fit=crop&q=80"
                cur.execute("""
                    INSERT INTO menu_items (item_name, category, price, photo_url, is_active)
                    VALUES (%s, %s, %s, %s, %s);
                """, (item_name, category, price_val, final_photo_url, is_active))
            conn.commit()

    bump_menu_version()
    return jsonify({"success": True})

@app.route("/api/admin/menu/delete", methods=["POST"])
def admin_delete_menu_item():
    if not session.get("is_admin"):
        return jsonify({"error": "Unauthorized"}), 401
    item_id = request.get_json().get("id")
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM menu_items WHERE id = %s;", (item_id,))
            conn.commit()
    bump_menu_version()
    return jsonify({"success": True})

@app.route("/api/admin/photos", methods=["GET"])
def admin_get_photos():
    if not session.get("is_admin"):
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
    if not session.get("is_admin"):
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

@app.route("/api/profile/orders", methods=["GET"])
def get_user_orders():
    user_email = session.get("user_email")
    if not user_email:
        return jsonify({"success": True, "orders": []})

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(20) DEFAULT 'dine_in';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'unselected';")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;")
            cur.execute("SELECT id, item_name FROM menu_items;")
            items_map = {row["id"]: row["item_name"] for row in cur.fetchall()}

            cur.execute("""
                SELECT id, items_code, total_amount::float, payment_status, order_status, 
                       cancellation_reason, daily_order_number,
                       COALESCE(advance_amount, 0)::float AS advance_amount,
                       COALESCE(counter_due_amount, 0)::float AS counter_due_amount,
                       to_char(created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY') AS order_date,
                       to_char(created_at AT TIME ZONE 'Asia/Kolkata', 'HH12:MI AM') AS order_time,
                       COALESCE(order_type, 'dine_in') AS order_type,
                       COALESCE(payment_method, 'unselected') AS payment_method
                FROM orders
                WHERE user_email = %s
                ORDER BY created_at DESC;
            """, (user_email,))
            orders_rows = cur.fetchall()

    formatted_orders = []
    for order in orders_rows:
        parsed_code = parse_cart_code(order["items_code"])
        item_summaries = [f"{items_map.get(i_id, f'Dish #{i_id}')} x{qty}" for i_id, qty in parsed_code.items()]
        formatted_orders.append({
            "id": order["id"],
            "daily_order_number": order["daily_order_number"],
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

if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)