"""One HTTP/2 request over plain TCP. Open5GS's 5G functions speak nothing older."""
import socket
import struct

DATA, HEADERS, RST, SETTINGS, PING, GOAWAY = 0, 1, 3, 4, 6, 7
STATUS = {8: 200, 9: 204, 10: 206, 11: 304, 12: 400, 13: 404, 14: 500}   # HPACK static table


def _frame(kind, flags, stream, data=b""):
    return struct.pack(">I", len(data))[1:] + bytes([kind, flags]) + struct.pack(">I", stream) + data


def _header(name, value):   # literal, never indexed, no Huffman coding
    out = b"\x10"
    for text in (name.encode(), value.encode()):
        if len(text) > 126:
            raise ValueError("header too long")
        out += bytes([len(text)]) + text
    return out


def post_json(address, path, body, timeout=5):
    """POST and return the status code. Raises OSError if no proper answer comes."""
    head = [(":method", "POST"), (":scheme", "http"), (":authority", f"{address[0]}:{address[1]}"), (":path", path),
            ("content-type", "application/json"), ("content-length", str(len(body)))]
    with socket.create_connection(address, timeout=timeout) as s:
        s.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" + _frame(SETTINGS, 0, 0)
                  + _frame(HEADERS, 4, 1, b"".join(_header(*h) for h in head)) + _frame(DATA, 1, 1, body))
        f = s.makefile("rb")
        while True:
            h = f.read(9)
            if len(h) < 9:
                raise OSError("connection closed without an answer")
            data = f.read(int.from_bytes(h[:3], "big"))
            kind, flags, stream = h[3], h[4], int.from_bytes(h[5:9], "big") & 0x7FFFFFFF
            if kind == SETTINGS and not flags & 1:
                s.sendall(_frame(SETTINGS, 1, 0))
            elif kind == PING and not flags & 1:
                s.sendall(_frame(PING, 1, 0, data))
            elif kind in (RST, GOAWAY):
                raise OSError("request refused")
            elif kind == HEADERS and stream == 1:
                if flags & 8:
                    data = data[1:]
                if flags & 32:
                    data = data[5:]
                while data and data[0] & 0xE0 == 0x20:   # table size updates may come first
                    long, data = data[0] & 31 == 31, data[1:]
                    while long and data:
                        long, data = bool(data[0] & 128), data[1:]
                first = data[0] & 0x7F if data and data[0] & 0x80 else 0
                return STATUS.get(first, 0)   # 0: answered, with some rarer code
