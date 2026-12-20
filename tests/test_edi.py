"""Electronic filing, app side: the outbox, CERT / PRODUCTION switch, duplicate protection, retries, permissions, client separation."""
import os
import unittest

os.environ.setdefault("FTZ_PBKDF2_ITER", "1000")

from ftz import edi
from ftz.service import ApiError
from tests.test_catair import filing
from tests.test_ftz import Base
from tests.test_tenancy import PW, TenantCase


class EdiBase(Base):
    def setUp(self):
        super().setUp()
        self.s.set_settings({"abi_site_code": "5301", "abi_sender_id": "abc", "abi_filer_code": "zzz", "abi_port_code": "5301", "abi_service_center": "Example VAN"})
        os.environ.pop(edi.KILL_ENV, None)

    def tearDown(self):
        os.environ.pop(edi.KILL_ENV, None)

    def ready(self, **kw):
        f = self.s.ft_save({"data": filing(**kw)})
        self.assertEqual(f["status"], "ready", f["check"]["errors"])
        return f["id"]

    def err(self, fn, *a):
        with self.assertRaises(ApiError) as c:
            fn(*a)
        return str(c.exception)


class TestSwitch(EdiBase):
    def test_off_by_default_and_nothing_can_be_queued(self):
        self.assertEqual(self.s.edi_state()["mode"], "off")
        self.assertIn("switched off", self.err(self.s.edi_transmit, self.ready(), {}))

    def test_cert_needs_a_complete_profile(self):
        self.s.set_settings({"abi_service_center": ""})
        self.assertIn("Service center", self.err(self.s.edi_set_mode, {"mode": "cert"}))
        self.s.set_settings({"abi_service_center": "Example VAN"})
        self.assertEqual(self.s.edi_set_mode({"mode": "cert"})["mode"], "cert")

    def test_production_needs_filer_code_and_signoff_and_is_recorded(self):
        self.assertIn("filer code", self.err(self.s.edi_set_mode, {"mode": "prod", "signoff_ref": "CBP-1"}))
        self.assertIn("sign-off", self.err(self.s.edi_set_mode, {"mode": "prod", "confirm_filer": "zzz"}))
        st = self.s.edi_set_mode({"mode": "prod", "confirm_filer": "zzz", "signoff_ref": "CBP-2026-77"})
        self.assertEqual((st["mode"], st["prod_ref"], bool(st["prod_by"]), bool(st["prod_at"])), ("prod", "CBP-2026-77", True, True))
        self.assertTrue(any(a["action"] == "edi_mode" for a in self.s.audit_log()))

    def test_the_generic_settings_call_cannot_flip_the_switch(self):
        self.assertIn("Electronic filing", self.err(self.s.set_settings, {"edi_mode": "prod"}))
        self.assertEqual(self.s.edi_state()["mode"], "off")

    def test_bad_mode(self):
        self.assertIn("mode must be", self.err(self.s.edi_set_mode, {"mode": "live"}))


class TestTransmit(EdiBase):
    def setUp(self):
        super().setUp()
        self.s.edi_set_mode({"mode": "cert"})

    def test_queues_one_job_with_the_exact_records_and_never_touches_the_filing(self):
        fid = self.ready()
        job = self.s.edi_transmit(fid, {})
        self.assertEqual((job["status"], job["env"], job["filing_id"]), ("queued", "CERT", fid))
        body = self.con.execute("SELECT body, sha256, direction FROM ft_transmissions WHERE outbox_id=?", (job["id"],)).fetchone()
        self.assertTrue(all(len(x) == 80 for x in body[0].split("\n")))
        self.assertEqual((body[1], body[2]), (job["sha256"], "out"))
        self.assertNotIn("password", body[0].lower())
        self.assertEqual(self.s.ft_get(fid)["status"], "ready")
        self.assertTrue(any(a["action"] == "transmit_queued" for a in self.s.audit_log()))

    def test_pressing_twice_returns_the_same_job(self):
        fid = self.ready()
        a, b = self.s.edi_transmit(fid, {}), self.s.edi_transmit(fid, {})
        self.assertEqual((a["id"], b.get("duplicate")), (b["id"], True))
        self.assertEqual(len(self.s.edi_outbox()), 1)

    def test_invalid_filings_are_refused(self):
        bad = self.s.ft_save({"data": filing(header={"zone_id": "1"})})
        self.assertIn("Fix these", self.err(self.s.edi_transmit, bad["id"], {}))

    def test_production_needs_the_filer_code_each_time(self):
        self.s.edi_set_mode({"mode": "prod", "confirm_filer": "zzz", "signoff_ref": "CBP-1"})
        fid = self.ready()
        self.assertIn("filer code", self.err(self.s.edi_transmit, fid, {}))
        self.assertIn("filer code", self.err(self.s.edi_transmit, fid, {"confirm_filer": "abc"}))
        self.assertEqual(self.s.edi_transmit(fid, {"confirm_filer": "zzz"})["env"], "PROD")

    def test_cert_and_production_jobs_are_separate(self):
        fid = self.ready()
        cert = self.s.edi_transmit(fid, {})
        self.s.edi_set_mode({"mode": "prod", "confirm_filer": "zzz", "signoff_ref": "CBP-1"})
        prod = self.s.edi_transmit(fid, {"confirm_filer": "zzz"})
        self.assertNotEqual(cert["id"], prod["id"])
        self.assertEqual((cert["env"], prod["env"]), ("CERT", "PROD"))

    def test_kill_switch_and_switching_off_stop_new_jobs(self):
        fid = self.ready()
        os.environ[edi.KILL_ENV] = "1"
        self.assertIn("paused", self.err(self.s.edi_transmit, fid, {}))
        self.assertTrue(self.s.edi_state()["killed"])
        os.environ.pop(edi.KILL_ENV)
        self.s.edi_set_mode({"mode": "off"})
        self.assertIn("switched off", self.err(self.s.edi_transmit, fid, {}))

    def test_cancel_only_before_the_gateway_collects_it(self):
        job = self.s.edi_transmit(self.ready(), {})
        self.assertEqual(self.s.edi_cancel(job["id"])["status"], "canceled")
        self.assertIn("not been collected", self.err(self.s.edi_cancel, job["id"]))
        j2 = self.s.edi_retry(job["id"], {})
        self.assertEqual(j2["status"], "queued")
        self.assertNotEqual(j2["id"], job["id"])
        self.con.execute("UPDATE ft_outbox SET leased_by='gw', leased_until='2999-01-01' WHERE id=?", (j2["id"],))
        self.assertIn("not been collected", self.err(self.s.edi_cancel, j2["id"]))

    def test_retry_rules(self):
        fid = self.ready()
        job = self.s.edi_transmit(fid, {})
        self.assertIn("Only a rejected", self.err(self.s.edi_retry, job["id"], {}))           # still queued
        self.con.execute("UPDATE ft_outbox SET status='nak', last_error='bad' WHERE id=?", (job["id"],))
        again = self.s.edi_retry(job["id"], {})
        self.assertEqual(again["status"], "queued")
        self.con.execute("UPDATE ft_outbox SET status='sent' WHERE id=?", (again["id"],))
        self.assertIn("NOT received", self.err(self.s.edi_retry, again["id"], {}))             # ambiguous: needs an explicit confirmation
        third = self.s.edi_retry(again["id"], {"confirm_not_received": True})
        self.assertEqual(third["status"], "queued")
        self.assertEqual(self.con.execute("SELECT status FROM ft_outbox WHERE id=?", (again["id"],)).fetchone()[0], "failed")

    def test_acknowledged_records_are_not_sent_twice(self):
        fid = self.ready()
        job = self.s.edi_transmit(fid, {})
        self.con.execute("UPDATE ft_outbox SET status='acked' WHERE id=?", (job["id"],))
        self.assertIn("already sent and acknowledged", self.err(self.s.edi_transmit, fid, {}))

    def test_a_sent_job_with_no_answer_is_flagged_after_an_hour(self):
        job = self.s.edi_transmit(self.ready(), {})
        self.con.execute("UPDATE ft_outbox SET status='sent', sent_at='2000-01-01T00:00:00' WHERE id=?", (job["id"],))
        self.assertEqual(self.s.edi_state()["stale_sent"], 1)

    def test_the_outbox_lists_by_filing(self):
        a = self.ready()
        self.s.edi_transmit(a, {})
        self.assertEqual(len(self.s.edi_outbox(a)), 1)
        self.assertEqual(len(self.s.edi_outbox(a + 999)), 0)


class TestHttp(TenantCase):
    def setUp(self):
        super().setUp()
        os.environ.pop(edi.KILL_ENV, None)
        self.cid, self.admin = self.new_client("acme")
        self.j(self.admin, "PUT", "/api/settings", {"abi_site_code": "5301", "abi_sender_id": "abc", "abi_filer_code": "zzz", "abi_port_code": "5301", "abi_service_center": "VAN"})
        self.roles = {}
        for r in ("compliance", "warehouse", "auditor", "accounts"):
            self.add_user(self.admin, r + "1", r)
            self.roles[r] = self.site.as_user(r + "1", PW, org="acme")

    def test_who_may_do_what(self):
        st, _ = self.j(self.admin, "POST", "/api/edi/mode", {"mode": "cert"})
        self.assertEqual(st, 200)
        self.assertEqual(self.j(self.roles["compliance"], "GET", "/api/edi")[1]["mode"], "cert")
        self.assertEqual(self.j(self.roles["auditor"], "GET", "/api/edi")[0], 200)
        for who in ("compliance", "warehouse", "auditor", "accounts"):                      # only admin changes the mode
            self.assertEqual(self.j(self.roles[who], "POST", "/api/edi/mode", {"mode": "off"})[0], 403, who)
        for who in ("warehouse", "accounts"):                                              # CATAIR is not theirs
            self.assertEqual(self.j(self.roles[who], "GET", "/api/edi")[0], 403, who)
            self.assertEqual(self.j(self.roles[who], "POST", "/api/ft/1/transmit", {})[0], 403, who)
        self.assertEqual(self.j(self.roles["auditor"], "POST", "/api/ft/1/transmit", {})[0], 403)
        self.assertEqual(self.j(self.roles["auditor"], "POST", "/api/edi/outbox/1/cancel")[0], 403)
        self.assertNotEqual(self.j(self.roles["compliance"], "POST", "/api/ft/1/transmit", {})[0], 403)

    def test_the_basic_plan_has_no_electronic_filing(self):
        _, starter = self.new_client("tiny", plan="starter")
        self.assertEqual(self.j(starter, "GET", "/api/edi")[0], 402)

    def test_each_client_has_its_own_outbox_and_switch(self):
        self.j(self.admin, "POST", "/api/edi/mode", {"mode": "cert"})
        _, other = self.new_client("bravo")
        self.assertEqual(self.j(other, "GET", "/api/edi")[1]["mode"], "off")
        self.assertEqual(self.j(other, "GET", "/api/edi/outbox")[1], [])

    def test_a_platform_account_cannot_reach_it(self):
        self.assertIn(self.j(self.vendor, "GET", "/api/edi")[0], (401, 403))


if __name__ == "__main__":
    unittest.main()
