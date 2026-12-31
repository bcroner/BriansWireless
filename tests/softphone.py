"""A tiny IMS phone for tests: registers with a SIM, calls, answers, texts. Not used in production."""
import base64
import hashlib
import re
import socket
import time
import uuid

from brianswireless import crypto
from brianswireless.sms import TYPE, Sip, pack_address, pack_plain

SDP = ("v=0\r\no=- 1 1 IN IP4 {ip}\r\ns=-\r\nc=IN IP4 {ip}\r\nt=0 0\r\nm=audio 40000 RTP/AVP 104\r\n"
       "a=rtpmap:104 AMR/8000\r\n")


class Phone:
    def __init__(self, card, number, pcscf, domain, ip="127.0.0.1", port=0):
        self.card, self.number, self.pcscf, self.domain = card, number, pcscf, domain
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.s.bind((ip, port))
        self.ip, self.port = self.s.getsockname()
        self.inbox, self.cseq = [], 1
        self.me = f"sip:{number}@{domain}"
        self.routes, self.texts = [], []

    def send(self, method, uri, extra=(), body=b"", ctype=None, call=None, to=None, cseq=None, tag=None, routes=(), via=None):
        call = call or uuid.uuid4().hex
        self.cseq += 1
        n = cseq or self.cseq
        frm = getattr(self, "from_", self.me)
        self.via = via or f"SIP/2.0/UDP {self.ip}:{self.port};branch=z9hG4bK{uuid.uuid4().hex};rport"
        lines = [f"{method} {uri} SIP/2.0", f"Via: {self.via}",
                 "Max-Forwards: 70", f"From: <{frm}>;tag={tag or uuid.uuid4().hex[:8]}", f"To: {to or f'<{uri}>'}",
                 f"Call-ID: {call}", f"CSeq: {n} {method}", f"Contact: <sip:{self.card['imsi']}@{self.ip}:{self.port}>"]
        lines += [f"Route: {r}" for r in routes] + list(extra)
        if ctype:
            lines.append(f"Content-Type: {ctype}")
        lines += [f"Content-Length: {len(body)}", "", ""]
        self.s.sendto("\r\n".join(lines).encode() + body, self.pcscf)
        return call

    def wait(self, want, timeout=8):
        """The first message for which want(m) is true; others are kept for later."""
        end = time.monotonic() + timeout
        while True:
            for m in self.inbox:
                if want(m):
                    self.inbox.remove(m)
                    return m
            left = end - time.monotonic()
            if left <= 0:
                return None
            self.s.settimeout(left)
            try:
                data, source = self.s.recvfrom(65535)
                m = Sip(data)
                m.source = source
            except (TimeoutError, ValueError):
                continue
            if m.method == "CANCEL":
                self.s.sendto(m.reply(200, "OK"), m.source)
            if m.method == "MESSAGE":
                self.s.sendto(m.reply(200, "OK"), m.source)
                if self.on_text(m):
                    continue
            self.inbox.append(m)

    def on_text(self, m):
        """Confirm a text as a phone does. Everything else stays in the inbox."""
        if not m.body or m.body[0] & 7 != 1:
            return False
        if m.body not in [t.body for t in self.texts]:
            self.texts.append(m)
        center = re.search(r"sip:[^>;]+", m.get("p-asserted-identity") or m.get("from"))[0]
        self.send("MESSAGE", center, [f"In-Reply-To: {m.get('call-id')}"], bytes([2, m.body[1]]), TYPE)
        return True

    def final(self, call, method, timeout=8):
        return self.wait(lambda m: m.status and m.status >= 200 and m.get("call-id") == call
                         and m.get("cseq").endswith(method), timeout)

    def register(self, expires=600, key=None):
        user, uri = f"{self.card['imsi']}@{self.domain}", f"sip:{self.domain}"
        self.from_ = f"sip:{user}"
        call, auth = uuid.uuid4().hex, f'Digest username="{user}", realm="{self.domain}", uri="{uri}", nonce="", response=""'
        k, opc = bytes.fromhex(key or self.card["k"]), bytes.fromhex(self.card["opc"])
        for step in range(3):
            self.send("REGISTER", uri, [f"Authorization: {auth}", f"Expires: {expires}", "Supported: path"],
                      call=call, to=f"<{self.from_}>")
            m = self.final(call, "REGISTER")
            if m is None or m.status != 401 or step == 2:
                break
            h = m.get("www-authenticate")
            self.leaked_keys = bool(re.search(r"\b[ci]k=", h))
            nonce = re.search(r'nonce="([^"]*)"', h)[1]
            raw = base64.b64decode(nonce)
            res = crypto.f2345(k, opc, raw[:16])[0]
            qop = 'auth' if 'qop="auth' in h else None
            a1 = hashlib.md5(f"{user}:{self.domain}:".encode() + res).hexdigest()
            a2 = hashlib.md5(f"REGISTER:{uri}".encode()).hexdigest()
            mid = f"{nonce}:00000001:abcd:{qop}" if qop else nonce
            auth = (f'Digest username="{user}", realm="{self.domain}", uri="{uri}", nonce="{nonce}", algorithm=AKAv1-MD5, '
                    f'response="{hashlib.md5(f"{a1}:{mid}:{a2}".encode()).hexdigest()}"'
                    + (f', qop={qop}, nc=00000001, cnonce="abcd"' if qop else ""))
        return m.status if m else None

    def text(self, dest, words, ref=1, number=7):
        """Send a text. Returns the network's cause code, or None if it was accepted."""
        body = pack_plain(words)
        tpdu = bytes([1, number]) + pack_address(dest) + b"\0\0" + body[3:]
        call = self.send("MESSAGE", f"sip:+10000000000@{self.domain}", body=bytes([0, ref, 0, 0, len(tpdu)]) + tpdu,
                         ctype=TYPE)
        m = self.final(call, "MESSAGE")
        if m is None or m.status >= 300:
            return f"sip {m.status if m else 'timeout'}"
        r = self.wait(lambda m: m.method == "MESSAGE" and m.body[0] & 7 in (3, 5) and m.body[1] == ref)
        return "no answer" if r is None else None if r.body[0] & 7 == 3 else r.body[3]

    def invite(self, dest, uri=None):
        self.call, self.tag = uuid.uuid4().hex, uuid.uuid4().hex[:8]
        self.dest = uri or f"sip:{dest}@{self.domain};user=phone"
        self.send("INVITE", self.dest, body=SDP.format(ip=self.ip).encode(), ctype="application/sdp",
                  call=self.call, tag=self.tag)
        self.invite_seq = self.cseq
        self.invite_via = self.via

    def give_up(self):
        """Stop calling before anyone answers. Returns the status of the call."""
        self.send("CANCEL", self.dest, call=self.call, cseq=self.invite_seq, tag=self.tag, via=self.invite_via)
        self.final(self.call, "CANCEL")
        m = self.final(self.call, "INVITE")
        return m.status if m else None

    def answered(self, timeout=10):
        """Wait for the far end; acknowledge. Returns the status."""
        m = self.final(self.call, "INVITE", timeout)
        if m and m.status < 300:
            self.peer_to = m.get("to")
            self.peer = re.search(r"<([^>]+)>", m.get("contact"))[1]
            rr = [r for n, v in m.headers if n == "record-route" for r in v.split(",")]
            self.route_set = [r.strip() for r in rr][::-1]
            self.send("ACK", self.peer, call=self.call, to=self.peer_to, cseq=self.invite_seq, tag=self.tag, routes=self.route_set)
        return m.status if m else None

    def pick_up(self, timeout=8, status=200):
        m = self.wait(lambda m: m.method == "INVITE", timeout)
        if m is None:
            return None
        rr = "".join(f"Record-Route: {v}\r\n" for n, v in m.headers if n == "record-route")
        body = SDP.format(ip=self.ip).encode()
        r = m.reply(status, "OK").decode().replace("Content-Length: 0\r\n\r\n", "")
        self.s.sendto((r + rr + f"Contact: <sip:{self.card['imsi']}@{self.ip}:{self.port}>\r\nContent-Type: application/sdp\r\n"
                       f"Content-Length: {len(body)}\r\n\r\n").encode() + body, m.source)
        return m

    def hang_up(self):
        self.send("BYE", self.peer, call=self.call, to=self.peer_to, tag=self.tag, routes=self.route_set)
        m = self.final(self.call, "BYE")
        return m.status if m else None

    def other_hangs_up(self, timeout):
        m = self.wait(lambda m: m.method == "BYE", timeout)
        if m:
            self.s.sendto(m.reply(200, "OK"), m.source)
        return m is not None

    def close(self):
        self.s.close()
