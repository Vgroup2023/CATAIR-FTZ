"""The EDI gateway end to end, offline: app doorway, leasing, the loopback transport, the CBP simulator, retries, unknown outcomes, separation."""
import hashlib
import os
import tempfile
import unittest

os.environ.setdefault("FTZ_PBKDF2_ITER", "1000")

from edi_gateway.batch import BatchError, build_batch
from edi_gateway.client import AppClient, AppError
from edi_gateway.credentials import Credentials, MissingCredential
from edi_gateway.runner import Gateway, Journal
from edi_gateway.simulator import CbpSimulator
from edi_gateway.transports import ConfigError, Loopback, make_transport
from ftz import catair, catair_fz, db, tenancy
from tests.test_catair import filing
from tests.test_tenancy import TenantCase

TOKEN = "g" * 40
CREDS = {"acme": {"abi_password": "abc123"}, "bravo": {"abi_password": "xyz789"}}
PROFILE = {"abi_site_code": "5301", "abi_sender_id": "abc", "abi_filer_code": "zzz", "abi_port_code": "5301", "abi_service_center": "Example VAN"}


class GwCase(TenantCase):
    def setUp(self):
        super().setUp()
        os.environ["FTZ_GATEWAY_TOKEN"] = TOKEN
        for k in ("FTZ_EDI_KILL", "FTZ_GATEWAY_PAUSED"):
            os.environ.pop(k, None)
        self.sim = CbpSimulator()
        self.app = AppClient(f"http://127.0.0.1:{self.site.port}", TOKEN, "gw-test")

    def tearDown(self):
        for k in ("FTZ_GATEWAY_TOKEN", "FTZ_EDI_KILL", "FTZ_GATEWAY_PAUSED"):
            os.environ.pop(k, None)
        super().tearDown()

    def client_admin(self, slug, mode="cert"):
        _, admin = self.new_client(slug)
        self.assertEqual(self.j(admin, "PUT", "/api/settings", PROFILE)[0], 200)
        if mode:
            body = {"mode": mode, **({"confirm_filer": "zzz", "signoff_ref": "CBP-REF-1"} if mode == "prod" else {})}
            self.assertEqual(self.j(admin, "POST", "/api/edi/mode", body)[0], 200)
        return admin

    def queue(self, admin, **kw):
        st, f = self.j(admin, "POST", "/api/ft", {"data": filing(**kw)})
        self.assertEqual((st, f["status"]), (200, "ready"), f)
        st, job = self.j(admin, "POST", f"/api/ft/{f['id']}/transmit", {"confirm_filer": "zzz"})
        self.assertEqual(st, 200, job)
        return f["id"], job["id"]

    def gateway(self, creds=None, faults=None, **kw):
        return Gateway(self.app, Loopback(self.sim, faults), Credentials(CREDS if creds is None else creds), **kw)

    def outbox(self, admin):
        return {r["id"]: r for r in self.j(admin, "GET", "/api/edi/outbox")[1]}

    def filing_status(self, admin, fid):
        return self.j(admin, "GET", f"/api/ft/{fid}")[1]["status"]

    def tcon(self, slug):
        p = db.connect_platform()
        try:
            return db.connect_tenant(tenancy.get_org_by_slug(p, slug))
        finally:
            p.close()


class TestDoorway(GwCase):
    def test_off_without_a_server_token_and_closed_to_everyone_else(self):
        os.environ.pop("FTZ_GATEWAY_TOKEN")
        self.assertEqual(self.site.call("GET", "/api/gateway/ping")[0], 404)
        os.environ["FTZ_GATEWAY_TOKEN"] = "short"
        self.assertEqual(self.site.call("GET", "/api/gateway/ping", headers={"Authorization": "Bearer short"})[0], 404)   # too short to be a credential
        os.environ["FTZ_GATEWAY_TOKEN"] = TOKEN
        self.assertEqual(self.site.call("GET", "/api/gateway/ping")[0], 401)
        self.assertEqual(self.site.call("GET", "/api/gateway/ping", headers={"Authorization": "Bearer " + "h" * 40})[0], 401)
        self.assertTrue(self.app.ping()["ok"])

    def test_a_signed_in_user_is_not_a_gateway(self):
        admin = self.client_admin("acme")
        self.assertEqual(admin.call("GET", "/api/gateway/jobs")[0], 401)
        self.assertEqual(self.vendor.call("GET", "/api/gateway/jobs")[0], 401)

    def test_the_gateway_credential_opens_nothing_else(self):
        self.assertEqual(self.site.call("GET", "/api/ft", headers={"Authorization": "Bearer " + TOKEN})[0], 401)
        self.assertEqual(self.site.call("GET", "/api/lookups", headers={"Authorization": "Bearer " + TOKEN})[0], 401)


class TestLoop(GwCase):
    def test_accepted_end_to_end(self):
        admin = self.client_admin("acme")
        fid, oid = self.queue(admin)
        stats = self.gateway().run_once()
        self.assertEqual((stats["leased"], stats["acked"], stats["responses"]), (1, 1, 1))
        job = self.outbox(admin)[oid]
        self.assertEqual((job["status"], job["attempts"]), ("acked", 1))
        self.assertTrue(job["batch_ref"].startswith("SIM"))
        self.assertEqual(self.filing_status(admin, fid), "accepted")
        sent = self.sim.received[0]["text"].split("\n")
        self.assertEqual((sent[0][0], sent[1][0], sent[-3][0], sent[-2][0]), ("A", "B", "Y", "Z"))
        self.assertEqual(sent[0][8:14], "ABC123")                                    # the password came from the gateway, upper-cased by the envelope
        self.assertEqual(self.j(admin, "GET", f"/api/ft/{fid}/responses")[1][0]["outcome"], "accepted")
        con = self.tcon("acme")
        dirs = [r[0] for r in con.execute("SELECT direction FROM ft_transmissions ORDER BY id")]
        self.assertEqual(dirs, ["out", "in", "in"])                                   # records out, transport ack in, CBP response in
        dump = repr([tuple(r) for t in ("ft_outbox", "ft_transmissions", "audit", "settings") for r in con.execute(f"SELECT * FROM {t}")]).upper()
        self.assertNotIn("ABC123", dump.replace("ABC12345", ""))                       # the ABI password never reaches the app's database
        self.assertTrue(any(a[0] == "transmit_acked" for a in con.execute("SELECT action FROM audit")))
        con.close()

    def test_nothing_is_picked_up_twice(self):
        admin = self.client_admin("acme")
        self.queue(admin)
        gw = self.gateway()
        self.assertEqual(gw.run_once()["leased"], 1)
        self.assertEqual(gw.run_once()["leased"], 0)
        self.assertEqual(len(self.sim.received), 1)

    def test_cbp_outcomes_move_the_filing(self):
        for scenario, want in (("reject", "rejected"), ("authorize", "authorized"), ("warning", "accepted")):
            admin = self.client_admin("c" + scenario)
            fid, _ = self.queue(admin)
            self.sim.scenarios = [scenario]
            self.gateway(creds={"c" + scenario: {"abi_password": "abc123"}}).run_once()
            self.assertEqual(self.filing_status(admin, fid), want, scenario)

    def test_a_transport_refusal_is_recorded_and_can_be_sent_again(self):
        admin = self.client_admin("acme")
        fid, oid = self.queue(admin)
        stats = self.gateway(creds={"acme": {"abi_password": "AB CD1"}}).run_once()
        self.assertEqual(stats["nak"], 1)
        job = self.outbox(admin)[oid]
        self.assertEqual(job["status"], "nak")
        self.assertIn("password", job["last_error"])
        self.assertEqual(self.filing_status(admin, fid), "ready")                      # no CBP answer, so the filing is untouched
        st, again = self.j(admin, "POST", f"/api/edi/outbox/{oid}/retry", {})
        self.assertEqual((st, again["status"]), (200, "queued"))
        self.assertEqual(self.gateway().run_once()["acked"], 1)
        self.assertEqual(self.filing_status(admin, fid), "accepted")

    def test_connection_failures_back_off_then_succeed_or_give_up(self):
        admin = self.client_admin("acme")
        fid, oid = self.queue(admin)
        gw = self.gateway(faults=["down"])
        self.assertEqual(gw.run_once()["retry"], 1)
        job = self.outbox(admin)[oid]
        self.assertEqual(job["status"], "queued")
        self.assertIn("connection refused", job["last_error"])
        self.assertEqual(gw.run_once()["leased"], 0)                                   # not yet: it waits for its back-off time
        con = self.tcon("acme")
        con.execute("UPDATE ft_outbox SET next_attempt_at='2000-01-01T00:00:00'")
        con.commit()
        con.close()
        self.assertEqual(gw.run_once()["acked"], 1)
        self.assertEqual(self.outbox(admin)[oid]["attempts"], 2)
        self.assertEqual(len(self.sim.received), 1)                                    # sent exactly once
        _, oid2 = self.queue(self.client_admin("bravo"))
        self.assertEqual(self.gateway(faults=["down"], max_attempts=1).run_once()["failed"], 1)

    def test_an_unknown_outcome_is_never_retried_automatically(self):
        admin = self.client_admin("acme")
        fid, oid = self.queue(admin)
        gw = self.gateway(faults=["unknown"])
        self.assertEqual(gw.run_once()["unknown"], 1)
        self.assertTrue(any("outcome unknown" in a for a in gw.alerts))
        self.assertEqual(self.outbox(admin)[oid]["status"], "sent")
        self.assertEqual(gw.run_once()["leased"], 0)
        self.assertEqual(len(self.sim.received), 1)
        self.assertEqual(self.j(admin, "GET", "/api/edi")[1]["counts"]["sent"], 1)
        st, r = self.j(admin, "POST", f"/api/edi/outbox/{oid}/retry", {})
        self.assertEqual(st, 400)                                                      # a person has to confirm it was not received
        self.assertEqual(self.j(admin, "POST", f"/api/edi/outbox/{oid}/retry", {"confirm_not_received": True})[0], 200)

    def test_a_crash_after_sending_leaves_the_job_for_a_person(self):
        admin = self.client_admin("acme")
        _, oid = self.queue(admin)
        gw = self.gateway()
        job = self.app.jobs()["jobs"][0]
        self.app.result("acme", job["id"], "sending")                                 # the gateway said it was sending, then died
        self.assertEqual(gw.run_once()["leased"], 0)
        self.assertEqual(self.outbox(admin)[oid]["status"], "sent")
        self.assertEqual(self.sim.received, [])

    def test_missing_credentials_fail_the_job_without_sending(self):
        admin = self.client_admin("acme")
        _, oid = self.queue(admin)
        gw = self.gateway(creds={})
        self.assertEqual(gw.run_once()["failed"], 1)
        self.assertIn("acme", self.outbox(admin)[oid]["last_error"])
        self.assertEqual(self.sim.received, [])

    def test_the_simulator_never_carries_production(self):
        admin = self.client_admin("acme", mode="prod")
        _, oid = self.queue(admin)
        gw = self.gateway()
        self.assertEqual(gw.run_once()["failed"], 1)
        self.assertIn("cannot carry PROD", self.outbox(admin)[oid]["last_error"])
        self.assertEqual(self.sim.received, [])

    def test_a_job_is_only_handed_out_for_the_environment_switched_on(self):
        admin = self.client_admin("acme", mode="prod")
        self.queue(admin)                                                              # a PROD job
        self.assertEqual(self.j(admin, "POST", "/api/edi/mode", {"mode": "cert"})[0], 200)
        self.assertEqual(self.app.jobs()["jobs"], [])                                  # test mode never sends a production job
        self.assertEqual(self.j(admin, "POST", "/api/edi/mode", {"mode": "off"})[0], 200)
        self.assertEqual(self.app.jobs()["jobs"], [])

    def test_kill_switches(self):
        admin = self.client_admin("acme")
        self.queue(admin)
        os.environ["FTZ_EDI_KILL"] = "1"
        self.assertEqual(self.app.jobs(), {"jobs": [], "paused": True})
        self.assertTrue(self.gateway().run_once()["paused"])
        os.environ.pop("FTZ_EDI_KILL")
        os.environ["FTZ_GATEWAY_PAUSED"] = "1"
        self.assertTrue(self.gateway().run_once()["paused"])
        self.assertEqual(self.sim.received, [])
        os.environ.pop("FTZ_GATEWAY_PAUSED")
        self.assertEqual(self.gateway().run_once()["acked"], 1)

    def test_leases_expire_and_belong_to_one_gateway(self):
        admin = self.client_admin("acme")
        _, oid = self.queue(admin)
        job = self.app.jobs()["jobs"][0]
        other = AppClient(self.app.base, TOKEN, "gw-other")
        self.assertEqual(other.jobs()["jobs"], [])                                     # leased to the first gateway
        with self.assertRaises(AppError) as c:
            other.result("acme", job["id"], "sending")
        self.assertEqual(c.exception.status, 409)
        con = self.tcon("acme")
        con.execute("UPDATE ft_outbox SET leased_until='2000-01-01T00:00:00'")
        con.commit()
        con.close()
        again = other.jobs()["jobs"]
        self.assertEqual((len(again), again[0]["attempts"]), (1, 2))                   # the lease ran out, so another gateway may take it
        with self.assertRaises(AppError):
            self.app.result("acme", job["id"], "sending")                              # and the first one has lost it

    def test_clients_stay_separate(self):
        a, b = self.client_admin("acme"), self.client_admin("bravo")
        fa, oa = self.queue(a)
        fb, ob = self.queue(b)
        jobs = self.app.jobs(limit=10)["jobs"]
        self.assertEqual(sorted(j["company"] for j in jobs), ["acme", "bravo"])
        con = self.tcon("acme")
        con.execute("UPDATE ft_outbox SET leased_by=NULL, leased_until=NULL, status='queued'")
        con.commit()
        con.close()
        con = self.tcon("bravo")
        con.execute("UPDATE ft_outbox SET leased_by=NULL, leased_until=NULL, status='queued'")
        con.commit()
        con.close()
        stats = self.gateway(creds={"acme": CREDS["acme"]}).run_once()                 # no password for bravo
        self.assertEqual((stats["acked"], stats["failed"]), (1, 1))
        self.assertEqual((self.filing_status(a, fa), self.filing_status(b, fb)), ("accepted", "ready"))
        self.assertEqual(self.sim.received[0]["text"].split("\n")[0][8:14], "ABC123")
        self.assertEqual(len(self.sim.received), 1)
        self.assertEqual(len(self.j(b, "GET", "/api/edi/outbox")[1]), 1)
        self.assertEqual(self.outbox(b)[ob]["status"], "failed")

    def test_unreadable_or_unknown_responses_go_to_the_dead_letter_list(self):
        admin = self.client_admin("acme")
        fid, _ = self.queue(admin)
        self.sim.scenarios = ["garbled"]
        gw = self.gateway()
        stats = gw.run_once()
        self.assertEqual((stats["acked"], stats["dead"], stats["responses"]), (1, 1, 0))
        self.assertEqual(len(gw.dead), 1)
        self.assertEqual(self.filing_status(admin, fid), "ready")
        self.assertEqual(self.sim.responses, [])                                       # not handed out again forever
        gw.transport.sim.responses.append({"id": "x1", "ref": "NOPE", "text": "x"})
        self.assertEqual(gw.collect()["dead"], 1)

    def test_a_restart_still_files_a_late_response_correctly(self):
        admin = self.client_admin("acme")
        fid, _ = self.queue(admin)
        path = os.path.join(tempfile.mkdtemp(), "journal.jsonl")
        self.sim.scenarios = ["hold"]
        gw = self.gateway(journal=Journal(path))
        gw.run_once()
        self.assertEqual(self.filing_status(admin, fid), "ready")                      # CBP has not answered yet
        late = [dict(id="late1", ref=self.sim.received[0]["ref"], text="\n".join(self.sim._ft(self.sim.received[0]["text"].split("\n")[2])[1]))]
        self.sim.responses = late
        again = self.gateway(journal=Journal(path))                                    # a new process reads the journal
        self.assertEqual(again.collect()["responses"], 1)
        self.assertEqual(self.filing_status(admin, fid), "accepted")


class TestParts(unittest.TestCase):
    def batch(self, records=None, **kw):
        res = catair.compile_filing(filing())
        lines = [x["text"] for x in res["records"]]
        job = {"records": records or lines, "kind": "FT", "sha256": hashlib.sha256(catair.render_file(lines, None, None, "\n").encode()).hexdigest(),
               "profile": {"site_code": "5301", "sender_id": "ABC", "office_code": "", "filer_code": "ZZZ", "port_code": "5301"}}
        job.update(kw)
        return job, lines

    def test_the_batch_is_built_from_the_apps_records_and_checked(self):
        job, lines = self.batch()
        text = build_batch(job, "abc123")
        self.assertEqual(text.split("\n")[2:2 + len(lines)], lines)
        job["records"] = lines[:-1]
        with self.assertRaises(BatchError):
            build_batch(job, "abc123")
        with self.assertRaises(BatchError):                                            # not 80-character records
            build_batch(dict(job, records=["x" * 79]), "abc123")

    def test_simulator_refuses_malformed_batches(self):
        job, _ = self.batch()
        good = build_batch(job, "abc123")
        sim = CbpSimulator()
        self.assertTrue(sim.receive(good).accepted)
        for label, text in (("short line", good.replace("\n", "\nX", 1)), ("no Z", "\n".join(good.split("\n")[:-2]) + "\n"),
                            ("blank password", good[:8] + "      " + good[14:]), ("empty", "")):
            ack = CbpSimulator().receive(text)
            self.assertFalse(ack.accepted, label)
            self.assertTrue(ack.text.startswith("NAK"), label)

    def test_simulated_responses_are_readable_by_the_apps_own_decoder(self):
        job, _ = self.batch()
        text = build_batch(job, "abc123")
        for scenario, outcome in (("accept", "accepted"), ("warning", "warning"), ("reject", "rejected"), ("authorize", "authorized"), ("paperless", "authorized")):
            sim = CbpSimulator([scenario])
            sim.receive(text)
            out = catair_fz.parse_output(sim.responses[0]["text"], "nf")
            self.assertEqual((out["problems"], out["results"][0]["outcome"], out["results"][0]["admission_number"]), ([], outcome, "000AAA11120ABC12345"), scenario)
        sim = CbpSimulator(["hold"])
        sim.receive(text)
        self.assertEqual(sim.responses, [])

    def test_the_simulator_rejects_a_duplicate_add(self):
        job, _ = self.batch()
        text = build_batch(job, "abc123")
        sim = CbpSimulator()
        sim.receive(text)
        sim.receive(text)
        out = catair_fz.parse_output(sim.responses[1]["text"], "nf")
        self.assertEqual(out["results"][0]["outcome"], "rejected")
        self.assertIn("DUPLICATE", out["results"][0]["summary"])

    def test_fz_transactions_get_fz_answers(self):
        fz = catair_fz.compile_fz({"actions": [{"qualifier": "1", "id_number": "ABC1234567890ZXY123", "action": "A", "received_qty": 460,
                                                 "delivery_code": "FI", "irs": "123-45-6789", "firms": "A123"}]})
        self.assertTrue(fz["ok"], fz["errors"])
        lines = [x["text"] for x in fz["records"]]
        job = {"records": lines, "kind": "FZ", "sha256": hashlib.sha256(catair.render_file(lines, None, None, "\n").encode()).hexdigest(),
               "profile": {"site_code": "5301", "sender_id": "ABC", "office_code": "", "filer_code": "ZZZ", "port_code": "5301"}}
        sim = CbpSimulator()
        self.assertTrue(sim.receive(build_batch(job, "abc123")).accepted)
        out = catair_fz.parse_output(sim.responses[0]["text"], "nf")
        self.assertEqual((out["problems"], out["results"][0]["outcome"]), ([], "accepted"))
        self.assertEqual(out["results"][0]["refs"][0]["id"], "ABC1234567890ZXY123")

    def test_credentials_and_transports(self):
        c = Credentials({"acme": {"abi_password": "secret1"}})
        self.assertEqual(c.password_for("acme"), "secret1")
        self.assertNotIn("secret1", repr(c))
        with self.assertRaises(MissingCredential):
            c.password_for("other")
        with self.assertRaises(ConfigError):
            make_transport("service_center")
        self.assertFalse(make_transport("loopback").supports("PROD"))
        self.assertTrue(make_transport("loopback").supports("CERT"))


if __name__ == "__main__":
    unittest.main()
