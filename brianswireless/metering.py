"""Real-time metering. The network asks for a grant, reports use, asks again."""
import contextlib
import json
import re
import uuid

from .store import MB, CarrierError, normalize, whole


class Metering:
    def is_emergency(self, dest):
        return str(dest).strip().lstrip("+") in self.cfg["emergency_numbers"]

    def used(self, line, service):
        row = self.one("SELECT used FROM usage WHERE line=? AND cycle_id=? AND service=?",
                       line["id"], line["cycle_id"], service)
        return row["used"] if row else 0

    def _add_usage(self, line, service, amount):
        self.db.execute("INSERT INTO usage VALUES(?,?,?,?) ON CONFLICT DO UPDATE SET used=used+excluded.used",
                        (line["id"], line["cycle_id"], service, amount))

    def _allowance(self, line, service):
        p = self.plan(line["plan"])
        limit, unit = {"data": ("data_mb", MB), "voice": ("voice_min", 60), "sms": ("sms", 1)}[service]
        return None if p[limit] is None else p[limit] * unit

    def _left(self, line, service, but=None):
        """Allowance not yet used or promised to another open session."""
        limit = self._allowance(line, service)
        if limit is None:
            return None
        held = self.one("SELECT COALESCE(SUM(granted),0) g FROM sessions WHERE open=1 AND rate=0 AND line=? "
                        "AND service=? AND id IS NOT ?", line["id"], service, but)["g"]
        return limit - self.used(line, service) - held

    def _rate(self, dest, service):
        if any(dest.startswith(p) for p in self.cfg["blocked_prefixes"]):
            raise CarrierError("blocked_destination", f"calls and texts to {dest} are not offered")
        best = max((p for p in self.cfg["rates"] if dest.startswith(p)), key=len, default=None)
        if best is None:
            raise CarrierError("blocked_destination", f"no rate is set for {dest}")
        return self.cfg["rates"][best][f"{service}_cents"]

    def _serving_line(self, imsi):
        line = self.one("SELECT * FROM lines WHERE imsi=? AND status!='terminated'", imsi)
        if line is None:
            raise CarrierError("no_line", "this SIM has no service")
        if line["status"] not in ("active", "grace"):
            raise CarrierError("not_active", f"line is {line['status']}")
        return line

    def find_imsi(self, who):
        """The SIM now serving a phone number, or `who` itself if it is one of our SIMs."""
        if re.fullmatch(r"\d{14,15}", who) and self.one("SELECT 1 FROM sims WHERE imsi=?", who):
            return who
        try:
            row = self.one("SELECT imsi FROM lines WHERE msisdn=? AND status!='terminated'", normalize(who))
        except CarrierError:
            row = None
        return row["imsi"] if row else None

    def _emergency(self, imsi, service, dest):
        """Always allowed: no SIM, no money and no working database required."""
        sid = uuid.uuid4().hex
        try:
            self.db.execute("PRAGMA busy_timeout=200")   # never keep a 911 call waiting on a busy database
            with self.tx() as db:
                db.execute("INSERT INTO sessions(id,imsi,service,dest,opened,last_seen,open) VALUES(?,?,?,?,?,?,0)",
                           (sid, str(imsi), service, str(dest), self.now(), self.now()))
        except Exception:   # the call matters more than the record of it
            pass
        finally:
            with contextlib.suppress(Exception):
                self.db.execute("PRAGMA busy_timeout=15000")
        return {"session": sid, "emergency": True, "granted": None}

    def _grant(self, s, line):
        """Work out what the session may use next; store what is held for it."""
        reply = {"session": s["id"], "granted": 0}
        reserved = 0
        if s["rate"]:
            done = -(-s["used"] // 60)
            afford = max(0, self.available(line["account"])) // s["rate"]
            minutes = min(done + afford, done + self.cfg["quota_minutes"])
            reply["granted"] = max(0, minutes * 60 - s["used"])
            reserved = (minutes - done) * s["rate"]
        else:
            quota = self.cfg["quota_mb"] * MB if s["service"] == "data" else self.cfg["quota_minutes"] * 60
            left = self._left(line, s["service"], s["id"])
            plan = self.plan(line["plan"])
            if s["service"] == "data":
                reply["kbps"] = plan["full_kbps"]
            if left is None or left > 0:
                reply["granted"] = quota if left is None else min(quota, left)
                if left is not None and left <= quota and s["service"] == "data" and not plan["slow_kbps"]:
                    reply["last"] = True   # data stops when this is used
            elif s["service"] == "data" and plan["slow_kbps"]:
                reply["granted"], reply["kbps"], reply["slowed"] = quota, plan["slow_kbps"], True
        if not reply["granted"]:
            reply["reason"] = "out_of_balance" if s["rate"] else "allowance_used"
        self.db.execute("UPDATE sessions SET granted=?, reserved=?, open=?, last_reply=? WHERE id=?",
                        (reply["granted"], reserved, int(reply["granted"] > 0), json.dumps(reply), s["id"]))
        return reply

    def open_session(self, imsi, service, dest="", ref=None):
        """Start a data connection or an outgoing call.

        With `ref`, the network's own name for the session, asking twice opens one session.
        """
        if service not in ("data", "voice"):
            raise CarrierError("bad_value", "service must be data or voice")
        if service == "voice" and self.is_emergency(dest):
            return self._emergency(imsi, service, dest)
        dest = normalize(dest) if service == "voice" else str(dest)
        with self.tx() as db:
            sid = ref or uuid.uuid4().hex
            old = self.one("SELECT * FROM sessions WHERE id=?", sid)
            if old:
                if (old["imsi"], old["service"], old["dest"], old["seq"]) != (imsi, service, dest, 0):
                    raise CarrierError("reference_reused", "this session name was already used")
                return json.loads(old["last_reply"])
            line = self._serving_line(imsi)
            rate = self._rate(dest, "voice") if service == "voice" else 0
            db.execute("INSERT INTO sessions(id,line,imsi,service,dest,opened,last_seen,rate) VALUES(?,?,?,?,?,?,?,?)",
                       (sid, line["id"], imsi, service, dest, self.now(), self.now(), rate))
            return self._grant(self.get("sessions", sid), line)

    def report(self, session, seq, used, final=False, gaps=False):
        """Record bytes or seconds used since the last report. Resending a report is harmless.

        `gaps` accepts skipped numbers, for networks that do not repeat a lost report.
        """
        whole(seq, "seq", 1)
        whole(used, "used")
        body = json.dumps([seq, used, bool(final)])
        with self.tx() as db:
            s = self.get("sessions", session)
            if s["line"] is None:
                return {"session": session, "emergency": True, "granted": None}
            if s["last_report"] == body:
                return json.loads(s["last_reply"])
            if seq <= s["seq"] or (seq > s["seq"] + 1 and not gaps):
                raise CarrierError("bad_sequence", f"expected report {s['seq'] + 1}, got {seq}")
            line = self.get("lines", s["line"])
            total = s["used"] + used
            charged = s["charged"]
            if s["rate"]:
                cost = -(-total // 60) * s["rate"] - charged
                # The network can overrun a grant. That is the carrier's loss, never a debt.
                others = self.available(line["account"]) + (s["reserved"] if s["open"] else 0)
                cost = max(0, min(cost, others))
                if cost:
                    self.post("call", f"Call to {s['dest']}",
                              {f"customer:{line['account']}": -cost, "revenue": cost})
                charged += cost
            else:
                self._add_usage(line, s["service"], used)
            db.execute("UPDATE sessions SET seq=?, used=?, charged=?, granted=0, reserved=0, last_seen=? WHERE id=?",
                       (seq, total, charged, self.now(), session))
            if final or not s["open"] or line["status"] not in ("active", "grace"):
                db.execute("UPDATE sessions SET open=0 WHERE id=?", (session,))
                reply = {"session": session, "granted": 0, "reason": "closed"}
            else:
                reply = self._grant(self.get("sessions", session), line)
            db.execute("UPDATE sessions SET last_report=?, last_reply=? WHERE id=?",
                       (body, json.dumps(reply), session))
            return reply

    def send_text(self, imsi, dest, ref):
        """Authorise one outgoing text. The same ref is never charged twice."""
        if self.is_emergency(dest):
            return self._emergency(imsi, "sms", dest)
        if not ref:
            raise CarrierError("bad_value", "a unique reference is required")
        dest, sid = normalize(dest), f"sms:{imsi}:{ref}"
        with self.tx() as db:
            old = self.one("SELECT * FROM sessions WHERE id=?", sid)
            if old:
                if old["dest"] != dest:
                    raise CarrierError("reference_reused", f"reference {ref} was used for another text")
                return {"allowed": True, "cost_cents": old["charged"]}
            line = self._serving_line(imsi)
            rate = self._rate(dest, "sms")
            if rate:
                if rate > self.available(line["account"]):
                    raise CarrierError("insufficient_funds", "not enough balance for this text")
                self.post("text", f"Text to {dest}", {f"customer:{line['account']}": -rate, "revenue": rate})
            else:
                left = self._left(line, "sms")
                if left is not None and left < 1:
                    raise CarrierError("allowance_used", "text allowance is used up")
                self._add_usage(line, "sms", 1)
            db.execute("INSERT INTO sessions(id,line,imsi,service,dest,opened,last_seen,used,rate,charged,open) "
                       "VALUES(?,?,?,'sms',?,?,?,1,?,?,0)",
                       (sid, line["id"], imsi, dest, self.now(), self.now(), rate, rate))
            return {"allowed": True, "cost_cents": rate}

    def _close_sessions(self, line):
        self.db.execute("UPDATE sessions SET open=0, granted=0, reserved=0 WHERE line=? AND open!=0", (line,))

    def expire_sessions(self):
        """Release what is held by silent sessions. One that was only idle resumes with its next report."""
        with self.tx() as db:
            return db.execute("UPDATE sessions SET open=2, granted=0, reserved=0 WHERE open=1 AND last_seen<=?",
                              (self.now() - self.cfg["session_timeout_seconds"],)).rowcount
