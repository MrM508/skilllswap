"""Security helpers: CSRF, rate limiting, safe uploads, redirects, text limits."""
import os
import re
import secrets
import time
import uuid
from collections import defaultdict, deque
from functools import wraps
from urllib.parse import urlparse

from flask import abort, current_app, jsonify, request, session, flash, redirect


# ------------------------------------------------------------------ CSRF
def ensure_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def verify_csrf():
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRFToken")
    expected = session.get("csrf_token")
    if not sent or not expected or not secrets.compare_digest(sent, expected):
        abort(403, "CSRF token missing or invalid")


# ---------------------------------------------------------- rate limiting
# Uses Redis when REDIS_URL is set (shared between workers), otherwise process memory.
_hits = defaultdict(deque)
_redis = None
if os.environ.get("REDIS_URL"):
    try:
        import redis  # type: ignore
        _redis = redis.Redis.from_url(os.environ["REDIS_URL"], socket_timeout=1)
    except ImportError:  # pragma: no cover
        _redis = None


def client_ip():
    return request.remote_addr or "unknown"


def _limited_redis(key, limit, window):
    k = f"rl:{key}"
    n = _redis.incr(k)
    if n == 1:
        _redis.expire(k, window)
    return n > limit


def rate_limited(key, limit, window):
    """True if `key` exceeded `limit` hits in the last `window` seconds."""
    if _redis is not None:
        try:
            return _limited_redis(key, limit, window)
        except Exception:  # Redis down -> fall back to memory
            pass
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


def rate_limit(limit, window, json_response=False, scope=""):
    def deco(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            who = session.get("user_id") or client_ip()
            if rate_limited(f"{f.__name__}:{scope}:{who}", limit, window):
                msg = "Too many requests. Please slow down."
                if json_response or request.is_json:
                    return jsonify(ok=False, error=msg), 429
                flash(msg, "error")
                return redirect(request.referrer or "/"), 429
            return f(*args, **kwargs)
        return wrapper
    return deco


# ---------------------------------------------------------------- uploads
ALLOWED_IMAGE_TYPES = {"png": b"\x89PNG\r\n\x1a\n", "jpg": b"\xff\xd8\xff", "gif": b"GIF8"}


def _detect_image(head: bytes):
    for ext, magic in ALLOWED_IMAGE_TYPES.items():
        if head.startswith(magic):
            return ext
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def save_image(file_storage, prefix=""):
    """Validate by content (magic bytes), store under a random name.
    Returns 'uploads/<name>' or None. Raises ValueError for bad files."""
    if not file_storage or not file_storage.filename:
        return None
    head = file_storage.stream.read(16)
    file_storage.stream.seek(0)
    ext = _detect_image(head)
    if ext is None:
        raise ValueError("Only PNG, JPG, GIF or WEBP images are allowed.")
    name = f"{prefix}{uuid.uuid4().hex}.{ext}"
    file_storage.save(os.path.join(current_app.config["UPLOAD_FOLDER"], name))
    return f"uploads/{name}"


# --------------------------------------------------------------- misc
def is_safe_next(url):
    """Only allow same-site relative redirects."""
    if not url:
        return False
    p = urlparse(url)
    return not p.scheme and not p.netloc and url.startswith("/") and not url.startswith("//")


def like_escape(text):
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def csv_safe(value):
    """Neutralise spreadsheet formula injection."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s
