"""Customers, SIM cards, phone numbers, SIM authentication, number transfers."""
import json
import os
import re
import secrets

from . import crypto
from .store import DAY, CarrierError, normalize, whole

SQN_STEP, SQN_MAX = 32, 2 ** 48


def luhn(digits):
    total = 0
    for i, d in enumerate(reversed(digits)):
        n = int(d) * (2 if i % 2 == 0 else 1)
        total += n - 9 if n > 9 else n
    return str(-total % 10)


class Service:
    # --- customers -----------------------------------------------------------

    def add_account(self, name, email, state, pin):
        self._check_new_pin(pin)
        if not str(name).strip() or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", str(email)):
            raise CarrierError("bad_value", "a name and a valid email are required")
        if not re.fullmatch(r"[A-Z]{2}", str(state)):
            raise CarrierError("bad_value", "state must be two capital letters, such as CA")
        with self.tx() as db:
            return db.execute("INSERT INTO accounts(name,email,state,pin,created) VALUES(?,?,?,?,?)",
                              (name.strip(), email, state, self.vault.hash_pin(pin), self.now())).lastrowid

    def _check_new_pin(self, pin):
        if not re.fullmatch(r"\d{6,12}", str(pin)) or len(set(pin)) < 3 or pin in "01234567890123456789" \
                or pin in "98765432109876543210":
            raise CarrierError("weak_pin", "the PIN must be 6 to 12 digits and not a simple pattern")

    def check_pin(self, account, pin):
        """Five wrong tries lock the PIN for an hour. Failures are kept even though this raises."""
        with self.tx() as db:
            a = self.get("accounts", account)
            if a["pin_locked_until"] > self.now():
                raise CarrierError("pin_locked", "too many wrong PINs; try again in an hour")
            ok = self.vault.pin_ok(str(pin), a["pin"])
            fails = 0 if ok else a["pin_fails"] + 1
            until = self.now() + 3600 if fails >= 5 else 0
            db.execute("UPDATE accounts SET pin_fails=?, pin_locked_until=? WHERE id=?",
                       (0 if until else fails, until, account))
            if not ok:
                self.log("wrong_pin", f"account:{account}")
                self.notify(account, "wrong_pin", "Someone entered a wrong PIN for your account. "
                            "If it was not you, contact us.")
        if not ok:
            raise CarrierError("wrong_pin", "wrong PIN")

    def reset_pin(self, account, pin, how_verified):
        """For staff, after checking identity another way. SIM swaps and transfers then wait a day."""
        self._check_new_pin(pin)
        if not str(how_verified).strip():
            raise CarrierError("bad_value", "say how the customer's identity was verified")
        with self.tx() as db:
            self.get("accounts", account)
            hold = self.now() + self.cfg["pin_reset_hold_hours"] * 3600
            db.execute("UPDATE accounts SET pin=?, pin_fails=0, pin_locked_until=0, hold_until=? WHERE id=?",
                       (self.vault.hash_pin(pin), hold, account))
            self._drop_transfer_pins(account)
            self.log("reset_pin", f"account:{account}", how_verified)
            self.notify(account, "pin_reset", "Your PIN was reset. If it was not you, contact us now.")

    def set_lock(self, account, pin, locked):
        """The customer's own lock. While on, nobody can swap a SIM or transfer a number out."""
        self.check_pin(account, pin)
        with self.tx() as db:
            db.execute("UPDATE accounts SET locked=? WHERE id=?", (int(bool(locked)), account))
            if locked:
                self._drop_transfer_pins(account)
            self.log("lock" if locked else "unlock", f"account:{account}")
            self.notify(account, "lock", f"Your account lock was turned {'on' if locked else 'off'}.")

    def _check_movable(self, account):
        a = self.get("accounts", account)
        if a["locked"]:
            raise CarrierError("account_locked", "the customer has locked this account")
        if a["hold_until"] > self.now():
            raise CarrierError("on_hold", "the PIN was reset recently; try again within a day")

    # --- SIM cards -----------------------------------------------------------

    def load_sims(self, cards):
        """Add SIM cards. Each needs iccid, imsi, k and opc (or op), in hex."""
        with self.tx() as db:
            for n, c in enumerate(cards, 1):
                try:
                    k = bytes.fromhex(c["k"])
                    opc = bytes.fromhex(c["opc"]) if c.get("opc") else crypto.make_opc(k, bytes.fromhex(c["op"]))
                    amf = c.get("amf") or "8000"
                    good = (len(k) == len(opc) == 16 and re.fullmatch(r"\d{18,20}", c["iccid"])
                            and luhn(c["iccid"][:-1]) == c["iccid"][-1] and re.fullmatch(r"\d{14,15}", c["imsi"])
                            and re.fullmatch(r"[0-9a-fA-F]{4}", amf))
                except (KeyError, TypeError, ValueError):
                    good = False
                if not good:
                    raise CarrierError("bad_sim", f"SIM number {n} in the list is not valid; none were added")
                if self.one("SELECT 1 FROM sims WHERE iccid=? OR imsi=?", c["iccid"], c["imsi"]):
                    raise CarrierError("duplicate_sim", f"SIM {c['iccid']} is already loaded; none were added")
                db.execute("INSERT INTO sims(iccid,imsi,k,opc,amf) VALUES(?,?,?,?,?)",
                           (c["iccid"], c["imsi"], self.vault.seal(k, "k" + c["imsi"]),
                            self.vault.seal(opc, "opc" + c["imsi"]), amf))
        return len(cards)

    def make_sims(self, count):
        """Create identities for blank programmable SIM cards, and load them."""
        whole(count, "count", 1)
        plmn, cards = self.cfg["mcc"] + self.cfg["mnc"], []
        with self.tx():
            row = self.one("SELECT MAX(imsi) m FROM sims WHERE imsi LIKE ? AND LENGTH(imsi)=15", plmn + "%")
            n = int(row["m"][len(plmn):]) if row["m"] else 0
            for i in range(n + 1, n + count + 1):
                imsi = plmn + str(i).zfill(15 - len(plmn))
                body = "8901" + self.cfg["mnc"].zfill(3) + str(i).zfill(11)
                cards.append({"iccid": body + luhn(body), "imsi": imsi,
                              "k": os.urandom(16).hex(), "opc": os.urandom(16).hex(), "amf": "8000"})
            self.load_sims(cards)
        return cards

    def _keys(self, sim):
        return (self.vault.open(sim["k"], "k" + sim["imsi"]), self.vault.open(sim["opc"], "opc" + sim["imsi"]))

    # --- SIM authentication --------------------------------------------------

    def auth_vector(self, imsi, rand=None, resync=None):
        """One 4G and 5G authentication vector. `resync` is (rand, auts) from a SIM that lost count."""
        with self.tx() as db:
            self._serving_line(imsi)
            sim = self.get("sims", imsi, "imsi")
            k, opc = self._keys(sim)
            sqn = sim["sqn"]
            if resync:
                old_rand, auts = resync
                if len(old_rand) != 16 or len(auts) != 14:
                    raise CarrierError("bad_value", "resync needs a 16-byte rand and a 14-byte auts")
                sim_sqn = crypto.xor(auts[:6], crypto.f2345(k, opc, old_rand)[4])
                if not secrets.compare_digest(crypto.f1(k, opc, old_rand, sim_sqn, b"\0\0")[1], auts[6:]):
                    raise CarrierError("bad_resync", "resynchronisation request failed its check")
                sqn = int.from_bytes(sim_sqn, "big")
            sqn = (sqn + SQN_STEP) % SQN_MAX
            db.execute("UPDATE sims SET sqn=? WHERE imsi=?", (sqn, imsi))
        rand, seq, amf = rand or os.urandom(16), sqn.to_bytes(6, "big"), bytes.fromhex(sim["amf"])
        res, ck, ik, ak, _ = crypto.f2345(k, opc, rand)
        hidden = crypto.xor(seq, ak)
        mcc, mnc = self.cfg["mcc"], self.cfg["mnc"]
        name = crypto.serving_network(mcc, mnc)
        return {"rand": rand.hex(), "autn": (hidden + amf + crypto.f1(k, opc, rand, seq, amf)[0]).hex(),
                "4g": {"xres": res.hex(), "kasme": crypto.kasme(ck, ik, crypto.plmn_bytes(mcc, mnc), hidden).hex()},
                "5g": {"xres_star": crypto.res_star(ck, ik, name, rand, res).hex(),
                       "kausf": crypto.kausf(ck, ik, name, hidden).hex()}}

    # --- phone numbers and lines ---------------------------------------------

    def add_numbers(self, numbers):
        numbers = [normalize(n) for n in numbers]
        with self.tx() as db:
            for n in numbers:
                if self.one("SELECT 1 FROM numbers WHERE msisdn=?", n):
                    raise CarrierError("duplicate_number", f"{n} is already loaded; none were added")
                db.execute("INSERT INTO numbers(msisdn,state,origin) VALUES(?,'available','own')", (n,))
        return len(numbers)

    def _use_sim(self, iccid):
        sim = self.get("sims", iccid, "iccid")
        if sim["state"] != "stock":
            raise CarrierError("sim_used", f"SIM {iccid} is {sim['state']}")
        self.db.execute("UPDATE sims SET state='assigned' WHERE iccid=?", (iccid,))
        return sim["imsi"]

    def activate(self, account, iccid, plan, msisdn=None, _ported=False):
        """Start a line. The first month is paid from the balance."""
        with self.tx() as db:
            self.get("accounts", account)
            self.plan(plan)
            if msisdn is None:
                row = self.one("SELECT * FROM numbers WHERE state='available' ORDER BY msisdn LIMIT 1")
                if row is None:
                    raise CarrierError("no_numbers", "no phone numbers are available")
            else:
                row = self.get("numbers", normalize(msisdn), "msisdn")
                if row["state"] != ("porting" if _ported else "available"):
                    raise CarrierError("number_taken", f"{row['msisdn']} is {row['state']}")
            msisdn, now = row["msisdn"], self.now()
            db.execute("UPDATE numbers SET state='assigned' WHERE msisdn=?", (msisdn,))
            line = db.execute("INSERT INTO lines(account,msisdn,imsi,plan,status,status_since,anchor,cycle_no,"
                              "cycle_id,cycle_start,cycle_end,paid_price,paid_tax) "
                              "VALUES(?,?,?,?,'active',?,?,0,0,?,?,0,0)",
                              (account, msisdn, self._use_sim(iccid), plan, now, now, now, now)).lastrowid
            self._new_cycle(self.get("lines", line), plan, now, 0)
            self.log("activate", f"line:{line}", msisdn)
            self.notify(account, "welcome", f"Your number {msisdn} is active.")
            return line

    def _terminate(self, l, number_state=None):
        self._set_status(l["id"], "terminated")
        self._close_sessions(l["id"])
        self.db.execute("UPDATE sims SET state='retired' WHERE imsi=?", (l["imsi"],))
        self.db.execute("DELETE FROM transfer_pins WHERE msisdn=?", (l["msisdn"],))
        if number_state is None:
            # A number that came from another carrier goes back to it, not into our pool.
            own = self.get("numbers", l["msisdn"], "msisdn")["origin"] == "own"
            number_state = "aging" if own else "returned"
        self.db.execute("UPDATE numbers SET state=?, available_at=? WHERE msisdn=?",
                        (number_state, self.now() + self.cfg["number_aging_days"] * DAY, l["msisdn"]))

    def _live_line(self, line):
        l = self.get("lines", line)
        if l["status"] == "terminated":
            raise CarrierError("not_active", "line is terminated")
        return l

    def cancel(self, line, pin):
        self.check_pin(self._live_line(line)["account"], pin)
        with self.tx():
            l = self._live_line(line)
            self._terminate(l)
            self.notify(l["account"], "ended", f"Service on {l['msisdn']} was cancelled at your request.")

    def block(self, line, reason):
        """Lost or stolen phone: stop service at once, keep the number."""
        with self.tx():
            l = self._live_line(line)
            self._set_status(line, "blocked")
            self._close_sessions(line)
            self.log("block", f"line:{line}", reason)
            self.notify(l["account"], "blocked", f"Service on {l['msisdn']} is blocked: {reason}.")

    def unblock(self, line, pin):
        self.check_pin(self._live_line(line)["account"], pin)
        with self.tx():
            l = self._live_line(line)
            if l["status"] != "blocked":
                raise CarrierError("not_blocked", f"line is {l['status']}")
            if l["cycle_end"] > self.now():
                self._set_status(line, "active")
            else:   # do not bill for months the phone was blocked
                self._set_status(line, "suspended")
                self._renew(line)
            return self.get("lines", line)["status"]

    def swap_sim(self, line, new_iccid, pin):
        """Move a line to a new SIM card."""
        account = self._live_line(line)["account"]
        with self.tx():
            self.log("swap_requested", f"line:{line}")
            self.notify(account, "sim_swap_request", "A SIM change was requested on your account. "
                        "If it was not you, contact us now.")
        self._check_movable(account)
        self.check_pin(account, pin)
        with self.tx() as db:
            l = self._live_line(line)
            self._check_movable(account)
            imsi = self._use_sim(new_iccid)
            db.execute("UPDATE sims SET state='retired' WHERE imsi=?", (l["imsi"],))
            db.execute("UPDATE lines SET imsi=? WHERE id=?", (imsi, line))
            self._close_sessions(line)
            self._drop_transfer_pins(account)
            self.log("swap_sim", f"line:{line}", f"{l['imsi']} -> {imsi}")
            self.notify(account, "sim_swap", f"{l['msisdn']} was moved to a new SIM.")

    # --- moving numbers between carriers -------------------------------------

    def _drop_transfer_pins(self, account):
        self.db.execute("DELETE FROM transfer_pins WHERE msisdn IN (SELECT msisdn FROM lines WHERE account=?)",
                        (account,))

    def transfer_pin(self, line, pin):
        """Give the customer the one-time PIN another carrier will ask for."""
        account = self._live_line(line)["account"]
        self._check_movable(account)
        self.check_pin(account, pin)
        code = f"{secrets.randbelow(10 ** 8):08d}"
        with self.tx() as db:
            self._check_movable(account)
            l = self._live_line(line)
            db.execute("INSERT OR REPLACE INTO transfer_pins(msisdn,pin,expires) VALUES(?,?,?)",
                       (l["msisdn"], self.vault.hash_pin(code), self.now() + self.cfg["transfer_pin_days"] * DAY))
            self.notify(account, "transfer_pin", f"A transfer PIN was created for {l['msisdn']}. "
                        "If it was not you, contact us now.")
        return code

    def port_out(self, msisdn, transfer_pin, to_carrier):
        """Another carrier asks for a number. Five wrong PINs cancel the PIN."""
        msisdn, error = normalize(msisdn), None
        with self.tx() as db:
            l = self.one("SELECT * FROM lines WHERE msisdn=? AND status!='terminated'", msisdn)
            if l is None:
                raise CarrierError("not_found", f"{msisdn} is not one of our active numbers")
            p = self.one("SELECT * FROM transfer_pins WHERE msisdn=? AND expires>?", msisdn, self.now())
            self.log("port_out_requested", msisdn, to_carrier)
            self.notify(l["account"], "port_out_request", f"{to_carrier} asked to take over {msisdn}. "
                        "If it was not you, contact us now.")
            if p is None:
                error = CarrierError("no_transfer_pin", "no valid transfer PIN exists for this number")
            elif not self.vault.pin_ok(str(transfer_pin), p["pin"]):
                error = CarrierError("wrong_pin", "wrong transfer PIN")
                if p["fails"] >= 4:
                    db.execute("DELETE FROM transfer_pins WHERE msisdn=?", (msisdn,))
                else:
                    db.execute("UPDATE transfer_pins SET fails=fails+1 WHERE msisdn=?", (msisdn,))
            else:
                self._terminate(l, "ported_out")
                self.notify(l["account"], "port_out", f"{msisdn} has moved to {to_carrier}.")
        if error:
            raise error

    def request_port_in(self, account, msisdn, from_carrier):
        """Note a number the customer is bringing. Pass their old transfer PIN straight to the porting service."""
        msisdn = normalize(msisdn)
        with self.tx() as db:
            self.get("accounts", account)
            row = self.one("SELECT * FROM numbers WHERE msisdn=?", msisdn)
            if row and row["state"] not in ("ported_out", "returned"):
                raise CarrierError("number_taken", f"{msisdn} is already on our network")
            db.execute("INSERT INTO numbers(msisdn,state,origin) VALUES(?,'porting','ported') "
                       "ON CONFLICT DO UPDATE SET state='porting'", (msisdn,))
            return db.execute("INSERT INTO port_ins(account,msisdn,from_carrier,status,ts) VALUES(?,?,?,'requested',?)",
                              (account, msisdn, from_carrier, self.now())).lastrowid

    def finish_port_in(self, port, iccid=None, plan=None, rejected=False):
        with self.tx() as db:
            p = self.get("port_ins", port)
            if p["status"] != "requested":
                raise CarrierError("port_closed", f"transfer is already {p['status']}")
            db.execute("UPDATE port_ins SET status=? WHERE id=?", ("rejected" if rejected else "done", port))
            if rejected:
                db.execute("UPDATE numbers SET state='returned' WHERE msisdn=?", (p["msisdn"],))
                return None
            return self.activate(p["account"], iccid, plan, p["msisdn"], _ported=True)

    # --- views and network export --------------------------------------------

    def status(self, account):
        a, lines = self.get("accounts", account), []
        for l in self.all("SELECT * FROM lines WHERE account=? ORDER BY id", account):
            lines.append({"line": l["id"], "number": l["msisdn"], "plan": l["plan"], "next_plan": l["next_plan"],
                          "status": l["status"], "renews": l["cycle_end"],
                          "usage": {s: {"used": self.used(l, s), "allowance": self._allowance(l, s)}
                                    for s in ("data", "voice", "sms")}})
        return {"account": account, "name": a["name"], "balance_cents": self.balance(account),
                "available_cents": self.available(account), "locked": bool(a["locked"]), "lines": lines}

    def network_state(self):
        """What the network should know about each issued SIM: [number, kbps], or None without service."""
        state = {}
        for s in self.all("SELECT s.imsi, s.iccid, l.id line, l.msisdn, l.status FROM sims s LEFT JOIN lines l "
                          "ON l.imsi=s.imsi AND l.status!='terminated' WHERE s.state!='stock' ORDER BY s.imsi"):
            if s["status"] not in ("active", "grace"):
                state[s["imsi"]] = None
                continue
            line = self.get("lines", s["line"])
            plan, limit = self.plan(line["plan"]), self._allowance(line, "data")
            full = limit is None or self.used(line, "data") < limit
            state[s["imsi"]] = [s["msisdn"], plan["full_kbps"] if full else plan["slow_kbps"]]
        return state

    def export_open5gs(self, only=None):
        """A mongosh script that makes an Open5GS subscriber database match ours.

        Lines without service are removed, because Open5GS stores a barring flag
        but its MME and AMF do not act on it. Counters (sqn) of existing
        subscribers are left alone. `only` limits it to some SIMs.
        """
        out = ["// Contains SIM secret keys. Delete after use.",
               "const L = (n) => NumberLong(String(n)), I = (n) => NumberInt(n);", "const ops = [];"]
        for imsi, want in self.network_state().items():
            if only is not None and imsi not in only:
                continue
            where = json.dumps({"imsi": imsi})
            if want is None:
                out.append(f"ops.push({{deleteOne: {{filter: {where}}}}});")
                continue
            msisdn, kbps = want
            sim = self.get("sims", imsi, "imsi")
            k, opc = self._keys(sim)
            speed = f"{{value: I({kbps or 1}), unit: I(1)}}"   # Open5GS reads 0 as no limit
            ambr = f"{{downlink: {speed}, uplink: {speed}}}"
            fast = "{downlink: {value: I(1), unit: I(2)}, uplink: {value: I(1), unit: I(2)}}"   # 1 Mbps

            def session(name, qci, priority, rate):
                return (f"{{name: '{name}', type: I(3), qos: {{index: I({qci}), arp: {{priority_level: I({priority}), "
                        f"pre_emption_capability: I(1), pre_emption_vulnerability: I(1)}}}}, "
                        f"ambr: {rate}, pcc_rule: []}}")
            sets = (f"{{schema_version: I(1), msisdn: [{json.dumps(msisdn[1:])}], "
                    f"'security.k': '{k.hex()}', 'security.op': null, 'security.opc': '{opc.hex()}', "
                    f"'security.amf': '{sim['amf']}', ambr: {ambr}, "
                    f"slice: [{{sst: I(1), default_indicator: true, "
                    f"session: [{session('internet', 9, 8, ambr)}, {session('ims', 5, 1, fast)}]}}], "
                    f"access_restriction_data: I(32), subscriber_status: I(0), operator_determined_barring: I(0), "
                    f"network_access_mode: I(0), subscribed_rau_tau_timer: I(12)}}")
            out.append(f"ops.push({{updateOne: {{filter: {where}, update: {{$set: {sets}, "
                       f"$setOnInsert: {{'security.sqn': L({sim['sqn']})}}}}, upsert: true}}}});")
        out.append("if (ops.length) printjson(db.getSiblingDB('open5gs').subscribers.bulkWrite(ops));")
        return "\n".join(out) + "\n"
