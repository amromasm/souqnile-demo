import os
from functools import wraps
from flask import Flask, jsonify, render_template, request, session
import psycopg
from psycopg.rows import dict_row
from werkzeug.security import check_password_hash, generate_password_hash

app = Flask(__name__)
app.secret_key = os.environ.get("SESSION_SECRET", "dev-secret-change-in-prod")
DATABASE_URL = os.environ.get("DATABASE_URL", "")


def get_db():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL environment variable is not set.")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


def mask_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 5:
        return "***"
    return f"{digits[:3]}****{digits[-2:]}"


def mask_address(address: str) -> str:
    parts = [p.strip() for p in address.split(",") if p.strip()]
    tail = parts[-1] if parts else "Address"
    return f"{tail} [Masked]"


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user" not in session:
            return jsonify({"error": "Authentication required."}), 401
        return f(*args, **kwargs)

    return decorated


def roles_required(*allowed_roles):
    def decorator(f):
        @wraps(f)
        @login_required
        def decorated(*args, **kwargs):
            role = session["user"]["role"]
            if role not in allowed_roles:
                return jsonify({"error": f"Role '{role}' is not permitted for this action."}), 403
            return f(*args, **kwargs)

        return decorated

    return decorator


def seed_demo_data():
    """Creates sample accounts and electronics items if tables are empty."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM users")
            if cur.fetchone()["cnt"] == 0:
                demo_users = [
                    ("Sara Manager", "manager@souqnile.test", "Pass123!", "manager"),
                    ("Omar Support", "support@souqnile.test", "Pass123!", "support"),
                    ("Karim Admin", "admin@souqnile.test", "Pass123!", "admin"),
                    ("Nadia Shopper", "nadia@souqnile.test", "Pass123!", "customer"),
                    ("Tarek Shopper", "tarek@souqnile.test", "Pass123!", "customer"),
                ]
                for name, email, raw_pw, role in demo_users:
                    cur.execute(
                        """
                        INSERT INTO users (name, email, password_hash, role)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (email) DO NOTHING
                        """,
                        (name, email, generate_password_hash(raw_pw), role),
                    )

            cur.execute("SELECT COUNT(*) AS cnt FROM products")
            if cur.fetchone()["cnt"] == 0:
                demo_products = [
                    (
                        "SouqNile ANC Wireless Headphones",
                        "Over-ear active noise cancelling headphones with 35h battery.",
                        2499.00,
                        "https://placehold.co/600x400/png?text=ANC+Headphones",
                    ),
                    (
                        "SouqNile 65W GaN Fast Charger",
                        "Compact dual USB-C fast charger for laptops and phones.",
                        899.00,
                        "https://placehold.co/600x400/png?text=65W+Charger",
                    ),
                    (
                        "SouqNile Mechanical Keyboard",
                        "Hot-swappable wireless tactile keyboard with white backlight.",
                        1850.00,
                        "https://placehold.co/600x400/png?text=Mechanical+Keyboard",
                    ),
                ]
                for name, desc, price, img in demo_products:
                    cur.execute(
                        """
                        INSERT INTO products (name, description, price, image_url)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (name, desc, price, img),
                    )
        conn.commit()


@app.route("/")
def index():
    return render_template("index.html")


@app.post("/api/seed")
def api_seed():
    try:
        seed_demo_data()
        return jsonify({"message": "Demo users and products seeded."})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.post("/api/login")
def api_login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, email, password_hash, role FROM users WHERE email = %s", (email,))
            user = cur.fetchone()

    if not user or not check_password_hash(user["password_hash"], password):
        return jsonify({"error": "Invalid email or password."}), 401

    session["user"] = {
        "id": user["id"],
        "name": user["name"],
        "email": user["email"],
        "role": user["role"],
    }
    return jsonify({"user": session["user"]})


@app.post("/api/logout")
def api_logout():
    session.pop("user", None)
    return jsonify({"message": "Logged out."})


@app.get("/api/session")
def api_session():
    return jsonify({"user": session.get("user")})


@app.get("/api/products")
def api_products():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, description, price, image_url FROM products ORDER BY id")
            items = cur.fetchall()
    return jsonify({"products": items})


@app.patch("/api/products/<int:product_id>/price")
@roles_required("manager")
def api_update_price(product_id: int):
    data = request.get_json(silent=True) or {}
    try:
        new_price = round(float(data.get("price")), 2)
    except (TypeError, ValueError):
        return jsonify({"error": "Valid numeric price is required."}), 400

    if new_price <= 0:
        return jsonify({"error": "Price must be greater than zero."}), 400

    manager_id = session["user"]["id"]

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, price FROM products WHERE id = %s FOR UPDATE", (product_id,))
            product = cur.fetchone()
            if not product:
                return jsonify({"error": "Product not found."}), 404

            old_price = float(product["price"])
            cur.execute("UPDATE products SET price = %s WHERE id = %s", (new_price, product_id))
            cur.execute(
                """
                INSERT INTO price_audit_log (product_id, old_price, new_price, changed_by)
                VALUES (%s, %s, %s, %s)
                RETURNING id, product_id, old_price, new_price, changed_by, changed_at
                """,
                (product_id, old_price, new_price, manager_id),
            )
            audit_entry = cur.fetchone()
        conn.commit()

    app.logger.info("Price updated for product_id=%s by manager_id=%s", product_id, manager_id)
    return jsonify({"product_id": product_id, "old_price": old_price, "new_price": new_price, "audit": audit_entry})


@app.get("/api/audit-logs")
@roles_required("manager", "admin")
def api_audit_logs():
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT l.id, l.product_id, p.name AS product_name, l.old_price, l.new_price,
                       u.name AS changed_by_name, l.changed_at
                FROM price_audit_log l
                JOIN products p ON p.id = l.product_id
                JOIN users u ON u.id = l.changed_by
                ORDER BY l.id DESC
                """
            )
            logs = cur.fetchall()
    return jsonify({"logs": logs})


@app.post("/api/orders")
@login_required
def api_create_order():
    idempotency_key = (request.headers.get("Idempotency-Key") or "").strip()
    if not idempotency_key:
        return jsonify({"error": "Idempotency-Key header is required."}), 400

    data = request.get_json(silent=True) or {}
    customer_name = (data.get("customer_name") or "").strip()
    phone = (data.get("phone") or "").strip()
    address = (data.get("address") or "").strip()
    product_id = data.get("product_id")

    if not customer_name or not phone or not address or not product_id:
        return jsonify({"error": "customer_name, phone, address, and product_id are required."}), 400

    user = session["user"]

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders WHERE idempotency_key = %s", (idempotency_key,))
            existing = cur.fetchone()
            if existing:
                return jsonify({"order": existing, "idempotent_replay": True}), 200

            cur.execute("SELECT id, price FROM products WHERE id = %s", (int(product_id),))
            product = cur.fetchone()
            if not product:
                return jsonify({"error": "Selected product does not exist."}), 404

            cur.execute(
                """
                INSERT INTO orders
                    (idempotency_key, customer_id, customer_name, phone, address, product_id, total_price, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'CONFIRMED')
                RETURNING id, idempotency_key, customer_id, customer_name, phone, address, product_id, total_price, status, created_at
                """,
                (idempotency_key, user["id"], customer_name, phone, address, product["id"], product["price"]),
            )
            order = cur.fetchone()
        conn.commit()

    app.logger.info("Order committed order_id=%s product_id=%s", order["id"], order["product_id"])
    return jsonify({"order": order, "idempotent_replay": False}), 201


@app.get("/api/orders")
@login_required
def api_list_orders():
    user = session["user"]
    role = user["role"]

    with get_db() as conn:
        with conn.cursor() as cur:
            if role == "customer":
                cur.execute(
                    """
                    SELECT o.id, o.idempotency_key, o.customer_id, o.customer_name, o.phone, o.address,
                           o.product_id, p.name AS product_name, o.total_price, o.status, o.created_at
                    FROM orders o
                    JOIN products p ON p.id = o.product_id
                    WHERE o.customer_id = %s
                    ORDER BY o.id DESC
                    """,
                    (user["id"],),
                )
            elif role in ("support", "manager", "admin"):
                cur.execute(
                    """
                    SELECT o.id, o.idempotency_key, o.customer