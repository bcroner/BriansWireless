"""Command line. Run `python3 -m brianswireless --help`."""
import argparse
import csv
import datetime as dt
import getpass
import os
import sys
import tempfile

from . import Carrier, CarrierError, load_config, load_master_key, money


def open_carrier(path, create=False):
    if not create and not os.path.exists(path):
        raise CarrierError("no_database", f"{path} does not exist; run `init` first")
    return Carrier(path, load_master_key(path, create))


def private_file(path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", newline="")


def ask_pin(args):
    return args.pin or getpass.getpass("Customer PIN: ")


def show(c, account):
    s = c.status(account)
    print(f"Account {account}: {s['name']}  balance {money(s['balance_cents'])}{'  LOCKED' if s['locked'] else ''}")
    for l in s["lines"]:
        due = dt.datetime.fromtimestamp(l["renews"], dt.timezone.utc).date()
        d = l["usage"]["data"]
        cap = "unlimited" if d["allowance"] is None else f"{d['allowance'] / 1e9:g} GB"
        print(f"  line {l['line']}  {l['number']}  {l['plan']}  {l['status']}  renews {due}  "
              f"data {d['used'] / 1e9:.2f} of {cap}")


def demo():
    """A month in the life of one customer, on a throwaway database."""
    clock = [int(dt.datetime(2027, 1, 31, 12, tzinfo=dt.timezone.utc).timestamp())]
    with tempfile.TemporaryDirectory() as d:
        c = Carrier(os.path.join(d, "demo.db"), os.urandom(32), load_config(), lambda: clock[0])
        sims = c.make_sims(2)
        c.add_numbers([f"+1202555010{i}" for i in range(5)])
        a = c.add_account("Demo Customer", "demo@example.com", "CA", "482915")
        c.pay(a, 3000, "demo-1")
        line = c.activate(a, sims[0]["iccid"], "basic")
        print("Paid $30.00 and started the Basic plan."); show(c, a)
        v = c.auth_vector(sims[0]["imsi"])
        print(f"\nThe phone joins the network. 5G expected answer: {v['5g']['xres_star']}")
        s, seq, speeds = c.open_session(sims[0]["imsi"], "data"), 0, []
        while seq < 42:
            seq += 1
            speeds.append(s["kbps"])
            s = c.report(s["session"], seq, s["granted"], final=seq == 42)
        print(f"It uses 2.1 GB of a 2 GB plan. Speed goes from {speeds[0]} to {speeds[-1]} kbps. Extra charge: none.")
        s = c.open_session(sims[0]["imsi"], "voice", "+442079460000")
        c.report(s["session"], 1, 130, final=True)
        print("A call to the UK for 2 min 10 s costs 3 minutes at $0.05."); show(c, a)
        clock[0] += 29 * 86400; c.run_daily(); print("\nMarch 1. The plan was due February 28:"); show(c, a)
        clock[0] += 3 * 86400; c.run_daily(); print("Three days later, still not paid:"); show(c, a)
        print("Calling 911 while suspended is allowed:", c.open_session(sims[0]["imsi"], "voice", "911")["emergency"])
        c.pay(a, 2000, "demo-2"); print("\nPaid $20.00:"); show(c, a)
        c.swap_sim(line, sims[1]["iccid"], "482915")
        print("Moved to a new SIM. Notices sent to the customer:")
        for n in c.all("SELECT * FROM notices ORDER BY id"):
            print("  -", n["text"])
        print("\nAccounting problems:", c.check_books() or "none")
        c.close()


def host_port(text):
    host, _, port = text.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError(f"{text}: write it as address:port, such as 127.0.0.5:7777")
    return host.strip("[]"), int(port)


def serve_sms(c, a):
    import logging
    from .sms import SmsServer
    from .voice import ims_domain
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    server = SmsServer(c, (a.host, a.port), host_port(a.icscf), ims_domain(c.cfg), a.number)
    server.trusted = (a.scscf,)
    print(f"Carrying texts at {a.host}:{a.port}", flush=True)
    try:
        server.run()
    except KeyboardInterrupt:
        pass


def serve_gy(c, a):
    import logging
    from .gy import Charging, GyServer, Sync
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    charging = Charging(c)
    with GyServer((a.host, a.port), charging, a.identity, a.realm,
                  (a.smf or ["smf.localdomain"]) + (a.scscf or []), a.mme or [],
                  [host_port(x) for x in a.amf or []]) as server:
        if a.sync:
            if a.resync:
                with c.tx() as db:
                    db.execute("DELETE FROM network_told")
            sync = Sync(c, a.sync, server.disconnect)
            charging.changed = sync.wake.set
            sync.start()
        if not a.sync or not (a.mme or a.amf):
            print("Without --sync, and --mme or --amf, data is counted, but lines are not slowed down when their "
                  "allowance runs out, and a stopped line stays connected for some minutes.")
        print(f"Waiting for Open5GS on {a.host}:{a.port} as {a.identity}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main(argv=None):
    p = argparse.ArgumentParser(prog="brianswireless", description="Run a wireless carrier.")
    p.add_argument("--db", default=os.environ.get("BW_DB", "carrier.db"), help="database file (default carrier.db)")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="command")

    def cmd(name, text, *args):
        s = sub.add_parser(name, help=text, description=text)
        for a in args:
            if a == "--pin":
                s.add_argument(a, help="leave out to be asked privately")
            elif a in ("--now", "--rejected"):
                s.add_argument(a, action="store_true")
            elif a in ("account", "line", "port", "cents", "count", "--port"):
                s.add_argument(a, type=int, **({"default": 8080} if a == "--port" else {}))
            elif a == "numbers":
                s.add_argument(a, nargs="+")
            else:
                s.add_argument(a, **({"default": "127.0.0.1"} if a == "--host" else {}))

    cmd("demo", "walk through a customer's first months on a throwaway database")
    cmd("init", "create the database and its master key")
    cmd("add-numbers", "add phone numbers to the pool", "numbers")
    cmd("make-sims", "create SIM identities for programmable cards and save them to a CSV", "count", "file")
    cmd("load-sims", "load SIMs from a vendor CSV with iccid, imsi, k, opc (or op)", "file")
    cmd("add-account", "add a customer", "name", "email", "state", "--pin")
    cmd("pay", "record a payment; ref must be unique, such as a receipt number", "account", "cents", "ref")
    cmd("activate", "start a line", "account", "iccid", "plan", "--number")
    cmd("status", "show a customer", "account")
    cmd("change-plan", "change plan at renewal, or now", "line", "plan", "--now")
    cmd("swap-sim", "move a line to a new SIM", "line", "iccid", "--pin")
    cmd("block", "stop a lost or stolen phone", "line", "reason")
    cmd("unblock", "restore a blocked line", "line", "--pin")
    cmd("cancel", "end a line", "line", "--pin")
    cmd("lock", "turn on a customer's account lock", "account", "--pin")
    cmd("unlock", "turn off a customer's account lock", "account", "--pin")
    cmd("transfer-pin", "create the PIN for moving a number to another carrier", "line", "--pin")
    cmd("port-in", "start bringing a number in", "account", "number", "from_carrier")
    cmd("finish-port-in", "finish or reject a transfer in", "port", "--iccid", "--plan", "--rejected")
    cmd("daily", "renewals and cleanup; run at least once a day")
    cmd("check", "check that the books balance")
    cmd("send-notices", "email waiting notices (needs BW_SMTP_HOST)")
    cmd("export-open5gs", "write a mongosh script for an Open5GS core", "file")
    cmd("serve", "start the web API", "--host", "--port")
    s = sub.add_parser("make-voice", help="write Kamailio settings for calls and texts",
                       description="Write Kamailio settings for calls and texts into a new folder.")
    s.add_argument("folder")
    for name, ip in (("pcscf", 31), ("icscf", 32), ("scscf", 33), ("sms", 34)):
        s.add_argument(f"--{name}", metavar="IP", default=f"127.0.0.{ip}")
    s.add_argument("--trunk", default="", metavar="HOST:PORT", help="phone company that carries calls to other networks")
    s.add_argument("--emergency", default="", metavar="HOST:PORT", help="service that delivers 911 calls")
    s.add_argument("--realm", default="localdomain")
    s.add_argument("--hss", default="hss.localdomain=127.0.0.8", metavar="NAME=IP", help="Open5GS's subscriber server")
    s.add_argument("--ocs", default="ocs.localdomain=127.0.0.1", metavar="NAME=IP", help="where serve-gy runs")
    s.add_argument("--no-ipsec", action="store_true", help="for tests without real phones")
    s = sub.add_parser("serve-sms", help="carry texts between phones", description="The text server, for Kamailio.")
    s.add_argument("--host", default="127.0.0.34")
    s.add_argument("--port", type=int, default=7060)
    s.add_argument("--icscf", default="127.0.0.32:4060", metavar="ADDRESS:PORT")
    s.add_argument("--scscf", default="127.0.0.33", metavar="IP")
    s.add_argument("--number", default="+10000000000", help="your text center number")
    s = sub.add_parser("serve-gy", help="meter data and calls live", description="Live charging for Open5GS and Kamailio.")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=3868)
    s.add_argument("--identity", default="ocs.localdomain", help="our Diameter name")
    s.add_argument("--realm", default="localdomain", help="must match the SMF's realm")
    s.add_argument("--smf", action="append", metavar="NAME", help="an SMF to accept (default smf.localdomain)")
    s.add_argument("--scscf", action="append", metavar="NAME", help="an S-CSCF to accept, such as scscf.localdomain")
    s.add_argument("--mme", action="append", metavar="NAME", help="an MME to accept, such as mme.localdomain")
    s.add_argument("--amf", action="append", metavar="ADDRESS:PORT", help="a 5G AMF, such as 127.0.0.5:7777")
    s.add_argument("--sync", metavar="COMMAND", help='keep Open5GS up to date, for example "mongosh --quiet"')
    s.add_argument("--resync", action="store_true", help="send every line again, after its database was lost")
    a = p.parse_args(argv)

    if a.cmd == "demo":
        return demo()
    if a.cmd == "make-voice":
        from . import voice
        domain = voice.make(a.folder, load_config(), a.pcscf, a.icscf, a.scscf, a.sms, a.trunk, a.emergency,
                            a.realm, a.hss, a.ocs, not a.no_ipsec)
        print(f"Wrote {a.folder} for {domain}. Add the lines in {a.folder}/hosts to /etc/hosts.")
        if not a.emergency:
            print("WARNING: --emergency is not set, so 911 calls over this voice core will not connect.")
        return 0
    c = open_carrier(a.db, create=a.cmd == "init")
    if a.cmd == "init":
        print(f"Created {a.db}. Back up {a.db}.key somewhere separate: without it the SIM keys are lost.")
    elif a.cmd == "add-numbers":
        print(f"Added {c.add_numbers(a.numbers)} numbers.")
    elif a.cmd == "make-sims":
        with private_file(a.file) as f:
            cards = c.make_sims(a.count)
            w = csv.DictWriter(f, cards[0].keys())
            w.writeheader()
            w.writerows(cards)
        print(f"Saved {len(cards)} SIMs to {a.file}. It holds secret keys: delete it once the cards are written.")
    elif a.cmd == "load-sims":
        with open(a.file, newline="") as f:
            print(f"Loaded {c.load_sims(list(csv.DictReader(f)))} SIMs.")
    elif a.cmd == "add-account":
        print("Account", c.add_account(a.name, a.email, a.state, ask_pin(a)))
    elif a.cmd == "pay":
        c.pay(a.account, a.cents, a.ref); show(c, a.account)
    elif a.cmd == "activate":
        c.activate(a.account, a.iccid, a.plan, a.number); show(c, a.account)
    elif a.cmd == "status":
        show(c, a.account)
    elif a.cmd == "change-plan":
        c.change_plan(a.line, a.plan, a.now); print("Done.")
    elif a.cmd == "swap-sim":
        c.swap_sim(a.line, a.iccid, ask_pin(a)); print("Done.")
    elif a.cmd == "block":
        c.block(a.line, a.reason); print("Done.")
    elif a.cmd == "unblock":
        print("Line is now", c.unblock(a.line, ask_pin(a)))
    elif a.cmd == "cancel":
        c.cancel(a.line, ask_pin(a)); print("Done.")
    elif a.cmd in ("lock", "unlock"):
        c.set_lock(a.account, ask_pin(a), a.cmd == "lock"); print("Done.")
    elif a.cmd == "transfer-pin":
        print("Transfer PIN:", c.transfer_pin(a.line, ask_pin(a)))
    elif a.cmd == "port-in":
        print("Transfer", c.request_port_in(a.account, a.number, a.from_carrier))
    elif a.cmd == "finish-port-in":
        print("Line:", c.finish_port_in(a.port, a.iccid, a.plan, a.rejected))
    elif a.cmd in ("daily", "check"):
        problems = c.run_daily() if a.cmd == "daily" else c.check_books()
        print("\n".join(problems) or "All good.")
        return 1 if problems else 0
    elif a.cmd == "send-notices":
        from .mailer import send_waiting
        print(f"Sent {send_waiting(c)} notices.")
    elif a.cmd == "export-open5gs":
        with private_file(a.file) as f:
            f.write(c.export_open5gs())
        print(f"Wrote {a.file}. Run it with mongosh, then delete it: it holds secret keys.")
    elif a.cmd == "serve-sms":
        serve_sms(c, a)
    elif a.cmd == "serve-gy":
        serve_gy(c, a)
    elif a.cmd == "serve":
        from .api import make_server
        s = make_server(c, a.host, a.port, os.environ.get("BW_STAFF_TOKEN"), os.environ.get("BW_NETWORK_TOKEN"))
        print(f"Listening on http://{a.host}:{a.port}")
        try:
            s.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (CarrierError, ValueError, OSError) as e:
        sys.exit(f"error: {e}")
