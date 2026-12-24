
import os
import json
import hmac
import hashlib
import sqlite3
import logging
import threading
from datetime import datetime, timezone, timedelta
from functools import wraps

import requests
from flask import Flask, request, jsonify

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("MAYRA")

API_KEY = os.getenv("APP_API_KEY", "")
VERIFY_TOKEN = os.getenv("META_VERIFY_TOKEN", "")
APP_SECRET = os.getenv("META_APP_SECRET", "")
WA_TOKEN = os.getenv("META_ACCESS_TOKEN", "")
PHONE_ID = os.getenv("META_PHONE_NUMBER_ID", "")
GRAPH_VERSION = os.getenv("META_GRAPH_VERSION", "v23.0")

GEMINI_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.0-flash")

DB_PATH = os.getenv("DATABASE_PATH", "/tmp/mayra.sqlite3")
LOCK = threading.RLock()

DEFAULTS = {
    "bot_enabled": "1",
    "emergency_stop": "0",
    "reply_mode": "fixed",
    "fixed_reply": "Thanks for messaging. I will get back to you soon.",
    "reply_tone": "polite and friendly",
    "custom_instructions": "",
    "unknown_behavior": "pending",
    "daily_reply_limit": "100"
}


def database():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def now():
    return datetime.now(timezone.utc).isoformat()


def init_db():
    with LOCK, database() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS settings(
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS contacts(
            phone TEXT PRIMARY KEY,
            name TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            opted_in INTEGER DEFAULT 0,
            last_inbound TEXT,
            created_at TEXT,
            updated_at TEXT
        );

        CREATE TABLE IF NOT EXISTS messages(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            wa_id TEXT UNIQUE,
            phone TEXT,
            direction TEXT,
            body TEXT,
            status TEXT,
            created_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_messages_phone
        ON messages(phone);
        """)

        for key, value in DEFAULTS.items():
            db.execute(
                "INSERT OR IGNORE INTO settings VALUES(?,?)",
                (key, value)
            )


init_db()


def get_setting(key):
    with LOCK, database() as db:
        row = db.execute(
            "SELECT value FROM settings WHERE key=?",
            (key,)
        ).fetchone()
        return row["value"] if row else DEFAULTS.get(key, "")


def set_setting(key, value):
    with LOCK, database() as db:
        db.execute("""
        INSERT INTO settings(key,value) VALUES(?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """, (key, str(value)))


def settings():
    with LOCK, database() as db:
        return dict(db.execute(
            "SELECT key,value FROM settings"
        ).fetchall())


def auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        supplied = request.headers.get("Authorization", "")
        if not API_KEY:
            return jsonify(error="API key not configured"), 503
        if not hmac.compare_digest(
            supplied, "Bearer " + API_KEY
        ):
            return jsonify(error="Unauthorized"), 401
        return fn(*args, **kwargs)
    return wrapper


def verify_signature(raw):
    if not APP_SECRET:
        return False

    signature = request.headers.get(
        "X-Hub-Signature-256", ""
    )

    if not signature.startswith("sha256="):
        return False

    expected = hmac.new(
        APP_SECRET.encode(),
        raw,
        hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(
        signature[7:], expected
    )


def save_message(wa_id, phone, direction, body, status):
    with LOCK, database() as db:
        cur = db.execute("""
        INSERT OR IGNORE INTO messages
        (wa_id,phone,direction,body,status,created_at)
        VALUES(?,?,?,?,?,?)
        """, (
            wa_id, phone, direction,
            body, status, now()
        ))
        return cur.rowcount == 1


def get_contact(phone):
    with LOCK, database() as db:
        return db.execute(
            "SELECT * FROM contacts WHERE phone=?",
            (phone,)
        ).fetchone()


def update_contact(phone, name, timestamp):
    with LOCK, database() as db:
        db.execute("""
        INSERT INTO contacts
        (phone,name,status,opted_in,last_inbound,created_at,updated_at)
        VALUES(?,?,'pending',0,?,?,?)
        ON CONFLICT(phone) DO UPDATE SET
        name=CASE WHEN excluded.name!=''
            THEN excluded.name ELSE contacts.name END,
        last_inbound=excluded.last_inbound,
        updated_at=excluded.updated_at
        """, (phone, name, timestamp, now(), now()))

        if get_setting("unknown_behavior") == "block":
            db.execute("""
            UPDATE contacts SET status='blocked',opted_in=0
            WHERE phone=? AND status='pending'
            """, (phone,))


def customer_window(contact):
    if not contact or not contact["last_inbound"]:
        return False

    try:
        last = datetime.fromisoformat(
            contact["last_inbound"]
        )
        return (
            datetime.now(timezone.utc) - last
            <= timedelta(hours=24)
        )
    except Exception:
        return False


def daily_count():
    today = datetime.now(timezone.utc).date().isoformat()

    with LOCK, database() as db:
        row = db.execute("""
        SELECT COUNT(*) AS total FROM messages
        WHERE direction='out'
        AND substr(created_at,1,10)=?
        AND status='accepted'
        """, (today,)).fetchone()

        return row["total"]


def generate_ai_reply(message):
    if not GEMINI_KEY:
        raise RuntimeError("Gemini API key missing")

    prompt = f"""
You are MAYRA, a WhatsApp auto responder.

Tone: {get_setting('reply_tone')}

Instructions:
{get_setting('custom_instructions')}

Reply naturally and concisely.
Do not invent actions or facts.

Incoming message:
{message}
"""

    url = (
        "https://generativelanguage.googleapis.com/"
        f"v1beta/models/{GEMINI_MODEL}:generateContent"
    )

    response = requests.post(
        url,
        params={"key": GEMINI_KEY},
        json={
            "contents": [{
                "parts": [{"text": prompt}]
            }],
            "generationConfig": {
                "temperature": 0.7,
                "maxOutputTokens": 250
            }
        },
        timeout=20
    )

    response.raise_for_status()
    data = response.json()

    return data["candidates"][0]["content"]["parts"][0]["text"].strip()


def send_whatsapp(phone, message):
    if not WA_TOKEN or not PHONE_ID:
        raise RuntimeError("Meta credentials missing")

    url = (
        f"https://graph.facebook.com/"
        f"{GRAPH_VERSION}/{PHONE_ID}/messages"
    )

    response = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {WA_TOKEN}",
            "Content-Type": "application/json"
        },
        json={
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone,
            "type": "text",
            "text": {
                "preview_url": False,
                "body": message
            }
        },
        timeout=20
    )

    response.raise_for_status()

    data = response.json()

    return data["messages"][0]["id"]


def auto_reply(phone, incoming):
    cfg = settings()
    contact = get_contact(phone)

    if cfg["emergency_stop"] == "1":
        return

    if cfg["bot_enabled"] != "1":
        return

    if not contact:
        return

    if contact["status"] != "allow":
        return

    if contact["opted_in"] != 1:
        return

    if not customer_window(contact):
        return

    limit = int(cfg["daily_reply_limit"])

    if daily_count() >= limit:
        return

    try:
        if cfg["reply_mode"] == "ai":
            reply = generate_ai_reply(incoming)
        else:
            reply = cfg["fixed_reply"]

        if not reply:
            return

        wa_id = send_whatsapp(phone, reply)

        save_message(
            wa_id, phone, "out",
            reply, "accepted"
        )

    except Exception:
        log.exception("Auto reply failed")


# ---------------- WEBHOOK ----------------

@app.get("/webhook")
def webhook_verify():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")

    if (
        mode == "subscribe"
        and VERIFY_TOKEN
        and token
        and hmac.compare_digest(token, VERIFY_TOKEN)
    ):
        return challenge, 200

    return "Forbidden", 403


@app.post("/webhook")
def webhook_receive():
    raw = request.get_data()

    if not verify_signature(raw):
        return jsonify(error="Invalid signature"), 401

    try:
        payload = json.loads(raw)

        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})

                names = {
                    c.get("wa_id"): c.get(
                        "profile", {}
                    ).get("name", "")
                    for c in value.get("contacts", [])
                }

                for msg in value.get("messages", []):
                    phone = msg.get("from", "")
                    wa_id = msg.get("id", "")

                    if not phone or not wa_id:
                        continue

                    # Individual chats only.
                    if "@" in phone:
                        continue

                    if msg.get("type") == "text":
                        body = msg.get("text", {}).get(
                            "body", ""
                        )
                    else:
                        body = f"[{msg.get('type', 'media')} message]"

                    try:
                        timestamp = datetime.fromtimestamp(
                            int(msg.get("timestamp")),
                            timezone.utc
                        ).isoformat()
                    except Exception:
                        timestamp = now()

                    # Duplicate webhook protection.
                    if not save_message(
                        wa_id, phone, "in",
                        body, "received"
                    ):
                        continue

                    update_contact(
                        phone,
                        names.get(phone, ""),
                        timestamp
                    )

                    auto_reply(phone, body)

        return jsonify(received=True), 200

    except Exception:
        log.exception("Webhook processing failed")
        return jsonify(error="Processing failed"), 500


# ---------------- HEALTH ----------------

@app.get("/")
def home():
    return jsonify(
        service="MAYRA",
        status="running"
    )


@app.get("/health")
def health():
    return jsonify(
        ok=True,
        database="connected",
        meta_configured=bool(WA_TOKEN and PHONE_ID),
        gemini_configured=bool(GEMINI_KEY)
    )


# ---------------- APP API ----------------

@app.get("/api/status")
@auth
def status():
    cfg = settings()

    return jsonify(
        ok=True,
        bot_enabled=cfg["bot_enabled"] == "1",
        emergency_stop=cfg["emergency_stop"] == "1",
        reply_mode=cfg["reply_mode"],
        replies_today=daily_count(),
        daily_reply_limit=int(cfg["daily_reply_limit"]),
        meta_configured=bool(WA_TOKEN and PHONE_ID),
        gemini_configured=bool(GEMINI_KEY)
    )


@app.get("/api/settings")
@auth
def get_settings():
    return jsonify(settings())


@app.patch("/api/settings")
@auth
def update_settings():
    data = request.get_json(silent=True) or {}

    allowed = set(DEFAULTS)

    for key, value in data.items():
        if key not in allowed:
            continue

        value = str(value)

        if key in ("bot_enabled", "emergency_stop"):
            if value not in ("0", "1", "true", "false"):
                return jsonify(error=f"Invalid {key}"), 400
            value = "1" if value in ("1", "true") else "0"

        if key == "reply_mode" and value not in ("fixed", "ai"):
            return jsonify(error="Invalid reply_mode"), 400

        if key == "unknown_behavior" and value not in ("pending", "block"):
            return jsonify(error="Invalid unknown_behavior"), 400

        if key == "daily_reply_limit":
            try:
                if int(value) < 0:
                    raise ValueError()
            except ValueError:
                return jsonify(error="Invalid daily limit"), 400

        set_setting(key, value)

    return jsonify(ok=True, settings=settings())


@app.post("/api/stop")
@auth
def stop():
    set_setting("bot_enabled", "0")
    set_setting("emergency_stop", "1")

    return jsonify(
        ok=True,
        bot_enabled=False,
        emergency_stop=True
    )


@app.post("/api/start")
@auth
def start():
    set_setting("emergency_stop", "0")
    set_setting("bot_enabled", "1")

    return jsonify(
        ok=True,
        bot_enabled=True,
        emergency_stop=False
    )


@app.get("/api/contacts")
@auth
def contacts():
    status_filter = request.args.get("status")

    with LOCK, database() as db:
        if status_filter in ("allow", "blocked", "pending"):
            rows = db.execute(
                "SELECT * FROM contacts WHERE status=? ORDER BY updated_at DESC",
                (status_filter,)
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM contacts ORDER BY updated_at DESC"
            ).fetchall()

    return jsonify(contacts=[dict(x) for x in rows])


@app.post("/api/contacts")
@auth
def manage_contact():
    data = request.get_json(silent=True) or {}

    phone = str(data.get("phone", "")).strip().replace("+", "")
    name = str(data.get("name", "")).strip()
    status_value = data.get("status", "pending")
    opted_in = data.get("opted_in") is True

    if not phone.isdigit() or not 8 <= len(phone) <= 15:
        return jsonify(error="Invalid phone number"), 400

    if status_value not in ("allow", "blocked", "pending"):
        return jsonify(error="Invalid contact status"), 400

    if status_value == "allow" and not opted_in:
        return jsonify(error="Explicit opt-in required"), 400

    with LOCK, database() as db:
        db.execute("""
        INSERT INTO contacts
        (phone,name,status,opted_in,created_at,updated_at)
        VALUES(?,?,?,?,?,?)
        ON CONFLICT(phone) DO UPDATE SET
        name=excluded.name,
        status=excluded.status,
        opted_in=excluded.opted_in,
        updated_at=excluded.updated_at
        """, (
            phone, name, status_value,
            int(opted_in), now(), now()
        ))

    return jsonify(ok=True, contact=dict(get_contact(phone)))


@app.get("/api/history")
@auth
def history():
    phone = request.args.get("phone", "")
    limit = min(500, max(1, int(request.args.get("limit", 100))))

    with LOCK, database() as db:
        if phone:
            rows = db.execute("""
            SELECT * FROM messages
            WHERE phone=?
            ORDER BY id DESC LIMIT ?
            """, (phone, limit)).fetchall()
        else:
            rows = db.execute("""
            SELECT * FROM messages
            ORDER BY id DESC LIMIT ?
            """, (limit,)).fetchall()

    return jsonify(messages=[dict(x) for x in rows])


@app.get("/api/contacts/<phone>/history")
@auth
def contact_history(phone):
    with LOCK, database() as db:
        contact = db.execute(
            "SELECT * FROM contacts WHERE phone=?",
            (phone,)
        ).fetchone()

        messages = db.execute("""
        SELECT * FROM messages
        WHERE phone=? ORDER BY id DESC LIMIT 200
        """, (phone,)).fetchall()

    if not contact:
        return jsonify(error="Contact not found"), 404

    return jsonify(
        contact=dict(contact),
        messages=[dict(x) for x in messages]
    )


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 10000))
    )
