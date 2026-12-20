"""The doorway for the EDI gateway: one machine credential (FTZ_GATEWAY_TOKEN), not a user session, and no client's data beyond the jobs queued for filing.

    GET  /api/gateway/ping                         is the gateway allowed in, and is filing paused platform-wide
    GET  /api/gateway/jobs?gateway=ID&limit=N      lease queued jobs, across every client that has filing switched on
    POST /api/gateway/jobs/<company code>/<id>/result    progress of one job (sending / acked / nak / failed / retry)
    POST /api/gateway/responses                    a CBP response (NF records) for a client

The gateway never sees a user, a password hash or any record other than the lines it is to send. It holds each client's ABI password itself.
"""
import hmac
import os
import re

from . import db, tenancy
from .common import ApiError, need
from .edi import KILL_ENV
from .service import Service

MIN_TOKEN = 32
ID = re.compile(r"^[A-Za-z0-9._-]{1,40}$")


def enabled():
    return len(os.environ.get("FTZ_GATEWAY_TOKEN", "")) >= MIN_TOKEN


def check(header):
    """Constant-time check of 'Bearer <token>'. A missing or short server-side token switches the whole doorway off."""
    if not enabled():
        raise ApiError("the EDI gateway interface is not switched on", 404)
    given = (header or "")[7:].strip() if (header or "").startswith("Bearer ") else ""
    if not hmac.compare_digest(given.encode(), os.environ["FTZ_GATEWAY_TOKEN"].encode()):
        raise ApiError("invalid gateway credential", 401)


def _tx(con, fn):
    con.execute("BEGIN IMMEDIATE")
    try:
        out = fn()
        con.commit()
        return out
    except BaseException:
        con.rollback()
        raise


def _org(pcon, slug):
    org = tenancy.get_org_by_slug(pcon, str(slug or ""))
    need(org, "unknown company code", 404)
    need(not tenancy.access_problem(org), "this client's subscription is not active", 403)
    need("catair" in tenancy.features_of(org), "this client's plan has no CATAIR filing", 402)
    return org


def handle(pcon, method, path, body, query, header):
    check(header)
    gateway = str(query.get("gateway") or body.get("gateway") or "gateway")
    need(ID.match(gateway), "gateway id: letters, numbers . _ - only (max 40)")
    if method == "GET" and path == "/api/gateway/ping":
        return {"ok": True, "paused": os.environ.get(KILL_ENV) == "1"}
    if method == "GET" and path == "/api/gateway/jobs":
        if os.environ.get(KILL_ENV) == "1":
            return {"jobs": [], "paused": True}
        limit = max(1, min(int(query.get("limit") or 10), 50))
        jobs = []
        for org in tenancy.all_active_orgs(pcon):
            if len(jobs) >= limit or "catair" not in tenancy.features_of(org):
                continue
            con = db.connect_tenant(org)
            try:
                for j in _tx(con, lambda: Service(con, "gateway:" + gateway).gw_lease(gateway, limit - len(jobs))):
                    jobs.append(dict(j, company=org["slug"]))
            finally:
                con.close()
        return {"jobs": jobs, "paused": False}
    m = re.fullmatch(r"/api/gateway/jobs/([^/]+)/(\d+)/result", path)
    if method == "POST" and m:
        con = db.connect_tenant(_org(pcon, m[1]))
        try:
            return _tx(con, lambda: Service(con, "gateway:" + gateway).gw_result(int(m[2]), gateway, body))
        finally:
            con.close()
    if method == "POST" and path == "/api/gateway/responses":
        con = db.connect_tenant(_org(pcon, body.get("company")))
        try:
            return _tx(con, lambda: Service(con, "gateway:" + gateway).gw_response(gateway, body.get("text"), body.get("outbox_id")))
        finally:
            con.close()
    raise ApiError("not found", 404)
