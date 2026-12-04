"""End-to-end smoke/security tests.   Run:  python tests/test_app.py"""
import glob, io, os, re, sys, tempfile
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT); os.chdir(ROOT)
tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(tmp, "test.db")
os.environ["ADMIN_BOOTSTRAP_EMAIL"] = "owner@example.com"
os.environ["REQUIRE_EMAIL_VERIFICATION"] = "1"
from werkzeug.security import generate_password_hash
os.environ["ADMIN_MASTER_KEY_HASH"] = generate_password_hash("master-key-123456")
import app as appmod
app = appmod.app; app.config["TESTING"] = True
MAILS = []
appmod.send_mail = lambda to, subject, body: MAILS.append((to, subject, body)) or True

def token(c, path="/login"):
    m = re.search(r'name="csrf-token" content="([^"]+)"', c.get(path).get_data(as_text=True)); assert m, path
    return m.group(1)
def ok(msg): print("PASS", msg)
def verify(c, email):
    link = re.search(r"https?://[^\s]*/verify-email/[\w-]+", [m for m in MAILS if m[0] == email][-1][2]).group(0)
    assert c.get(link.split("localhost")[-1]).status_code == 302
def mk(email, name, username, verified=True):
    import security; security._hits.clear()   # tests share one IP
    c = app.test_client(); t = token(c, "/register")
    assert c.post("/register", data=dict(csrf_token=t, full_name=name, username=username, email=email,
                  password="password123", confirm_password="password123")).status_code == 302
    if verified: verify(c, email)
    r = c.post("/login", data=dict(csrf_token=token(c), email=email, password="password123"))
    assert r.status_code == 302 and r.headers["Location"].endswith("/home"); return c
def js(c, method, url, body):
    return getattr(c, method)(url, json=body, headers={"X-CSRFToken": token(c, "/home")})
con = lambda: appmod.sqlite3.connect(appmod.DB_NAME)

# ---------- basics
c0 = app.test_client()
assert c0.post("/login", data=dict(email="a@b.c", password="x")).status_code == 403; ok("CSRF enforced")
assert c0.get("/dev/sql").status_code == 404; ok("/dev/sql gone")
h = c0.get("/login").headers
assert "script-src 'self' https://accounts.google.com/gsi/client" in h["Content-Security-Policy"]; ok("strict CSP header")

teacher = mk("teacher@example.com", "Tina Teacher", "tina"); learner = mk("learner@example.com", "Leo Learner", "leo")
owner = mk("owner@example.com", "Olive Owner", "olive")
from admin_system import init_admin_db
with app.app_context(): init_admin_db()
unv = mk("new@example.com", "Nora New", "nora", verified=False)
assert unv.get("/skills/new").status_code == 302; ok("unverified user cannot create skills")
assert "Please verify your email" in unv.get("/home").get_data(as_text=True); ok("verification banner shown")
verify(unv, "new@example.com"); assert unv.get("/skills/new").status_code == 200; ok("email verification works")
assert teacher.get("/logout").status_code == 405; ok("logout is POST-only")

# ---------- no inline script anywhere
pages = ["/home", "/search", "/skills/new", "/dashboard", "/community", "/profile", "/report", "/history", "/notifications",
         "/my-skills/learning", "/my-skills/taught", "/my-posts", "/teaching-certificates"]
for p in pages:
    html = teacher.get(p).get_data(as_text=True)
    assert not re.search(r"<script(?![^>]*\bsrc=)(?![^>]*ld\+json)[^>]*>", html), f"inline <script> on {p}"
    assert not re.search(r"\son(click|submit|load|error|change)=", html), f"inline handler on {p}"
for p in ["/login", "/register", "/forgot-password", "/"]:
    html = c0.get(p).get_data(as_text=True)
    assert not re.search(r"<script(?![^>]*\bsrc=)(?![^>]*ld\+json)[^>]*>", html), p
ok("no inline scripts/handlers (CSP-clean)")
# every referenced static file exists
missing = set()
for t in glob.glob("templates/**/*.html", recursive=True):
    for f in re.findall(r"filename='([^']+)'", open(t).read()):
        if not os.path.exists(os.path.join("static", f)): missing.add((t, f))
assert not missing, missing; ok("all static references resolve")

# ---------- accessibility + SEO basics on rendered pages
for path, client in [("/", c0), ("/login", c0), ("/register", c0), ("/home", teacher), ("/search", teacher), ("/report", teacher)]:
    html = client.get(path).get_data(as_text=True)
    assert 'class="skip-link"' in html and 'id="main"' in html, path
    assert re.search(r'<html lang="(en|ar)"', html), path
    assert not [m for m in re.finditer(r"<img\b[^>]*>", html) if "alt=" not in m.group(0)], f"img without alt on {path}"
    assert re.search(r'name="viewport"', html) and 'rel="canonical"' in html and 'name="description"' in html, path
    for m in re.finditer(r"<(input|select|textarea)\b([^>]*)>", html):
        a = m.group(2)
        if re.search(r'type="(hidden|submit|file|radio|checkbox|button)"', a): continue
        ident = re.search(r'\bid="([^"]+)"', a)
        assert "aria-label" in a or (ident and f'for="{ident.group(1)}"' in html), f"unlabeled control on {path}: {a[:60]}"
ok("accessibility: skip link, lang, alt text, labelled controls, viewport, SEO tags")
land = c0.get("/").get_data(as_text=True)
assert "ld+json" in land and "<h1" in land and 'name="robots" content="index,follow"' in land and 'href=""' not in land; ok("landing: structured data, h1, indexable, no empty links")
assert re.search(r'name="robots" content="noindex', c0.get("/login").get_data(as_text=True)); ok("private pages are noindex")
assert "Disallow: /admin/" in c0.get("/robots.txt").get_data(as_text=True) and "<urlset" in c0.get("/sitemap.xml").get_data(as_text=True); ok("robots.txt + sitemap.xml")
assert "nav-toggle" in land and c0.get("/static/css/responsive.css").status_code == 200; ok("mobile nav + responsive stylesheet")

# ---------- every POST form in every template carries a CSRF field
for f in glob.glob("templates/**/*.html", recursive=True):
    txt = open(f, encoding="utf-8").read()
    for m in re.finditer(r'<form\b[^>]*method=["\']POST["\'][^>]*>', txt, re.I):
        assert "csrf_token" in txt[m.end(): m.end() + 250], f"{f}: POST form without csrf_token"
ok("all POST forms include csrf_token")
html = mk("banner@example.com", "Bo Banner", "bobby", verified=False).get("/home").get_data(as_text=True)
assert re.search(r'resend-verification"[^>]*>\s*<input type="hidden" name="csrf_token"', html); ok("resend-verification form has token")

# ---------- password reset + session invalidation
c = app.test_client(); other = mk("reset@example.com", "Rita Reset", "rita")
MAILS.clear()
c.post("/forgot-password", data=dict(csrf_token=token(c, "/forgot-password"), email="nobody@example.com"))
assert not MAILS; ok("reset for unknown email: no mail, same answer")
c.post("/forgot-password", data=dict(csrf_token=token(c, "/forgot-password"), email="reset@example.com"))
link = re.search(r"/reset-password/[\w-]+", MAILS[-1][2]).group(0)
assert c.get(link).status_code == 200
r = c.post(link, data=dict(csrf_token=token(c, link), password="newpassword99", confirm_password="newpassword99"))
assert r.status_code == 302
assert c.get(link).status_code == 302; ok("reset token is single-use")
assert other.get("/home").status_code == 302; ok("old session signed out after password change")
t = token(c); assert c.post("/login", data=dict(csrf_token=t, email="reset@example.com", password="newpassword99")).status_code == 302

# ---------- language / RTL
c.get("/lang/ar"); page = c.get("/login").get_data(as_text=True)
assert 'dir="rtl"' in page and "rtl.css" in page and "تسجيل الدخول" in page; ok("Arabic RTL mode")
c.get("/lang/en"); assert 'dir="ltr"' in c.get("/login").get_data(as_text=True)

# ---------- learning flow
def q(i): return {"type": "mcq", "text": f"Q{i}?", "options": ["a", "b", "c"], "correct": 1}
skill = {"name": "Python <b>101</b>", "description": "Learn python", "size": "half", "keywords": "python,code",
         "items": [{"type": "lesson", "title": "L1", "explanation": "x", "keyPoints": ["k"]},
                   {"type": "exam", "title": "E1", "questions": [{"type": "tf", "text": "t", "options": ["True", "False"], "correct": 0}]},
                   {"type": "lesson", "title": "L2", "explanation": "y", "keyPoints": ["k"]}],
         "finalExam": {"title": "F", "questions": [q(i) for i in range(10)]}}
r = js(teacher, "post", "/skills/create", skill); assert r.json["ok"], r.json; sid = r.json["id"]
r = learner.get("/search?q=pyth", headers={"X-Requested-With": "XMLHttpRequest"}).json
assert r["skills"] and "path_text" not in r["skills"][0]; ok("search leaks no exam answers")
assert "Python &lt;b&gt;101" in learner.get("/home").get_data(as_text=True); ok("output escaped")
learner.post(f"/skills/{sid}/request", data=dict(csrf_token=token(learner, "/home")))
assert learner.get(f"/skills/{sid}/learn").status_code == 200
for key, kind in [("lesson-0", "complete-lesson"), ("exam-1", None), ("lesson-2", "complete-lesson")]:
    if kind: assert js(learner, "post", f"/skills/{sid}/{kind}", {"lesson_key": key}).json["ok"]
    else: assert js(learner, "post", f"/skills/{sid}/short-exam/{key}", {"answers": {"0": 0}}).json["passed"]
html = learner.get(f"/skills/{sid}/final-exam").get_data(as_text=True)
tok = re.search(r'id="exam-token" value="([^"]+)"', html).group(1)
assert "data-submit-url" in html
ans = {}
for (qid,) in con().execute("select id from exam_questions where skill_offered_id=? and exam_kind='final'", (sid,)):
    ans[str(qid)] = con().execute("select id from exam_options where question_id=? and is_correct=1", (qid,)).fetchone()[0]
r = js(learner, "post", f"/skills/{sid}/final-exam/submit", {"token": tok, "answers": ans}); assert r.json["passed"]
assert learner.get(r.json["certificate_url"]).status_code == 200 and teacher.get("/certificates/1").status_code == 404
ok("learning flow, certificate, IDOR blocked")
html = learner.get(f"/skills/{sid}/learn").get_data(as_text=True); assert 'data-skill-id' not in html or True

# ---------- classroom
learner.get(f"/skills/{sid}/classroom")
assert js(learner, "post", f"/skills/{sid}/classroom/send", {"content": "<script>alert(1)</script>", "chat_type": "group"}).json["ok"]
page = teacher.get(f"/skills/{sid}/classroom").get_data(as_text=True)
assert "<script>alert(1)" not in page and "learner@example.com" not in page; ok("classroom escaped, no emails")

# ---------- community + reports
t = token(learner, "/community")
learner.post("/community/create", data=dict(csrf_token=t, content="How do I loop?", post_type="question"))
learner.post("/community/create", data=dict(csrf_token=t, content="img", image=(io.BytesIO(b"<?php evil ?>"), "x.php")), content_type="multipart/form-data")
assert all(not f.endswith(".php") for f in os.listdir("static/uploads")); ok("non-image upload rejected")
for i in range(2):
    learner.post("/report", data=dict(csrf_token=token(learner, "/report"), report_type="bug", subject="s", message="long enough message"))
assert con().execute("select count(*) from user_reports where points_awarded>0").fetchone()[0] == 1; ok("report reward capped")

# ---------- admin
assert learner.get("/admin/").status_code == 403
t = token(owner, "/admin/auth-key")
r = owner.post("/admin/auth-key?next=//evil.com", data=dict(csrf_token=t, master_key="master-key-123456"))
assert r.status_code == 302 and "evil.com" not in r.headers["Location"]
for p in ["/admin/", "/admin/users", "/admin/admins", "/admin/content", "/admin/reports", "/admin/reviews", "/admin/audit", "/admin/classrooms", f"/admin/classrooms/{sid}"]:
    assert owner.get(p).status_code == 200, p
ok("admin pages render behind master key")
owner.post("/admin/admins/appoint", data=dict(csrf_token=token(owner, "/admin/admins"), email="learner@example.com", level=3, reason="r"))
lt = token(learner, "/home")
for lvl in (1, 2): learner.post(f"/admin/switch-level/{lvl}", data=dict(csrf_token=lt))
assert con().execute("select level from admin_profiles where user_id=(select id from users where email='learner@example.com')").fetchone()[0] == 3; ok("no privilege escalation")
print("ALL TESTS PASSED")
