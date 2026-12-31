"""Live charging of data (Open5GS, 3GPP Gy) and calls (Kamailio, 3GPP Ro). Both are Diameter credit control.

Open5GS's SMF connects here. It asks for data when a phone connects, reports what
was used, and asks again. Its MME may connect too, so that we can disconnect
4G phones: Open5GS never tells them that a data session has ended. For 5G phones
we ask its AMF. Tested against Open5GS 2.8, which charges this way for 4G; for 5G
it needs the patch in the open5gs folder.
"""
import ipaddress
import json
import logging
import os
import re
import shlex
import socket
import socketserver
import sqlite3
import subprocess
import tempfile
import threading
import time
from urllib.parse import unquote

from . import diameter as d
from . import h2
from .diameter import Avps, avp
from .store import CarrierError

log = logging.getLogger("brianswireless.gy")

GY, S6A = 4, 16777251
INITIAL, UPDATE, TERMINATION = 1, 2, 3
SILENCE = 120   # seconds; healthy peers send a watchdog about every 30


def phone_number(uri):
    """The user part of a tel: or sip: address, without separators or parameters."""
    m = re.fullmatch(r"<?(?:(?:sips?|tel):)?([^@;>]*).*", (uri or "").strip(), re.S | re.I)
    return re.sub(r"[\s().-]", "", unquote(m[1])) if m else ""


class Charging:
    """Turns one credit-control request into one answer. Knows nothing about sockets."""

    def __init__(self, carrier, changed=lambda: None):
        self.c, self.changed = carrier, changed

    def answer(self, request):
        """Return (result code, answer AVPs)."""
        kind, number = request.number(416), request.number(415)
        ims = request.group(873, d.VENDOR_3GPP).group(876, d.VENDOR_3GPP)
        sid, apn = request.text(263), self._apn(request)
        imsi = self._caller(request) if ims else self._imsi(request)
        for code, value in ((416, kind), (415, number), (443, imsi)):
            if value is None:
                return d.MISSING_AVP, [avp(279, [avp(code, b"")])]
        echo = [avp(416, kind), avp(415, number)]
        if kind not in (INITIAL, UPDATE, TERMINATION):
            return d.BAD_VALUE, echo
        services = request.all(456)
        if len(services) > 1:   # Open5GS sends one; splitting a grant is not supported
            return d.UNABLE_TO_COMPLY, echo
        service = services[0] if services else Avps()
        try:
            if apn in self.c.cfg["emergency_apns"]:
                return d.SUCCESS, echo + self._units(service)
            if apn in self.c.cfg["free_apns"]:
                if kind != TERMINATION:
                    self.c._serving_line(imsi)
                return d.SUCCESS, echo + self._units(service, avp(448, self.c.cfg["recheck_seconds"]))
            ref = f"{'ro' if ims else 'gy'}:{sid}"
            if kind == INITIAL and ims:
                reply = self.c.open_session(imsi, "voice", phone_number(ims.text(832, d.VENDOR_3GPP)), ref=ref)
            elif kind == INITIAL:
                reply = self.c.open_session(imsi, "data", apn, ref=ref)
            else:
                reply = self.c.report(ref, number, self._used(service, bool(ims)), final=kind == TERMINATION, gaps=True)
        except CarrierError as e:
            code = {"no_line": d.USER_UNKNOWN, "not_active": d.SERVICE_DENIED, "not_found": d.UNKNOWN_SESSION,
                    "blocked_destination": d.RATING_FAILED, "bad_number": d.RATING_FAILED,
                    "bad_sequence": d.BAD_VALUE, "bad_value": d.BAD_VALUE}.get(e.code, d.UNABLE_TO_COMPLY)
            log.info("refused %s for SIM ending %s: %s", ("start", "update", "end")[kind - 1], imsi[-4:], e)
            return code, echo
        except sqlite3.OperationalError as e:
            log.error("database trouble: %s", e)
            return d.TOO_BUSY, echo
        if kind == TERMINATION:
            return d.SUCCESS, echo
        if reply.get("emergency"):
            return d.SUCCESS, echo + self._units(service, avp(431, [avp(420, 86400)]))
        if not reply["granted"]:
            used_up = reply.get("reason") in ("allowance_used", "out_of_balance")
            code = d.CREDIT_LIMIT_REACHED if used_up else d.SERVICE_DENIED
            # Kamailio reads the outer code, Open5GS the inner one
            return code if ims else d.SUCCESS, echo + self._units(service, result=code)
        if ims:
            return d.SUCCESS, echo + self._units(service, avp(431, [avp(420, reply["granted"])]))
        return d.SUCCESS, echo + self._offer(service, reply)

    def _offer(self, service, reply):
        parts = [avp(431, [avp(421, reply["granted"], wide=True)]), avp(448, self.c.cfg["recheck_seconds"])]
        if reply.get("slowed"):
            self.changed()
        if reply.get("last"):
            parts.append(avp(430, [avp(449, 0)]))   # end the data session when this is used
        return self._units(service, *parts)

    @staticmethod
    def _units(service, *parts, result=d.SUCCESS):
        same = [avp(c, v) for c in (432, 439) if (v := service.raw(c)) is not None]
        return [avp(456, [*parts, *same, avp(268, result)])]

    @staticmethod
    def _imsi(request):
        for s in request.all(443):
            if s.number(450) == 1:
                return s.text(444)
        return None

    def _caller(self, request):
        """The IMSI of the line a call belongs to, from a number or a SIP address."""
        for s in request.all(443):
            who = s.text(444)
            if who:
                return self.c.find_imsi(phone_number(who)) or who
        return None

    @staticmethod
    def _apn(request):
        ps = request.group(873, d.VENDOR_3GPP).group(874, d.VENDOR_3GPP)
        # "ims.mnc001.mcc001.gprs" and "ims" are the same access point
        return re.sub(r"\.mnc\d+\.mcc\d+\.gprs$", "", (ps.text(30) or "").lower())

    @staticmethod
    def _used(service, in_seconds):
        total = 0
        for unit in service.all(446):
            both = (unit.number(412) or 0) + (unit.number(414) or 0)
            total += max(both, unit.number(421) or 0) or (unit.number(420) or 0 if in_seconds else 0)
        return total


class GyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True

    def __init__(self, address, charging, identity, realm, smfs, mmes=(), amfs=()):
        if not smfs:
            raise ValueError("name at least one SMF, such as smf.localdomain")
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self.charging, self.identity, self.realm = charging, identity, realm
        self.smfs, self.mmes = {p.lower() for p in smfs}, {p.lower() for p in mmes}
        self.connected = {}   # MME name -> its connection
        self.amfs = list(amfs)   # (host, port) of each AMF's web interface
        self.started = int(time.time())
        super().__init__(address, Connection)

    def disconnect(self, imsi, rejoin):
        """Have a phone leave the network. False if part of the network could not be asked, so try later."""
        asked = not self.mmes
        for mme in list(self.connected.values()):
            try:
                mme.cancel_location(imsi, rejoin)
                asked = True
            except OSError as e:
                log.warning("could not reach %s: %s", mme.peer, e)
        for amf in self.amfs:
            reason = "REREGISTRATION_REQUIRED" if rejoin else "SUBSCRIPTION_WITHDRAWN"
            body = json.dumps({"deregReason": reason, "accessType": "3GPP_ACCESS"}).encode()
            try:
                code = h2.post_json(amf, f"/namf-callback/v1/imsi-{imsi}/dereg-notify", body)
                if code != 404:   # 404: this phone is not on 5G
                    log.info("AMF answered %s about SIM ending %s", code, imsi[-4:])
            except OSError as e:
                log.warning("could not reach the AMF at %s:%s: %s", *amf, e)
                asked = False
        return asked


class Connection(socketserver.BaseRequestHandler):
    def setup(self):
        self.request.settimeout(SILENCE)
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.peer = self.peer_realm = None
        self.sending, self.asked, self.next_id = threading.Lock(), {}, int(time.time()) & 0xFFFFF

    def finish(self):
        if self.server.connected.get(self.peer) is self:
            del self.server.connected[self.peer]
        if self.peer:
            log.warning("%s disconnected", self.peer)
        self.server.charging.c.close()

    def recv_exact(self, size):
        data = b""
        while len(data) < size:
            part = self.request.recv(size - len(data))
            if not part:
                if data:
                    raise d.Malformed("connection closed inside a message")
                return None
            data += part
        return data

    def handle(self):
        try:
            while (m := d.read(self.recv_exact)) is not None:
                if not self.dispatch(*m):
                    return
        except d.Malformed as e:
            log.warning("closing connection from %s: %s", self.client_address[0], e)
        except OSError as e:   # includes a peer that went silent
            log.warning("lost connection from %s: %s", self.client_address[0], e or "timed out")

    def dispatch(self, code, flags, app, hop, end, body):
        """Handle one message. False means hang up."""
        if not flags & d.REQUEST:
            imsi = self.asked.pop(hop, None)
            if imsi:
                answer = Avps.parse(body)
                code = answer.number(268) or answer.group(297).number(298)
                if code != 5001:   # 5001: this phone is not on its network
                    log.info("%s answered %s about SIM ending %s", self.peer, code, imsi[-4:])
            return True
        me = [avp(264, self.server.identity), avp(296, self.server.realm)]

        def reply(result, extra=(), first=()):
            bit = d.ERROR if 3000 <= result < 4000 else 0
            self.send(d.message(code, (flags & d.PROXIABLE) | bit, app, hop, end,
                                [*first, avp(268, result), *me, *extra]))
        try:
            request = Avps.parse(body)
            if code == d.CER:
                return self.hello(request, reply)
            if self.peer is None:
                log.warning("%s sent a request before introducing itself", self.client_address[0])
                return False
            if code == d.DWR:
                reply(d.SUCCESS, [avp(278, self.server.started)])
                return True
            if code == d.DPR:
                reply(d.SUCCESS)
                return False
            sid = request.raw(263)
            first = [] if sid is None else [avp(263, sid)]
            if code != d.CCR:
                reply(d.COMMAND_UNSUPPORTED, first=first)
            elif app != GY:
                reply(d.APPLICATION_UNSUPPORTED, first=first)
            elif not sid:
                reply(d.MISSING_AVP, [avp(279, [avp(263, b"")])])
            else:
                result, avps = self.server.charging.answer(request)
                proxies = [avp(284, v) for c, vendor, v in request if (c, vendor) == (284, 0)]
                reply(result, [avp(258, GY), *avps, *proxies], first)
            return True
        except d.Malformed as e:
            log.warning("bad request from %s: %s", self.peer or self.client_address[0], e)
            reply(d.BAD_VALUE)
            return self.peer is not None
        except OSError:
            raise
        except Exception:
            log.exception("could not answer a request")
            reply(d.UNABLE_TO_COMPLY)
            return self.peer is not None

    def send(self, data):
        with self.sending:
            self.request.sendall(data)

    def cancel_location(self, imsi, rejoin):
        """3GPP TS 29.272 Cancel-Location: subscription withdrawn, optionally with "reattach required"."""
        self.next_id = (self.next_id + 1) & 0xFFFFFFFF
        if len(self.asked) > 10000:
            self.asked.clear()   # an MME that never answers must not fill memory
        self.asked[self.next_id] = imsi
        self.send(d.message(d.CANCEL_LOCATION, d.REQUEST | d.PROXIABLE, S6A, self.next_id, self.next_id, [
            avp(263, f"{self.server.identity};{self.server.started};{self.next_id};{id(self)}"),
            avp(260, [avp(266, d.VENDOR_3GPP), avp(258, S6A)]), avp(277, 1),
            avp(264, self.server.identity), avp(296, self.server.realm),
            avp(293, self.peer), avp(283, self.peer_realm), avp(1, imsi),
            avp(1420, 2, d.VENDOR_3GPP), avp(1638, 2 if rejoin else 0, d.VENDOR_3GPP)]))

    def hello(self, request, reply):
        name = (request.text(264) or "").lower()
        is_mme = name in self.server.mmes
        if name not in self.server.smfs and not is_mme:
            log.warning("refused unknown peer %r at %s", name, self.client_address[0])
            reply(d.UNKNOWN_PEER)
            return False
        offered = {request.number(258)} | {g.number(258) for g in request.all(260)} | {
            int.from_bytes(v, "big") for c, vendor, v in request if (c, vendor) == (258, 0)}
        if not is_mme and not offered & {GY, 0xFFFFFFFF}:
            reply(d.NO_COMMON_APPLICATION)
            return False
        ip = ipaddress.ip_address(self.request.getsockname()[0])
        # We offer charging only. An MME therefore never sends us its login requests.
        reply(d.SUCCESS, [avp(257, (1 if ip.version == 4 else 2).to_bytes(2, "big") + ip.packed), avp(266, 0),
                          avp(269, "BriansWireless"), avp(278, self.server.started), avp(258, GY)])
        self.peer, self.peer_realm = name, request.text(296) or self.server.realm
        if is_mme:
            self.server.connected[name] = self
        log.info("%s connected", name)
        return True


class Sync(threading.Thread):
    """Keeps Open5GS in step with us.

    Runs `command` on a mongosh script to update its subscriber database, then has
    phones reconnect so that a new speed, or the end of service, takes effect.
    """

    def __init__(self, carrier, command, disconnect=lambda imsi, rejoin: True, every=5):
        super().__init__(daemon=True)
        self.c, self.command, self.disconnect, self.every = carrier, shlex.split(command), disconnect, every
        self.wake, self.stopping = threading.Event(), False
        self.due = {}   # imsi -> whether the phone should come straight back

    def run(self):
        while not self.stopping:
            self.wake.clear()
            try:
                self.once()
            except Exception as e:   # try again next time; charging must go on
                log.error("could not update Open5GS: %s", e)
            if not self.stopping:
                time.sleep(1)   # gather changes that come close together
                self.wake.wait(self.every)
        self.c.close()

    def stop(self):
        self.stopping = True
        self.wake.set()

    def once(self):
        """Pass on what changed since the last success. Returns how many SIMs that was."""
        want = self.c.network_state()
        told = {r["imsi"]: json.loads(r["state"]) for r in self.c.all("SELECT * FROM network_told")}
        changed = {i for i, state in want.items() if i not in told or told[i] != state}
        if changed:
            self.update(changed)
            with self.c.tx() as db:
                db.executemany("INSERT INTO network_told VALUES(?,?) ON CONFLICT DO UPDATE SET state=excluded.state",
                               [(i, json.dumps(want[i])) for i in changed])
            log.info("updated %d SIMs in Open5GS", len(changed))
        for i in changed:
            before, now = told.get(i), want[i]
            if before is None:
                continue   # was not in service, so not connected
            if now is None:
                self.due[i] = False
            elif now[1] and now[1] != before[1]:   # at 0 the data session ends, but the phone may stay on
                self.due[i] = True
        for i in [i for i, rejoin in self.due.items() if self.disconnect(i, rejoin)]:
            del self.due[i]
        return len(changed)

    def update(self, imsis):
        with tempfile.TemporaryDirectory() as folder:   # private to this user; the script holds SIM keys
            path = os.path.join(folder, "open5gs.js")
            with open(path, "w") as f:
                f.write(self.c.export_open5gs(imsis))
            done = subprocess.run([*self.command, path], capture_output=True, text=True, timeout=60)
        if done.returncode:
            raise RuntimeError((done.stderr or done.stdout).strip()[-300:] or f"exit code {done.returncode}")
