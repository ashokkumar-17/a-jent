
import os, json, logging, hashlib
from pathlib import Path
from datetime import datetime, timezone, timedelta

log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent
SEEN_JOBS_FILE = BASE_DIR / 'seen_jobs.json'
APPLIED_JOBS_FILE = BASE_DIR / 'applied_jobs.json'
LOG_DIR = BASE_DIR / 'log'
CYCLE_STATS_FILE = LOG_DIR / 'cycle_stats.json'

DEFAULT_USER_ID = os.environ.get('DEFAULT_USER_ID', 'default_user')
MONGODB_URI = os.environ.get('MONGODB_URI', 'mongodb://localhost:27017/a_jent')

_client = None
_db = None
_connected = False

def _is_production() -> bool:
    return (
        os.environ.get("FLASK_ENV") == "production"
        or os.environ.get("ENV") == "production"
        or str(os.environ.get("PRODUCTION", "false")).lower() == "true"
    )


def init_db(uri: str = None) -> bool:
    global _client, _db, _connected
    target_uri = uri or os.environ.get('MONGODB_URI') or MONGODB_URI
    if not target_uri or target_uri.strip() == '':
        _connected = False
        if _is_production():
            raise RuntimeError("MONGODB_URI is required in production.")
        return False
    try:
        import pymongo
        _client = pymongo.MongoClient(target_uri, serverSelectionTimeoutMS=2000)
        _client.admin.command('ping')
        _db = _client.get_database(default='a_jent')
        _connected = True
        log.info(f'[DB] Connected to MongoDB ({_db.name})')
        _setup_indexes()
        return True
    except Exception as e:
        _client = None
        _db = None
        _connected = False
        if _is_production():
            raise RuntimeError("MongoDB is required in production; refusing unsafe JSON fallback.") from e
        log.info(f'[DB] MongoDB not connected ({type(e).__name__}). Using development JSON fallback.')
        return False

def is_mongodb_connected() -> bool:
    return _connected and _db is not None


def _user_scoped_json_path(base_path: Path, user_id: str = None) -> Path:
    """Return an isolated JSON file for each non-default user in development mode."""
    uid = str(user_id or DEFAULT_USER_ID)
    if uid == DEFAULT_USER_ID:
        return base_path
    digest = hashlib.sha256(uid.encode("utf-8")).hexdigest()[:20]
    return base_path.with_name(f"{base_path.stem}.{digest}{base_path.suffix}")


def _fail_closed_on_db_error(operation: str, error: Exception) -> None:
    """Never switch a live production service to local JSON after a MongoDB error."""
    if _is_production():
        raise RuntimeError(f"MongoDB {operation} failed; refusing local JSON fallback.") from error


def claim_payment_order(order_id: str, email: str, payment_id: str, amount: float, plan: str) -> bool:
    """Atomically claim a Cashfree order ID in MongoDB; False means it was already processed."""
    if not order_id:
        return False
    if not is_mongodb_connected():
        if _is_production():
            raise RuntimeError("MongoDB is unavailable; cannot deduplicate payment orders.")
        return True
    try:
        _db.payment_orders.insert_one({
            "order_id": order_id,
            "email": (email or "").strip().lower(),
            "payment_id": payment_id or "",
            "amount": amount,
            "plan": plan,
            "claimed_at": datetime.now(timezone.utc).isoformat(),
        })
        return True
    except Exception as e:
        try:
            from pymongo.errors import DuplicateKeyError
            if isinstance(e, DuplicateKeyError):
                return False
        except ImportError:
            pass
        _fail_closed_on_db_error("payment order claim", e)
        raise


def release_payment_order(order_id: str) -> bool:
    """Release an unprocessed order claim when entitlement persistence fails, allowing Cashfree retry."""
    if not order_id or not is_mongodb_connected():
        if _is_production() and order_id:
            raise RuntimeError("MongoDB is unavailable; cannot release payment order claim.")
        return False
    try:
        result = _db.payment_orders.delete_one({"order_id": order_id})
        return result.deleted_count > 0
    except Exception as e:
        _fail_closed_on_db_error("payment order claim release", e)
        raise


def _setup_indexes():
    if not _connected or _db is None:
        return
    try:
        _db.jobs.create_index('id', unique=True)
        _db.seen_jobs.create_index([('user_id', 1), ('job_id', 1)], unique=True)
        _db.applied_jobs.create_index([('user_id', 1), ('job_id', 1)], unique=True)
        _db.cycle_stats.create_index([('user_id', 1), ('timestamp', 1)])
        _db.user_profiles.create_index('user_id', unique=True)
        _db.users.create_index('user_id', unique=True, sparse=True)
        _db.payment_orders.create_index('order_id', unique=True)
    except Exception as e:
        _fail_closed_on_db_error("index setup", e)
        log.warning(f'[DB] Error creating index: {type(e).__name__}')

init_db()

def load_seen(user_id: str = None) -> dict:
    if _is_production() and not is_mongodb_connected():
        raise RuntimeError("MongoDB is unavailable; refusing production seen-job read.")
    uid = user_id or DEFAULT_USER_ID
    if is_mongodb_connected():
        try:
            seen_dict = {}
            for doc in _db.seen_jobs.find({'user_id': uid}):
                jid = doc.get('job_id')
                if jid:
                    seen_dict[jid] = {
                        'score': doc.get('score', 0),
                        'found_at': doc.get('found_at', ''),
                        'title': doc.get('title', ''),
                        'company': doc.get('company', ''),
                        'url': doc.get('url', ''),
                        'source': doc.get('source', ''),
                        'location': doc.get('location', ''),
                    }
            return seen_dict
        except Exception as e:
            _fail_closed_on_db_error("load_seen", e)
            log.warning(f'[DB] MongoDB load_seen failed: {type(e).__name__}')
    if _is_production():
        raise RuntimeError("MongoDB is unavailable; refusing local seen-job files in production.")
    scoped_file = _user_scoped_json_path(SEEN_JOBS_FILE, uid)
    if scoped_file.exists():
        try:
            with open(scoped_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if isinstance(data, list):
                return {jid: {'score': 0, 'found_at': ''} for jid in data}
            return data
        except Exception:
            return {}
    return {}

def save_seen(seen_dict: dict, user_id: str = None):
    if _is_production() and not is_mongodb_connected():
        raise RuntimeError("MongoDB is unavailable; refusing production seen-job write.")
    uid = user_id or DEFAULT_USER_ID
    if is_mongodb_connected():
        try:
            import pymongo
            ops = []
            for jid, info in seen_dict.items():
                if isinstance(info, dict):
                    doc = {
                        'user_id': uid,
                        'job_id': jid,
                        'score': info.get('score', 0),
                        'found_at': info.get('found_at', ''),
                        'title': info.get('title', ''),
                        'company': info.get('company', ''),
                        'url': info.get('url', ''),
                        'source': info.get('source', ''),
                        'location': info.get('location', ''),
                        'updated_at': datetime.now(timezone.utc).isoformat(),
                    }
                else:
                    doc = {
                        'user_id': uid,
                        'job_id': jid,
                        'score': 0,
                        'found_at': '',
                        'updated_at': datetime.now(timezone.utc).isoformat(),
                    }
                ops.append(pymongo.UpdateOne({'user_id': uid, 'job_id': jid}, {'$set': doc}, upsert=True))
            if ops:
                _db.seen_jobs.bulk_write(ops)
            if _is_production():
                return
        except Exception as e:
            _fail_closed_on_db_error("save_seen", e)
            log.warning(f'[DB] MongoDB save_seen error: {type(e).__name__}')
    try:
        scoped_file = _user_scoped_json_path(SEEN_JOBS_FILE, uid)
        with open(scoped_file, 'w', encoding='utf-8') as f:
            json.dump(seen_dict, f, indent=2)
    except Exception as e:
        log.warning(f'[DB] Save seen_jobs.json error: {e}')

def load_applied(user_id: str = None) -> dict:
    if _is_production() and not is_mongodb_connected():
        raise RuntimeError("MongoDB is unavailable; refusing production application read.")
    uid = user_id or DEFAULT_USER_ID
    if is_mongodb_connected():
        try:
            applied = {}
            for doc in _db.applied_jobs.find({'user_id': uid}):
                jid = doc.get('job_id')
                if jid:
                    applied[jid] = {
                        'title': doc.get('title', ''),
                        'company': doc.get('company', ''),
                        'url': doc.get('url', ''),
                        'source': doc.get('source', ''),
                        'score': doc.get('score', 0),
                        'applied_at': doc.get('applied_at', ''),
                        'status': doc.get('status', 'submitted'),
                        'note': doc.get('note', ''),
                        'progress_stage': doc.get('progress_stage', ''),
                        'platform': doc.get('platform', ''),
                        'started_at': doc.get('started_at', ''),
                        'completed_at': doc.get('completed_at', ''),
                        'error': doc.get('error', ''),
                    }
            return applied
        except Exception as e:
            _fail_closed_on_db_error("load_applied", e)
            log.warning(f'[DB] MongoDB load_applied failed: {type(e).__name__}')
    if _is_production():
        raise RuntimeError("MongoDB is unavailable; refusing local applied-job files in production.")
    scoped_file = _user_scoped_json_path(APPLIED_JOBS_FILE, uid)
    if scoped_file.exists():
        try:
            with open(scoped_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_applied(data: dict, user_id: str = None):
    if _is_production() and not is_mongodb_connected():
        raise RuntimeError("MongoDB is unavailable; refusing production application write.")
    uid = user_id or DEFAULT_USER_ID
    if is_mongodb_connected():
        try:
            import pymongo
            ops = []
            for jid, info in data.items():
                doc = {
                    'user_id': uid,
                    'job_id': jid,
                    'title': info.get('title', ''),
                    'company': info.get('company', ''),
                    'url': info.get('url', ''),
                    'source': info.get('source', ''),
                    'score': info.get('score', 0),
                    'applied_at': info.get('applied_at', datetime.now(timezone.utc).isoformat()),
                    'status': info.get('status', 'submitted'),
                    'note': info.get('note', ''),
                    'progress_stage': info.get('progress_stage', ''),
                    'platform': info.get('platform', ''),
                    'started_at': info.get('started_at', ''),
                    'completed_at': info.get('completed_at', ''),
                    'error': info.get('error', ''),
                }
                ops.append(pymongo.UpdateOne({'user_id': uid, 'job_id': jid}, {'$set': doc}, upsert=True))
            if ops:
                _db.applied_jobs.bulk_write(ops)
            if _is_production():
                return
        except Exception as e:
            _fail_closed_on_db_error("save_applied", e)
            log.warning(f'[DB] MongoDB save_applied error: {type(e).__name__}')
    try:
        scoped_file = _user_scoped_json_path(APPLIED_JOBS_FILE, uid)
        with open(scoped_file, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        log.warning(f'[DB] Save applied_jobs.json error: {e}')

def update_application_progress(job: dict, stage: str, user_id: str = None, platform: str = ''):
    """Update in-progress application stage for dashboard live tracking."""
    applied = load_applied(user_id)
    jid = job['id']
    now = datetime.now(timezone.utc).isoformat()
    if jid not in applied:
        applied[jid] = {
            'title': job.get('title', ''),
            'company': job.get('company', ''),
            'url': job.get('url', ''),
            'source': job.get('source', ''),
            'score': round(job.get('score', 0), 4),
            'applied_at': now,
            'status': 'in_progress',
            'note': '',
            'progress_stage': stage,
            'platform': platform,
            'started_at': now,
            'completed_at': '',
            'error': '',
        }
    else:
        applied[jid]['progress_stage'] = stage
        applied[jid]['status'] = 'in_progress'
        if platform:
            applied[jid]['platform'] = platform
    save_applied(applied, user_id)


def record_application(job: dict, status: str = 'submitted', note: str = '',
                       user_id: str = None, platform: str = ''):
    applied = load_applied(user_id)
    jid = job['id']
    now = datetime.now(timezone.utc).isoformat()
    existing = applied.get(jid, {})
    applied[jid] = {
        'title': job.get('title', ''),
        'company': job.get('company', ''),
        'url': job.get('url', ''),
        'source': job.get('source', ''),
        'score': round(job.get('score', 0), 4),
        'applied_at': existing.get('applied_at', now),
        'status': status,
        'note': note,
        'progress_stage': 'done' if status == 'submitted' else stage_label(status),
        'platform': platform or existing.get('platform', ''),
        'started_at': existing.get('started_at', now),
        'completed_at': now,
        'error': note if status == 'failed' else '',
    }
    save_applied(applied, user_id)


def stage_label(status: str) -> str:
    return {'skipped': 'skipped', 'failed': 'error'}.get(status, status)

def load_cycle_stats(user_id: str = None) -> list:
    uid = user_id or DEFAULT_USER_ID
    if _is_production() and not is_mongodb_connected():
        raise RuntimeError("MongoDB is unavailable; refusing production cycle-stat read.")
    if is_mongodb_connected():
        try:
            stats = []
            for doc in _db.cycle_stats.find({'user_id': uid}, {'_id': 0}).sort('timestamp', 1):
                stats.append(doc)
            if _is_production() or stats:
                return stats
        except Exception as e:
            _fail_closed_on_db_error("load_cycle_stats", e)
            log.warning(f'[DB] MongoDB load_cycle_stats failed: {type(e).__name__}')
    if _is_production():
        raise RuntimeError("MongoDB is unavailable; refusing local cycle-stat files in production.")
    scoped_file = _user_scoped_json_path(CYCLE_STATS_FILE, uid)
    if scoped_file.exists():
        try:
            with open(scoped_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return []
    return []

def save_cycle_stats(stats: list, user_id: str = None):
    uid = user_id or DEFAULT_USER_ID
    if _is_production() and not is_mongodb_connected():
        raise RuntimeError("MongoDB is unavailable; refusing production cycle-stat write.")
    if is_mongodb_connected():
        try:
            if stats:
                latest = stats[-1]
                document = {**latest, 'user_id': uid}
                _db.cycle_stats.update_one({'user_id': uid, 'timestamp': latest.get('timestamp')}, {'$set': document}, upsert=True)
            if _is_production():
                return
        except Exception as e:
            _fail_closed_on_db_error("save_cycle_stats", e)
            log.warning(f'[DB] MongoDB save_cycle_stats error: {type(e).__name__}')
    LOG_DIR.mkdir(exist_ok=True)
    try:
        scoped_file = _user_scoped_json_path(CYCLE_STATS_FILE, uid)
        with open(scoped_file, 'w', encoding='utf-8') as f:
            json.dump(stats[-200:], f, indent=2)
    except Exception as e:
        log.warning(f'[DB] Save cycle_stats.json error: {e}')

def save_raw_jobs(jobs_list: list):
    if _is_production() and not is_mongodb_connected():
        raise RuntimeError("MongoDB is unavailable; refusing production job write.")
    if not is_mongodb_connected() or not jobs_list:
        return
    try:
        import pymongo
        ops = []
        now_iso = datetime.now(timezone.utc).isoformat()
        for j in jobs_list:
            if not j.get('id'):
                continue
            doc = {
                'id': j['id'],
                'title': j.get('title', ''),
                'company': j.get('company', ''),
                'url': j.get('url', ''),
                'location': j.get('location', ''),
                'description': j.get('description', ''),
                'source': j.get('source', ''),
                'posted_at': j.get('posted_at', ''),
                'last_scraped_at': now_iso,
            }
            ops.append(pymongo.UpdateOne({'id': j['id']}, {'$set': doc}, upsert=True))
        if ops:
            _db.jobs.bulk_write(ops)
    except Exception as e:
        _fail_closed_on_db_error("save_raw_jobs", e)
        log.warning(f'[DB] MongoDB save_raw_jobs error: {type(e).__name__}')

def get_user_profile(user_id: str = None) -> dict:
    if _is_production() and not is_mongodb_connected():
        raise RuntimeError("MongoDB is unavailable; refusing production profile read.")
    uid = user_id or DEFAULT_USER_ID
    if is_mongodb_connected():
        try:
            doc = _db.user_profiles.find_one({'user_id': uid}, {'_id': 0})
            if doc:
                return doc
        except Exception as e:
            _fail_closed_on_db_error("get_user_profile", e)
            log.warning(f'[DB] MongoDB get_user_profile failed: {type(e).__name__}')
    return {'user_id': uid}

def save_user_profile(profile_data: dict, user_id: str = None):
    if _is_production() and not is_mongodb_connected():
        raise RuntimeError("MongoDB is unavailable; refusing production profile write.")
    uid = user_id or DEFAULT_USER_ID
    if is_mongodb_connected():
        try:
            profile_data['user_id'] = uid
            profile_data['updated_at'] = datetime.now(timezone.utc).isoformat()
            _db.user_profiles.update_one({'user_id': uid}, {'$set': profile_data}, upsert=True)
        except Exception as e:
            _fail_closed_on_db_error("save_user_profile", e)
            log.warning(f'[DB] MongoDB save_user_profile error: {type(e).__name__}')

# ── Multi-Tenant SaaS User Authentication & Subscriber Helpers ───────────────

import hmac
import hashlib, secrets
import argon2
from argon2 import PasswordHasher

# Standard OWASP / RFC 9106 Argon2id parameters
ARGON2_TIME_COST = int(os.environ.get('ARGON2_TIME_COST', 3))
ARGON2_MEMORY_COST = int(os.environ.get('ARGON2_MEMORY_COST', 65536))
ARGON2_PARALLELISM = int(os.environ.get('ARGON2_PARALLELISM', 4))
ARGON2_HASH_LEN = int(os.environ.get('ARGON2_HASH_LEN', 32))
ARGON2_SALT_LEN = int(os.environ.get('ARGON2_SALT_LEN', 16))

_hasher = PasswordHasher(
    time_cost=ARGON2_TIME_COST,
    memory_cost=ARGON2_MEMORY_COST,
    parallelism=ARGON2_PARALLELISM,
    hash_len=ARGON2_HASH_LEN,
    salt_len=ARGON2_SALT_LEN,
    type=argon2.Type.ID,
)

# Precomputed dummy Argon2id hash to mitigate timing side channels for non-existent users
_DUMMY_ARGON2_HASH = _hasher.hash("dummy_protection_password_only")

USERS_FILE = BASE_DIR / 'users.json'

def is_argon2_hash(hash_str: str) -> bool:
    """Check if a hash string begins with an Argon2 identifier."""
    if not hash_str or not isinstance(hash_str, str):
        return False
    return hash_str.startswith('$argon2id$') or hash_str.startswith('$argon2')

def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id with standard parameters."""
    if not password or not isinstance(password, str):
        raise ValueError("Password must be a non-empty string.")
    return _hasher.hash(password)

def _verify_legacy_sha256(stored_hash: str, password: str, salt: str = None) -> bool:
    """Verify legacy salted SHA-256 hash using constant-time comparison."""
    if not stored_hash or not salt:
        return False
    expected = hashlib.sha256((password + salt).encode('utf-8')).hexdigest()
    return hmac.compare_digest(expected, stored_hash)

def verify_password(stored_hash: str, password: str, salt: str = None) -> bool:
    """Verify plaintext password against stored hash using constant-time comparison.
    
    Supports modern Argon2id hashes and legacy salted SHA-256 hashes.
    Fails safely on invalid or malformed hashes.
    """
    if not stored_hash or not password:
        return False
    try:
        if is_argon2_hash(stored_hash):
            return _hasher.verify(stored_hash, password)
        if salt:
            return _verify_legacy_sha256(stored_hash, password, salt)
        return False
    except (argon2.exceptions.VerifyMismatchError, argon2.exceptions.VerificationError, argon2.exceptions.InvalidHashError):
        return False
    except Exception as e:
        log.warning(f"[DB] Password verification failed safely with error: {e}")
        return False

def _hash_password(password: str, salt: str = None) -> tuple:
    """Legacy salted SHA-256 hash function (deprecated, kept for backward compatibility)."""
    if not salt:
        salt = secrets.token_hex(16)
    hashed = hashlib.sha256((password + salt).encode('utf-8')).hexdigest()
    return hashed, salt

def load_users() -> dict:
    if _is_production() and not is_mongodb_connected():
        raise RuntimeError("MongoDB is unavailable; refusing production user read.")
    if is_mongodb_connected():
        try:
            users = {}
            for doc in _db.users.find({}, {'_id': 0}):
                users[doc['email']] = doc
            return users
        except Exception as e:
            _fail_closed_on_db_error("load_users", e)
            log.warning(f'[DB] MongoDB load_users failed: {type(e).__name__}')
    if _is_production():
        raise RuntimeError("MongoDB is unavailable; refusing local user files in production.")
    if USERS_FILE.exists():
        try:
            with open(USERS_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_user(user_doc: dict):
    if _is_production() and not is_mongodb_connected():
        raise RuntimeError("MongoDB is unavailable; refusing production user write.")
    email = user_doc.get('email')
    if not email:
        return
    if is_mongodb_connected():
        try:
            update_spec = {'$set': user_doc}
            if 'salt' not in user_doc:
                update_spec['$unset'] = {'salt': ''}
            _db.users.update_one({'email': email}, update_spec, upsert=True)
            if _is_production():
                return
        except Exception as e:
            _fail_closed_on_db_error("save_user", e)
            log.warning(f'[DB] MongoDB save_user error: {type(e).__name__}')
    users = load_users()
    users[email] = user_doc
    try:
        with open(USERS_FILE, 'w', encoding='utf-8') as f:
            json.dump(users, f, indent=2, ensure_ascii=False)
    except Exception as e:
        log.warning(f'[DB] Save users.json error: {e}')

def _user_id_exists(user_id: str) -> bool:
    """Check whether a user_id is already assigned in MongoDB or local storage."""
    if is_mongodb_connected():
        try:
            if _db.users.find_one({'user_id': user_id}, {'_id': 1}):
                return True
        except Exception:
            pass
    users = load_users()
    return any(u.get('user_id') == user_id for u in users.values())

def generate_user_id() -> str:
    """Generate a cryptographically random, collision-free user ID.

    Format: usr_<24 random hex characters> (96 bits of entropy from secrets.token_hex(12)).
    Guarantees uniqueness by checking existing user records in MongoDB and local storage.
    Does NOT use email, timestamps, or sequential numbers.
    """
    for _ in range(10):
        candidate = f"usr_{secrets.token_hex(12)}"
        if not _user_id_exists(candidate):
            return candidate
    return f"usr_{secrets.token_hex(16)}"

def create_user(email: str, password: str, name: str = '') -> dict | None:
    email = email.strip().lower()
    users = load_users()
    if email in users:
        return None  # Email already registered
    hashed_pwd = hash_password(password)
    user_id = generate_user_id()
    now = datetime.now(timezone.utc)
    user_doc = {
        'user_id': user_id,
        'email': email,
        'name': name or email.split('@')[0],
        'password_hash': hashed_pwd,
        'created_at': now.isoformat(),
        'subscription_status': 'trial',
        'plan': 'trial',
        'subscribed_at': now.isoformat(),
        'subscription_expires_at': (now + timedelta(days=7)).isoformat(),
    }
    save_user(user_doc)
    return user_doc

def authenticate_user(email: str, password: str) -> dict | None:
    email = email.strip().lower()
    users = load_users()
    user = users.get(email)
    if not user:
        # Mitigate user enumeration timing discrepancies
        try:
            _hasher.verify(_DUMMY_ARGON2_HASH, password)
        except Exception:
            pass
        return None

    stored_hash = user.get('password_hash', '')
    salt = user.get('salt')

    if not verify_password(stored_hash, password, salt=salt):
        return None

    # Migration-on-login: If user has a legacy SHA-256 hash or hash needs rehash
    if not is_argon2_hash(stored_hash) or _hasher.check_needs_rehash(stored_hash):
        try:
            new_hash = hash_password(password)
            user_to_save = dict(user)
            user_to_save['password_hash'] = new_hash
            user_to_save.pop('salt', None)
            save_user(user_to_save)
            # Update in-memory user document
            user['password_hash'] = new_hash
            user.pop('salt', None)
            log.info(f"[DB] Upgraded password hash to Argon2id for user {user.get('user_id')}")
        except Exception as e:
            log.warning(f"[DB] Failed to upgrade password hash to Argon2id: {e}")

    return user

def get_all_subscribers() -> list:
    """Return only individually entitled users with a valid, unexpired entitlement."""
    users = load_users()
    active_users = []
    now = datetime.now(timezone.utc)
    for email, user in users.items():
        status = user.get('subscription_status')
        expires_at_str = user.get('subscription_expires_at')
        # Missing or malformed expiry must never grant access.
        if not expires_at_str:
            # The explicitly free notification-only signup is not a paid search entitlement.
            if status == 'active' and user.get('plan') == 'notify':
                active_users.append(user)
            continue
        try:
            expires_at = datetime.fromisoformat(expires_at_str)
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            log.warning("[Subscription] Ignoring user with invalid expiry: %s", email)
            continue
        if expires_at <= now:
            if status in ('active', 'trial', 'dev'):
                user['subscription_status'] = 'expired'
                save_user(user)
            continue
        if status in ('active', 'trial', 'dev'):
            active_users.append(user)
    # Never manufacture a default subscriber: no valid accounts means no work.
    return active_users

