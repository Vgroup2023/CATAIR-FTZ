"""Turn a leased job into the file a transport sends: the app's records inside the client's own A/B ... Y/Z envelope."""
import hashlib

from ftz import catair


class BatchError(Exception):
    pass


def build_batch(job, password, eol="\n"):
    lines = list(job["records"])
    if not lines or any(len(x) != catair.RECORD_LEN for x in lines):
        raise BatchError("the records are not 80-character CATAIR records")
    if hashlib.sha256(catair.render_file(lines, None, None, "\n").encode()).hexdigest() != job["sha256"]:
        raise BatchError("the records received do not match their fingerprint; nothing was sent")
    profile = job["profile"]
    head, tail, errs = catair.build_envelope({k: profile.get(k) for k in ("site_code", "sender_id", "office_code", "filer_code", "port_code")},
                                              password, app=job["kind"])
    if errs:
        raise BatchError("; ".join(errs))
    return catair.render_file(lines, head, tail, eol)
