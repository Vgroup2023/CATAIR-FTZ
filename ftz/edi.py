"""Electronic filing, app side: the transmit outbox, the CERT / PRODUCTION switch and the safeguards around them. Mixed into Service.

The app never connects to CBP or to a service center. Transmit only queues a job in `ft_outbox`; a separate EDI gateway (see EDI_GATEWAY.md)
collects queued jobs, wraps them in the batch envelope with the client's own credentials, sends them and reports back.
"""
import hashlib
import json
import os

from . import catair
from .common import need
from .db import audit, now, one, rows
from .ftfiling import compile_any

MODES = ("off", "cert", "prod")
KILL_ENV = "FTZ_EDI_KILL"                      # vendor-wide kill switch: set to 1 and nothing new can be queued
LIVE = ("queued", "sent")                      # a job in one of these states is still in flight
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
                "prod_ref": st.get("edi_prod_ref", ""), "killed": os.environ.get(KILL_ENV) == "1", "counts": counts}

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
        need(r["status"] == "queued" and not r["leased_by"], "Only a transmission that has not been collected yet can be canceled")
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
