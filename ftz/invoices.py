"""Customer invoices for stock sold.

A draft can be edited and deleted freely. Issuing it gives it the next number (INV-2026-0001, gap-free because the number is taken in
the same transaction), copies the seller's details onto it and locks it: from then on only payments can be recorded, or it can be voided
with a reason. The database refuses edits and deletes of issued invoices even if application code has a bug (see TRIGGERS).

An invoice never moves stock. Goods leave the zone through the e214 / entry / in-bond / withdrawal screens, which carry the customs
consequences; the invoice only bills for them. A line can point at a lot so the printed invoice carries the lot, and the screen warns
when the quantity billed is more than is on hand.
"""
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from . import rules
from .common import ApiError, dec, need
from .db import audit, next_no, now, one, rows

TERMS = {"due_on_receipt": ("Due on receipt", 0), "net_15": ("Net 15", 15), "net_30": ("Net 30", 30),
         "net_45": ("Net 45", 45), "net_60": ("Net 60", 60)}
CURRENCIES = ("USD", "CAD", "MXN", "EUR", "GBP")
STATUSES = ("draft", "issued", "paid", "void")
MAX_LINES = 200
CENT = Decimal("0.01")
PROFILE_DEFAULTS = {"company": "", "address": "", "contact": "", "tax_id": "", "payment_info": "", "notes": "", "terms": "net_30", "tax_rate": "0"}
PROFILE_MAX = {"company": 120, "address": 400, "contact": 300, "tax_id": 60, "payment_info": 600, "notes": 800}
LIST_COLS = ("id, inv_no, status, customer_id, bill_to_name, customer_ref, invoice_date, due_date, currency, subtotal, discount, shipping, "
             "tax, total, amount_paid, paid_date, created_by, issued_at")


def cents(x):
    return dec(x).quantize(CENT, ROUND_HALF_UP)


def calc(lines, discount, shipping, tax_rate):
    """Every amount in the invoice, in Decimal: no floating-point drift on a document that is a legal record."""
    sub = sum((cents(dec(l["qty"]) * dec(l["unit_price"])) for l in lines), Decimal("0"))
    disc, ship = cents(discount), cents(shipping)
    need(disc <= sub, "the discount cannot be more than the subtotal")
    base = sub - disc
    tax = cents(base * dec(tax_rate) / Decimal(100))
    return {"subtotal": float(sub), "discount": float(disc), "shipping": float(ship), "tax_rate": float(dec(tax_rate)),
            "tax": float(tax), "total": float(base + tax + ship)}


def _text(d, key, label, maxlen, required=False):
    v = str(d.get(key) or "").strip()
    need(not required or v, f"{label} is required")
    need(len(v) <= maxlen, f"{label} is too long (at most {maxlen} characters)")
    return v or None


class InvoicesMixin:
    # ------------------------------------------------------------ seller profile (company details printed on every invoice)
    def inv_profile(self):
        p = dict(PROFILE_DEFAULTS)
        p.update({r["key"]: r["value"] for r in rows(self.con, "SELECT key, value FROM invoice_profile")})
        return p

    def inv_save_profile(self, d):
        p = self.inv_profile()
        for k in PROFILE_DEFAULTS:
            if k not in d:
                continue
            v = str(d[k] if d[k] is not None else "").strip()
            if k in PROFILE_MAX:
                need(len(v) <= PROFILE_MAX[k], f"{k.replace('_', ' ')} is too long (at most {PROFILE_MAX[k]} characters)")
            elif k == "terms":
                need(v in TERMS, "payment terms are not recognised")
            elif k == "tax_rate":
                r = rules.num(v)
                need(r is not None and 0 <= r <= 100, "the default tax rate must be between 0 and 100")
                v = str(r)
            p[k] = v
        for k, v in p.items():
            self.con.execute("INSERT OR IGNORE INTO invoice_profile(key,value) VALUES(?,?)", (k, v))
            self.con.execute("UPDATE invoice_profile SET value=? WHERE key=?", (v, k))
        audit(self.con, self.user, "update", "invoice_settings", "-", {k: p[k] for k in PROFILE_DEFAULTS if k in d})
        return p

    def inv_spec(self):
        return {"profile": self.inv_profile(), "terms": [[k, v[0]] for k, v in TERMS.items()], "currencies": list(CURRENCIES),
                "customers": rows(self.con, "SELECT id, kind, name, address FROM parties WHERE kind IN ('customer','importer','consignee') ORDER BY name")}

    # ------------------------------------------------------------ reading
    def _inv_money(self, inv):
        inv["balance"] = float(cents(dec(inv["total"]) - dec(inv["amount_paid"]))) if inv["status"] in ("issued", "paid") else 0.0
        inv["overdue"] = bool(inv["status"] == "issued" and inv["balance"] > 0 and inv["due_date"] and inv["due_date"] < date.today().isoformat())
        inv["display_no"] = inv["inv_no"] or f"DRAFT-{inv['id']}"
        return inv

    def inv_list(self, status=None, q=None):
        sql, args = f"SELECT {LIST_COLS} FROM invoices WHERE 1=1", []
        if status in STATUSES or status == "overdue":
            sql += " AND status=?"
            args.append("issued" if status == "overdue" else status)
        if q:
            sql += " AND (LOWER(bill_to_name) LIKE ? OR LOWER(COALESCE(inv_no,'')) LIKE ? OR LOWER(COALESCE(customer_ref,'')) LIKE ?)"
            args += [f"%{str(q).lower()[:60]}%"] * 3
        out = [self._inv_money(i) for i in rows(self.con, sql + " ORDER BY id DESC LIMIT 1000", args)]
        return [i for i in out if i["overdue"]] if status == "overdue" else out

    def inv_get(self, inv_id):
        inv = one(self.con, "SELECT * FROM invoices WHERE id=?", (inv_id,))
        need(inv, "invoice not found", 404)
        inv["lines"] = rows(self.con, """SELECT il.*, l.lot_no, l.zone_status, l.htsus, l.coo, l.qty_on_hand FROM invoice_lines il
                                         LEFT JOIN lots l ON l.id=il.lot_id WHERE il.invoice_id=? ORDER BY il.line_no""", (inv_id,))
        self._inv_money(inv)
        if inv["status"] == "draft":                       # a draft shows today's company details; an issued invoice keeps the ones it was issued with
            p = self.inv_profile()
            inv.update(seller_name=p["company"], seller_address=p["address"], seller_contact=p["contact"], seller_tax_id=p["tax_id"], payment_info=p["payment_info"])
        inv["warnings"] = self._inv_warnings(inv["lines"]) if inv["status"] == "draft" else []
        return inv

    @staticmethod
    def _inv_warnings(lines):
        billed, held = {}, {}
        for l in lines:
            if l["lot_id"]:
                billed[l["lot_id"]] = billed.get(l["lot_id"], 0) + l["qty"]
                held[l["lot_id"]] = (l["lot_no"], l["qty_on_hand"] or 0)
        return [f"Lot {held[i][0]}: {q:g} billed on this invoice, but only {held[i][1]:g} on hand." for i, q in billed.items() if q > held[i][1] + 1e-4]

    # ------------------------------------------------------------ writing
    def _inv_clean(self, d):
        h = {"bill_to_name": _text(d, "bill_to_name", "the customer name", 120, True),
             "bill_to_address": _text(d, "bill_to_address", "the billing address", 400),
             "bill_to_email": _text(d, "bill_to_email", "the customer email", 120),
             "ship_to_address": _text(d, "ship_to_address", "the shipping address", 400),
             "customer_ref": _text(d, "customer_ref", "the customer PO / reference", 80),
             "notes": _text(d, "notes", "the notes", 800)}
        if h["bill_to_email"]:
            need("@" in h["bill_to_email"] and " " not in h["bill_to_email"], "the customer email does not look right")
        cid = d.get("customer_id")
        h["customer_id"] = int(cid) if str(cid or "").isdigit() else None
        if h["customer_id"]:
            need(one(self.con, "SELECT id FROM parties WHERE id=?", (h["customer_id"],)), "that customer does not exist")
        inv_date = d.get("invoice_date") or date.today().isoformat()
        need(rules.parse_date(inv_date), "the invoice date must be a real date (YYYY-MM-DD)")
        terms = d.get("terms") or self.inv_profile()["terms"]
        need(terms in TERMS, "payment terms are not recognised")
        due = d.get("due_date") or rules.add_days(inv_date, TERMS[terms][1])
        need(rules.parse_date(due), "the due date must be a real date (YYYY-MM-DD)")
        need(due >= inv_date, "the due date cannot be before the invoice date")
        cur = str(d.get("currency") or "USD").upper()
        need(cur in CURRENCIES, f"currency must be one of {', '.join(CURRENCIES)}")
        h.update(invoice_date=inv_date, due_date=due, terms=terms, currency=cur)
        raw = d.get("lines") or []
        need(raw, "add at least one line")
        need(len(raw) <= MAX_LINES, f"an invoice can have at most {MAX_LINES} lines")
        lines = []
        for i, ln in enumerate(raw, 1):
            qty, price = rules.num(ln.get("qty")), rules.num(ln.get("unit_price"))
            desc = str(ln.get("description") or "").strip()
            need(desc, f"line {i}: description is required")
            need(len(desc) <= 300, f"line {i}: description is too long (at most 300 characters)")
            need(qty is not None and 0 < qty <= 1e9, f"line {i}: quantity must be more than zero")
            need(price is not None and 0 <= price <= 1e9, f"line {i}: unit price must be zero or more")
            lot = None
            if str(ln.get("lot_id") or "").isdigit():
                lot = one(self.con, "SELECT id, part_no FROM lots WHERE id=?", (int(ln["lot_id"]),))
                need(lot, f"line {i}: that lot does not exist")
            lines.append({"line_no": i, "lot_id": lot["id"] if lot else None, "part_no": (str(ln.get("part_no") or (lot or {}).get("part_no") or "").strip()[:60] or None),
                          "description": desc, "qty": qty, "uom": (str(ln.get("uom") or "").strip()[:12] or "PCS"), "unit_price": price,
                          "amount": float(cents(dec(qty) * dec(price)))})
        disc, ship, rate = rules.num(d.get("discount"), 0), rules.num(d.get("shipping"), 0), rules.num(d.get("tax_rate"), 0)
        need(disc >= 0, "the discount cannot be negative")
        need(ship >= 0, "freight / shipping cannot be negative")
        need(0 <= rate <= 100, "the tax rate must be between 0 and 100")
        h.update(calc(lines, disc, ship, rate))
        return h, lines

    def inv_save(self, d, inv_id=None):
        h, lines = self._inv_clean(d)
        if inv_id:
            cur = one(self.con, "SELECT status FROM invoices WHERE id=?", (inv_id,))
            need(cur, "invoice not found", 404)
            need(cur["status"] == "draft", "only a draft can be edited: an issued invoice is a record. Void it and copy it to a new draft to correct it")
            sets = ", ".join(f"{k}=?" for k in h)
            self.con.execute(f"UPDATE invoices SET {sets}, updated_at=? WHERE id=?", [*h.values(), now(), inv_id])
            self.con.execute("DELETE FROM invoice_lines WHERE invoice_id=?", (inv_id,))
        else:
            h.update(status="draft", created_by=self.user, created_at=now(), updated_at=now())
            cur = self.con.execute(f"INSERT INTO invoices({', '.join(h)}) VALUES({', '.join('?' * len(h))})", list(h.values()))
            inv_id = cur.lastrowid
        for l in lines:
            self.con.execute("INSERT INTO invoice_lines(invoice_id,line_no,lot_id,part_no,description,qty,uom,unit_price,amount) VALUES(?,?,?,?,?,?,?,?,?)",
                             (inv_id, l["line_no"], l["lot_id"], l["part_no"], l["description"], l["qty"], l["uom"], l["unit_price"], l["amount"]))
        audit(self.con, self.user, "save", "invoice", inv_id, {"customer": h["bill_to_name"], "total": h["total"], "lines": len(lines)})
        return self.inv_get(inv_id)

    def inv_action(self, inv_id, action, d=None):
        d = d or {}
        inv = one(self.con, "SELECT * FROM invoices WHERE id=?", (inv_id,))
        need(inv, "invoice not found", 404)
        st = inv["status"]
        if action == "issue":
            need(st == "draft", "only a draft can be issued")
            p = self.inv_profile()
            need(p["company"], "enter your company name under Invoice settings before issuing an invoice")
            n = rows(self.con, "SELECT 1 FROM invoice_lines WHERE invoice_id=?", (inv_id,))
            need(n, "add at least one line before issuing")
            no = next_no(self.con, "INV", date.today().year)
            self.con.execute("""UPDATE invoices SET status='issued', inv_no=?, issued_at=?, issued_by=?, seller_name=?, seller_address=?, seller_contact=?,
                                seller_tax_id=?, payment_info=?, updated_at=? WHERE id=?""",
                             (no, now(), self.user, p["company"], p["address"], p["contact"], p["tax_id"], p["payment_info"], now(), inv_id))
            audit(self.con, self.user, "issue", "invoice", inv_id, {"inv_no": no, "total": inv["total"]})
        elif action == "pay":
            need(st == "issued", "payments can be recorded only on an issued invoice that is not yet fully paid")
            amount = rules.num(d.get("amount"))
            need(amount is not None and amount > 0, "enter the amount received")
            bal = cents(dec(inv["total"]) - dec(inv["amount_paid"]))
            need(cents(amount) <= bal, f"that is more than the balance due ({float(bal):,.2f})")
            when = d.get("paid_date") or date.today().isoformat()
            need(rules.parse_date(when), "the payment date must be a real date (YYYY-MM-DD)")
            ref = _text(d, "payment_ref", "the payment reference", 80)
            paid = cents(dec(inv["amount_paid"]) + dec(amount))
            self.con.execute("UPDATE invoices SET amount_paid=?, paid_date=?, payment_ref=?, status=?, updated_at=? WHERE id=?",
                             (float(paid), when, ref, "paid" if paid >= cents(inv["total"]) else "issued", now(), inv_id))
            audit(self.con, self.user, "payment", "invoice", inv_id, {"inv_no": inv["inv_no"], "amount": float(cents(amount)), "date": when, "ref": ref})
        elif action == "void":
            need(st == "issued", "only an issued invoice can be voided")
            need(inv["amount_paid"] == 0, "this invoice has payments recorded against it, so it cannot be voided")
            reason = _text(d, "reason", "the reason", 300, True)
            self.con.execute("UPDATE invoices SET status='void', void_reason=?, voided_at=?, updated_at=? WHERE id=?", (reason, now(), now(), inv_id))
            audit(self.con, self.user, "void", "invoice", inv_id, {"inv_no": inv["inv_no"], "reason": reason})
        elif action == "delete":
            need(st == "draft", "only a draft can be deleted: issued invoices are kept as records (void them instead)")
            self.con.execute("DELETE FROM invoice_lines WHERE invoice_id=?", (inv_id,))
            self.con.execute("DELETE FROM invoices WHERE id=?", (inv_id,))
            audit(self.con, self.user, "delete", "invoice", inv_id, {"customer": inv["bill_to_name"]})
            return {"deleted": True}
        elif action == "copy":
            src = self.inv_get(inv_id)
            keep = ("customer_id", "bill_to_name", "bill_to_address", "bill_to_email", "ship_to_address", "customer_ref", "terms", "currency",
                    "discount", "shipping", "tax_rate", "notes")
            fresh = {k: src[k] for k in keep}
            fresh["lines"] = [{k: l[k] for k in ("lot_id", "part_no", "description", "qty", "uom", "unit_price")} for l in src["lines"]]
            return self.inv_save(fresh)
        else:
            raise ApiError("unknown action", 404)
        return self.inv_get(inv_id)


# ---------------------------------------------------------------- printable invoice
SYMBOL = {"USD": "$", "CAD": "CA$", "MXN": "MX$", "EUR": "€", "GBP": "£"}
PRINT_CSS = """
@page{size:letter;margin:.55in}
*{box-sizing:border-box}
body{font:12.5px/1.45 Manrope,Arial,Helvetica,sans-serif;color:#1c1b19;margin:0;background:#fff}
.sheet{max-width:8in;margin:0 auto;padding:18px 4px;position:relative}
.tools{max-width:8in;margin:10px auto 0;text-align:right}
.tools button{font:600 13px Arial,sans-serif;padding:8px 16px;border:0;border-radius:6px;background:#c9a13b;color:#201a08;cursor:pointer}
.top{display:flex;justify-content:space-between;gap:24px;border-bottom:3px solid #c9a13b;padding-bottom:14px}
.seller b.name{font-size:19px;color:#3d2a10;display:block;margin-bottom:3px}
.seller .small{color:#555;white-space:pre-line}
.title{text-align:right}
.title h1{margin:0;font-size:30px;letter-spacing:.14em;color:#3d2a10;font-weight:700}
.title .no{font-size:15px;font-weight:700;margin-top:2px}
.pill{display:inline-block;margin-top:6px;padding:2px 10px;border-radius:12px;font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;border:1px solid #999;color:#555}
.pill.paid{border-color:#2f7d4f;color:#2f7d4f}.pill.void{border-color:#b3261e;color:#b3261e}.pill.issued{border-color:#a8791c;color:#a8791c}
.cols{display:flex;gap:18px;margin:16px 0 6px}
.box{flex:1;border:1px solid #d9d2bf;border-radius:6px;padding:9px 11px;min-height:86px}
.box h3{margin:0 0 4px;font-size:10.5px;letter-spacing:.1em;text-transform:uppercase;color:#7a6a3a}
.box .pre{white-space:pre-line}
table.meta{border-collapse:collapse;width:100%}
table.meta td{padding:2px 0}table.meta td:first-child{color:#7a6a3a;width:42%}table.meta td:last-child{text-align:right;font-weight:600}
table.lines{border-collapse:collapse;width:100%;margin-top:12px}
table.lines th{background:#f4ecd4;color:#3d2a10;font-size:10.5px;letter-spacing:.06em;text-transform:uppercase;text-align:left;padding:7px 8px;border-bottom:2px solid #c9a13b}
table.lines td{padding:7px 8px;border-bottom:1px solid #e6e0cf;vertical-align:top}
table.lines tr{break-inside:avoid}
.n{text-align:right;white-space:nowrap}.sub{display:block;font-size:10.5px;color:#777}
.totals{margin:12px 0 0 auto;width:3.1in}
.totals div{display:flex;justify-content:space-between;padding:3px 0}
.totals .grand{border-top:2px solid #3d2a10;margin-top:4px;padding-top:7px;font-size:16px;font-weight:700;color:#3d2a10}
.totals .due{background:#f4ecd4;border-radius:5px;padding:6px 8px;margin-top:6px;font-weight:700}
.foot{display:flex;gap:18px;margin-top:20px}.foot .box{min-height:0}
.thanks{margin-top:18px;text-align:center;color:#7a6a3a;font-size:11.5px}
.gen{margin-top:6px;text-align:center;color:#aaa;font-size:10px}
.mark{position:absolute;left:50%;top:38%;transform:translate(-50%,-50%) rotate(-24deg);font-size:96px;font-weight:800;letter-spacing:.1em;color:rgba(0,0,0,.06);pointer-events:none}
.mark.void{color:rgba(179,38,30,.12)}.mark.paid{color:rgba(47,125,79,.12)}
@media print{.tools{display:none}.sheet{padding:0}}
"""


def print_html(inv):
    """One invoice as a self-contained page (print it or save it as PDF from the browser). Every value is escaped."""
    from html import escape as e
    sym = SYMBOL.get(inv["currency"], inv["currency"] + " ")

    def m(n):
        return f"{sym}{float(n or 0):,.2f}"

    def lines():
        out = []
        for l in inv["lines"]:
            item = e(l["part_no"] or l.get("lot_no") or "") or "&mdash;"
            sub = " &middot; ".join(e(x) for x in (f"Lot {l['lot_no']}" if l.get("lot_no") and l["part_no"] else None, l.get("zone_status"), f"HTS {l['htsus']}" if l.get("htsus") else None, l.get("coo")) if x)
            out.append(f"<tr><td class=n>{l['line_no']}</td><td>{item}{f'<span class=sub>{sub}</span>' if sub else ''}</td><td>{e(l['description'])}</td>"
                       f"<td class=n>{l['qty']:,.4g}</td><td>{e(l['uom'])}</td><td class=n>{m(l['unit_price'])}</td><td class=n>{m(l['amount'])}</td></tr>")
        return "".join(out)

    def box(title, text):
        return f"<div class=box><h3>{title}</h3><div class=pre>{e(text) if text else '&mdash;'}</div></div>"

    st = inv["status"]
    shown = {"draft": "Draft", "issued": "Overdue" if inv["overdue"] else ("Partly paid" if inv["amount_paid"] else "Due"), "paid": "Paid", "void": "Void"}[st]
    cls = {"draft": "", "issued": "issued", "paid": "paid", "void": "void"}[st]
    mark = f"<div class='mark {cls}'>{'DRAFT' if st == 'draft' else 'PAID' if st == 'paid' else 'VOID'}</div>" if st != "issued" else ""
    seller = (f"<b class=name>{e(inv['seller_name'] or 'Your company name')}</b><div class=small>{e(inv['seller_address'] or '')}"
              f"{chr(10) + e(inv['seller_contact']) if inv['seller_contact'] else ''}"
              f"{chr(10) + 'Tax ID: ' + e(inv['seller_tax_id']) if inv['seller_tax_id'] else ''}</div>")
    meta = [("Invoice date", inv["invoice_date"]), ("Due date", inv["due_date"]), ("Terms", TERMS.get(inv["terms"], ("", 0))[0]),
            ("PO / reference", inv["customer_ref"]), ("Currency", inv["currency"])]
    rows_meta = "".join(f"<tr><td>{k}</td><td>{e(v) if v else '&mdash;'}</td></tr>" for k, v in meta)
    bill = "\n".join(x for x in (inv["bill_to_name"], inv["bill_to_address"], inv["bill_to_email"]) if x)
    tot = [("Subtotal", m(inv["subtotal"]))]
    if inv["discount"]:
        tot.append(("Discount", "&minus;" + m(inv["discount"])))
    if inv["tax"] or inv["tax_rate"]:
        tot.append((f"Tax ({inv['tax_rate']:g}%)", m(inv["tax"])))
    if inv["shipping"]:
        tot.append(("Freight / shipping", m(inv["shipping"])))
    totals = "".join(f"<div><span>{k}</span><span>{v}</span></div>" for k, v in tot) + f"<div class=grand><span>Total</span><span>{m(inv['total'])}</span></div>"
    if inv["amount_paid"]:
        totals += f"<div><span>Paid</span><span>&minus;{m(inv['amount_paid'])}</span></div>"
    if st in ("issued", "paid"):
        totals += f"<div class=due><span>Balance due</span><span>{m(inv['balance'])}</span></div>"
    void = f"<div class=box><h3>Voided</h3>{e(inv['void_reason'])}</div>" if st == "void" and inv["void_reason"] else ""
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>Invoice {e(inv['display_no'])}</title>"
            f"<style>{PRINT_CSS}</style><div class=tools><button id=p type=button>Print / Save as PDF</button></div><div class=sheet>{mark}"
            f"<div class=top><div class=seller>{seller}</div><div class=title><h1>INVOICE</h1><div class=no>{e(inv['display_no'])}</div><span class='pill {cls}'>{shown}</span></div></div>"
            f"<div class=cols>{box('Bill to', bill)}{box('Ship to', inv['ship_to_address'] or bill)}<div class=box><h3>Details</h3><table class=meta>{rows_meta}</table></div></div>"
            f"<table class=lines><tr><th class=n>#</th><th>Item</th><th>Description</th><th class=n>Qty</th><th>UOM</th><th class=n>Unit price</th><th class=n>Amount</th></tr>{lines()}</table>"
            f"<div class=totals>{totals}</div>"
            f"<div class=foot>{box('Payment instructions', inv['payment_info']) if inv['payment_info'] else ''}{box('Notes', inv['notes']) if inv['notes'] else ''}{void}</div>"
            f"<div class=thanks>Thank you for your business.</div><div class=gen>Prepared with Globlexus FTZ Control</div></div>"
            "<script nonce=__NONCE__>document.getElementById('p').addEventListener('click',()=>print())</script>")
