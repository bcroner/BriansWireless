import json
import random

from brianswireless import CarrierError, load_config
from brianswireless.store import add_months
from .helpers import DAY, CarrierCase, ts


class Billing(CarrierCase):
    def row(self, line):
        return self.c.get("lines", line)

    def test_months_do_not_drift(self):
        self.assertEqual([add_months(ts(2027, 1, 31), n) for n in range(4)],
                         [ts(2027, 1, 31), ts(2027, 2, 28), ts(2027, 3, 31), ts(2027, 4, 30)])
        self.assertEqual(add_months(ts(2028, 1, 31), 1), ts(2028, 2, 29))

    def test_renewals_return_to_the_31st(self):
        self.clock = ts(2027, 1, 31)
        line = self.line(pay=10000)
        ends = []
        for _ in range(3):
            ends.append(self.row(line)["cycle_end"])
            self.clock = ends[-1]; self.c.run_daily()
        self.assertEqual(ends, [ts(2027, 2, 28), ts(2027, 3, 31), ts(2027, 4, 30)])

    def test_activation_is_paid_or_nothing_happens(self):
        self.fails("insufficient_funds", self.line, pay=1499)
        self.assertEqual(self.c.all("SELECT * FROM lines"), [])
        self.assertEqual(self.c.get("sims", self.cards[0]["iccid"], "iccid")["state"], "stock")
        self.c.pay(self.a, 1, "more")
        self.line(pay=0)
        self.assertEqual(self.c.balance(self.a), 0)

    def test_payment_reference(self):
        for _ in range(3):
            self.assertEqual(self.c.pay(self.a, 500, "r1"), 500)
        self.fails("reference_reused", self.c.pay, self.a, 600, "r1")
        self.fails("reference_reused", self.c.refund, self.a, 500, "r1")
        b = self.c.add_account("Bo", "bo@example.com", "CA", "739154")
        self.fails("reference_reused", self.c.pay, b, 500, "r1")
        for bad in (0, -5, 1.5, True, "5"):
            self.fails("bad_value", self.c.pay, self.a, bad, "r2")

    def test_renew_grace_suspend_end(self):
        line = self.line(pay=1500)
        self.clock = ts(2027, 2, 14); self.c.run_daily()
        self.assertEqual(self.row(line)["status"], "active")
        self.clock = ts(2027, 2, 15); self.c.run_daily(); self.c.run_daily()
        self.assertEqual(self.row(line)["status"], "grace")
        self.assertEqual(self.kinds().count("payment_due"), 1)
        self.clock = ts(2027, 2, 18); self.c.run_daily()
        self.assertEqual(self.row(line)["status"], "suspended")
        self.clock += 30 * DAY; self.c.run_daily()
        self.assertEqual(self.row(line)["status"], "terminated")
        n = self.c.get("numbers", self.row(line)["msisdn"], "msisdn")
        self.assertEqual(n["state"], "aging")
        self.clock += 59 * DAY; self.c.run_daily()
        self.assertEqual(self.c.get("numbers", n["msisdn"], "msisdn")["state"], "aging")
        self.clock += DAY; self.c.run_daily()
        self.assertEqual(self.c.get("numbers", n["msisdn"], "msisdn")["state"], "available")

    def test_paying_in_grace_keeps_the_date_and_after_suspension_moves_it(self):
        line = self.line(pay=1500)
        self.clock = ts(2027, 2, 16); self.c.run_daily()
        self.c.pay(self.a, 1500, "p2")
        self.assertEqual((self.row(line)["status"], self.row(line)["cycle_end"]), ("active", ts(2027, 3, 15)))
        self.clock = ts(2027, 3, 25); self.c.run_daily()
        self.assertEqual(self.row(line)["status"], "suspended")
        self.c.pay(self.a, 1500, "p3")
        self.assertEqual((self.row(line)["status"], self.row(line)["cycle_end"]), ("active", ts(2027, 4, 25)))

    def test_late_daily_run_catches_up_once(self):
        line = self.line(pay=10000)
        self.clock = ts(2027, 4, 20)
        self.c.run_daily(); self.c.run_daily()
        self.assertEqual(self.c.balance(self.a), 10000 - 4 * 1500)
        self.assertEqual(self.row(line)["cycle_end"], ts(2027, 5, 15))

    def test_payment_survives_a_broken_plan(self):
        line = self.line(pay=1500)
        self.clock = ts(2027, 2, 16); self.c.run_daily()
        plan = self.c.cfg["plans"].pop("basic")
        self.assertEqual(self.c.pay(self.a, 1500, "p2"), 1500)
        self.assertEqual(len(self.c.run_daily()), 1)
        self.c.cfg["plans"]["basic"] = plan
        self.assertEqual(self.c.run_daily(), [])
        self.assertEqual(self.row(line)["status"], "active")

    def test_change_plan(self):
        line = self.line(pay=10000)
        self.c.change_plan(line, "standard")
        self.assertEqual(self.row(line)["plan"], "basic")
        self.clock = ts(2027, 2, 15); self.c.run_daily()
        self.assertEqual((self.row(line)["plan"], self.c.balance(self.a)), ("standard", 10000 - 1500 - 2500))
        self.clock += 14 * DAY   # exactly half of a 28-day month
        self.c.change_plan(line, "unlimited", now=True)
        self.assertEqual(self.c.balance(self.a), 6000 - 4000 + 1250)
        self.assertEqual(self.c.check_books(), [])

    def test_used_up_data_earns_no_credit(self):
        line = self.line(pay=10000)
        s = self.c.open_session(self.imsi, "data")
        self.c.report(s["session"], 1, 2_000_000_000, final=True)
        self.c.change_plan(line, "standard", now=True)
        self.assertEqual(self.c.balance(self.a), 10000 - 1500 - 2500)

    def test_tax_and_invoice(self):
        self.c.cfg["tax_bps"] = {"CA": 1050}
        self.line(pay=2000)
        self.assertEqual(self.c.balance(self.a), 2000 - 1500 - 158)
        self.assertEqual(self.c.book("tax"), 158)
        inv = self.c.one("SELECT * FROM invoices")
        self.assertEqual(sum(c for _, c in json.loads(inv["items"])), inv["total"])

    def test_config_rejects_bad_aging(self):
        import os, pathlib
        cfg = load_config(); cfg["number_aging_days"] = 10
        p = pathlib.Path(self.dir.name, "c.json"); p.write_text(json.dumps(cfg))
        self.assertRaises(ValueError, load_config, os.fspath(p))

    def test_random_operations_keep_the_books_right(self):
        for seed in range(6):
            with self.subTest(seed=seed):
                self.doCleanups(); self.setUp()
                self.churn(random.Random(seed))

    def churn(self, r):
        c, open_, paid = self.c, {}, 0
        for i in range(3):
            c.pay(self.a, 6000, f"s{i}"); paid += 6000
            c.activate(self.a, self.cards[i]["iccid"], r.choice(["basic", "standard", "device"]))
        for step in range(400):
            imsi = self.cards[r.randrange(3)]["imsi"]
            try:
                act = r.randrange(9)
                if act == 0:
                    n = r.randrange(1, 3000); c.pay(self.a, n, f"x{step}"); paid += n
                elif act == 1:
                    n = r.randrange(1, 3000); c.refund(self.a, n, f"y{step}"); paid -= n
                elif act in (2, 3):
                    s = c.open_session(imsi, *r.choice([("data",), ("voice", "+442079460000"), ("voice", "2025550199")]))
                    if s["granted"]:
                        open_[s["session"]] = [0, s["granted"]]
                elif act in (4, 5) and open_:
                    sid = r.choice(list(open_)); st = open_[sid]; st[0] += 1
                    use = r.randrange(0, int(st[1] * 1.3) + 2)   # sometimes overruns its grant
                    s = c.report(sid, st[0], use, final=r.random() < .3)
                    st[1] = s["granted"]
                    if not s["granted"]:
                        del open_[sid]
                elif act == 6:
                    c.send_text(imsi, r.choice(["+525512345678", "2025550199"]), f"t{step}")
                elif act == 7:
                    c.change_plan(r.randrange(1, 4), r.choice(["basic", "standard", "unlimited"]), r.random() < .5)
                else:
                    self.clock += r.randrange(0, 5 * DAY); self.assertEqual(c.run_daily(), [])
            except CarrierError:
                pass
            self.assertEqual(c.check_books(), [])
            self.assertGreaterEqual(c.available(self.a), 0)
        self.assertEqual(-c.book("cash"), paid)
        self.assertEqual(c.balance(self.a) + c.book("revenue") + c.book("tax"), paid)
