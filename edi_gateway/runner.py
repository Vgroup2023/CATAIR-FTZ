"""The gateway loop: lease jobs, build the batch, report intent, send, report the answer, fetch and record CBP's responses.

Safety rules (see EDI_GATEWAY.md):
  * "sending" is reported to the app BEFORE a batch leaves. If this process then dies, the job stays "sent" and a person decides.
  * Only a failure that provably happened before anything left (TransportDown) is retried automatically, with backoff, up to max_attempts.
  * An unknown outcome is never retried by the gateway.
  * A transport that cannot carry the job's environment (the simulator and production) refuses it; nothing is reported as sent.
"""
import json
import os
import sys
import threading

from .batch import BatchError, build_batch
from .client import AppError
from .credentials import MissingCredential
from .transports import TransportDown, TransportUnknown


class Journal:
    """batch reference -> (company, job id): lets a response that arrives later be filed under the right client, even after a restart."""
    def __init__(self, path=None):
        self.path, self.map = path, {}
        if path and os.path.exists(path):
            with open(path) as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                        self.map[r["ref"]] = (r["company"], r["job"])
                    except (ValueError, KeyError):
                        continue

    def add(self, ref, company, job):
        self.map[ref] = (company, job)
        if self.path:
            with open(self.path, "a") as fh:
                fh.write(json.dumps({"ref": ref, "company": company, "job": job}) + "\n")

    def get(self, ref):
        return self.map.get(ref)


class Gateway:
    def __init__(self, client, transport, credentials, journal=None, max_attempts=6, alert=None, batch_size=10):
        self.client, self.transport, self.creds = client, transport, credentials
        self.journal, self.max_attempts, self.batch_size = journal or Journal(), max_attempts, batch_size
        self.alerts, self.dead, self._alert = [], [], alert

    def alert(self, msg):
        self.alerts.append(msg)
        sys.stderr.write(f"ALERT: {msg}\n")
        if self._alert:
            self._alert(msg)

    def paused(self):
        return os.environ.get("FTZ_GATEWAY_PAUSED") == "1"

    # ------------------------------------------------------------------ one pass
    def run_once(self):
        stats = {"leased": 0, "acked": 0, "nak": 0, "failed": 0, "retry": 0, "unknown": 0, "skipped": 0, "responses": 0, "dead": 0, "paused": False}
        if self.paused():
            stats["paused"] = True
            return stats
        got = self.client.jobs(self.batch_size)
        if got.get("paused"):
            stats["paused"] = True
            return stats
        for job in got["jobs"]:
            stats["leased"] += 1
            stats[self.process(job)] += 1
        for k, v in self.collect().items():
            stats[k] += v
        return stats

    # ------------------------------------------------------------------ one job
    def _fail(self, job, message):
        self.client.result(job["company"], job["id"], "failed", message=message)
        self.alert(f"job {job['id']} ({job['company']}) failed: {message}")
        return "failed"

    def process(self, job):
        co, jid = job["company"], job["id"]
        if not self.transport.supports(job["env"]):
            return self._fail(job, f"this gateway's '{self.transport.name}' transport cannot carry {job['env']} filings; nothing was sent")
        try:
            text = build_batch(job, self.creds.password_for(co))
        except (MissingCredential, BatchError) as e:
            return self._fail(job, str(e))
        try:
            self.client.result(co, jid, "sending")                      # intent first: from here a crash means "unknown", never "send again"
        except AppError as e:
            if e.status in (404, 409):
                return "skipped"                                             # not ours any more (lease lost, canceled): do nothing
            raise
        try:
            res = self.transport.send(text, job)
        except TransportDown as e:
            if job["attempts"] >= self.max_attempts:
                return self._fail(job, f"gave up after {job['attempts']} attempts: {e}")
            delay = min(30 * 2 ** (job["attempts"] - 1), 3600)
            self.client.result(co, jid, "retry", message=str(e)[:300], delay_seconds=delay, nothing_sent=True)
            return "retry"
        except TransportUnknown as e:
            self.alert(f"job {jid} ({co}): outcome unknown ({e}). It was NOT retried; check with the service center and use 'Not received: send again' only if it did not arrive.")
            return "unknown"
        except Exception as e:                                         # anything unexpected after we said "sending" is treated as unknown
            self.alert(f"job {jid} ({co}): unexpected error while sending ({e!r}); left as sent, not retried")
            return "unknown"
        if res.ref:
            self.journal.add(res.ref, co, jid)
        self.client.result(co, jid, "acked" if res.accepted else "nak", message=res.message[:300], batch_ref=res.ref, ack_text=res.ack_text, transport=self.transport.name)
        if not res.accepted:
            self.alert(f"job {jid} ({co}) was refused by the transport: {res.message}")
        return "acked" if res.accepted else "nak"

    # ------------------------------------------------------------------ CBP answers
    def collect(self):
        stats = {"responses": 0, "dead": 0}
        for mid, ref, text in self.transport.poll():
            meta = self.journal.get(ref)
            if not meta:
                self.dead.append({"id": mid, "ref": ref, "text": text, "why": "unknown batch reference"})
                self.alert(f"response {mid} belongs to no known batch ({ref}); kept in the dead-letter list")
                self.transport.done(mid)
                stats["dead"] += 1
                continue
            try:
                self.client.response(meta[0], text, meta[1])
            except AppError as e:
                if e.status == 0:
                    continue                                           # the app is unreachable: leave it, try next pass
                self.dead.append({"id": mid, "ref": ref, "text": text, "why": str(e)})
                self.alert(f"response {mid} for {meta[0]} could not be recorded: {e}")
                self.transport.done(mid)
                stats["dead"] += 1
                continue
            self.transport.done(mid)
            stats["responses"] += 1
        return stats

    # ------------------------------------------------------------------ forever
    def serve(self, stop=None, every=15):
        stop = stop or threading.Event()
        while not stop.is_set():
            try:
                self.run_once()
            except AppError as e:
                self.alert(f"cannot work with the app right now: {e}")
            except Exception as e:
                self.alert(f"unexpected gateway error: {e!r}")
            stop.wait(every)
