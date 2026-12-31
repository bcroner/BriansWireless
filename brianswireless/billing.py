"""Prepaid accounts, double-entry books, monthly plans.

Every plan is paid at the start of its month. There are no overage charges:
after the data allowance the line slows down, and a line can never spend money
the customer has not already paid in.
"""
import json
import sqlite3

from .store import DAY, MB, CarrierError, InsufficientFunds, add_months, money, whole


class Billing:
    def post(self, kind, memo, entries, ref=None):
        """Record one balanced movement of money. Positive means owed to that book."""
        if sum(entries.values()):
            raise AssertionError("ledger entries must sum to zero")
        with self.tx() as db:
            tx = db.execute("INSERT INTO ledger_tx(ts,kind,memo,ref) VALUES(?,?,?,?)",
                            (self.now(), kind, memo, ref)).lastrowid
            db.executemany("INSERT INTO ledger VALUES(?,?,?)",
                           [(tx, b, c) for b, c in entries.items() if c])
            return tx

    def book(self, name):
        return self.one("SELECT COALESCE(SUM(cents),0) c FROM ledger WHERE book=?", name)["c"]

    def balance(self, account):
        return self.book(f"customer:{account}")

    def available(self, account):
        held = self.one("SELECT COALESCE(SUM(s.reserved),0) c FROM sessions s JOIN lines l ON l.id=s.line "
                        "WHERE s.open=1 AND l.account=?", account)["c"]
        return self.balance(account) - held

    def _once(self, ref, kind, account, cents):
        """True if this payment reference was already recorded identically."""
        if not ref:
            raise CarrierError("bad_value", "a unique reference is required")
        row = self.one("SELECT t.kind, l.cents FROM ledger_tx t JOIN ledger l ON l.tx=t.id "
                       "WHERE t.ref=? AND l.book=?", ref, f"customer:{account}")
        if row is None:
            if self.one("SELECT 1 FROM ledger_tx WHERE ref=?", ref):
                raise CarrierError("reference_reused", f"reference {ref} belongs to another transaction")
            return False
        if (row["kind"], row["cents"]) != (kind, cents):
            raise CarrierError("reference_reused", f"reference {ref} was used for a different transaction")
        return True

    def pay(self, account, cents, ref):
        """Record money received. Repeating the same ref never double-credits."""
        whole(cents, "amount in cents", 1)
        with self.tx():
            self.get("accounts", account)
            if not self._once(ref, "payment", account, cents):
                self.post("payment", "Payment received", {f"customer:{account}": cents, "cash": -cents}, ref)
        # Restoring service is separate, so a problem there can never lose the payment.
        for line in self.all("SELECT id FROM lines WHERE account=? AND status IN ('grace','suspended') "
                             "ORDER BY id", account):
            try:
                with self.tx():
                    self._renew(line["id"])
            except CarrierError as e:
                with self.tx():
                    self.log("restore_failed", f"line:{line['id']}", str(e))
        return self.balance(account)

    def refund(self, account, cents, ref):
        whole(cents, "amount in cents", 1)
        with self.tx():
            self.get("accounts", account)
            if not self._once(ref, "refund", account, -cents):
                if cents > self.available(account):
                    raise InsufficientFunds(cents, self.available(account))
                self.post("refund", "Refund", {f"customer:{account}": -cents, "cash": cents}, ref)
            return self.balance(account)

    def credit(self, account, cents, reason):
        """Goodwill credit, paid for by the carrier."""
        whole(cents, "amount in cents", 1)
        with self.tx():
            self.get("accounts", account)
            self.post("credit", reason, {f"customer:{account}": cents, "credits": -cents})
            self.log("credit", f"account:{account}", f"{money(cents)} {reason}")

    # --- plans ---------------------------------------------------------------

    def plan(self, code):
        if code not in self.cfg["plans"]:
            raise CarrierError("no_plan", f"no such plan: {code}")
        return self.cfg["plans"][code]

    def quote(self, account, code):
        price = self.plan(code)["price_cents"]
        bps = self.cfg["tax_bps"].get(self.get("accounts", account)["state"], 0)
        return price, (price * bps + 5000) // 10000

    def _charge_plan(self, account, line, code, start, end, credit=(0, 0)):
        price, tax = self.quote(account, code)
        total = price + tax - sum(credit)
        if total > self.available(account):
            raise InsufficientFunds(total, self.available(account))
        self.post("plan", f"{self.plan(code)['name']} plan, line {line}",
                  {f"customer:{account}": -total, "revenue": price - credit[0], "tax": tax - credit[1]})
        items = [[f"{self.plan(code)['name']} plan", price], ["Tax", tax]]
        if sum(credit):
            items.append(["Credit for unused part of previous plan", -sum(credit)])
        self.db.execute("INSERT INTO invoices(account,line,ts,period_start,period_end,total,items) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (account, line, self.now(), start, end, total, json.dumps(items)))
        return price, tax

    def _set_status(self, line, status):
        self.db.execute("UPDATE lines SET status=?, status_since=? WHERE id=?", (status, self.now(), line))
        self.log("line_status", f"line:{line}", status)

    def _new_cycle(self, l, plan, anchor, number, credit=(0, 0)):
        start, end = add_months(anchor, number), add_months(anchor, number + 1)
        price, tax = self._charge_plan(l["account"], l["id"], plan, start, end, credit)
        self.db.execute("UPDATE lines SET plan=?, next_plan=NULL, anchor=?, cycle_no=?, cycle_id=cycle_id+1, "
                        "cycle_start=?, cycle_end=?, paid_price=?, paid_tax=? WHERE id=?",
                        (plan, anchor, number, start, end, price, tax, l["id"]))
        if l["status"] != "active":
            self._set_status(l["id"], "active")
            self.notify(l["account"], "restored", f"Service on {l['msisdn']} is back on. Thank you.")

    def _renew(self, line):
        """Bring one line up to date: charge, warn, suspend or end it."""
        now = self.now()
        while True:
            l = self.get("lines", line)
            plan = l["next_plan"] or l["plan"]
            if l["status"] in ("active", "grace") and l["cycle_end"] <= now:
                try:
                    self._new_cycle(l, plan, l["anchor"], l["cycle_no"] + 1)
                    continue
                except InsufficientFunds as e:
                    ends = l["cycle_end"] + self.cfg["grace_days"] * DAY
                    if now >= ends:
                        self._set_status(line, "suspended")
                        self._close_sessions(line)
                        self.notify(l["account"], "suspended", f"Service on {l['msisdn']} is suspended: {e}. "
                                    f"Your number is kept for {self.cfg['suspended_days']} days. 911 still works.")
                    elif l["status"] == "active":
                        self._set_status(line, "grace")
                        self.notify(l["account"], "payment_due", f"Your plan on {l['msisdn']} is due: {e}. "
                                    f"Service continues for {self.cfg['grace_days']} days.")
            elif l["status"] == "suspended":
                if now >= l["status_since"] + self.cfg["suspended_days"] * DAY:
                    self._terminate(l)
                    self.notify(l["account"], "ended", f"Service on {l['msisdn']} has ended.")
                else:
                    try:
                        self._new_cycle(l, plan, now, 0)
                    except InsufficientFunds:
                        pass
            return

    def change_plan(self, line, code, now=False):
        """Switch at the next renewal, or now with credit for what is unused."""
        with self.tx():
            l = self.get("lines", line)
            self.plan(code)
            if l["status"] != "active":
                raise CarrierError("not_active", f"line is {l['status']}")
            if not now:
                self.db.execute("UPDATE lines SET next_plan=? WHERE id=?", (code, line))
                return
            # Unused share is the smaller of time left and data left, so a used-up
            # allowance cannot be handed back for credit.
            left, total = max(0, l["cycle_end"] - self.now()), l["cycle_end"] - l["cycle_start"]
            mb = self.plan(l["plan"])["data_mb"]
            if mb:
                data_left = max(0, mb * MB - self.used(l, "data"))
                if data_left * total < left * mb * MB:
                    left, total = data_left, mb * MB
            credit = (l["paid_price"] * left // total, l["paid_tax"] * left // total)
            self._new_cycle(l, code, self.now(), 0, credit)

    def run_daily(self):
        """Renewals, number recycling, abandoned sessions. Safe to run at any time, any number of times."""
        now, failed = self.now(), []
        self.expire_sessions()
        for row in self.all("SELECT id FROM lines WHERE (status IN ('active','grace') AND cycle_end<=?) "
                            "OR status='suspended' ORDER BY id", now):
            try:
                with self.tx():
                    self._renew(row["id"])
            except (CarrierError, sqlite3.Error) as e:   # one bad line must not stop the others
                failed.append(f"line {row['id']}: {e}")
        with self.tx() as db:
            db.execute("UPDATE numbers SET state='available' WHERE state='aging' AND available_at<=?", (now,))
            db.execute("DELETE FROM transfer_pins WHERE expires<=?", (now,))
        return failed

    def check_books(self):
        """Return a list of accounting problems. Empty means the books balance."""
        bad = [f"transaction {r['tx']} is off by {r['c']} cents" for r in
               self.all("SELECT tx, SUM(cents) c FROM ledger GROUP BY tx HAVING c != 0")]
        for a in self.all("SELECT id FROM accounts"):
            if self.balance(a["id"]) < 0:
                bad.append(f"account {a['id']} is overdrawn: {money(self.balance(a['id']))}")
        return bad
