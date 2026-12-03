-- ==========================================
-- 1. Users Table
-- ==========================================
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    email VARCHAR(255) UNIQUE NOT NULL,
    username VARCHAR(100) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);

-- ==========================================
-- 1B. Restaurants Table (Multi-Restaurant Support)
-- ==========================================
CREATE TABLE IF NOT EXISTS restaurants (
    id SERIAL PRIMARY KEY,
    name VARCHAR(150) NOT NULL,
    code VARCHAR(10) UNIQUE NOT NULL,            -- 3-character code e.g. 'GPH' -> Token #0GPH
    description TEXT DEFAULT '',
    photo_url TEXT DEFAULT '',
    password_hash VARCHAR(255) NOT NULL,
    kitchen_open BOOLEAN DEFAULT TRUE,
    menu_version INT DEFAULT 1,
    is_active BOOLEAN DEFAULT TRUE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Seed default restaurant (Grand Palace Hotel | Code: GPH | Pass: restaurant123)
INSERT INTO restaurants (id, name, code, description, photo_url, password_hash, kitchen_open, menu_version, is_active)
VALUES (
    1,
    'Grand Palace Hotel',
    'GPH',
    'Authentic South Indian tiffins, royal biryani meals & quick bites.',
    'https://images.unsplash.com/photo-1517248135467-4c7edcad34c4?w=800&auto=format&fit=crop&q=80',
    'scrypt:32768:8:1$K5jL796Z5H7VwHwA$a48b30ce379b360566370bb03cb8eeae4a1be9989fe943be1772fe2440ea9d885a08fb6f595f039bb38ff8e5d0f1eb7c8a6669fcf78c3c1bcce2ad3203f707f1',
    TRUE,
    1,
    TRUE
)
ON CONFLICT (id) DO NOTHING;

SELECT setval('restaurants_id_seq', (SELECT COALESCE(MAX(id), 1) FROM restaurants));

-- ==========================================
-- 2. Menu Items Table
-- ==========================================
CREATE TABLE IF NOT EXISTS menu_items (
    id SERIAL PRIMARY KEY,
    restaurant_id INT NOT NULL DEFAULT 1 REFERENCES restaurants(id) ON DELETE CASCADE,
    item_name VARCHAR(150) NOT NULL,
    category VARCHAR(50) NOT NULL,      -- 'tiffins', 'fast food', 'meals'
    price NUMERIC(10, 2) NOT NULL,
    photo_url TEXT,
    is_active BOOLEAN DEFAULT TRUE,     -- TRUE: Green dot, FALSE: Red dot
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS restaurant_id INT NOT NULL DEFAULT 1;
CREATE INDEX IF NOT EXISTS idx_menu_items_restaurant ON menu_items(restaurant_id);

-- Seed baseline sample menu items for Restaurant #1
INSERT INTO menu_items (id, restaurant_id, item_name, category, price, photo_url, is_active) VALUES
(9, 1, 'Masala Dosa', 'tiffins', 80.00, 'https://images.unsplash.com/photo-1668236543090-82eba5ee5976?w=600&auto=format&fit=crop&q=80', TRUE),
(12, 1, 'Idli Vada Sambar', 'tiffins', 60.00, 'https://images.unsplash.com/photo-1589301760014-d929f3979dbc?w=600&auto=format&fit=crop&q=80', TRUE),
(25, 1, 'Veg Manchurian', 'fast food', 140.00, 'https://images.unsplash.com/photo-1525755662778-989d0524087e?w=600&auto=format&fit=crop&q=80', TRUE),
(31, 1, 'Chicken Burger', 'fast food', 180.00, 'https://images.unsplash.com/photo-1568901346375-23c9450c58cd?w=600&auto=format&fit=crop&q=80', FALSE),
(55, 1, 'Special Thali Meal', 'meals', 220.00, 'https://images.unsplash.com/photo-1610057099443-fde8c4d50f91?w=600&auto=format&fit=crop&q=80', TRUE),
(60, 1, 'Chicken Biryani', 'meals', 260.00, 'https://images.unsplash.com/photo-1563379091339-03b21ab4a4f8?w=600&auto=format&fit=crop&q=80', TRUE)
ON CONFLICT (id) DO NOTHING;

SELECT setval('menu_items_id_seq', (SELECT COALESCE(MAX(id), 1) FROM menu_items));

-- ==========================================
-- 3. Active Carts Table (Separate Cart per User + Restaurant)
-- ==========================================
CREATE TABLE IF NOT EXISTS carts (
    id SERIAL PRIMARY KEY,
    user_email VARCHAR(255) NOT NULL REFERENCES users(email) ON DELETE CASCADE,
    restaurant_id INT NOT NULL DEFAULT 1 REFERENCES restaurants(id) ON DELETE CASCADE,
    cart_code TEXT NOT NULL DEFAULT '',
    total_price NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE carts ADD COLUMN IF NOT EXISTS restaurant_id INT NOT NULL DEFAULT 1;
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'carts_user_email_key' AND conrelid = 'carts'::regclass
    ) THEN
        ALTER TABLE carts DROP CONSTRAINT carts_user_email_key;
    END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS idx_carts_user_restaurant ON carts(user_email, restaurant_id);

-- ==========================================
-- 4. Customer Orders Table
-- ==========================================
CREATE TABLE IF NOT EXISTS orders (
    id SERIAL PRIMARY KEY,
    restaurant_id INT NOT NULL DEFAULT 1 REFERENCES restaurants(id) ON DELETE CASCADE,
    daily_order_number INT DEFAULT 0,
    token_display VARCHAR(30) DEFAULT '',
    user_email VARCHAR(255) NOT NULL REFERENCES users(email) ON DELETE CASCADE,
    items_code TEXT NOT NULL,
    total_amount NUMERIC(10, 2) NOT NULL,
    gateway_order_id VARCHAR(100) UNIQUE,
    payment_id VARCHAR(100),
    payment_status VARCHAR(50) DEFAULT 'pending',
    order_status VARCHAR(50) DEFAULT 'placed',
    cancellation_reason TEXT DEFAULT NULL,
    customer_alert BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE orders ADD COLUMN IF NOT EXISTS restaurant_id INT NOT NULL DEFAULT 1;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS token_display VARCHAR(30) DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_email, order_status, payment_status);
CREATE INDEX IF NOT EXISTS idx_orders_restaurant ON orders(restaurant_id, order_status, payment_status);
CREATE INDEX IF NOT EXISTS idx_orders_created_at ON orders(created_at);

-- ==========================================
-- 5. Admin / Super-Admin Authentication Table
-- ==========================================
CREATE TABLE IF NOT EXISTS admin_auth (
    id SERIAL PRIMARY KEY,
    username VARCHAR(50) UNIQUE NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Default master admin credentials (User: admin | Pass: adminpassword123)
INSERT INTO admin_auth (username, password_hash)
VALUES ('admin', 'scrypt:32768:8:1$K5jL796Z5H7VwHwA$a48b30ce379b360566370bb03cb8eeae4a1be9989fe943be1772fe2440ea9d885a08fb6f595f039bb38ff8e5d0f1eb7c8a6669fcf78c3c1bcce2ad3203f707f1')
ON CONFLICT (username) DO NOTHING;

-- System settings table for Global Service Tax & defaults
CREATE TABLE IF NOT EXISTS system_settings (
    key VARCHAR(50) PRIMARY KEY,
    value TEXT NOT NULL
);

INSERT INTO system_settings (key, value)
VALUES 
    ('kitchen_open', 'true'),
    ('menu_version', '1'),
    ('service_tax_percent', '5.0')
ON CONFLICT (key) DO NOTHING;

-- ==========================================
-- 6. Dynamic Categories Table (Per Restaurant)
-- ==========================================
CREATE TABLE IF NOT EXISTS categories (
    id SERIAL PRIMARY KEY,
    restaurant_id INT NOT NULL DEFAULT 1 REFERENCES restaurants(id) ON DELETE CASCADE,
    name VARCHAR(80) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE categories ADD COLUMN IF NOT EXISTS restaurant_id INT NOT NULL DEFAULT 1;
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'categories_name_key' AND conrelid = 'categories'::regclass
    ) THEN
        ALTER TABLE categories DROP CONSTRAINT categories_name_key;
    END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS idx_categories_restaurant_name ON categories(restaurant_id, name);

INSERT INTO categories (restaurant_id, name) VALUES
(1, 'tiffins'),
(1, 'fast food'),
(1, 'meals')
ON CONFLICT (restaurant_id, name) DO NOTHING;

ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type VARCHAR(20) DEFAULT 'dine_in';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30) DEFAULT 'unselected';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS base_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_amount NUMERIC(10,2) NOT NULL DEFAULT 0.00;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_rate NUMERIC(6,2) NOT NULL DEFAULT 0.00;
CREATE INDEX IF NOT EXISTS idx_orders_created_status_payment
    ON orders(created_at, order_status, payment_status, payment_method);

ALTER DATABASE food_preorder_database SET timezone TO 'Asia/Kolkata';

-- ==========================================
-- 7. Web Push Notification Subscriptions
-- ==========================================
CREATE TABLE IF NOT EXISTS push_subscriptions (
    id SERIAL PRIMARY KEY,
    app_role VARCHAR(20) NOT NULL CHECK (app_role IN ('customer','reception','chef')),
    user_email VARCHAR(255) NULL REFERENCES users(email) ON DELETE CASCADE,
    endpoint TEXT UNIQUE NOT NULL,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_push_subscriptions_role
    ON push_subscriptions(app_role);

CREATE INDEX IF NOT EXISTS idx_push_subscriptions_customer
    ON push_subscriptions(app_role, user_email);

-- ==========================================
-- 8. Native Android Firebase Cloud Messaging devices
-- ==========================================
CREATE TABLE IF NOT EXISTS fcm_devices (
    id SERIAL PRIMARY KEY,
    app_role VARCHAR(20) NOT NULL CHECK (app_role IN ('customer','reception','chef')),
    user_email VARCHAR(255) NULL REFERENCES users(email) ON DELETE CASCADE,
    restaurant_id INT NULL,
    token TEXT UNIQUE NOT NULL,
    package_name VARCHAR(150),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE fcm_devices ADD COLUMN IF NOT EXISTS restaurant_id INT NULL;
CREATE INDEX IF NOT EXISTS idx_fcm_devices_role ON fcm_devices(app_role);
CREATE INDEX IF NOT EXISTS idx_fcm_devices_customer ON fcm_devices(app_role, user_email);

CREATE TABLE IF NOT EXISTS queue_waitlist_alerts (
    id SERIAL PRIMARY KEY,
    user_email VARCHAR(255) NOT NULL,
    restaurant_id INT NOT NULL DEFAULT 1,
    notified BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE queue_waitlist_alerts ADD COLUMN IF NOT EXISTS restaurant_id INT NOT NULL DEFAULT 1;

-- Cancellation, refund, partial 20% advance & ready_at columns
ALTER TABLE orders ADD COLUMN IF NOT EXISTS is_cancelled INTEGER DEFAULT 0;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMP;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS total_paid REAL DEFAULT 0.0;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS refund_amount NUMERIC(10, 2) DEFAULT 0.00;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS refund_status VARCHAR(30) DEFAULT 'NONE';
ALTER TABLE orders ADD COLUMN IF NOT EXISTS refund_due_by TIMESTAMP;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS refunded_at TIMESTAMP;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS admin_notes TEXT;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS advance_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_due_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS counter_fee NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS ready_at TIMESTAMP;

-- ==========================================
-- 9. Razorpay Route Weekly Split-Settlement Columns
-- ==========================================
ALTER TABLE restaurants
    ADD COLUMN IF NOT EXISTS razorpay_account_id VARCHAR(64) DEFAULT '',
    ADD COLUMN IF NOT EXISTS commission_percent NUMERIC(5, 2) NOT NULL DEFAULT 10.00;

ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS restaurant_share NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
    ADD COLUMN IF NOT EXISTS platform_share NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
    ADD COLUMN IF NOT EXISTS rzp_transfer_id VARCHAR(64) DEFAULT '';

-- ==========================================
-- 10. Restaurant Category Tiers (low, middle, high) & Parcel Packing Cost
-- ==========================================
ALTER TABLE restaurants
    ADD COLUMN IF NOT EXISTS category_tier VARCHAR(20) NOT NULL DEFAULT 'middle',
    ADD COLUMN IF NOT EXISTS parcel_packing_cost NUMERIC(10, 2) NOT NULL DEFAULT 0.00;

ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS packing_cost NUMERIC(10, 2) NOT NULL DEFAULT 0.00;
