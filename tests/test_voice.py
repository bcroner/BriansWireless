import logging
import pathlib
import re
import socket
import threading
import time

from brianswireless import diameter as d
from brianswireless import h2, load_config, voice
from brianswireless.diameter import avp
from brianswireless.gy import phone_number
from brianswireless.sms import (NOT_ALLOWED, TYPE, UNKNOWN_NUMBER, Sip, SmsServer, make_deliver, pack_address, pack_plain,
                                read_submit, unpack_address)
from .helpers import CarrierCase
from .test_gy import GyCase

BOB, NOBODY = "+12025550101", "+12025550105"


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class Calls(GyCase):
    """Charging for calls, asked for the way Kamailio does."""

    def ro(self, sid, kind, number, caller, called="", seconds=None):
        used = [] if seconds is None else [avp(446, [avp(420, seconds)])]
        ims = avp(876, [avp(832, called, d.VENDOR_3GPP)], d.VENDOR_3GPP)
        return self.kamailio.ask(d.CCR, [
            avp(263, sid), avp(264, "scscf.localdomain"), avp(296, "localdomain"), avp(258, 4), avp(416, kind),
            avp(415, number), avp(443, [avp(450, 2), avp(444, caller)]), avp(456, used),
            avp(873, [ims], d.VENDOR_3GPP)])

    def setUp(self):
        super().setUp()
        self.server.smfs.add("scscf.localdomain")
        self.kamailio = self.peer("scscf.localdomain")
        self.me = "sip:12025550100@ims.example"

    @staticmethod
    def seconds(answer):
        return answer.group(456).group(431).number(420)

    def test_numbers(self):
        for uri in ("tel:+1-202-555-0101", "sip:+12025550101@ims.example;user=phone", "<sip:%2B12025550101@x>", BOB):
            self.assertEqual(phone_number(uri), BOB)

    def test_a_paid_call(self):
        self.line(pay=1507)   # 7 cents are left after the plan: one minute to London
        a = self.ro("c1", 1, 0, self.me, "sip:+447700900123@x")
        self.assertEqual((a.number(268), self.seconds(a)), (2001, 60))
        self.assertEqual(self.c.available(self.a), 2)
        self.assertEqual(self.ro("c1", 2, 1, self.me, seconds=60).number(268), 4012)   # nothing left: hang up
        self.ro("c1", 3, 2, self.me, seconds=0)
        self.assertEqual((self.c.balance(self.a), self.c.check_books()), (2, []))

    def test_refusals(self):
        line = self.line("device")
        self.assertEqual(self.ro("c1", 1, 0, self.me, f"tel:{BOB}").number(268), 4012)   # a plan without calls
        self.assertEqual(self.ro("c2", 1, 0, self.me, "tel:+19005551234").number(268), 5031)
        self.assertEqual(self.ro("c3", 1, 0, "sip:+12025550109@x", f"tel:{BOB}").number(268), 5030)
        self.c.block(line, "stolen")
        self.assertEqual(self.ro("c4", 1, 0, self.me, f"tel:{BOB}").number(268), 4010)
        self.assertEqual(self.ro("c5", 1, 0, self.me, "tel:911").number(268), 2001)

    def test_an_unanswered_call_is_free(self):
        self.line()
        before = self.c.available(self.a)
        self.ro("c1", 1, 0, self.me, "tel:+447700900123")
        self.assertLess(self.c.available(self.a), before)
        self.ro("c1", 3, 1, self.me, seconds=0)
        self.assertEqual(self.c.available(self.a), before)


class Texts(CarrierCase):
    """The text server, with this test standing in for Kamailio and the phones."""

    def setUp(self):
        super().setUp()
        self.ann, self.bob = self.line(), self.line(sim=1)
        self.core = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.core.bind(("127.0.0.1", 0))
        self.core.settimeout(5)
        self.addCleanup(self.core.close)
        self.sms = SmsServer(self.c, ("127.0.0.1", 0), self.core.getsockname(), "ims.example")
        self.addCleanup(self.sms.sock.close)

    def step(self):
        """Let the server take one message."""
        self.sms.receive(*self.sms.sock.recvfrom(65535))

    def put(self, method, uri, body=b"", sender="+12025550100", extra=(), branch=None):
        head = [f"{method} {uri} SIP/2.0", f"Via: SIP/2.0/UDP 127.0.0.1;branch={branch or 'z9' + str(time.monotonic_ns())}",
                f"From: <sip:{sender}@x>;tag=a", f"To: <{uri}>", "Call-ID: c1", f"CSeq: 1 {method}",
                f"P-Asserted-Identity: <sip:{sender}@x>", f"Content-Type: {TYPE}", *extra, f"Content-Length: {len(body)}"]
        self.core.sendto("\r\n".join(head).encode() + b"\r\n\r\n" + body, self.sms.address)
        self.step()
        return self.get().status

    def get(self):
        return Sip(self.core.recv(65535))

    def send(self, dest, words="Hi", number=7, sender="+12025550100"):
        """Send a text as a phone. Returns the network's cause code, or None."""
        tpdu = bytes([1, number]) + pack_address(dest) + b"\0\0" + pack_plain(words)[3:]
        self.assertEqual(self.put("MESSAGE", "sip:center", bytes([0, 9, 0, 0, len(tpdu)]) + tpdu, sender), 202)
        report = self.get()
        self.core.sendto(report.reply(200, "OK"), self.sms.address)
        self.step()
        self.assertEqual((report.body[1], report.get("in-reply-to")), (9, "c1"))
        return None if report.body[0] == 3 else report.body[3]

    def deliver(self, status=200, confirm=True):
        """Take the next text out of the server as the other phone. Returns its body."""
        self.sms.tick()
        m = self.get()
        self.core.sendto(m.reply(status, "x"), self.sms.address)
        self.step()
        if status == 200 and confirm:
            self.put("MESSAGE", "sip:center", bytes([2, m.body[1]]), extra=[f"In-Reply-To: {m.get('call-id')}"])
        return m

    def states(self):
        return [r["state"] for r in self.c.all("SELECT state FROM texts ORDER BY id")]

    def test_a_text(self):
        self.assertIsNone(self.send(BOB, "Hello there"))
        m = self.deliver()
        self.assertEqual(m.uri, f"tel:{BOB}")
        self.assertIn(pack_address("+12025550100"), m.body)
        self.assertTrue(m.body.endswith(pack_plain("Hello there")[4:]))
        self.assertEqual(self.states(), ["delivered"])
        self.assertEqual(self.c.one("SELECT pdu FROM texts")["pdu"], b"")   # the words are gone
        self.assertEqual(self.c.used(self.c.get("lines", self.ann), "sms"), 1)

    def test_a_resent_text_counts_once(self):
        self.send(BOB)
        self.clock += 30
        self.assertIsNone(self.send(BOB))
        self.assertEqual(len(self.states()), 1)
        self.send(BOB, number=8)
        self.assertEqual(len(self.states()), 2)
        self.assertEqual(self.c.used(self.c.get("lines", self.ann), "sms"), 2)

    def test_a_phone_that_is_off(self):
        self.send(BOB)
        self.deliver(480)
        self.assertEqual(self.states(), ["waiting"])
        self.clock += 3600
        self.deliver()
        self.assertEqual(self.states(), ["delivered"])
        self.send(BOB, number=8)
        self.clock += 4 * 86400
        self.sms.tick()
        self.assertEqual(self.states(), ["delivered", "expired"])

    def test_refusals(self):
        self.assertEqual(self.send(NOBODY), UNKNOWN_NUMBER)
        self.assertEqual(self.send("+447700900123"), UNKNOWN_NUMBER)
        self.assertEqual(self.send(BOB, sender="+12025550109"), NOT_ALLOWED)
        self.c.block(self.ann, "stolen")
        self.assertEqual(self.send(BOB), NOT_ALLOWED)
        self.assertEqual(self.states(), [])

    def test_911(self):
        self.assertEqual(self.send("911"), UNKNOWN_NUMBER)
        m = self.deliver()
        self.assertEqual(m.uri, "tel:+12025550100")
        self.assertTrue(m.body.endswith(pack_plain("Text to 911 is not available. Please call 911.")[4:]))

    def test_strangers_and_nonsense(self):
        self.sms.icscf = ("127.0.0.9", 1)
        self.assertEqual(self.put("MESSAGE", "sip:center", b"\0\1"), 403)
        self.sms.icscf = self.core.getsockname()
        self.assertEqual(self.put("MESSAGE", "sip:center", b"\0"), 415)
        self.assertEqual(self.put("SUBSCRIBE", "sip:center"), 405)
        for junk in (b"\0", b"hello", b"MESSAGE x SIP/2.0\r\n\r\n", b"\xff" * 2000):
            self.sms.receive(junk, self.core.getsockname())
        for body in (b"\0\1\0\0\5\1", b"\0\1\xff\xff\xff", bytes([0, 1, 0, 0, 3, 1, 1, 1])):
            self.assertEqual(self.put("MESSAGE", "sip:center", body), 202)
            self.assertEqual(self.get().body, bytes([5, 1, 1, 95]))

    def test_where_a_number_is(self):
        for number, status in ((BOB, 480), (NOBODY, 404), ("+447700900123", 302), ("12", 484)):
            self.assertEqual(self.put("INVITE", f"sip:{number}@x"), status)

    def test_coding(self):
        for number in ("+12025550101", "911", "+447700900123", "*100#"):
            digits = number.replace("*", "A").replace("#", "B")
            self.assertEqual(unpack_address(pack_address(digits))[0], number)
        # The 7-bit example everyone checks against, and the clock of an SMS-DELIVER
        self.assertEqual(pack_plain("hellohello")[4:].hex(), "e8329bfd4697d9ec37")
        dest, rest = read_submit(bytes([1, 0]) + pack_address(BOB) + b"\0\0" + pack_plain("hellohello")[3:])
        self.assertEqual(dest, BOB)
        self.assertIn(bytes.fromhex("72105100000000"), make_deliver(BOB, rest, self.clock))


class Settings(CarrierCase):
    def make(self, **kw):
        folder = pathlib.Path(self.dir.name) / f"v{len(kw)}"
        args = dict(pcscf="127.0.0.31", icscf="127.0.0.32", scscf="127.0.0.33", sms="127.0.0.34")
        return voice.make(folder, load_config(), **{**args, **kw}), folder

    def test_files(self):
        domain, folder = self.make(trunk="192.0.2.7:5060", emergency="192.0.2.8")
        self.assertEqual(domain, "ims.mnc001.mcc001.3gppnetwork.org")
        for f in [f for f in folder.rglob("*") if f.is_file()]:
            self.assertIsNone(re.search(r"@[A-Z_]+@", f.read_text()), f.name)
        self.assertIn("src_ip == 192.0.2.7", (folder / "scscf.cfg").read_text())
        self.assertIn("define WITH_IPSEC", (folder / "pcscf.cfg").read_text())
        self.assertNotIn("define WITH_IPSEC", (self.make(ipsec=False)[1] / "pcscf.cfg").read_text())

    def test_bad_settings(self):
        for kw in ({"trunk": 'x"; exit'}, {"sms": "127.0.0.33"}, {"hss": "x"}, {"pcscf": "::1"}, {"emergency": "a b"}):
            with self.assertRaises(ValueError):
                self.make(**kw)


class Http2(CarrierCase):
    """A 5G core's side of disconnecting a phone."""

    def answer(self, *frames):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        self.got = b""

        def run():
            s = server.accept()[0]
            with s:
                while b'{"a":1}' not in self.got:
                    self.got += s.recv(4096)
                s.sendall(b"".join(frames))
                while s.recv(4096):
                    pass
        threading.Thread(target=run, daemon=True).start()
        return h2.post_json(server.getsockname(), "/x", b'{"a":1}')

    def test_answers(self):
        settings, ping = h2._frame(h2.SETTINGS, 0, 0), h2._frame(h2.PING, 0, 0, b"12345678")
        self.assertEqual(self.answer(settings, ping, h2._frame(h2.HEADERS, 5, 1, b"\x89")), 204)
        self.assertIn(b"/x", self.got)
        self.assertEqual(self.answer(settings, h2._frame(h2.HEADERS, 5, 1, b"\x3f\xe1\x1f\x8d")), 404)
        with self.assertRaises(OSError):
            self.answer(h2._frame(h2.GOAWAY, 0, 0, b"\0" * 8))
        with self.assertRaises(OSError):
            h2.post_json(("127.0.0.1", 1), "/x", b"{}")
