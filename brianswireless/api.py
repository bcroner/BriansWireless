"""JSON over HTTP. Two bearer tokens: one for staff tools, one for the network core."""
import hmac
import json
import re
import sqlite3
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .store import CarrierError

STATUS = {"not_found": 404, "wrong_pin": 403, "pin_locked": 403, "account_locked": 403, "on_hold": 403,
          "insufficient_funds": 402, "bad_value": 400, "bad_number": 400, "weak_pin": 400}

# (role, method, path, handler). `b` is the JSON body, `n` the number in the path.
ROUTES = [
    ("staff", "POST", r"/accounts", lambda c, n, b: {"account": c.add_account(b["name"], b["email"], b["state"], b["pin"])}),
    ("staff", "GET", r"/accounts/(\d+)", lambda c, n, b: c.status(n)),
    ("staff", "GET", r"/accounts/(\d+)/invoices", lambda c, n, b: {"invoices": [
        {**dict(r), "items": json.loads(r["items"])} for r in c.all("SELECT * FROM invoices WHERE account=? ORDER BY id", n)]}),
    ("staff", "POST", r"/accounts/(\d+)/payments", lambda c, n, b: {"balance_cents": c.pay(n, b["cents"], b["ref"])}),
    ("staff", "POST", r"/accounts/(\d+)/refunds", lambda c, n, b: {"balance_cents": c.refund(n, b["cents"], b["ref"])}),
    ("staff", "POST", r"/accounts/(\d+)/lock", lambda c, n, b: c.set_lock(n, b["pin"], b["locked"])),
    ("staff", "POST", r"/accounts/(\d+)/reset-pin", lambda c, n, b: c.reset_pin(n, b["pin"], b["how_verified"])),
    ("staff", "POST", r"/accounts/(\d+)/lines", lambda c, n, b: {"line": c.activate(n, b["iccid"], b["plan"], b.get("number"))}),
    ("staff", "POST", r"/accounts/(\d+)/port-ins", lambda c, n, b: {"port_in": c.request_port_in(n, b["number"], b["from_carrier"])}),
    ("staff", "POST", r"/port-ins/(\d+)/finish", lambda c, n, b: {"line": c.finish_port_in(n, b.get("iccid"), b.get("plan"), b.get("rejected", False))}),
    ("staff", "POST", r"/lines/(\d+)/plan", lambda c, n, b: c.change_plan(n, b["plan"], b.get("now", False))),
    ("staff", "POST", r"/lines/(\d+)/swap-sim", lambda c, n, b: c.swap_sim(n, b["iccid"], b["pin"])),
    ("staff", "POST", r"/lines/(\d+)/block", lambda c, n, b: c.block(n, b["reason"])),
    ("staff", "POST", r"/lines/(\d+)/unblock", lambda c, n, b: {"status": c.unblock(n, b["pin"])}),
    ("staff", "POST", r"/lines/(\d+)/cancel", lambda c, n, b: c.cancel(n, b["pin"])),
    ("staff", "POST", r"/lines/(\d+)/transfer-pin", lambda c, n, b: {"transfer_pin": c.transfer_pin(n, b["pin"])}),
    ("staff", "POST", r"/port-outs", lambda c, n, b: c.port_out(b["number"], b["transfer_pin"], b["to_carrier"])),
    ("network", "POST", r"/network/auth", lambda c, n, b: c.auth_vector(
        b["imsi"], resync=(bytes.fromhex(b["rand"]), bytes.fromhex(b["auts"])) if "auts" in b else None)),
    ("network", "POST", r"/network/sessions", lambda c, n, b: c.open_session(b.get("imsi"), b["service"], b.get("dest", ""))),
    ("network", "POST", r"/network/reports", lambda c, n, b: c.report(b["session"], b["seq"], b["used"], b.get("final", False))),
    ("network", "POST", r"/network/texts", lambda c, n, b: c.send_text(b.get("imsi"), b["dest"], b.get("ref"))),
]


def make_server(carrier, host, port, staff_token, network_token):
    tokens = {"staff": staff_token, "network": network_token}
    if any(len(t or "") < 20 for t in tokens.values()) or staff_token == network_token:
        raise ValueError("BW_STAFF_TOKEN and BW_NETWORK_TOKEN must differ and have at least 20 characters each")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version, sys_version = "BriansWireless", ""
        timeout = 30

        def log_message(self, *args):   # requests carry PINs and phone numbers
            pass

        def finish(self):
            super().finish()
            carrier.close()

        def reply(self, status, body, close=False):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(data)

        def handle_request(self):
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if not 0 <= size <= 100_000 or self.headers.get("Transfer-Encoding"):
                return self.reply(413, {"error": "too_large", "text": "body must be 100 kB or less"}, close=True)
            raw = self.rfile.read(size)
            if self.path == "/health" and self.command == "GET":
                return self.reply(200, {"ok": True})
            sent = self.headers.get("Authorization", "").encode()
            role = next((r for r, t in tokens.items() if hmac.compare_digest(sent, f"Bearer {t}".encode())), None)
            if role is None:
                return self.reply(401, {"error": "unauthorized", "text": "missing or wrong token"})
            for need, method, pattern, run in ROUTES:
                m = re.fullmatch(pattern, self.path)
                if m and method == self.command:
                    if need != role:
                        return self.reply(403, {"error": "forbidden", "text": f"needs the {need} token"})
                    break
            else:
                return self.reply(404, {"error": "not_found", "text": "no such address"})
            try:
                body = json.loads(raw or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
                self.reply(200, run(carrier, int(m[1]) if m.groups() else None, body) or {"ok": True})
            except CarrierError as e:
                self.reply(STATUS.get(e.code, 409), {"error": e.code, "text": str(e)})
            except KeyError as e:
                self.reply(400, {"error": "bad_value", "text": f"missing field: {e.args[0]}"})
            except (ValueError, TypeError, AttributeError, OverflowError, sqlite3.ProgrammingError):
                self.reply(400, {"error": "bad_value", "text": "the request is not valid"})
            except Exception:
                traceback.print_exc(file=sys.stderr)
                self.reply(500, {"error": "internal", "text": "something went wrong"})

        do_GET = do_POST = handle_request

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server
