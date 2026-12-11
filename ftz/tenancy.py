"""Multi-tenancy: the clients who subscribe, their plans and subscription status, and how each client's data is kept apart.

Every client (an "org") has its own database: a file on SQLite, a schema on PostgreSQL. Business code only ever receives a connection to
ONE client's database, so it cannot read or change another client's records by mistake. User accounts, sessions, plans and billing
status live in the platform database next to it.
"""
import os
import re
import secrets
from datetime import date, timedelta

from . import auth, db, pgcompat, rules
from .common import ApiError, need
from .db import audit, now, one, rows

# What each subscription includes. Edit here to change what a plan offers. seats=None means unlimited.
PLANS = {
    "starter": {"label": "Starter", "seats": 5, "features": ["invoices"]},
    "professional": {"label": "Professional", "seats": 25, "features": ["invoices", "catair", "integrations"]},
    "enterprise": {"label": "Enterprise", "seats": None, "features": ["invoices", "catair", "integrations"]},
}
FEATURE_TEXT = {"invoices": "Invoices", "catair": "CATAIR filing", "integrations": "Integrations and API tokens"}
STATUSES = ("trial", "active", "past_due", "suspended", "canceled")
BLOCKED = ("expired", "suspended", "canceled")          # states in which the client's people cannot sign in
GRACE_DAYS = 7                                          # after the paid-up date passes, access continues this long (with a warning)
TRIAL_DAYS = 30
RESERVED = {"platform", "admin", "api", "www", "app", "demo", "auth", "static", "login", "support", "root", "system", "null"}
STATUS_TEXT = {
    "expired": "This free trial has ended. Please contact your account manager to start your subscription.",
    "suspended": "This account is suspended. Please contact your account manager.",
    "canceled": "This subscription has been canceled. Please contact your account manager.",
}
DEFAULT_ORG_NAME = "Globlexus Group"
DEFAULT_ORG_SLUG = "globlexus"


def _today():
    return date.today().isoformat()


# ---------------------------------------------------------------------------------------------- reading
def get_org(pcon, org_id):
    return one(pcon, "SELECT * FROM orgs WHERE id=?", (org_id,)) if org_id is not None else None


def get_org_by_slug(pcon, slug):
    return one(pcon, "SELECT * FROM orgs WHERE slug=?", (str(slug or "").strip().lower(),))


def list_orgs(pcon):
    return rows(pcon, "SELECT * FROM orgs ORDER BY name")


def plan_of(org):
    return PLANS.get(org.get("plan")) or PLANS["starter"]


def features_of(org):
    return set(plan_of(org)["features"])


def seat_limit(org):
    if org.get("seats") is not None:
        return int(org["seats"])
    return plan_of(org)["seats"]


def seats_used(pcon, org_id):
    return one(pcon, "SELECT COUNT(*) n FROM users WHERE org_id=? AND active=1 AND is_demo=0", (org_id,))["n"]


def effective_status(org, today=None):
    """The status that applies today: a trial that ran out is 'expired'; a subscription past its paid-up date is 'past_due', then 'suspended'."""
    today = today or _today()
    st = org["status"]
    if st == "trial":
        return "expired" if org.get("trial_ends") and org["trial_ends"] < today else "trial"
    if st in ("active", "past_due") and org.get("period_end") and org["period_end"] < today:
        late = (date.fromisoformat(today) - date.fromisoformat(org["period_end"])).days
        return "suspended" if late > GRACE_DAYS else "past_due"
    return st


def access_problem(org):
    """None when the client's people may use the service; otherwise the sentence to show them."""
    st = effective_status(org)
    return STATUS_TEXT.get(st)


def banner(org):
    """A short notice shown to everyone in the client while they can still sign in."""
    st = effective_status(org)
    if st == "trial" and org.get("trial_ends"):
        days = (date.fromisoformat(org["trial_ends"]) - date.today()).days
        return f"Free trial: {max(days, 0)} day(s) left (ends {org['trial_ends']})." if days <= 14 else None
    if st == "past_due":
        return "Your subscription payment is overdue. Please settle it to avoid the account being suspended."
    return None


def public_org(org):
    st = effective_status(org)
    return {"id": org["id"], "slug": org["slug"], "name": org["name"], "plan": org["plan"], "plan_label": plan_of(org)["label"],
            "status": st, "features": sorted(features_of(org)), "banner": banner(org)}


def usage(pcon, org):
    n = seats_used(pcon, org["id"])
    last = one(pcon, "SELECT MAX(last_login) m FROM users WHERE org_id=?", (org["id"],))["m"]
    return {"users": n, "seats": seat_limit(org), "last_login": last}


# ---------------------------------------------------------------------------------------------- provisioning
def _new_store(slug):
    """Where a new client's data will live. PostgreSQL: a randomly named schema; SQLite: a file named after the client."""
    return "t_" + secrets.token_hex(5) if db.use_pg() else f"{slug}.db"


def provision_store(pcon, store):
    """Create the empty database for a new client. Production PostgreSQL has no DDL rights for the app, so a SECURITY DEFINER
    function installed by the migrations does it (it can only create a correctly named schema from the stored tenant DDL)."""
    if db.use_pg() and not pgcompat.test_url():
        if os.environ.get("FTZ_SKIP_DDL") == "1":
            try:
                pcon.execute("SELECT provision_tenant(?)", (store,))
                pcon.commit()
            except Exception as ex:
                pcon.rollback()
                raise ApiError(f"could not create the client's database: {db.error_text(ex)}. Apply the platform migration "
                               "(supabase/migrations/*_platform*.sql) first.", 500)
            return
        pcon.execute(f'CREATE SCHEMA IF NOT EXISTS "{store}"')
        pcon.commit()
    tcon = db.connect_tenant({"store": store})
    try:
        db.init_tenant(tcon)
    finally:
        tcon.close()


def _slug_ok(slug):
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]{1,30}[a-z0-9]", slug or "")) and slug not in RESERVED


def create_org(pcon, actor, name, slug, plan="starter", status="trial", trial_days=None, admin_username=None, admin_email=None, admin_password=None):
    """Create a client: its database, its record, and its first administrator. Returns the org."""
    name = str(name or "").strip()
    slug = str(slug or "").strip().lower()
    need(2 <= len(name) <= 80, "the client name must be 2 to 80 characters")
    need(_slug_ok(slug), "the company code must be 3-32 lowercase letters, numbers or hyphens, and not a reserved word")
    need(plan in PLANS, "unknown plan")
    need(status in ("trial", "active"), "a new client starts on a trial or as active")
    need(not get_org_by_slug(pcon, slug), "that company code is already in use")
    uname = str(admin_username or "").strip()
    need(uname, "enter a user name for the client's first administrator")
    errs = auth.policy_errors(str(admin_password or ""), uname, admin_email or "")
    if errs:
        raise ApiError(errs)
    trial_ends = None
    if status == "trial":
        td = TRIAL_DAYS if trial_days in (None, "") else int(trial_days)
        need(0 <= td <= 365, "trial length must be 0 to 365 days")
        trial_ends = (date.today() + timedelta(days=td)).isoformat()
    store = _new_store(slug)
    provision_store(pcon, store)
    cur = pcon.execute("INSERT INTO orgs(slug,name,plan,status,trial_ends,store,created_at,created_by,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                       (slug, name, plan, status, trial_ends, store, now(), actor, now()))
    org = get_org(pcon, cur.lastrowid)
    auth.create_user(pcon, uname, admin_password, admin_email, role="admin", org_id=org["id"])
    audit(pcon, actor, "create", "org", org["id"], {"slug": slug, "name": name, "plan": plan, "status": status}, org_id=org["id"])
    pcon.commit()
    tcon = db.connect_tenant(org)                         # make the new client's invoices ready to issue under its own name
    try:
        tcon.execute("INSERT OR IGNORE INTO invoice_profile(key,value) VALUES('company',?)", (name,))
        audit(tcon, actor, "create", "organization", org["id"], {"name": name, "plan": plan})
        tcon.commit()
    finally:
        tcon.close()
    return org


def update_org(pcon, actor, org_id, d):
    org = get_org(pcon, org_id)
    need(org, "client not found", 404)
    sets, vals, changed = [], [], {}
    if "name" in d:
        name = str(d["name"] or "").strip()
        need(2 <= len(name) <= 80, "the client name must be 2 to 80 characters")
        sets.append("name=?"); vals.append(name); changed["name"] = name
    if "plan" in d:
        need(d["plan"] in PLANS, "unknown plan")
        limit = PLANS[d["plan"]]["seats"] if org.get("seats") is None else int(org["seats"])
        need(limit is None or seats_used(pcon, org_id) <= limit, f"this client has {seats_used(pcon, org_id)} active users; the {PLANS[d['plan']]['label']} plan allows {limit}")
        sets.append("plan=?"); vals.append(d["plan"]); changed["plan"] = d["plan"]
    if "status" in d:
        need(d["status"] in STATUSES, "unknown status")
        sets.append("status=?"); vals.append(d["status"]); changed["status"] = d["status"]
    if "seats" in d:
        seats = None if d["seats"] in (None, "") else int(d["seats"])
        need(seats is None or seats >= 1, "seats must be at least 1")
        need(seats is None or seats >= seats_used(pcon, org_id), f"this client already has {seats_used(pcon, org_id)} active users")
        sets.append("seats=?"); vals.append(seats); changed["seats"] = seats
    for k in ("trial_ends", "period_end"):
        if k in d:
            v = str(d[k] or "").strip() or None
            need(v is None or rules.parse_date(v), f"{k.replace('_', ' ')} must be a date (YYYY-MM-DD)")
            sets.append(f"{k}=?"); vals.append(v); changed[k] = v
    if "notes" in d:
        v = str(d["notes"] or "").strip()[:1000] or None
        sets.append("notes=?"); vals.append(v); changed["notes"] = "(edited)"
    need(sets, "nothing to change")
    pcon.execute(f"UPDATE orgs SET {', '.join(sets)}, updated_at=? WHERE id=?", [*vals, now(), org_id])
    audit(pcon, actor, "update", "org", org_id, changed, org_id=org_id)
    pcon.commit()
    return get_org(pcon, org_id)


# ---------------------------------------------------------------------------------------------- start-up: bring any installation to the multi-client layout
def _has_users_table(tcon):
    try:
        tcon.execute("SELECT 1 FROM users LIMIT 1").fetchall()
        return True
    except Exception:
        tcon.rollback()
        return False


def _copy_legacy_users(pcon, org, notes):
    """Installations made before multi-tenancy kept user accounts inside the business database. Copy them to the platform once."""
    if one(pcon, "SELECT id FROM users WHERE org_id=?", (org["id"],)):
        return
    tcon = db.connect_tenant(org)
    try:
        if not _has_users_table(tcon):
            return
        old = rows(tcon, "SELECT * FROM users ORDER BY id")
    finally:
        tcon.close()
    n = 0
    for u in old:
        email = u.get("email")
        if email and one(pcon, "SELECT id FROM users WHERE email=?", (email,)):
            email = None
        pcon.execute("""INSERT INTO users(org_id,username,email,password_hash,role,is_demo,active,created_at,last_login,
                        mfa_secret,mfa_enabled,mfa_recovery,mfa_last_step) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (org["id"], u["username"], email, u["password_hash"], u["role"], u.get("is_demo") or 0, u.get("active", 1), u.get("created_at"),
                      u.get("last_login"), u.get("mfa_secret"), u.get("mfa_enabled") or 0, u.get("mfa_recovery"), u.get("mfa_last_step") or 0))
        n += 1
    if n:
        audit(pcon, "system", "migrate", "org", org["id"], {"users_copied": n}, org_id=org["id"])
        notes.append(f"moved {n} existing user account(s) into the platform database for '{org['slug']}'")


def ensure_org(pcon, slug, name, plan, store, notes=None, status="active"):
    org = get_org_by_slug(pcon, slug)
    if org:
        return org
    pcon.execute("INSERT INTO orgs(slug,name,plan,status,store,created_at,created_by,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                 (slug, name, plan, status, store, now(), "system", now()))
    org = get_org_by_slug(pcon, slug)
    audit(pcon, "system", "create", "org", org["id"], {"slug": slug, "name": name}, org_id=org["id"])
    pcon.commit()
    return org


def bootstrap(pcon):
    """Idempotent start-up: platform tables, the first client (the original database), its users, the vendor's platform administrator.
    Returns a list of notes for the start-up log."""
    notes = []
    db.init_control(pcon)
    slug = (os.environ.get("FTZ_ORG_SLUG") or DEFAULT_ORG_SLUG).strip().lower()
    name = (os.environ.get("FTZ_ORG_NAME") or DEFAULT_ORG_NAME).strip()
    first = one(pcon, "SELECT * FROM orgs WHERE store='@default'")
    if not first:
        first = ensure_org(pcon, slug, name, "enterprise", "@default")
        notes.append(f"created the first client '{first['slug']}' on the existing database")
    tcon = db.connect_tenant(first)
    try:
        db.init_tenant(tcon)
    finally:
        tcon.close()
    for o in list_orgs(pcon):                             # bring every other client's database up to date after an upgrade
        if o["id"] != first["id"]:
            try:
                tc = db.connect_tenant(o)
                try:
                    db.init_tenant(tc)
                finally:
                    tc.close()
            except Exception as ex:
                notes.append(f"could not update the database of '{o['slug']}': {ex!r}")
    _copy_legacy_users(pcon, first, notes)
    pcon.commit()
    notes += auth.seed_users(pcon, org_id=first["id"])
    puser, ppass = os.environ.get("FTZ_PLATFORM_USER"), os.environ.get("FTZ_PLATFORM_PASSWORD")
    if puser and ppass and not one(pcon, "SELECT id FROM users WHERE org_id IS NULL AND role='platform_admin'"):
        try:
            auth.create_user(pcon, puser, ppass, os.environ.get("FTZ_PLATFORM_EMAIL"), role="platform_admin", org_id=None, check_policy=False)
            audit(pcon, "system", "create", "platform_admin", puser)
            pcon.commit()
            notes.append(f"created the platform administrator '{puser}'")
        except ApiError as e:
            notes.append(f"could not create the platform administrator: {e}")
    return notes


def ensure_demo_org(pcon):
    """Demo mode keeps its shared demo login and sample data in a client of its own, away from real data."""
    org = get_org_by_slug(pcon, "demo")
    if org:
        return org
    store = _new_store("demo")
    provision_store(pcon, store)
    return ensure_org(pcon, "demo", "Demo company", "enterprise", store)


def all_active_orgs(pcon):
    return [o for o in list_orgs(pcon) if effective_status(o) not in BLOCKED]
