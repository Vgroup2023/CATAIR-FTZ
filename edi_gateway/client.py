"""The gateway's connection to the FTZ Control app (standard library only)."""
import json
import urllib.error
import urllib.parse
import urllib.request


class AppError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class AppClient:
    def __init__(self, base_url, token, gateway_id="gateway-1", timeout=20):
        self.base, self.token, self.gateway, self.timeout = base_url.rstrip("/"), token, gateway_id, timeout

    def _call(self, method, path, body=None):
        data = json.dumps(dict(body or {}, gateway=self.gateway)).encode() if method == "POST" else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json", "User-Agent": "ftz-edi-gateway"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                msg = "; ".join(json.loads(e.read()).get("errors", []))
            except Exception:
                msg = e.reason
            raise AppError(e.code, msg or str(e.code))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise AppError(0, f"cannot reach the app: {e}")

    def ping(self):
        return self._call("GET", "/api/gateway/ping?" + urllib.parse.urlencode({"gateway": self.gateway}))

    def jobs(self, limit=10):
        return self._call("GET", "/api/gateway/jobs?" + urllib.parse.urlencode({"gateway": self.gateway, "limit": limit}))

    def result(self, company, job_id, state, **extra):
        return self._call("POST", f"/api/gateway/jobs/{urllib.parse.quote(company)}/{int(job_id)}/result", dict(extra, state=state))

    def response(self, company, text, outbox_id=None):
        return self._call("POST", "/api/gateway/responses", {"company": company, "text": text, "outbox_id": outbox_id})
