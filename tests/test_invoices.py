"""Invoices: arithmetic, numbering, locking after issue, payments, voiding, permissions, printing, both back ends."""
import os
import unittest
from datetime import date, timedelta

os.environ.setdefault("FTZ_PBKDF2_ITER", "1000")

from ftz import db, invoices
from ftz.service import ApiError
from tests import test_hardening as hard
from tests.test_ftz import Base


def inv(**kw):
    d = {"bill_to_name": "Acme Co", "invoice_date": "2026-12-10", "lines": [{"description": "Widgets", "qty": 3, "unit_price": 19.99}]}
    d.update(kw)
    return d


class TestInvoices(Base):
    def setUp(self):
        super().setUp()
        self.s.inv_save_profile({"company": "Globlexus Inc", "address": "10 Dock Rd", "payment_info": "Wire: 123", "tax_rate": "0"})

    def refused(self, sql, args=(), msg=None):
        """A database safeguard must refuse this statement (a savepoint keeps PostgreSQL's transaction usable afterwards)."""
        self.con.execute("SAVEPOINT g")
        with self.assertRaises(db.INTEGRITY_ERRORS, msg=msg or sql):
            self.con.execute(sql, args)
        self.con.execute("ROLLBACK TO g")

    def issued(self, **kw):
        return self.s.inv_action(self.s.inv_save(inv(**kw))["id"], "issue")

    def test_amounts_use_exact_decimal_rounding(self):
        i = self.s.inv_save(inv(lines=[{"description": "A", "qty": 3, "unit_price": 19.99}, {"description": "B", "qty": 0.5, "unit_price": 0.0125}],
                                discount=1, shipping=5, tax_rate=8.25))
        self.assertEqual([l["amount"] for l in i["lines"]], [59.97, 0.01])
        self.assertEqual((i["subtotal"], i["tax"], i["total"]), (59.98, 4.87, 68.85))
        self.assertEqual(i["due_date"], "2027-01-09")                       # net 30 from the invoice date
        self.assertEqual(i["display_no"], f"DRAFT-{i['id']}")
        self.assertIsNone(i["inv_no"])

    def test_validation(self):
        for bad, why in ((dict(bill_to_name=""), "customer"), (dict(lines=[]), "lines"), (dict(invoice_date="12/10/2026"), "date"),
                         (dict(due_date="2026-01-01"), "due before invoice"), (dict(terms="net_99"), "terms"), (dict(currency="XYZ"), "currency"),
                         (dict(lines=[{"description": "", "qty": 1, "unit_price": 1}]), "description"),
                         (dict(lines=[{"description": "a", "qty": 0, "unit_price": 1}]), "qty"),
                         (dict(lines=[{"description": "a", "qty": 1, "unit_price": -1}]), "price"),
                         (dict(lines=[{"description": "a", "qty": 1, "unit_price": 1, "lot_id": 999}]), "lot"),
                         (dict(discount=1000), "discount over subtotal"), (dict(tax_rate=101), "tax"), (dict(shipping=-1), "shipping"),
                         (dict(customer_id=999), "customer id"), (dict(bill_to_email="nope"), "email")):
            with self.assertRaises(ApiError, msg=why):
                self.s.inv_save(inv(**bad))

    def test_numbers_are_sequential_and_start_only_when_issued(self):
        a, b = self.issued(), self.issued()
        yr = date.today().year
        self.assertEqual((a["inv_no"], b["inv_no"]), (f"INV-{yr}-0001", f"INV-{yr}-0002"))
        self.assertEqual(a["seller_name"], "Globlexus Inc")                  # company details are copied onto the invoice
        self.s.inv_save_profile({"company": "Renamed Ltd"})
        self.assertEqual(self.s.inv_get(a["id"])["seller_name"], "Globlexus Inc")   # and do not follow later changes

    def test_cannot_issue_without_company_details(self):
        self.con.execute("DELETE FROM invoice_profile")
        d = self.s.inv_save(inv())
        with self.assertRaises(ApiError):
            self.s.inv_action(d["id"], "issue")

    def test_issued_invoice_is_locked_in_the_service_and_the_database(self):
        i = self.issued()
        with self.assertRaises(ApiError):
            self.s.inv_save(inv(bill_to_name="Someone else"), i["id"])
        with self.assertRaises(ApiError):
            self.s.inv_action(i["id"], "delete")
        for sql in ("UPDATE invoices SET total=1 WHERE id=?", "UPDATE invoices SET bill_to_name='X' WHERE id=?", "UPDATE invoices SET status='draft' WHERE id=?",
                    "DELETE FROM invoices WHERE id=?", "DELETE FROM invoice_lines WHERE invoice_id=?", "UPDATE invoice_lines SET qty=99 WHERE invoice_id=?"):
            self.refused(sql, (i["id"],))
        self.refused("INSERT INTO invoice_lines(invoice_id,line_no,description,qty,unit_price,amount) VALUES(?,9,'x',1,1,1)", (i["id"],))

    def test_draft_can_be_edited_and_deleted(self):
        d = self.s.inv_save(inv())
        d2 = self.s.inv_save(inv(lines=[{"description": "Only this", "qty": 1, "unit_price": 5}]), d["id"])
        self.assertEqual([l["description"] for l in d2["lines"]], ["Only this"])
        self.assertEqual(self.s.inv_action(d["id"], "delete"), {"deleted": True})
        self.assertEqual(self.s.inv_list(), [])

    def test_payments_part_then_full_and_overpayment_refused(self):
        i = self.issued()                                                    # total 59.97
        p = self.s.inv_action(i["id"], "pay", {"amount": 20, "paid_date": "2026-12-11", "payment_ref": "chk 1"})
        self.assertEqual((p["status"], p["amount_paid"], p["balance"]), ("issued", 20, 39.97))
        with self.assertRaises(ApiError):
            self.s.inv_action(i["id"], "pay", {"amount": 40})
        with self.assertRaises(ApiError):
            self.s.inv_action(i["id"], "void", {"reason": "x"})              # money has been received
        p = self.s.inv_action(i["id"], "pay", {"amount": 39.97})
        self.assertEqual((p["status"], p["balance"]), ("paid", 0))
        with self.assertRaises(ApiError):
            self.s.inv_action(i["id"], "pay", {"amount": 1})
        self.refused("UPDATE invoices SET amount_paid=0 WHERE id=?", (i["id"],))   # a paid invoice cannot be quietly un-paid

    def test_void_needs_a_reason_and_copy_makes_a_fresh_draft(self):
        i = self.issued()
        with self.assertRaises(ApiError):
            self.s.inv_action(i["id"], "void", {})
        v = self.s.inv_action(i["id"], "void", {"reason": "wrong price"})
        self.assertEqual((v["status"], v["balance"]), ("void", 0))
        c = self.s.inv_action(i["id"], "copy")
        self.assertEqual((c["status"], c["inv_no"], len(c["lines"]), c["bill_to_name"]), ("draft", None, 1, "Acme Co"))
        self.assertEqual(self.s.inv_action(c["id"], "issue")["inv_no"][-4:], "0002")   # the voided number is never reused

    def test_overdue_and_filters(self):
        old = (date.today() - timedelta(days=45)).isoformat()
        late = self.issued(invoice_date=old, terms="net_15")
        self.issued(invoice_date=date.today().isoformat())
        self.s.inv_save(inv(bill_to_name="Zed Draft"))
        self.assertTrue(self.s.inv_get(late["id"])["overdue"])
        self.assertEqual([x["id"] for x in self.s.inv_list("overdue")], [late["id"]])
        self.assertEqual(len(self.s.inv_list("issued")), 2)
        self.assertEqual([x["bill_to_name"] for x in self.s.inv_list(q="zed")], ["Zed Draft"])

    def test_lot_lines_carry_the_lot_and_warn_when_overbilled(self):
        lot = self.lot()                                                    # 100 on hand
        d = self.s.inv_save(inv(lines=[{"description": "From stock", "qty": 120, "unit_price": 2, "lot_id": lot["id"]}]))
        self.assertEqual(d["lines"][0]["lot_no"], lot["lot_no"])
        self.assertEqual(len(d["warnings"]), 1)
        d = self.s.inv_save(inv(lines=[{"description": "From stock", "qty": 40, "unit_price": 2, "lot_id": lot["id"]}]), d["id"])
        self.assertEqual(d["warnings"], [])
        self.assertEqual(self.s.list_lots()[0]["qty_on_hand"], 100)         # invoicing never moves stock

    def test_everything_is_audited(self):
        i = self.issued()
        self.s.inv_action(i["id"], "pay", {"amount": 10})
        acts = [a["action"] for a in self.s.audit_log() if a["entity"] == "invoice"]
        self.assertEqual(acts[:3], ["payment", "issue", "save"])

    def test_printed_invoice_escapes_and_shows_the_figures(self):
        i = self.issued(bill_to_name="<script>alert(1)</script> & Co", notes="Thanks <b>")
        html = invoices.print_html(self.s.inv_get(i["id"]))
        self.assertNotIn("<script>alert", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; Co", html)
        for want in (i["inv_no"], "Globlexus Inc", "Wire: 123", "$59.97", "Balance due"):
            self.assertIn(want, html)


class TestInvoiceSite(hard.SiteCase):
    def test_print_page_exports_and_script_are_served(self):
        s = self.start()
        s.login("owner", "owner-pass-12345")
        self.assertEqual(s.call("PUT", "/api/invoices/profile", {"company": "Globlexus Inc"})[0], 200)
        self.assertEqual(s.call("POST", "/api/invoices", inv())[0], 200)
        st, body, r = s.call("GET", "/print/invoice/1")
        page = body.decode()
        self.assertEqual(st, 200)
        self.assertIn("Acme Co", page)
        self.assertNotIn("__NONCE__", page)
        self.assertIn("script-src 'nonce-", r.getheader("Content-Security-Policy"))
        self.assertEqual(s.call("GET", "/api/invoices/99")[0], 404)
        self.assertEqual(s.call("GET", "/export/invoices.csv")[0], 200)
        self.assertEqual(s.call("GET", "/invoices.js")[0], 200)
        s.cookie = None
        self.assertEqual(s.call("GET", "/invoices.js")[0], 401)               # the screen's code is for signed-in people only
        self.assertEqual(s.call("GET", "/print/invoice/1")[0], 302)

    def test_roles(self):
        s = self.start()
        s.login("owner", "owner-pass-12345")
        for name, role in (("clerk1", "user"), ("auditor1", "auditor")):
            self.assertEqual(s.call("POST", "/api/users", {"username": name, "password": "Audit-pass-2026!", "role": role})[0], 200)
        self.assertEqual(s.call("PUT", "/api/invoices/profile", {"company": "Globlexus Inc"})[0], 200)
        s.cookie = None
        s.login("clerk1", "Audit-pass-2026!")
        self.assertEqual(s.call("POST", "/api/invoices", inv())[0], 200)                       # staff can invoice
        self.assertEqual(s.call("PUT", "/api/invoices/profile", {"company": "Evil Ltd"})[0], 403)   # but not change the company details
        s.cookie = None
        s.login("auditor1", "Audit-pass-2026!")
        self.assertEqual(s.call("GET", "/api/invoices")[0], 200)
        self.assertEqual(s.call("POST", "/api/invoices", inv())[0], 403)
        self.assertEqual(s.call("POST", "/api/invoices/1/issue")[0], 403)


if __name__ == "__main__":
    unittest.main()
