"""Multi-tenancy: separation of clients' data, sign-in by company code, plans and seats, subscription status, user groups, the platform console."""
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta

os.environ.setdefault("FTZ_PBKDF2_ITER", "1000")

from ftz import access, auth, db, tenancy
from tests.test_ftz import Site

PW = "Strong-pass-2026!x"
VENDOR_PW = "Vendor-pass-2026!x"


class TenantCase(unittest.TestCase):
    def setUp(self):
        auth.LIMITS.h.clear()
        self.site = Site(FTZ_AUTH_USER="owner", FTZ_AUTH_PASSWORD="owner-pass-12345", FTZ_PLATFORM_USER="vendor", FTZ_PLATFORM_PASSWORD=VENDOR_PW)
        self.vendor = self.site.as_user("vendor", VENDOR_PW, org="platform")

    def tearDown(self):
        self.site.close()

    def j(self, s, method, path, body=None):
        st, data, _ = s.call(method, path, body)
        try:
            return st, json.loads(data)
        except ValueError:
            return st, data

    def new_client(self, slug, plan="professional", status="trial", **extra):
        st, r = self.j(self.vendor, "POST", "/api/platform/orgs", {"name": slug.title() + " Co", "slug": slug, "plan": plan, "status": status,
                                                                    "admin_username": slug + "admin", "admin_email": f"{slug}@example.com", "admin_password": PW, **extra})
        self.assertEqual(st, 200, r)
        return r["id"], self.site.as_user(slug + "admin", PW, org=slug)

    def add_user(self, admin, name, role):
        st, r = self.j(admin, "POST", "/api/users", {"username": name, "password": PW, "role": role})
        self.assertEqual(st, 200, r)
        return r["id"]


class TestSeparation(TenantCase):
    def test_clients_never_see_each_others_records(self):
        _, acme = self.new_client("acme")
        _, bravo = self.new_client("bravo")
        self.assertEqual(self.j(acme, "POST", "/api/zones", {"zone_no": "FTZ 77", "name": "Acme zone"})[0], 200)
        self.assertEqual(self.j(acme, "POST", "/api/parties", {"kind": "customer", "name": "Acme customer"})[0], 200)
        for who, s in (("bravo", bravo), ("owner", self.site.as_user("owner", "owner-pass-12345", org="globlexus"))):
            look = self.j(s, "GET", "/api/lookups")[1]
            self.assertEqual(look["zones"], [], who)
            self.assertEqual([p["name"] for p in look["parties"]], [], who)
        self.assertEqual([z["zone_no"] for z in self.j(acme, "GET", "/api/lookups")[1]["zones"]], ["FTZ 77"])
        self.assertEqual(self.j(bravo, "GET", "/export/audit.csv")[0], 200)
        self.assertNotIn(b"Acme", bravo.call("GET", "/export/audit.csv")[1])         # not even in the audit trail

    def test_each_client_numbers_its_own_invoices_from_one(self):
        _, acme = self.new_client("acme")
        _, bravo = self.new_client("bravo")
        nos = []
        for s in (acme, bravo):
            body = {"bill_to_name": "Cust", "lines": [{"description": "x", "qty": 1, "unit_price": 5}]}
            inv = self.j(s, "POST", "/api/invoices", body)[1]
            nos.append(self.j(s, "POST", f"/api/invoices/{inv['id']}/issue")[1]["inv_no"])
        self.assertEqual(nos[0], nos[1])                                # both INV-<year>-0001: separate counters, separate databases
        self.assertEqual(len(self.j(acme, "GET", "/api/invoices")[1]), 1)

    def test_an_administrator_cannot_reach_another_clients_users(self):
        _, acme = self.new_client("acme")
        bravo_id, bravo = self.new_client("bravo")
        victim = self.j(self.vendor, "GET", f"/api/platform/orgs/{bravo_id}/users")[1][0]["id"]
        for action in ("disable", "password", "reset-2fa"):
            self.assertEqual(self.j(acme, "POST", f"/api/users/{victim}/{action}", {"password": PW})[0], 404, action)
        self.assertEqual(self.j(bravo, "GET", "/auth/me")[0], 200)            # still active
        self.assertEqual({u["username"] for u in self.j(acme, "GET", "/api/users")[1]}, {"acmeadmin"})

    def test_same_user_name_can_exist_in_two_clients(self):
        _, acme = self.new_client("acme")
        _, bravo = self.new_client("bravo")
        self.add_user(acme, "clerk", "user")
        self.add_user(bravo, "clerk", "user")
        self.assertEqual(self.site.as_user("clerk", PW, org="acme").call("GET", "/auth/me")[0], 200)
        me = self.j(self.site.as_user("clerk", PW, org="bravo"), "GET", "/auth/me")[1]
        self.assertEqual(me["org"]["slug"], "bravo")

    def test_backup_holds_only_that_clients_data_and_no_accounts(self):
        _, acme = self.new_client("acme")
        self.j(acme, "POST", "/api/zones", {"zone_no": "FTZ 77", "name": "Acme zone"})
        if db.use_pg():
            raise unittest.SkipTest("PostgreSQL backups are JSON and covered elsewhere")
        st, data, _ = acme.call("GET", "/backup")
        self.assertEqual(st, 200)
        path = os.path.join(tempfile.mkdtemp(), "b.db")
        with open(path, "wb") as fh:
            fh.write(data)
        con = sqlite3.connect(path)
        tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        self.assertNotIn("users", tables)
        self.assertEqual([r[0] for r in con.execute("select zone_no from zones")], ["FTZ 77"])


class TestSignIn(TenantCase):
    def test_company_code_rules(self):
        s = self.site
        self.assertEqual(s.call("POST", "/auth/login", {"username": "owner", "password": "owner-pass-12345"})[0], 200)   # one client: code optional
        self.new_client("acme")
        self.assertEqual(s.call("POST", "/auth/config".replace("config", "login"), {"username": "owner", "password": "owner-pass-12345"})[0], 400)
        self.assertEqual(s.call("POST", "/auth/login", {"username": "owner", "password": "owner-pass-12345", "org": "globlexus"})[0], 200)
        self.assertEqual(s.call("POST", "/auth/login", {"username": "owner", "password": "owner-pass-12345", "org": "acme"})[0], 401)   # right password, wrong client
        self.assertEqual(s.call("POST", "/auth/login", {"username": "owner", "password": "owner-pass-12345", "org": "nope"})[0], 401)
        self.assertTrue(json.loads(s.call("GET", "/auth/config")[1])["company_code"])

    def test_email_signs_in_without_a_code(self):
        self.new_client("acme")
        self.new_client("bravo")
        st, data, _ = self.site.call("POST", "/auth/login", {"username": "bravo@example.com", "password": PW})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(data)["user"]["org"]["slug"], "bravo")

    def test_wrong_company_and_user_are_indistinguishable(self):
        self.new_client("acme")
        self.new_client("bravo")
        a = self.site.call("POST", "/auth/login", {"username": "acmeadmin", "password": "wrong-password-1", "org": "acme"})
        b = self.site.call("POST", "/auth/login", {"username": "ghost", "password": "wrong-password-1", "org": "nope"})
        self.assertEqual((a[0], a[1]), (b[0], b[1]))

    def test_platform_admin_signs_in_with_the_platform_code_and_sees_no_client_data(self):
        self.new_client("acme")
        for path in ("/api/lookups", "/api/lots", "/api/invoices", "/export/audit.csv", "/backup", "/print/invoice/1"):
            self.assertEqual(self.vendor.call("GET", path)[0], 403, path)
        self.assertEqual(self.j(self.vendor, "GET", "/auth/me")[1]["platform"], True)


class TestPlatformConsole(TenantCase):
    def test_only_platform_administrators_may_use_it(self):
        _, acme = self.new_client("acme")
        for path in ("/api/platform/overview", "/api/platform/audit"):
            self.assertEqual(acme.call("GET", path)[0], 403)
        self.assertEqual(self.site.as_user("owner", "owner-pass-12345", org="globlexus").call("GET", "/api/platform/overview")[0], 403)
        self.assertEqual(self.site.as_user("nobody", "x").call("GET", "/api/platform/overview")[0], 401)

    def test_create_validates_and_audits(self):
        bad = {"name": "X Co", "admin_username": "xadmin", "admin_password": PW}
        for slug in ("platform", "A", "has space", "x" * 40, "globlexus"):
            st, _ = self.j(self.vendor, "POST", "/api/platform/orgs", {**bad, "slug": slug})
            self.assertEqual(st, 400, slug)
        self.assertEqual(self.j(self.vendor, "POST", "/api/platform/orgs", {**bad, "slug": "xco", "admin_password": "short"})[0], 400)
        self.assertEqual(self.j(self.vendor, "POST", "/api/platform/orgs", {**bad, "slug": "xco", "plan": "gold"})[0], 400)
        self.new_client("acme")
        audit = self.j(self.vendor, "GET", "/api/platform/audit")[1]
        self.assertIn(("create", "org"), [(a["action"], a["entity"]) for a in audit])

    def test_overview_lists_clients_with_usage(self):
        self.new_client("acme", plan="starter")
        ov = self.j(self.vendor, "GET", "/api/platform/overview")[1]
        acme = next(o for o in ov["orgs"] if o["slug"] == "acme")
        self.assertEqual((acme["plan"], acme["effective_status"], acme["usage"]["users"], acme["usage"]["seats"]), ("starter", "trial", 1, 5))
        self.assertEqual({p["id"] for p in ov["plans"]}, set(tenancy.PLANS))

    def test_new_client_can_issue_invoices_under_its_own_name_at_once(self):
        _, acme = self.new_client("acme")
        inv = self.j(acme, "POST", "/api/invoices", {"bill_to_name": "Cust", "lines": [{"description": "x", "qty": 1, "unit_price": 5}]})[1]
        r = self.j(acme, "POST", f"/api/invoices/{inv['id']}/issue")[1]
        self.assertEqual(r["seller_name"], "Acme Co")


class TestSubscription(TenantCase):
    def test_suspending_a_client_signs_everyone_out_and_blocks_sign_in(self):
        oid, acme = self.new_client("acme")
        self.assertEqual(acme.call("GET", "/api/lookups")[0], 200)
        self.assertEqual(self.j(self.vendor, "PUT", f"/api/platform/orgs/{oid}", {"status": "suspended"})[0], 200)
        self.assertEqual(acme.call("GET", "/api/lookups")[0], 401)                        # existing session ends at once
        st, body = self.j(self.site.as_user("x", "y"), "POST", "/auth/login", {"username": "acmeadmin", "password": PW, "org": "acme"})
        r = self.site.call("POST", "/auth/login", {"username": "acmeadmin", "password": PW, "org": "acme"})
        self.assertEqual(r[0], 403)
        self.assertIn("suspended", json.loads(r[1])["errors"][0])
        self.assertEqual(self.j(self.vendor, "PUT", f"/api/platform/orgs/{oid}", {"status": "active"})[0], 200)
        self.assertEqual(self.site.as_user("acmeadmin", PW, org="acme").call("GET", "/api/lookups")[0], 200)
        # the data was untouched by the suspension
        self.assertEqual(self.j(self.site.as_user("acmeadmin", PW, org="acme"), "GET", "/auth/me")[1]["org"]["status"], "active")

    def test_trial_expiry_and_past_due_grace(self):
        past = (date.today() - timedelta(days=2)).isoformat()
        long_ago = (date.today() - timedelta(days=20)).isoformat()
        self.assertEqual(tenancy.effective_status({"status": "trial", "trial_ends": past}), "expired")
        self.assertEqual(tenancy.effective_status({"status": "trial", "trial_ends": None}), "trial")
        self.assertEqual(tenancy.effective_status({"status": "active", "period_end": past}), "past_due")
        self.assertEqual(tenancy.effective_status({"status": "active", "period_end": long_ago}), "suspended")
        self.assertEqual(tenancy.effective_status({"status": "active", "period_end": None}), "active")
        self.assertIsNone(tenancy.access_problem({"status": "past_due", "period_end": past}))              # still allowed, with a warning
        self.assertIn("trial has ended", tenancy.access_problem({"status": "trial", "trial_ends": past}))
        oid, acme = self.new_client("acme")
        self.j(self.vendor, "PUT", f"/api/platform/orgs/{oid}", {"trial_ends": past})
        self.assertEqual(self.site.call("POST", "/auth/login", {"username": "acmeadmin", "password": PW, "org": "acme"})[0], 403)

    def test_seat_limit_follows_the_plan_and_can_be_overridden(self):
        oid, acme = self.new_client("acme", plan="starter")                               # 5 seats, 1 used
        for i in range(4):
            self.add_user(acme, f"user{i}", "user")
        st, r = self.j(acme, "POST", "/api/users", {"username": "onetoomany", "password": PW, "role": "user"})
        self.assertEqual(st, 402)
        self.assertIn("5 user(s)", r["errors"][0])
        self.assertEqual(self.j(self.vendor, "PUT", f"/api/platform/orgs/{oid}", {"seats": 6})[0], 200)
        self.assertEqual(self.j(acme, "POST", "/api/users", {"username": "onetoomany", "password": PW, "role": "user"})[0], 200)
        self.assertEqual(self.j(self.vendor, "PUT", f"/api/platform/orgs/{oid}", {"seats": 2})[0], 400)    # cannot shrink below the users in use
        meta = self.j(acme, "GET", "/api/users/meta")[1]
        self.assertEqual(meta["seats"], {"used": 6, "limit": 6})

    def test_disabling_a_user_frees_a_seat(self):
        _, acme = self.new_client("acme", plan="starter")
        ids = [self.add_user(acme, f"user{i}", "user") for i in range(4)]
        self.assertEqual(self.j(acme, "POST", "/api/users", {"username": "extra", "password": PW})[0], 402)
        self.assertEqual(self.j(acme, "POST", f"/api/users/{ids[0]}/disable")[0], 200)
        self.assertEqual(self.j(acme, "POST", "/api/users", {"username": "extra", "password": PW})[0], 200)

    def test_plan_features_are_enforced_by_the_server(self):
        _, starter = self.new_client("small", plan="starter")
        _, pro = self.new_client("big", plan="professional")
        self.assertEqual(starter.call("GET", "/api/invoices")[0], 200)
        for path in ("/api/ft", "/api/tokens", "/api/parts", "/api/erp-links", "/api/wms"):
            self.assertEqual(starter.call("GET", path)[0], 402, path)
            self.assertNotEqual(pro.call("GET", path)[0], 402, path)
        me = self.j(starter, "GET", "/auth/me")[1]
        self.assertEqual(me["org"]["features"], ["invoices"])
        self.assertNotIn("integration", me["access"]["read"])
        self.assertIn("integration", self.j(pro, "GET", "/auth/me")[1]["access"]["read"])

    def test_downgrade_refused_when_it_would_leave_too_many_users(self):
        oid, acme = self.new_client("acme", plan="professional")
        for i in range(5):
            self.add_user(acme, f"user{i}", "user")
        self.assertEqual(self.j(self.vendor, "PUT", f"/api/platform/orgs/{oid}", {"plan": "starter"})[0], 400)


class TestUserGroups(TenantCase):
    def setUp(self):
        super().setUp()
        _, self.admin = self.new_client("acme")
        self.roles = {}
        for role in ("compliance", "warehouse", "accounts", "user", "auditor"):
            self.add_user(self.admin, role + "1", role)
            self.roles[role] = self.site.as_user(role + "1", PW, org="acme")

    def can(self, role, method, path, body=None):
        st = self.roles[role].call(method, path, body or {})[0]
        return st != 403

    def test_the_server_enforces_each_groups_areas(self):
        zone = {"zone_no": "Z1", "name": "N"}
        invoice = {"bill_to_name": "C", "lines": [{"description": "x", "qty": 1, "unit_price": 1}]}
        expect = {   # role: (may create invoices, may create admissions, may adjust inventory, may open invoices, may open integrations)
            "compliance": (False, True, False, False, False),
            "warehouse": (False, False, True, False, False),
            "accounts": (True, False, False, True, False),
            "user": (True, True, True, True, True),
            "auditor": (False, False, False, True, True),
        }
        for role, (inv_w, adm_w, adj_w, inv_r, integ_r) in expect.items():
            self.assertEqual(self.can(role, "POST", "/api/invoices", invoice), inv_w, f"{role} invoices write")
            self.assertEqual(self.can(role, "POST", "/api/admissions", {"zone_id": 1, "lines": []}), adm_w, f"{role} admissions write")
            self.assertEqual(self.can(role, "POST", "/api/adjustments", {"lot_id": 1, "delta": 1, "reason": "t"}), adj_w, f"{role} adjust")
            self.assertEqual(self.can(role, "GET", "/api/invoices"), inv_r, f"{role} invoices read")
            self.assertEqual(self.can(role, "GET", "/api/parts"), integ_r, f"{role} parts read")

    def test_only_administrators_manage_users_tokens_and_setup(self):
        for role, s in self.roles.items():
            self.assertEqual(s.call("GET", "/api/users")[0], 403, role)
            self.assertEqual(s.call("GET", "/api/tokens")[0], 403, role)
        for role in ("compliance", "warehouse", "accounts", "auditor"):
            self.assertEqual(self.can(role, "PUT", "/api/settings", {"lines_per_sheet": "9"}), False, role)
            self.assertEqual(self.can(role, "POST", "/api/zones", {"zone_no": "Z9", "name": "N"}), False, role)

    def test_everyone_can_open_the_screens_every_page_depends_on(self):
        for role, s in self.roles.items():
            for path in ("/api/lookups", "/api/dashboard", "/api/training", "/auth/me"):
                self.assertEqual(s.call("GET", path)[0], 200, f"{role} {path}")

    def test_menu_access_matches_the_server(self):
        wh = self.j(self.roles["warehouse"], "GET", "/auth/me")[1]
        self.assertEqual(wh["role_label"], "Warehouse")
        self.assertIn("inventory", wh["access"]["write"])
        self.assertNotIn("invoices", wh["access"]["read"])
        self.assertEqual(self.j(self.roles["auditor"], "GET", "/auth/me")[1]["access"]["write"], [])
        self.assertEqual(self.j(self.admin, "GET", "/auth/me")[1]["access"]["write"], sorted(access.EVERYTHING))

    def test_changing_a_group_applies_at_next_sign_in_and_keeps_an_administrator(self):
        uid = next(u["id"] for u in self.j(self.admin, "GET", "/api/users")[1] if u["username"] == "warehouse1")
        self.assertEqual(self.j(self.admin, "POST", f"/api/users/{uid}/role", {"role": "accounts"})[0], 200)
        self.assertEqual(self.roles["warehouse"].call("GET", "/api/lookups")[0], 401)                      # signed out so the new group applies
        again = self.site.as_user("warehouse1", PW, org="acme")
        self.assertEqual(self.j(again, "GET", "/auth/me")[1]["role"], "accounts")
        self.assertEqual(self.j(self.admin, "POST", f"/api/users/{uid}/role", {"role": "emperor"})[0], 400)
        me = self.j(self.admin, "GET", "/auth/me")[1]["id"]
        self.assertEqual(self.j(self.admin, "POST", f"/api/users/{me}/role", {"role": "user"})[0], 400)  # the only administrator
        self.assertEqual(self.roles["user"].call("POST", f"/api/users/{uid}/role", {"role": "admin"})[0], 403)

    def test_roles_are_validated_and_documented(self):
        self.assertEqual(self.j(self.admin, "POST", "/api/users", {"username": "badrole", "password": PW, "role": "superuser"})[0], 400)
        self.assertEqual(self.j(self.admin, "POST", "/api/users", {"username": "sneaky", "password": PW, "role": "platform_admin"})[0], 400)
        meta = self.j(self.admin, "GET", "/api/users/meta")[1]
        self.assertEqual([r["id"] for r in meta["roles"]], list(auth.ROLES))
        self.assertTrue(all(r["label"] and r["help"] for r in meta["roles"]))


class TestApiTokens(TenantCase):
    def test_a_token_opens_only_its_own_clients_database(self):
        _, acme = self.new_client("acme")
        _, bravo = self.new_client("bravo")
        tok = self.j(acme, "POST", "/api/tokens", {"name": "feed"})[1]["token"]
        self.assertTrue(tok.startswith("ftz_acme."))
        anon = self.site.as_user("nobody", "x")
        hdr = {"Authorization": f"Bearer {tok}"}
        part = {"part_no": "SPK-1", "description": "Spark plug", "uom": "PCS"}
        self.assertEqual(anon.call("POST", "/api/parts", part, headers=hdr)[0], 200)
        self.assertEqual([p["part_no"] for p in self.j(acme, "GET", "/api/parts")[1]], ["SPK-1"])
        self.assertEqual(self.j(bravo, "GET", "/api/parts")[1], [])
        forged = tok.replace("ftz_acme.", "ftz_bravo.")                                   # same secret, another client's code
        self.assertEqual(anon.call("POST", "/api/parts", part, headers={"Authorization": f"Bearer {forged}"})[0], 401)
        self.assertEqual(self.j(bravo, "GET", "/api/parts")[1], [])

    def test_tokens_need_the_integrations_feature_and_a_live_subscription(self):
        oid, acme = self.new_client("acme")
        tok = self.j(acme, "POST", "/api/tokens", {"name": "feed"})[1]["token"]
        anon, hdr = self.site.as_user("nobody", "x"), {"Authorization": f"Bearer {tok}"}
        self.assertEqual(anon.call("GET", "/api/parts", headers=hdr)[0], 200)
        self.j(self.vendor, "PUT", f"/api/platform/orgs/{oid}", {"plan": "starter"})
        self.assertEqual(anon.call("GET", "/api/parts", headers=hdr)[0], 402)
        self.j(self.vendor, "PUT", f"/api/platform/orgs/{oid}", {"plan": "professional", "status": "suspended"})
        self.assertEqual(anon.call("GET", "/api/parts", headers=hdr)[0], 403)

    def test_tokens_issued_before_multi_tenancy_still_work_for_the_first_client(self):
        owner = self.site.as_user("owner", "owner-pass-12345")
        tok = self.j(owner, "POST", "/api/tokens", {"name": "old"})[1]["token"]
        self.assertTrue(tok.startswith("ftz_globlexus."))
        legacy = "ftz_" + tok.split(".", 1)[1]                                           # the old format had no company code
        con = db.connect_tenant({"store": "@default"})
        import hashlib
        con.execute("UPDATE api_tokens SET token_hash=?", (hashlib.sha256(legacy.encode()).hexdigest(),))
        con.commit()
        con.close()
        self.assertEqual(self.site.as_user("nobody", "x").call("GET", "/api/parts", headers={"Authorization": f"Bearer {legacy}"})[0], 200)


class TestAccountActivity(TenantCase):
    def test_signins_and_user_changes_are_logged_per_client(self):
        oid, acme = self.new_client("acme")
        _, bravo = self.new_client("bravo")
        uid = self.add_user(acme, "clerk", "user")
        self.j(acme, "POST", f"/api/users/{uid}/disable")
        log = self.j(acme, "GET", "/api/account-audit")[1]
        self.assertTrue({"login", "create", "disable"} <= {a["action"] for a in log}, log)
        self.assertNotIn("bravoadmin", json.dumps(log))                                   # another client's events never show
        self.assertEqual(self.j(self.roles_user(acme), "GET", "/api/account-audit")[0], 403)

    def roles_user(self, admin):
        self.add_user(admin, "plain", "user")
        return self.site.as_user("plain", PW, org="acme")


class TestMigrationFromSingleDatabase(unittest.TestCase):
    """An installation made before multi-tenancy: accounts inside the business database."""
    def test_existing_accounts_move_to_the_platform_and_keep_working(self):
        d = tempfile.mkdtemp()
        old = {k: os.environ.get(k) for k in ("FTZ_DB", "FTZ_PLATFORM_DB", "FTZ_TENANT_DIR")}
        os.environ["FTZ_DB"] = os.path.join(d, "legacy.db")
        os.environ.pop("FTZ_PLATFORM_DB", None)
        os.environ.pop("FTZ_TENANT_DIR", None)
        try:
            con = db.connect()
            db.init(con)                                                                # the old layout: everything in one database
            auth.create_user(con, "boss", "Old-password-2026!x", "boss@example.com", role="admin", check_policy=False)
            auth.create_user(con, "temp", "Old-password-2026!x", None, role="user", check_policy=False)
            con.execute("INSERT INTO zones(zone_no,name) VALUES('FTZ 1','Kept zone')")
            con.commit()
            con.close()
            p = db.connect_platform()
            notes = tenancy.bootstrap(p)
            self.assertTrue(any("moved 2 existing user" in n for n in notes), notes)
            org = tenancy.get_org_by_slug(p, "globlexus")
            self.assertEqual(org["store"], "@default")
            scope = auth.login_scope(p, "boss", "")
            self.assertEqual(scope, ("org", org["id"]))
            self.assertIsNotNone(auth.authenticate(p, "boss", "Old-password-2026!x", scope))
            t = db.connect_tenant(org)
            self.assertEqual([r["name"] for r in t.execute("SELECT name FROM zones").fetchall()], ["Kept zone"])     # business data stayed put
            t.close()
            tenancy.bootstrap(p)
            self.assertEqual(len(auth.list_users(p, org["id"])), 2)                                                  # running it again copies nothing twice
            p.close()
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


if __name__ == "__main__":
    unittest.main()
