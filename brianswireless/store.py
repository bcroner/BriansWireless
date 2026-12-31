"""Database, configuration and shared helpers."""
import calendar
import contextlib
import datetime as dt
import json
import os
import pathlib
import re
import sqlite3
import threading
import time

from .crypto import Vault

DAY = 86400
MB = 1_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL, state TEXT NOT NULL,
  pin BLOB NOT NULL, pin_fails INTEGER NOT NULL DEFAULT 0, pin_locked_until INTEGER NOT NULL DEFAULT 0,
  hold_until INTEGER NOT NULL DEFAULT 0, locked INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ledger_tx(
  id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, kind TEXT NOT NULL, memo TEXT NOT NULL, ref TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS ledger(
  tx INTEGER NOT NULL REFERENCES ledger_tx(id), book TEXT NOT NULL, cents INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS ledger_book ON ledger(book);
CREATE TABLE IF NOT EXISTS numbers(
  msisdn TEXT PRIMARY KEY, state TEXT NOT NULL, origin TEXT NOT NULL, available_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sims(
  iccid TEXT PRIMARY KEY, imsi TEXT NOT NULL UNIQUE, k BLOB NOT NULL, opc BLOB NOT NULL,
  amf TEXT NOT NULL, sqn INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'stock');
CREATE TABLE IF NOT EXISTS lines(
  id INTEGER PRIMARY KEY, account INTEGER NOT NULL REFERENCES accounts(id), msisdn TEXT NOT NULL,
  imsi TEXT NOT NULL REFERENCES sims(imsi), plan TEXT NOT NULL, next_plan TEXT, status TEXT NOT NULL,
  status_since INTEGER NOT NULL, anchor INTEGER NOT NULL, cycle_no INTEGER NOT NULL,
  cycle_id INTEGER NOT NULL, cycle_start INTEGER NOT NULL, cycle_end INTEGER NOT NULL,
  paid_price INTEGER NOT NULL, paid_tax INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS live_number ON lines(msisdn) WHERE status != 'terminated';
CREATE UNIQUE INDEX IF NOT EXISTS live_imsi ON lines(imsi) WHERE status != 'terminated';
CREATE TABLE IF NOT EXISTS usage(
  line INTEGER NOT NULL, cycle_id INTEGER NOT NULL, service TEXT NOT NULL, used INTEGER NOT NULL,
  PRIMARY KEY(line, cycle_id, service));
CREATE TABLE IF NOT EXISTS sessions(
  id TEXT PRIMARY KEY, line INTEGER, imsi TEXT, service TEXT NOT NULL, dest TEXT NOT NULL,
  opened INTEGER NOT NULL, last_seen INTEGER NOT NULL, seq INTEGER NOT NULL DEFAULT 0,
  granted INTEGER NOT NULL DEFAULT 0, used INTEGER NOT NULL DEFAULT 0, rate INTEGER NOT NULL DEFAULT 0,
  reserved INTEGER NOT NULL DEFAULT 0, charged INTEGER NOT NULL DEFAULT 0,
  open INTEGER NOT NULL DEFAULT 1,  -- 0 closed, 1 open, 2 idle
  last_report TEXT, last_reply TEXT);
CREATE INDEX IF NOT EXISTS open_sessions ON sessions(line) WHERE open = 1;
CREATE TABLE IF NOT EXISTS invoices(
  id INTEGER PRIMARY KEY, account INTEGER NOT NULL, line INTEGER NOT NULL, ts INTEGER NOT NULL,
  period_start INTEGER NOT NULL, period_end INTEGER NOT NULL, total INTEGER NOT NULL, items TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notices(
  id INTEGER PRIMARY KEY, account INTEGER NOT NULL, ts INTEGER NOT NULL, kind TEXT NOT NULL,
  text TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS port_ins(
  id INTEGER PRIMARY KEY, account INTEGER NOT NULL, msisdn TEXT NOT NULL, from_carrier TEXT NOT NULL,
  status TEXT NOT NULL, ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS transfer_pins(
  msisdn TEXT PRIMARY KEY, pin BLOB NOT NULL, expires INTEGER NOT NULL, fails INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS texts(
  id INTEGER PRIMARY KEY, sender TEXT NOT NULL, dest TEXT NOT NULL, pdu BLOB NOT NULL, key TEXT NOT NULL,
  ts INTEGER NOT NULL, next_try INTEGER NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'waiting');
CREATE INDEX IF NOT EXISTS texts_waiting ON texts(next_try) WHERE state='waiting';
CREATE INDEX IF NOT EXISTS texts_key ON texts(key);
CREATE TABLE IF NOT EXISTS network_told(imsi TEXT PRIMARY KEY, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL, detail TEXT NOT NULL);
"""


class CarrierError(Exception):
    """A request that cannot be carried out. `code` is stable for programs."""

    def __init__(self, code, text):
        super().__init__(text)
        self.code = code


class InsufficientFunds(CarrierError):
    def __init__(self, need, have):
        super().__init__("insufficient_funds", f"needs {money(need)}, available {money(have)}")


def money(cents):
    return f"{'-' if cents < 0 else ''}${abs(cents) // 100:,}.{abs(cents) % 100:02d}"


def add_months(ts, months):
    """Same day of the month, or the last day when the month is shorter."""
    d = dt.datetime.fromtimestamp(ts, dt.timezone.utc)
    y, m = divmod(d.year * 12 + d.month - 1 + months, 12)
    day = min(d.day, calendar.monthrange(y, m + 1)[1])
    return int(d.replace(year=y, month=m + 1, day=day).timestamp())


def normalize(dest):
    """Turn a dialled US number into +E.164, or raise."""
    s = re.sub(r"[\s().-]", "", str(dest))
    if s.startswith("011"):
        s = "+" + s[3:]
    elif re.fullmatch(r"1?[2-9]\d{9}", s):
        s = "+1" + s[-10:]
    if not re.fullmatch(r"\+[1-9]\d{6,14}", s) or (s.startswith("+1") and not re.fullmatch(r"\+1[2-9]\d{9}", s)):
        raise CarrierError("bad_number", f"not a valid phone number: {dest}")
    return s


def whole(value, name, low=0):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value < 2 ** 53:
        raise CarrierError("bad_value", f"{name} must be a whole number of at least {low}")
    return value


def load_config(path=None):
    path = path or os.environ.get("BW_CONFIG") or pathlib.Path(__file__).with_name("config.json")
    cfg = json.loads(pathlib.Path(path).read_text())
    if not re.fullmatch(r"\d{3}", cfg["mcc"]) or not re.fullmatch(r"\d{2,3}", cfg["mnc"]):
        raise ValueError("mcc must have 3 digits and mnc 2 or 3")
    if not 45 <= cfg["number_aging_days"] <= 90:
        raise ValueError("number_aging_days must be 45 to 90 (47 CFR 52.15(f)(1)(ii), residential)")
    cfg.setdefault("free_apns", ["ims"])
    cfg.setdefault("emergency_apns", ["sos"])
    whole(cfg.setdefault("text_keep_days", 3), "text_keep_days", 1)
    whole(cfg.setdefault("recheck_seconds", 300), "recheck_seconds", 30)
    for code, p in cfg["plans"].items():
        for key in ("price_cents", "full_kbps", "slow_kbps"):
            whole(p[key], f"plan {code} {key}")
        for key in ("data_mb", "voice_min", "sms"):
            if p[key] is not None:
                whole(p[key], f"plan {code} {key}")
    for prefix, r in cfg["rates"].items():
        whole(r["voice_cents"], f"rate {prefix}")
        whole(r["sms_cents"], f"rate {prefix}")
    return cfg


def load_master_key(db_path, create=False):
    """BW_MASTER_KEY (64 hex digits), else a private file beside the database."""
    if os.environ.get("BW_MASTER_KEY"):
        return bytes.fromhex(os.environ["BW_MASTER_KEY"])
    path = f"{db_path}.key"
    if create and not os.path.exists(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(os.urandom(32).hex())
    try:
        return bytes.fromhex(pathlib.Path(path).read_text().strip())
    except FileNotFoundError:
        raise CarrierError("no_key", f"no master key: set BW_MASTER_KEY or restore {path}") from None


class Store:
    def __init__(self, path, master_key, config=None, clock=None):
        self.path, self.cfg = str(path), config or load_config()
        self.vault = Vault(master_key)
        self._clock = clock or time.time
        self._local = threading.local()
        self.db.executescript(SCHEMA)

    def now(self):
        return int(self._clock())

    @property
    def db(self):
        db = getattr(self._local, "db", None)
        if db is None:
            db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            self._local.db, self._local.depth = db, 0
        return db

    def close(self):
        if getattr(self._local, "db", None):
            self._local.db.close()
            self._local.db = None

    @contextlib.contextmanager
    def tx(self):
        """All-or-nothing write. Inner uses join the outer one."""
        db = self.db
        if self._local.depth == 0:
            db.execute("BEGIN IMMEDIATE")
        self._local.depth += 1
        try:
            yield db
        except BaseException:
            self._local.depth -= 1
            if self._local.depth == 0:
                db.execute("ROLLBACK")
            raise
        self._local.depth -= 1
        if self._local.depth == 0:
            db.execute("COMMIT")

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def all(self, sql, *args):
        return self.db.execute(sql, args).fetchall()

    def get(self, table, key, column="id"):
        row = self.one(f"SELECT * FROM {table} WHERE {column}=?", key)
        if row is None:
            raise CarrierError("not_found", f"no such {table[:-1]}: {key}")
        return row

    def notify(self, account, kind, text):
        self.db.execute("INSERT INTO notices(account,ts,kind,text) VALUES(?,?,?,?)",
                        (account, self.now(), kind, text))

    def log(self, action, target, detail=""):
        self.db.execute("INSERT INTO audit(ts,action,target,detail) VALUES(?,?,?,?)",
                        (self.now(), action, str(target), detail))
