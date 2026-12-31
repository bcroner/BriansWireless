"""Text messages over the voice core (3GPP TS 24.341, 23.040, 24.011).

Kamailio passes us each text a phone sends. We charge it, keep it, and send it on
to the other phone, again and again if that phone is off.
"""
import datetime as dt
import hashlib
import logging
import re
import select
import socket
import threading
import time
import uuid

from .gy import phone_number
from .store import DAY, CarrierError, normalize

log = logging.getLogger("brianswireless.sms")

TYPE = "application/vnd.3gpp.sms"
# RP causes, TS 24.011 table 8.4
NOT_ALLOWED, UNKNOWN_NUMBER, TRY_LATER, BAD_MESSAGE = 21, 28, 41, 95
RETRY = [0, 10, 30, 60, 300, 900, 3600]   # seconds between tries; the last one repeats
NO_911 = "Text to 911 is not available. Please call 911."


# --- numbers and message bodies ------------------------------------------------

def semi_octets(digits):
    digits += "F" * (len(digits) % 2)
    return bytes(int(digits[i + 1] + digits[i], 16) for i in range(0, len(digits), 2))


def pack_address(number):
    """A phone number as TP-Address: digit count, type, swapped digits."""
    digits = number.lstrip("+")
    return bytes([len(digits), 0x91 if number.startswith("+") else 0x81]) + semi_octets(digits)


def unpack_address(data):
    """Return (number, bytes used)."""
    count, kind = data[0], data[1]
    size = (count + 1) // 2
    if count > 20 or len(data) < 2 + size or (kind >> 4) & 7 == 5:
        raise ValueError("unusable address")
    digits = "".join(f"{b & 15:X}{b >> 4:X}" for b in data[2:2 + size])[:count]
    if not re.fullmatch(r"[0-9AB]+", digits):
        raise ValueError("unusable address")
    return ("+" if (kind >> 4) & 7 == 1 else "") + digits.replace("A", "*").replace("B", "#"), 2 + size


def read_submit(tpdu):
    """Return (destination, what to pass on) from an SMS-SUBMIT."""
    first = tpdu[0]
    if first & 3 != 1:
        raise ValueError("not a text being sent")
    dest, size = unpack_address(tpdu[2:])
    pos = 2 + size
    protocol, coding = tpdu[pos], tpdu[pos + 1]
    pos += 2 + {0: 0, 2: 1, 1: 7, 3: 7}[(first >> 3) & 3]
    length, text = tpdu[pos], tpdu[pos + 1:]
    # Seven-bit text counts letters, everything else counts bytes
    seven = coding & 0xCC == 0 or coding & 0xF4 == 0xF0 or coding & 0xE0 == 0xC0
    if len(text) != ((length * 7 + 7) // 8 if seven else length) or len(text) > 140:
        raise ValueError("wrong text length")
    return dest, bytes([first & 0x40, protocol, coding, length]) + text


def make_deliver(sender, passed_on, when):
    """An SMS-DELIVER: the same text, now with a sender and a time."""
    udh, protocol, coding, length = passed_on[:4]
    stamp = semi_octets(dt.datetime.fromtimestamp(when, dt.timezone.utc).strftime("%y%m%d%H%M%S")) + b"\0"
    return bytes([0x04 | udh]) + pack_address(sender) + bytes([protocol, coding]) + stamp \
        + bytes([length]) + passed_on[4:]


def pack_plain(text):
    """Plain ASCII letters in the seven-bit alphabet, ready for make_deliver."""
    bits = 0
    for i, ch in enumerate(text):
        bits |= ord(ch) << (7 * i)
    return bytes([0, 0, 0, len(text)]) + bits.to_bytes((len(text) * 7 + 7) // 8, "little")


# --- a very small SIP ------------------------------------------------------------

class Sip:
    """One SIP message, read from bytes."""

    SHORT = {"v": "via", "f": "from", "t": "to", "i": "call-id", "c": "content-type", "l": "content-length", "m": "contact"}

    def __init__(self, data):
        head, _, body = data.partition(b"\r\n\r\n")
        lines = re.sub(r"\r\n[ \t]+", " ", head.decode("utf-8", "replace")).split("\r\n")
        self.first, self.headers = lines[0].split(" ", 2), []
        if len(self.first) < 3:
            raise ValueError("not SIP")
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if not sep:
                raise ValueError("not SIP")
            name = name.strip().lower()
            self.headers.append((self.SHORT.get(name, name), value.strip()))
        self.status = int(self.first[1]) if self.first[0] == "SIP/2.0" else None
        self.method, self.uri = self.first[0], self.first[1]
        size = self.get("content-length")
        self.body = body[:int(size)] if size and size.isdigit() else body
        for name in ("via", "from", "to", "call-id", "cseq"):
            if self.get(name) is None:
                raise ValueError(f"no {name}")
        m = re.search(r"branch=([^;,\s]+)", self.get("via"))
        self.branch = m[1] if m else ""

    def get(self, name):
        return next((v for n, v in self.headers if n == name), None)

    def reply(self, status, reason):
        out = [f"SIP/2.0 {status} {reason}"]
        out += [f"Via: {v}" for n, v in self.headers if n == "via"]
        out += [f"From: {self.get('from')}",
                f"To: {self.get('to')}" + ("" if "tag=" in self.get("to") else f";tag={uuid.uuid4().hex[:12]}"),
                f"Call-ID: {self.get('call-id')}", f"CSeq: {self.get('cseq')}", "Content-Length: 0", "", ""]
        return "\r\n".join(out).encode()


class SmsServer(threading.Thread):
    """Listens for texts from Kamailio at `address` and sends through the I-CSCF at `icscf`."""

    def __init__(self, carrier, address, icscf, domain, number="+10000000000"):
        super().__init__(daemon=True)
        self.c, self.icscf, self.domain, self.number = carrier, icscf, domain, number
        self.sock = socket.socket(socket.AF_INET6 if ":" in address[0] else socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(address)
        self.address = self.sock.getsockname()
        self.stopping = False
        self.sent = {}       # branch -> [message, first sent, next send, gap, done(status)]
        self.answered = {}   # branch -> (reply, when), to answer repeats the same way
        self.awaiting = {}   # (Call-ID, reference) -> (text id, when), until the phone confirms
        self.ref = int(time.time()) & 0xFF

    # --- network --------------------------------------------------------------

    def run(self):
        while not self.stopping:
            try:
                if select.select([self.sock], [], [], 0.2)[0]:
                    data, source = self.sock.recvfrom(65535)
                    self.receive(data, source)
                self.tick()
            except Exception:   # one bad message must not stop all texts
                log.exception("text server trouble")
        self.sock.close()
        self.c.close()

    def stop(self):
        self.stopping = True

    def receive(self, data, source):
        if not data.strip():
            return   # keep-alive
        try:
            m = Sip(data)
        except ValueError as e:
            return log.warning("ignored a bad packet from %s: %s", source[0], e)
        if m.status is not None:
            if m.status >= 200 and m.branch in self.sent:
                self.sent.pop(m.branch)[4](m.status)
            return
        if m.method == "ACK":
            return
        if m.branch in self.answered:
            return self.sock.sendto(self.answered[m.branch][0], source)
        after = None
        if source[0] != self.icscf[0] and source[0] not in self.trusted:
            answer = m.reply(403, "Forbidden")
        elif m.method == "OPTIONS":
            answer = m.reply(200, "OK")
        elif m.method == "INVITE":
            answer = m.reply(*self.where(phone_number(m.uri)))
        elif m.method != "MESSAGE":
            answer = m.reply(405, "Method Not Allowed")
        elif (m.get("content-type") or "").split(";")[0].strip().lower() != TYPE or len(m.body) < 2:
            answer = m.reply(415, "Unsupported Media Type")
        else:
            answer, after = m.reply(202, "Accepted"), self.phone_says
        self.answered[m.branch] = (answer, time.monotonic())
        self.sock.sendto(answer, source)
        if after:
            after(m)

    def where(self, number):
        """What to do with a call to someone who is not registered. The S-CSCF asks, as Open5GS cannot say."""
        try:
            row = self.c.one("SELECT state FROM numbers WHERE msisdn=? "
                             "AND state NOT IN ('porting','ported_out','returned')", normalize(number))
        except CarrierError:
            return 484, "Address Incomplete"
        if row is None:
            return 302, "Not one of our numbers"
        return (480, "Not connected now") if row["state"] == "assigned" else (404, "Number not in service")

    trusted = ()   # addresses of the S-CSCFs that may hand us texts

    def message(self, to_uri, body, done, in_reply_to=None, call_id=None):
        branch, me = "z9hG4bK" + uuid.uuid4().hex, f"sip:{self.number}@{self.domain}"
        host = f"[{self.address[0]}]" if ":" in self.address[0] else self.address[0]
        lines = [f"MESSAGE {to_uri} SIP/2.0", f"Via: SIP/2.0/UDP {host}:{self.address[1]};branch={branch}",
                 "Max-Forwards: 70", f"From: <{me}>;tag={uuid.uuid4().hex[:12]}", f"To: <{to_uri}>",
                 f"Call-ID: {call_id or uuid.uuid4().hex}", "CSeq: 1 MESSAGE", f"P-Asserted-Identity: <{me}>",
                 "Accept-Contact: *;+g.3gpp.smsip;require;explicit", "Request-Disposition: no-fork",
                 f"Content-Type: {TYPE}"]
        if in_reply_to:
            lines.append(f"In-Reply-To: {in_reply_to}")
        lines += [f"Content-Length: {len(body)}", "", ""]
        data, now = "\r\n".join(lines).encode() + body, time.monotonic()
        self.sent[branch] = [data, now, now + .5, .5, done]
        self.sock.sendto(data, self.icscf)

    def tick(self):
        now = time.monotonic()
        for branch, s in list(self.sent.items()):
            if now - s[1] > 32:
                del self.sent[branch]
                s[4](408)
            elif now >= s[2]:
                s[3] = min(s[3] * 2, 4)
                s[2] = now + s[3]
                self.sock.sendto(s[0], self.icscf)
        for branch in [b for b, (_, t) in self.answered.items() if now - t > 40]:
            del self.answered[branch]
        for key, (text, t) in list(self.awaiting.items()):
            if now - t > 60:   # accepted but never confirmed
                del self.awaiting[key]
        self.deliver_waiting()

    # --- texts from phones -----------------------------------------------------

    def phone_says(self, m):
        who = m.get("p-asserted-identity") or m.get("from")
        uri = re.search(r"(sips?:|tel:)[^>;\s]+", who)
        if not uri:
            return
        kind, ref, call = m.body[0] & 7, m.body[1], m.get("call-id")
        if kind in (2, 4):   # the phone took, or refused, a text we sent it
            key = ((m.get("in-reply-to") or "").strip(), ref)
            text = self.awaiting.pop(key, None)
            full = kind == 4 and len(m.body) > 3 and m.body[3] & 127 == 22   # no memory: it will say when there is
            if text and not full:
                self.finish_text(text[0], "delivered" if kind == 2 else "refused")
            return
        if kind == 6:   # memory is free again
            sender = self.sender(uri[0])
            if sender:
                with self.c.tx() as db:
                    db.execute("UPDATE texts SET next_try=? WHERE dest=? AND state='waiting'", (self.c.now(), sender))
            answer = bytes([3, ref])
        elif kind == 0:
            cause = self.accept(uri[0], m.body)
            answer = bytes([3, ref]) if cause is None else bytes([5, ref, 1, cause])
        else:
            return
        self.message(uri[0], answer, lambda status: None, in_reply_to=call)

    def sender(self, uri):
        imsi = self.c.find_imsi(phone_number(uri))
        row = imsi and self.c.one("SELECT msisdn FROM lines WHERE imsi=? AND status!='terminated'", imsi)
        return row["msisdn"] if row else None

    def accept(self, uri, body):
        """Charge and keep one text. Returns None, or why it was refused."""
        try:
            pos = 2 + 1 + body[2]           # skip the sender's address, which is empty
            pos += 1 + body[pos]            # and the message center's
            tpdu = body[pos + 1:pos + 1 + body[pos]]
            if len(tpdu) != body[pos]:
                raise ValueError("cut short")
            dest, passed_on = read_submit(tpdu)
        except (IndexError, ValueError, KeyError) as e:
            log.warning("unreadable text: %s", e)
            return BAD_MESSAGE
        sender = self.sender(uri)
        if sender is None:
            return NOT_ALLOWED
        if self.c.is_emergency(dest):
            # US carriers must say so when a text cannot reach 911 (47 CFR 9.10(q))
            self.keep("911", sender, pack_plain(NO_911), f"911:{sender}:{self.c.now()}")
            return UNKNOWN_NUMBER
        # A phone that heard no answer sends the same text again. Charge and deliver it once.
        key = hashlib.sha256(sender.encode() + b"|" + bytes([tpdu[0] & ~4]) + tpdu[1:]).hexdigest()
        now = self.c.now()
        if self.c.one("SELECT 1 FROM texts WHERE key=? AND ts>?", key, now - 600):
            return None
        try:
            dest = normalize(dest)
            if not self.c.one("SELECT 1 FROM lines WHERE msisdn=? AND status!='terminated'", dest):
                return UNKNOWN_NUMBER   # other carriers' numbers: no gateway yet, so no charge
            with self.c.tx():
                self.c.send_text(self.c.find_imsi(sender), dest, f"{key[:32]}:{now}")
                self.keep(sender, dest, passed_on, key)
        except CarrierError as e:
            log.info("refused a text: %s", e)
            return UNKNOWN_NUMBER if e.code in ("bad_number", "blocked_destination") else NOT_ALLOWED
        return None

    def keep(self, sender, dest, passed_on, key):
        with self.c.tx() as db:
            db.execute("INSERT INTO texts(sender,dest,pdu,key,ts,next_try) VALUES(?,?,?,?,?,?)",
                       (sender, dest, passed_on, key, self.c.now(), self.c.now()))

    # --- texts to phones ---------------------------------------------------------

    def deliver_waiting(self):
        now = self.c.now()
        for t in self.c.all("SELECT * FROM texts WHERE state='waiting' AND next_try<=? ORDER BY id LIMIT 50", now):
            if t["ts"] <= now - self.c.cfg["text_keep_days"] * DAY:
                self.finish_text(t["id"], "expired")
                continue
            tries = t["tries"] + 1
            with self.c.tx() as db:
                # At least 70 s apart once accepted, so that a slow answer is not a second text
                db.execute("UPDATE texts SET tries=?, next_try=? WHERE id=?",
                           (tries, now + max(70, RETRY[min(tries, len(RETRY) - 1)]), t["id"]))
            self.ref = (self.ref + 1) & 0xFF
            ref, call = self.ref, uuid.uuid4().hex
            tpdu = make_deliver(t["sender"], t["pdu"], t["ts"])
            center = pack_address(self.number)
            rp = bytes([1, ref, len(center) - 1]) + center[1:] + bytes([0, len(tpdu)]) + tpdu
            self.awaiting[(call, ref)] = (t["id"], time.monotonic())

            def done(status, key=(call, ref), text=t["id"], tries=tries):
                if status >= 300:   # not reachable: nothing arrived, so an early retry is safe
                    self.awaiting.pop(key, None)
                    with self.c.tx() as db:
                        db.execute("UPDATE texts SET next_try=? WHERE id=? AND state='waiting'",
                                   (self.c.now() + RETRY[min(tries, len(RETRY) - 1)], text))
            self.message(f"tel:{t['dest']}", rp, done, call_id=call)

    def finish_text(self, text, state):
        """Close a text and forget what it said."""
        with self.c.tx() as db:
            db.execute("UPDATE texts SET state=?, pdu=x'' WHERE id=? AND state='waiting'", (state, text))
