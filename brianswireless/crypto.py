"""SIM authentication (3GPP Milenage, 4G and 5G key derivation) and key storage.

AES here is plain Python so the package has no dependencies. It is not
constant-time: run it on a machine you control, never where an untrusted
program shares the CPU.
"""
import hashlib
import hmac
import os


def _tables():
    exp, log, x = [0] * 255, [0] * 256, 1
    for i in range(255):
        exp[i], log[x] = x, i
        x ^= ((x << 1) ^ (0x11B if x & 0x80 else 0)) & 0xFF
    sbox = []
    for v in range(256):
        inv = exp[-log[v] % 255] if v else 0
        out = 0x63
        for shift in range(5):
            out ^= ((inv << shift) | (inv >> (8 - shift))) & 0xFF
        sbox.append(out)
    return sbox


_SBOX = _tables()
_X2 = [((v << 1) ^ (0x1B if v & 0x80 else 0)) & 0xFF for v in range(256)]


def _expand(key):
    words, rcon = [list(key[i:i + 4]) for i in range(0, 16, 4)], 1
    for i in range(4, 44):
        w = list(words[i - 1])
        if i % 4 == 0:
            w = [_SBOX[b] for b in w[1:] + w[:1]]
            w[0] ^= rcon
            rcon = _X2[rcon]
        words.append([a ^ b for a, b in zip(words[i - 4], w)])
    return [sum(words[r * 4:r * 4 + 4], []) for r in range(11)]


def aes128(key, block):
    if len(key) != 16 or len(block) != 16:
        raise ValueError("AES-128 needs a 16-byte key and a 16-byte block")
    rk = _expand(key)
    s = [a ^ b for a, b in zip(block, rk[0])]
    for r in range(1, 11):
        s = [_SBOX[s[(i + 4 * (i % 4)) % 16]] for i in range(16)]
        if r < 10:
            m = []
            for c in range(0, 16, 4):
                a = s[c:c + 4]
                t = a[0] ^ a[1] ^ a[2] ^ a[3]
                m += [a[i] ^ t ^ _X2[a[i] ^ a[(i + 1) % 4]] for i in range(4)]
            s = m
        s = [a ^ b for a, b in zip(s, rk[r])]
    return bytes(s)


def xor(a, b):
    if len(a) != len(b):
        raise ValueError("length mismatch")
    return bytes(x ^ y for x, y in zip(a, b))


# --- Milenage, 3GPP TS 35.206 -------------------------------------------------

def make_opc(k, op):
    return xor(aes128(k, op), op)


def _out(k, opc, temp, rot, const):
    n = rot // 8
    x = xor(temp, opc)
    x = bytearray(x[n:] + x[:n])
    x[15] ^= const
    return xor(aes128(k, bytes(x)), opc)


def f1(k, opc, rand, sqn, amf):
    """Return (MAC-A, MAC-S)."""
    temp = aes128(k, xor(rand, opc))
    in1 = xor((sqn + amf) * 2, opc)
    out = xor(aes128(k, xor(temp, in1[8:] + in1[:8])), opc)
    return out[:8], out[8:]


def f2345(k, opc, rand):
    """Return RES, CK, IK, AK, and AK* (used only for resynchronisation)."""
    temp = aes128(k, xor(rand, opc))
    o2 = _out(k, opc, temp, 0, 1)
    return (o2[8:], _out(k, opc, temp, 32, 2), _out(k, opc, temp, 64, 4),
            o2[:6], _out(k, opc, temp, 96, 8)[:6])


# --- Key derivation, TS 33.401 A.2 and TS 33.501 A.2, A.4 ---------------------

def _kdf(key, fc, *params):
    s = bytes([fc]) + b"".join(p + len(p).to_bytes(2, "big") for p in params)
    return hmac.new(key, s, hashlib.sha256).digest()


def plmn_bytes(mcc, mnc):
    d = mcc + mnc
    third = "f" if len(mnc) == 2 else mnc[2]
    return bytes.fromhex(d[1] + d[0] + third + d[2] + d[4] + d[3])


def serving_network(mcc, mnc):
    return f"5G:mnc{mnc.zfill(3)}.mcc{mcc}.3gppnetwork.org"


def kasme(ck, ik, plmn, sqn_xor_ak):
    return _kdf(ck + ik, 0x10, plmn, sqn_xor_ak)


def kausf(ck, ik, sn_name, sqn_xor_ak):
    return _kdf(ck + ik, 0x6A, sn_name.encode(), sqn_xor_ak)


def res_star(ck, ik, sn_name, rand, res):
    return _kdf(ck + ik, 0x6B, sn_name.encode(), rand, res)[16:]


# --- Keeping SIM keys and PINs safe on disk -----------------------------------

class Vault:
    """Encrypts SIM keys (AES-128-CTR, then HMAC-SHA256) and hashes PINs."""

    def __init__(self, master):
        if len(master) != 32:
            raise ValueError("master key must be 32 bytes")
        self._enc = hmac.new(master, b"enc", hashlib.sha256).digest()[:16]
        self._mac = hmac.new(master, b"mac", hashlib.sha256).digest()
        self._pin = hmac.new(master, b"pin", hashlib.sha256).digest()

    def _stream(self, nonce, data):
        out = b""
        for i in range(0, len(data), 16):
            pad = aes128(self._enc, nonce + (i // 16).to_bytes(4, "big"))
            out += xor(data[i:i + 16], pad[:len(data[i:i + 16])])
        return out

    def _tag(self, label, body):
        return hmac.new(self._mac, label.encode() + b"\0" + body, hashlib.sha256).digest()

    def seal(self, data, label):
        nonce = os.urandom(12)
        body = nonce + self._stream(nonce, data)
        return body + self._tag(label, body)

    def open(self, blob, label):
        body, tag = blob[:-32], blob[-32:]
        if not hmac.compare_digest(tag, self._tag(label, body)):
            raise ValueError("SIM key failed its integrity check (wrong master key or altered data)")
        return self._stream(body[:12], body[12:])

    def hash_pin(self, pin, salt=None):
        salt = salt or os.urandom(16)
        keyed = hmac.new(self._pin, pin.encode(), hashlib.sha256).digest()
        return salt + hashlib.scrypt(keyed, salt=salt, n=2 ** 14, r=8, p=1)

    def pin_ok(self, pin, stored):
        return hmac.compare_digest(self.hash_pin(pin, stored[:16]), stored)
