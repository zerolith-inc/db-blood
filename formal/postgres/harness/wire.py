"""PostgreSQL frontend frames and bounded response decoding."""
from struct import pack, unpack


def string(value):
    return value.encode() + b"\0"


def message(tag, body=b""):
    return tag + pack("!I", len(body) + 4) + body


def query(sql):
    return message(b"Q", string(sql))


def vector(code, values):
    return pack(f"!H{len(values)}{code}", len(values), *values)


def fields(values):
    return pack("!H", len(values)) + b"".join(
        pack("!i", -1) if v is None else pack("!i", len(v)) + v for v in values)


def parse(name, sql):
    return message(b"P", string(name) + string(sql) + vector("I", ()))


def bind(portal, statement, values=(), inputs=(), outputs=()):
    return message(b"B", string(portal) + string(statement) + vector("H", inputs)
                   + fields(values) + vector("H", outputs))


def describe(kind, name):
    return message(b"D", kind + string(name))


def execute(name, limit=0):
    return message(b"E", string(name) + pack("!I", limit))


def close(kind, name):
    return message(b"C", kind + string(name))


def column(name, oid=23, size=4, modifier=-1, fmt=0, table=0, number=0):
    return string(name) + pack("!IhIhih", table, number, oid, size, modifier, fmt)


def description(*columns):
    return b"T", pack("!H", len(columns)) + b"".join(columns)


def parameters(*oids):
    return b"t", vector("I", oids)


def row(*values):
    return b"D", fields(values)


def complete(tag):
    return b"C", string(tag)


PARSED = b"1", b""
BOUND = b"2", b""
CLOSED = b"3", b""
SUSPENDED = b"s", b""
NO_DATA = b"n", b""


def receive(reader, *, fatal=False):
    tag = reader.read(1)
    if not tag:
        raise AssertionError("unexpected end of PostgreSQL responses")
    if fatal and tag != b"E":
        raise AssertionError(("expected fatal response", tag))
    length, = unpack("!I", reader.read(4))
    if not 4 <= length <= 65536:
        raise AssertionError(("unexpected frame size for this workload", tag, length))
    body = reader.read(length - 4)
    if len(body) != length - 4:
        raise AssertionError(("truncated frame", tag, length, body))
    if tag == b"N":
        if not body.endswith(b"\0\0"):
            raise AssertionError(("unterminated NoticeResponse", body))
        # Only the PostgreSQL source file, line and routine are engine-specific.
        body = [f for f in body[:-2].split(b"\0") if f[:1] not in (b"F", b"L", b"R")]
    if tag == b"E":
        # Keep the diagnostic fields checked by queries.py, independent of locale and field order.
        if not body.endswith(b"\0\0"):
            raise AssertionError(("unterminated ErrorResponse", body))
        if fatal and b"VFATAL" not in body[:-2].split(b"\0"):
            raise AssertionError(("expected fatal severity", body))
        body = sorted(f for f in body[:-2].split(b"\0") if f[:1] in b"CPstcdn")
    return tag, body


def columns(oid, number=2):
    return description(column("k", 20, 8, table=oid, number=1),
                       column("v", 25, -1, table=oid, number=number))


IDLE = (b"Z", b"I")
ACTIVE = (b"Z", b"T")
FAILED = (b"Z", b"E")
NO_TX = (b"N", [b"SWARNING", b"VWARNING", b"C25P01", b"Mthere is no transaction in progress"])
NESTED = (b"N", [b"SWARNING", b"VWARNING", b"C25001", b"Mthere is already a transaction in progress"])


def status(name):
    return b"S", string("application_name") + string(name)
