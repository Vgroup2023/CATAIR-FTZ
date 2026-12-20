"""Appendix P (CBP's FTZ error codes) and the envelope source: the table is complete, agrees with the response scenarios, and reaches the screens."""
import os
import unittest

os.environ.setdefault("FTZ_PBKDF2_ITER", "1000")

from edi_gateway.batch import build_batch
from edi_gateway.simulator import CbpSimulator
from ftz import appendix_p, catair, catair_fz
from tests.test_catair import filing
from tests.test_ftz import Base


def nf_for(scenario):
    res = catair.compile_filing(filing())
    lines = [x["text"] for x in res["records"]]
    import hashlib
    job = {"records": lines, "kind": "FT", "sha256": hashlib.sha256(catair.render_file(lines, None, None, "\n").encode()).hexdigest(),
           "profile": {"site_code": "5301", "sender_id": "ABC", "office_code": "", "filer_code": "ZZZ", "port_code": "5301"}}
    sim = CbpSimulator([scenario])
    sim.receive(build_batch(job, "abc123"))
    return sim.responses[0]["text"]


class TestTable(unittest.TestCase):
    def test_the_table_is_the_published_one(self):
        self.assertEqual((appendix_p.SOURCE["version"], appendix_p.SOURCE["date"], appendix_p.SOURCE["pub"]), ("2.4", "July 2026", "0875-0419"))
        self.assertEqual(len(appendix_p.SOURCE["sha256"]), 64)
        self.assertGreaterEqual(len(appendix_p.CODES), 200)
        for code, (name, desc) in appendix_p.CODES.items():
            self.assertRegex(code, r"^[0-9][0-9A-Z]{2}$")
            self.assertTrue(name, code)
        self.assertEqual(appendix_p.lookup("237")["name"], "POST ADMISSION CORRECTION NOT ALLOWED")
        self.assertEqual(appendix_p.lookup(" 028 ")["name"], "FIRMS CODE NOT ON FILE")
        self.assertIsNone(appendix_p.lookup("ZZZ"))
        self.assertIsNone(appendix_p.lookup(""))

    def test_every_code_in_our_response_scenarios_is_in_the_appendix(self):
        for (disp, mtype, code), (text, outcome) in catair_fz.NF_SCENARIOS.items():
            if code:
                self.assertIn(code, appendix_p.CODES, f"{disp}/{mtype}/{code}: {text}")

    def test_the_spec_names_all_three_sources(self):
        self.assertEqual(catair.SOURCE["appendix_p"]["version"], "2.4")
        self.assertEqual(catair.SOURCE["envelope"]["version"], "21")
        self.assertEqual(catair.SOURCE["ft"]["version"], "3.1.3")

    def test_envelope_uses_the_current_field_names(self):
        labels = " | ".join(f["label"] for rid in "BY" for f in catair.ENVELOPE[rid])
        for want in ("Processing Filer Code", "Preparer District/Port Code", "Preparer Filer Code", "Preparer Office Code", "Preparer Indicator"):
            self.assertIn(want, labels)
        self.assertNotIn("Remote", labels)


class TestDecoding(unittest.TestCase):
    def test_rejection_codes_come_with_cbps_own_explanation(self):
        out = catair_fz.parse_output(nf_for("reject:004,028"), "nf")
        r = out["results"][0]
        self.assertEqual(r["outcome"], "rejected")
        codes = [(m["code"], m["name"]) for m in r["messages"]]
        self.assertEqual(codes[:2], [("004", "INVALID ZONE ID"), ("028", "FIRMS CODE NOT ON FILE")])
        self.assertIn("Zone ID equal spaces", r["messages"][0]["meaning"])
        self.assertIn("004 INVALID ZONE ID", r["summary"])
        self.assertIn("more error code(s): 028", r["summary"])
        self.assertNotIn("082", r["summary"].split("more error")[-1])             # the generic 'rejected' message is not listed as another error

    def test_acceptances_are_not_dressed_up_with_error_text(self):
        r = catair_fz.parse_output(nf_for("accept"), "nf")["results"][0]
        self.assertEqual(r["outcome"], "accepted")
        self.assertEqual([m["meaning"] for m in r["messages"]], [""])

    def test_unknown_codes_are_shown_as_sent(self):
        text = nf_for("reject:ZZ9")
        r = catair_fz.parse_output(text, "nf")["results"][0]
        self.assertEqual(r["outcome"], "rejected")
        self.assertEqual(r["messages"][0]["meaning"], "")


class TestStored(Base):
    def test_a_recorded_rejection_keeps_the_explanation(self):
        self.s.set_settings({"abi_site_code": "5301", "abi_sender_id": "abc", "abi_filer_code": "zzz", "abi_port_code": "5301"})
        f = self.s.ft_save({"data": filing()})
        out = self.s.ft_response({"text": nf_for("reject:004"), "filing_id": f["id"]})
        self.assertEqual(out["results"][0]["outcome"], "rejected")
        saved = self.s.ft_responses(f["id"])[0]
        self.assertIn("INVALID ZONE ID", saved["summary"])
        self.assertEqual(self.s.ft_get(f["id"])["status"], "rejected")


if __name__ == "__main__":
    unittest.main()
