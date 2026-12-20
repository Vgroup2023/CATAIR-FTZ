"""Per-client ABI communication passwords. They live only in the gateway's own secret (FTZ_GATEWAY_CREDENTIALS, a JSON object
{"<company code>": {"abi_password": "ABC123"}}), never in the app's database, and are never logged or sent back."""
import json
import os


class MissingCredential(Exception):
    pass


class Credentials:
    def __init__(self, data=None):
        self._data = {str(k): dict(v) for k, v in (data or {}).items()}

    @classmethod
    def from_env(cls):
        raw = os.environ.get("FTZ_GATEWAY_CREDENTIALS", "")
        try:
            return cls(json.loads(raw) if raw.strip() else {})
        except ValueError:
            raise MissingCredential("FTZ_GATEWAY_CREDENTIALS is not valid JSON")

    def password_for(self, company):
        pw = (self._data.get(company) or {}).get("abi_password")
        if not pw:
            raise MissingCredential(f"no ABI password is configured at the gateway for company '{company}'")
        return pw

    def __repr__(self):
        return f"Credentials(clients={sorted(self._data)})"
