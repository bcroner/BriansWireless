import threading

from .helpers import DAY, CarrierCase

UK = "+442079460000"
GB = 1_000_000_000


class Metering(CarrierCase):
    def use(self, s, seq, n, final=False):
        return self.c.report(s["session"], seq, n, final)

    def test_data_slows_down_and_never_costs_extra(self):
        self.line(pay=1500)
        s = self.c.open_session(self.imsi, "data")
        self.assertEqual((s["granted"], s["kbps"]), (50_000_000, 100000))
        s = self.use(s, 1, 2 * GB - 10)
        self.assertEqual((s["granted"], s["kbps"]), (10, 100000))
        s = self.use(s, 2, 10)
        self.assertEqual((s["granted"], s["kbps"]), (50_000_000, 128))
        self.assertEqual(self.c.balance(self.a), 0)

    def test_plan_without_slow_speed_stops(self):
        self.line("device")
        s = self.c.open_session(self.imsi, "data")
        self.assertEqual(self.use(s, 1, GB)["reason"], "allowance_used")
        self.assertEqual(self.c.open_session(self.imsi, "voice", "2025550199")["granted"], 0)

    def test_two_sessions_cannot_share_the_same_bytes(self):
        self.line()
        s = self.c.open_session(self.imsi, "data")
        self.use(s, 1, 2 * GB - 60_000_000)
        t = self.c.open_session(self.imsi, "data")
        self.assertEqual(t["granted"], 10_000_000)

    def test_resent_report_counts_once(self):
        line = self.line()
        s = self.c.open_session(self.imsi, "data")
        self.assertEqual(self.use(s, 1, 500), self.use(s, 1, 500))
        self.assertEqual(self.c.used(self.c.get("lines", line), "data"), 500)
        self.fails("bad_sequence", self.use, s, 1, 501)
        self.fails("bad_sequence", self.use, s, 3, 1)
        self.fails("bad_value", self.use, s, 2, -1)

    def test_foreign_call_bills_started_minutes_from_balance(self):
        self.line(pay=1500 + 22)   # $0.22 buys 4 minutes at $0.05
        s = self.c.open_session(self.imsi, "voice", UK)
        self.assertEqual((s["granted"], self.c.available(self.a)), (240, 2))
        self.assertEqual(self.c.open_session(self.imsi, "voice", UK)["reason"], "out_of_balance")
        self.use(s, 1, 61, final=True)
        self.assertEqual((self.c.balance(self.a), self.c.available(self.a)), (12, 12))

    def test_overrun_is_the_carriers_loss(self):
        self.line(pay=1500 + 22)
        s = self.c.open_session(self.imsi, "voice", UK)
        self.use(s, 1, 6000, final=True)
        self.assertEqual(self.c.balance(self.a), 0)
        self.assertEqual(self.c.check_books(), [])

    def test_risky_destinations_are_blocked(self):
        self.line()
        for n in ("+18765550100", "19005550100", "+88212345678"):
            self.fails("blocked_destination", self.c.open_session, self.imsi, "voice", n)
        for n in ("12", "+1234", "hello", ""):
            self.fails("bad_number", self.c.open_session, self.imsi, "voice", n)
        self.assertGreater(self.c.open_session(self.imsi, "voice", "011 44 20 7946 0000")["granted"], 0)

    def test_911_always_works(self):
        line = self.line()
        self.c.block(line, "stolen")
        for imsi in (self.imsi, self.cards[4]["imsi"], None, "junk"):
            s = self.c.open_session(imsi, "voice", "911")
            self.assertTrue(s["emergency"])
            self.assertTrue(self.use(s, 1, 60, True)["emergency"])
            self.assertTrue(self.c.send_text(imsi, "911", None)["emergency"])

    def test_911_works_while_the_database_is_stuck(self):
        import sqlite3, time
        other = sqlite3.connect(self.c.path, isolation_level=None)
        other.execute("BEGIN IMMEDIATE")
        start = time.time()
        self.assertTrue(self.c.open_session(None, "voice", "911")["emergency"])
        self.assertLess(time.time() - start, 2)
        other.execute("ROLLBACK"); other.close()
        self.c.db.execute("DROP TABLE sessions")
        self.assertTrue(self.c.open_session(None, "voice", "911")["emergency"])

    def test_texts(self):
        self.line("device", pay=505)
        for _ in range(2):
            self.assertEqual(self.c.send_text(self.imsi, "+525512345678", "a")["cost_cents"], 5)
        self.fails("insufficient_funds", self.c.send_text, self.imsi, "+525512345678", "b")
        self.fails("reference_reused", self.c.send_text, self.imsi, "2025550199", "a")
        for i in range(100):
            self.c.send_text(self.imsi, "2025550199", f"n{i}")
        self.fails("allowance_used", self.c.send_text, self.imsi, "2025550199", "last")

    def test_abandoned_session_releases_money(self):
        self.line()
        self.c.open_session(self.imsi, "voice", UK)
        self.assertLess(self.c.available(self.a), self.c.balance(self.a))
        self.clock += 3600
        self.c.run_daily()
        self.assertEqual(self.c.available(self.a), self.c.balance(self.a))

    def test_many_calls_at_once_cannot_overspend(self):
        self.line(pay=1500 + 100)
        got, errors = [], []

        def call():
            try:
                got.append(self.c.open_session(self.imsi, "voice", UK)["granted"])
            except Exception as e:
                errors.append(e)
            finally:
                self.c.close()
        ts = [threading.Thread(target=call) for _ in range(12)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(errors, [])
        self.assertEqual(sum(got), 100 // 5 * 60)

    def test_usage_after_suspension_is_recorded_then_stopped(self):
        line = self.line(pay=1500)
        s = self.c.open_session(self.imsi, "data")
        self.clock += 40 * DAY; self.c.run_daily()
        self.assertEqual(self.c.get("lines", line)["status"], "suspended")
        self.assertEqual(self.use(s, 1, 700)["granted"], 0)
        self.fails("not_active", self.c.open_session, self.imsi, "data")
