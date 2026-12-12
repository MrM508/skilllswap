"""Admin panel (levels 1-3) for SkillSwap.

Security model
--------------
* Level 1 = super admin. A super admin is an admin row with appointed_by IS NULL.
  Only super admins may temporarily drop to level 2/3 and return to level 1.
* Opening the panel requires a master key. Only its *hash* is configured, through
  the ADMIN_MASTER_KEY_HASH environment variable (see tools/make_admin_key_hash.py).
* Every state-changing request needs a CSRF token and is written to the audit log.
"""
import csv
import hmac
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from io import StringIO

from flask import (
    Blueprint, Response, abort, current_app, flash, redirect,
    render_template, request, session, url_for,
)
from werkzeug.security import check_password_hash

from db import get_db as _db
from security import (
    client_ip, csv_safe, is_safe_next, like_escape,
    rate_limited, verify_csrf,
)

log = logging.getLogger(__name__)
admin_bp = Blueprint("admin_bp", __name__, url_prefix="/admin")

MASTER_KEY_TTL = 30 * 60  # seconds the unlocked panel stays valid

DEFAULT_ROLE_PERMISSIONS = {
    1: {"manage.admins", "impersonate.admin", "view.audit", "ban.user", "warn.user",
        "grant.points", "review.content", "appoint.admin", "revoke.permission",
        "grant.permission", "delete.admin"},
    2: {"ban.user", "warn.user", "grant.points", "review.content", "appoint.admin",
        "grant.permission", "revoke.permission", "view.audit"},
    3: {"warn.user", "suspend.content"},
}
NEVER_DELEGABLE = {"manage.admins", "impersonate.admin", "delete.admin"}


# ------------------------------------------------------------------ schema
def init_admin_db():
    conn = sqlite3.connect(current_app.config["DB_NAME"])
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS admin_profiles (
            user_id     INTEGER PRIMARY KEY,
            level       INTEGER NOT NULL DEFAULT 3 CHECK (level IN (1,2,3)),
            appointed_by INTEGER,
            appointed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_active   INTEGER NOT NULL DEFAULT 1,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS admin_permission_overrides (
            id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER NOT NULL, permission TEXT NOT NULL,
            granted INTEGER NOT NULL DEFAULT 1, granted_by INTEGER NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (admin_id, permission), FOREIGN KEY (admin_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id INTEGER NOT NULL, action TEXT NOT NULL,
            target_type TEXT, target_id INTEGER, reason TEXT DEFAULT '', meta_json TEXT DEFAULT '{}',
            ip TEXT DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS admin_bans (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, ban_type TEXT NOT NULL,
            reason TEXT DEFAULT '', issued_by INTEGER NOT NULL, expires_at TIMESTAMP,
            revoked_by INTEGER, revoked_at TIMESTAMP, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS admin_warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, reason TEXT NOT NULL,
            issued_by INTEGER NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS point_grants (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, amount INTEGER NOT NULL,
            reason TEXT DEFAULT '', granted_by INTEGER NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS content_reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT, content_type TEXT NOT NULL, content_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', submitted_by INTEGER NOT NULL, reviewed_by INTEGER,
            reviewed_at TIMESTAMP, notes TEXT DEFAULT '', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(id DESC);
    """)
    # Optional bootstrap of the first super admin (no SQL console needed).
    # Only when no super admin exists yet; register the account first, then restart the app.
    email = os.environ.get("ADMIN_BOOTSTRAP_EMAIL", "").strip().lower()
    has_super = conn.execute("SELECT 1 FROM admin_profiles WHERE appointed_by IS NULL").fetchone()
    if email and not has_super:
        row = conn.execute("SELECT id FROM users WHERE email = ? AND email_verified = 1", (email,)).fetchone()
        if row:
            conn.execute(
                "INSERT OR IGNORE INTO admin_profiles (user_id, level, appointed_by) VALUES (?, 1, NULL)",
                (row[0],),
            )
    conn.commit()
    conn.close()

def bootstrap_super_admin(user_id):
    """Make the account whose VERIFIED email equals ADMIN_BOOTSTRAP_EMAIL the super admin.
    Works only while no active super admin exists (one-time bootstrap)."""
    email = os.environ.get("ADMIN_BOOTSTRAP_EMAIL", "").strip().lower()
    if not email:
        return False
    db = _db()
    if not db.execute("SELECT 1 FROM users WHERE id = ? AND email = ? AND email_verified = 1",
                      (user_id, email)).fetchone():
        return False
    if db.execute("SELECT 1 FROM admin_profiles WHERE appointed_by IS NULL AND is_active = 1").fetchone():
        return False
    db.execute("INSERT INTO admin_profiles (user_id, level, appointed_by, is_active) VALUES (?, 1, NULL, 1) "
               "ON CONFLICT(user_id) DO UPDATE SET level = 1, appointed_by = NULL, is_active = 1", (user_id,))
    db.commit()
    return True
# ------------------------------------------------------------- permissions
def get_admin_profile(user_id):
    if not user_id:
        return None
    row = _db().execute(
        "SELECT user_id, level, is_active, appointed_by FROM admin_profiles "
        "WHERE user_id=? AND is_active=1", (user_id,)
    ).fetchone()
    return dict(row) if row else None


def is_admin(user_id=None):
    return get_admin_profile(user_id or session.get("user_id")) is not None


def is_super_admin(user_id=None):
    p = get_admin_profile(user_id or session.get("user_id"))
    return bool(p and p["appointed_by"] is None)


def admin_level(user_id=None):
    p = get_admin_profile(user_id or session.get("user_id"))
    return p["level"] if p else 0


def can(user_id, permission):
    p = get_admin_profile(user_id)
    if not p:
        return False
    if p["level"] == 1:
        return True
    base = permission in DEFAULT_ROLE_PERMISSIONS.get(p["level"], set())
    ov = _db().execute(
        "SELECT granted FROM admin_permission_overrides WHERE admin_id=? AND permission=?",
        (user_id, permission),
    ).fetchone()
    if ov:
        if ov["granted"] and permission in NEVER_DELEGABLE:
            return False
        return bool(ov["granted"])
    return base


def log_action(actor_id, action, target_type=None, target_id=None, reason="", meta=None):
    try:
        db = _db()
        db.execute(
            "INSERT INTO audit_logs (actor_id, action, target_type, target_id, reason, meta_json, ip) "
            "VALUES (?,?,?,?,?,?,?)",
            (actor_id, action, target_type, target_id, reason, json.dumps(meta or {}), client_ip()),
        )
        db.commit()
    except sqlite3.Error:
        log.exception("Could not write audit log")


# ------------------------------------------------------------ master key
def _dev_plain_key():
    """Development convenience: ADMIN_MASTER_KEY (plain text) is honoured only outside production."""
    if os.environ.get("PRODUCTION") == "1":
        return ""
    return os.environ.get("ADMIN_MASTER_KEY", "")


def master_key_configured():
    return bool(os.environ.get("ADMIN_MASTER_KEY_HASH") or _dev_plain_key())


def check_master_key(candidate):
    if not candidate:
        return False
    plain = _dev_plain_key()
    if plain and hmac.compare_digest(plain.encode(), candidate.encode()):
        return True
    stored = os.environ.get("ADMIN_MASTER_KEY_HASH", "")
    if not stored:
        return False
    try:
        return check_password_hash(stored, candidate)
    except ValueError:
        return False


def master_key_valid():
    ts = session.get("master_key_at")
    return bool(ts and time.time() - ts < MASTER_KEY_TTL)


def admin_required(min_level=None, permission=None):
    def deco(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            uid = session.get("user_id")
            if not uid:
                return redirect(url_for("login"))
            bootstrap_super_admin(uid)
            profile = get_admin_profile(uid)
            if not profile:
                abort(403)
            if min_level is not None and profile["level"] > min_level:
                abort(403)
            if permission and not can(uid, permission):
                abort(403)
            if not master_key_valid():
                return redirect(url_for("admin_bp.auth_admin", next=request.full_path.rstrip("?")))
            return f(*args, **kwargs)
        return wrapper
    return deco


@admin_bp.route("/auth-key", methods=["GET", "POST"])
def auth_admin():
    uid = session.get("user_id")
    if uid:
        bootstrap_super_admin(uid)
    if not uid or not get_admin_profile(uid):
        abort(403)
    if not master_key_configured():
        return render_template("admin/key_prompt.html", title="Admin panel locked",
                               text="ADMIN_MASTER_KEY_HASH is not configured on the server. "
                                    "Generate one with tools/make_admin_key_hash.py.",
                               form=False), 503
    if request.method == "POST":
        verify_csrf()
        if rate_limited(f"adminkey:{uid}:{client_ip()}", 5, 600):
            flash("Too many attempts. Try again in a few minutes.", "error")
        elif check_master_key(request.form.get("master_key", "")):
            session["master_key_at"] = time.time()
            log_action(uid, "admin.unlock")
            nxt = request.args.get("next")
            return redirect(nxt if is_safe_next(nxt) else url_for("admin_bp.dashboard"))
        else:
            log_action(uid, "admin.unlock.failed")
            flash("Invalid master key.", "error")
    return render_template("admin/key_prompt.html", title="Admin Authentication",
                           text="Enter the master key to open the admin panel.",
                           field="master_key", button="Unlock Panel", form=True)


@admin_bp.route("/logout-key", methods=["POST"])
def logout_key():
    session.pop("master_key_at", None)
    flash("Admin panel locked.", "success")
    return redirect(url_for("admin_bp.auth_admin"))


def can_manage_admin(actor_id, target_id):
    a, t = get_admin_profile(actor_id), get_admin_profile(target_id)
    if not a or not t or actor_id == target_id:
        return False
    if t["appointed_by"] is None:      # super admins can never be managed
        return False
    if a["level"] == 1:
        return t["level"] in (2, 3)
    if a["level"] == 2:
        return t["level"] == 3
    return False


def expire_bans():
    now = datetime.now(timezone.utc).isoformat()
    db = _db()
    try:
        db.execute("UPDATE users SET suspended_until = NULL WHERE suspended_until IS NOT NULL AND suspended_until <= ?", (now,))
        db.execute("UPDATE admin_bans SET revoked_at = ? WHERE revoked_at IS NULL AND ban_type = 'temp' "
                   "AND expires_at IS NOT NULL AND expires_at <= ?", (now, now))
        db.commit()
    except sqlite3.Error:
        db.rollback()


def _target_exists(target_id):
    return _db().execute("SELECT 1 FROM users WHERE id=?", (target_id,)).fetchone() is not None


@admin_bp.app_context_processor
def admin_ctx():
    if request.blueprint != "admin_bp" or not session.get("user_id"):
        return {}
    uid = session["user_id"]
    return {
        "admin_level": admin_level(uid),
        "admin_can": lambda p: can(uid, p),
        "is_super_admin": is_super_admin(uid),
    }


# ============================================================= dashboard
@admin_bp.route("/")
@admin_required()
def dashboard():
    expire_bans()
    db = _db()
    uid = session["user_id"]
    stats = {
        "users": db.execute("SELECT COUNT(*) FROM users").fetchone()[0],
        "banned": db.execute("SELECT COUNT(*) FROM users WHERE is_banned=1 OR suspended_until IS NOT NULL").fetchone()[0],
        "skills": db.execute("SELECT COUNT(*) FROM skills_offered").fetchone()[0],
        "pending_reviews": db.execute("SELECT COUNT(*) FROM content_reviews WHERE status='pending'").fetchone()[0],
        "admins": db.execute("SELECT COUNT(*) FROM admin_profiles WHERE is_active=1").fetchone()[0],
    }
    recent_logs = db.execute(
        "SELECT al.*, u.full_name AS actor_name FROM audit_logs al "
        "LEFT JOIN users u ON u.id = al.actor_id ORDER BY al.id DESC LIMIT 15"
    ).fetchall()
    return render_template(
        "admin/dashboard.html",
        level=admin_level(uid), stats=stats,
        recent_logs=[dict(r) for r in recent_logs], can=can,
    )


# ================================================================ admins
@admin_bp.route("/admins")
@admin_required(min_level=1)
def admins_list():
    rows = _db().execute(
        "SELECT ap.user_id, ap.level, ap.is_active, ap.appointed_at, ap.appointed_by, "
        "u.full_name, u.email, u.username FROM admin_profiles ap JOIN users u ON u.id = ap.user_id"
    ).fetchall()
    return render_template("admin/admins.html", admins=[dict(r) for r in rows], can=can)


@admin_bp.route("/admins/appoint", methods=["POST"])
@admin_required(permission="appoint.admin")
def admins_appoint():
    verify_csrf()
    actor = session["user_id"]
    actor_lvl = admin_level(actor)
    email = request.form.get("email", "").strip().lower()
    level = request.form.get("level", type=int)
    reason = request.form.get("reason", "").strip()[:300]
    if level not in (2, 3) or (actor_lvl == 2 and level != 3) or (actor_lvl == 3):
        flash("Invalid level appointment.", "error")
        return redirect(url_for("admin_bp.admins_list"))
    db = _db()
    target = db.execute("SELECT id, full_name FROM users WHERE email=?", (email,)).fetchone()
    if not target:
        flash("No user found with that email.", "error")
        return redirect(url_for("admin_bp.admins_list"))
    existing = db.execute("SELECT is_active FROM admin_profiles WHERE user_id=?", (target["id"],)).fetchone()
    if existing and existing["is_active"]:
        flash("User is already an admin.", "error")
        return redirect(url_for("admin_bp.admins_list"))
    try:
        if existing:   # re-activate a previously deactivated admin
            db.execute("UPDATE admin_profiles SET level=?, appointed_by=?, is_active=1, "
                       "appointed_at=CURRENT_TIMESTAMP WHERE user_id=?", (level, actor, target["id"]))
        else:
            db.execute("INSERT INTO admin_profiles (user_id, level, appointed_by) VALUES (?,?,?)",
                       (target["id"], level, actor))
        db.commit()
        log_action(actor, "admin.appoint", "admin", target["id"], reason, {"level": level})
        flash(f"{target['full_name']} appointed as level {level}.", "success")
    except sqlite3.Error:
        db.rollback()
        flash("Could not appoint admin.", "error")
    return redirect(url_for("admin_bp.admins_list"))


@admin_bp.route("/admins/<int:target_id>/deactivate", methods=["POST"])
@admin_required(permission="delete.admin")
def admins_deactivate(target_id):
    verify_csrf()
    actor = session["user_id"]
    if not can_manage_admin(actor, target_id):
        abort(403)
    db = _db()
    try:
        db.execute("UPDATE admin_profiles SET is_active=0 WHERE user_id=?", (target_id,))
        db.commit()
        log_action(actor, "admin.deactivate", "admin", target_id, request.form.get("reason", "")[:300])
        flash("Admin deactivated.", "success")
    except sqlite3.Error:
        db.rollback()
        flash("Could not deactivate.", "error")
    return redirect(url_for("admin_bp.admins_list"))


# ================================================================= users
@admin_bp.route("/users")
@admin_required(min_level=2, permission="ban.user")
def users_list():
    q = request.args.get("q", "").strip()[:100]
    db = _db()
    base = ("SELECT u.id, u.full_name, u.email, u.username, u.points, u.is_banned, u.suspended_until, "
            "(SELECT COUNT(*) FROM admin_bans b WHERE b.user_id=u.id AND b.revoked_at IS NULL) AS active_bans "
            "FROM users u")
    if q:
        p = f"%{like_escape(q)}%"
        rows = db.execute(base + " WHERE u.email LIKE ? ESCAPE '\\' OR u.full_name LIKE ? ESCAPE '\\' "
                          "OR u.username LIKE ? ESCAPE '\\' ORDER BY u.id DESC LIMIT 200", (p, p, p)).fetchall()
    else:
        rows = db.execute(base + " ORDER BY u.id DESC LIMIT 200").fetchall()
    return render_template("admin/users.html", users=[dict(r) for r in rows], q=q, can=can)


@admin_bp.route("/users/<int:target_id>/ban", methods=["POST"])
@admin_required(permission="ban.user")
def users_ban(target_id):
    verify_csrf()
    actor = session["user_id"]
    back = redirect(url_for("admin_bp.users_list"))
    if target_id == actor or get_admin_profile(target_id):
        flash("You cannot ban yourself or another admin.", "error")
        return back
    if not _target_exists(target_id):
        flash("User not found.", "error")
        return back
    ban_type = request.form.get("ban_type", "temp")
    reason = request.form.get("reason", "").strip()[:300]
    if not reason:
        flash("A reason is required.", "error")
        return back
    db = _db()
    try:
        db.execute("BEGIN IMMEDIATE")
        if ban_type == "permanent":
            db.execute("UPDATE users SET is_banned=1, suspended_until=NULL WHERE id=?", (target_id,))
            db.execute("INSERT INTO admin_bans (user_id, ban_type, reason, issued_by) VALUES (?,?,?,?)",
                       (target_id, "permanent", reason, actor))
        else:
            hours = request.form.get("duration_hours", type=int)
            if not hours or not (1 <= hours <= 24 * 365):
                db.rollback()
                flash("Enter a ban duration between 1 and 8760 hours.", "error")
                return back
            until = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
            db.execute("UPDATE users SET suspended_until=? WHERE id=?", (until, target_id))
            db.execute("INSERT INTO admin_bans (user_id, ban_type, reason, issued_by, expires_at) VALUES (?,?,?,?,?)",
                       (target_id, "temp", reason, actor, until))
        db.commit()
        log_action(actor, f"user.ban.{ban_type}", "user", target_id, reason)
        flash("User banned.", "success")
    except sqlite3.Error:
        db.rollback()
        log.exception("ban failed")
        flash("Could not ban user.", "error")
    return back


@admin_bp.route("/users/<int:target_id>/unban", methods=["POST"])
@admin_required(permission="ban.user")
def users_unban(target_id):
    verify_csrf()
    actor = session["user_id"]
    db = _db()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE users SET is_banned=0, suspended_until=NULL WHERE id=?", (target_id,))
        db.execute("UPDATE admin_bans SET revoked_by=?, revoked_at=CURRENT_TIMESTAMP "
                   "WHERE user_id=? AND revoked_at IS NULL", (actor, target_id))
        db.commit()
        log_action(actor, "user.unban", "user", target_id, request.form.get("reason", "")[:300])
        flash("User unbanned.", "success")
    except sqlite3.Error:
        db.rollback()
        flash("Could not unban.", "error")
    return redirect(url_for("admin_bp.users_list"))


@admin_bp.route("/users/<int:target_id>/warn", methods=["POST"])
@admin_required(permission="warn.user")
def users_warn(target_id):
    verify_csrf()
    actor = session["user_id"]
    reason = request.form.get("reason", "").strip()[:500]
    back = redirect(url_for("admin_bp.users_list"))
    if not reason or not _target_exists(target_id):
        flash("A reason and a valid user are required.", "error")
        return back
    db = _db()
    try:
        db.execute("INSERT INTO admin_warnings (user_id, reason, issued_by) VALUES (?,?,?)", (target_id, reason, actor))
        db.execute("INSERT INTO notifications (user_id, title, content) VALUES (?,?,?)",
                   (target_id, "⚠️ Warning from the SkillSwap team", reason))
        db.commit()
        log_action(actor, "user.warn", "user", target_id, reason)
        flash("Warning issued.", "success")
    except sqlite3.Error:
        db.rollback()
        flash("Could not issue warning.", "error")
    return back


MAX_POINT_GRANT = 10_000


@admin_bp.route("/users/<int:target_id>/points", methods=["POST"])
@admin_required(permission="grant.points")
def users_grant_points(target_id):
    verify_csrf()
    actor = session["user_id"]
    amount = request.form.get("amount", type=int)
    reason = request.form.get("reason", "").strip()[:300]
    back = redirect(url_for("admin_bp.users_list"))
    if target_id == actor:
        flash("You cannot change your own points.", "error")
        return back
    if not amount or abs(amount) > MAX_POINT_GRANT or not reason:
        flash(f"Enter a non-zero amount (max {MAX_POINT_GRANT}) and a reason.", "error")
        return back
    if not _target_exists(target_id):
        flash("User not found.", "error")
        return back
    db = _db()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE users SET points = MAX(0, points + ?) WHERE id=?", (amount, target_id))
        db.execute("INSERT INTO point_grants (user_id, amount, reason, granted_by) VALUES (?,?,?,?)",
                   (target_id, amount, reason, actor))
        db.commit()
        log_action(actor, "user.points.grant", "user", target_id, reason, {"amount": amount})
        flash(f"{amount} points applied.", "success")
    except sqlite3.Error:
        db.rollback()
        flash("Could not grant points.", "error")
    return back


# =============================================================== reviews
@admin_bp.route("/reviews")
@admin_required(permission="review.content")
def reviews_list():
    rows = _db().execute("""
        SELECT cr.*, u.full_name AS submitter_name,
               CASE cr.content_type
                    WHEN 'skill' THEN (SELECT skill_name FROM skills_offered WHERE id = cr.content_id)
                    ELSE (SELECT substr(content, 1, 140) FROM community_posts WHERE id = cr.content_id)
               END AS preview
        FROM content_reviews cr JOIN users u ON u.id = cr.submitted_by
        WHERE cr.status = 'pending' ORDER BY cr.id
    """).fetchall()
    return render_template("admin/reviews.html", reviews=[dict(r) for r in rows])


@admin_bp.route("/reviews/<int:review_id>/<string:decision>", methods=["POST"])
@admin_required(min_level=2, permission="review.content")
def reviews_decide(review_id, decision):
    verify_csrf()
    if decision not in ("approve", "reject"):
        abort(400)
    actor = session["user_id"]
    db = _db()
    row = db.execute("SELECT * FROM content_reviews WHERE id=? AND status='pending'", (review_id,)).fetchone()
    if not row:
        return redirect(url_for("admin_bp.reviews_list"))
    try:
        db.execute("BEGIN IMMEDIATE")
        if decision == "approve":
            if row["content_type"] == "skill":
                db.execute("UPDATE skills_offered SET published=1 WHERE id=?", (row["content_id"],))
            else:
                db.execute("UPDATE community_posts SET post_type='general' WHERE id=?", (row["content_id"],))
        db.execute("UPDATE content_reviews SET status=?, reviewed_by=?, reviewed_at=CURRENT_TIMESTAMP WHERE id=?",
                   ("approved" if decision == "approve" else "rejected", actor, review_id))
        db.commit()
        log_action(actor, f"review.{decision}", row["content_type"], row["content_id"])
        flash("Review decision saved.", "success")
    except sqlite3.Error:
        db.rollback()
        flash("Could not save decision.", "error")
    return redirect(url_for("admin_bp.reviews_list"))


# ================================================================= audit
@admin_bp.route("/audit")
@admin_required(permission="view.audit")
def audit_list():
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 50
    rows = _db().execute(
        "SELECT al.*, u.full_name AS actor_name FROM audit_logs al "
        "LEFT JOIN users u ON u.id = al.actor_id ORDER BY al.id DESC LIMIT ? OFFSET ?",
        (per_page + 1, (page - 1) * per_page),
    ).fetchall()
    return render_template("admin/audit.html", logs=[dict(r) for r in rows[:per_page]],
                           page=page, has_more=len(rows) > per_page)


# ======================================================== level switching
@admin_bp.route("/switch-level/<int:new_level>", methods=["GET", "POST"])
def switch_level(new_level):
    """Super admins may drop to level 2/3 for testing and return with the master key."""
    actor = session.get("user_id")
    if not actor:
        return redirect(url_for("login"))
    if not is_super_admin(actor) or not master_key_valid():
        abort(403)
    if new_level not in (1, 2, 3):
        abort(404)
    db = _db()

    if new_level == 1:
        if request.method == "GET":
            return render_template("admin/key_prompt.html", title="Security Check",
                                   text="Enter the master key to switch back to Super Admin.",
                                   field="return_key", button="Verify & Return", form=True)
        verify_csrf()
        if rate_limited(f"adminreturn:{actor}", 5, 600) or not check_master_key(request.form.get("return_key", "")):
            flash("Invalid master key.", "error")
            return redirect(url_for("admin_bp.switch_level", new_level=1))
        db.execute("UPDATE admin_profiles SET level=1 WHERE user_id=?", (actor,))
        db.commit()
        log_action(actor, "admin.level.restore")
        flash("Welcome back, Super Admin!", "success")
        return redirect(url_for("admin_bp.dashboard"))

    if request.method == "POST":
        verify_csrf()
        db.execute("UPDATE admin_profiles SET level=? WHERE user_id=?", (new_level, actor))
        db.commit()
        log_action(actor, "admin.level.drop", meta={"level": new_level})
        flash(f"You are now acting as Level {new_level}. Use 'Return to Level 1' to go back.", "success")
    return redirect(url_for("admin_bp.dashboard"))


# ====================================================== content moderation
@admin_bp.route("/content")
@admin_required(min_level=2)
def content_management():
    db = _db()
    posts = db.execute("""
        SELECT p.id, p.content, p.post_type, u.full_name AS author_name
        FROM community_posts p JOIN users u ON u.id = p.user_id
        ORDER BY p.id DESC LIMIT 200""").fetchall()
    skills = db.execute("""
        SELECT s.id, s.skill_name, s.published, u.full_name AS teacher_name
        FROM skills_offered s JOIN users u ON u.id = s.user_id
        ORDER BY s.id DESC LIMIT 200""").fetchall()
    return render_template("admin/content.html", posts=[dict(p) for p in posts], skills=[dict(s) for s in skills])


def _moderate(kind, item_id, suspend):
    verify_csrf()
    db = _db()
    if kind == "post":
        db.execute("UPDATE community_posts SET post_type = ? WHERE id = ?",
                   ("suspended" if suspend else "general", item_id))
    else:
        db.execute("UPDATE skills_offered SET published = ? WHERE id = ?", (0 if suspend else 1, item_id))
    db.commit()
    log_action(session["user_id"], "content.suspend" if suspend else "content.restore", kind, item_id)
    flash(f"{kind.capitalize()} {'suspended and hidden from users' if suspend else 'restored'}.", "success")
    return redirect(url_for("admin_bp.content_management"))


@admin_bp.route("/content/post/<int:post_id>/suspend", methods=["POST"])
@admin_required(min_level=2)
def suspend_post(post_id):
    return _moderate("post", post_id, True)


@admin_bp.route("/content/post/<int:post_id>/restore", methods=["POST"])
@admin_required(min_level=2)
def restore_post(post_id):
    return _moderate("post", post_id, False)


@admin_bp.route("/content/skill/<int:skill_id>/suspend", methods=["POST"])
@admin_required(min_level=2)
def suspend_skill(skill_id):
    return _moderate("skill", skill_id, True)


@admin_bp.route("/content/skill/<int:skill_id>/restore", methods=["POST"])
@admin_required(min_level=2)
def restore_skill(skill_id):
    return _moderate("skill", skill_id, False)


# =========================================================== classrooms
@admin_bp.route("/classrooms")
@admin_required(min_level=2)
def classrooms_list():
    skills = _db().execute("""
        SELECT s.id, s.skill_name, u.full_name AS teacher_name, COUNT(e.id) AS students
        FROM skills_offered s
        JOIN users u ON u.id = s.user_id
        JOIN skill_enrollments e ON e.skill_id = s.id
        GROUP BY s.id ORDER BY s.id DESC""").fetchall()
    return render_template("admin/classrooms.html", skills=[dict(s) for s in skills])


@admin_bp.route("/classrooms/<int:skill_id>")
@admin_required(min_level=2)
def classroom_view(skill_id):
    """Read-only view of the PUBLIC group chat. Private teacher<->student chats are never exposed."""
    db = _db()
    skill = db.execute("SELECT id, skill_name FROM skills_offered WHERE id=?", (skill_id,)).fetchone()
    if not skill:
        abort(404)
    msgs = db.execute("""
        SELECT m.id, m.content, m.created_at, u.full_name AS sender_name
        FROM classroom_messages m JOIN users u ON u.id = m.sender_id
        WHERE m.skill_id = ? AND m.chat_type = 'group' ORDER BY m.id DESC LIMIT 200""", (skill_id,)).fetchall()
    log_action(session["user_id"], "classroom.view", "skill", skill_id)
    return render_template("admin/classroom_view.html", skill=dict(skill), messages=[dict(m) for m in msgs])


# ============================================================== reports
@admin_bp.route("/reports")
@admin_required(min_level=2)
def reports_list():
    reports = _db().execute("""
        SELECT r.*, u.full_name, u.email FROM user_reports r
        JOIN users u ON u.id = r.user_id ORDER BY r.status = 'pending' DESC, r.created_at DESC LIMIT 300""").fetchall()
    return render_template("admin/reports.html", reports=[dict(r) for r in reports])


MAX_REPORT_BONUS = 1000


@admin_bp.route("/reports/<int:report_id>/resolve", methods=["POST"])
@admin_required(min_level=2)
def resolve_report(report_id):
    verify_csrf()
    db = _db()
    reply = request.form.get("admin_reply", "").strip()[:1000]
    bonus = request.form.get("bonus_points", type=int) or 0
    reward_message = request.form.get("reward_message", "").strip()[:300]
    if not (0 <= bonus <= MAX_REPORT_BONUS):
        flash(f"Bonus points must be between 0 and {MAX_REPORT_BONUS}.", "error")
        return redirect(url_for("admin_bp.reports_list"))
    try:
        db.execute("BEGIN IMMEDIATE")
        report = db.execute("SELECT user_id, points_awarded FROM user_reports WHERE id=? AND status='pending'",
                            (report_id,)).fetchone()
        if not report:                       # already resolved -> never pay twice
            db.rollback()
            flash("This report was already resolved.", "info")
            return redirect(url_for("admin_bp.reports_list"))
        db.execute("UPDATE user_reports SET status='resolved', admin_reply=?, points_awarded=points_awarded+?, "
                   "reward_message=? WHERE id=?", (reply, bonus, reward_message, report_id))
        if bonus > 0:
            db.execute("UPDATE users SET points = points + ? WHERE id = ?", (bonus, report["user_id"]))
            db.execute("INSERT INTO notifications (user_id, title, content) VALUES (?, ?, ?)",
                       (report["user_id"], "🎁 Reward from the SkillSwap team",
                        reward_message or f"Your report was helpful! You earned {bonus} bonus points."))
        elif reply:
            db.execute("INSERT INTO notifications (user_id, title, content) VALUES (?, ?, ?)",
                       (report["user_id"], "📬 Reply to your report", reply))
        db.commit()
        log_action(session["user_id"], "report.resolve", "report", report_id, f"Awarded {bonus} points")
        flash(f"Report resolved ({bonus} bonus points).", "success")
    except sqlite3.Error:
        db.rollback()
        flash("An error occurred while resolving the report.", "error")
    return redirect(url_for("admin_bp.reports_list"))


# ============================================================== exports
@admin_bp.route("/download-activity-log")
@admin_required(min_level=1)
def download_activity_log():
    rows = _db().execute("""
        SELECT pal.created_at, u.full_name, u.email, pal.action_type, pal.details, pal.ip_address
        FROM platform_activity_log pal LEFT JOIN users u ON u.id = pal.user_id
        ORDER BY pal.id DESC LIMIT 5000""").fetchall()
    si = StringIO()
    cw = csv.writer(si)
    cw.writerow(["Date & Time (UTC)", "User Name", "Email", "Action Type", "Details", "IP Address"])
    for r in rows:
        cw.writerow([csv_safe(r["created_at"]), csv_safe(r["full_name"] or "Unknown"), csv_safe(r["email"] or "Unknown"),
                     csv_safe(r["action_type"]), csv_safe(r["details"]), csv_safe(r["ip_address"])])
    log_action(session["user_id"], "export.activity_log")
    return Response(si.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=platform_activity_log.csv"})
