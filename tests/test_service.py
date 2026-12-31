import shutil
import subprocess
import unittest

from .helpers import DAY, PIN, CarrierCase


class Service(CarrierCase):
    def test_sim_swap(self):
        line = self.line()
        new = self.cards[1]
        self.fails("wrong_pin", self.c.swap_sim, line, new["iccid"], "111222")
        self.assertIn("sim_swap_request", self.kinds())   # told even when it fails
        code = self.c.transfer_pin(line, PIN)
        self.c.swap_sim(line, new["iccid"], PIN)
        self.assertEqual(self.c.get("lines", line)["imsi"], new["imsi"])
        self.fails("no_line", self.c.auth_vector, self.cards[0]["imsi"])
        self.fails("sim_used", self.c.swap_sim, line, self.cards[0]["iccid"], PIN)
        self.fails("no_transfer_pin", self.c.port_out, "+12025550100", code, "Other")

    def test_lock_and_reset_hold(self):
        line = self.line()
        code = self.c.transfer_pin(line, PIN)
        self.c.set_lock(self.a, PIN, True)
        self.fails("account_locked", self.c.swap_sim, line, self.cards[1]["iccid"], PIN)
        self.fails("account_locked", self.c.transfer_pin, line, PIN)
        self.fails("no_transfer_pin", self.c.port_out, "+12025550100", code, "Other")
        self.fails("wrong_pin", self.c.set_lock, self.a, "000999", False)
        self.c.set_lock(self.a, PIN, False)
        self.c.reset_pin(self.a, "905173", "passport checked in store")
        self.fails("on_hold", self.c.swap_sim, line, self.cards[1]["iccid"], "905173")
        self.clock += DAY
        self.c.swap_sim(line, self.cards[1]["iccid"], "905173")

    def test_pin_guessing_locks(self):
        for _ in range(5):
            self.fails("wrong_pin", self.c.check_pin, self.a, "000999")
        self.fails("pin_locked", self.c.check_pin, self.a, PIN)
        self.clock += 3600
        self.c.check_pin(self.a, PIN)
        for weak in ("12345", "123456", "987654", "111111", "121212", "abcdef"):
            self.fails("weak_pin", self.c.add_account, "x", "x@y.zz", "CA", weak)

    def test_port_out(self):
        line = self.line()
        self.fails("no_transfer_pin", self.c.port_out, "+12025550100", "1", "Other")
        code = self.c.transfer_pin(line, PIN)
        wrong = "0" * 8 if code != "0" * 8 else "1" * 8
        for _ in range(4):
            self.fails("wrong_pin", self.c.port_out, "+12025550100", wrong, "Other")
        self.c.port_out("202-555-0100", code, "Other")
        self.assertEqual(self.c.get("numbers", "+12025550100", "msisdn")["state"], "ported_out")
        self.assertEqual(self.c.get("lines", line)["status"], "terminated")
        self.clock += 100 * DAY; self.c.run_daily()
        self.assertEqual(self.c.get("numbers", "+12025550100", "msisdn")["state"], "ported_out")

    def test_transfer_pin_dies(self):
        line = self.line()
        code = self.c.transfer_pin(line, PIN)
        wrong = "0" * 8 if code != "0" * 8 else "1" * 8
        for _ in range(5):
            self.fails("wrong_pin", self.c.port_out, "+12025550100", wrong, "Other")
        self.fails("no_transfer_pin", self.c.port_out, "+12025550100", code, "Other")
        code = self.c.transfer_pin(line, PIN)
        self.clock += 7 * DAY
        self.fails("no_transfer_pin", self.c.port_out, "+12025550100", code, "Other")

    def test_port_in_and_return(self):
        self.c.pay(self.a, 5000, "p")
        port = self.c.request_port_in(self.a, "4155550123", "Old Carrier")
        self.fails("number_taken", self.c.activate, self.a, self.cards[0]["iccid"], "basic", "4155550123")
        line = self.c.finish_port_in(port, self.cards[0]["iccid"], "basic")
        self.fails("port_closed", self.c.finish_port_in, port, self.cards[1]["iccid"], "basic")
        self.c.cancel(line, PIN)
        self.assertEqual(self.c.get("numbers", "+14155550123", "msisdn")["state"], "returned")

    def test_block_and_unblock(self):
        line = self.line(pay=1500)
        self.c.block(line, "lost")
        self.assertEqual(self.c.unblock(line, PIN), "active")
        self.c.block(line, "lost")
        self.clock += 90 * DAY; self.c.run_daily()
        self.assertEqual(self.c.unblock(line, PIN), "suspended")
        self.c.pay(self.a, 1500, "again")   # one month, not three
        self.assertEqual((self.c.get("lines", line)["status"], self.c.balance(self.a)), ("active", 0))

    def test_sim_files(self):
        good = {"iccid": "8901260123456789012", "imsi": "310260123456789", "k": "0" * 32, "op": "1" * 32}
        from brianswireless.service import luhn
        good["iccid"] = good["iccid"][:-1] + luhn(good["iccid"][:-1])
        self.fails("bad_sim", self.c.load_sims, [good, {**good, "k": "zz"}])
        self.fails("bad_sim", self.c.load_sims, [{**good, "iccid": good["iccid"][:-1] + str((int(good["iccid"][-1]) + 1) % 10)}])
        self.assertEqual(self.c.load_sims([good]), 1)
        self.fails("duplicate_sim", self.c.load_sims, [good])
        self.assertNotIn(bytes(16), self.c.get("sims", good["imsi"], "imsi")["k"])

    @unittest.skipUnless(shutil.which("node"), "needs Node.js")
    def test_open5gs_script(self):
        self.line(); used = self.c.open_session(self.imsi, "data")
        self.c.report(used["session"], 1, 3 * 10 ** 9)
        self.c.block(self.line(sim=1), "stolen")
        js = """
          const I32 = v => { if (!Number.isInteger(v) || v < 0 || v > 2147483647) throw Error('int32 ' + v); return v; };
          const NumberInt = I32, NumberLong = v => ({long: v});
          const printjson = () => {}; let got;
          const db = {getSiblingDB: n => ({subscribers: {bulkWrite: o => { got = o; }}})};
        """ + self.c.export_open5gs() + "console.log(JSON.stringify(got));"
        import json
        ops = json.loads(subprocess.run(["node", "-e", js], check=True, capture_output=True, text=True).stdout)
        up, gone = ops[0]["updateOne"], ops[1]["deleteOne"]
        self.assertEqual(gone["filter"], {"imsi": self.cards[1]["imsi"]})
        self.assertEqual(up["update"]["$set"]["security.k"], self.cards[0]["k"])
        self.assertEqual(up["update"]["$set"]["ambr"]["downlink"], {"value": 128, "unit": 1})
        self.assertNotIn("security.sqn", up["update"]["$set"])
