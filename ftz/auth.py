"""Accounts, sessions, password reset. Passwords are PBKDF2-hashed; tokens are stored only as SHA-256 hashes."""
import base64
import hashlib
import hmac
import os
import re
import secrets
import smtplib
import sys
import threading
import time
from datetime import datetime, timedelta
from email.message import EmailMessage

from . import mfa
from .db import audit, now, one, rows
from .service import ApiError, need

ROLES = ("admin", "compliance", "warehouse", "accounts", "user", "auditor")   # user groups inside a client (see access.py); auditor = read-only
PLATFORM_ROLE = "platform_admin"          # the vendor's staff: manage clients and plans, no access to any client's business data
SESSION_HOURS = 12
RESET_MINUTES = 30
COMMON = {"password", "password1", "password123", "1234567890", "12345678910", "qwertyuiop", "letmein123",
          "welcome123", "admin12345", "changeme123", "iloveyou123"}
DEMO_USER = "demo-admin"
DEMO_DEFAULT_PASSWORD = "Demo-FTZ-2026!"


def _b64(b):
    return base64.b64encode(b).decode()


def _iterations():
    return int(os.environ.get("FTZ_PBKDF2_ITER", "600000"))


def hash_password(pw):
    salt, it = os.urandom(16), _iterations()
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, it)
    return f"pbkdf2${it}${_b64(salt)}${_b64(dk)}"


def verify_password(pw, stored):
    try:
        _, it, salt, dk = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), int(it))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except Exception:
        return False


_DUMMY = None


def _burn_time(pw):
    """Verify against a dummy hash so unknown usernames take as long as wrong passwords."""
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password("dummy-password-for-timing")
    verify_password(pw, _DUMMY)


def policy_errors(pw, username="", email=""):
    errs = []
    if len(pw or "") < 10:
        errs.append("password must be at least 10 characters")
    low = (pw or "").lower()
    if low in COMMON or len(set(low)) < 4:
        errs.append("password is too easy to guess")
    if username and username.lower() in low:
        errs.append("password must not contain the user name")
    if email and email.split("@")[0].lower() in low and len(email.split("@")[0]) > 2:
        errs.append("password must not contain your email name")
    return errs


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _iso(dt):
    return dt.isoformat(timespec="seconds")


class Limiter:
    """In-memory sliding-window counter (fine for the single-instance deployment)."""
    def __init__(self):
        self.h, self.lock = {}, threading.Lock()

    def count(self, key, window):
        t = time.time()
        with self.lock:
            q = [x for x in self.h.get(key, []) if t - x < window]
            self.h[key] = q
            return len(q)

    def add(self, key):
        with self.lock:
            self.h.setdefault(key, []).append(time.time())

    def clear(self, key):
        with self.lock:
            self.h.pop(key, None)


LIMITS = Limiter()


def valid_email(e):
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", e or "")) and len(e) <= 200


# ---------------------------------------------------------------- users
def _in_org(org_id):
    return ("org_id IS NULL", ()) if org_id is None else ("org_id=?", (org_id,))


def create_user(con, username, password, email=None, role="user", is_demo=0, check_policy=True, org_id=None):
    username = (username or "").strip()
    need(re.match(r"^[A-Za-z0-9._-]{3,40}$", username), "user name must be 3-40 letters, numbers, . _ or -")
    need(role in ROLES or (role == PLATFORM_ROLE and org_id is None), "role must be one of: " + ", ".join(ROLES))
    email = (email or "").strip() or None
    need(email is None or valid_email(email), "email address looks invalid")
    if check_policy:
        errs = policy_errors(password, username, email or "")
        if errs:
            raise ApiError(errs)
    where, wargs = _in_org(org_id)
    need(not one(con, f"SELECT id FROM users WHERE username=? AND {where}", (username, *wargs)), "that user name is taken")
    if email:
        need(not one(con, "SELECT id FROM users WHERE email=?", (email,)), "that email is already used by another account")
    cur = con.execute("INSERT INTO users(org_id,username,email,password_hash,role,is_demo,active,created_at) VALUES(?,?,?,?,?,?,1,?)",
                      (org_id, username, email, hash_password(password), role, int(is_demo), now()))
    return cur.lastrowid


def public_user(u):
    return {"id": u["id"], "org_id": u.get("org_id"), "username": u["username"], "email": u["email"], "role": u["role"],
            "is_demo": bool(u["is_demo"]), "active": bool(u["active"]), "last_login": u.get("last_login"),
            "mfa": bool(u.get("mfa_enabled"))}


ANY = object()


def list_users(con, org_id=ANY):
    if org_id is ANY:
        return [public_user(u) for u in rows(con, "SELECT * FROM users ORDER BY username")]
    where, wargs = _in_org(org_id)
    return [public_user(u) for u in rows(con, f"SELECT * FROM users WHERE {where} ORDER BY username", wargs)]


def login_scope(con, identifier, org_code):
    """Which accounts a sign-in may match. A company code picks the client; an email address needs none; while the platform has a single
    client the code is optional (so installations that predate multi-tenancy keep signing in as before)."""
    ident, code = (identifier or "").strip(), (org_code or "").strip().lower()
    if "@" in ident and not code:
        return ("email",)
    if code == "platform":
        return ("platform",)
    if code:
        org = one(con, "SELECT id FROM orgs WHERE slug=?", (code,))
        return ("org", org["id"]) if org else ("none",)
    if demo_enabled() and ident.lower() == DEMO_USER:
        org = one(con, "SELECT id FROM orgs WHERE slug='demo'")
        return ("org", org["id"]) if org else ("none",)
    orgs = rows(con, "SELECT id FROM orgs WHERE slug<>'demo'")
    return ("org", orgs[0]["id"]) if len(orgs) == 1 else ("ambiguous",)


def _find_login(con, username, scope):
    name = (username or "").strip()
    if scope is None:                                   # the original single-database layout
        return one(con, "SELECT * FROM users WHERE username=?", (name,))
    if scope[0] == "email":
        return one(con, "SELECT * FROM users WHERE email=?", (name,))
    if scope[0] == "platform":
        return one(con, "SELECT * FROM users WHERE username=? AND org_id IS NULL", (name,))
    if scope[0] == "org":
        return one(con, "SELECT * FROM users WHERE username=? AND org_id=?", (name, scope[1]))
    return None


def authenticate(con, username, password, scope=None):
    u = _find_login(con, username, scope)
    if not u:
        _burn_time(password or "")
        return None
    if not verify_password(password or "", u["password_hash"]) or not u["active"]:
        return None
    return u


def new_session(con, user_id):
    con.execute("DELETE FROM sessions WHERE expires_at < ?", (now(),))
    token = secrets.token_urlsafe(32)
    con.execute("INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
                (_digest(token), user_id, now(), _iso(datetime.now() + timedelta(hours=SESSION_HOURS))))
    con.execute("UPDATE users SET last_login=? WHERE id=?", (now(), user_id))
    return token


def session_user(con, token):
    if not token:
        return None
    return one(con, """SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id
                       WHERE s.token_hash=? AND s.expires_at>? AND u.active=1""", (_digest(token), now()))


def end_session(con, token):
    con.execute("DELETE FROM sessions WHERE token_hash=?", (_digest(token or ""),))


def end_user_sessions(con, user_id):
    con.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))


def set_password(con, user, new_password, actor):
    errs = policy_errors(new_password, user["username"], user.get("email") or "")
    if errs:
        raise ApiError(errs)
    con.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new_password), user["id"]))
    end_user_sessions(con, user["id"])
    audit(con, actor, "password_change", "user", user["id"], {"username": user["username"]}, org_id=user.get("org_id"))


def change_own_password(con, user, current, new):
    need(not user["is_demo"], "the demo account's password cannot be changed", 403)
    need(verify_password(current or "", user["password_hash"]), "current password is incorrect")
    set_password(con, user, new, user["username"])


def update_own_email(con, user, current, email):
    need(not user["is_demo"], "the demo account cannot be edited", 403)
    need(verify_password(current or "", user["password_hash"]), "current password is incorrect")
    email = (email or "").strip() or None
    need(email is None or valid_email(email), "email address looks invalid")
    need(not email or not one(con, "SELECT id FROM users WHERE email=? AND id<>?", (email, user["id"])), "that email is already used by another account")
    con.execute("UPDATE users SET email=? WHERE id=?", (email, user["id"]))
    audit(con, user["username"], "email_change", "user", user["id"], org_id=user.get("org_id"))


def _target(con, actor, uid):
    """The user an administrator acts on. Administrators only ever reach users of their own client (platform staff reach any)."""
    u = one(con, "SELECT * FROM users WHERE id=?", (uid,))
    need(u, "user not found", 404)
    need(actor.get("role") == PLATFORM_ROLE or u.get("org_id") == actor.get("org_id"), "user not found", 404)
    return u


def admin_set_active(con, actor, uid, active):
    u = _target(con, actor, uid)
    need(not u["is_demo"], "the demo account is managed by server settings", 403)
    if not active:
        need(u["id"] != actor["id"], "you cannot disable your own account")
        where, wargs = _in_org(u.get("org_id"))
        others = one(con, f"SELECT COUNT(*) n FROM users WHERE role='admin' AND active=1 AND is_demo=0 AND id<>? AND {where}", (uid, *wargs))["n"]
        need(u["role"] != "admin" or others > 0, "at least one active admin must remain")
    con.execute("UPDATE users SET active=? WHERE id=?", (1 if active else 0, uid))
    if not active:
        end_user_sessions(con, uid)
    audit(con, actor["username"], "enable" if active else "disable", "user", uid, {"username": u["username"]}, org_id=u.get("org_id"))


def admin_set_role(con, actor, uid, role):
    """Move a person to another user group. The last administrator of a client cannot be demoted."""
    u = _target(con, actor, uid)
    need(role in ROLES, "role must be one of: " + ", ".join(ROLES))
    need(not u["is_demo"], "the demo account is managed by server settings", 403)
    need(u["role"] != PLATFORM_ROLE, "platform accounts are managed separately", 403)
    if u["role"] == "admin" and role != "admin":
        where, wargs = _in_org(u.get("org_id"))
        others = one(con, f"SELECT COUNT(*) n FROM users WHERE role='admin' AND active=1 AND is_demo=0 AND id<>? AND {where}", (uid, *wargs))["n"]
        need(others > 0, "at least one active admin must remain")
    con.execute("UPDATE users SET role=? WHERE id=?", (role, uid))
    end_user_sessions(con, uid)                       # the new group applies from the next sign-in
    audit(con, actor["username"], "set_role", "user", uid, {"username": u["username"], "from": u["role"], "to": role}, org_id=u.get("org_id"))


def admin_set_password(con, actor, uid, password):
    u = _target(con, actor, uid)
    need(not u["is_demo"], "the demo account's password is managed by server settings", 403)
    set_password(con, u, password, actor["username"])


# ------------------------------------------------------------ password reset
def smtp_ready():
    return bool(os.environ.get("FTZ_SMTP_HOST") and os.environ.get("FTZ_BASE_URL"))


def _send_mail(to, subject, text, fallback=None):
    """Sends in the background. If sending fails, `fallback` (a line for the server log) is written instead."""
    def run():
        try:
            msg = EmailMessage()
            msg["From"] = os.environ.get("FTZ_SMTP_FROM") or os.environ.get("FTZ_SMTP_USER") or "no-reply@localhost"
            msg["To"], msg["Subject"] = to, subject
            msg.set_content(text)
            with smtplib.SMTP(os.environ["FTZ_SMTP_HOST"], int(os.environ.get("FTZ_SMTP_PORT", "587")), timeout=20) as s:
                s.starttls()
                if os.environ.get("FTZ_SMTP_USER"):
                    s.login(os.environ["FTZ_SMTP_USER"], os.environ.get("FTZ_SMTP_PASSWORD", ""))
                s.send_message(msg)
        except Exception as ex:
            sys.stderr.write(f"could not send reset email: {ex!r}\n")
            if fallback:
                sys.stderr.write(fallback)
    threading.Thread(target=run, daemon=True).start()


def start_reset(con, identifier, request_base, scope=None):
    """Always returns quietly, so callers cannot learn whether an account exists."""
    ident = (identifier or "").strip()
    if not ident:
        return
    if scope is None:
        u = one(con, "SELECT * FROM users WHERE (username=? OR email=?) AND active=1 AND is_demo=0", (ident, ident))
    else:
        u = _find_login(con, ident, scope)
        u = u if u and u["active"] and not u["is_demo"] else None
    if not u:
        return
    token = secrets.token_urlsafe(32)
    con.execute("UPDATE reset_tokens SET used=1 WHERE user_id=? AND used=0", (u["id"],))
    con.execute("INSERT INTO reset_tokens(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
                (_digest(token), u["id"], now(), _iso(datetime.now() + timedelta(minutes=RESET_MINUTES))))
    audit(con, u["username"], "reset_requested", "user", u["id"], org_id=u.get("org_id"))
    link = (os.environ.get("FTZ_BASE_URL") or request_base).rstrip("/") + "/reset?token=" + token
    # The log line is the owner's fallback when email is off, missing for this account, or fails to send.
    logged = f"PASSWORD RESET LINK for '{u['username']}' (valid {RESET_MINUTES} min): {link}\n"
    if smtp_ready() and u["email"]:
        _send_mail(u["email"], "Reset your Globlexus FTZ password",
                   f"Hello {u['username']},\n\nUse this link within {RESET_MINUTES} minutes to choose a new password:\n{link}\n\n"
                   "If you did not ask for this, ignore this email - your password has not changed.\n", fallback=logged)
    else:
        sys.stderr.write(logged)


def complete_reset(con, token, new_password):
    t = one(con, "SELECT * FROM reset_tokens WHERE token_hash=? AND used=0 AND expires_at>?", (_digest(token or ""), now()))
    need(t, "this reset link is invalid or has expired - request a new one")
    u = one(con, "SELECT * FROM users WHERE id=? AND active=1 AND is_demo=0", (t["user_id"],))
    need(u, "this reset link is invalid or has expired - request a new one")
    set_password(con, u, new_password, u["username"])
    con.execute("UPDATE reset_tokens SET used=1 WHERE user_id=?", (u["id"],))
    return u["username"]


# ------------------------------------------------------------------ seeding
def demo_enabled():
    return os.environ.get("FTZ_DEMO_MODE", "").lower() in ("1", "true", "yes", "on")


def demo_credentials():
    return {"username": DEMO_USER, "password": os.environ.get("FTZ_DEMO_PASSWORD") or DEMO_DEFAULT_PASSWORD} if demo_enabled() else None


def seed_users(con, org_id=None):
    """Create accounts from environment variables (only if missing) and manage the demo account. org_id: the client they belong to."""
    notes = []
    where, wargs = _in_org(org_id)
    env_users = {}
    for pair in filter(None, (os.environ.get("FTZ_USERS") or "").split(";")):
        name, _, pw = pair.partition(":")
        if name.strip() and pw:
            env_users[name.strip()] = (pw, None)
    if os.environ.get("FTZ_AUTH_USER") and os.environ.get("FTZ_AUTH_PASSWORD"):
        env_users[os.environ["FTZ_AUTH_USER"]] = (os.environ["FTZ_AUTH_PASSWORD"], os.environ.get("FTZ_AUTH_EMAIL"))
    first = True
    for name, (pw, email) in env_users.items():
        if not one(con, f"SELECT id FROM users WHERE username=? AND {where}", (name, *wargs)):
            try:
                create_user(con, name, pw, email, role="admin" if first else "user", check_policy=False, org_id=org_id)
                notes.append(f"created account '{name}' from environment settings")
            except ApiError as e:
                notes.append(f"could not create '{name}': {e}")
        first = False
    if org_id is None:                                  # the original single-database layout also kept the demo login here
        notes += seed_demo_user(con, None)
    if not one(con, f"SELECT id FROM users WHERE is_demo=0 AND active=1 AND {where}", wargs):
        pw = secrets.token_urlsafe(12)
        create_user(con, "admin", pw, None, role="admin", check_policy=False, org_id=org_id)
        notes.append(f"NO ACCOUNTS EXISTED - created user 'admin' with one-time password: {pw}  (change it under My Account)")
    con.commit()
    return notes


def seed_demo_user(con, org_id):
    """The shared demo login (demo mode only) lives in the demo client; with demo mode off it is switched off."""
    notes = []
    d = demo_credentials()
    where, wargs = _in_org(org_id)
    existing = one(con, f"SELECT * FROM users WHERE username=? AND {where}", (DEMO_USER, *wargs))
    if d:
        if existing:
            con.execute("UPDATE users SET password_hash=?, active=1, is_demo=1, role='admin' WHERE id=?", (hash_password(d["password"]), existing["id"]))
        else:
            create_user(con, DEMO_USER, d["password"], None, role="admin", is_demo=1, check_policy=False, org_id=org_id)
        notes.append("demo mode ON: demo login is shown on the front page")
    elif existing:
        con.execute("UPDATE users SET active=0 WHERE id=?", (existing["id"],))
        end_user_sessions(con, existing["id"])
    con.commit()
    return notes


# ----------------------------------------------------------------------------------------------- two-factor sign-in
def mfa_begin(con, user):
    need(not user["is_demo"], "two-factor sign-in is not available on the shared demo account")
    need(not user.get("mfa_enabled"), "two-factor sign-in is already on; turn it off first to set it up again")
    secret = mfa.new_secret()
    con.execute("UPDATE users SET mfa_secret=?, mfa_enabled=0, mfa_recovery=NULL, mfa_last_step=0 WHERE id=?", (secret, user["id"]))
    return {"secret": mfa.pretty(secret), "uri": mfa.uri(user["username"], secret)}


def mfa_enable(con, user, code):
    u = one(con, "SELECT * FROM users WHERE id=?", (user["id"],))
    need(u["mfa_secret"] and not u["mfa_enabled"], "start the set-up first")
    step = mfa.verify(u["mfa_secret"], code)
    need(step, "that code is not right. Check the time on your phone and try the newest code")
    codes, stored = mfa.new_recovery_codes()
    con.execute("UPDATE users SET mfa_enabled=1, mfa_recovery=?, mfa_last_step=? WHERE id=?", (stored, step, user["id"]))
    audit(con, u["username"], "enable_2fa", "user", u["id"], org_id=u.get("org_id"))
    return {"recovery_codes": codes}


def mfa_check(con, u, code):
    """Accept a current authenticator code (once) or an unused recovery code. Updates the stored state."""
    step = mfa.verify(u["mfa_secret"], code, u.get("mfa_last_step") or 0)
    if step:
        con.execute("UPDATE users SET mfa_last_step=? WHERE id=?", (step, u["id"]))
        return True
    left = mfa.use_recovery(u.get("mfa_recovery"), code)
    if left is not None:
        con.execute("UPDATE users SET mfa_recovery=? WHERE id=?", (left, u["id"]))
        audit(con, u["username"], "recovery_code_used", "user", u["id"], {"remaining": len(__import__("json").loads(left))}, org_id=u.get("org_id"))
        return True
    return False


def mfa_disable(con, user, password, code):
    u = one(con, "SELECT * FROM users WHERE id=?", (user["id"],))
    need(u["mfa_enabled"], "two-factor sign-in is not on")
    need(verify_password(password or "", u["password_hash"]), "your password is not right")
    need(mfa_check(con, u, code), "that code is not right")
    con.execute("UPDATE users SET mfa_secret=NULL, mfa_enabled=0, mfa_recovery=NULL, mfa_last_step=0 WHERE id=?", (u["id"],))
    audit(con, u["username"], "disable_2fa", "user", u["id"], org_id=u.get("org_id"))


def admin_reset_mfa(con, actor, uid):
    u = _target(con, actor, uid)
    con.execute("UPDATE users SET mfa_secret=NULL, mfa_enabled=0, mfa_recovery=NULL, mfa_last_step=0 WHERE id=?", (uid,))
    end_user_sessions(con, uid)
    audit(con, actor["username"], "reset_2fa", "user", uid, {"username": u["username"]}, org_id=u.get("org_id"))
