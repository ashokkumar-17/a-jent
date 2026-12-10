"""
A-Jent (Autonomous Job Exploration and Navigation Tool) Dashboard Server
---------------------
Serves the local web dashboard at http://localhost:8765
Reads seen_jobs.json and log/cycle_stats.json — read-only, never modifies agent state.

Usage:
    python dashboard/app.py

Then open http://localhost:8765 in your browser.
"""
import json
import sys
import os
import hmac
import hashlib
import base64
import uuid
import calendar
import time
import secrets
import threading
from functools import wraps
from pathlib import Path
from datetime import datetime, timezone, timedelta
from flask import Flask, jsonify, send_from_directory, request, redirect, Response, stream_with_context, session, g
from flask_wtf.csrf import CSRFProtect, generate_csrf, CSRFError
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_limiter.errors import RateLimitExceeded

BASE_DIR = Path(os.path.dirname(os.path.abspath(__file__))).parent
SEEN_JOBS_FILE = BASE_DIR / "seen_jobs.json"
CYCLE_STATS_FILE = BASE_DIR / "log" / "cycle_stats.json"
LOG_FILE = BASE_DIR / "log" / "agent.log"
APPLIED_JOBS_FILE = BASE_DIR / "applied_jobs.json"
SUBSCRIPTIONS_FILE = BASE_DIR / "subscriptions.json"
DASHBOARD_DIR = Path(os.path.dirname(os.path.abspath(__file__)))

ALLOWED_RESUME_EXTS = {".pdf", ".docx"}
MAX_RESUME_UPLOAD_BYTES = 5 * 1024 * 1024
ADMIN_EMAILS = {
    value.strip().lower()
    for value in os.environ.get("ADMIN_EMAILS", "").split(",")
    if value.strip()
}

# ── Cashfree / Subscription config ───────────────────────────────────────────
def _load_yaml_cfg() -> dict:
    cfg_file = BASE_DIR / "config.yaml"
    if not cfg_file.exists():
        return {}
    try:
        import yaml
        with open(cfg_file, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}

_cfg = _load_yaml_cfg()

def _gcfg(key, default):
    return os.environ.get(key.upper(), _cfg.get(key.lower(), default))

CASHFREE_APP_ID     = _gcfg("cashfree_app_id", "")
CASHFREE_SECRET     = _gcfg("cashfree_secret_key", "")
CASHFREE_ENV        = _gcfg("cashfree_env", "test")   # "test" or "prod"
SUBSCRIPTION_AMT    = int(_gcfg("subscription_amount", 75))
SUBSCRIPTION_REQ    = str(_gcfg("subscription_required", "true")).lower() == "true"
SIMULATED_PAYMENTS_ENABLED = str(_gcfg("allow_simulated_payments", "false")).lower() == "true"

def _simulation_enabled() -> bool:
    """Simulated payments are development-only and must be explicitly enabled."""
    return SIMULATED_PAYMENTS_ENABLED and not IS_PRODUCTION and str(CASHFREE_ENV).lower() != "prod"

# Cashfree base URLs
_CF_BASE = (
    "https://sandbox.cashfree.com/pg"
    if CASHFREE_ENV == "test"
    else "https://api.cashfree.com/pg"
)
_CF_JS = (
    "https://sdk.cashfree.com/js/v3/cashfree.js"
    if CASHFREE_ENV == "test"
    else "https://sdk.cashfree.com/js/v3/cashfree.js"
)

app = Flask(__name__, static_folder=str(DASHBOARD_DIR), static_url_path="")
app.config["MAX_CONTENT_LENGTH"] = MAX_RESUME_UPLOAD_BYTES

# ── Session & Security Configuration ──────────────────────────────────────────
def _get_secret_key() -> str:
    env_secret = os.environ.get("SECRET_KEY") or os.environ.get("FLASK_SECRET_KEY")
    if env_secret and env_secret.strip():
        return env_secret.strip()
    cfg_secret = _cfg.get("secret_key")
    if cfg_secret and str(cfg_secret).strip():
        return str(cfg_secret).strip()
    is_prod = (
        os.environ.get("FLASK_ENV") == "production"
        or os.environ.get("ENV") == "production"
        or str(os.environ.get("PRODUCTION", "false")).lower() == "true"
    )
    if is_prod:
        raise RuntimeError("SECRET_KEY environment variable is required in production.")

    secret_file = BASE_DIR / ".flask_secret"
    if secret_file.exists():
        try:
            stored = secret_file.read_text(encoding="utf-8").strip()
            if stored:
                return stored
        except Exception:
            pass
    generated = secrets.token_hex(32)
    try:
        secret_file.write_text(generated, encoding="utf-8")
    except Exception:
        pass
    return generated

IS_PRODUCTION = (
    os.environ.get("FLASK_ENV") == "production"
    or os.environ.get("ENV") == "production"
    or str(os.environ.get("PRODUCTION", "false")).lower() == "true"
)

# ── Reverse Proxy / Client IP Handling ────────────────────────────────────────
# Do NOT blindly trust X-Forwarded-For headers from arbitrary clients.
# When running behind trusted reverse proxies (e.g. Nginx, Cloudflare, AWS ALB), set NUM_PROXIES
# to the number of upstream proxy hops.
NUM_PROXIES = int(os.environ.get("NUM_PROXIES") or os.environ.get("PROXY_FIX_NUM_PROXIES") or _gcfg("num_proxies", 0))
if NUM_PROXIES > 0:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(
        app.wsgi_app,
        x_for=NUM_PROXIES,
        x_proto=NUM_PROXIES,
        x_host=NUM_PROXIES,
        x_prefix=NUM_PROXIES
    )

SESSION_COOKIE_SECURE_CFG = (
    str(os.environ.get("SESSION_COOKIE_SECURE", "true" if IS_PRODUCTION else "false")).lower() == "true"
)

# ── Rate Limiting Storage & Policy Configuration ──────────────────────────────
RATELIMIT_STORAGE_URI = (
    os.environ.get("RATELIMIT_STORAGE_URI")
    or _gcfg("ratelimit_storage_uri", "memory://")
)

app.config.update(
    SECRET_KEY=_get_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=SESSION_COOKIE_SECURE_CFG,
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    WTF_CSRF_TIME_LIMIT=None,
    WTF_CSRF_CHECK_DEFAULT=True,
    RATELIMIT_STORAGE_URI=RATELIMIT_STORAGE_URI,
    RATELIMIT_ENABLED=str(os.environ.get("RATELIMIT_ENABLED", "true")).lower() == "true",
    RATELIMIT_LOGIN_IP=os.environ.get("RATELIMIT_LOGIN_IP") or _gcfg("ratelimit_login_ip", "10/minute"),
    RATELIMIT_LOGIN_EMAIL=os.environ.get("RATELIMIT_LOGIN_EMAIL") or _gcfg("ratelimit_login_email", "5/minute"),
    RATELIMIT_REGISTER_IP=os.environ.get("RATELIMIT_REGISTER_IP") or _gcfg("ratelimit_register_ip", "5/hour"),
)

if IS_PRODUCTION:
    if not SUBSCRIPTION_REQ:
        raise RuntimeError("SUBSCRIPTION_REQUIRED must be true in production.")
    if SIMULATED_PAYMENTS_ENABLED:
        raise RuntimeError("ALLOW_SIMULATED_PAYMENTS must be false in production.")
    if not SESSION_COOKIE_SECURE_CFG:
        raise RuntimeError("SESSION_COOKIE_SECURE must be true in production.")
    if not app.config["RATELIMIT_ENABLED"]:
        raise RuntimeError("Rate limiting must be enabled in production.")

if IS_PRODUCTION:
    if not RATELIMIT_STORAGE_URI.startswith(("redis://", "rediss://")):
        raise RuntimeError("RATELIMIT_STORAGE_URI must point to Redis in production.")
    try:
        import redis
        redis.Redis.from_url(RATELIMIT_STORAGE_URI, socket_connect_timeout=3).ping()
    except Exception as exc:
        raise RuntimeError("The production Redis rate-limit backend is unreachable.") from exc

    credentials_configured = bool(
        CASHFREE_APP_ID and CASHFREE_SECRET
        and "YOUR_CASHFREE" not in CASHFREE_APP_ID
        and "YOUR_CASHFREE" not in CASHFREE_SECRET
    )
    if not credentials_configured:
        raise RuntimeError("Cashfree sandbox/live credentials must be configured in production.")

limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    storage_uri=app.config["RATELIMIT_STORAGE_URI"],
    default_limits=[],
)

csrf = CSRFProtect(app)

@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    return jsonify({"error": f"CSRF validation failed: {e.description}"}), 400

@app.errorhandler(RateLimitExceeded)
def handle_rate_limit_exceeded(e):
    return jsonify({"error": "Too many requests. Please try again later."}), 429

@app.after_request
def inject_csrf_cookie(response):
    try:
        token = generate_csrf()
        response.set_cookie(
            "csrf_token",
            token,
            samesite="Lax",
            secure=app.config["SESSION_COOKIE_SECURE"],
            httponly=False,
            path="/",
        )
    except Exception:
        pass
    return response

@app.route("/api/csrf-token")
def api_csrf_token():
    return jsonify({"csrf_token": generate_csrf()})

import requests as _requests   # for Cashfree API calls

import sys
sys.path.insert(0, str(BASE_DIR))
import db


# ── Backfill existing subscribers into users.json on startup ─────────────────

def _backfill_subscribers():
    """Sync legacy development subscriptions into the user store.

    Production subscriptions are managed by MongoDB and must never be imported
    from a local JSON file. In particular, stale local records must not restore
    expired entitlements during application startup.
    """
    if IS_PRODUCTION:
        app.logger.info("[Subscription] Skipping legacy JSON backfill in production")
        return

    if not SUBSCRIPTIONS_FILE.exists():
        return
    try:
        with open(SUBSCRIPTIONS_FILE, "r", encoding="utf-8") as f:
            subs = json.load(f)
    except Exception:
        return

    now = datetime.now(timezone.utc)
    users = db.load_users()

    for sub in subs.get("subscribers", []):
        if sub.get("status") != "active":
            continue
        email = (sub.get("email") or "").strip().lower()
        if not email:
            continue
        # Skip if already in users.json with active status
        existing = users.get(email, {})
        if existing.get("subscription_status") == "active":
            continue
        user_id = existing.get("user_id") or db.generate_user_id()
        plan = sub.get("plan", "monthly")
        user_doc = {
            **existing,
            "user_id": user_id,
            "email": email,
            "name": sub.get("name") or existing.get("name") or email.split("@")[0],
            "subscription_status": "active",
            "plan": plan,
            "subscribed_at": sub.get("subscribed_at", now.isoformat()),
        }
        if sub.get("order_id"):
            user_doc["order_id"] = sub["order_id"]
        if sub.get("payment_id"):
            user_doc["payment_id"] = sub["payment_id"]
        if "created_at" not in user_doc:
            user_doc["created_at"] = now.isoformat()
        db.save_user(user_doc)

_backfill_subscribers()


# -- Helpers ------------------------------------------------------------------

def load_seen(user_id: str = None) -> dict:
    return db.load_seen(user_id=user_id)


def load_cycle_stats() -> list:
    return db.load_cycle_stats()


def tail_log(n: int = 200) -> list:
    if not LOG_FILE.exists():
        return []
    try:
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return [l.rstrip() for l in lines[-n:]]
    except Exception:
        return []


# -- Subscription helpers ------------------------------------------------------

def load_subscriptions() -> dict:
    if not SUBSCRIPTIONS_FILE.exists():
        return {"subscribers": []}
    try:
        with open(SUBSCRIPTIONS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"subscribers": []}


def save_subscriptions(data: dict):
    with open(SUBSCRIPTIONS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def get_active_subscriber(email: str = None) -> dict | None:
    """Return an active entitlement only for the explicitly requested account."""
    if not SUBSCRIPTION_REQ:
        return {"email": "dev-bypass", "status": "active", "plan": "dev"}
    if not email:
        return None
    user = db.load_users().get(email.strip().lower())
    if not user or not _user_has_active_subscription(user):
        return None
    return user


def _cf_headers() -> dict:
    return {
        "x-client-id": CASHFREE_APP_ID,
        "x-client-secret": CASHFREE_SECRET,
        "x-api-version": "2023-08-01",
        "Content-Type": "application/json",
    }



# -- Authentication API Routes & Session Helpers -----------------------------

def get_current_user() -> dict | None:
    """Retrieve current authenticated user strictly from the validated Flask session."""
    if hasattr(g, "_authenticated_user"):
        return g._authenticated_user
    uid = session.get("user_id")
    if not uid:
        g._authenticated_user = None
        return None
    users = db.load_users()
    user = next((u for u in users.values() if u.get("user_id") == uid), None)
    g._authenticated_user = user
    return user


def _get_current_user_id() -> str | None:
    """Return user_id of current authenticated user strictly from session, or None."""
    user = get_current_user()
    return user["user_id"] if user else None


def _find_session_user() -> dict | None:
    """Backward-compatible helper: retrieve authenticated user only from session."""
    return get_current_user()


def _public_user(user: dict) -> dict:
    return {
        "user_id": user.get("user_id", ""),
        "email": user.get("email", ""),
        "name": user.get("name", ""),
        "plan": user.get("plan", ""),
        "subscription_status": user.get("subscription_status", ""),
    }


def login_required(f):
    """Decorator: ensure request is authenticated via validated session.

    Rejects unauthenticated requests without exposing data:
    - API/JSON requests return a 401 JSON error.
    - Browser page requests redirect to the login page ('/').
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_current_user()
        if not user:
            if request.path.startswith("/api/") or request.is_json or request.accept_mimetypes.best == "application/json":
                return jsonify({"error": "Authentication required. Please log in."}), 401
            return redirect("/")
        return f(*args, **kwargs)
    return decorated


# Reusable alias for protected routes
require_auth = login_required


# ── Rate Limiting Key Functions & Dynamic Limit Callables ─────────────────────

def _get_login_email_key() -> str:
    """Extract email for account-based rate limiting to prevent distributed brute-force attacks.
    Falls back to remote IP if email is absent, ensuring rate-limiting applies.
    """
    try:
        body = request.get_json(silent=True) or {}
        email = (body.get("email") or "").strip().lower()
        if email:
            return f"email:{email}"
    except Exception:
        pass
    return f"ip:{get_remote_address()}"


def _login_ip_limit():
    return app.config.get("RATELIMIT_LOGIN_IP", "10/minute")


def _login_email_limit():
    return app.config.get("RATELIMIT_LOGIN_EMAIL", "5/minute")


def _register_ip_limit():
    return app.config.get("RATELIMIT_REGISTER_IP", "5/hour")


@app.route("/api/auth/register", methods=["POST"])
@limiter.limit(_register_ip_limit, key_func=get_remote_address)
def api_auth_register():
    body = request.get_json(force=True) or {}
    email    = (body.get("email") or "").strip().lower()
    password = (body.get("password") or "").strip()
    name     = (body.get("name") or "").strip()
    
    if not email or "@" not in email:
        return jsonify({"error": "Valid email address required"}), 400
    if not password or len(password) < 12:
        return jsonify({"error": "Password must be at least 12 characters"}), 400

    user = db.create_user(email, password, name)
    if not user:
        return jsonify({"error": "Email is already registered. Please login instead."}), 400

    session.clear()
    session["user_id"] = user["user_id"]
    session.permanent = True

    return jsonify({"success": True, "authenticated": True, "user": _public_user(user)})


@app.route("/api/auth/login", methods=["POST"])
@limiter.limit(_login_ip_limit, key_func=get_remote_address)
@limiter.limit(_login_email_limit, key_func=_get_login_email_key)
def api_auth_login():
    body = request.get_json(force=True) or {}
    email    = (body.get("email") or "").strip().lower()
    password = (body.get("password") or "").strip()

    user = db.authenticate_user(email, password)
    if not user:
        return jsonify({"error": "Invalid email or password"}), 401

    session.clear()
    session["user_id"] = user["user_id"]
    session.permanent = True

    return jsonify({"success": True, "authenticated": True, "user": _public_user(user)})


@app.route("/api/auth/me")
@login_required
def api_auth_me():
    user = get_current_user()
    profile = db.get_user_profile(user["user_id"])
    return jsonify({"authenticated": True, "user": _public_user(user), "profile": profile})


@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    session.clear()
    response = jsonify({"success": True, "authenticated": False})
    response.delete_cookie("a_jent_user_id", path="/")
    response.delete_cookie("jent_user_id", path="/")
    return response


# -- API Routes ---------------------------------------------------------------

@app.route("/api/jobs")
@require_auth
def api_jobs():
    uid = _get_current_user_id()
    seen = load_seen(user_id=uid)
    jobs = []
    for jid, info in seen.items():
        if not isinstance(info, dict) or not info.get("title"):
            continue
        jobs.append({
            "id": jid,
            "title": info.get("title", ""),
            "company": info.get("company", ""),
            "url": info.get("url", ""),
            "source": info.get("source", ""),
            "location": info.get("location", ""),
            "score": info.get("score", 0),
            "found_at": info.get("found_at", ""),
        })
    jobs.sort(key=lambda j: (j["score"], j["found_at"]), reverse=True)

    min_score = float(request.args.get("min_score", 0))
    source_filter = request.args.get("source", "").strip().lower()
    if min_score > 0:
        jobs = [j for j in jobs if j["score"] >= min_score]
    if source_filter:
        jobs = [j for j in jobs if source_filter in j["source"].lower()]

    return jsonify({"jobs": jobs, "total": len(jobs)})


@app.route("/api/stats")
@require_auth
def api_stats():
    uid = _get_current_user_id()
    seen = load_seen(user_id=uid)
    cycles = db.load_cycle_stats(user_id=uid)

    total_seen = len(seen)
    total_matches = sum(
        1 for info in seen.values()
        if isinstance(info, dict) and info.get("score", 0) > 0 and info.get("title")
    )
    source_counts = {}
    for info in seen.values():
        if not isinstance(info, dict) or not info.get("source"):
            continue
        src = info["source"]
        source_counts[src] = source_counts.get(src, 0) + 1

    applied_count = len(db.load_applied(user_id=uid))

    return jsonify({
        "total_seen": total_seen,
        "total_matches": total_matches,
        "total_applied": applied_count,
        "last_cycle": cycles[-1] if cycles else None,
        "source_breakdown": source_counts,
        "recent_cycles": cycles[-20:] if cycles else [],
    })


def _can_view_global_logs(user: dict) -> bool:
    """Global process logs can expose other tenants' activity; production is admin-only."""
    return not IS_PRODUCTION or bool(user and user.get("email", "").strip().lower() in ADMIN_EMAILS)


@app.route("/api/log")
@require_auth
def api_log():
    if not _can_view_global_logs(get_current_user()):
        return jsonify({"error": "Administrator access required."}), 403
    n = int(request.args.get("n", 150))
    return jsonify({"lines": tail_log(n)})


@app.route("/api/log/stream")
@require_auth
def api_log_stream():
    """Server-Sent Events stream for live log tailing."""
    if not _can_view_global_logs(get_current_user()):
        return jsonify({"error": "Administrator access required."}), 403

    def generate():
        last_size = 0
        last_line_count = 0
        # Send initial backlog (last 80 lines)
        initial = tail_log(80)
        for line in initial:
            yield f"data: {json.dumps({'line': line, 'initial': True})}\n\n"
        last_line_count = sum(1 for _ in open(LOG_FILE, 'r', encoding='utf-8', errors='replace')) if LOG_FILE.exists() else 0
        # Stream new lines as they appear
        while True:
            time.sleep(1.5)
            if not LOG_FILE.exists():
                continue
            try:
                with open(LOG_FILE, 'r', encoding='utf-8', errors='replace') as f:
                    lines = f.readlines()
                current_count = len(lines)
                if current_count > last_line_count:
                    new_lines = lines[last_line_count:]
                    for line in new_lines:
                        yield f"data: {json.dumps({'line': line.rstrip(), 'initial': False})}\n\n"
                    last_line_count = current_count
            except Exception:
                pass
    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection': 'keep-alive',
        }
    )


@app.route("/api/subscribe-email", methods=["POST"])
def api_subscribe_email():
    """Save a free email subscription for notifications (no payment required)."""
    body = request.get_json(force=True) or {}
    email = (body.get("email") or "").strip().lower()
    name  = (body.get("name") or "").strip()
    if not email or "@" not in email:
        return jsonify({"error": "Valid email is required"}), 400
    subs = load_subscriptions()
    # Check if already registered
    for sub in subs.get("subscribers", []):
        if sub.get("email", "").lower() == email and sub.get("status") == "active":
            return jsonify({"success": True, "message": "Already registered", "email": email})
    # Mark old active subs as superseded
    for sub in subs.get("subscribers", []):
        if sub.get("status") == "active" and sub.get("plan") == "notify":
            sub["status"] = "superseded"
    subs.setdefault("subscribers", []).append({
        "email": email,
        "name": name,
        "subscribed_at": datetime.now(timezone.utc).isoformat(),
        "status": "active",
        "plan": "notify",
        "order_id": None,
        "payment_id": None,
        "amount": 0,
    })
    save_subscriptions(subs)

    # ── Sync into users.json so the agent emails this subscriber ──────────────
    import hashlib as _hl
    users = db.load_users()
    existing = users.get(email, {})
    user_id = existing.get("user_id") or db.generate_user_id()
    user_doc = {
        **existing,
        "user_id": user_id,
        "email": email,
        "name": name or existing.get("name") or email.split("@")[0],
        "subscription_status": "active",
        "plan": "notify",
    }
    if "created_at" not in user_doc:
        user_doc["created_at"] = datetime.now(timezone.utc).isoformat()
    db.save_user(user_doc)

    return jsonify({"success": True, "message": f"Email {email} registered for notifications", "email": email})


@app.route("/api/health")
def api_health():
    # Keep unauthenticated health checks intentionally non-diagnostic.
    return jsonify({
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })


# -- Subscription API Routes --------------------------------------------------

@app.route("/api/subscription-status")
@login_required
def api_subscription_status():
    user = get_current_user()

    status = user.get("subscription_status", "inactive")
    plan = user.get("plan", "trial")
    subscribed_at_str = user.get("subscribed_at") or user.get("created_at")
    expires_at_str = user.get("subscription_expires_at")

    now = datetime.now(timezone.utc)
    days_left = 0
    if expires_at_str:
        try:
            exp_date = datetime.fromisoformat(expires_at_str)
            days_left = max(0, (exp_date - now).days)
        except Exception:
            days_left = 7
    elif subscribed_at_str:
        try:
            duration = 31 if plan == "monthly" else 7
            sub_date = datetime.fromisoformat(subscribed_at_str)
            exp_date = sub_date + timedelta(days=duration)
            days_left = max(0, (exp_date - now).days)
        except Exception:
            days_left = 7

    if not SUBSCRIPTION_REQ:
        is_active = True
    elif status in ("active", "trial", "dev"):
        if days_left > 0 or (expires_at_str and datetime.fromisoformat(expires_at_str) > now):
            is_active = True
        else:
            is_active = False
            user["subscription_status"] = "expired"
            db.save_user(user)
            status = "expired"
    else:
        is_active = False

    return jsonify({
        "authenticated": True,
        "user_id": user.get("user_id"),
        "email": user.get("email"),
        "name": user.get("name"),
        "active": is_active,
        "status": status,
        "subscription_status": status,
        "plan": plan,
        "subscribed_at": subscribed_at_str,
        "subscription_expires_at": expires_at_str,
        "days_left": days_left,
        "amount": SUBSCRIPTION_AMT,
        "subscription_required": SUBSCRIPTION_REQ,
    })


ALLOWED_SUBSCRIPTION_PLANS = {"monthly", "trial", "notify", "dev"}


@app.route("/api/create-order", methods=["POST"])
@login_required
def api_create_order():
    """Create a Cashfree order or simulated activation for the authenticated session user."""
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401

    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "Invalid request body"}), 400

    # Validate plan if requested
    req_plan = body.get("plan", "monthly")
    if req_plan and req_plan not in ALLOWED_SUBSCRIPTION_PLANS:
        return jsonify({
            "error": f"Invalid plan requested: {req_plan}. Allowed plans: {', '.join(sorted(ALLOWED_SUBSCRIPTION_PLANS))}"
        }), 400

    customer_name = (user.get("name") or "").strip() or user["email"].split("@")[0]
    customer_email = user["email"].strip().lower()
    user_id = user["user_id"]

    order_id = f"a_jent_{user_id}_{uuid.uuid4().hex}"

    credentials_configured = bool(
        CASHFREE_APP_ID and CASHFREE_SECRET
        and "YOUR_CASHFREE" not in CASHFREE_APP_ID
        and "YOUR_CASHFREE" not in CASHFREE_SECRET
    )
    simulation_requested = bool(body.get("simulate"))

    if simulation_requested and not _simulation_enabled():
        return jsonify({"error": "Simulated payments are disabled."}), 403
    if not credentials_configured and not _simulation_enabled():
        return jsonify({"error": "Payment gateway is not configured."}), 503
    if simulation_requested or not credentials_configured:
        _activate_subscription(
            email=customer_email,
            name=customer_name,
            order_id=order_id,
            payment_id=f"sim_{uuid.uuid4().hex[:8]}",
            amount=SUBSCRIPTION_AMT,
            user_id=user_id,
            plan=req_plan,
        )
        return jsonify({
            "success": True,
            "simulated": True,
            "message": f"Development-mode subscription activated for {customer_email}.",
            "order_id": order_id,
            "plan": req_plan,
        })

    raw_phone = (body.get("phone") or "").strip() or "9999999999"
    customer_phone = "".join(c for c in raw_phone if c.isdigit())
    if len(customer_phone) < 10:
        customer_phone = "9999999999"

    return_url = request.host_url.rstrip("/") + f"/api/payment-success?order_id={order_id}&email={customer_email}"

    payload = {
        "order_id": order_id,
        "order_amount": SUBSCRIPTION_AMT,
        "order_currency": "INR",
        "order_note": f"A-Jent Monthly Subscription for {customer_email}",
        "customer_details": {
            "customer_id": f"a_jent_{user_id}",
            "customer_name": customer_name,
            "customer_email": customer_email,
            "customer_phone": customer_phone,
        },
        "order_meta": {
            "return_url": return_url,
            "notify_url": request.host_url.rstrip("/") + "/api/payment-webhook",
        },
    }

    try:
        resp = _requests.post(
            f"{_CF_BASE}/orders",
            json=payload,
            headers=_cf_headers(),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        return jsonify({
            "order_id": order_id,
            "payment_session_id": data.get("payment_session_id", ""),
            "cf_js": _CF_JS,
            "env": CASHFREE_ENV,
        })
    except Exception as e:
        import logging
        logging.getLogger("dashboard").warning("[Payment] Cashfree order creation error: %s", type(e).__name__)
        return jsonify({"error": "Payment order creation failed. Please try again later."}), 502


@app.route("/api/payment-success")
def api_payment_success():
    """Cashfree redirects here after payment. Verify and activate subscription."""
    order_id = (request.args.get("order_id") or "").strip()

    activated = False
    credentials_configured = bool(
        CASHFREE_APP_ID and CASHFREE_SECRET
        and "YOUR_CASHFREE" not in CASHFREE_APP_ID
        and "YOUR_CASHFREE" not in CASHFREE_SECRET
    )
    if order_id and credentials_configured:
        try:
            if order_id.replace("_", "").replace("-", "").isalnum() and len(order_id) <= 100:
                resp = _requests.get(
                    f"{_CF_BASE}/orders/{order_id}",
                    headers=_cf_headers(),
                    timeout=15,
                )
                resp.raise_for_status()
                order_data = resp.json()
                status = order_data.get("order_status", "")
                customer = order_data.get("customer_details") or {}
                customer_email = (customer.get("customer_email") or "").strip().lower()
                account = db.load_users().get(customer_email, {})
                expected_customer_id = f"a_jent_{account.get('user_id', '')}"
                amount_matches = float(order_data.get("order_amount", 0)) == float(SUBSCRIPTION_AMT)
                currency_matches = order_data.get("order_currency") == "INR"
                if (
                    status == "PAID"
                    and account
                    and customer.get("customer_id") == expected_customer_id
                    and order_id.startswith(f"a_jent_{account.get('user_id', '')}_")
                    and amount_matches
                    and currency_matches
                ):
                    payments = order_data.get("order_payment_details", {})
                    payment_id = str(payments.get("payment_id", order_id))
                    _activate_subscription(
                        email=customer_email,
                        name=customer.get("customer_name", ""),
                        order_id=order_id,
                        payment_id=payment_id,
                        amount=SUBSCRIPTION_AMT,
                        user_id=account.get("user_id"),
                    )
                    activated = True
        except Exception as e:
            import logging
            logging.getLogger("dashboard").warning("[Payment] Cashfree payment-success error: %s", type(e).__name__)

    # Redirect back to dashboard with status param
    return redirect(f"/?sub={'success' if activated else 'pending'}")


@app.route("/api/verify-payment", methods=["POST"])
@login_required
def api_verify_payment():
    """Verify an order and activate subscription for the authenticated session user."""
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401

    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "Invalid request body"}), 400

    order_id = (body.get("order_id") or "").strip()
    if not order_id:
        return jsonify({"error": "order_id required"}), 400

    # Ensure order_id contains safe identifier characters
    if not order_id.replace("_", "").replace("-", "").isalnum() or len(order_id) > 100:
        return jsonify({"error": "Invalid order_id format"}), 400

    # Always enforce authenticated user identity
    customer_email = user["email"].strip().lower()
    customer_name = (user.get("name") or "").strip() or customer_email.split("@")[0]
    user_id = user["user_id"]

    # Orders are scoped to the authenticated account; this also prevents cross-user verification.
    if not order_id.startswith(f"a_jent_{user_id}_"):
        return jsonify({"error": "Order does not belong to the authenticated user."}), 403

    credentials_configured = bool(
        CASHFREE_APP_ID and CASHFREE_SECRET
        and "YOUR_CASHFREE" not in CASHFREE_APP_ID
        and "YOUR_CASHFREE" not in CASHFREE_SECRET
    )
    if not credentials_configured:
        if not _simulation_enabled():
            return jsonify({"error": "Payment gateway is not configured."}), 503
        _activate_subscription(
            email=customer_email,
            name=customer_name,
            order_id=order_id,
            payment_id=f"sim_{uuid.uuid4().hex[:8]}",
            amount=SUBSCRIPTION_AMT,
            user_id=user_id,
        )
        return jsonify({"success": True, "status": "PAID", "simulated": True})

    try:
        resp = _requests.get(
            f"{_CF_BASE}/orders/{order_id}",
            headers=_cf_headers(),
            timeout=15,
        )
        resp.raise_for_status()
        order_data = resp.json()
        status = order_data.get("order_status", "")

        if status == "PAID":
            order_customer = order_data.get("customer_details") or {}
            amount_matches = float(order_data.get("order_amount", 0)) == float(SUBSCRIPTION_AMT)
            if (
                order_customer.get("customer_email", "").strip().lower() != customer_email
                or order_customer.get("customer_id") != f"a_jent_{user_id}"
                or order_data.get("order_currency") != "INR"
                or not amount_matches
            ):
                return jsonify({"error": "Payment order does not match this account or subscription amount."}), 400
            payments = order_data.get("order_payment_details", {})
            payment_id = str(payments.get("payment_id", order_id))
            _activate_subscription(
                email=customer_email,
                name=customer_name,
                order_id=order_id,
                payment_id=payment_id,
                amount=SUBSCRIPTION_AMT,
                user_id=user_id,
            )
            return jsonify({"success": True, "status": status})
        return jsonify({"success": False, "status": status})
    except Exception as e:
        import logging
        logging.getLogger("dashboard").warning("[Payment] Cashfree verify-payment error: %s", type(e).__name__)
        return jsonify({"error": "Payment verification failed. Please try again later."}), 502


def _verify_cashfree_webhook_signature(raw_body: bytes, signature: str, timestamp: str, secret: str) -> bool:
    """Verify Cashfree HMAC-SHA256 over timestamp + raw request body."""
    if not raw_body or not signature or not timestamp or not secret:
        return False
    try:
        signed_payload = timestamp.encode("latin-1") + raw_body
        expected = base64.b64encode(
            hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).digest()
        ).decode("ascii")
        return hmac.compare_digest(expected, signature)
    except (UnicodeEncodeError, ValueError, TypeError):
        return False

@app.route("/api/payment-webhook", methods=["POST"])
@csrf.exempt
def api_payment_webhook():
    """Cashfree server-to-server payment notification. Handles payloads safely."""
    raw_body = request.get_data(cache=True)
    signature = request.headers.get("x-webhook-signature", "")
    timestamp = request.headers.get("x-webhook-timestamp", "")
    if not _verify_cashfree_webhook_signature(raw_body, signature, timestamp, CASHFREE_SECRET):
        return jsonify({"status": "error", "message": "Invalid webhook signature"}), 401
    # Cashfree timestamps are Unix milliseconds. Reject stale/future signed payloads
    # so a captured webhook cannot be replayed indefinitely.
    try:
        timestamp_ms = int(timestamp)
        event_time = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)
        age_seconds = (datetime.now(timezone.utc) - event_time).total_seconds()
        if age_seconds < -60 or age_seconds > 300:
            return jsonify({"status": "error", "message": "Webhook timestamp outside allowed window"}), 401
    except (TypeError, ValueError, OverflowError, OSError):
        return jsonify({"status": "error", "message": "Invalid webhook timestamp"}), 401

    try:
        data = json.loads(raw_body.decode("utf-8"))
        if not isinstance(data, dict):
            return jsonify({"status": "error", "message": "Invalid payload format"}), 400

        event_data = data.get("data", {})
        if not isinstance(event_data, dict):
            return jsonify({"status": "error", "message": "Invalid payload format"}), 400
        order = event_data.get("order") or {}
        payment = event_data.get("payment") or {}
        customer = event_data.get("customer_details") or {}
        if not all(isinstance(value, dict) for value in (order, payment, customer)):
            return jsonify({"status": "error", "message": "Invalid payment event"}), 400
        if payment.get("payment_status") == "SUCCESS":
            order_id = str(order.get("order_id", ""))
            payment_id = str(payment.get("cf_payment_id", order_id))
            customer_email = (customer.get("customer_email") or "").strip().lower()
            account = db.load_users().get(customer_email, {})
            expected_customer_id = f"a_jent_{account.get('user_id', '')}"
            try:
                amount_matches = float(order.get("order_amount", 0)) == float(SUBSCRIPTION_AMT)
            except (TypeError, ValueError):
                amount_matches = False
            if (
                not account
                or customer.get("customer_id") != expected_customer_id
                or not order_id.startswith(f"a_jent_{account.get('user_id', '')}_")
                or not amount_matches
                or order.get("order_currency") != "INR"
            ):
                return jsonify({"status": "error", "message": "Payment order validation failed"}), 400
            _activate_subscription(
                email=customer_email,
                name=customer.get("customer_name", ""),
                order_id=order_id,
                payment_id=payment_id,
                amount=SUBSCRIPTION_AMT,
                user_id=account.get("user_id"),
            )
    except Exception as e:
        import logging
        logging.getLogger("dashboard").warning("[Payment] Webhook processing exception: %s", type(e).__name__)
        return jsonify({"status": "error", "message": "Webhook processing error"}), 400
    return jsonify({"status": "ok"})


def _activate_subscription(email, name, order_id, payment_id, amount, user_id=None, plan="monthly"):
    """Write subscriber record to subscriptions.json and sync into users.json/MongoDB.
    
    Ensures idempotency:
    - If order_id already exists in subscriptions.json, updates existing record.
    - Supersedes previous active records for the same email.
    - Validates plan name and calculates duration.
    - Preserves user account state and random user_id.
    """
    email_clean = (email or "").strip().lower()
    if not email_clean:
        return None
    if order_id:
        if not db.claim_payment_order(order_id, email_clean, payment_id, amount, plan):
            # Duplicate delivery: do not touch expiry or overwrite the current account state.
            return db.load_users().get(email_clean)

    # MongoDB is the production source of truth; subscriptions.json is development-only.
    subs = {"subscribers": []} if IS_PRODUCTION else load_subscriptions()
    now = datetime.now(timezone.utc)
    plan_clean = plan if plan in ALLOWED_SUBSCRIPTION_PLANS else "monthly"
    duration_days = 31 if plan_clean == "monthly" else 7

    subscribers = subs.get("subscribers", [])
    
    # Check for existing record with same order_id for idempotency
    existing_sub = None
    if order_id:
        for s in subscribers:
            if s.get("order_id") == order_id:
                existing_sub = s
                break

    if existing_sub:
        # A duplicate delivery must not extend an existing entitlement.
        existing_sub["status"] = "active"
        existing_sub["plan"] = plan_clean
        existing_sub["amount"] = amount
        existing_sub["payment_id"] = payment_id or existing_sub.get("payment_id")
        existing_sub.setdefault("subscribed_at", now.isoformat())
        existing_sub["updated_at"] = now.isoformat()
    else:
        # Supersede old active subscriptions for this email
        for s in subscribers:
            if s.get("email", "").lower() == email_clean and s.get("status") == "active":
                s["status"] = "superseded"
        subscribers.append({
            "email": email_clean,
            "name": name,
            "order_id": order_id,
            "payment_id": payment_id,
            "amount": amount,
            "subscribed_at": now.isoformat(),
            "status": "active",
            "plan": plan_clean,
        })

    subs["subscribers"] = subscribers
    if not IS_PRODUCTION:
        save_subscriptions(subs)

    # ── Sync into user storage with personalized expiry ──────────────────────────
    users = db.load_users()
    existing = users.get(email_clean, {})
    uid = user_id or existing.get("user_id") or db.generate_user_id()
    # Replayed order IDs retain the original paid-through date.
    original_subscription_time = now
    if existing_sub:
        try:
            original_subscription_time = datetime.fromisoformat(existing_sub.get("subscribed_at", now.isoformat()))
            if original_subscription_time.tzinfo is None:
                original_subscription_time = original_subscription_time.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            original_subscription_time = now
    user_doc = {
        **existing,
        "user_id": uid,
        "email": email_clean,
        "name": name or existing.get("name") or email_clean.split("@")[0],
        "subscription_status": "active",
        "plan": plan_clean,
        "subscribed_at": original_subscription_time.isoformat(),
        "subscription_expires_at": (original_subscription_time + timedelta(days=duration_days)).isoformat(),
        "order_id": order_id,
        "payment_id": payment_id,
    }
    if "created_at" not in user_doc:
        user_doc["created_at"] = now.isoformat()
    try:
        db.save_user(user_doc)
    except Exception:
        # A claimed order must not become permanently un-retryable if the
        # entitlement write fails. Cashfree retries can safely reclaim it.
        if order_id:
            try:
                db.release_payment_order(order_id)
            except Exception:
                app.logger.exception("[Payment] Could not release failed order claim")
        raise
    return user_doc



def _extract_resume_text(path) -> str:
    """Extract plain text from a PDF or DOCX resume file."""
    ext = str(path).lower().rsplit(".", 1)[-1]
    try:
        if ext == "pdf":
            import pdfplumber
            parts = []
            with pdfplumber.open(str(path)) as pdf:
                for page in pdf.pages:
                    parts.append(page.extract_text() or "")
            return "\n".join(parts)
        elif ext in ("docx", "doc"):
            import docx as _docx
            d = _docx.Document(str(path))
            return "\n".join(p.text for p in d.paragraphs)
    except Exception as e:
        app.logger.warning(f"[Resume] Could not parse {path}: {e}")
    return ""


def _resume_storage_dir(user_id: str) -> Path:
    """Derive a non-user-controlled private directory name for resume storage."""
    digest = hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()[:24]
    return BASE_DIR / "uploads" / "resumes" / digest


def _ensure_user_resumes(user: dict) -> list:
    """Ensure user has a 'resumes' list and a primary resume. Backfills existing resume if needed."""
    if not user:
        return []
    resumes = user.get("resumes")
    if resumes is None:
        resumes = []
        user["resumes"] = resumes

    # Backward compatibility: if user has existing resume_text or resume_filename but empty resumes
    if not resumes and (user.get("resume_text") or user.get("resume_filename")):
        fn = user.get("resume_filename") or "resume.pdf"
        # Resolve legacy files only inside this account's private upload directory.
        uid = str(user.get("user_id") or "")
        fpath = _resume_storage_dir(uid) / fn
        size_bytes = fpath.stat().st_size if fpath.is_file() else len((user.get("resume_text") or "").encode("utf-8"))
        res_id = f"res_{uuid.uuid4().hex[:8]}"
        initial_entry = {
            "id": res_id,
            "filename": fn,
            "size_bytes": size_bytes,
            "size_kb": round(size_bytes / 1024, 1),
            "uploaded_at": user.get("resume_updated_at") or user.get("created_at") or datetime.now(timezone.utc).isoformat(),
            "resume_text": user.get("resume_text", ""),
            "is_primary": True,
            "file_path": str(fpath) if fpath.exists() else "",
        }
        resumes.append(initial_entry)
        user["primary_resume_id"] = res_id
        db.save_user(user)

    # Ensure strictly one resume is primary
    if resumes:
        primary_count = sum(1 for r in resumes if r.get("is_primary"))
        if primary_count == 0:
            resumes[0]["is_primary"] = True
            user["primary_resume_id"] = resumes[0]["id"]
            user["resume_filename"] = resumes[0]["filename"]
            user["resume_text"] = resumes[0].get("resume_text", "")
            user["resume_updated_at"] = resumes[0].get("uploaded_at") or datetime.now(timezone.utc).isoformat()
            db.save_user(user)
        elif primary_count > 1:
            primary_id = user.get("primary_resume_id")
            found = False
            for r in resumes:
                if not found and (r.get("id") == primary_id or primary_id is None):
                    r["is_primary"] = True
                    found = True
                else:
                    r["is_primary"] = False
            db.save_user(user)

    return resumes


@app.route("/api/resume-status")
@login_required
def api_resume_status():
    user = get_current_user()
    resumes = _ensure_user_resumes(user)
    primary = next((r for r in resumes if r.get("is_primary")), None)
    
    primary_info = None
    if primary:
        primary_info = {
            "id": primary["id"],
            "filename": primary["filename"],
            "size_bytes": primary.get("size_bytes", 0),
            "size_kb": primary.get("size_kb", 0),
            "modified": primary.get("uploaded_at"),
            "chars_extracted": len(primary.get("resume_text", "")),
            "is_primary": True,
        }
    
    resumes_summary = [
        {
            "id": r["id"],
            "filename": r["filename"],
            "size_bytes": r.get("size_bytes", 0),
            "size_kb": r.get("size_kb", 0),
            "uploaded_at": r.get("uploaded_at"),
            "is_primary": bool(r.get("is_primary")),
            "chars_extracted": len(r.get("resume_text", "")),
        }
        for r in resumes
    ]

    return jsonify({
        "authenticated": True,
        "resume": primary_info,
        "has_resume": primary_info is not None,
        "resumes": resumes_summary,
        "primary_resume_id": primary.get("id") if primary else None,
        "primary_resume_filename": primary.get("filename") if primary else None,
    })


@app.route("/api/upload-resume", methods=["POST"])
@require_auth
def api_upload_resume():
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400
    f = request.files["file"]
    if not f.filename:
        return jsonify({"error": "Empty filename"}), 400

    orig_filename = Path(f.filename).name
    ext = Path(orig_filename).suffix.lower()
    if ext not in ALLOWED_RESUME_EXTS:
        return jsonify({"error": f"Unsupported file type '{ext}'. Use PDF or DOCX."}), 400
    header = f.stream.read(8)
    f.stream.seek(0)
    if (ext == ".pdf" and not header.startswith(b"%PDF-")) or (ext == ".docx" and not header.startswith(b"PK\x03\x04")):
        return jsonify({"error": "File content does not match the selected PDF/DOCX type."}), 400

    uid = _get_current_user_id()
    user = _find_session_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401

    res_id = f"res_{uuid.uuid4().hex[:8]}"
    user_resumes_dir = _resume_storage_dir(uid)
    user_resumes_dir.mkdir(parents=True, exist_ok=True)

    saved_file_path = user_resumes_dir / f"{res_id}_{orig_filename}"
    f.save(str(saved_file_path))
    stat = saved_file_path.stat()

    resume_text = _extract_resume_text(saved_file_path)

    _ensure_user_resumes(user)
    resumes = user.get("resumes", [])

    # Mark all other resumes as non-primary
    for r in resumes:
        r["is_primary"] = False

    new_resume = {
        "id": res_id,
        "filename": orig_filename,
        "size_bytes": stat.st_size,
        "size_kb": round(stat.st_size / 1024, 1),
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
        "resume_text": resume_text,
        "is_primary": True,
        "file_path": str(saved_file_path),
    }
    # Prepend new resume to list so latest is on top
    resumes.insert(0, new_resume)
    user["resumes"] = resumes
    user["primary_resume_id"] = res_id
    user["resume_filename"] = orig_filename
    user["resume_text"] = resume_text
    user["resume_updated_at"] = new_resume["uploaded_at"]

    # Keep each resume inside its account-private upload directory.
    db.save_user(user)

    # Log to agent.log
    log_msg = f"[Primary Resume] User {user.get('email')} uploaded '{orig_filename}' and set it as Primary Resume. Agent will use this as source of truth."
    app.logger.info(log_msg)
    try:
        if LOG_FILE.exists():
            with open(LOG_FILE, "a", encoding="utf-8") as lf:
                now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                lf.write(f"[{now_str}] [INFO] {log_msg}\n")
    except Exception:
        pass

    return jsonify({
        "success": True,
        "filename": orig_filename,
        "size_kb": round(stat.st_size / 1024, 1),
        "chars_extracted": len(resume_text),
        "message": f"Resume uploaded and set as Primary Resume. The AI Agent will use '{orig_filename}' for all job matching and actions.",
        "resume_id": res_id,
        "is_primary": True,
    })


@app.route("/api/set-primary-resume", methods=["POST"])
@require_auth
def api_set_primary_resume():
    user = _find_session_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401

    body = request.get_json(force=True) or {}
    target_id = (body.get("resume_id") or "").strip()
    target_filename = (body.get("filename") or "").strip()

    if not target_id and not target_filename:
        return jsonify({"error": "resume_id or filename is required."}), 400

    _ensure_user_resumes(user)
    resumes = user.get("resumes", [])
    if not resumes:
        return jsonify({"error": "No uploaded resumes found."}), 404

    target = None
    if target_id:
        target = next((r for r in resumes if r.get("id") == target_id), None)
    if not target and target_filename:
        target = next((r for r in resumes if r.get("filename") == target_filename), None)

    if not target:
        return jsonify({"error": "Specified resume not found."}), 404

    # Ensure strictly one resume is primary
    for r in resumes:
        r["is_primary"] = (r.get("id") == target["id"])

    user["primary_resume_id"] = target["id"]
    user["resume_filename"] = target["filename"]
    user["resume_text"] = target.get("resume_text", "")
    user["resume_updated_at"] = datetime.now(timezone.utc).isoformat()

    db.save_user(user)

    log_msg = f"[Primary Resume] Switched primary resume to '{target['filename']}' for {user.get('email')}. Agent will use this resume as source of truth for all matching & actions."
    app.logger.info(log_msg)
    try:
        if LOG_FILE.exists():
            with open(LOG_FILE, "a", encoding="utf-8") as lf:
                now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                lf.write(f"[{now_str}] [INFO] {log_msg}\n")
    except Exception:
        pass

    return jsonify({
        "success": True,
        "message": f"Primary resume updated to '{target['filename']}'. The AI Agent will use this resume as its source of truth.",
        "primary_resume_id": target["id"],
        "primary_resume_filename": target["filename"],
    })


@app.route("/api/delete-resume", methods=["POST"])
@require_auth
def api_delete_resume():
    user = _find_session_user()
    if not user:
        return jsonify({"error": "Authentication required"}), 401

    body = request.get_json(force=True) or {}
    target_id = (body.get("resume_id") or "").strip()
    if not target_id:
        return jsonify({"error": "resume_id required."}), 400

    _ensure_user_resumes(user)
    resumes = user.get("resumes", [])
    target = next((r for r in resumes if r.get("id") == target_id), None)
    if not target:
        return jsonify({"error": "Resume not found."}), 404

    was_primary = target.get("is_primary", False)
    user["resumes"] = [r for r in resumes if r.get("id") != target_id]

    fp = target.get("file_path")
    private_dir = _resume_storage_dir(str(user.get("user_id") or "")).resolve()
    if fp:
        try:
            candidate = Path(fp).resolve()
            if candidate.is_relative_to(private_dir) and candidate.is_file():
                candidate.unlink()
        except (OSError, ValueError):
            app.logger.warning("[Resume] Could not safely remove resume file for user %s", user.get("user_id"))

    if was_primary:
        if user["resumes"]:
            new_primary = user["resumes"][0]
            new_primary["is_primary"] = True
            user["primary_resume_id"] = new_primary["id"]
            user["resume_filename"] = new_primary["filename"]
            user["resume_text"] = new_primary.get("resume_text", "")
            user["resume_updated_at"] = datetime.now(timezone.utc).isoformat()
        else:
            user["primary_resume_id"] = None
            user["resume_filename"] = None
            user["resume_text"] = ""
            # Do not delete a process-wide resume file: it may belong to another account.

    db.save_user(user)

    log_msg = f"[Primary Resume] User {user.get('email')} removed resume '{target['filename']}'."
    app.logger.info(log_msg)

    return jsonify({
        "success": True,
        "message": f"Resume '{target['filename']}' deleted.",
        "primary_resume_id": user.get("primary_resume_id"),
        "primary_resume_filename": user.get("resume_filename"),
    })



@app.route("/api/applied-jobs")
@require_auth
def api_applied_jobs():
    try:
        uid = _get_current_user_id()
        data = db.load_applied(user_id=uid)
        jobs = [{"id": jid, **info} for jid, info in data.items()]
        jobs.sort(key=lambda j: j.get("applied_at", ""), reverse=True)
        in_progress = sum(1 for j in jobs if j.get("status") == "in_progress")
        submitted = sum(1 for j in jobs if j.get("status") == "submitted")
        return jsonify({
            "jobs": jobs,
            "total": len(jobs),
            "in_progress": in_progress,
            "submitted": submitted,
        })
    except Exception as e:
        app.logger.warning("[AppliedJobs] Failed to load application history: %s", type(e).__name__)
        return jsonify({"error": "Unable to load application history."}), 500


# ── Manual Job Search Trigger & Concurrency Control ──────────────────────────

_active_searches: set[str] = set()
_active_searches_lock = threading.Lock()


def _user_has_resume(user: dict) -> bool:
    """Check whether user has an uploaded/parsed primary resume or resume text."""
    if not user:
        return False
    resumes = _ensure_user_resumes(user)
    primary = next((r for r in resumes if r.get("is_primary")), None)
    if primary and (primary.get("resume_text") or primary.get("file_path")):
        return True
    return bool(user.get("resume_text"))


def _user_has_active_subscription(user: dict) -> bool:
    """Fail closed unless this account has a valid, unexpired entitlement."""
    if not SUBSCRIPTION_REQ:
        return True
    if not isinstance(user, dict) or user.get("subscription_status") not in ("active", "trial", "dev"):
        return False
    expires_at = user.get("subscription_expires_at")
    if not expires_at:
        return False
    try:
        expiry = datetime.fromisoformat(expires_at)
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return expiry > datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return False


@app.route("/api/start-search", methods=["POST"])
@require_auth
def api_start_search():
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required. Please log in."}), 401

    if not _user_has_active_subscription(user):
        return jsonify({
            "success": False,
            "status": "subscription_required",
            "message": "An active subscription is required to start a job search.",
        }), 402

    if not _user_has_resume(user):
        return jsonify({
            "success": False,
            "status": "error",
            "message": "Please upload a resume before starting a job search.",
            "error": "Please upload a resume before starting a job search.",
        }), 400

    uid = user.get("user_id") or user.get("email")
    with _active_searches_lock:
        if uid in _active_searches:
            return jsonify({
                "success": False,
                "status": "already_running",
                "message": "A job search is already running for your account.",
                "error": "A job search is already running for your account.",
            }), 409
        _active_searches.add(uid)

    def _execute_search():
        try:
            import job_search_agent
            dry_run = app.config.get("AGENT_DRY_RUN", False)
            job_search_agent.run_search_for_user(user, dry_run=dry_run)
        except Exception as e:
            app.logger.error(f"[StartSearch] Error running search for {uid}: {e}", exc_info=True)
        finally:
            with _active_searches_lock:
                _active_searches.discard(uid)

    if app.config.get("SYNCHRONOUS_SEARCH"):
        _execute_search()
    else:
        search_thread = threading.Thread(
            target=_execute_search,
            daemon=True,
            name=f"search-{uid}"
        )
        search_thread.start()

    return jsonify({
        "success": True,
        "status": "started",
        "message": "Job search started",
    }), 200


@app.route("/api/search-status")
@require_auth
def api_search_status():
    user = get_current_user()
    if not user:
        return jsonify({"error": "Authentication required. Please log in."}), 401

    uid = user.get("user_id") or user.get("email")
    with _active_searches_lock:
        is_running = uid in _active_searches

    return jsonify({
        "running": is_running,
        "status": "running" if is_running else "idle",
    })


@app.route("/")
def index():
    return send_from_directory(str(DASHBOARD_DIR), "index.html")


# -- Main ---------------------------------------------------------------------

if __name__ == "__main__":
    port = int(os.environ.get("DASHBOARD_PORT", 8765))
    print(f"\n  A-Jent (Autonomous Job Exploration and Navigation Tool) Dashboard running at http://localhost:{port}")
    print(f"  Reading data from: {BASE_DIR}\n")
    app.run(host="127.0.0.1", port=port, debug=False)
