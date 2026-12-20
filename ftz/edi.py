"""Electronic filing, app side: the transmit outbox, the CERT / PRODUCTION switch and the safeguards around them. Mixed into Service.

The app never connects to CBP or to a service center. Transmit only queues a job in `ft_outbox`; a separate EDI gateway (see EDI_GATEWAY.md)
collects queued jobs, wraps them in the batch envelope with the client's own credentials, sends them and reports back.
"""
import hashlib
import json
import os
from datetime import datetime, timedelta

from . import catair
from .common import need
from .db import audit, now, one, rows
from .ftfiling import compile_any

MODES = ("off", "cert", "prod")
KILL_ENV = "FTZ_EDI_KILL"                      # vendor-wide kill switch: set to 1 and nothing new can be queued
LIVE = ("queued", "sent")                      # a job in one of these states is still in flight
GW_STATES = ("sending", "acked", "nak", "failed", "retry")
LEASE_SECONDS = 120
STALE_SENT_HOURS = 1                           # a job sent but never answered for this long is flagged on the screen


def stamp(delta=0):
    return (datetime.now() + timedelta(seconds=delta)).isoformat(timespec="seconds")


PROFILE = (("site_code", "ABI site code"), ("sender_id", "ABI sender ID"), ("filer_code", "ABI filer code"), ("port_code", "ABI port code"))


class EdiMixin:
    def _edi_missing(self):
        abi, st = self.abi_profile(), self.settings()
        miss = [label for key, label in PROFILE if not abi.get(key)]
        if not st.get("abi_service_center"):
            miss.append("Service center")
        return miss

    def edi_state(self):
        st = self.settings()
        counts = {r["status"]: r["n"] for r in rows(self.con, "SELECT status, COUNT(*) AS n FROM ft_outbox GROUP BY status")}
        return {"mode": st.get("edi_mode", "off"), "missing": self._edi_missing(), "service_center": st.get("abi_service_center", ""),
                "filer_code": st.get("abi_filer_code", ""), "prod_by": st.get("edi_prod_by", ""), "prod_at": st.get("edi_prod_at", ""),
                "prod_ref": st.get("edi_prod_ref", ""), "killed": os.environ.get(KILL_ENV) == "1", "counts": counts,
                "stale_sent": one(self.con, "SELECT COUNT(*) AS n FROM ft_outbox WHERE status='sent' AND sent_at<?", (stamp(-3600 * STALE_SENT_HOURS),))["n"]}

    def _edi_put(self, key, value):
        self.con.execute("UPDATE settings SET value=? WHERE key=?", (value, key))

    def edi_set_mode(self, d):
        """off / cert / prod. Production needs the filer code typed back and the reference of CBP's written sign-off."""
        mode = str(d.get("mode") or "").lower()
        need(mode in MODES, "mode must be off, cert or prod")
        cur = self.settings().get("edi_mode", "off")
        if mode != "off":
            miss = self._edi_missing()
            need(not miss, "Complete these under Setup → Settings first: " + ", ".join(miss))
        if mode == "prod":
            filer = self.settings().get("abi_filer_code", "")
            need(str(d.get("confirm_filer") or "").strip().upper() == filer, "Type the filer code to confirm switching on production filing")
            ref = str(d.get("signoff_ref") or "").strip()
            need(len(ref) >= 3, "Enter the reference of CBP's written sign-off for production")
            self._edi_put("edi_prod_by", self.user)
            self._edi_put("edi_prod_at", now())
            self._edi_put("edi_prod_ref", ref[:120])
        self._edi_put("edi_mode", mode)
        audit(self.con, self.user, "edi_mode", "settings", "-", {"from": cur, "to": mode, "signoff_ref": str(d.get("signoff_ref") or "")[:120] if mode == "prod" else None})
        return self.edi_state()

    @staticmethod
    def _edi_public(r):
        return {k: r[k] for k in ("id", "filing_id", "env", "status", "attempts", "batch_ref", "sha256", "line_count", "last_error", "created_by",
                                  "created_at", "approved_by", "approved_at", "sent_at", "updated_at") if k in r.keys()}

    def edi_outbox(self, filing_id=None):
        sql = ("SELECT o.*, f.label, f.admission_number, f.kind FROM ft_outbox o JOIN ft_filings f ON f.id=o.filing_id"
               + (" WHERE o.filing_id=?" if filing_id else "") + " ORDER BY o.id DESC LIMIT 200")
        out = []
        for r in rows(self.con, sql, (filing_id,) if filing_id else ()):
            row = self._edi_public(r)
            row.update(label=r["label"], admission_number=r["admission_number"], kind=r["kind"])
            out.append(row)
        return out

    def edi_transmit(self, fid, d):
        """Queue a filing for the gateway. Safe to press twice: a job already in flight, or already acknowledged, is not queued again."""
        st = self.settings()
        mode = st.get("edi_mode", "off")
        need(os.environ.get(KILL_ENV) != "1", "Electronic filing is paused by the platform operator. Nothing can be queued right now.")
        need(mode in ("cert", "prod"), "Electronic filing is switched off. An admin turns it on under CATAIR FT Filing → Electronic filing.")
        miss = self._edi_missing()
        need(not miss, "Complete these under Setup → Settings first: " + ", ".join(miss))
        r = self._ft_row(fid)
        kind = r["kind"] or "FT"
        res = compile_any(kind, json.loads(r["data"]))
        need(res["ok"], "Fix these before transmitting: " + "; ".join(res["errors"][:5]))
        need(not (res["action"] == "A" and r["status"] in ("accepted", "authorized") and kind == "FT"),
             "This admission is already accepted by CBP. Use Replace or Delete if it must change.")
        env = mode.upper()
        if env == "PROD":
            need(str(d.get("confirm_filer") or "").strip().upper() == st.get("abi_filer_code", ""),
                 "Type the filer code to confirm this transmission to CBP production")
        body = [x["text"] for x in res["records"]]
        digest = hashlib.sha256(catair.render_file(body, None, None, "\n").encode()).hexdigest()
        same = rows(self.con, "SELECT * FROM ft_outbox WHERE filing_id=? AND env=? AND sha256=? ORDER BY id", (fid, env, digest))
        live = [x for x in same if x["status"] in LIVE]
        if live:
            return dict(self._edi_public(live[-1]), duplicate=True)
        need(not any(x["status"] == "acked" for x in same),
             "These exact records were already sent and acknowledged. Change the filing, or use Replace or Delete.")
        key = f"{fid}:{env}:{digest[:16]}:{len(same)}"
        t = now()
        oid = self.con.execute("""INSERT INTO ft_outbox(filing_id,env,status,idempotency_key,sha256,line_count,created_by,created_at,approved_by,approved_at,updated_at)
                                  VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (fid, env, "queued", key, digest, len(body), self.user, t, self.user, t, t)).lastrowid
        self.con.execute("INSERT INTO ft_transmissions(outbox_id,ts,direction,transport,sha256,size,body) VALUES(?,?,?,?,?,?,?)",
                         (oid, t, "out", "", digest, sum(len(x) for x in body), "\n".join(body)))
        audit(self.con, self.user, "transmit_queued", "ft_filing", fid, {"outbox": oid, "env": env, "records": len(body), "sha256": digest})
        return self._edi_public(one(self.con, "SELECT * FROM ft_outbox WHERE id=?", (oid,)))

    def _outbox_row(self, oid):
        r = one(self.con, "SELECT * FROM ft_outbox WHERE id=?", (oid,))
        need(r, "transmission not found", 404)
        return r

    def edi_cancel(self, oid):
        """Cancel a job the gateway has not picked up yet."""
        r = self._outbox_row(oid)
        need(r["status"] == "queued" and (not r["leased_by"] or (r["leased_until"] or "") < now()), "Only a transmission that has not been collected yet can be canceled")
        self.con.execute("UPDATE ft_outbox SET status='canceled', updated_at=? WHERE id=?", (now(), oid))
        audit(self.con, self.user, "transmit_canceled", "ft_filing", r["filing_id"], {"outbox": oid})
        return self._edi_public(self._outbox_row(oid))

    def edi_retry(self, oid, d):
        """Queue the filing again after a NAK, a failure or a cancel. A job with no answer (sent) is only re-queued once the user confirms CBP never received it."""
        r = self._outbox_row(oid)
        if r["status"] == "sent":
            need(d.get("confirm_not_received") is True, "This was sent and no answer came back. Confirm with CBP or your service center that it was NOT received before sending it again.")
            self.con.execute("UPDATE ft_outbox SET status='failed', last_error=?, updated_at=? WHERE id=?",
                             (f"marked not received by {self.user}", now(), oid))
            audit(self.con, self.user, "transmit_marked_not_received", "ft_filing", r["filing_id"], {"outbox": oid})
        else:
            need(r["status"] in ("nak", "failed", "canceled"), "Only a rejected, failed or canceled transmission can be sent again")
        return self.edi_transmit(r["filing_id"], d)

    # ------------------------------------------------------------------ the gateway's side (called only through ftz/gateway_api.py)
    def gw_lease(self, gateway, limit=10, seconds=LEASE_SECONDS):
        """Hand queued jobs to the gateway. Only jobs of the environment this client has switched on are handed out, so a CERT job can never go to
        production and a production job never goes out while the client is in test. Each job is leased to one gateway at a time."""
        st = self.settings()
        mode = st.get("edi_mode", "off")
        if mode not in ("cert", "prod") or self._edi_missing():
            return []
        env, t, out = mode.upper(), now(), []
        for c in rows(self.con, """SELECT id FROM ft_outbox WHERE status='queued' AND env=? AND (next_attempt_at IS NULL OR next_attempt_at<=?)
                                   AND (leased_until IS NULL OR leased_until<?) ORDER BY id LIMIT ?""", (env, t, t, int(limit))):
            got = self.con.execute("""UPDATE ft_outbox SET leased_by=?, leased_until=?, attempts=attempts+1, updated_at=?
                                      WHERE id=? AND status='queued' AND (leased_until IS NULL OR leased_until<?)""", (gateway, stamp(seconds), t, c["id"], t))
            if got.rowcount != 1:
                continue
            r = one(self.con, "SELECT * FROM ft_outbox WHERE id=?", (c["id"],))
            tx = one(self.con, "SELECT body FROM ft_transmissions WHERE outbox_id=? AND direction='out' ORDER BY id LIMIT 1", (r["id"],))
            lines = (tx["body"] if tx else "").split("\n")
            digest = hashlib.sha256(catair.render_file(lines, None, None, "\n").encode()).hexdigest() if tx else ""
            if digest != r["sha256"]:
                self._gw_set(r["id"], "failed", gateway, "The stored records do not match their fingerprint; nothing was sent")
                continue
            f = one(self.con, "SELECT kind, admission_number, label FROM ft_filings WHERE id=?", (r["filing_id"],))
            out.append({"id": r["id"], "filing_id": r["filing_id"], "kind": f["kind"] or "FT", "admission_number": f["admission_number"], "env": env,
                        "idempotency_key": r["idempotency_key"], "sha256": r["sha256"], "attempts": r["attempts"], "records": lines,
                        "profile": dict(self.abi_profile(), service_center=st.get("abi_service_center", ""))})
        return out

    def _gw_set(self, oid, state, gateway, message="", batch_ref=None):
        status = {"failed": "failed", "nak": "nak", "acked": "acked", "sending": "sent"}[state]
        t = now()
        self.con.execute("""UPDATE ft_outbox SET status=?, last_error=?, updated_at=?, leased_by=NULL, leased_until=NULL, batch_ref=COALESCE(?, batch_ref),
                            sent_at=CASE WHEN ?='sent' THEN ? ELSE sent_at END WHERE id=?""", (status, (message or None) if state != "acked" else None, t, batch_ref, status, t, oid))
        r = self._outbox_row(oid)
        audit(self.con, "gateway:" + gateway, "transmit_" + {"sending": "sent"}.get(state, state), "ft_filing", r["filing_id"],
              {"outbox": oid, "env": r["env"], "message": (message or "")[:200], "batch_ref": batch_ref})
        return r

    def gw_result(self, oid, gateway, d):
        """The gateway reports progress. sending is posted BEFORE anything leaves the building, so a crash afterwards leaves the job at sent
        (answer unknown: a person decides), never silently re-sent. retry is only allowed before sending."""
        state, message = str(d.get("state") or ""), str(d.get("message") or "")[:500]
        need(state in GW_STATES, "state must be one of: " + ", ".join(GW_STATES))
        r = self._outbox_row(oid)
        need(r["env"] == self.settings().get("edi_mode", "off").upper() or r["status"] == "sent", "This job's environment is no longer switched on for this client", 409)
        if state == "sending":
            if r["status"] == "sent":
                return self._edi_public(r)                                           # the gateway repeated itself
            need(r["status"] == "queued" and r["leased_by"] == gateway and (r["leased_until"] or "") >= now(), "This job is not leased to you, or the lease ran out", 409)
            self.con.execute("UPDATE ft_outbox SET status='sent', sent_at=?, updated_at=?, batch_ref=COALESCE(?, batch_ref) WHERE id=?",
                             (now(), now(), d.get("batch_ref"), oid))
            audit(self.con, "gateway:" + gateway, "transmit_sent", "ft_filing", r["filing_id"], {"outbox": oid, "env": r["env"]})
            return self._edi_public(self._outbox_row(oid))
        if state == "retry":
            held = r["leased_by"] == gateway and (r["status"] == "queued" or (r["status"] == "sent" and d.get("nothing_sent") is True))
            need(held, "Only a job that has not left the gateway can be retried", 409)
            delay = max(1, min(int(d.get("delay_seconds") or 60), 3600))
            self.con.execute("UPDATE ft_outbox SET status='queued', sent_at=NULL, leased_by=NULL, leased_until=NULL, next_attempt_at=?, last_error=?, updated_at=? WHERE id=?",
                             (stamp(delay), message, now(), oid))
            audit(self.con, "gateway:" + gateway, "transmit_retry", "ft_filing", r["filing_id"], {"outbox": oid, "message": message[:200], "in_seconds": delay})
            return self._edi_public(self._outbox_row(oid))
        want = {"acked": ("sent",), "nak": ("sent",), "failed": ("queued", "sent")}[state]
        if r["status"] == {"acked": "acked", "nak": "nak", "failed": "failed"}[state]:
            return self._edi_public(r)
        need(r["status"] in want, f"A job that is {r['status']} cannot be marked {state}", 409)
        if r["status"] == "queued":
            need(r["leased_by"] == gateway, "This job is not leased to you", 409)
        if d.get("ack_text"):
            body = str(d["ack_text"])[:20000]
            self.con.execute("INSERT INTO ft_transmissions(outbox_id,ts,direction,transport,sha256,size,body) VALUES(?,?,?,?,?,?,?)",
                             (oid, now(), "in", str(d.get("transport") or "")[:40], hashlib.sha256(body.encode()).hexdigest(), len(body), body))
        return self._edi_public(self._gw_set(oid, state, gateway, message, d.get("batch_ref")))

    def gw_response(self, gateway, text, outbox_id=None):
        """A CBP response (NF records) came back. Recorded against the job's filing, which moves to accepted / rejected / authorized."""
        need(str(text or "").strip(), "empty response")
        text = str(text)[:300_000]
        pinned = None
        if outbox_id:
            pinned = self._outbox_row(int(outbox_id))
            body = text[:20000]
            self.con.execute("INSERT INTO ft_transmissions(outbox_id,ts,direction,transport,sha256,size,body) VALUES(?,?,?,?,?,?,?)",
                             (pinned["id"], now(), "in", "response", hashlib.sha256(text.encode()).hexdigest(), len(text), body))
        self.user = "gateway:" + gateway
        out = self.ft_response({"text": text, "filing_id": pinned["filing_id"] if pinned else None})
        return {"matched": out["matched"], "outcomes": [r["outcome"] for r in out["results"]], "problems": out["problems"]}
