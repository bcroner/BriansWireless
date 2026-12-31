import logging
import pathlib
import socket
import sys
import threading
import time

from brianswireless import diameter as d
from brianswireless.diameter import Avps, avp
from brianswireless.gy import S6A, Charging, GyServer, Sync
from .helpers import CarrierCase

GB = 1_000_000_000


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


class Peer:
    """A network element talking to us the way Open5GS does."""

    def __init__(self, address, name="smf.localdomain", app=4):
        self.s, self.name, self.hop = socket.create_connection(address, timeout=10), name, 0
        self.hello = self.ask(d.CER, [avp(264, name), avp(296, "localdomain"), avp(258, app)], app=0)

    def recv_exact(self, n):
        data = b""
        while len(data) < n:
            part = self.s.recv(n - len(data))
            if not part:
                return None
            data += part
        return data

    def read(self):
        m = d.read(self.recv_exact)
        return m and (*m[:5], Avps.parse(m[5]))

    def ask(self, code, avps, app=4):
        self.hop += 1
        self.s.sendall(d.message(code, d.REQUEST | d.PROXIABLE, app, self.hop, 7, avps))
        m = self.read()
        if m:
            assert m[0] == code and m[3:5] == (self.hop, 7) and not m[1] & d.REQUEST
            assert bool(m[1] & d.ERROR) == (3000 <= m[5].number(268) < 4000)
            return m[5]

    def ccr(self, sid, kind, number, imsi, up=0, down=0, apn="internet", extra=()):
        used = [avp(446, [avp(420, 0), avp(412, up, wide=True), avp(414, down, wide=True)])] if kind > 1 else []
        return self.ask(d.CCR, [
            avp(263, sid), avp(264, self.name), avp(296, "localdomain"), avp(283, "localdomain"), avp(258, 4),
            avp(416, kind), avp(415, number), avp(443, [avp(450, 0), avp(444, "12025550100")]),
            avp(443, [avp(450, 1), avp(444, imsi)]), avp(456, used),
            avp(873, [avp(874, [avp(30, apn)], d.VENDOR_3GPP)], d.VENDOR_3GPP), *extra])

    def close(self):
        self.s.close()


def granted(answer):
    return answer.group(456).group(431).number(421)


class GyCase(CarrierCase):
    def setUp(self):
        super().setUp()
        self.woken = 0
        self.server = GyServer(("127.0.0.1", 0), Charging(self.c, self.wake), "ocs.localdomain", "localdomain",
                               ["smf.localdomain"], ["mme.localdomain"])
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def wake(self):
        self.woken += 1

    def peer(self, *args, **kw):
        p = Peer(self.server.server_address, *args, **kw)
        self.addCleanup(p.close)
        return p

    def used(self, line):
        return self.c.used(self.c.get("lines", line), "data")


class Gy(GyCase):
    def test_hello(self):
        p = self.peer()
        self.assertEqual((p.hello.number(268), p.hello.number(258)), (2001, 4))
        self.assertEqual(p.hello.raw(257), b"\0\1\x7f\0\0\1")
        self.assertEqual(p.ask(d.DWR, [], app=0).number(268), 2001)
        self.assertEqual(p.ask(d.DPR, [avp(273, 0)], app=0).number(268), 2001)
        self.assertIsNone(p.read())
        for name, app, code in (("evil.localdomain", 4, 3010), ("smf.localdomain", S6A, 5010)):
            p = self.peer(name, app)
            self.assertEqual(p.hello.number(268), code)
            self.assertIsNone(p.read())

    def test_a_session_from_start_to_end(self):
        line, p = self.line(), self.peer()
        a = p.ccr("s;1", 1, 0, self.imsi)
        self.assertEqual((a.number(268), a.text(263), granted(a)), (2001, "s;1", 50_000_000))
        self.assertEqual(a.group(456).number(448), 300)
        p.ccr("s;1", 2, 1, self.imsi, 1000, 200)
        p.ccr("s;1", 2, 1, self.imsi, 1000, 200)   # resent
        self.assertEqual(self.used(line), 1200)
        self.assertEqual(p.ccr("s;1", 3, 5, self.imsi, 7).number(268), 2001)   # reports 2 to 4 were lost
        self.assertEqual(self.used(line), 1207)
        self.assertEqual(p.ccr("s;1", 2, 3, self.imsi, 7).number(268), 5004)
        self.assertEqual(p.ccr("never", 2, 1, self.imsi, 7).number(268), 5002)

    def test_running_out(self):
        line, p = self.line(), self.peer()
        p.ccr("a", 1, 0, self.imsi)
        a = p.ccr("a", 2, 1, self.imsi, 2 * GB - 10)
        self.assertEqual((granted(a), self.woken), (10, 0))
        self.assertIsNone(a.group(456).raw(430))
        a = p.ccr("a", 2, 2, self.imsi, 10)
        self.assertEqual((granted(a), self.woken), (50_000_000, 1))   # carries on, to be slowed
        self.assertEqual(self.c.network_state()[self.imsi][1], 128)

        self.line("device", sim=1)
        p.ccr("b", 1, 0, self.imsi)
        a = p.ccr("b", 2, 1, self.imsi, 500_000_000 - 10)
        self.assertEqual((granted(a), a.group(456).group(430).number(449)), (10, 0))   # last, then end
        p.ccr("b", 3, 2, self.imsi, 10)
        a = p.ccr("c", 1, 0, self.imsi)
        self.assertEqual((a.number(268), a.group(456).number(268)), (2001, 4012))
        self.assertEqual(self.c.network_state()[self.imsi][1], 0)
        self.assertIn("value: I(1),", self.c.export_open5gs({self.imsi}))

    def test_refusals_and_free_traffic(self):
        p = self.peer()
        self.assertEqual(p.ccr("a", 1, 0, self.cards[0]["imsi"]).number(268), 5030)
        line = self.line()
        a = p.ccr("i", 1, 0, self.imsi, apn="IMS.mnc001.mcc001.gprs")
        self.assertEqual((a.group(456).number(268), granted(a)), (2001, None))
        p.ccr("i", 3, 1, self.imsi, GB, apn="ims")
        self.assertEqual(self.used(line), 0)
        p.ccr("d", 1, 0, self.imsi)
        self.c.block(line, "stolen")
        a = p.ccr("d", 2, 1, self.imsi, 5)
        self.assertEqual((a.group(456).number(268), self.used(line)), (4010, 5))
        self.assertEqual(p.ccr("e", 1, 0, self.imsi).number(268), 4010)
        self.assertEqual(p.ccr("e", 1, 0, self.imsi, apn="ims").number(268), 4010)
        self.assertEqual(p.ccr("e", 1, 0, self.imsi, apn="sos").number(268), 2001)   # emergency
        self.assertEqual(p.ccr("e", 1, 0, "999", apn="sos").number(268), 2001)

    def test_idle_phone_resumes(self):
        line, p = self.line(), self.peer()
        p.ccr("a", 1, 0, self.imsi)
        self.clock += 7200
        self.c.run_daily()
        self.assertEqual(granted(p.ccr("a", 2, 1, self.imsi, 9)), 50_000_000)
        self.assertEqual(self.used(line), 9)

    def test_bad_messages(self):
        self.line()
        p = self.peer()
        self.assertEqual(p.ask(999, [avp(263, "x")]).number(268), 3001)
        self.assertEqual(p.ask(d.CCR, [avp(263, "x")], app=99).number(268), 3007)
        a = p.ask(d.CCR, [avp(263, "x"), avp(416, 1), avp(415, 0)])
        self.assertEqual((a.number(268), a.group(279)[0][0]), (5005, 443))
        self.assertEqual(p.ccr("x", 4, 0, self.imsi).number(268), 5004)
        self.assertEqual(p.ccr("x", 1, 0, self.imsi, extra=[avp(456, [])]).number(268), 5012)
        self.assertEqual(p.ask(d.CCR, [b"\0\0\1\x07\x40\0\0\x02"]).number(268), 5004)
        self.assertEqual(p.ccr("x", 1, 0, self.imsi, extra=[avp(284, b"route")]).raw(284), b"route")
        for junk in (b"GET / HTTP/1.1\r\n\r\n   ", b"\1\xff\xff\xfc" + b"\0" * 16):
            s = socket.create_connection(self.server.server_address, timeout=10)
            s.sendall(junk)
            self.assertEqual(s.recv(10), b"")
            s.close()
        s = Peer.__new__(Peer)   # skips the introduction
        s.s, s.hop, s.name = socket.create_connection(self.server.server_address, timeout=10), 0, "smf.localdomain"
        self.addCleanup(s.close)
        self.assertIsNone(s.ccr("x", 1, 0, self.imsi))

    def test_network_is_kept_in_step(self):
        out = pathlib.Path(self.dir.name, "out.js")
        fake = pathlib.Path(self.dir.name, "fake.py")
        fake.write_text("import sys, os, pathlib\nif os.path.exists(sys.argv[1] + '.broken'): sys.exit('no database')\n"
                        "pathlib.Path(sys.argv[1]).write_text(pathlib.Path(sys.argv[2]).read_text())\n")
        broken = pathlib.Path(f"{out}.broken")

        def sync():
            return Sync(self.c, f"{sys.executable} {fake} {out}", self.server.disconnect)
        line, y = self.line(), sync()
        self.assertEqual((y.once(), y.once()), (1, 0))
        self.assertIn(self.cards[0]["k"], out.read_text())
        self.assertEqual(y.due, {})   # new, so not connected yet

        broken.touch()
        s = self.c.open_session(self.imsi, "data")
        self.c.report(s["session"], 1, 2 * GB)
        self.assertRaisesRegex(RuntimeError, "no database", y.once)
        broken.unlink()
        y = sync()   # a restart loses nothing
        y.once()
        self.assertIn("value: I(128)", out.read_text())
        self.assertEqual(y.due, {self.imsi: True})   # no MME yet, so it waits

        mme = self.peer("mme.localdomain", S6A)
        self.assertEqual((mme.hello.number(268), [v for c, _, v in mme.hello if c in (258, 260)]), (2001, [b"\0\0\0\4"]))
        time.sleep(.2)
        self.assertEqual((y.once(), y.due), (0, {}))
        code, flags, app, hop, end, m = mme.read()
        self.assertEqual((code, app, m.text(1), m.text(293)), (317, S6A, self.imsi, "mme.localdomain"))
        self.assertEqual((m.number(1420, 10415), m.number(1638, 10415)), (2, 2))
        mme.s.sendall(d.message(code, d.PROXIABLE, app, hop, end, [avp(268, 2001)]))

        self.c.block(line, "stolen")
        y.once()
        self.assertIn("deleteOne", out.read_text())
        self.assertEqual(mme.read()[5].number(1638, 10415), 0)   # and do not come back
