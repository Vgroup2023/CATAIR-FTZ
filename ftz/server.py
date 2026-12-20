"""HTTP server (standard library only): JSON API, printable forms, CSV export, static UI."""
import csv
from datetime import date
import html
import io
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

from . import access, auth, db, gateway_api, integration, invoices, pgcompat, rules, tenancy, training
from . import recon
from .auth import LIMITS
from .db import audit, one, rows
from .demo import seed_demo_data
from .service import ApiError, Service

STATIC = os.path.join(os.path.dirname(__file__), "static")
mimetypes.add_type("application/manifest+json", ".webmanifest")
EXPORTS = {"admissions", "admission_lines", "lots", "movements", "permits", "activities",
           "inbonds", "inbond_lines", "audit", "invoices", "invoice_lines"}


def routes():
    """(method, regex, handler(svc, match, body, query))"""
    R = []

    def add(method, pattern, fn):
        R.append((method, re.compile("^" + pattern + "$"), fn))

    add("GET", "/api/lookups", lambda s, m, b, q: s.lookups())
    add("GET", "/api/dashboard", lambda s, m, b, q: s.dashboard())
    add("GET", "/api/reports", lambda s, m, b, q: s.reports())
    add("GET", "/api/audit", lambda s, m, b, q: s.audit_log())
    add("PUT", "/api/settings", lambda s, m, b, q: s.set_settings(b))
    add("POST", "/api/zones", lambda s, m, b, q: s.create_zone(b))
    add("POST", "/api/parties", lambda s, m, b, q: s.create_party(b))
    # e214
    add("GET", "/api/admissions", lambda s, m, b, q: s.list_admissions(q.get("status")))
    add("POST", "/api/admissions", lambda s, m, b, q: s.save_admission(b))
    add("GET", r"/api/admissions/(\d+)", lambda s, m, b, q: s.get_admission(int(m[1])))
    add("PUT", r"/api/admissions/(\d+)", lambda s, m, b, q: s.save_admission(b, int(m[1])))
    add("GET", r"/api/admissions/(\d+)/check", lambda s, m, b, q: s.admission_check(int(m[1])))
    add("POST", r"/api/admissions/(\d+)/(submit|approve|reject|delete)", lambda s, m, b, q: s.admission_action(int(m[1]), m[2], b))
    # inventory
    add("GET", "/api/lots", lambda s, m, b, q: s.list_lots(q.get("status"), q.get("zone_id"), q.get("stock") == "1"))
    add("GET", r"/api/lots/(\d+)/movements", lambda s, m, b, q: s.lot_movements(int(m[1])))
    add("GET", "/api/stock", lambda s, m, b, q: s.stock_summary())
    add("POST", "/api/adjustments", lambda s, m, b, q: s.adjust(b))
    add("POST", "/api/withdrawals", lambda s, m, b, q: s.withdraw(b))
    add("POST", "/api/withdrawals/fifo", lambda s, m, b, q: s.withdraw_fifo(b))
    # product master, WMS feeds, reconciliation
    add("GET", "/api/parts", lambda s, m, b, q: s.list_parts())
    add("POST", "/api/parts", lambda s, m, b, q: s.upsert_part(b))
    add("POST", "/api/parts/import", lambda s, m, b, q: s.import_parts(b))
    add("GET", "/api/wms", lambda s, m, b, q: s.list_wms())
    add("POST", "/api/wms/receipts", lambda s, m, b, q: s.import_receipts(b))
    add("POST", "/api/wms/inventory", lambda s, m, b, q: s.import_wms_inventory(b))
    # CATAIR FT (Input) filings
    add("GET", "/api/edi", lambda s, m, b, q: s.edi_state())
    add("POST", "/api/edi/mode", lambda s, m, b, q: s.edi_set_mode(b))
    add("GET", "/api/edi/outbox", lambda s, m, b, q: s.edi_outbox(int(q["filing"]) if q.get("filing") else None))
    add("POST", r"/api/edi/outbox/(\d+)/cancel", lambda s, m, b, q: s.edi_cancel(int(m[1])))
    add("POST", r"/api/edi/outbox/(\d+)/retry", lambda s, m, b, q: s.edi_retry(int(m[1]), b))
    add("POST", r"/api/ft/(\d+)/transmit", lambda s, m, b, q: s.edi_transmit(int(m[1]), b))
    add("GET", "/api/ft/spec", lambda s, m, b, q: s.ft_spec())
    add("GET", "/api/ft", lambda s, m, b, q: s.ft_list())
    add("POST", "/api/ft", lambda s, m, b, q: s.ft_save(b))
    add("POST", "/api/ft/check", lambda s, m, b, q: s.ft_check(b))
    add("POST", r"/api/ft/from-admission/(\d+)", lambda s, m, b, q: s.ft_from_admission(int(m[1])))
    add("POST", "/api/ft/decode", lambda s, m, b, q: s.ft_decode(b))
    add("POST", "/api/ft/response", lambda s, m, b, q: s.ft_response(b))
    add("GET", r"/api/ft/(\d+)/responses", lambda s, m, b, q: s.ft_responses(int(m[1])))
    add("GET", r"/api/ft/(\d+)", lambda s, m, b, q: s.ft_get(int(m[1])))
    add("GET", r"/api/ft/(\d+)/exports", lambda s, m, b, q: s.ft_exports(int(m[1])))
    add("POST", r"/api/ft/(\d+)/delete", lambda s, m, b, q: s.ft_delete(int(m[1])))
    add("POST", r"/api/ft/(\d+)/export", lambda s, m, b, q: s.ft_export(int(m[1]), b))
    add("GET", "/api/erp-links", lambda s, m, b, q: {"links": s.list_erp_links(), "systems": integration.ERP_SYSTEMS, "methods": integration.ERP_METHODS})
    add("POST", "/api/erp-links", lambda s, m, b, q: s.save_erp_link(b))
    add("POST", r"/api/erp-links/(\d+)/delete", lambda s, m, b, q: s.delete_erp_link(int(m[1])))
    add("GET", "/api/recon", lambda s, m, b, q: s.recon_overview())
    add("POST", "/api/recon/run", lambda s, m, b, q: s.run_reconciliation("manual"))
    add("GET", "/api/integrity", lambda s, m, b, q: s.verify_integrity())
    add("GET", "/api/training", lambda s, m, b, q: training.guide())
    add("GET", "/api/documents/spec", lambda s, m, b, q: s.doc_spec())
    add("GET", "/api/documents", lambda s, m, b, q: s.doc_list(q.get("entity"), q.get("entity_id"), q.get("voided", "1") != "0", q.get("q")))
    add("POST", "/api/documents", lambda s, m, b, q: s.doc_upload(b))
    add("POST", r"/api/documents/(\d+)/void", lambda s, m, b, q: s.doc_void(int(m[1]), b))
    # invoices
    add("GET", "/api/invoices/spec", lambda s, m, b, q: s.inv_spec())
    add("PUT", "/api/invoices/profile", lambda s, m, b, q: s.inv_save_profile(b))
    add("GET", "/api/invoices", lambda s, m, b, q: s.inv_list(q.get("status"), q.get("q")))
    add("POST", "/api/invoices", lambda s, m, b, q: s.inv_save(b))
    add("GET", r"/api/invoices/(\d+)", lambda s, m, b, q: s.inv_get(int(m[1])))
    add("PUT", r"/api/invoices/(\d+)", lambda s, m, b, q: s.inv_save(b, int(m[1])))
    add("POST", r"/api/invoices/(\d+)/(issue|pay|void|delete|copy)", lambda s, m, b, q: s.inv_action(int(m[1]), m[2], b))
    # e216
    add("GET", "/api/permits", lambda s, m, b, q: s.list_permits())
    add("POST", "/api/permits", lambda s, m, b, q: s.save_permit(b))
    add("POST", r"/api/permits/(\d+)/(activate|revoke)", lambda s, m, b, q: s.permit_action(int(m[1]), m[2], b))
    add("GET", "/api/activities", lambda s, m, b, q: s.list_activities())
    add("POST", "/api/activities", lambda s, m, b, q: s.perform_activity(b))
    add("POST", r"/api/activities/(\d+)/return", lambda s, m, b, q: s.return_removal(int(m[1]), b))
    # in-bond
    add("GET", "/api/inbonds", lambda s, m, b, q: s.list_inbonds(q.get("type")))
    add("POST", "/api/inbonds", lambda s, m, b, q: s.create_inbond(b))
    add("GET", r"/api/inbonds/(\d+)", lambda s, m, b, q: s.get_inbond(int(m[1])))
    add("POST", r"/api/inbonds/(\d+)/(depart|arrive|close|cancel)", lambda s, m, b, q: s.inbond_action(int(m[1]), m[2], b))
    return R


ROUTES = routes()


_odt_cache = {}


def odt_bytes():
    """The training guide as an .odt file (built once per day and kept: it never depends on anyone's data)."""
    key = date.today().isoformat()
    if key not in _odt_cache:
        with open(os.path.join(STATIC, "logo.png"), "rb") as fh:
            _odt_cache.clear()
            _odt_cache[key] = training.build_odt(fh.read())
    return _odt_cache[key]


def e(v):
    return html.escape("" if v is None else str(v))


def print_page(kind, svc, ident):
    """Worksheet layout mirroring the data elements of each form (not an official CBP form)."""
    def kv(pairs):
        return "<table class=kv>" + "".join(f"<tr><th>{e(k)}</th><td>{e(v)}</td></tr>" for k, v in pairs) + "</table>"

    def grid(cols, data):
        head = "".join(f"<th>{e(c[1])}</th>" for c in cols)
        body = "".join("<tr>" + "".join(f"<td>{e(r.get(c[0]))}</td>" for c in cols) + "</tr>" for r in data)
        return f"<table class=grid><tr>{head}</tr>{body}</table>"

    if kind == "invoice":
        return invoices.print_html(svc.inv_get(ident))
    parts = []
    if kind == "admission":
        a = svc.get_admission(ident)
        for sh in a["sheets"]:
            names = {"214": "Application for FTZ Admission and/or Status Designation",
                     "214A": "FTZ Admission - Statistical (Census) Data",
                     "214B": "Continuation Sheet", "214C": "Continuation Sheet (Statistical)"}
            parts.append(f"<section><h1>CBP Form {sh['form']} worksheet</h1><h2>{names[sh['form']]} &mdash; sheet {sh['sheet']} of {sh['of']}</h2>"
                         + kv([("Document no.", a["doc_no"]), ("Status", a["status"]), ("CBP ref.", a["cbp_ref"]),
                               ("Zone", f"{a['zone_no']} {a['zone_name']}"), ("Operator", a["operator_name"]),
                               ("Importer of record", a["importer_name"]), ("Carrier", a["carrier_name"]),
                               ("Mode / B/L or AWB", f"{a['transport_mode'] or ''} / {a['transport_doc']}"),
                               ("Vessel / voyage", a["vessel_voyage"]), ("Port of entry", a["port_of_entry"]),
                               ("In-bond ref.", a["inbond_ref"]), ("Admission date", a["entry_date"])])
                         + grid([("line_no", "#"), ("part_no", "Part"), ("description", "Description"), ("htsus", "HTSUS"), ("coo", "COO"),
                                 ("qty", "Qty"), ("uom", "UOM"), ("qty2", "Customs qty"), ("uom2", "Customs UOM"), ("value", "Value (USD)"),
                                 ("zone_status", "Status"), ("duty_rate", "PF duty %"), ("pga_ref", "PGA ref.")], sh["lines"]) + "</section>")
    elif kind == "permit":
        p = svc.get_permit(ident)
        parts.append("<section><h1>CBP Form 216 worksheet</h1><h2>Application for FTZ Activity Permit</h2>" + kv([
            ("Permit no.", p["permit_no"]), ("Status", p["status"]), ("CBP ref.", p["cbp_ref"]),
            ("Zone", f"{p['zone_no']}"), ("Operator", p["operator_name"]),
            ("Type", rules.PERMIT_KINDS.get(p["kind"])),
            ("Activities", ", ".join(rules.ACTIVITIES[a] for a in p["activity_list"])),
            ("Valid", f"{p['valid_from']} to {p['valid_to']}"), ("Description", p["description"])]) + "</section>")
    elif kind == "inbond":
        b = svc.get_inbond(ident)
        parts.append(f"<section><h1>CBP Form 7512 worksheet &mdash; {e(b['type'])} (entry type {b['code']})</h1><h2>{e(b['type_name'])}</h2>" + kv([
            ("Document no.", b["doc_no"]), ("CBP in-bond no.", b["cbp_inbond_no"]), ("Status", b["status"]),
            ("Zone", b["zone_no"]), ("Carrier", b["carrier_name"]), ("Consignee", b["consignee_name"]),
            ("Surety / bond ref.", f"{b['surety_name'] or ''} {b['bond_ref'] or ''}"), ("Mode", b["mode"]),
            ("Origin port", b["origin_port"]), ("Destination port", b["dest_port"]), ("B/L or AWB", b["bl_no"]),
            ("Issued", b["issued_date"]), ("Due at destination", b["due_date"]), ("Arrived", b["arrival_date"]),
            ("Entry no. (IT)", b["entry_no"]), ("Export date", b["export_date"]),
            ("Exporting carrier", b["export_carrier"]), ("Foreign destination", b["foreign_dest"])])
            + grid([("line_no", "#"), ("lot_no", "Lot"), ("description", "Description"), ("htsus", "HTSUS"), ("qty", "Qty"),
                    ("uom", "UOM"), ("value", "Value"), ("zone_status", "Status")], b["lines"]) + "</section>")
    elif kind == "entry":
        w = svc.entry_worksheet(ident)
        for l in w["lines"]:
            l["rate"] = f"{round(100 * (l['duty'] or 0) / l['entered_value'], 3)}%" if l["entered_value"] else ""
        parts.append("<section><h1>CBP Form 3461 / 7501 data worksheet</h1><h2>Consumption entry from the foreign-trade zone</h2>" + kv([
            ("Entry number", w["entry_no"]), ("Entry type", "06 (FTZ consumption)"), ("Lines", len(w["lines"])),
            ("Total entered value (USD)", f"{w['total_value']:,.2f}"), ("Estimated duty (USD)", f"{w['total_duty']:,.2f}")])
            + grid([("admission_no", "e214"), ("admission_ref", "e214 CBP ref."), ("lot_no", "Lot"), ("part_no", "Part"),
                    ("description", "Description"), ("htsus", "HTSUS"), ("coo", "COO"), ("qty", "Qty"), ("uom", "UOM"),
                    ("qty2", "Customs qty"), ("uom2", "Customs UOM"), ("entered_value", "Entered value"), ("zone_status", "Status"),
                    ("rate", "Eff. duty rate"), ("duty", "Est. duty")], w["lines"]) + "</section>")
    else:
        raise ApiError("unknown form", 404)
    css = ("body{font:13px Manrope,Arial,sans-serif;margin:24px}.brandbar{display:flex;align-items:center;gap:12px;border-bottom:3px solid #d0a339;padding-bottom:8px;margin-bottom:12px}.brandbar img{height:44px;border-radius:6px}.brandbar b{font-size:15px;color:#5a3a16}section{page-break-after:always;max-width:1000px}"
           "table{border-collapse:collapse;width:100%;margin:10px 0}th,td{border:1px solid #444;padding:4px 6px;text-align:left}"
           ".kv th{width:30%;background:#f7efd9}.grid th{background:#f7efd9}h1{font-size:18px;margin:0}h2{font-size:14px;font-weight:400;margin:2px 0 10px}"
           ".note{font-size:11px;color:#555}")
    bar = "<div class=brandbar><img src=/compass.png alt=''><b>Globlexus Group &mdash; FTZ Control</b></div>"
    return (f"<!doctype html><meta charset=utf-8><title>Print</title><style>{css}</style>{bar}{''.join(parts)}"
            "<p class=note>Data worksheet generated by the standalone FTZ system. It is not an official CBP form; "
            "file through ACE or your broker/customs software.</p><script nonce=__NONCE__>window.print&&setTimeout(()=>print(),300)</script>")


# What an ERP/WMS integration token may call (everything else needs a signed-in person).
INTEGRATION_ALLOWED = [("POST", r"/api/wms/(receipts|inventory)"), ("POST", r"/api/parts(/import)?"), ("GET", r"/api/parts"),
                       ("POST", r"/api/admissions"), ("GET", r"/api/admissions/\d+/check"), ("GET", r"/api/lookups")]
# Files a browser needs before anyone signs in (look-and-feel plus what makes the app installable). None contain data.
PUBLIC_FILES = {"/style.css", "/auth.css", "/auth.js", "/pwa.js", "/logo.png", "/compass.png", "/favicon.png", "/manifest.webmanifest",
                "/sw.js", "/offline.html", "/offline.js", "/icon-192.png", "/icon-512.png", "/icon-maskable-512.png", "/apple-touch-icon.png"}
COOKIE = "ftz_session"
GATED_JS = ("/app.js", "/ft.js", "/docs.js", "/training.js", "/invoices.js", "/platform.js")           # the application code is served only to signed-in users
AUDITOR_CAN_POST = {"/api/ft/check", "/api/ft/decode"}      # calculations that change nothing
# Scripts only from this site; fonts from Google Fonts; no framing; no plug-ins. Inline styles are allowed (the UI sets some).
CSP = ("default-src 'self'; script-src 'self' 'inline-speculation-rules'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; "
       "img-src 'self' data: blob:; connect-src 'self'; manifest-src 'self'; worker-src 'self'; object-src 'none'; base-uri 'none'; "
       "form-action 'self'; frame-ancestors 'none'")


def trust_proxy():
    return os.environ.get("FTZ_TRUST_PROXY", "").lower() in ("1", "true", "yes")


def public_host():
    """Hostname users see when a front end (e.g. Netlify) proxies to this server and the Host header differs."""
    return (os.environ.get("FTZ_PUBLIC_HOST") or "").strip().lower() or None


class Handler(BaseHTTPRequestHandler):
    server_version = "FTZ/1.0"

    def log_message(self, fmt, *args):
        if os.environ.get("FTZ_QUIET") != "1":
            sys.stderr.write("%s %s\n" % (self.command, self.path.split("?")[0]))  # never log query strings (reset tokens)

    def send(self, code, body, ctype="application/json", extra=None, cookies=()):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        headers = {"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
                   "Content-Security-Policy": CSP, "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
                   "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Resource-Policy": "same-origin"}
        if self.secure():
            headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        headers.update(extra or {})                       # a response may tighten or replace a default (print pages use a nonce)
        for k, v in headers.items():
            self.send_header(k, v)
        for c in cookies:
            self.send_header("Set-Cookie", c)
        self.end_headers()
        if self.command != "HEAD":  # HEAD gets the same headers, no body
            self.wfile.write(data)

    def json(self, code, obj, cookies=()):
        self.send(code, json.dumps(obj, default=str), cookies=cookies)

    # ---- request helpers
    def cookie_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return None

    def client_ip(self):
        if trust_proxy() and self.headers.get("X-Forwarded-For"):
            return self.headers["X-Forwarded-For"].split(",")[0].strip()
        return self.client_address[0]

    def secure(self):
        return (trust_proxy() and self.headers.get("X-Forwarded-Proto") == "https") or \
            os.environ.get("FTZ_COOKIE_SECURE", "").lower() in ("1", "true", "yes")

    def base_url(self):
        return ("https" if self.secure() else "http") + "://" + (public_host() or self.headers.get("Host") or "localhost")

    def session_cookie(self, token, max_age):
        return f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}" + ("; Secure" if self.secure() else "")

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > (12_000_000 if self.path.split("?")[0] == "/api/documents" else 5_000_000):     # documents arrive base64-encoded (8 MB file)
            raise ApiError("request too large", 413)
        if n and not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
            raise ApiError("JSON requests only", 415)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            raise ApiError("invalid JSON")
        if not isinstance(body, dict):
            raise ApiError("JSON object expected")
        return body

    def tx(self, con, fn):
        con.execute("BEGIN IMMEDIATE")
        try:
            result = fn()
            con.commit()
            return result
        except BaseException:
            con.rollback()
            raise

    def me_payload(self, con, u):
        """Who is signed in, for which client, and which parts of the application their group may open."""
        d = auth.public_user(u)
        d["role_label"] = access.ROLE_LABELS.get(u["role"], u["role"])
        if u["role"] == auth.PLATFORM_ROLE:
            d["platform"] = True
            d["access"] = {"read": [], "write": []}
            return d
        org = tenancy.get_org(con, u.get("org_id"))
        d["org"] = tenancy.public_org(org) if org else None
        d["access"] = access.modules_for(u["role"], tenancy.features_of(org) if org else None)
        return d

    # ---- /auth/* (some public, some need a session)
    def auth_route(self, con, method, path, body, user):
        if method == "GET" and path == "/auth/config":
            many = one(con, "SELECT COUNT(*) n FROM orgs WHERE slug<>'demo'")["n"] > 1
            return self.json(200, {"demo": auth.demo_credentials(), "email_reset": auth.smtp_ready(), "company_code": many,
                                   "contact": (os.environ.get("FTZ_CONTACT_EMAIL") or "").strip() or None})
        if method == "POST" and path == "/auth/login":
            uname, ip = str(body.get("username") or "").strip().lower(), self.client_ip()
            code = str(body.get("org") or "").strip().lower()
            key = f"u:{code}|{uname}|{ip}"
            if LIMITS.count(key, 900) >= 5 or LIMITS.count("ip:" + ip, 900) >= 30:
                raise ApiError("too many sign-in attempts - wait 15 minutes and try again", 429)
            scope = auth.login_scope(con, body.get("username"), code)
            if scope[0] == "ambiguous":
                raise ApiError("enter your company code", 400)
            u = auth.authenticate(con, body.get("username"), str(body.get("password") or ""), scope)
            if not u:
                LIMITS.add(key)
                LIMITS.add("ip:" + ip)
                raise ApiError("incorrect user name or password", 401)
            if u.get("org_id") is not None:             # right password: is the client's subscription in good standing?
                problem = tenancy.access_problem(tenancy.get_org(con, u["org_id"]) or {"status": "canceled"})
                if problem:
                    raise ApiError(problem, 403)
            if u.get("mfa_enabled"):                    # the second factor
                code = str(body.get("code") or "").strip()
                if not code:
                    return self.json(200, {"mfa_required": True})
                mkey = f"m:{u['id']}"
                if LIMITS.count(mkey, 900) >= 5:
                    raise ApiError("too many wrong codes - wait 15 minutes and try again", 429)
                if not self.tx(con, lambda: auth.mfa_check(con, u, code)):
                    LIMITS.add(mkey)
                    LIMITS.add("ip:" + ip)
                    raise ApiError("that code is not right", 401)
                LIMITS.clear(mkey)
            LIMITS.clear(key)
            token = self.tx(con, lambda: (audit(con, u["username"], "login", "user", u["id"], {"ip": ip}, org_id=u.get("org_id")), auth.new_session(con, u["id"]))[1])
            return self.json(200, {"user": self.me_payload(con, u)}, cookies=[self.session_cookie(token, auth.SESSION_HOURS * 3600)])
        if method == "POST" and path == "/auth/forgot":
            ident, ip = str(body.get("identifier") or "").strip().lower(), self.client_ip()
            code = str(body.get("org") or "").strip().lower()
            if LIMITS.count("fip:" + ip, 900) < 5 and LIMITS.count(f"fid:{code}|{ident}", 3600) < 3:
                LIMITS.add("fip:" + ip)
                LIMITS.add(f"fid:{code}|{ident}")
                scope = auth.login_scope(con, ident, code)
                if scope[0] in ("org", "email", "platform"):
                    self.tx(con, lambda: auth.start_reset(con, ident, self.base_url(), scope))
            return self.json(200, {"message": "If an account matches, a password reset link is on its way."})
        if method == "POST" and path == "/auth/reset":
            ip = self.client_ip()
            if LIMITS.count("rip:" + ip, 900) >= 10:
                raise ApiError("too many attempts - wait 15 minutes and try again", 429)
            LIMITS.add("rip:" + ip)
            name = self.tx(con, lambda: auth.complete_reset(con, str(body.get("token") or ""), str(body.get("password") or "")))
            return self.json(200, {"message": "Password updated. You can sign in now.", "username": name})
        if user is None:
            raise ApiError("sign in required", 401)
        if method == "GET" and path == "/auth/me":
            return self.json(200, self.me_payload(con, user))
        if method == "POST" and path == "/auth/logout":
            self.tx(con, lambda: auth.end_session(con, self.cookie_token()))
            return self.json(200, {"ok": True}, cookies=[self.session_cookie("", 0)])
        if method == "POST" and path == "/auth/password":
            self.tx(con, lambda: auth.change_own_password(con, user, str(body.get("current") or ""), str(body.get("new") or "")))
            token = self.tx(con, lambda: auth.new_session(con, user["id"]))  # the change signed everyone out; keep this browser in
            return self.json(200, {"message": "Password changed."}, cookies=[self.session_cookie(token, auth.SESSION_HOURS * 3600)])
        if method == "POST" and path in ("/auth/mfa/begin", "/auth/mfa/enable", "/auth/mfa/disable"):
            ip = self.client_ip()
            if LIMITS.count(f"mfa:{user['id']}", 900) >= 10:
                raise ApiError("too many attempts - wait 15 minutes and try again", 429)
            if path.endswith("begin"):
                return self.json(200, self.tx(con, lambda: auth.mfa_begin(con, user)))
            LIMITS.add(f"mfa:{user['id']}")
            if path.endswith("enable"):
                return self.json(200, self.tx(con, lambda: auth.mfa_enable(con, user, body.get("code"))))
            self.tx(con, lambda: auth.mfa_disable(con, user, str(body.get("password") or ""), body.get("code")))
            return self.json(200, {"message": "Two-factor sign-in is off."})
        if method == "POST" and path == "/auth/email":
            self.tx(con, lambda: auth.update_own_email(con, user, str(body.get("current") or ""), body.get("email")))
            return self.json(200, {"message": "Email saved."})
        raise ApiError("not found", 404)

    def admin_route(self, con, open_tenant, method, path, body, user):
        """User management for one client. Admins only; the shared demo account never qualifies."""
        if not (user["role"] == "admin" and not user["is_demo"]):
            raise ApiError("administrators only", 403)
        org = tenancy.get_org(con, user.get("org_id"))
        need_org = org or {"id": user.get("org_id"), "slug": None, "plan": "enterprise", "status": "active", "seats": None}
        if path.startswith("/api/tokens"):
            tcon = open_tenant()
            svc = Service(tcon, user["username"])
            svc.org_slug = need_org.get("slug")          # tokens carry the company code so the server knows whose data they open
            if method == "GET" and path == "/api/tokens":
                return self.json(200, svc.list_tokens())
            if method == "POST" and path == "/api/tokens":
                return self.json(200, self.tx(tcon, lambda: svc.create_token(body.get("name"))))   # the secret is shown only once
            m = re.match(r"^/api/tokens/(\d+)/revoke$", path)
            if method == "POST" and m:
                return self.json(200, self.tx(tcon, lambda: svc.revoke_token(int(m[1]))))
            raise ApiError("not found", 404)
        if method == "GET" and path == "/api/users":
            return self.json(200, auth.list_users(con, user.get("org_id")))
        if method == "GET" and path == "/api/users/meta":
            return self.json(200, {"roles": [{"id": r, "label": access.ROLE_LABELS[r], "help": access.ROLE_HELP[r]} for r in auth.ROLES],
                                   "seats": {"used": tenancy.seats_used(con, user["org_id"]), "limit": tenancy.seat_limit(need_org)} if org else None,
                                   "plan": tenancy.plan_of(need_org)["label"] if org else None})
        if method == "POST" and path == "/api/users":
            limit = tenancy.seat_limit(need_org) if org else None
            if limit is not None and tenancy.seats_used(con, user["org_id"]) >= limit:
                raise ApiError(f"your {tenancy.plan_of(org)['label']} plan includes {limit} user(s) and all of them are in use. "
                               "Disable an account you no longer need, or ask your account manager about a larger plan.", 402)
            uid = self.tx(con, lambda: auth.create_user(con, body.get("username"), str(body.get("password") or ""), body.get("email"),
                                                        role=body.get("role") or "user", org_id=user.get("org_id")))
            self.tx(con, lambda: audit(con, user["username"], "create", "user", uid, {"username": body.get("username"), "role": body.get("role") or "user"},
                                       org_id=user.get("org_id")))
            return self.json(200, {"id": uid})
        m = re.match(r"^/api/users/(\d+)/reset-2fa$", path)
        if method == "POST" and m:
            self.tx(con, lambda: auth.admin_reset_mfa(con, user, int(m[1])))
            return self.json(200, {"ok": True})
        m = re.match(r"^/api/users/(\d+)/role$", path)
        if method == "POST" and m:
            self.tx(con, lambda: auth.admin_set_role(con, user, int(m[1]), str(body.get("role") or "")))
            return self.json(200, {"ok": True})
        m = re.match(r"^/api/users/(\d+)/(enable|disable|password)$", path)
        if method == "POST" and m:
            uid = int(m[1])
            if m[2] == "password":
                self.tx(con, lambda: auth.admin_set_password(con, user, uid, str(body.get("password") or "")))
            else:
                self.tx(con, lambda: auth.admin_set_active(con, user, uid, m[2] == "enable"))
            return self.json(200, {"ok": True})
        raise ApiError("not found", 404)

    def token_user(self, con, token, tcons):
        """An integration token carries its client's company code (ftz_<code>.<secret>); older tokens belong to the first client."""
        rest = token[4:] if token.startswith("ftz_") else ""
        org = tenancy.get_org_by_slug(con, rest.split(".", 1)[0]) if "." in rest else one(con, "SELECT * FROM orgs WHERE store='@default'")
        if not org:
            return None, None
        problem = tenancy.access_problem(org)
        if problem:
            raise ApiError(problem, 403)
        if "integrations" not in tenancy.features_of(org):
            raise ApiError("your plan does not include integrations and API tokens", 402)
        tcon = db.connect_tenant(org)
        tcons.append(tcon)
        user = integration.find_token(tcon, token)
        if user:
            user["org_id"] = org["id"]
        return user, org

    def platform_route(self, con, method, path, body, user):
        """The vendor's console: clients, plans, subscription status. Never reaches any client's business data."""
        if user["role"] != auth.PLATFORM_ROLE:
            raise ApiError("platform administrators only", 403)
        if method == "GET" and path == "/api/platform/overview":
            orgs = []
            for o in tenancy.list_orgs(con):
                orgs.append({**{k: o[k] for k in ("id", "slug", "name", "plan", "status", "seats", "trial_ends", "period_end", "notes", "created_at")},
                             "effective_status": tenancy.effective_status(o), "usage": tenancy.usage(con, o)})
            return self.json(200, {"orgs": orgs, "statuses": list(tenancy.STATUSES), "trial_days": tenancy.TRIAL_DAYS,
                                   "plans": [{"id": k, "label": v["label"], "seats": v["seats"], "features": [tenancy.FEATURE_TEXT[f] for f in v["features"]]}
                                             for k, v in tenancy.PLANS.items()]})
        if method == "POST" and path == "/api/platform/orgs":
            ip = self.client_ip()
            if LIMITS.count("neworg:" + ip, 3600) >= 20:
                raise ApiError("too many clients created from this address; wait an hour", 429)
            LIMITS.add("neworg:" + ip)
            org = tenancy.create_org(con, user["username"], body.get("name"), body.get("slug"), body.get("plan") or "starter", body.get("status") or "trial",
                                     body.get("trial_days"), body.get("admin_username"), body.get("admin_email"), str(body.get("admin_password") or ""))
            return self.json(200, {"id": org["id"], "slug": org["slug"]})
        m = re.match(r"^/api/platform/orgs/(\d+)$", path)
        if method == "PUT" and m:
            org = tenancy.update_org(con, user["username"], int(m[1]), body)
            return self.json(200, {"id": org["id"]})
        m = re.match(r"^/api/platform/orgs/(\d+)/users$", path)
        if method == "GET" and m:
            return self.json(200, auth.list_users(con, int(m[1])))
        m = re.match(r"^/api/platform/orgs/(\d+)/users/(\d+)/(password|reset-2fa|enable|disable)$", path)
        if method == "POST" and m:
            oid, uid = int(m[1]), int(m[2])
            if not one(con, "SELECT id FROM users WHERE id=? AND org_id=?", (uid, oid)):
                raise ApiError("user not found", 404)
            if m[3] == "password":
                self.tx(con, lambda: auth.admin_set_password(con, user, uid, str(body.get("password") or "")))
            elif m[3] == "reset-2fa":
                self.tx(con, lambda: auth.admin_reset_mfa(con, user, uid))
            else:
                self.tx(con, lambda: auth.admin_set_active(con, user, uid, m[3] == "enable"))
            return self.json(200, {"ok": True})
        if method == "GET" and path == "/api/platform/audit":
            return self.json(200, rows(con, "SELECT a.ts, a.user, a.action, a.entity, a.entity_id, a.detail, o.slug org FROM audit a "
                                            "LEFT JOIN orgs o ON o.id=a.org_id ORDER BY a.id DESC LIMIT 300"))
        raise ApiError("not found", 404)

    def handle_any(self, method):
        url = urlparse(self.path)
        path, query = url.path, {k: v[0] for k, v in parse_qs(url.query).items()}
        if path == "/healthz":
            if query.get("deep"):                         # for uptime monitors: proves the database answers, reveals nothing else
                try:
                    con = db.connect_platform()
                    try:
                        con.execute("SELECT 1").fetchone()
                    finally:
                        con.close()
                    return self.send(200, json.dumps({"ok": True, "database": "postgresql" if db.use_pg() else "sqlite"}))
                except Exception:
                    return self.send(503, json.dumps({"ok": False}))
            return self.send(200, "ok", "text/plain")
        try:
            body = {}
            if method in ("POST", "PUT"):
                origin = self.headers.get("Origin")
                if origin and urlparse(origin).netloc.lower() not in {(self.headers.get("Host") or "").lower(), public_host()}:
                    raise ApiError("cross-site request blocked", 403)
                body = self.read_body()
            if method == "GET" and path in PUBLIC_FILES:
                return self.static(path)
            if method == "GET" and path == "/reset":
                return self.static("/reset.html")
            if method == "GET" and path in ("/security", "/privacy"):
                return self.static(path + ".html")
            con = db.connect_platform()
            tcons = []
            if path.startswith("/api/gateway/"):                  # the EDI gateway's own credential; never a user session
                try:
                    return self.json(200, gateway_api.handle(con, method, path, body, query, self.headers.get("Authorization")))
                finally:
                    con.close()

            def open_tenant():                                   # a client's database is opened only when its own data is needed
                if not tcons:
                    tcons.append(db.connect_tenant(org))
                return tcons[0]
            try:
                org, user = None, None
                bearer = self.headers.get("Authorization") or ""
                if bearer.startswith("Bearer "):
                    user, org = self.token_user(con, bearer[7:].strip(), tcons)
                    if not user:
                        raise ApiError("invalid or revoked API token", 401)
                    if not any(m == method and re.fullmatch(p, path) for m, p in INTEGRATION_ALLOWED):
                        raise ApiError("this API token cannot use that endpoint", 403)
                else:
                    user = auth.session_user(con, self.cookie_token())
                    if user and user.get("org_id") is not None:
                        org = tenancy.get_org(con, user["org_id"])
                        if not org or tenancy.access_problem(org):     # a suspended or expired client is signed out everywhere at once
                            user, org = None, None
                features = tenancy.features_of(org) if org else None
                if user and user["role"] != "integration" and not path.startswith(("/auth/", "/api/platform")):
                    if user["role"] == auth.PLATFORM_ROLE:
                        if path.startswith(("/api/", "/print/", "/export/", "/backup")):
                            raise ApiError("platform accounts manage clients only; they cannot open any client's records", 403)
                    else:
                        denied = access.refusal(user["role"], method, path, features, AUDITOR_CAN_POST)
                        if denied:
                            raise ApiError(denied[1], denied[0])
                if path.startswith("/auth/"):
                    return self.auth_route(con, method, path, body, user)
                if method == "GET" and path == "/":
                    return self.static("/index.html" if user else "/login.html")
                if user is None:
                    if path.startswith("/api/") or path in GATED_JS:
                        raise ApiError("sign in required", 401)
                    return self.send(302, "", "text/plain", {"Location": "/"})
                if method == "GET" and path in GATED_JS:
                    return self.static(path)
                if path.startswith("/api/platform"):
                    return self.platform_route(con, method, path, body, user)
                if path.startswith(("/api/users", "/api/tokens")):
                    return self.admin_route(con, open_tenant, method, path, body, user)
                if method != "GET" and path.startswith("/api/erp-links") and user.get("is_demo"):
                    raise ApiError("the shared demo account cannot change client ERP links", 403)   # a public login must not plant links others may click
                if method != "GET" and path == "/api/invoices/profile" and not (user["role"] == "admin" and not user["is_demo"]):
                    raise ApiError("only an administrator can change the company details printed on invoices", 403)
                if org is None:
                    raise ApiError("this account is not attached to a client", 403)
                if method == "GET" and path == "/api/account-audit":          # sign-ins, password and user changes, kept in the platform database
                    if user["role"] not in ("admin", "auditor"):
                        raise ApiError("administrators and auditors only", 403)
                    return self.json(200, rows(con, "SELECT ts, user, action, entity, entity_id, detail FROM audit WHERE org_id=? ORDER BY id DESC LIMIT 300", (org["id"],)))
                tcon = open_tenant()
                svc = Service(tcon, user["username"])
                svc.org_slug = org["slug"]
                if method == "GET" and path.startswith("/print/"):
                    m = re.match(r"^/print/(\w+)/([^/]+)$", path)
                    if not m:
                        raise ApiError("not found", 404)
                    ident = unquote(m[2])
                    if m[1] != "entry":
                        if not ident.isdigit():
                            raise ApiError("not found", 404)
                        ident = int(ident)
                    nonce = secrets.token_urlsafe(12)
                    page = print_page(m[1], svc, ident).replace("__NONCE__", nonce)
                    return self.send(200, page, "text/html; charset=utf-8", {"Content-Security-Policy": (
                        f"default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; script-src 'nonce-{nonce}'; base-uri 'none'; frame-ancestors 'none'")})
                if method == "GET" and path.startswith("/export/"):
                    return self.export(tcon, path.split("/")[2].removesuffix(".csv"))
                if method == "GET" and path == "/backup":
                    if not (user["role"] == "admin" and not user["is_demo"]):
                        raise ApiError("administrators only", 403)  # the backup contains every account's password hash
                    return self.backup(tcon)
                if method == "GET" and path == "/training/guide.odt":
                    return self.send(200, odt_bytes(), "application/vnd.oasis.opendocument.text", {
                        "Content-Disposition": 'attachment; filename="FTZ-Control-Training-and-SOP.odt"', "Content-Security-Policy": "default-src 'none'; sandbox"})
                dl = re.fullmatch(r"/api/documents/(\d+)/download", path) if method == "GET" else None
                if dl:
                    name, ctype, data = self.tx(tcon, lambda: svc.doc_download(int(dl[1])))
                    ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
                    return self.send(200, data, ctype, {"Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}",
                                                      "Content-Security-Policy": "default-src 'none'; sandbox"})
                for m, rx, fn in ROUTES:
                    mt = rx.match(path)
                    if m == method and mt:
                        return self.json(200, self.tx(tcon, lambda: fn(svc, mt, body, query)))
                raise ApiError("not found", 404)
            finally:
                for t in tcons:
                    t.close()
                con.close()
        except ApiError as ex:
            self.json(ex.status, {"errors": ex.errors})
        except db.INTEGRITY_ERRORS as ex:        # a database safeguard refused the change (e.g. negative stock)
            self.json(409, {"errors": [f"Blocked by a database safeguard: {db.error_text(ex)}"]})
        except Exception as ex:  # keep the server alive; details go to the log only
            sys.stderr.write(f"internal error: {ex!r}\n")
            self.json(500, {"errors": ["internal error - see server log"]})

    def export(self, con, table):
        if table not in EXPORTS:
            raise ApiError("unknown export", 404)
        cur = con.execute(f"SELECT * FROM {table}")
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([c[0] for c in cur.description])
        w.writerows(cur.fetchall())
        self.send(200, buf.getvalue(), "text/csv; charset=utf-8",
                  {"Content-Disposition": f'attachment; filename="{table}.csv"'})

    def backup(self, con):
        if db.use_pg():       # Supabase keeps its own daily backups / point-in-time recovery; this is an extra logical copy
            data = json.dumps(db.dump_all(con), default=str, indent=1).encode()
            return self.send(200, data, "application/json", {"Content-Disposition": 'attachment; filename="ftz-backup.json"'})
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            dst = os.path.join(d, "backup.db")
            out = sqlite3.connect(dst)
            con.backup(out)
            for t in db.CONTROL_TABLES:                   # accounts that predate multi-tenancy may linger here; they never go into a backup
                out.execute(f"DROP TABLE IF EXISTS {t}")
            out.commit()
            out.execute("VACUUM")
            out.close()
            with open(dst, "rb") as fh:
                data = fh.read()
        self.send(200, data, "application/octet-stream", {"Content-Disposition": 'attachment; filename="ftz-backup.db"'})

    def static(self, path):
        full = os.path.realpath(os.path.join(STATIC, path.lstrip("/")))
        if not full.startswith(os.path.realpath(STATIC) + os.sep) or not os.path.isfile(full):
            return self.json(404, {"errors": ["not found"]})
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        with open(full, "rb") as fh:
            data = fh.read()
        self.send(200, data, ctype + ("; charset=utf-8" if ctype.startswith("text") or "javascript" in ctype else ""))

    def do_GET(self): self.handle_any("GET")
    def do_HEAD(self): self.handle_any("GET")
    def do_POST(self): self.handle_any("POST")
    def do_PUT(self): self.handle_any("PUT")


def check_database():
    """PostgreSQL only: stop with a clear message (and a pause, so restarts do not hammer the login) if the database refuses us."""
    if not db.use_pg() or os.environ.get("FTZ_TEST_PG_URL"):
        return
    problem = pgcompat.preflight(log=lambda m: sys.stderr.write(m + "\n"))
    if problem:
        sys.stderr.write("FTZ cannot start: " + problem + "\n")
        sys.stderr.flush()
        time.sleep(int(os.environ.get("FTZ_DB_FAIL_PAUSE", "90")))      # a crash loop would trigger Supabase's login circuit breaker
        sys.exit(1)


def make_server(host="127.0.0.1", port=8214):
    check_database()
    con = db.connect_platform()
    try:
        notes = tenancy.bootstrap(con)
    except Exception as ex:
        if db.use_pg() and "does not exist" in str(ex):          # the platform layer has not been installed in this database yet
            sys.stderr.write("FTZ cannot start: the multi-client platform tables are missing. Apply supabase/migrations/20261211000000_platform.sql "
                             "to the database first (see SAAS.md), then restart.\n")
            sys.stderr.flush()
            time.sleep(int(os.environ.get("FTZ_DB_FAIL_PAUSE", "90")))      # do not crash-loop against the database
            sys.exit(1)
        raise
    demo = tenancy.get_org_by_slug(con, "demo")
    if auth.demo_enabled():
        demo = tenancy.ensure_demo_org(con)
    if demo:                                              # the demo login lives in its own client, never among real data
        notes += auth.seed_demo_user(con, demo["id"])
        if auth.demo_enabled():
            tcon = db.connect_tenant(demo)
            try:
                if seed_demo_data(tcon):
                    notes.append("demo mode: sample data loaded")
            finally:
                tcon.close()
    con.close()
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.notes = notes
    return srv


def main():
    host = os.environ.get("FTZ_HOST", "127.0.0.1")
    port = int(os.environ.get("FTZ_PORT") or os.environ.get("PORT") or 8214)
    srv = make_server(host, port)
    for n in srv.notes:
        print(n, flush=True)
    if os.environ.get("FTZ_RECON_AUTO", "1") != "0":     # daily reconciliation look-back
        stop = threading.Event()
        threading.Thread(target=recon.scheduler_loop, args=(stop, int(os.environ.get("FTZ_RECON_HOURS", "24"))), daemon=True).start()
    print(f"FTZ system on http://{host}:{port}  (database: {db.where()})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
