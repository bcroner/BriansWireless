import http.client
import json
import os
import pathlib
import smtplib
import subprocess
import sys
import threading

from brianswireless.api import make_server
from brianswireless.mailer import send_waiting
from .helpers import PIN, CarrierCase

STAFF, NET = "s" * 24, "n" * 24


class Api(CarrierCase):
    def setUp(self):
        super().setUp()
        self.server = make_server(self.c, "127.0.0.1", 0, STAFF, NET)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, token=STAFF, raw=None):
        h = http.client.HTTPConnection(*self.server.server_address, timeout=20)
        h.request(method, path, raw if raw is not None else json.dumps(body or {}),
                  {"Authorization": f"Bearer {token}"} if token else {})
        r = h.getresponse()
        out = r.status, json.loads(r.read())
        h.close()
        return out

    def test_a_customer_from_start_to_call(self):
        _, r = self.call("POST", "/accounts", {"name": "Cy", "email": "cy@example.com", "state": "NY", "pin": PIN})
        a = r["account"]
        self.assertEqual(self.call("POST", f"/accounts/{a}/lines", {"iccid": self.cards[0]["iccid"], "plan": "basic"})[0], 402)
        self.assertEqual(self.call("POST", f"/accounts/{a}/payments", {"cents": 2000, "ref": "r"}), (200, {"balance_cents": 2000}))
        self.assertEqual(self.call("POST", f"/accounts/{a}/lines", {"iccid": self.cards[0]["iccid"], "plan": "basic"})[0], 200)
        imsi = self.cards[0]["imsi"]
        self.assertEqual(len(self.call("POST", "/network/auth", {"imsi": imsi}, NET)[1]["autn"]), 32)
        s = self.call("POST", "/network/sessions", {"imsi": imsi, "service": "voice", "dest": "+442079460000"}, NET)[1]
        self.assertEqual(self.call("POST", "/network/reports", {"session": s["session"], "seq": 1, "used": 30, "final": True}, NET)[0], 200)
        self.assertEqual(self.call("GET", f"/accounts/{a}")[1]["balance_cents"], 495)
        self.assertEqual(self.call("GET", f"/accounts/{a}/invoices")[1]["invoices"][0]["total"], 1500)

    def test_tokens_and_bad_input(self):
        self.assertEqual(self.call("GET", "/health", token=None)[0], 200)
        for token in (None, "", "wrong"):
            self.assertEqual(self.call("GET", f"/accounts/{self.a}", token=token)[0], 401)
        self.assertEqual(self.call("GET", f"/accounts/{self.a}", token=NET)[0], 403)
        self.assertEqual(self.call("POST", "/network/auth", {"imsi": "1"}, STAFF)[0], 403)
        self.assertEqual(self.call("GET", "/nope")[0], 404)
        for raw in ("{", "[]", "null", '{"cents": "5", "ref": "r"}', '{"cents": 5}', '{"cents": 5, "ref": {}}', '{"cents": 5, "ref": ["a"]}'):
            self.assertEqual(self.call("POST", f"/accounts/{self.a}/payments", raw=raw)[0], 400, raw)
        self.assertEqual(self.call("POST", "/accounts", raw="x" * 200_000)[0], 413)
        self.assertEqual(self.c.balance(self.a), 0)
        self.assertRaises(ValueError, make_server, self.c, "127.0.0.1", 0, STAFF, STAFF)
        self.assertRaises(ValueError, make_server, self.c, "127.0.0.1", 0, None, NET)

    def test_911_over_http(self):
        self.assertTrue(self.call("POST", "/network/sessions", {"service": "voice", "dest": "911"}, NET)[1]["emergency"])


class Mail(CarrierCase):
    def test_notices_are_sent_once_and_failures_retried(self):
        self.line()
        sent = []

        class Smtp:
            broken = True

            def send_message(self, m):
                if self.broken:
                    raise smtplib.SMTPDataError(451, b"later")
                sent.append(m)

            def quit(self):
                pass
        self.assertEqual(send_waiting(self.c, Smtp), 0)
        Smtp.broken = False
        self.assertEqual(send_waiting(self.c, Smtp), 1)
        self.assertEqual(send_waiting(self.c, Smtp), 0)
        self.assertEqual(sent[0]["To"], "ann@example.com")


class CommandLine(CarrierCase):
    def run_it(self, *args, ok=True):
        db = os.path.join(self.dir.name, "cli.db")
        env = {k: v for k, v in os.environ.items() if not k.startswith("BW_")}
        r = subprocess.run([sys.executable, "-m", "brianswireless", "--db", db, *args], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        return r.stdout + r.stderr

    def test_readme_steps(self):
        sims = os.path.join(self.dir.name, "sims.csv")
        self.assertIn("does not exist", self.run_it("status", "1", ok=False))
        self.run_it("init")
        self.assertEqual(os.stat(os.path.join(self.dir.name, "cli.db.key")).st_mode & 0o777, 0o600)
        self.run_it("make-sims", "2", sims)
        self.assertEqual(os.stat(sims).st_mode & 0o777, 0o600)
        iccid = pathlib.Path(sims).read_text().splitlines()[1].split(",")[0]
        self.run_it("add-numbers", "+12025550100")
        self.run_it("add-account", "Ann Lee", "ann@example.com", "CA", "--pin", PIN)
        self.run_it("pay", "1", "3000", "receipt-1")
        self.assertIn("active", self.run_it("activate", "1", iccid, "basic"))
        self.run_it("daily"); self.run_it("check")
        self.assertIn("Transfer PIN", self.run_it("transfer-pin", "1", "--pin", PIN))
        self.assertIn("wrong PIN", self.run_it("cancel", "1", "--pin", "000999", ok=False))
        out = os.path.join(self.dir.name, "o.js")
        self.run_it("export-open5gs", out)
        self.assertIn("bulkWrite", pathlib.Path(out).read_text())
        self.assertIn("suspended", self.run_it("demo"))
