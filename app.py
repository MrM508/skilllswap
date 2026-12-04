import sqlite3
import re
import os
import json
import secrets
import logging
import hashlib
from datetime import datetime, timezone, timedelta
from functools import wraps

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, g, jsonify
)

from werkzeug.security import generate_password_hash, check_password_hash

from werkzeug.middleware.proxy_fix import ProxyFix
from google.oauth2 import id_token
from google.auth.transport import requests as grequests

from db import get_db, close_db
from mailer import send_mail
from security import (
    ensure_csrf_token, verify_csrf, rate_limit, rate_limited, client_ip,
    save_image, is_safe_next, like_escape, EMAIL_RE,
)

# =========================================================
# 1. App configuration
# =========================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_env_file(path):
    """Minimal .env loader (KEY=value, # comments). Real environment variables win."""
    if not os.path.exists(path):
        print(f"[config] No .env file at {path} (create it next to app.py, exact name '.env')")
        return
    loaded = []
    with open(path, encoding="utf-8-sig") as fh:          # utf-8-sig: tolerate Notepad's BOM
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.split(" #")[0].strip().strip("'\"")
            os.environ.setdefault(key.strip(), value)
            loaded.append(key.strip())
    print(f"[config] Loaded {len(loaded)} setting(s) from {path}: {', '.join(loaded) or '-'}")


load_env_file(os.path.join(BASE_DIR, ".env"))
IS_PROD = os.environ.get("PRODUCTION", "0") == "1"
# Unverified accounts cannot publish content when this is on (default: production only).
REQUIRE_VERIFIED = IS_PROD or os.environ.get("REQUIRE_EMAIL_VERIFICATION") == "1"
APP_BASE_URL = os.environ.get("APP_BASE_URL", "").rstrip("/")   # used in e-mailed links
LANGS = {"en": "ltr", "ar": "rtl"}

# Google client IDs are public identifiers (not secrets); override via env.
CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")


def load_secret_key():
    """SECRET_KEY from env, otherwise a random key persisted in .secret_key."""
    key = os.environ.get("SECRET_KEY")
    if key:
        return key
    if IS_PROD:
        raise RuntimeError("SECRET_KEY must be set when PRODUCTION=1")
    path = os.path.join(BASE_DIR, ".secret_key")
    if os.path.exists(path):
        with open(path) as fh:
            return fh.read().strip()
    key = secrets.token_hex(32)
    with open(path, "w") as fh:
        fh.write(key)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key


app = Flask(__name__)
app.secret_key = load_secret_key()
# Behind nginx/Caddy/a PaaS router set TRUSTED_PROXIES=1 so client IPs (rate limits,
# audit log) and https detection are correct. Leave 0 when exposed directly.
_proxies = int(os.environ.get("TRUSTED_PROXIES", "0") or 0)
if _proxies:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_proxies, x_proto=_proxies, x_host=_proxies)
app.config.update(
    GOOGLE_CLIENT_ID=CLIENT_ID,
    DB_NAME=os.environ.get("DATABASE_PATH", os.path.join(BASE_DIR, "skillswap.db")),
    UPLOAD_FOLDER=os.path.join(BASE_DIR, "static", "uploads"),
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=IS_PROD,
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)
DB_NAME = app.config["DB_NAME"]
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
logging.basicConfig(level=logging.INFO)

app.teardown_appcontext(close_db)


def init_db():
    conn = sqlite3.connect(DB_NAME)
    conn.execute("PRAGMA foreign_keys = ON")
    
    # 1. الجداول الأساسية
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            bio TEXT DEFAULT '',
            profile_picture TEXT DEFAULT '',
            points INTEGER DEFAULT 100,
            learned_skills_public INTEGER DEFAULT 0,
            is_admin INTEGER DEFAULT 0,
            is_banned INTEGER DEFAULT 0,
            suspended_until TEXT,
            is_profile_private INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS skills_offered (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            skill_name TEXT NOT NULL,
            description TEXT DEFAULT '',
            skill_level TEXT DEFAULT 'full',
            path_text TEXT DEFAULT '',
            published INTEGER DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS swap_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER NOT NULL,
            receiver_id INTEGER NOT NULL,
            offered_skill TEXT NOT NULL,
            wanted_skill TEXT NOT NULL,
            message TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            skill_offered_id INTEGER,
            price INTEGER DEFAULT 100,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (sender_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (receiver_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (skill_offered_id) REFERENCES skills_offered (id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            swap_request_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            is_system INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (swap_request_id) REFERENCES swap_requests (id) ON DELETE CASCADE,
            FOREIGN KEY (sender_id) REFERENCES users (id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS ratings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            swap_request_id INTEGER NOT NULL,
            rater_id INTEGER NOT NULL,
            rated_user_id INTEGER NOT NULL,
            rating INTEGER NOT NULL,
            comment TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (swap_request_id) REFERENCES swap_requests (id) ON DELETE CASCADE,
            FOREIGN KEY (rater_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (rated_user_id) REFERENCES users (id) ON DELETE CASCADE,
            UNIQUE (swap_request_id, rater_id)
        );

        CREATE TABLE IF NOT EXISTS exam_questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            skill_offered_id INTEGER NOT NULL,
            question_text TEXT NOT NULL,
            question_type TEXT NOT NULL DEFAULT 'mcq',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (skill_offered_id) REFERENCES skills_offered (id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS exam_options (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question_id INTEGER NOT NULL,
            option_text TEXT NOT NULL,
            is_correct INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (question_id) REFERENCES exam_questions (id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS exam_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            skill_offered_id INTEGER,
            swap_request_id INTEGER,
            skill_name TEXT NOT NULL,
            total_questions INTEGER NOT NULL,
            correct_count INTEGER NOT NULL,
            score_percent INTEGER NOT NULL,
            passed INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (skill_offered_id) REFERENCES skills_offered (id) ON DELETE SET NULL,
            FOREIGN KEY (swap_request_id) REFERENCES swap_requests (id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS admin_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            admin_id INTEGER NOT NULL,
            action_type TEXT NOT NULL,
            reason TEXT DEFAULT '',
            duration_hours INTEGER,
            acknowledged INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
            FOREIGN KEY (admin_id) REFERENCES users (id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            message TEXT NOT NULL,
            admin_reply TEXT,
            replied_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
        );

        -- جدول الأصدقاء
        CREATE TABLE IF NOT EXISTS friendships (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            friend_id INTEGER NOT NULL,
            status TEXT DEFAULT 'pending', -- pending, accepted, declined
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, friend_id),
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (friend_id) REFERENCES users(id) ON DELETE CASCADE
        );

        -- جدول المنشورات
        CREATE TABLE IF NOT EXISTS community_posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            image_url TEXT,
            post_type TEXT DEFAULT 'general', -- general, question, request
            linked_skill_id INTEGER,
            bounty_points INTEGER DEFAULT 0,
            accepted_comment_id INTEGER, -- لربط الإجابة المقبولة
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (linked_skill_id) REFERENCES skills_offered(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS community_likes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (post_id, user_id),
            FOREIGN KEY (post_id) REFERENCES community_posts(id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS community_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            is_accepted INTEGER DEFAULT 0, -- هل هذه الإجابة وافية؟
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (post_id) REFERENCES community_posts(id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS skill_ratings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            skill_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            rating INTEGER NOT NULL CHECK(rating >= 1 AND rating <= 5),
            comment TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(skill_id, user_id),
            FOREIGN KEY (skill_id) REFERENCES skills_offered(id) ON DELETE CASCADE,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS user_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            report_type TEXT NOT NULL,
            subject TEXT NOT NULL,
            message TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            admin_reply TEXT,
            points_awarded INTEGER DEFAULT 0, -- نقاط الجائزة الإضافية
            reward_message TEXT,              -- رسالة الشكر من الإدارة
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS platform_activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            action_type TEXT NOT NULL, -- 'login', 'logout', 'register', 'post', 'skill', 'lesson_complete', 'exam_pass'
            details TEXT,
            ip_address TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
        );
        
    ''')
        
    # 2. الأعمدة الإضافية (ALTER TABLE)
    try:
        conn.execute("ALTER TABLE users ADD COLUMN profile_picture TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE skills_offered ADD COLUMN skill_level TEXT DEFAULT 'full'")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE skills_offered ADD COLUMN path_text TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE swap_requests ADD COLUMN skill_offered_id INTEGER")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE messages ADD COLUMN is_system INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE users ADD COLUMN points INTEGER DEFAULT 100")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE swap_requests ADD COLUMN price INTEGER DEFAULT 100")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE skills_offered ADD COLUMN published INTEGER DEFAULT 1")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE users ADD COLUMN learned_skills_public INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE users ADD COLUMN is_banned INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE users ADD COLUMN suspended_until TEXT")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE skills_offered ADD COLUMN skill_size TEXT DEFAULT 'full'")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE skills_offered ADD COLUMN final_attempts_per_day INTEGER DEFAULT 3")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE exam_questions ADD COLUMN exam_kind TEXT DEFAULT 'short'")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE skills_offered ADD COLUMN keywords TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

    # 3. جداول التعلم والالتحاق
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS skill_enrollments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            learner_id INTEGER NOT NULL,
            skill_id INTEGER NOT NULL,
            swap_request_id INTEGER,
            enrolled_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            completed_at TIMESTAMP,
            UNIQUE (learner_id, skill_id),
            FOREIGN KEY (learner_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (skill_id) REFERENCES skills_offered(id) ON DELETE CASCADE,
            FOREIGN KEY (swap_request_id) REFERENCES swap_requests(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS lesson_progress (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            enrollment_id INTEGER NOT NULL,
            lesson_key TEXT NOT NULL,
            completed INTEGER DEFAULT 0,
            points_paid INTEGER DEFAULT 0,
            completed_at TIMESTAMP,
            UNIQUE (enrollment_id, lesson_key),
            FOREIGN KEY (enrollment_id) REFERENCES skill_enrollments(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS keypoint_progress (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            enrollment_id INTEGER NOT NULL,
            lesson_key TEXT NOT NULL,
            point_index INTEGER NOT NULL,
            checked INTEGER DEFAULT 0,
            note TEXT DEFAULT '',
            UNIQUE (enrollment_id, lesson_key, point_index),
            FOREIGN KEY (enrollment_id) REFERENCES skill_enrollments(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS certificates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            enrollment_id INTEGER NOT NULL UNIQUE,
            learner_id INTEGER NOT NULL,
            teacher_id INTEGER NOT NULL,
            skill_id INTEGER NOT NULL,
            certificate_code TEXT NOT NULL UNIQUE,
            issued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (enrollment_id) REFERENCES skill_enrollments(id),
            FOREIGN KEY (learner_id) REFERENCES users(id),
            FOREIGN KEY (teacher_id) REFERENCES users(id),
            FOREIGN KEY (skill_id) REFERENCES skills_offered(id)
        );

        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            is_read INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
    """)

    # 4. جدول شهادات المعلمين الجديد
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS teaching_certificates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            skill_id INTEGER NOT NULL,
            teacher_id INTEGER NOT NULL,
            enrollment_id INTEGER NOT NULL UNIQUE,
            learner_id INTEGER NOT NULL,
            learner_name TEXT NOT NULL,
            skill_name TEXT NOT NULL,
            certificate_code TEXT NOT NULL UNIQUE,
            issued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (skill_id) REFERENCES skills_offered(id) ON DELETE CASCADE,
            FOREIGN KEY (teacher_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (enrollment_id) REFERENCES skill_enrollments(id) ON DELETE CASCADE,
            FOREIGN KEY (learner_id) REFERENCES users(id) ON DELETE CASCADE
        );
    """)



    try:
        conn.execute("ALTER TABLE messages ADD COLUMN receiver_id INTEGER")
    except sqlite3.OperationalError:
        pass

    conn.execute("""
        CREATE TABLE IF NOT EXISTS classroom_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            skill_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL,
            receiver_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (skill_id) REFERENCES skills_offered(id) ON DELETE CASCADE,
            FOREIGN KEY (sender_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (receiver_id) REFERENCES users(id) ON DELETE CASCADE
        )
    """)

    try:
        conn.execute("ALTER TABLE users ADD COLUMN username TEXT")
    except sqlite3.OperationalError:
        pass

    conn.execute("""
        UPDATE users
        SET username = 'user' || id
        WHERE username IS NULL OR username = ''
    """)

    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username
        ON users(username COLLATE NOCASE)
    """)

    try:
        conn.execute("""
            ALTER TABLE skill_enrollments
            ADD COLUMN classroom_active INTEGER NOT NULL DEFAULT 0
        """)
    except sqlite3.OperationalError:
        pass

    try:
        conn.execute("""
            ALTER TABLE classroom_messages
            ADD COLUMN chat_type TEXT NOT NULL DEFAULT 'private'
        """)
    except sqlite3.OperationalError:
        pass

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_classroom_messages
        ON classroom_messages(skill_id, chat_type, created_at)
    """)
    try:
        conn.execute("ALTER TABLE community_comments ADD COLUMN is_accepted INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE users ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE users SET email_verified = 1")      # grandfather existing accounts
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE users ADD COLUMN pw_version INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS email_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            purpose TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            expires_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_posts_created ON community_posts(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_comments_post ON community_comments(post_id);
        CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, is_read);
        CREATE INDEX IF NOT EXISTS idx_enrollments_skill ON skill_enrollments(skill_id);
        CREATE INDEX IF NOT EXISTS idx_skills_published ON skills_offered(published, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_activity_user ON platform_activity_log(user_id);
    """)
    conn.commit()
    conn.close()


init_db()


# --------------------------------------------------------------------------------------
# helping tools
# --------------------------------------------------------------------------------------
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first", "error")
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


def verified_required(f):
    """Block unverified e-mail accounts from publishing (when REQUIRE_VERIFIED)."""
    @wraps(f)
    def decorated(*args, **kwargs):
        user = current_user()
        if REQUIRE_VERIFIED and user is not None and not user["email_verified"]:
            msg = "Please verify your email address first."
            if request.is_json:
                return jsonify(ok=False, error=msg), 403
            flash(msg, "error")
            return redirect(url_for("home"))
        return f(*args, **kwargs)
    return decorated


def check_account_status(user_row):
    if user_row["is_banned"]:
        return True, "Your account has been permanently banned."
    if user_row["suspended_until"]:
        try:
            until = datetime.fromisoformat(user_row["suspended_until"])
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
        except ValueError:
            until = None
        if until and until > datetime.now(timezone.utc):
            return True, f"Your account is suspended until {until.strftime('%Y-%m-%d %H:%M UTC')}."
    return False, ""


def current_user():
    if "user_id" not in session:
        return None
    if "_current_user" not in g:
        g._current_user = get_db().execute(
            "SELECT * FROM users WHERE id = ?", (session["user_id"],)
        ).fetchone()
    return g._current_user


def safe_referrer(default_endpoint="home"):
    """Same-site referrer path, else the given endpoint."""
    ref = request.referrer or ""
    host = request.host_url.rstrip("/")
    path = ref[len(host):] if ref.startswith(host) else ""
    return path if is_safe_next(path) else url_for(default_endpoint)


def site_url():
    return APP_BASE_URL or request.url_root.rstrip("/")


AR = {
    "Home": "الرئيسية", "Dashboard": "لوحة التحكم", "Add Skill": "أضف مهارة", "Report": "بلاغ",
    "Notifications": "الإشعارات", "Log out": "تسجيل الخروج", "Log in": "تسجيل الدخول",
    "Sign up": "إنشاء حساب", "How It Works": "كيف يعمل", "About": "حول", "FAQ": "الأسئلة الشائعة",
    "Quick Links": "روابط سريعة", "About Us": "من نحن", "Feedback": "ملاحظات",
    "Teach what you master, learn what you want .": "علّم ما تتقنه، وتعلّم ما تريد.",
    "All rights reserved.": "جميع الحقوق محفوظة.",
    "Skip to content": "تخطَّ إلى المحتوى", "Menu": "القائمة", "Main": "الرئيسية", "Close": "إغلاق",
    "Footer": "التذييل", "Your points": "نقاطك", "Explore": "استكشف",
}


def current_lang():
    lang = request.cookies.get("lang", "en")
    return lang if lang in LANGS else "en"


@app.route("/lang/<code>")
def set_language(code):
    resp = redirect(safe_referrer("landing"))
    if code in LANGS:
        resp.set_cookie("lang", code, max_age=365 * 24 * 3600, samesite="Lax", secure=IS_PROD)
    return resp


@app.context_processor
def inject_globals():
    unread = 0
    user = current_user()
    if user is not None:
        unread = get_db().execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0", (user["id"],)
        ).fetchone()[0]
    return {
        "current_user": user,
        "current_year": datetime.now(timezone.utc).year,
        "csrf_token": ensure_csrf_token(),
        "unread_notifications": unread,
        "lang": current_lang(),
        "text_dir": LANGS[current_lang()],
        "t": lambda s: AR.get(s, s) if current_lang() == "ar" else s,
        "require_verified": REQUIRE_VERIFIED,
        "site_url": site_url(),
        "canonical_url": site_url() + request.path,
    }


@app.before_request
def csrf_protect():
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        verify_csrf()


@app.before_request
def enforce_account_status():
    if request.endpoint == "static" or "user_id" not in session:
        return
    user = get_db().execute(
        "SELECT is_banned, suspended_until, pw_version FROM users WHERE id = ?", (session["user_id"],)
    ).fetchone()
    if user is None or session.get("pwv", 0) != user["pw_version"]:
        session.clear()          # deleted account or password changed -> sign out everywhere
        return
    blocked, message = check_account_status(user)
    if blocked and request.endpoint not in ("login", "logout", "landing"):
        session.clear()
        flash(message, "error")
        return redirect(url_for("login"))


CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self' https://accounts.google.com/gsi/client",
    "style-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/style",   # inline style="" attributes
    "img-src 'self' data: https://*.googleusercontent.com",
    "connect-src 'self' https://accounts.google.com/gsi/",
    "frame-src https://accounts.google.com/gsi/",
    "object-src 'none'", "base-uri 'self'", "form-action 'self'", "frame-ancestors 'self'",
])


ERROR_TEXT = {
    400: "Bad request.", 403: "You are not allowed to do that (or your session expired - reload the page).",
    404: "Page not found.", 405: "Method not allowed.", 413: "The upload is too large (max 5 MB).",
    429: "Too many requests. Please slow down.", 500: "Something went wrong on our side.",
}


def _error_page(code):
    if request.is_json or request.path.startswith(("/skills/", "/community/post")) and request.method != "GET":
        return jsonify(ok=False, error=ERROR_TEXT.get(code, "Error")), code
    return render_template("error.html", code=code, message=ERROR_TEXT.get(code, "Error")), code


for _code in (400, 403, 404, 405, 413, 429):
    app.register_error_handler(_code, lambda e, c=_code: _error_page(c))


@app.errorhandler(500)
def server_error(e):
    app.logger.exception("Unhandled error")
    return _error_page(500)


@app.route("/robots.txt")
def robots_txt():
    body = "\n".join([
        "User-agent: *",
        "Allow: /",
        "Disallow: /admin/", "Disallow: /dashboard", "Disallow: /profile", "Disallow: /my-",
        "Disallow: /community", "Disallow: /report", "Disallow: /notifications", "Disallow: /login",
        "Disallow: /register", "Disallow: /forgot-password", "Disallow: /reset-password/",
        "Disallow: /verify-email/", "Disallow: /history", "Disallow: /skills/new",
        f"Sitemap: {site_url()}/sitemap.xml", ""])
    return app.response_class(body, mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap_xml():
    base = site_url()
    urls = [(f"{base}/", None), (f"{base}/search", None)]
    for r in get_db().execute(
            "SELECT id, created_at FROM skills_offered WHERE published = 1 ORDER BY id DESC LIMIT 5000"):
        urls.append((f"{base}/skills/{r['id']}", (r["created_at"] or "")[:10] or None))
    items = "".join(
        f"<url><loc>{u}</loc>" + (f"<lastmod>{d}</lastmod>" if d else "") + "</url>" for u, d in urls)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</urlset>')
    return app.response_class(xml, mimetype="application/xml")


@app.route("/healthz")
def healthz():
    return {"status": "ok"}


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    resp.headers.setdefault("Content-Security-Policy", CSP)
    if IS_PROD:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.endpoint != "static" and "user_id" in session:
        resp.headers.setdefault("Cache-Control", "no-store")
        resp.headers.setdefault("X-Robots-Tag", "noindex")
    return resp


def clean_text(value, max_len):
    """Strip and hard-limit user supplied text."""
    return str(value or "").strip()[:max_len]


MIN_FINAL_QUESTIONS = 10
TEACHER_SHARE_RATE = 0.8   # the teacher receives 80%, the platform keeps 20%

# Points pricing per skill size: one-time certificate fee ("base") + price per lesson
SKILL_PRICES = {
    "full": {"base": 50, "lesson": 11, "name": "Full Skill"},
    "half": {"base": 25, "lesson": 9,  "name": "Half Skill"},
    "part": {"base": 10, "lesson": 3,  "name": "Part of Skill"},
}
SKILL_SIZES = SKILL_PRICES


def teacher_share(points):
    return int(round(points * TEACHER_SHARE_RATE))


def log_activity(user_id, action_type, details=""):
    """تسجيل نشاط في سجل المنصة"""
    try:
        db = get_db()
        ip = request.remote_addr or "Unknown"
        db.execute("""
            INSERT INTO platform_activity_log (user_id, action_type, details, ip_address)
            VALUES (?, ?, ?, ?)
        """, (user_id, action_type, details, ip))
        db.commit()
    except Exception as e:
        # في حال حدوث خطأ، لا نوقف التطبيق
        print(f"Failed to log activity: {e}")
    
def calculate_skill_price(skill_size, path_text):

    pricing = SKILL_PRICES.get(skill_size)

    if pricing is None:
        raise ValueError("Invalid skill size")

    try:
        items = json.loads(path_text or "[]")
    except (ValueError, TypeError):
        items = []

    lessons_count = 0

    for item in items:

        if item.get("type") == "lesson":
            lessons_count += 1

        elif item.get("type") == "chapter":
            lessons_count += len(item.get("lessons", []))

    total_price = (
        pricing["base"] +
        lessons_count * pricing["lesson"]
    )

    return total_price, lessons_count
# -------------------------------------------------------------------------------------
# pages: 
# -------------------------------------------------------------------------------------
# ------------------------------------------------------------------

 # ---------- صفحة إنشاء المهارة (GET) ----------

@app.route("/skills/new")
@login_required
@verified_required
def create_skill_page():
    return render_template("create_skill.html")

# ---------- استقبال المهارة من الـ JavaScript (POST) ----------
@app.post("/skills/create")
@login_required
@verified_required
@rate_limit(10, 3600, json_response=True)
def create_skill():
    if (request.content_length or 0) > 1_000_000:
        return {"ok": False, "error": "Skill content is too large"}, 413
    data = request.get_json(silent=True) or {}

    name = clean_text(data.get("name"), 100)
    size = data.get("size")
    items = data.get("items")
    keywords = clean_text(data.get("keywords"), 200)
    description = clean_text(data.get("description"), 2000)
    final_exam = data.get("finalExam")

    if not isinstance(final_exam, dict):
        return {"ok": False, "error": "A final exam is required"}, 400

    final_questions = final_exam.get("questions", [])

    # التحقق من أن الامتحان النهائي يحتوي على 10 أسئلة على الأقل
    if not isinstance(final_questions, list) or len(final_questions) < MIN_FINAL_QUESTIONS:
        return {
            "ok": False,
            "error": f"The final exam must contain at least {MIN_FINAL_QUESTIONS} questions"
        }, 400
    
    # التحقق من البيانات الأساسية
    if not name or size not in SKILL_SIZES or not isinstance(items, list):
        return {"ok": False, "error": "Invalid skill data"}, 400
    if len(items) > 200 or len(final_questions) > 200:
        return {"ok": False, "error": "Too many items"}, 400

    lessons_count = 0
    short_exam_questions = []

    for item in items:
        if not isinstance(item, dict):
            return {"ok": False, "error": "Invalid skill content"}, 400

        kind = item.get("type")

        if kind == "lesson":
            lessons_count += 1

        elif kind == "chapter":
            chapter_lessons = item.get("lessons", [])
            if not isinstance(chapter_lessons, list):
                return {"ok": False, "error": "Invalid chapter"}, 400
            lessons_count += len(chapter_lessons)

        elif kind == "exam":
            # جمع أسئلة الامتحانات القصيرة (إن وجدت)
            exam_questions = item.get("questions", [])
            if not isinstance(exam_questions, list):
                return {"ok": False, "error": "Invalid exam"}, 400
            short_exam_questions.extend(exam_questions)

    if lessons_count == 0:
        return {"ok": False, "error": "Add at least one lesson"}, 400

    db = get_db()

    try:
        # حفظ المهارة
        cur = db.execute(
            """
            INSERT INTO skills_offered
            (user_id, skill_name, skill_size, path_text, keywords, description)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                session["user_id"],
                name,
                size,
                json.dumps(items, ensure_ascii=False),
                keywords,
                description
            )
        )

        skill_id = cur.lastrowid

        # تجهيز الأسئلة (القصيرة + النهائية)
        all_questions = [(q, "short") for q in short_exam_questions] + [(q, "final") for q in final_questions]

        for question, exam_kind in all_questions:
            options = question.get("options", [])
            q_type = question.get("type", "mcq")

            if q_type not in ("tf", "mcq"):
                raise ValueError("Invalid question type")

            if q_type == "tf" and len(options) != 2:
                raise ValueError("True/False questions must have exactly 2 options")
            elif q_type == "mcq" and len(options) < 2:
                raise ValueError("Multiple-choice questions need at least 2 options")

            correct_index = question.get("correct", 0)
            if not isinstance(correct_index, int) or not (0 <= correct_index < len(options)):
                raise ValueError("Invalid correct answer")

            # حفظ السؤال
            question_cursor = db.execute("""
                INSERT INTO exam_questions
                (skill_offered_id, question_text, question_type, exam_kind)
                VALUES (?, ?, ?, ?)
            """, (
                skill_id,
                str(question["text"]).strip(),
                q_type,
                exam_kind
            ))

            # حفظ الخيارات
            for index, option in enumerate(options):
                db.execute("""
                    INSERT INTO exam_options
                    (question_id, option_text, is_correct)
                    VALUES (?, ?, ?)
                """, (
                    question_cursor.lastrowid,
                    str(option).strip(),
                    1 if index == correct_index else 0
                ))

        db.commit()
        log_activity(session["user_id"], "skill", f"Created new skill: {name}")
    except (KeyError, TypeError, ValueError, sqlite3.Error):
        db.rollback()
        app.logger.exception("Failed to create skill")
        return {"ok": False, "error": "Could not create skill. Please check your inputs."}, 400

    return {"ok": True, "id": skill_id}

# # ----------------- landing page --------------------
@app.route("/")
def landing():
    return render_template("landing.html")
# # --------------------------------------------------


# # --------------- login and register ----------------

# =========================================================
# GOOGLE LOGIN
# =========================================================
@app.route("/auth/google", methods=["POST"])
@rate_limit(20, 600, json_response=True)
def google_login():
    data = request.get_json(silent=True) or {}
    token = data.get("credential") or data.get("token")

    if not token:
        return jsonify({"ok": False, "error": "Google credential is missing"}), 400

    try:
        info = id_token.verify_oauth2_token(token, grequests.Request(), CLIENT_ID)
    except ValueError:
        return jsonify({"ok": False, "error": "Invalid or expired Google token"}), 401
    except Exception:
        app.logger.exception("Google token verification failed")
        return jsonify({"ok": False, "error": "Could not verify Google account"}), 500

    email = (info.get("email") or "").strip().lower()
    if not email or not info.get("email_verified"):
        return jsonify({"ok": False, "error": "Google email is not verified"}), 401

    name = clean_text(info.get("name") or email.split("@")[0], 80)
    db = get_db()

    try:
        user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

        if user is None:
            password_hash = generate_password_hash(secrets.token_hex(32))
            candidate = unique_username(db, email.split("@")[0])
            try:
                db.execute(
                    "INSERT INTO users (full_name, email, password_hash, username, email_verified) VALUES (?, ?, ?, ?, 1)",
                    (name, email, password_hash, candidate),
                )
                db.commit()
            except sqlite3.IntegrityError:
                db.rollback()
            user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()

        if user is None:
            return jsonify({"ok": False, "error": "Could not create or find user"}), 500
        if not user["email_verified"]:       # Google has verified this address
            db.execute("UPDATE users SET email_verified = 1 WHERE id = ?", (user["id"],))
            db.commit()

        blocked, message = check_account_status(user)
        if blocked:
            return jsonify({"ok": False, "error": message}), 403

        session.clear()
        session.permanent = True
        session["user_id"] = user["id"]
        session["full_name"] = user["full_name"]
        session["pwv"] = user["pw_version"]
        log_activity(user["id"], "login", "Google login")
        return jsonify({"ok": True, "redirect": url_for("home")}), 200

    except sqlite3.Error:
        db.rollback()
        app.logger.exception("Database error during Google login")
        return jsonify({"ok": False, "error": "Database error"}), 500


def unique_username(db, seed):
    base = re.sub(r"[^a-z0-9_]", "", seed.lower())[:15] or "user"
    candidate, counter = base, 1
    while db.execute("SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (candidate,)).fetchone():
        candidate = f"{base}{counter}"
        counter += 1
    return candidate


# =========================================================
# REGISTER
# =========================================================
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        if rate_limited(f"register:{client_ip()}", 10, 3600):
            flash("Too many sign-up attempts. Please try again later.", "error")
            return redirect(url_for("register"))

        full_name = clean_text(request.form.get("full_name"), 80)
        username = request.form.get("username", "").strip().lower()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        db = get_db()

        if not full_name or not email or not password:
            flash("All fields are required", "error")
            return redirect(url_for("register"))

        if not EMAIL_RE.match(email) or len(email) > 254:
            flash("Please enter a valid email address", "error")
            return redirect(url_for("register"))

        if not username:
            username = unique_username(db, email.split("@")[0])
        elif not re.match(r"^[a-z0-9_]{3,20}$", username):
            flash("Username must be 3-20 characters: letters, numbers and underscores only", "error")
            return redirect(url_for("register"))

        if db.execute("SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone():
            flash("This username is already taken", "error")
            return redirect(url_for("register"))

        if len(password) < 8 or len(password) > 128:
            flash("The password must be between 8 and 128 characters.", "error")
            return redirect(url_for("register"))

        if password != confirm_password:
            flash("The two passwords do not match", "error")
            return redirect(url_for("register"))

        try:
            cur = db.execute(
                "INSERT INTO users (full_name, email, password_hash, username) VALUES (?, ?, ?, ?)",
                (full_name, email, generate_password_hash(password), username),
            )
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            flash("Email or username is already registered", "error")
            return redirect(url_for("register"))

        log_activity(cur.lastrowid, "register", f"New user registered: {email}")
        send_verification_email(db, cur.lastrowid, email)
        flash("Account created! Check your inbox to verify your email, then log in.", "success")
        return redirect(url_for("login"))
    return render_template("register.html")


# =========================================================
# E-MAIL VERIFICATION & PASSWORD RESET
# =========================================================
def external_url(endpoint, **values):
    path = url_for(endpoint, **values)
    return f"{APP_BASE_URL}{path}" if APP_BASE_URL else url_for(endpoint, _external=True, **values)


def _hash_token(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def issue_token(db, user_id, purpose, hours):
    """Create a single-use token (only its hash is stored)."""
    raw = secrets.token_urlsafe(32)
    db.execute("DELETE FROM email_tokens WHERE user_id = ? AND purpose = ?", (user_id, purpose))
    db.execute(
        "INSERT INTO email_tokens (user_id, purpose, token_hash, expires_at) VALUES (?, ?, ?, ?)",
        (user_id, purpose, _hash_token(raw),
         (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()),
    )
    db.commit()
    return raw


def find_token(db, raw, purpose):
    row = db.execute(
        "SELECT * FROM email_tokens WHERE token_hash = ? AND purpose = ?", (_hash_token(raw), purpose)
    ).fetchone()
    if row and datetime.fromisoformat(row["expires_at"]) > datetime.now(timezone.utc):
        return row
    return None


def send_verification_email(db, user_id, email):
    raw = issue_token(db, user_id, "verify", 48)
    send_mail(email, "Verify your SkillSwap email",
              f"Welcome to SkillSwap!\n\nConfirm your email address:\n{external_url('verify_email', token=raw)}\n\n"
              "The link is valid for 48 hours. If you did not sign up, ignore this message.")


@app.route("/verify-email/<token>")
def verify_email(token):
    db = get_db()
    row = find_token(db, token, "verify")
    if not row:
        flash("This verification link is invalid or has expired.", "error")
        return redirect(url_for("login"))
    db.execute("UPDATE users SET email_verified = 1 WHERE id = ?", (row["user_id"],))
    db.execute("DELETE FROM email_tokens WHERE id = ?", (row["id"],))
    db.commit()
    flash("Email verified. Thank you!", "success")
    return redirect(url_for("home" if session.get("user_id") else "login"))


@app.route("/resend-verification", methods=["POST"])
@login_required
@rate_limit(3, 3600)
def resend_verification():
    user = current_user()
    if user["email_verified"]:
        flash("Your email is already verified.", "info")
    else:
        send_verification_email(get_db(), user["id"], user["email"])
        flash("Verification email sent.", "success")
    return redirect(safe_referrer("home"))


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if rate_limited(f"forgot-ip:{client_ip()}", 5, 3600) or rate_limited(f"forgot:{email}", 3, 3600):
            flash("Too many requests. Please try again later.", "error")
            return redirect(url_for("forgot_password"))
        db = get_db()
        user = db.execute("SELECT id, email FROM users WHERE email = ?", (email,)).fetchone()
        if user:
            raw = issue_token(db, user["id"], "reset", 1)
            send_mail(user["email"], "Reset your SkillSwap password",
                      f"Use this link to choose a new password (valid for 1 hour):\n"
                      f"{external_url('reset_password', token=raw)}\n\nIf you did not ask for this, ignore this message.")
        # same answer whether or not the account exists (no user enumeration)
        flash("If that email is registered, a reset link is on its way.", "success")
        return redirect(url_for("login"))
    return render_template("forgot_password.html")


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    db = get_db()
    row = find_token(db, token, "reset")
    if not row:
        flash("This reset link is invalid or has expired.", "error")
        return redirect(url_for("forgot_password"))
    if request.method == "POST":
        password = request.form.get("password", "")
        if not (8 <= len(password) <= 128) or password != request.form.get("confirm_password", ""):
            flash("Passwords must match and be 8-128 characters long.", "error")
            return redirect(url_for("reset_password", token=token))
        db.execute("UPDATE users SET password_hash = ?, pw_version = pw_version + 1, email_verified = 1 WHERE id = ?",
                   (generate_password_hash(password), row["user_id"]))
        db.execute("DELETE FROM email_tokens WHERE user_id = ?", (row["user_id"],))
        db.commit()
        log_activity(row["user_id"], "password_reset", "Password reset via email")
        flash("Password updated. You can log in now.", "success")
        return redirect(url_for("login"))
    return render_template("reset_password.html", token=token)


# =========================================================
# LOGIN / LOGOUT
# =========================================================
_DUMMY_HASH = generate_password_hash("not-a-real-password")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        # brute-force protection: per IP and per target account
        if rate_limited(f"login-ip:{client_ip()}", 20, 600) or \
           rate_limited(f"login-email:{email}", 8, 600):
            flash("Too many login attempts. Please wait a few minutes.", "error")
            return redirect(url_for("login"))

        user = get_db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        stored = user["password_hash"] if user else _DUMMY_HASH
        valid = check_password_hash(stored, password)

        if user is None or not valid:
            flash("Email or password is incorrect", "error")
            return redirect(url_for("login"))

        blocked, message = check_account_status(user)
        if blocked:
            flash(message, "error")
            return redirect(url_for("login"))

        session.clear()
        session.permanent = True
        session["user_id"] = user["id"]
        session["full_name"] = user["full_name"]
        session["pwv"] = user["pw_version"]
        log_activity(user["id"], "login", "User logged in")

        nxt = request.args.get("next")
        return redirect(nxt if is_safe_next(nxt) else url_for("home"))

    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    if "user_id" in session:
        log_activity(session["user_id"], "logout", "User logged out")
    session.clear()
    flash("You have been logged out successfully", "success")
    return redirect(url_for("landing"))


@app.route("/home")
@login_required
def home():
    query = request.args.get("q", "").strip()
    if query:
        return redirect(url_for("search_results", q=query))

    db = get_db()
    user_id = session["user_id"]

    results = db.execute("""
        SELECT so.id, so.skill_name, so.description, so.skill_size, so.keywords,
               u.full_name
        FROM skills_offered so
        JOIN users u ON u.id = so.user_id
        WHERE u.id != ? AND so.published = 1
        ORDER BY so.created_at DESC
        LIMIT 9
    """, (user_id,)).fetchall()

    enrolled = db.execute(
        "SELECT skill_id FROM skill_enrollments WHERE learner_id = ?", (user_id,)
    ).fetchall()
    request_status_map = {r["skill_id"]: "enrolled" for r in enrolled}

    return render_template("home.html", results=results, query="",
                           request_status_map=request_status_map)


def count_lessons(path_text):
    try:
        items = json.loads(path_text or "[]")
    except (ValueError, TypeError):
        return 0
    total = 0
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "lesson":
            total += 1
        elif item.get("type") == "chapter":
            total += len(item.get("lessons") or [])
    return total


@app.route("/search")
def search_results():
    query = request.args.get("q", "").strip()[:100]
    size_filter = request.args.get("size", "").strip()
    lesson_filter = request.args.get("lessons", "").strip()
    page = max(1, request.args.get("page", 1, type=int))
    limit = 10

    db = get_db()
    user_id = session.get("user_id")     # visitors may browse too (crawlable)

    # NOTE: path_text is deliberately NOT returned to clients (it contains the
    # short-exam answers); we only read it here to count lessons.
    sql = """
        SELECT so.id, so.skill_name, so.description, so.skill_size, so.keywords,
               so.path_text, u.full_name
        FROM skills_offered so
        JOIN users u ON u.id = so.user_id
        WHERE so.published = 1
    """
    params = []
    if user_id:
        sql += " AND u.id != ?"
        params.append(user_id)

    if query:
        pattern = f"%{like_escape(query)}%"
        sql += " AND (so.skill_name LIKE ? ESCAPE '\\' OR so.keywords LIKE ? ESCAPE '\\')"
        params += [pattern, pattern]

    if size_filter in SKILL_SIZES:
        sql += " AND so.skill_size = ?"
        params.append(size_filter)

    sql += " ORDER BY so.created_at DESC"

    matches = []
    for r in db.execute(sql, params).fetchall():
        n = count_lessons(r["path_text"])
        if lesson_filter == "1" and n > 5:
            continue
        if lesson_filter == "2" and not (6 <= n <= 10):
            continue
        if lesson_filter == "3" and n < 11:
            continue
        d = {k: r[k] for k in ("id", "skill_name", "description", "skill_size", "keywords", "full_name")}
        d["lessons_count"] = n
        matches.append(d)

    start = (page - 1) * limit
    skills_data = matches[start:start + limit]
    has_more = len(matches) > start + limit

    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"skills": skills_data, "has_more": has_more})

    return render_template(
        "search_results.html",
        skills=skills_data,
        total=len(matches),
        query=query,
        size_filter=size_filter,
        lesson_filter=lesson_filter,
        has_more=has_more,
        current_page=page,
    )


# =========================================================
# SKILL DETAILS
# =========================================================
@app.route("/skills/<int:skill_id>")
def skill_details(skill_id):
    db = get_db()

    skill = db.execute("""
        SELECT
            so.*,
            u.full_name,
            u.bio AS owner_bio,
            u.profile_picture,
            u.id AS owner_id
        FROM skills_offered so
        JOIN users u ON u.id = so.user_id
        WHERE so.id = ? AND so.published = 1
    """, (skill_id,)).fetchone()

    if skill is None:
        flash("Skill not found or no longer available.", "error")
        return redirect(url_for("search_results"))

    # ✅ 1. إعادة معالجة مسار التعلم (Curriculum)
    try:
        curriculum = json.loads(skill["path_text"] or "[]")
        if not isinstance(curriculum, list):
            curriculum = []
    except (ValueError, TypeError):
        curriculum = []

    # حساب عدد الدروس والامتحانات
    lessons_count = 0
    exams_count = 0

    for item in curriculum:
        if item.get("type") == "lesson":
            lessons_count += 1
        elif item.get("type") == "chapter":
            lessons_count += len(item.get("lessons", []))
        elif item.get("type") == "exam":
            exams_count += len(item.get("questions", []))

    # هل أرسل المستخدم طلباً لهذه المهارة من قبل؟
    viewer_id = session.get("user_id")
    existing_request = db.execute("""
        SELECT id, classroom_active
        FROM skill_enrollments
        WHERE learner_id = ? AND skill_id = ?
    """, (viewer_id, skill_id)).fetchone() if viewer_id else None

    price, lessons_count = calculate_skill_price(skill["skill_size"], skill["path_text"])

    # ✅ 2. جلب التقييمات ومتوسطها
    ratings = db.execute("""
        SELECT r.*, u.full_name, u.profile_picture 
        FROM skill_ratings r
        JOIN users u ON u.id = r.user_id
        WHERE r.skill_id = ?
        ORDER BY r.created_at DESC
    """, (skill_id,)).fetchall()
    
    avg_rating = db.execute(
        "SELECT AVG(rating) as avg, COUNT(*) as count FROM skill_ratings WHERE skill_id = ?",
        (skill_id,)
    ).fetchone()
    
    user_rating = db.execute(
        "SELECT * FROM skill_ratings WHERE skill_id = ? AND user_id = ?",
        (skill_id, viewer_id)
    ).fetchone() if viewer_id else None

    return render_template(
        "skill_details.html",
        skill=skill,
        curriculum=curriculum,  # الآن المتغير معرّف بشكل صحيح
        lessons_count=lessons_count,
        exams_count=exams_count,
        price=price,
        base_price=SKILL_PRICES[skill["skill_size"]]["base"],
        lesson_price=SKILL_PRICES[skill["skill_size"]]["lesson"],
        existing_request=existing_request,
        ratings=ratings,
        avg_rating=avg_rating,
        user_rating=user_rating
    )

@app.route("/skills/<int:skill_id>/rate", methods=["POST"])
@login_required
def rate_skill(skill_id):
    db = get_db()
    user_id = session["user_id"]
    
    # التأكد من أن المستخدم مسجل في المهارة
    enrollment = db.execute(
        "SELECT id FROM skill_enrollments WHERE learner_id = ? AND skill_id = ?",
        (user_id, skill_id)
    ).fetchone()
    
    if not enrollment:
        flash("You must be enrolled in this skill to rate it.", "error")
        return redirect(url_for("skill_details", skill_id=skill_id))
        
    done = db.execute(
        "SELECT COUNT(*) FROM lesson_progress WHERE enrollment_id = ? AND completed = 1",
        (enrollment["id"],)
    ).fetchone()[0]
    if done < 1:
        flash("Complete at least one lesson before reviewing this skill.", "error")
        return redirect(url_for("skill_details", skill_id=skill_id))

    rating = request.form.get("rating", type=int)
    comment = clean_text(request.form.get("comment"), 1000)
    
    if not rating or rating < 1 or rating > 5:
        flash("Invalid rating value.", "error")
        return redirect(url_for("skill_details", skill_id=skill_id))
        
    try:
        # إضافة أو تحديث التقييم (بفضل UNIQUE constraint)
        db.execute("""
            INSERT INTO skill_ratings (skill_id, user_id, rating, comment)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(skill_id, user_id) 
            DO UPDATE SET rating = excluded.rating, comment = excluded.comment, created_at = CURRENT_TIMESTAMP
        """, (skill_id, user_id, rating, comment))
        db.commit()
        flash("Thank you for your review!", "success")
    except sqlite3.Error:
        db.rollback()
        app.logger.exception("Failed to save rating")
        flash("Could not save your rating. Please try again.", "error")
        
    return redirect(url_for("skill_details", skill_id=skill_id))
# =========================================================
# REGISTER TO LEARN A SKILL
# =========================================================
@app.route("/skills/<int:skill_id>/request", methods=["POST"])
@login_required
def request_skill_learning(skill_id):
    db = get_db()
    learner_id = session["user_id"]
    skill = db.execute("SELECT * FROM skills_offered WHERE id=? AND published=1", (skill_id,)).fetchone()
    if skill is None:
        flash("Skill not found.", "error")
        return redirect(url_for("home"))
    if skill["user_id"] == learner_id:
        flash("You cannot enroll in your own skill.", "error")
        return redirect(url_for("home"))
    try:
        db.execute("INSERT OR IGNORE INTO skill_enrollments (learner_id, skill_id) VALUES (?, ?)", (learner_id, skill_id))
        db.commit()
        flash("You are enrolled! Start learning whenever you are ready.", "success")
        return redirect(url_for("skill_details", skill_id=skill_id))
    except sqlite3.Error:
        db.rollback()
        app.logger.exception("Enrollment failed")
        flash("Could not enroll in this skill.", "error")
        return redirect(url_for("skill_details", skill_id=skill_id))



# ------------------------------------------------------------------------------
# LEARNER CURRICULUM, PROGRESS, EXAMS AND CERTIFICATES
# ------------------------------------------------------------------------------
def init_learning_tables():
    conn = sqlite3.connect(DB_NAME)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript("""
      CREATE TABLE IF NOT EXISTS short_exam_progress (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        enrollment_id INTEGER NOT NULL,
        item_key TEXT NOT NULL,
        passed INTEGER NOT NULL DEFAULT 0,
        score_percent INTEGER NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(enrollment_id,item_key),
        FOREIGN KEY(enrollment_id) REFERENCES skill_enrollments(id) ON DELETE CASCADE
      );
      CREATE TABLE IF NOT EXISTS final_exam_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token TEXT NOT NULL UNIQUE,
        enrollment_id INTEGER NOT NULL,
        skill_id INTEGER NOT NULL,
        question_ids TEXT NOT NULL,
        submitted INTEGER NOT NULL DEFAULT 0,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(enrollment_id) REFERENCES skill_enrollments(id) ON DELETE CASCADE,
        FOREIGN KEY(skill_id) REFERENCES skills_offered(id) ON DELETE CASCADE
      );
      CREATE INDEX IF NOT EXISTS idx_final_sessions_day ON final_exam_sessions(enrollment_id,created_at);
    """)
    conn.commit(); conn.close()

init_learning_tables()


def curriculum_blocks(path_text):
    try:
        items = json.loads(path_text or "[]")
        if not isinstance(items, list): items = []
    except (ValueError, TypeError):
        items = []
    blocks=[]
    for item_index, item in enumerate(items):
        if not isinstance(item, dict): continue
        kind=item.get("type")
        if kind == "lesson":
            blocks.append({"type":"lesson", "key":f"lesson-{item_index}", "title":item.get("title") or "Lesson", "explanation":item.get("explanation") or "", "keyPoints":item.get("keyPoints") or []})
        elif kind == "chapter":
            for lesson_index, lesson in enumerate(item.get("lessons", [])):
                if isinstance(lesson, dict):
                    blocks.append({"type":"lesson", "key":f"chapter-{item_index}-lesson-{lesson_index}", "title":lesson.get("title") or "Lesson", "chapter":item.get("title") or "", "explanation":lesson.get("explanation") or "", "keyPoints":lesson.get("keyPoints") or []})
        elif kind == "exam":
            blocks.append({"type":"exam", "key":f"exam-{item_index}", "title":item.get("title") or "Knowledge Check", "questions":item.get("questions") or []})
    return blocks


def learner_context(skill_id):
    db=get_db()
    skill=db.execute("SELECT so.*,u.full_name AS teacher_name FROM skills_offered so JOIN users u ON u.id=so.user_id WHERE so.id=? AND so.published=1",(skill_id,)).fetchone()
    if not skill: return None,None
    enrollment=db.execute("SELECT * FROM skill_enrollments WHERE learner_id=? AND skill_id=?",(session["user_id"],skill_id)).fetchone()
    return skill,enrollment


def block_is_complete(db, enrollment_id, block):
    if block["type"] == "lesson":
        row=db.execute("SELECT completed FROM lesson_progress WHERE enrollment_id=? AND lesson_key=?",(enrollment_id,block["key"])).fetchone()
        return bool(row and row["completed"])
    row=db.execute("SELECT passed FROM short_exam_progress WHERE enrollment_id=? AND item_key=?",(enrollment_id,block["key"])).fetchone()
    return bool(row and row["passed"])


def learner_blocks(db, enrollment, skill):
    blocks=curriculum_blocks(skill["path_text"])
    for i,b in enumerate(blocks):
        b["completed"]=block_is_complete(db,enrollment["id"],b)
        b["locked"]=any(not block_is_complete(db,enrollment["id"],prior) for prior in blocks[:i])
        if b["type"] == "lesson":
            row=db.execute("SELECT points_paid FROM lesson_progress WHERE enrollment_id=? AND lesson_key=?",(enrollment["id"],b["key"])).fetchone()
            b["points_paid"]=row["points_paid"] if row else 0
            kp=db.execute("SELECT point_index,checked,note FROM keypoint_progress WHERE enrollment_id=? AND lesson_key=?",(enrollment["id"],b["key"])).fetchall()
            b["saved_points"]={r["point_index"]:{"checked":bool(r["checked"]),"note":r["note"] or ""} for r in kp}
        else:
            b["questions"]=[{"text":q.get("text",""),"options":q.get("options",[])} for q in b["questions"] if isinstance(q,dict)]
    return blocks


@app.route("/skills/<int:skill_id>/learn")
@login_required
def skill_learning(skill_id):
    db = get_db()
    skill, enrollment = learner_context(skill_id)
    
    if skill is None:
        flash("Skill not found.", "error")
        return redirect(url_for("home"))
    if enrollment is None:
        flash("Please enroll in this skill first.", "error")
        return redirect(url_for("skill_details", skill_id=skill_id))

    blocks = learner_blocks(db, enrollment, skill)
    user = db.execute("SELECT points FROM users WHERE id=?", (session["user_id"],)).fetchone()
    base = SKILL_PRICES.get(skill["skill_size"], SKILL_PRICES["full"])["base"]

    # ====================================================
    # جلب سجل محاولات الامتحانات القصيرة
    # ====================================================
    exam_attempts_db = db.execute("""
        SELECT item_key, passed, score_percent, attempts, updated_at 
        FROM short_exam_progress 
        WHERE enrollment_id = ?
    """, (enrollment["id"],)).fetchall()
    
    # تحويلها إلى قاموس يسهل الوصول إليه من القالب
    exam_history = {
        row["item_key"]: {
            "passed": bool(row["passed"]),
            "score": row["score_percent"],
            "attempts": row["attempts"],
            "last_attempt": row["updated_at"]
        } for row in exam_attempts_db
    }
    # ====================================================

    # تحديد الدرس الحالي
    requested_key = request.args.get("lesson", "").strip()
    current_block = None
    
    if requested_key:
        candidate = next((b for b in blocks if b["key"] == requested_key), None)
        if candidate and not candidate["locked"]:
            current_block = candidate

    if current_block is None:
        current_block = next(
            (b for b in blocks if not b["completed"] and not b["locked"]),
            None
        )

    if current_block is None and blocks:
        current_block = blocks[-1]

    return render_template(
        "learn_skill.html",
        skill=skill,
        enrollment=enrollment,
        blocks=blocks,
        current_block=current_block,
        balance=user["points"],
        base_price=base,
        exam_history=exam_history  # <--- تمرير السجل للقالب
    )


@app.post("/skills/<int:skill_id>/keypoint")
@login_required
def save_keypoint(skill_id):
    data=request.get_json(silent=True) or {}; key=str(data.get("lesson_key","")); index=data.get("point_index")
    if not key or not isinstance(index,int) or index<0: return jsonify(ok=False,error="Invalid key point"),400
    db=get_db(); skill,enrollment=learner_context(skill_id)
    if not enrollment: return jsonify(ok=False,error="Enrollment required"),403
    block=next((b for b in curriculum_blocks(skill["path_text"]) if b["key"]==key and b["type"]=="lesson"),None)
    if not block or index>=len(block["keyPoints"]): return jsonify(ok=False,error="Key point not found"),404
    if any(not block_is_complete(db,enrollment["id"],b) for b in curriculum_blocks(skill["path_text"])[:next(i for i,b in enumerate(curriculum_blocks(skill["path_text"])) if b["key"]==key)]):
        return jsonify(ok=False,error="This lesson is locked"),403
    db.execute("INSERT INTO keypoint_progress(enrollment_id,lesson_key,point_index,checked,note) VALUES(?,?,?,?,?) ON CONFLICT(enrollment_id,lesson_key,point_index) DO UPDATE SET checked=excluded.checked,note=excluded.note",(enrollment["id"],key,index,1 if data.get("checked") else 0,str(data.get("note",""))[:2000]))
    db.commit(); return jsonify(ok=True)

@app.post("/skills/<int:skill_id>/complete-lesson")
@login_required
def complete_lesson(skill_id):
    data=request.get_json(silent=True) or {}; key=str(data.get("lesson_key","")); db=get_db()
    skill,enrollment=learner_context(skill_id)
    if not enrollment: return jsonify(ok=False,error="Enrollment required"),403
    blocks=curriculum_blocks(skill["path_text"]); pos=next((i for i,b in enumerate(blocks) if b["key"]==key and b["type"]=="lesson"),None)
    if pos is None: return jsonify(ok=False,error="Lesson not found"),404
    if any(not block_is_complete(db,enrollment["id"],b) for b in blocks[:pos]): return jsonify(ok=False,error="Complete the previous lesson or exam first"),403
    if block_is_complete(db,enrollment["id"],blocks[pos]): return jsonify(ok=True,already_completed=True)
    price=SKILL_PRICES.get(skill["skill_size"],SKILL_PRICES["full"])["lesson"]
    teacher_id = skill["user_id"]
    share = teacher_share(price)
    try:
        db.execute("BEGIN IMMEDIATE")
        changed=db.execute("UPDATE users SET points=points-? WHERE id=? AND points>=?",(price,session["user_id"],price)).rowcount
        if changed != 1:
            db.rollback(); return jsonify(ok=False,error="Not enough points to complete this lesson"),402
        # ✅ تحويل 80% من النقاط إلى المعلم
        db.execute("UPDATE users SET points=points+? WHERE id=?", (share, teacher_id))
        db.execute("INSERT INTO lesson_progress(enrollment_id,lesson_key,completed,points_paid,completed_at) VALUES(?,?,1,?,CURRENT_TIMESTAMP) ON CONFLICT(enrollment_id,lesson_key) DO UPDATE SET completed=1,points_paid=excluded.points_paid,completed_at=CURRENT_TIMESTAMP",(enrollment["id"],key,price))
        db.commit()
        log_activity(session["user_id"], "lesson_complete", f"Completed lesson '{key}' in skill ID {skill_id}")

    except sqlite3.Error:
        db.rollback(); app.logger.exception("Lesson completion failed"); return jsonify(ok=False,error="Could not complete lesson"),500
    bal=db.execute("SELECT points FROM users WHERE id=?",(session["user_id"],)).fetchone()["points"]
    return jsonify(ok=True,points_paid=price,balance=bal,teacher_share=share)

@app.post("/skills/<int:skill_id>/short-exam/<item_key>")
@login_required
def submit_short_exam(skill_id,item_key):
    data=request.get_json(silent=True) or {}; answers=data.get("answers") or {}; db=get_db(); skill,enrollment=learner_context(skill_id)
    if not enrollment: return jsonify(ok=False,error="Enrollment required"),403
    blocks=curriculum_blocks(skill["path_text"]); pos=next((i for i,b in enumerate(blocks) if b["key"]==item_key and b["type"]=="exam"),None)
    if pos is None: return jsonify(ok=False,error="Exam not found"),404
    if any(not block_is_complete(db,enrollment["id"],b) for b in blocks[:pos]): return jsonify(ok=False,error="Complete the previous content first"),403
    raw_items=json.loads(skill["path_text"] or "[]"); item_index=int(item_key.split("-")[1]); questions=raw_items[item_index].get("questions",[])
    if not questions: return jsonify(ok=False,error="This exam has no questions"),400
    correct=0
    for i,q in enumerate(questions):
        try: chosen=int(answers.get(str(i),-1))
        except (TypeError,ValueError): chosen=-1
        if chosen == q.get("correct",-2): correct+=1
    score=round(correct*100/len(questions)); passed=score>=80
    db.execute("INSERT INTO short_exam_progress(enrollment_id,item_key,passed,score_percent,attempts,updated_at) VALUES(?,?,?,?,1,CURRENT_TIMESTAMP) ON CONFLICT(enrollment_id,item_key) DO UPDATE SET passed=MAX(short_exam_progress.passed,excluded.passed),score_percent=excluded.score_percent,attempts=short_exam_progress.attempts+1,updated_at=CURRENT_TIMESTAMP",(enrollment["id"],item_key,1 if passed else 0,score))
    db.commit(); return jsonify(ok=True,score=score,passed=passed,correct=correct,total=len(questions))


def final_exam_questions(db,skill_id):
    rows=db.execute("SELECT q.id,q.question_text FROM exam_questions q WHERE q.skill_offered_id=? AND q.exam_kind='final' ORDER BY RANDOM() LIMIT 10",(skill_id,)).fetchall()
    out=[]
    for q in rows:
        opts=db.execute("SELECT id,option_text FROM exam_options WHERE question_id=? ORDER BY id",(q["id"],)).fetchall()
        out.append({"id":q["id"],"text":q["question_text"],"options":[{"id":o["id"],"text":o["option_text"]} for o in opts]})
    return out


@app.route("/skills/<int:skill_id>/final-exam",methods=["GET"])
@login_required
def final_exam(skill_id):
    db=get_db(); skill,enrollment=learner_context(skill_id)
    if not enrollment: return redirect(url_for("skill_details",skill_id=skill_id))
    blocks=curriculum_blocks(skill["path_text"])
    if any(not block_is_complete(db,enrollment["id"],b) for b in blocks):
        flash("Complete all lessons and short exams before the final exam.","error"); return redirect(url_for("skill_learning",skill_id=skill_id))
    cert=db.execute("SELECT id FROM certificates WHERE enrollment_id=?",(enrollment["id"],)).fetchone()
    if cert: return redirect(url_for("certificate",certificate_id=cert["id"]))
    limit=skill["final_attempts_per_day"] or 3
    used=db.execute("SELECT COUNT(*) n FROM final_exam_sessions WHERE enrollment_id=? AND date(created_at)=date('now')",(enrollment["id"],)).fetchone()["n"]
    if used>=limit: return render_template("final_exam.html",skill=skill,questions=[],token=None,limit_reached=True,used=used,limit=limit)
    questions=final_exam_questions(db,skill_id)
    if len(questions)<10:
        flash("The teacher has not added 10 final exam questions yet.","error"); return redirect(url_for("skill_learning",skill_id=skill_id))
    token=secrets.token_urlsafe(32)
    db.execute("INSERT INTO final_exam_sessions(token,enrollment_id,skill_id,question_ids) VALUES(?,?,?,?)",(token,enrollment["id"],skill_id,json.dumps([q["id"] for q in questions])))
    db.commit()
    return render_template("final_exam.html",skill=skill,questions=questions,token=token,limit_reached=False,used=used+1,limit=limit)


@app.post("/skills/<int:skill_id>/final-exam/submit")
@login_required
def submit_final_exam(skill_id):
    data=request.get_json(silent=True) or {}; token=str(data.get("token","")); answers=data.get("answers") or {}; db=get_db()
    skill,enrollment=learner_context(skill_id)
    if not enrollment: return jsonify(ok=False,error="Enrollment required"),403
    try:
        db.execute("BEGIN IMMEDIATE")
        exam=db.execute("SELECT * FROM final_exam_sessions WHERE token=? AND skill_id=? AND enrollment_id=?",(token,skill_id,enrollment["id"])).fetchone()
        if not exam or exam["submitted"]: db.rollback(); return jsonify(ok=False,error="This exam session is invalid or already submitted"),400
        ids=json.loads(exam["question_ids"]); correct=0
        for qid in ids:
            right=db.execute("SELECT id FROM exam_options WHERE question_id=? AND is_correct=1",(qid,)).fetchone()
            if right and str(answers.get(str(qid),""))==str(right["id"]): correct+=1
        score=round(correct*100/len(ids)); passed=score>=80
        db.execute("UPDATE final_exam_sessions SET submitted=1 WHERE id=?",(exam["id"],))
        db.execute("INSERT INTO exam_attempts(user_id,skill_offered_id,skill_name,total_questions,correct_count,score_percent,passed) VALUES(?,?,?,?,?,?,?)",(session["user_id"],skill_id,skill["skill_name"],len(ids),correct,score,1 if passed else 0))
        cert_id=None

        if passed:
            base = SKILL_PRICES.get(skill["skill_size"], SKILL_PRICES["full"])["base"]
            teacher_id = skill["user_id"]
            share = teacher_share(base)

            paid = db.execute("UPDATE users SET points=points-? WHERE id=? AND points>=?",
                            (base, session["user_id"], base)).rowcount
            if paid != 1:
                db.rollback()
                return jsonify(ok=False, error="You passed, but do not have enough points for the final certificate fee. Contact support."), 402

            # ✅ تحويل 80% من رسم الشهادة إلى المعلم
            db.execute("UPDATE users SET points=points+? WHERE id=?", (share, teacher_id))

            # شهادة الطالب
            code = "SS-" + secrets.token_hex(6).upper()
            db.execute("""
                INSERT OR IGNORE INTO certificates
                (enrollment_id, learner_id, teacher_id, skill_id, certificate_code)
                VALUES (?,?,?,?,?)
            """, (enrollment["id"], session["user_id"], skill["user_id"], skill_id, code))
            
            cert = db.execute("SELECT id FROM certificates WHERE enrollment_id=?", (enrollment["id"],)).fetchone()
            cert_id = cert["id"]
            
            # ✅ جديد: شهادة المعلم
            learner_name = db.execute("SELECT full_name FROM users WHERE id=?", (session["user_id"],)).fetchone()["full_name"]
            teacher_cert_code = "TS-" + secrets.token_hex(6).upper()
            db.execute("""
                INSERT OR IGNORE INTO teaching_certificates
                (skill_id, teacher_id, enrollment_id, learner_id, learner_name, skill_name, certificate_code)
                VALUES (?,?,?,?,?,?,?)
            """, (skill_id, skill["user_id"], enrollment["id"], session["user_id"],
                learner_name, skill["skill_name"], teacher_cert_code))
            
            # إشعار للمعلم
            db.execute("""
                INSERT INTO notifications (user_id, title, content)
                VALUES (?,?,?)
            """, (skill["user_id"], "🎓 New Teaching Certificate Earned",
                f"{learner_name} completed your skill '{skill['skill_name']}'. "
                f"You now have a new teaching certificate!"))
            
            db.execute("UPDATE skill_enrollments SET completed_at=CURRENT_TIMESTAMP WHERE id=?", (enrollment["id"],))
            
            db.commit()
            log_activity(session["user_id"], "exam_pass", f"Passed final exam for skill: {skill['skill_name']}")
        balance=db.execute("SELECT points FROM users WHERE id=?",(session["user_id"],)).fetchone()["points"]
        return jsonify(ok=True,passed=passed,score=score,correct=correct,total=len(ids),certificate_url=url_for("certificate",certificate_id=cert_id) if cert_id else None,balance=balance)
    except sqlite3.Error:
        db.rollback(); app.logger.exception("Final exam submission failed"); return jsonify(ok=False,error="Could not submit exam"),500

@app.route("/teaching-certificates")
@login_required
def my_teaching_certificates():
    """صفحة تعرض كل شهادات التدريس للمعلم الحالي"""
    db = get_db()
    certs = db.execute("""
        SELECT tc.*
        FROM teaching_certificates tc
        WHERE tc.teacher_id = ?
        ORDER BY tc.issued_at DESC
    """, (session["user_id"],)).fetchall()
    return render_template("teaching_certificates.html", certificates=certs)


@app.route("/teaching-certificates/<int:cert_id>")
@login_required
def teaching_certificate(cert_id):
    """عرض شهادة تعليم فردية (قابلة للطباعة)"""
    db = get_db()
    cert = db.execute("""
        SELECT tc.*, u.full_name AS teacher_name
        FROM teaching_certificates tc
        JOIN users u ON u.id = tc.teacher_id
        WHERE tc.id = ? AND tc.teacher_id = ?
    """, (cert_id, session["user_id"])).fetchone()
    if not cert:
        return "Teaching certificate not found", 404
    return render_template("teaching_certificate.html", certificate=cert)
     
@app.route("/certificates/<int:certificate_id>")
@login_required
def certificate(certificate_id):
    cert=get_db().execute("SELECT c.*,u.full_name AS learner_name,s.skill_name,t.full_name AS teacher_name FROM certificates c JOIN users u ON u.id=c.learner_id JOIN skills_offered s ON s.id=c.skill_id JOIN users t ON t.id=c.teacher_id WHERE c.id=? AND c.learner_id=?",(certificate_id,session["user_id"])).fetchone()
    if not cert: return "Certificate not found",404
    return render_template("certificate.html",certificate=cert)


@app.route("/dashboard")
@login_required
def dashboard():
    db = get_db()
    user_id = session["user_id"]
    
    # 1. حساب الإحصائيات الحقيقية
    taught_count = db.execute("SELECT COUNT(*) FROM skills_offered WHERE user_id=?", (user_id,)).fetchone()[0]
    learned_count = db.execute("SELECT COUNT(*) FROM skill_enrollments WHERE learner_id=? AND completed_at IS NOT NULL", (user_id,)).fetchone()[0]
    
    # 2. حساب الستريك (Streak)
    # نجلب كل التواريخ التي أنهى فيها المستخدم درساً
    rows = db.execute("""
        SELECT DISTINCT DATE(lp.completed_at) as activity_date 
        FROM lesson_progress lp
        JOIN skill_enrollments se ON se.id = lp.enrollment_id
        WHERE se.learner_id = ? AND lp.completed = 1
        ORDER BY activity_date DESC
    """, (user_id,)).fetchall()
    
    dates = [datetime.strptime(r["activity_date"], "%Y-%m-%d").date() for r in rows if r["activity_date"]]
    
    streak = 0
    if dates:
        today = datetime.now(timezone.utc).date()
        yesterday = today - timedelta(days=1)
        
        # التحقق مما إذا كان النشاط الأخير اليوم أو أمس
        if dates[0] == today or dates[0] == yesterday:
            streak = 1
            current_date = dates[0]
            # عد الأيام المتتالية
            for i in range(1, len(dates)):
                if dates[i] == current_date - timedelta(days=1):
                    streak += 1
                    current_date = dates[i]
                else:
                    break

    # 3. تجهيز بيانات خريطة جيت هاب (GitHub Map)
    # نجلب عدد الدروس المكتملة لكل يوم
    activity_rows = db.execute("""
        SELECT DATE(lp.completed_at) as day, COUNT(*) as count
        FROM lesson_progress lp
        JOIN skill_enrollments se ON se.id = lp.enrollment_id
        WHERE se.learner_id = ? AND lp.completed = 1
        GROUP BY DATE(lp.completed_at)
    """, (user_id,)).fetchall()
    
    # تحويل البيانات إلى قاموس { '2023-10-25': 3, ... }
    activity_map = {r["day"]: r["count"] for r in activity_rows if r["day"]}
    
    # جلب نقاط المستخدم الحالية
    user_points = db.execute("SELECT points FROM users WHERE id=?", (user_id,)).fetchone()["points"]
    
    return render_template(
        "dashboard.html", 
        taught_count=taught_count, 
        learned_count=learned_count,
        streak=streak,
        activity_map=activity_map,
        user_points=user_points
    )


@app.route("/my-posts")
@login_required
def my_posts():
    db = get_db()
    user_id = session["user_id"]
    
    # جلب منشورات المستخدم الحالي
    posts = db.execute("""
        SELECT p.*, 
               (SELECT COUNT(*) FROM community_likes l WHERE l.post_id = p.id) as likes_count,
               (SELECT COUNT(*) FROM community_comments c WHERE c.post_id = p.id) as comments_count
        FROM community_posts p
        WHERE p.user_id = ?
        ORDER BY p.created_at DESC
    """, (user_id,)).fetchall()
    
    return render_template("my_posts.html", posts=posts)

@app.route("/community/post/<int:post_id>/edit", methods=["POST"])
@login_required
def edit_post(post_id):
    db = get_db()
    user_id = session["user_id"]
    
    # التأكد من أن المنشور يخص المستخدم الحالي
    post = db.execute("SELECT * FROM community_posts WHERE id = ? AND user_id = ?", (post_id, user_id)).fetchone()
    if not post:
        flash("Post not found or you don't have permission to edit it.", "error")
        return redirect(url_for("my_posts"))
        
    new_content = clean_text(request.form.get("content"), 2000)
    if not new_content:
        flash("Post content cannot be empty.", "error")
        return redirect(url_for("my_posts"))
        
    try:
        db.execute("UPDATE community_posts SET content = ? WHERE id = ?", (new_content, post_id))
        db.commit()
        flash("Post updated successfully!", "success")
    except sqlite3.Error:
        db.rollback()
        flash("An error occurred while updating the post.", "error")
        
    return redirect(url_for("my_posts"))

@app.route("/community/post/<int:post_id>/delete", methods=["POST"])
@login_required
def delete_post(post_id):
    db = get_db()
    user_id = session["user_id"]
    
    post = db.execute("SELECT * FROM community_posts WHERE id = ? AND user_id = ?", (post_id, user_id)).fetchone()
    if not post:
        flash("Post not found or you don't have permission to delete it.", "error")
        return redirect(url_for("my_posts"))
        
    try:
        db.execute("DELETE FROM community_posts WHERE id = ?", (post_id,))
        db.commit()
        flash("Post deleted successfully!", "success")
    except sqlite3.Error:
        db.rollback()
        flash("An error occurred while deleting the post.", "error")
        
    return redirect(url_for("my_posts"))


@app.route("/profile")
@login_required
def profile():
    db = get_db()
    user_id = session["user_id"]
    
    # جلب بيانات المستخدم
    user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    
    # 1. المهارات التي علمها
    taught_skills = db.execute("""
        SELECT id, skill_name FROM skills_offered 
        WHERE user_id = ? AND published = 1
    """, (user_id,)).fetchall()
    
    # 2. المهارات التي تعلمها
    learned_skills = db.execute("""
        SELECT so.id, so.skill_name, se.completed_at
        FROM skill_enrollments se
        JOIN skills_offered so ON so.id = se.skill_id
        WHERE se.learner_id = ? AND se.completed_at IS NOT NULL
    """, (user_id,)).fetchall()
    
    # 3. الشهادات
    student_certs = db.execute("""
        SELECT c.id, c.certificate_code, c.issued_at, so.skill_name
        FROM certificates c
        JOIN skills_offered so ON so.id = c.skill_id
        WHERE c.learner_id = ?
        ORDER BY c.issued_at DESC
    """, (user_id,)).fetchall()
    
    # 4. شهادات التدريس
    teaching_certs = db.execute("""
        SELECT id, certificate_code, issued_at, skill_name, learner_name
        FROM teaching_certificates
        WHERE teacher_id = ?
        ORDER BY issued_at DESC
    """, (user_id,)).fetchall()
    
    # ✅ 5. جلب قائمة الأصدقاء الفعليين (الذين تم قبول طلباتهم)
    friends = db.execute("""
        SELECT u.id, u.full_name, u.username, u.profile_picture
        FROM friendships f
        JOIN users u ON (u.id = f.friend_id OR u.id = f.user_id)
        WHERE (f.user_id = ? OR f.friend_id = ?) 
          AND f.status = 'accepted'
          AND u.id != ?
    """, (user_id, user_id, user_id)).fetchall()
    
    # 6. طلبات الصداقة المعلقة
    pending_requests = db.execute("""
        SELECT f.id as request_id, u.full_name, u.profile_picture, u.username
        FROM friendships f
        JOIN users u ON u.id = f.user_id
        WHERE f.friend_id = ? AND f.status = 'pending'
        ORDER BY f.created_at DESC
    """, (user_id,)).fetchall()
    
    return render_template(
        "profile.html", 
        user=user, 
        taught_skills=taught_skills,
        learned_skills=learned_skills,
        student_certs=student_certs,
        teaching_certs=teaching_certs,
        friends=friends,                  # الآن القائمة تحتوي على الأصدقاء
        pending_requests=pending_requests
    )

@app.route("/profile/edit", methods=["POST"])
@login_required
def edit_profile():
    db = get_db()
    user_id = session["user_id"]

    full_name = clean_text(request.form.get("full_name"), 80)
    bio = clean_text(request.form.get("bio"), 500)
    is_private = 1 if request.form.get("is_private") else 0

    if not full_name:
        flash("Name cannot be empty", "error")
        return redirect(url_for("profile"))

    picture_path = None
    try:
        picture_path = save_image(request.files.get("profile_picture"), prefix=f"u{user_id}_")
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("profile"))

    db.execute(
        "UPDATE users SET full_name = ?, bio = ?, is_profile_private = ? WHERE id = ?",
        (full_name, bio, is_private, user_id),
    )
    if picture_path:
        db.execute("UPDATE users SET profile_picture = ? WHERE id = ?", (picture_path, user_id))
    db.commit()
    session["full_name"] = full_name
    flash("Profile updated successfully!", "success")
    return redirect(url_for("profile"))


@app.route("/my-skills/taught")
@login_required
def my_taught_skills():
    db = get_db()
    user_id = session["user_id"]
    
    # جلب المهارات التي أنشأها المستخدم
    offered_skills = db.execute("SELECT * FROM skills_offered WHERE user_id=?", (user_id,)).fetchall()
    
    skills_data = []
    for skill in offered_skills:
        # جلب الطلاب الحاليين (الذين التحقوا ولم يكملوا)
        current_students = db.execute("""
            SELECT u.full_name, u.username 
            FROM skill_enrollments se
            JOIN users u ON u.id = se.learner_id
            WHERE se.skill_id = ? AND se.completed_at IS NULL
        """, (skill["id"],)).fetchall()
        
        # جلب الطلاب المتخرجين (الذين أكملوا)
        graduated_students = db.execute("""
            SELECT u.full_name, u.username 
            FROM skill_enrollments se
            JOIN users u ON u.id = se.learner_id
            WHERE se.skill_id = ? AND se.completed_at IS NOT NULL
        """, (skill["id"],)).fetchall()
        
        # ✅ جديد: جلب تقييمات وتعليقات هذه المهارة
        reviews = db.execute("""
            SELECT r.*, u.full_name, u.profile_picture 
            FROM skill_ratings r
            JOIN users u ON u.id = r.user_id
            WHERE r.skill_id = ?
            ORDER BY r.created_at DESC
        """, (skill["id"],)).fetchall()
        
        # حساب متوسط التقييم
        avg_rating = db.execute(
            "SELECT AVG(rating) as avg, COUNT(*) as count FROM skill_ratings WHERE skill_id = ?",
            (skill["id"],)
        ).fetchone()
        
        skills_data.append({
            "id": skill["id"],
            "skill_name": skill["skill_name"],
            "skill_size": skill["skill_size"],
            "current_students": current_students,
            "graduated_students": graduated_students,
            "reviews": reviews,          # ✅ تمرير التقييمات للقالب
            "avg_rating": avg_rating     # ✅ تمرير المتوسط للقالب
        })
        
    return render_template("manage_skills.html", skills=skills_data)



# =========================================================
# SEND CLASSROOM MESSAGE
# =========================================================

# =========================================================
# CLASSROOM — GROUP + PRIVATE CHAT
# =========================================================

def get_classroom_context(db, skill_id, user_id):

    skill = db.execute("""
        SELECT
            so.*,
            u.full_name AS teacher_name,
            u.profile_picture AS teacher_picture
        FROM skills_offered so
        JOIN users u ON u.id = so.user_id
        WHERE so.id = ?
    """, (skill_id,)).fetchone()

    if not skill:
        return None, None, []

    teacher_id = skill["user_id"]

    enrollment = db.execute("""
        SELECT *
        FROM skill_enrollments
        WHERE skill_id = ? AND learner_id = ?
    """, (skill_id, user_id)).fetchone()

    is_teacher = teacher_id == user_id

    if not is_teacher and not enrollment:
        return skill, None, []

    students = db.execute("""
        SELECT
            u.id,
            u.full_name,
            u.username,
            u.profile_picture,
            se.classroom_active,
            se.completed_at
        FROM skill_enrollments se
        JOIN users u ON u.id = se.learner_id
        WHERE se.skill_id = ?
        ORDER BY se.enrolled_at ASC
    """, (skill_id,)).fetchall()

    return skill, enrollment, students


@app.route("/skills/<int:skill_id>/classroom")
@app.route("/skills/<int:skill_id>/classroom/<int:student_id>")
@login_required
def classroom(skill_id, student_id=None):

    db = get_db()
    user_id = session["user_id"]

    skill, enrollment, students = get_classroom_context(
        db, skill_id, user_id
    )

    if not skill:
        flash("Classroom not found.", "error")
        return redirect(url_for("home"))

    teacher_id = skill["user_id"]
    is_teacher = teacher_id == user_id

    if not is_teacher:
        if not enrollment:
            flash("You are not enrolled in this skill.", "error")
            return redirect(url_for("skill_details", skill_id=skill_id))

        if not enrollment["classroom_active"]:
            # تفعيل الفصل تلقائياً إذا لم يكن مفعلاً
            db.execute("UPDATE skill_enrollments SET classroom_active = 1 WHERE id = ?", (enrollment["id"],))
            db.commit()
            # تحديث بيانات الالتحاق في الذاكرة
            enrollment = db.execute("SELECT * FROM skill_enrollments WHERE id = ?", (enrollment["id"],)).fetchone()


    # Default view is group chat
    chat_mode = request.args.get("chat", "group")
    active_student = None

    if is_teacher:

        if student_id:
            chat_mode = "private"
            active_student = next(
                (s for s in students if s["id"] == student_id),
                None
            )

            if not active_student:
                return redirect(url_for(
                    "classroom", skill_id=skill_id, chat="group"
                ))

        elif chat_mode.startswith("student:"):
            try:
                selected_id = int(chat_mode.split(":", 1)[1])
            except ValueError:
                selected_id = 0

            active_student = next(
                (s for s in students if s["id"] == selected_id),
                None
            )

            if active_student:
                chat_mode = "private"
            else:
                chat_mode = "group"

    else:
        if chat_mode not in ("group", "teacher"):
            chat_mode = "group"

    # Only activated students participate in the classroom
    active_students = [
        s for s in students if s["classroom_active"]
    ]

    if is_teacher:
        if chat_mode == "private" and active_student:
            peer_id = active_student["id"]
            chat_title = active_student["full_name"]
        else:
            chat_mode = "group"
            peer_id = teacher_id
            chat_title = "Classroom Group"
    else:
        if chat_mode == "teacher":
            peer_id = teacher_id
            chat_title = skill["teacher_name"]
        else:
            chat_mode = "group"
            peer_id = teacher_id
            chat_title = "Classroom Group"

    if chat_mode == "group":
        messages = db.execute("""
            SELECT
                m.*,
                u.full_name AS sender_name,
                u.profile_picture AS sender_picture
            FROM classroom_messages m
            JOIN users u ON u.id = m.sender_id
            WHERE m.skill_id = ?
              AND m.chat_type = 'group'
            ORDER BY m.id ASC
            LIMIT 500
        """, (skill_id,)).fetchall()

    else:
        messages = db.execute("""
            SELECT
                m.*,
                u.full_name AS sender_name,
                u.profile_picture AS sender_picture
            FROM classroom_messages m
            JOIN users u ON u.id = m.sender_id
            WHERE m.skill_id = ?
              AND m.chat_type = 'private'
              AND (
                  (m.sender_id = ? AND m.receiver_id = ?)
                  OR
                  (m.sender_id = ? AND m.receiver_id = ?)
              )
            ORDER BY m.id ASC
            LIMIT 500
        """, (
            skill_id,
            user_id, peer_id,
            peer_id, user_id
        )).fetchall()

    teacher_account = {
        "id": teacher_id,
        "full_name": skill["teacher_name"],
        "profile_picture": skill["teacher_picture"]
    }

    return render_template(
        "classroom.html",
        skill=skill,
        students=active_students,
        all_students=students,
        teacher_account=teacher_account,
        is_teacher=is_teacher,
        active_student=active_student,
        chat_mode=chat_mode,
        peer_id=peer_id,
        chat_title=chat_title,
        messages=messages
    )


# =========================================================
# SEND GROUP OR PRIVATE MESSAGE
# =========================================================

@app.route(
    "/skills/<int:skill_id>/classroom/send",
    methods=["POST"]
)
@login_required
@rate_limit(40, 60, json_response=True)
def send_message(skill_id):

    db = get_db()
    user_id = session["user_id"]

    data = request.get_json(silent=True) or {}

    content = str(data.get("content", "")).strip()
    chat_type = data.get("chat_type", "group")

    if not content:
        return jsonify(ok=False, error="Message cannot be empty"), 400

    if len(content) > 3000:
        return jsonify(ok=False, error="Message is too long"), 400

    skill, enrollment, students = get_classroom_context(
        db, skill_id, user_id
    )

    if not skill:
        return jsonify(ok=False, error="Skill not found"), 404

    teacher_id = skill["user_id"]
    is_teacher = teacher_id == user_id

    if not is_teacher:
        if not enrollment or not enrollment["classroom_active"]:
            return jsonify(ok=False, error="Classroom is not active"), 403

    if chat_type == "group":

        receiver_id = teacher_id

    elif chat_type == "private":

        try:
            receiver_id = int(data.get("receiver_id"))
        except (ValueError, TypeError):
            return jsonify(ok=False, error="Invalid receiver"), 400

        # Private conversations are only between teacher and enrolled student
        if is_teacher:
            valid = any(
                s["id"] == receiver_id and s["classroom_active"]
                for s in students
            )
        else:
            valid = receiver_id == teacher_id

        if not valid:
            return jsonify(ok=False, error="Invalid private conversation"), 403

    else:
        return jsonify(ok=False, error="Invalid chat type"), 400

    try:
        cur = db.execute("""
            INSERT INTO classroom_messages
            (skill_id, sender_id, receiver_id, content, chat_type)
            VALUES (?, ?, ?, ?, ?)
        """, (
            skill_id,
            user_id,
            receiver_id,
            content,
            chat_type
        ))

        db.commit()

        message = db.execute("""
            SELECT
                m.*,
                u.full_name AS sender_name,
                u.profile_picture AS sender_picture
            FROM classroom_messages m
            JOIN users u ON u.id = m.sender_id
            WHERE m.id = ?
        """, (cur.lastrowid,)).fetchone()

        return jsonify(ok=True, message=dict(message))

    except sqlite3.Error:
        db.rollback()
        app.logger.exception("Classroom message failed")
        return jsonify(ok=False, error="Database error"), 500


# =========================================================
# LOAD GROUP OR PRIVATE MESSAGES
# =========================================================

@app.route("/skills/<int:skill_id>/classroom/messages")
@login_required
def get_classroom_messages(skill_id):

    db = get_db()
    user_id = session["user_id"]

    skill, enrollment, students = get_classroom_context(
        db, skill_id, user_id
    )

    if not skill:
        return jsonify(ok=False, error="Skill not found"), 404

    teacher_id = skill["user_id"]
    is_teacher = teacher_id == user_id

    if not is_teacher:
        if not enrollment or not enrollment["classroom_active"]:
            return jsonify(ok=False, error="Classroom is not active"), 403

    chat_type = request.args.get("type", "group")

    if chat_type == "group":

        query = """
            SELECT m.*, u.full_name AS sender_name,
                   u.profile_picture AS sender_picture
            FROM classroom_messages m
            JOIN users u ON u.id = m.sender_id
            WHERE m.skill_id = ?
              AND m.chat_type = 'group'
              AND m.id > ?
            ORDER BY m.id ASC
            LIMIT 100
        """

        params = (skill_id, request.args.get("after", 0, type=int))

    elif chat_type == "private":

        try:
            peer_id = int(request.args.get("peer_id"))
        except (ValueError, TypeError):
            return jsonify(ok=False, error="Invalid conversation"), 400

        if is_teacher:
            valid = any(
                s["id"] == peer_id and s["classroom_active"]
                for s in students
            )
        else:
            valid = peer_id == teacher_id

        if not valid:
            return jsonify(ok=False, error="Unauthorized"), 403

        query = """
            SELECT m.*, u.full_name AS sender_name,
                   u.profile_picture AS sender_picture
            FROM classroom_messages m
            JOIN users u ON u.id = m.sender_id
            WHERE m.skill_id = ?
              AND m.chat_type = 'private'
              AND (
                  (m.sender_id = ? AND m.receiver_id = ?)
                  OR
                  (m.sender_id = ? AND m.receiver_id = ?)
              )
              AND m.id > ?
            ORDER BY m.id ASC
            LIMIT 100
        """

        params = (
            skill_id,
            user_id, peer_id,
            peer_id, user_id,
            request.args.get("after", 0, type=int)
        )

    else:
        return jsonify(ok=False, error="Invalid chat type"), 400

    rows = db.execute(query, params).fetchall()

    return jsonify(
        ok=True,
        messages=[dict(row) for row in rows]
    )

@app.route("/my-skills/learning")
@login_required
def my_learning_skills():
    db = get_db()
    user_id = session["user_id"]

    # جلب كل الالتحاقات مع بيانات المهارة والمعلّم
    rows = db.execute("""
        SELECT
            se.id              AS enrollment_id,
            se.enrolled_at,
            se.completed_at,
            so.id              AS skill_id,
            so.skill_name,
            so.skill_size,
            so.path_text,
            u.full_name        AS teacher_name,
            c.id               AS certificate_id,
            c.certificate_code,
            c.issued_at        AS certificate_issued_at
        FROM skill_enrollments se
        JOIN skills_offered so ON so.id = se.skill_id
        JOIN users u          ON u.id  = so.user_id
        LEFT JOIN certificates c ON c.enrollment_id = se.id
        WHERE se.learner_id = ?
        ORDER BY se.completed_at IS NULL DESC, se.enrolled_at DESC
    """, (user_id,)).fetchall()

    in_progress = []
    completed   = []

    for row in rows:
        # نحسب عدد الدروس الكلي من path_text
        try:
            items = json.loads(row["path_text"] or "[]")
            if not isinstance(items, list):
                items = []
        except (ValueError, TypeError):
            items = []

        total_lessons = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "lesson":
                total_lessons += 1
            elif item.get("type") == "chapter":
                total_lessons += len(item.get("lessons", []) or [])

        # نحسب عدد الدروس المكتملة لهذا الالتحاق
        done_lessons = db.execute("""
            SELECT COUNT(*) AS n
            FROM lesson_progress
            WHERE enrollment_id = ? AND completed = 1
        """, (row["enrollment_id"],)).fetchone()["n"]

        progress = 0
        if total_lessons > 0:
            progress = round(done_lessons * 100 / total_lessons)

        item = {
            "enrollment_id": row["enrollment_id"],
            "skill_id":      row["skill_id"],
            "skill_name":    row["skill_name"],
            "skill_size":    row["skill_size"],
            "teacher_name":  row["teacher_name"],
            "total_lessons": total_lessons,
            "done_lessons":  done_lessons,
            "progress":      progress,
            "completed_at":  row["completed_at"],
            "certificate_id": row["certificate_id"],
        }

        if row["completed_at"]:
            completed.append(item)
        else:
            in_progress.append(item)

    return render_template(
        "my_learning.html",
        in_progress=in_progress,
        completed=completed,
    )


# =========================================================
# STUDENT ACTIVATES CLASSROOM
# =========================================================


@app.route(
    "/skills/<int:skill_id>/classroom/activate",
    methods=["POST"]
)
@login_required
def activate_classroom(skill_id):

    db = get_db()
    student_id = session["user_id"]

    skill = db.execute("""
        SELECT id, user_id
        FROM skills_offered
        WHERE id = ? AND published = 1
    """, (skill_id,)).fetchone()

    if not skill:
        flash("Skill not found.", "error")
        return redirect(url_for("home"))

    if skill["user_id"] == student_id:
        flash("Teachers cannot activate their own classroom.", "error")
        return redirect(url_for("home"))

    enrollment = db.execute("""
        SELECT id
        FROM skill_enrollments
        WHERE skill_id = ? AND learner_id = ?
    """, (skill_id, student_id)).fetchone()

    if not enrollment:
        flash("You must enroll in this skill first.", "error")
        return redirect(url_for("skill_details", skill_id=skill_id))

    try:
        db.execute("""
            UPDATE skill_enrollments
            SET classroom_active = 1
            WHERE id = ?
        """, (enrollment["id"],))

        db.commit()

        flash("Your classroom is now active!", "success")

        return redirect(
            url_for("classroom", skill_id=skill_id, chat="group")
        )

    except sqlite3.Error:
        db.rollback()
        app.logger.exception("Classroom activation failed")
        flash("Could not activate classroom.", "error")
        return redirect(url_for("skill_details", skill_id=skill_id))


@app.route("/history")
@login_required
def history():
    db = get_db()
    user_id = session["user_id"]
    search_query = request.args.get("q", "").strip()
    
    activities = []

    # 1. جلب الدروس المكتملة
    lessons = db.execute("""
        SELECT lp.completed_at as date, so.skill_name, lp.points_paid 
        FROM lesson_progress lp
        JOIN skill_enrollments se ON se.id = lp.enrollment_id
        JOIN skills_offered so ON so.id = se.skill_id
        WHERE se.learner_id = ? AND lp.completed = 1
    """, (user_id,)).fetchall()
    
    for l in lessons:
        if l['date']:
            activities.append({
                'type': 'lesson',
                'title': f"Completed lesson in {l['skill_name']}",
                'date': l['date'],
                'points': -l['points_paid'], # سالب لأن النقاط تُخصم
                'icon': '📚',
                'color': '#4a7bf7'
            })

    # 2. جلب الشهادات
    certs = db.execute("""
        SELECT c.issued_at as date, so.skill_name 
        FROM certificates c
        JOIN skills_offered so ON so.id = c.skill_id
        WHERE c.learner_id = ?
    """, (user_id,)).fetchall()
    
    for c in certs:
        if c['date']:
            activities.append({
                'type': 'certificate',
                'title': f"Earned certificate for {c['skill_name']}",
                'date': c['date'],
                'points': 0,
                'icon': '🏆',
                'color': '#25845c'
            })

    # 3. جلب الامتحانات النهائية (حسب جدول exam_attempts)
    exams = db.execute("""
        SELECT created_at as date, skill_name, score_percent, passed 
        FROM exam_attempts
        WHERE user_id = ?
    """, (user_id,)).fetchall()
    
    for e in exams:
        if e['date']:
            status = "Passed" if e['passed'] else "Failed"
            activities.append({
                'type': 'exam',
                'title': f"Final exam for {e['skill_name']} ({e['score_percent']}%) - {status}",
                'date': e['date'],
                'points': 0,
                'icon': '🎓',
                'color': '#25845c' if e['passed'] else '#d93025'
            })

    # ترتيب كل الأنشطة من الأحدث إلى الأقدم
    activities.sort(key=lambda x: x['date'], reverse=True)

    # تطبيق البحث إذا وجد
    if search_query:
        activities = [a for a in activities if search_query.lower() in a['title'].lower()]

    return render_template("history.html", activities=activities, query=search_query)

# =========================================================
# COMMUNITY & SOCIAL FEATURES
# =========================================================

@app.route("/community")
@login_required
def community():
    db = get_db()
    user_id = session["user_id"]
    
    # ✅ جلب نوع التصفية من الرابط (الافتراضي: الكل)
    filter_type = request.args.get("type", "all")
    
    sql = """
        SELECT p.*, u.full_name, u.username, u.profile_picture,
               (SELECT COUNT(*) FROM community_likes l WHERE l.post_id = p.id) as likes_count,
               (SELECT COUNT(*) FROM community_comments c WHERE c.post_id = p.id) as comments_count,
               (SELECT 1 FROM community_likes l WHERE l.post_id = p.id AND l.user_id = ?) as is_liked
        FROM community_posts p
        JOIN users u ON u.id = p.user_id
    """
    params = [user_id]
    
    if filter_type == "question":
        sql += " WHERE p.post_type = 'question'"
    elif filter_type == "general":
        sql += " WHERE p.post_type = 'general'"
    else:
        filter_type = "all"
        sql += " WHERE p.post_type != 'suspended'"

    page = max(1, request.args.get("page", 1, type=int))
    sql += " ORDER BY p.created_at DESC, p.id DESC LIMIT 21 OFFSET ?"
    params.append((page - 1) * 20)
    
    posts = db.execute(sql, params).fetchall()
    has_more = len(posts) > 20
    posts = posts[:20]
    
    posts_data = []
    for p in posts:
        post = dict(p)
        # جلب التعليقات لكل منشور
        comments = db.execute("""
            SELECT c.*, u.full_name, u.username, u.profile_picture 
            FROM community_comments c
            JOIN users u ON u.id = c.user_id
            WHERE c.post_id = ?
            ORDER BY c.is_accepted DESC, c.created_at ASC
        """, (p["id"],)).fetchall()
        post["comments"] = [dict(c) for c in comments]
        posts_data.append(post)
        
    return render_template("community_feed.html", posts=posts_data, filter_type=filter_type,
                           page=page, has_more=has_more)



@app.route("/community/create", methods=["POST"])
@login_required
@verified_required
@rate_limit(10, 600)
def create_post():
    db = get_db()
    user_id = session["user_id"]

    content = clean_text(request.form.get("content"), 2000)
    post_type = request.form.get("post_type", "general")
    if post_type not in ("general", "question"):
        post_type = "general"

    if not content:
        flash("Post content cannot be empty.", "error")
        return redirect(url_for("community"))

    try:
        image_url = save_image(request.files.get("image"), prefix=f"post{user_id}_")
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("community"))

    db.execute(
        "INSERT INTO community_posts (user_id, content, image_url, post_type) VALUES (?, ?, ?, ?)",
        (user_id, content, image_url, post_type),
    )
    db.commit()

    log_activity(user_id, "post", f"Published a new post: {content[:50]}...")
    flash("Post published successfully!", "success")
    return redirect(url_for("community"))


@app.route("/community/post/<int:post_id>/like", methods=["POST"])
@login_required
@rate_limit(60, 60, json_response=True)
def like_post(post_id):
    db = get_db()
    user_id = session["user_id"]

    if not db.execute("SELECT 1 FROM community_posts WHERE id=? AND post_type!='suspended'", (post_id,)).fetchone():
        return jsonify({"ok": False, "error": "Post not found"}), 404
    
    # التحقق مما إذا كان قد أعجبه مسبقاً
    existing = db.execute("SELECT id FROM community_likes WHERE post_id=? AND user_id=?", (post_id, user_id)).fetchone()
    
    if existing:
        db.execute("DELETE FROM community_likes WHERE post_id=? AND user_id=?", (post_id, user_id))
        liked = False
    else:
        db.execute("INSERT INTO community_likes (post_id, user_id) VALUES (?, ?)", (post_id, user_id))
        liked = True
        
    db.commit()
    likes_count = db.execute("SELECT COUNT(*) FROM community_likes WHERE post_id=?", (post_id,)).fetchone()[0]
    
    return jsonify({"ok": True, "liked": liked, "likes_count": likes_count})

@app.route("/community/post/<int:post_id>/comment", methods=["POST"])
@login_required
@verified_required
@rate_limit(20, 300)
def comment_post(post_id):
    db = get_db()
    user_id = session["user_id"]
    content = clean_text(request.form.get("content"), 1000)

    if not db.execute("SELECT 1 FROM community_posts WHERE id=? AND post_type!='suspended'", (post_id,)).fetchone():
        flash("Post not found.", "error")
        return redirect(url_for("community"))
    
    if content:
        db.execute("INSERT INTO community_comments (post_id, user_id, content) VALUES (?, ?, ?)", (post_id, user_id, content))
        db.commit()
        flash("Comment added!", "success")
        
    return redirect(url_for("community"))

@app.route("/community/comment/<int:comment_id>/accept", methods=["POST"])
@login_required
def accept_answer(comment_id):
    db = get_db()
    user_id = session["user_id"]
    
    # جلب معلومات التعليق والمنشور
    comment = db.execute("""
        SELECT c.*, p.user_id as post_owner, p.accepted_comment_id 
        FROM community_comments c
        JOIN community_posts p ON p.id = c.post_id
        WHERE c.id = ?
    """, (comment_id,)).fetchone()
    
    if not comment or comment["post_owner"] != user_id:
        flash("You are not authorized to do this.", "error")
        return redirect(url_for("community"))

    post = db.execute("SELECT post_type FROM community_posts WHERE id=?", (comment["post_id"],)).fetchone()
    if not post or post["post_type"] != "question":
        flash("Only questions can have an accepted answer.", "error")
        return redirect(url_for("community"))

    if comment["user_id"] == user_id:
        flash("You cannot accept your own answer.", "error")
        return redirect(url_for("community"))
        
    # التأكد من عدم قبول إجابة أخرى مسبقاً
    if comment["accepted_comment_id"]:
        flash("You have already accepted an answer for this question.", "error")
        return redirect(url_for("community"))
        
    try:
        db.execute("BEGIN IMMEDIATE")
        
        # ✅ تعيين الإجابة كمقبولة في جدول التعليقات
        db.execute("UPDATE community_comments SET is_accepted=1 WHERE id=?", (comment_id,))
        # ✅ حفظ الإجابة المقبولة في المنشور
        db.execute("UPDATE community_posts SET accepted_comment_id=? WHERE id=?", (comment_id, comment["post_id"]))
        
        # ✅ تحويل 3 نقاط ثابتة (Bounty) للمجيب
        bounty = 3
        
        # سحب 3 نقاط من السائل
        paid = db.execute("UPDATE users SET points=points-? WHERE id=? AND points>=?", (bounty, user_id, bounty)).rowcount
        if paid != 1:
            db.rollback()
            flash("You don't have enough points to award the bounty.", "error")
            return redirect(url_for("community"))
        
        # إعطاء 3 نقاط للمجيب
        db.execute("UPDATE users SET points=points+? WHERE id=?", (bounty, comment["user_id"]))
        
        # إشعار للمجيب
        db.execute("""
            INSERT INTO notifications (user_id, title, content)
            VALUES (?, ?, ?)
        """, (comment["user_id"], "💡 Answer Accepted!", f"Your answer was accepted and you earned {bounty} points!"))
        
        db.commit()
        flash("Answer accepted and 3 points awarded!", "success")
    except sqlite3.Error:
        db.rollback()
        app.logger.exception("Failed to accept answer")
        flash("An error occurred.", "error")
        
    return redirect(url_for("community", type="question"))


# ---------- Friends System ----------
@app.route("/user/<int:user_id>/friend-request", methods=["POST"])
@login_required
def send_friend_request(user_id):
    db = get_db()
    current_id = session["user_id"]
    if current_id == user_id:
        return redirect(url_for("profile"))

    if not db.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone():
        flash("User not found.", "error")
        return redirect(url_for("community"))

    if db.execute("SELECT 1 FROM friendships WHERE user_id=? AND friend_id=?", (user_id, current_id)).fetchone():
        flash("This user already sent you a request, or you are already friends. Check your profile.", "info")
        return redirect(url_for("view_profile", user_id=user_id))
        
    try:
        db.execute("INSERT INTO friendships (user_id, friend_id) VALUES (?, ?)", (current_id, user_id))
        db.commit()
        flash("Friend request sent!", "success")
    except sqlite3.IntegrityError:
        flash("Request already sent or you are already friends.", "info")
        
    return redirect(url_for('view_profile', user_id=user_id) if user_id != current_id else url_for('profile'))

@app.route("/friend-request/<int:request_id>/accept", methods=["POST"])
@login_required
def accept_friend_request(request_id):
    db = get_db()
    user_id = session["user_id"]
    
    # التأكد أن الطلب موجه للمستخدم الحالي وأنه معلق
    req = db.execute(
        "SELECT * FROM friendships WHERE id = ? AND friend_id = ? AND status = 'pending'",
        (request_id, user_id)
    ).fetchone()
    
    if not req:
        flash("Friend request not found or already handled.", "error")
        return redirect(url_for("profile"))
        
    try:
        db.execute("UPDATE friendships SET status = 'accepted' WHERE id = ?", (request_id,))
        db.commit()
        flash("Friend request accepted!", "success")
    except sqlite3.Error:
        db.rollback()
        flash("An error occurred.", "error")
        
    return redirect(url_for("profile"))

@app.route("/friend-request/<int:request_id>/decline", methods=["POST"])
@login_required
def decline_friend_request(request_id):
    db = get_db()
    user_id = session["user_id"]
    
    # التأكد أن الطلب موجه للمستخدم الحالي وأنه معلق
    req = db.execute(
        "SELECT * FROM friendships WHERE id = ? AND friend_id = ? AND status = 'pending'",
        (request_id, user_id)
    ).fetchone()
    
    if not req:
        flash("Friend request not found or already handled.", "error")
        return redirect(url_for("profile"))
        
    try:
        # يمكنك حذف الطلب أو تغيير حالته إلى 'declined' (هنا سنقوم بحذفه لتنظيف الجدول)
        db.execute("DELETE FROM friendships WHERE id = ?", (request_id,))
        db.commit()
        flash("Friend request declined.", "info")
    except sqlite3.Error:
        db.rollback()
        flash("An error occurred.", "error")
        
    return redirect(url_for("profile"))


@app.route("/user/<int:user_id>")
@login_required
def view_profile(user_id):
    db = get_db()
    current_id = session["user_id"]
    
    user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not user:
        flash("User not found.", "error")
        return redirect(url_for("community"))
        
    is_self = (current_id == user_id)
    
    # التحقق من حالة الصداقة
    friendship = db.execute("""
        SELECT * FROM friendships 
        WHERE (user_id=? AND friend_id=?) OR (user_id=? AND friend_id=?)
    """, (current_id, user_id, user_id, current_id)).fetchone()
    
    is_friend = friendship and friendship["status"] == "accepted"
    
    # إذا كان البروفايل خاص وليس صديقاً وليس صاحب الحساب
    if user["is_profile_private"] and not is_friend and not is_self:
        return render_template("profile_private.html", user=user)
        
    # جلب البيانات العامة (المهارات، الشهادات)
    taught_skills = db.execute("SELECT id, skill_name FROM skills_offered WHERE user_id=? AND published=1", (user_id,)).fetchall()
    learned_skills = db.execute("""
        SELECT so.id, so.skill_name FROM skill_enrollments se
        JOIN skills_offered so ON so.id = se.skill_id
        WHERE se.learner_id=? AND se.completed_at IS NOT NULL
    """, (user_id,)).fetchall()
    
    return render_template(
        "profile_view.html", 
        user=user, 
        taught_skills=taught_skills, 
        learned_skills=learned_skills,
        is_self=is_self,
        is_friend=is_friend,
        friendship=friendship
    )

# تحديث البروفايل ليشمل الخصوصية
@app.route("/profile/privacy", methods=["POST"])
@login_required
def update_privacy():
    db = get_db()
    is_private = 1 if request.form.get("is_private") else 0
    db.execute("UPDATE users SET is_profile_private=? WHERE id=?", (is_private, session["user_id"]))
    db.commit()
    flash("Privacy settings updated.", "success")
    return redirect(url_for("profile"))

# =========================================================
# USER REPORTS & SUGGESTIONS
# =========================================================

@app.route("/report", methods=["GET", "POST"])
@login_required
def submit_report():
    if request.method == "POST":
        if rate_limited(f"report:{session['user_id']}", 5, 3600):
            flash("You are sending reports too quickly. Please try again later.", "error")
            return redirect(url_for("submit_report"))

        report_type = request.form.get("report_type", "suggestion")
        if report_type not in ("suggestion", "bug", "account"):
            report_type = "suggestion"
        subject = clean_text(request.form.get("subject"), 120)
        message = clean_text(request.form.get("message"), 3000)
        target = request.form.get("target_username", "").strip().lstrip("@")[:20]
        user_id = session["user_id"]

        if not subject or len(message) < 10:
            flash("Please fill in the subject and describe the issue (at least 10 characters).", "error")
            return redirect(url_for("submit_report"))

        db = get_db()
        if report_type == "account":
            reported = db.execute(
                "SELECT id FROM users WHERE username = ? COLLATE NOCASE", (target,)
            ).fetchone() if target else None
            if not reported:
                flash("Enter the exact username of the account you are reporting.", "error")
                return redirect(url_for("submit_report"))
            message = f"[Reported account: @{target} (id {reported['id']})]\n{message}"

        try:
            db.execute("BEGIN IMMEDIATE")
            # at most one reward per user per day (prevents point farming)
            rewarded_today = db.execute(
                """SELECT COUNT(*) FROM user_reports
                   WHERE user_id = ? AND points_awarded > 0 AND date(created_at) = date('now')""",
                (user_id,),
            ).fetchone()[0]
            reward = 0 if rewarded_today else 1

            db.execute(
                """INSERT INTO user_reports (user_id, report_type, subject, message, points_awarded)
                   VALUES (?, ?, ?, ?, ?)""",
                (user_id, report_type, subject, message, reward),
            )
            if reward:
                db.execute("UPDATE users SET points = points + 1 WHERE id = ?", (user_id,))
                db.execute(
                    "INSERT INTO notifications (user_id, title, content) VALUES (?, ?, ?)",
                    (user_id, "🌟 Thank you for your report!", "You earned 1 point for helping us improve SkillSwap."),
                )
            db.commit()
            flash("Report submitted successfully!" + (" You earned 1 point." if reward else
                  " (The daily point reward was already given today.)"), "success")
        except sqlite3.Error:
            db.rollback()
            app.logger.exception("Failed to submit report")
            flash("An error occurred. Please try again.", "error")

        return redirect(url_for("dashboard"))

    return render_template("report.html")


# =========================================================
# NOTIFICATIONS
# =========================================================
@app.route("/notifications", methods=["GET", "POST"])
@login_required
def notifications():
    db = get_db()
    user_id = session["user_id"]
    if request.method == "POST":
        db.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (user_id,))
        db.commit()
        return redirect(url_for("notifications"))
    items = db.execute(
        "SELECT * FROM notifications WHERE user_id = ? ORDER BY id DESC LIMIT 100", (user_id,)
    ).fetchall()
    return render_template("notifications.html", items=items)


# =========================================================
# Admin system
# =========================================================
from admin_system import admin_bp, init_admin_db  # noqa: E402

app.register_blueprint(admin_bp)
with app.app_context():
    init_admin_db()


if __name__ == "__main__":
    app.run()
    
