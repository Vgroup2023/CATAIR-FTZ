"""Offline stand-in for CBP / a service center, so the whole loop can be tested without any outside connection.

It checks a batch the way a receiver would (envelope, record lengths, record order), acknowledges or refuses it at transport level, then
produces CBP-style NF responses (NF90 / NF91 / NF95) for each transaction using the layouts in ftz/catair_fz.py. It is NOT CBP: it does not
know ACE's business rules, so passing it proves the plumbing, never that CBP will accept a filing. Real acceptance needs CERT testing.

Behaviour per transaction comes from `scenarios` (one entry used per transaction, then the default "accept"):
  accept | warning | reject | authorize | paperless | hold (no response at all) | garbled (a response that is not 80-character records)
  reject:004,028   a rejection that lists those Appendix P error codes (CBP's own names come from ftz/appendix_p.py), then the 082 "rejected" message
"""
import hashlib
from datetime import datetime

from ftz import appendix_p

FZ_CODES = {"A": "115", "B": "115", "C": "115", "D": "115", "F": "116", "G": "118", "H": "117", "I": "119", "J": "227", "K": "224"}
SCENARIOS = ("accept", "warning", "reject", "authorize", "paperless", "hold", "garbled")


class Ack:
    def __init__(self, accepted, ref, message, text):
        self.accepted, self.ref, self.message, self.text = accepted, ref, message, text


def _line(*parts):
    """parts: (start, end, value) with 1-based inclusive positions."""
    buf = [" "] * 80
    for start, end, value in parts:
        v = str(value)[:end - start + 1].ljust(end - start + 1)
        buf[start - 1:end] = v
    return "".join(buf)


class CbpSimulator:
    def __init__(self, scenarios=None, now=None):
        self.scenarios = list(scenarios or [])
        self.received, self.responses, self.admitted = [], [], set()
        self._n = 0
        self._now = now or datetime.now

    # ------------------------------------------------------------------ transport level
    def check_batch(self, text):
        lines = [x for x in text.replace("\r\n", "\n").split("\n") if x != ""]
        problems = []
        if len(lines) < 5:
            return ["batch too short: needs A, B, at least one transaction record, Y and Z"], lines
        for i, l in enumerate(lines, 1):
            if len(l) != 80:
                problems.append(f"record {i} is {len(l)} characters, not 80")
        if [lines[0][:1], lines[1][:1], lines[-2][:1], lines[-1][:1]] != ["A", "B", "Y", "Z"]:
            problems.append("batch must start with A and B records and end with Y and Z records")
        elif len(lines[0]) == 80:
            if not lines[0][8:14].strip() or " " in lines[0][8:14].strip():
                problems.append("A record: communication password missing or malformed")
            if lines[0][25:27] not in ("FT", "FZ") or lines[0][25:27] != lines[1][10:12]:
                problems.append("A and B records disagree on the application identifier (must be FT or FZ)")
            if not lines[1][7:10].strip() or lines[1][7:10] != lines[-2][7:10]:
                problems.append("B and Y records disagree on the filer code")
        return problems, lines

    def receive(self, text):
        self._n += 1
        ref = f"SIM{self._n:05d}-{hashlib.sha256(text.encode()).hexdigest()[:6].upper()}"
        problems, lines = self.check_batch(text)
        self.received.append({"ref": ref, "text": text, "problems": problems})
        if problems:
            msg = "; ".join(problems[:5])
            return Ack(False, ref, msg, f"NAK {ref} {msg}")
        app = lines[0][25:27]
        for l in lines[2:-2]:
            if app == "FT" and l[:2] == "10":
                self._respond(ref, self._ft(l))
            elif app == "FZ" and l[:2] == "10":
                self._respond(ref, self._fz(l))
        return Ack(True, ref, "", f"ACK {ref} RECORDS={len(lines) - 4}")

    # ------------------------------------------------------------------ CBP level
    def _scenario(self):
        return self.scenarios.pop(0) if self.scenarios else "accept"

    def _respond(self, ref, built):
        scenario, records = built
        if scenario == "hold" or not records:
            return
        text = "\n".join(records) if scenario != "garbled" else "THIS IS NOT A CATAIR RESPONSE\n" + "9" * 50
        self.responses.append({"id": f"{ref}-{len(self.responses) + 1}", "ref": ref, "text": text})

    def _stamp(self):
        t = self._now()
        return t.strftime("%y%m%d"), t.strftime("%H%M")

    def _ft(self, l):
        action, zone, yy, ctl, port, firms = l[2], l[3:12].strip(), l[12:14], l[14:22].strip(), l[23:27], l[52:56].strip()
        number = f"{zone}{yy}{ctl}"
        scenario, errors = self._scenario(), []
        if scenario.startswith("reject:"):
            scenario, errors = "reject", [c for c in scenario[7:].split(",") if c]
        if action == "A" and number in self.admitted and scenario == "accept":
            scenario, errors = "reject", ["002"]
        if scenario in ("accept", "warning", "authorize", "paperless") and action in ("A", "R"):
            self.admitted.add(number)
        disp, mtype, code, text = {
            "accept": ("B1", "02", {"D": "084", "S": "214"}.get(action, "083"), "SIMULATED: ACCEPTED"),
            "warning": ("B2", "03", "", "SIMULATED: ACCEPTED WITH WARNINGS"),
            "reject": ("B3", "01", "082", "SIMULATED REJECT"),
            "authorize": ("BF", "", "", "SIMULATED: ADMISSION AUTHORIZED"),
            "paperless": ("B4", "", "", "SIMULATED: PAPERLESS ADMISSION"),
            "hold": ("", "", "", ""), "garbled": ("", "", "", "")}[scenario]
        d, t = self._stamp()
        recs = [_line((1, 2, "90"), (3, 3, action), (4, 12, zone), (13, 14, yy), (15, 22, ctl), (23, 26, port), (27, 27, "N")),
                _line((1, 2, "91"), (3, 5, disp), (6, 8, "1"), (9, 43, number), (44, 49, d), (50, 53, t), (58, 61, firms))]
        if scenario == "reject":
            for c in errors:                                                   # one NF95 per error, with CBP's own name for the code
                known = appendix_p.lookup(c)
                recs.append(_line((1, 2, "95"), (3, 4, "01"), (5, 7, c), (8, 67, known["name"] if known else "SIMULATED ERROR")))
        if mtype:
            recs.append(_line((1, 2, "95"), (3, 4, mtype), (5, 7, code), (8, 67, text)))
        return scenario, recs

    def _fz(self, l):
        qual, ident, action = l[2], l[3:38].strip(), l[38:40].strip()
        scenario = self._scenario()
        if action not in FZ_CODES:
            scenario = "reject"
        d, t = self._stamp()
        ok = scenario in ("accept", "warning", "authorize", "paperless")
        recs = [_line((1, 2, "91"), (3, 5, "B6" if ok else "B7"), (6, 8, qual), (9, 43, ident), (44, 49, d), (50, 53, t)),
                _line((1, 2, "95"), (3, 4, "02" if ok else "01"), (5, 7, FZ_CODES.get(action, "120") if ok else "120"),
                      (8, 67, "SIMULATED: ACCEPTED" if ok else "SIMULATED REJECT: FZ TRANSACTION DATA ERROR"))]
        return scenario, recs
