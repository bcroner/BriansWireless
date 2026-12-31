"""Just enough Diameter (RFC 6733) to answer credit-control requests."""
import struct

VENDOR_3GPP = 10415
REQUEST, PROXIABLE, ERROR = 0x80, 0x40, 0x20

CER, DWR, DPR, CCR, CANCEL_LOCATION = 257, 280, 282, 272, 317

SUCCESS = 2001
COMMAND_UNSUPPORTED, UNABLE_TO_DELIVER, TOO_BUSY, APPLICATION_UNSUPPORTED = 3001, 3002, 3004, 3007
UNKNOWN_PEER = 3010
SERVICE_DENIED, CREDIT_LIMIT_REACHED = 4010, 4012
UNKNOWN_SESSION, BAD_VALUE, MISSING_AVP, NO_COMMON_APPLICATION, UNABLE_TO_COMPLY = 5002, 5004, 5005, 5010, 5012
USER_UNKNOWN, RATING_FAILED = 5030, 5031

MAX_MESSAGE = 65536


class Malformed(Exception):
    pass


class Avps(list):
    """Decoded AVPs as (code, vendor, data). Groups are decoded when asked for."""

    @classmethod
    def parse(cls, data):
        out, pos = cls(), 0
        while pos < len(data):
            if len(data) - pos < 8:
                raise Malformed("AVP header cut short")
            code, word = struct.unpack_from(">II", data, pos)
            flags, size = word >> 24, word & 0xFFFFFF
            head = 12 if flags & 0x80 else 8
            if size < head or pos + size > len(data):
                raise Malformed(f"AVP {code} has a wrong length")
            vendor = struct.unpack_from(">I", data, pos + 8)[0] if head == 12 else 0
            out.append((code, vendor, bytes(data[pos + head:pos + size])))
            pos += (size + 3) & ~3
        return out

    def raw(self, code, vendor=0):
        return next((d for c, v, d in self if (c, v) == (code, vendor)), None)

    def all(self, code, vendor=0):
        return [Avps.parse(d) for c, v, d in self if (c, v) == (code, vendor)]

    def group(self, code, vendor=0):
        d = self.raw(code, vendor)
        return Avps() if d is None else Avps.parse(d)

    def number(self, code, vendor=0):
        d = self.raw(code, vendor)
        if d is None:
            return None
        if len(d) not in (4, 8):
            raise Malformed(f"AVP {code} is not a number")
        return int.from_bytes(d, "big")

    def text(self, code, vendor=0):
        d = self.raw(code, vendor)
        try:
            return None if d is None else d.decode()
        except UnicodeDecodeError:
            raise Malformed(f"AVP {code} is not text") from None


def avp(code, value, vendor=0, wide=False):
    """Encode one AVP. Numbers take 4 bytes, or 8 if `wide`; lists become groups."""
    if isinstance(value, int):
        value = value.to_bytes(8 if wide else 4, "big")
    elif isinstance(value, str):
        value = value.encode()
    elif isinstance(value, (list, tuple)):
        value = b"".join(value)
    head = 12 if vendor else 8
    out = struct.pack(">II", code, ((0xC0 if vendor else 0x40) << 24) | (head + len(value)))
    return out + (struct.pack(">I", vendor) if vendor else b"") + value + b"\0" * (-len(value) % 4)


def message(code, flags, app, hop, end, avps):
    body = b"".join(avps)
    return struct.pack(">IIIII", (1 << 24) | (20 + len(body)), (flags << 24) | code, app, hop, end) + body


def read(recv_exact):
    """Read one message. Returns (code, flags, app, hop, end, avps), or None at a clean end."""
    head = recv_exact(20)
    if head is None:
        return None
    first, second, app, hop, end = struct.unpack(">IIIII", head)
    size = first & 0xFFFFFF
    if first >> 24 != 1 or not 20 <= size <= MAX_MESSAGE or size % 4:
        raise Malformed("not a Diameter message")
    body = recv_exact(size - 20) if size > 20 else b""
    if body is None:
        raise Malformed("message cut short")
    return second & 0xFFFFFF, second >> 24, app, hop, end, body
