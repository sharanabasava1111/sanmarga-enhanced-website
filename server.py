"""
Sanmarga Geleyara Balaga - Web & MongoDB API Server
Serves static website assets and full REST API powered by MongoDB.
"""
import os
import sys
import hmac
import json
import time
import base64
import hashlib
import secrets
import smtplib
import socket
import ssl
import threading
import urllib.request
import urllib.parse
import urllib.error
from collections import defaultdict, deque
from email.message import EmailMessage
from datetime import datetime, timedelta
from flask import Flask, request, jsonify, send_from_directory, send_file
from flask_cors import CORS
from dotenv import load_dotenv, set_key
from werkzeug.security import generate_password_hash, check_password_hash

from db import db_manager, clean_doc

# Load environment
load_dotenv()

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
PORT = int(os.getenv("PORT", 5500))

ALLOWED_ORIGINS = [
    "https://sanmargabalaga.org",
    "https://www.sanmargabalaga.org",
    "http://127.0.0.1:5500",
    "http://localhost:5500",
]
app = Flask(__name__, static_folder=BASE_DIR)
CORS(app, resources={r"/api/*": {"origins": ALLOWED_ORIGINS}})

# -------------------------------------------------------------
# SLIDING-WINDOW RATE LIMITER (Sized for Ballari District traffic)
# -------------------------------------------------------------
_RATE_LOCK = threading.Lock()
_RATE_BUCKETS = defaultdict(deque)

# (limit, window_seconds)
RATE_RULES = {
    "auth": (8, 600),       # 8 attempts / 10 min for login, OTP, setup
    "submit": (10, 900),    # 10 submissions / 15 min for forms (handles shared Wi-Fi/NAT)
    "read": (120, 60),      # 120 req / min for general API reads
}

def _get_client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"

def _get_session_secret() -> str:
    explicit = os.getenv("ADMIN_SESSION_SECRET", "").strip()
    if explicit:
        return explicit
    seed = os.getenv("MONGODB_URI", "") + ":" + os.getenv("RESET_TOKEN", "sgb-default-seed")
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _issue_admin_token(username: str) -> str:
    payload = json.dumps({"u": username, "exp": int(time.time()) + 43200}, separators=(",", ":"))
    b64 = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
    sig = hmac.new(_get_session_secret().encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _verify_admin_token() -> bool:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    token = auth[7:].strip()
    if "." not in token:
        return False
    b64, sig = token.split(".", 1)
    expected = hmac.new(_get_session_secret().encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False
    try:
        data = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
        return int(data.get("exp", 0)) > int(time.time())
    except Exception:
        return False


def _is_protected_admin_route() -> bool:
    p = request.path
    m = request.method
    if p in ("/api/db/config", "/api/db/seed", "/api/db/sync", "/api/admin/change-creds"):
        return True
    if p in ("/api/enquiries", "/api/volunteers", "/api/donations") and m == "GET":
        return True
    if p.startswith(("/api/enquiries/", "/api/volunteers/", "/api/donations/")) and m in ("PATCH", "DELETE"):
        return True
    if p == "/api/gallery" and m == "POST":
        return True
    if p.startswith("/api/gallery/") and m == "DELETE":
        return True
    if p == "/api/stats" and m == "PUT":
        return True
    return False


@app.before_request
def apply_rate_limit():
    if not request.path.startswith("/api/"):
        return None

    if _is_protected_admin_route() and not _verify_admin_token():
        return jsonify({"success": False, "error": "Unauthorized. Admin login required."}), 401

    if request.path in ("/api/admin/login", "/api/admin/forgot-password", "/api/admin/reset-with-otp", "/api/admin/setup") and request.method == "POST":
        bucket_type = "auth"
    elif request.path in ("/api/enquiries", "/api/volunteers", "/api/donations") and request.method == "POST":
        bucket_type = "submit"
    else:
        bucket_type = "read"

    limit, window = RATE_RULES[bucket_type]
    key = f"{bucket_type}:{_get_client_ip()}"
    now = time.time()

    with _RATE_LOCK:
        q = _RATE_BUCKETS[key]
        while q and (now - q[0]) > window:
            q.popleft()
        if len(q) >= limit:
            retry_after = max(1, int(window - (now - q[0])))
            resp = jsonify({
                "success": False,
                "error": f"Too many requests. Please wait {retry_after} seconds before trying again."
            })
            resp.status_code = 429
            resp.headers["Retry-After"] = str(retry_after)
            return resp
        q.append(now)
    return None

# Try seeding on start if DB is connected
if db_manager.is_connected:
    try:
        db_manager.seed_default_data(force=False)
    except Exception as e:
        print(f"[Seed] Error on auto-seed: {e}")

# -------------------------------------------------------------
# DATABASE MANAGEMENT & HEALTH
# -------------------------------------------------------------
@app.route('/api/health', methods=['GET'])
def health_check():
    status = db_manager.get_status()
    return jsonify({
        "status": "online",
        "timestamp": datetime.utcnow().isoformat(),
        "database": status
    })

@app.route('/api/db/config', methods=['POST'])
def update_db_config():
    data = request.get_json(silent=True) or {}
    uri = data.get("uri", "").strip()
    db_name = data.get("db_name", "").strip() or "sanmarga_balaga"

    if not uri:
        return jsonify({"success": False, "error": "MongoDB URI cannot be empty"}), 400

    success, msg = db_manager.connect(uri=uri, db_name=db_name)
    
    # Save to .env file if successful
    if success:
        env_path = os.path.join(BASE_DIR, ".env")
        try:
            set_key(env_path, "MONGODB_URI", uri)
            set_key(env_path, "DB_NAME", db_name)
        except Exception as e:
            print(f"[Config] Note saving to .env: {e}")

        # Seed data if database is empty
        try:
            db_manager.seed_default_data(force=False)
        except Exception:
            pass

    return jsonify({
        "success": success,
        "message": msg,
        "database": db_manager.get_status()
    }), (200 if success else 400)

@app.route('/api/db/seed', methods=['POST'])
def trigger_seed():
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "MongoDB is not connected. Connect first to seed."}), 400
    
    force = request.args.get("force", "false").lower() == "true"
    success, msg = db_manager.seed_default_data(force=force)
    return jsonify({"success": success, "message": msg, "database": db_manager.get_status()})

@app.route('/api/db/sync', methods=['POST'])
def sync_local_data():
    """Bulk sync data from browser localStorage into MongoDB"""
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "MongoDB is not connected"}), 400

    data = request.get_json(silent=True) or {}
    counts = {"enquiries": 0, "donations": 0, "volunteers": 0, "gallery": 0, "stats": 0}

    # Sync enquiries
    for item in data.get("enquiries", []):
        if isinstance(item, dict) and item.get("id"):
            db_manager.db.enquiries.update_one({"id": item["id"]}, {"$set": item}, upsert=True)
            counts["enquiries"] += 1

    # Sync donations
    for item in data.get("donations", []):
        if isinstance(item, dict) and item.get("id"):
            db_manager.db.donations.update_one({"id": item["id"]}, {"$set": item}, upsert=True)
            counts["donations"] += 1

    # Sync volunteers
    for item in data.get("volunteers", []):
        if isinstance(item, dict) and item.get("id"):
            db_manager.db.volunteers.update_one({"id": item["id"]}, {"$set": item}, upsert=True)
            counts["volunteers"] += 1

    # Sync gallery
    for item in data.get("gallery", []):
        if isinstance(item, dict) and item.get("id"):
            db_manager.db.gallery.update_one({"id": item["id"]}, {"$set": item}, upsert=True)
            counts["gallery"] += 1

    # Sync stats
    for item in data.get("stats", []):
        if isinstance(item, dict) and item.get("id"):
            db_manager.db.stats.update_one({"id": item["id"]}, {"$set": item}, upsert=True)
            counts["stats"] += 1

    return jsonify({
        "success": True,
        "message": "Local data synchronized to MongoDB successfully!",
        "synced": counts,
        "database": db_manager.get_status()
    })

# -------------------------------------------------------------
# ENQUIRIES / CONTACT API
# -------------------------------------------------------------
@app.route('/api/enquiries', methods=['GET', 'POST'])
def handle_enquiries():
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "MongoDB is not connected", "data": []}), 503

    if request.method == 'GET':
        docs = list(db_manager.db.enquiries.find({}).sort("createdAt", -1))
        return jsonify({"success": True, "data": clean_doc(docs)})

    if request.method == 'POST':
        payload = request.get_json(silent=True) or {}
        new_id = payload.get("id") or ("ENQ-" + datetime.utcnow().strftime("%Y%m%d%H%M%S"))
        doc = {
            "id": new_id,
            "name": payload.get("name", "").strip(),
            "contact": payload.get("contact", "").strip(),
            "email": payload.get("email", "").strip(),
            "purpose": payload.get("purpose", "General Enquiry").strip(),
            "subject": payload.get("subject", "").strip(),
            "message": payload.get("message", "").strip(),
            "status": payload.get("status", "new"),
            "createdAt": payload.get("createdAt") or datetime.utcnow().isoformat()
        }
        db_manager.db.enquiries.update_one({"id": doc["id"]}, {"$set": doc}, upsert=True)
        _notify_admin_async(
            f"[Sanmarga Enquiry] {doc['purpose']} - {doc['name'] or 'Visitor'}",
            (
                f"New Enquiry / Concern Submitted\n"
                f"ID: {doc['id']}\n"
                f"Name: {doc['name']}\n"
                f"Contact: {doc['contact']}\n"
                f"Email: {doc['email']}\n"
                f"Purpose: {doc['purpose']}\n"
                f"Subject: {doc['subject']}\n\n"
                f"Message:\n{doc['message']}\n"
            ),
            reply_to=doc["email"]
        )
        return jsonify({"success": True, "data": clean_doc(doc)}), 201

@app.route('/api/enquiries/<enquiry_id>', methods=['PATCH', 'DELETE'])
def manage_enquiry(enquiry_id):
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "MongoDB is not connected"}), 503

    if request.method == 'PATCH':
        updates = request.get_json(silent=True) or {}
        updates.pop("_id", None)
        updates.pop("id", None)
        db_manager.db.enquiries.update_one({"id": enquiry_id}, {"$set": updates})
        updated = db_manager.db.enquiries.find_one({"id": enquiry_id})
        return jsonify({"success": True, "data": clean_doc(updated)})

    if request.method == 'DELETE':
        db_manager.db.enquiries.delete_one({"id": enquiry_id})
        return jsonify({"success": True, "id": enquiry_id})

# -------------------------------------------------------------
# VOLUNTEERS API
# -------------------------------------------------------------
@app.route('/api/volunteers', methods=['GET', 'POST'])
def handle_volunteers():
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "MongoDB is not connected", "data": []}), 503

    if request.method == 'GET':
        docs = list(db_manager.db.volunteers.find({}).sort("createdAt", -1))
        return jsonify({"success": True, "data": clean_doc(docs)})

    if request.method == 'POST':
        payload = request.get_json(silent=True) or {}
        new_id = payload.get("id") or ("VOL-" + datetime.utcnow().strftime("%Y%m%d%H%M%S"))
        doc = {
            "id": new_id,
            "name": payload.get("name", "").strip(),
            "phone": payload.get("phone", "").strip(),
            "email": payload.get("email", "").strip(),
            "area": payload.get("area", "").strip(),
            "message": payload.get("message", "").strip(),
            "status": payload.get("status", "pending"),
            "createdAt": payload.get("createdAt") or datetime.utcnow().isoformat()
        }
        db_manager.db.volunteers.update_one({"id": doc["id"]}, {"$set": doc}, upsert=True)
        _notify_admin_async(
            f"[Sanmarga Volunteer] {doc['name'] or 'New Applicant'}",
            (
                f"New Volunteer Application\n"
                f"ID: {doc['id']}\n"
                f"Name: {doc['name']}\n"
                f"Phone: {doc['phone']}\n"
                f"Email: {doc['email']}\n"
                f"Area: {doc['area']}\n\n"
                f"Message:\n{doc['message']}\n"
            ),
            reply_to=doc["email"]
        )
        return jsonify({"success": True, "data": clean_doc(doc)}), 201

@app.route('/api/volunteers/<volunteer_id>', methods=['PATCH', 'DELETE'])
def manage_volunteer(volunteer_id):
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "MongoDB is not connected"}), 503

    if request.method == 'PATCH':
        updates = request.get_json(silent=True) or {}
        updates.pop("_id", None)
        updates.pop("id", None)
        db_manager.db.volunteers.update_one({"id": volunteer_id}, {"$set": updates})
        updated = db_manager.db.volunteers.find_one({"id": volunteer_id})
        return jsonify({"success": True, "data": clean_doc(updated)})

    if request.method == 'DELETE':
        db_manager.db.volunteers.delete_one({"id": volunteer_id})
        return jsonify({"success": True, "id": volunteer_id})

# -------------------------------------------------------------
# DONATIONS API
# -------------------------------------------------------------
@app.route('/api/donations', methods=['GET', 'POST'])
def handle_donations():
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "MongoDB is not connected", "data": []}), 503

    if request.method == 'GET':
        docs = list(db_manager.db.donations.find({}).sort("date", -1))
        return jsonify({"success": True, "data": clean_doc(docs)})

    if request.method == 'POST':
        payload = request.get_json(silent=True) or {}
        new_id = payload.get("id") or ("DON-" + datetime.utcnow().strftime("%Y%m%d%H%M%S"))
        raw_amount = payload.get("amount", 0)
        amount = 0.0
        material_summary = ""
        if isinstance(raw_amount, str) and raw_amount.strip().lower().startswith("material:"):
            material_summary = raw_amount.strip()
        else:
            try:
                amount = float(raw_amount)
            except (ValueError, TypeError):
                amount = 0.0

        doc = {
            "id": new_id,
            "name": payload.get("name", "").strip(),
            "contact": payload.get("contact", "").strip(),
            "amount": amount,
            "pledgeType": "material" if material_summary else "financial",
            "materialSummary": material_summary,
            "cause": payload.get("cause", "General").strip(),
            "mode": payload.get("mode", "UPI").strip(),
            "date": payload.get("date") or datetime.utcnow().strftime("%Y-%m-%d"),
            "notes": payload.get("notes", "").strip(),
            "createdAt": payload.get("createdAt") or datetime.utcnow().isoformat()
        }
        db_manager.db.donations.update_one({"id": doc["id"]}, {"$set": doc}, upsert=True)
        _notify_admin_async(
            f"[Sanmarga Donation Pledge] {doc['name'] or 'Donor'} ({doc['id']})",
            (
                f"New Donation / Material Pledge\n"
                f"Pledge ID: {doc['id']}\n"
                f"Name: {doc['name']}\n"
                f"Contact: {doc['contact']}\n"
                f"Amount: ₹{doc['amount']}\n"
                f"Cause: {doc['cause']}\n"
                f"Mode: {doc['mode']}\n"
                f"Date: {doc['date']}\n\n"
                f"Notes:\n{doc['notes']}\n"
            )
        )
        return jsonify({"success": True, "data": clean_doc(doc)}), 201

@app.route('/api/donations/<donation_id>', methods=['DELETE'])
def delete_donation(donation_id):
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "MongoDB is not connected"}), 503
    db_manager.db.donations.delete_one({"id": donation_id})
    return jsonify({"success": True, "id": donation_id})

# -------------------------------------------------------------
# GALLERY API
# -------------------------------------------------------------
@app.route('/api/gallery', methods=['GET', 'POST'])
def handle_gallery():
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "MongoDB is not connected", "data": []}), 503

    if request.method == 'GET':
        docs = list(db_manager.db.gallery.find({}))
        return jsonify({"success": True, "data": clean_doc(docs)})

    if request.method == 'POST':
        payload = request.get_json(silent=True) or {}
        new_id = payload.get("id") or ("gal-" + datetime.utcnow().strftime("%Y%m%d%H%M%S"))
        doc = {
            "id": new_id,
            "src": payload.get("src", "").strip(),
            "categoryEn": payload.get("categoryEn", "").strip(),
            "categoryKn": payload.get("categoryKn", "").strip(),
            "titleEn": payload.get("titleEn", "").strip(),
            "titleKn": payload.get("titleKn", "").strip(),
            "alt": payload.get("alt", "").strip()
        }
        db_manager.db.gallery.update_one({"id": doc["id"]}, {"$set": doc}, upsert=True)
        return jsonify({"success": True, "data": clean_doc(doc)}), 201

@app.route('/api/gallery/<photo_id>', methods=['DELETE'])
def delete_gallery_photo(photo_id):
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "MongoDB is not connected"}), 503
    db_manager.db.gallery.delete_one({"id": photo_id})
    return jsonify({"success": True, "id": photo_id})

# -------------------------------------------------------------
# IMPACT STATS API
# -------------------------------------------------------------
@app.route('/api/stats', methods=['GET', 'PUT'])
def handle_stats():
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "MongoDB is not connected", "data": []}), 503

    if request.method == 'GET':
        docs = list(db_manager.db.stats.find({}))
        return jsonify({"success": True, "data": clean_doc(docs)})

    if request.method == 'PUT':
        items = request.get_json(silent=True) or []
        if isinstance(items, list):
            for s in items:
                if isinstance(s, dict) and s.get("id"):
                    s.pop("_id", None)
                    db_manager.db.stats.update_one({"id": s["id"]}, {"$set": s}, upsert=True)
        docs = list(db_manager.db.stats.find({}))
        return jsonify({"success": True, "data": clean_doc(docs)})

# -------------------------------------------------------------
# ADMIN AUTH API
# -------------------------------------------------------------
def _verify_password(stored_pw: str, candidate_pw: str) -> tuple[bool, bool]:
    """Verify password against Werkzeug hash or legacy plaintext; returns (matched, needs_upgrade)."""
    if not stored_pw or not candidate_pw:
        return False, False
    if stored_pw.startswith(("scrypt:", "pbkdf2:")):
        return check_password_hash(stored_pw, candidate_pw), False
    matched = hmac.compare_digest(stored_pw, candidate_pw)
    return matched, matched


@app.route('/api/admin/login', methods=['POST'])
def admin_login():
    data = request.get_json(silent=True) or {}
    username = data.get("username", "").strip()
    password = data.get("password", "").strip()

    if db_manager.is_connected:
        user = db_manager.db.admin_users.find_one({"username": username})
        if user:
            matched, needs_upgrade = _verify_password(user.get("password", ""), password)
            if matched:
                if needs_upgrade:
                    db_manager.db.admin_users.update_one(
                        {"_id": user["_id"]},
                        {"$set": {"password": generate_password_hash(password), "updatedAt": datetime.utcnow().isoformat()}}
                    )
                return jsonify({"success": True, "username": username, "source": "mongodb", "token": _issue_admin_token(username)})
    else:
        # Fallback: check localStorage-persisted creds via env
        env_user = os.getenv("ADMIN_USERNAME", "sanmarga")
        env_pass = os.getenv("ADMIN_PASSWORD", "Sanmarga@2024")
        if username == env_user and _verify_password(env_pass, password)[0]:
            return jsonify({"success": True, "username": username, "source": "local_default", "token": _issue_admin_token(username)})

    return jsonify({"success": False, "error": "Invalid username or password"}), 401


@app.route('/api/admin/setup', methods=['GET', 'POST'])
def admin_setup():
    """First-time setup or password reset endpoint."""
    if request.method == 'GET':
        # Check if any admin exists
        if db_manager.is_connected:
            count = db_manager.db.admin_users.count_documents({})
            return jsonify({"needs_setup": count == 0})
        return jsonify({"needs_setup": True})

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        new_username = data.get("username", "").strip()
        new_password = data.get("password", "").strip()
        reset_token  = data.get("reset_token", "").strip()

        if not new_username or not new_password:
            return jsonify({"success": False, "error": "Username and password are required"}), 400

        # Allow setup if: no admin exists OR reset_token matches env RESET_TOKEN
        env_token = os.getenv("RESET_TOKEN", "").strip()
        is_first_run = True
        if db_manager.is_connected:
            is_first_run = db_manager.db.admin_users.count_documents({}) == 0

        if not is_first_run:
            if not env_token:
                return jsonify({"success": False, "error": "RESET_TOKEN is not configured on the server. Use Forgot Password OTP on admin.html instead."}), 403
            if reset_token != env_token:
                return jsonify({"success": False, "error": "Invalid reset token"}), 403

        hashed_pw = generate_password_hash(new_password)
        if db_manager.is_connected:
            db_manager.db.admin_users.delete_many({})
            db_manager.db.admin_users.insert_one({
                "username": new_username,
                "password": hashed_pw,
                "updatedAt": datetime.utcnow().isoformat()
            })

        # Also persist to .env for offline fallback
        env_path = os.path.join(BASE_DIR, ".env")
        try:
            set_key(env_path, "ADMIN_USERNAME", new_username)
            set_key(env_path, "ADMIN_PASSWORD", hashed_pw)
        except Exception as e:
            print(f"[Setup] Could not write .env: {e}")

        return jsonify({"success": True, "message": "Admin credentials set successfully!"})


@app.route('/api/admin/change-creds', methods=['POST'])
def change_admin_creds():
    data = request.get_json(silent=True) or {}
    new_username = data.get("username", "").strip()
    new_password = data.get("password", "").strip()

    if not new_username or not new_password:
        return jsonify({"success": False, "error": "Username and password cannot be empty"}), 400

    hashed_pw = generate_password_hash(new_password)
    if db_manager.is_connected:
        db_manager.db.admin_users.delete_many({})
        db_manager.db.admin_users.insert_one({
            "username": new_username,
            "password": hashed_pw,
            "updatedAt": datetime.utcnow().isoformat()
        })

    env_path = os.path.join(BASE_DIR, ".env")
    try:
        set_key(env_path, "ADMIN_USERNAME", new_username)
        set_key(env_path, "ADMIN_PASSWORD", hashed_pw)
    except Exception:
        pass

    return jsonify({"success": True, "message": "Credentials updated successfully!"})


def _hash_otp(otp: str) -> str:
    secret = os.getenv("OTP_SECRET", os.getenv("RESET_TOKEN", "sanmarga-otp-salt"))
    return hashlib.sha256(f"{secret}:{otp}".encode("utf-8")).hexdigest()


def _send_otp_via_twilio(phone: str, otp: str):
    sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
    token = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    from_num = os.getenv("TWILIO_FROM_NUMBER", "").strip().replace(" ", "")
    if not (sid and token and from_num):
        return False, None

    if from_num in ("+14155238886", "14155238886"):
        from_num = "whatsapp:+14155238886"

    clean_phone = phone.strip().replace(" ", "")
    to_num = f"whatsapp:{clean_phone}" if from_num.startswith("whatsapp:") and not clean_phone.startswith("whatsapp:") else clean_phone
    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
    body = urllib.parse.urlencode({
        "From": from_num,
        "To": to_num,
        "Body": f"Sanmarga Admin Portal OTP: {otp} (valid for 10 minutes). Do not share this code."
    }).encode("utf-8")
    auth = base64.b64encode(f"{sid}:{token}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(url, data=body, headers={
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/x-www-form-urlencoded"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300, "Twilio"
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="ignore")
        try:
            detail = json.loads(raw).get("message", raw)
        except Exception:
            detail = raw or str(err)
        raise RuntimeError(f"Twilio {err.code}: {detail}")


def _send_otp_via_fast2sms(phone: str, otp: str):
    api_key = os.getenv("FAST2SMS_API_KEY", "").strip()
    if not api_key:
        return False, None

    digits = "".join(ch for ch in phone if ch.isdigit())[-10:]
    if len(digits) != 10:
        raise RuntimeError("Fast2SMS requires a valid 10-digit Indian mobile number in ADMIN_OTP_PHONE.")

    route = os.getenv("FAST2SMS_ROUTE", "q").strip().lower() or "q"
    url = "https://www.fast2sms.com/dev/bulkV2"
    if route == "otp":
        body = {
            "route": "otp",
            "variables_values": otp,
            "numbers": digits
        }
    else:
        body = {
            "route": route,
            "message": f"Sanmarga Admin Portal OTP: {otp}. Valid for 10 minutes.",
            "numbers": digits
        }

    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={
        "authorization": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("return"):
                return True, "Fast2SMS"
            msg = data.get("message")
            if isinstance(msg, list):
                msg = "; ".join(str(m) for m in msg)
            raise RuntimeError(f"Fast2SMS rejected request: {msg or data}")
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="ignore")
        try:
            parsed = json.loads(raw)
            detail = parsed.get("message", raw)
            if isinstance(detail, list):
                detail = "; ".join(str(m) for m in detail)
        except Exception:
            detail = raw or str(err)
        raise RuntimeError(f"Fast2SMS {err.code}: {detail}")


def _get_admin_email() -> str:
    return (
        os.getenv("NOTIFY_EMAIL", "").strip()
        or os.getenv("ADMIN_OTP_EMAIL", "").strip()
        or os.getenv("SMTP_EMAIL", "").strip()
        or "contact.sanmargabalaga@gmail.com"
    )


def _send_email_via_brevo(subject: str, text_body: str, to_email: str, reply_to: str = ""):
    api_key = os.getenv("BREVO_API_KEY", "").strip()
    sender_email = os.getenv("BREVO_SENDER_EMAIL", os.getenv("SMTP_EMAIL", to_email)).strip()
    if not (api_key and to_email and sender_email):
        return False, None

    body_dict = {
        "sender": {"name": "Sanmarga Website", "email": sender_email},
        "to": [{"email": to_email}],
        "subject": subject,
        "textContent": text_body
    }
    if reply_to and "@" in reply_to:
        body_dict["replyTo"] = {"email": reply_to}

    payload = json.dumps(body_dict).encode("utf-8")
    req = urllib.request.Request("https://api.brevo.com/v3/smtp/email", data=payload, headers={
        "api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json"
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300, "Email"
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="ignore")
        try:
            detail = json.loads(raw).get("message", raw)
        except Exception:
            detail = raw or str(err)
        raise RuntimeError(f"Brevo {err.code}: {detail}")


def _send_email_via_smtp(subject: str, text_body: str, to_email: str, reply_to: str = ""):
    smtp_email = os.getenv("SMTP_EMAIL", "").strip()
    smtp_pass = os.getenv("SMTP_APP_PASSWORD", "").strip()
    if not (smtp_email and smtp_pass and to_email):
        return False, None

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_email
    msg["To"] = to_email
    if reply_to and "@" in reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(text_body)

    host = "smtp.gmail.com"
    context = ssl.create_default_context()

    class _IPv4SMTP_SSL(smtplib.SMTP_SSL):
        def _get_socket(self, h, p, t):
            addr = socket.getaddrinfo(h, p, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
            sock = socket.create_connection((addr, p), t, self.source_address)
            return self.context.wrap_socket(sock, server_hostname=h)

    class _IPv4SMTP(smtplib.SMTP):
        def _get_socket(self, h, p, t):
            addr = socket.getaddrinfo(h, p, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
            return socket.create_connection((addr, p), t, self.source_address)

    last_smtp_err = None
    try:
        with _IPv4SMTP_SSL(host, 465, timeout=10, context=context) as server:
            server.login(smtp_email, smtp_pass)
            server.send_message(msg)
        return True, "Email"
    except Exception as err:
        last_smtp_err = err

    try:
        with _IPv4SMTP(host, 587, timeout=10) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(smtp_email, smtp_pass)
            server.send_message(msg)
        return True, "Email"
    except Exception as err:
        raise RuntimeError(f"SMTP blocked/unreachable ({last_smtp_err}; 587: {err})")


def _notify_admin_async(subject: str, text_body: str, reply_to: str = ""):
    """Send form/pledge notification email in the background without blocking the API response."""
    to_email = _get_admin_email()

    def _worker():
        for sender in (
            lambda: _send_email_via_brevo(subject, text_body, to_email, reply_to),
            lambda: _send_email_via_smtp(subject, text_body, to_email, reply_to),
        ):
            try:
                ok, _ = sender()
                if ok:
                    return
            except Exception as err:
                print(f"[Notify] Email delivery attempt failed: {err}")

    threading.Thread(target=_worker, daemon=True).start()


def _send_otp_via_brevo(otp: str):
    return _send_email_via_brevo(
        "Sanmarga Admin Portal - Password Reset OTP",
        f"Your Sanmarga Admin Portal OTP is: {otp}\n\nThis code is valid for 10 minutes.",
        _get_admin_email()
    )


def _send_otp_via_smtp(otp: str):
    return _send_email_via_smtp(
        "Sanmarga Admin Portal - Password Reset OTP",
        f"Your Sanmarga Admin Portal OTP is: {otp}\n\nThis code is valid for 10 minutes.",
        _get_admin_email()
    )


@app.route('/api/admin/forgot-password', methods=['POST'])
def admin_forgot_password():
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "Database is offline. Cannot process OTP reset."}), 503

    admin_phone = os.getenv("ADMIN_OTP_PHONE", "+919845458718").strip()
    existing = db_manager.db.admin_otps.find_one({"_id": "active_reset"})
    now = datetime.utcnow()
    if existing and existing.get("createdAt"):
        try:
            created = datetime.fromisoformat(existing["createdAt"])
            if (now - created).total_seconds() < 30:
                return jsonify({"success": False, "error": "Please wait 30 seconds before requesting another OTP."}), 429
        except Exception:
            pass

    otp = f"{secrets.randbelow(900000) + 100000}"
    expires_at = now + timedelta(minutes=10)
    db_manager.db.admin_otps.replace_one(
        {"_id": "active_reset"},
        {
            "_id": "active_reset",
            "otpHash": _hash_otp(otp),
            "attempts": 0,
            "createdAt": now.isoformat(),
            "expiresAt": expires_at.isoformat()
        },
        upsert=True
    )

    sent_channel = None
    last_err = None
    for sender in (
        lambda: _send_otp_via_twilio(admin_phone, otp),
        lambda: _send_otp_via_fast2sms(admin_phone, otp),
        lambda: _send_otp_via_brevo(otp),
        lambda: _send_otp_via_smtp(otp),
    ):
        try:
            ok, channel = sender()
            if ok:
                sent_channel = channel
                break
        except Exception as err:
            last_err = str(err)
            print(f"[OTP] Delivery attempt failed: {err}")

    if not sent_channel:
        db_manager.db.admin_otps.delete_one({"_id": "active_reset"})
        msg = (
            last_err
            if last_err
            else "OTP sender is not configured on the server yet. Add FAST2SMS_API_KEY (or SMTP_EMAIL + SMTP_APP_PASSWORD, or Twilio keys) in Render Environment Variables."
        )
        return jsonify({
            "success": False,
            "error": msg
        }), 400

    if sent_channel == "Email":
        to_email = os.getenv("ADMIN_OTP_EMAIL", os.getenv("SMTP_EMAIL", "")).strip()
        if "@" in to_email:
            local, domain = to_email.split("@", 1)
            masked_target = f"{local[:2]}***@{domain}"
        else:
            masked_target = "registered admin email"
    else:
        masked_target = f"+91 ••••••{admin_phone[-4:]}" if len(admin_phone) >= 4 else "registered number"
    return jsonify({
        "success": True,
        "message": f"6-digit OTP sent via {sent_channel} to {masked_target}. Valid for 10 minutes."
    })


@app.route('/api/admin/reset-with-otp', methods=['POST'])
def admin_reset_with_otp():
    if not db_manager.is_connected:
        return jsonify({"success": False, "error": "Database is offline."}), 503

    data = request.get_json(silent=True) or {}
    otp = data.get("otp", "").strip()
    new_username = data.get("username", "").strip()
    new_password = data.get("password", "").strip()

    if not otp or len(otp) != 6 or not otp.isdigit():
        return jsonify({"success": False, "error": "Please enter the 6-digit OTP."}), 400
    if not new_username or len(new_username) < 3:
        return jsonify({"success": False, "error": "Username must be at least 3 characters."}), 400
    if not new_password or len(new_password) < 8:
        return jsonify({"success": False, "error": "Password must be at least 8 characters."}), 400

    record = db_manager.db.admin_otps.find_one({"_id": "active_reset"})
    if not record:
        return jsonify({"success": False, "error": "No active OTP found. Please request a new OTP."}), 400

    try:
        if datetime.utcnow() > datetime.fromisoformat(record["expiresAt"]):
            db_manager.db.admin_otps.delete_one({"_id": "active_reset"})
            return jsonify({"success": False, "error": "OTP has expired. Please request a new OTP."}), 400
    except Exception:
        return jsonify({"success": False, "error": "Invalid OTP state. Please request a new OTP."}), 400

    if record.get("attempts", 0) >= 5:
        db_manager.db.admin_otps.delete_one({"_id": "active_reset"})
        return jsonify({"success": False, "error": "Too many incorrect attempts. Please request a new OTP."}), 429

    if not hmac.compare_digest(record.get("otpHash", ""), _hash_otp(otp)):
        db_manager.db.admin_otps.update_one({"_id": "active_reset"}, {"$inc": {"attempts": 1}})
        return jsonify({"success": False, "error": "Incorrect OTP. Please try again."}), 401

    hashed_pw = generate_password_hash(new_password)
    db_manager.db.admin_otps.delete_one({"_id": "active_reset"})
    db_manager.db.admin_users.delete_many({})
    db_manager.db.admin_users.insert_one({
        "username": new_username,
        "password": hashed_pw,
        "updatedAt": datetime.utcnow().isoformat()
    })

    env_path = os.path.join(BASE_DIR, ".env")
    try:
        set_key(env_path, "ADMIN_USERNAME", new_username)
        set_key(env_path, "ADMIN_PASSWORD", hashed_pw)
    except Exception:
        pass

    return jsonify({"success": True, "message": "Password reset and saved to MongoDB! You can now sign in."})

@app.after_request
def add_cache_headers(response):
    if request.path.endswith(('.html', '.js', '.css')) or request.path == '/':
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if request.is_secure or request.headers.get("X-Forwarded-Proto") == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

# -------------------------------------------------------------
# STATIC FILE SERVING
# -------------------------------------------------------------
@app.route('/', defaults={'path': 'index.html'})
@app.route('/<path:path>')
def serve_static(path):
    # Remove leading slash and block sensitive/backend files
    safe_path = path.lstrip('/').replace('\\', '/')
    parts = [p for p in safe_path.split('/') if p]
    blocked_names = {"Procfile", "requirements.txt", "runtime.txt", "render.yaml", "vercel.json", "README.md", "start-site.cmd"}
    if any(p.startswith('.') or p == '__pycache__' for p in parts) or safe_path in blocked_names or safe_path.endswith(('.py', '.pyc', '.env', '.mjs', '.cmd', '.yaml', '.zip')):
        return jsonify({"error": "Not found"}), 404

    full_path = os.path.join(BASE_DIR, safe_path)

    if os.path.isfile(full_path):
        return send_from_directory(BASE_DIR, safe_path)
    
    # Fallback for html pages without extension
    if os.path.isfile(full_path + '.html'):
        return send_from_directory(BASE_DIR, safe_path + '.html')

    # Default to index.html
    return send_from_directory(BASE_DIR, 'index.html')

if __name__ == '__main__':
    print("=" * 60)
    print(" SANMARGA GELEYARA BALAGA - WEB & MONGODB BACKEND")
    print(f" Web Server & API: http://127.0.0.1:{PORT}")
    print(f" Admin Dashboard:  http://127.0.0.1:{PORT}/admin.html")
    print("=" * 60)
    app.run(host='0.0.0.0', port=PORT, debug=False)

