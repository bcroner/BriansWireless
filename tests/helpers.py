import datetime as dt
import os
import tempfile
import unittest

from brianswireless import Carrier, load_config
from brianswireless import crypto

PIN = "482915"
DAY = 86400


def ts(y, m, d, h=0):
    return int(dt.datetime(y, m, d, h, tzinfo=dt.timezone.utc).timestamp())


class CarrierCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.clock = ts(2027, 1, 15)
        self.c = Carrier(os.path.join(self.dir.name, "t.db"), b"k" * 32, load_config(), lambda: self.clock)
        self.addCleanup(self.c.close)
        self.cards = self.c.make_sims(6)
        self.c.add_numbers([f"+1202555010{i}" for i in range(6)])
        self.a = self.c.add_account("Ann", "ann@example.com", "CA", PIN)

    def line(self, plan="basic", pay=10000, sim=0, account=None):
        account = account or self.a
        if pay:
            self.c.pay(account, pay, f"start-{account}-{sim}")
        self.imsi = self.cards[sim]["imsi"]
        return self.c.activate(account, self.cards[sim]["iccid"], plan)

    def fails(self, code, fn, *args, **kw):
        from brianswireless import CarrierError
        with self.assertRaises(CarrierError) as e:
            fn(*args, **kw)
        self.assertEqual(e.exception.code, code)

    def kinds(self):
        return [r["kind"] for r in self.c.all("SELECT kind FROM notices ORDER BY id")]


class Usim:
    """What the chip in a phone does: check the network, then answer it."""

    def __init__(self, card, sqn=0):
        self.k, self.opc, self.sqn = bytes.fromhex(card["k"]), bytes.fromhex(card["opc"]), sqn

    def challenge(self, rand, autn):
        res, ck, ik, ak, ak_star = crypto.f2345(self.k, self.opc, rand)
        sqn, amf, mac = crypto.xor(autn[:6], ak), autn[6:8], autn[8:]
        if crypto.f1(self.k, self.opc, rand, sqn, amf)[0] != mac:
            return "reject", None
        if int.from_bytes(sqn, "big") <= self.sqn:
            mine = self.sqn.to_bytes(6, "big")
            return "resync", crypto.xor(mine, ak_star) + crypto.f1(self.k, self.opc, rand, mine, b"\0\0")[1]
        self.sqn = int.from_bytes(sqn, "big")
        return "ok", (res, ck, ik, autn[:6])
