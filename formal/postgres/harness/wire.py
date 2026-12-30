"""PostgreSQL frontend frames and bounded response decoding."""
from contextlib import contextmanager
import os
from socket import AF_UNIX, socket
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


def receive(reader, *, fatal=False, sqlstate_only=False):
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
    if tag == b"N" and not sqlstate_only:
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
        if sqlstate_only:
            body = next(f[1:] for f in body[:-2].split(b"\0") if f.startswith(b"C"))
        else:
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


def startup(user="postgres", database="postgres", **extra):
    pairs = [("user", user), ("database", database), *extra.items()]
    payload = pack("!I", 3 << 16) + b"".join(string(k) + string(v) for k, v in pairs) + b"\0"
    return message(b"", payload)


class WireSession:
    """Bounded PostgreSQL 3.0 wire session over a Unix or TCP socket."""

    def __init__(self, sock, *, user="postgres", database="postgres", sqlstate_only=False, handshake=True):
        self.sock = sock
        self.reader = sock.makefile("rb")
        self.sqlstate_only = sqlstate_only
        self.settings = {}
        self.backend_key = b""
        if handshake:
            self.sock.sendall(startup(user=user, database=database))
            if self.receive() != (b"R", pack("!I", 0)):
                raise AssertionError("expected AuthenticationOk")
            while True:
                tag, body = self.receive()
                if tag != b"S":
                    break
                key, value, _ = body.split(b"\0")
                self.settings[key] = value
            if tag != b"K":
                raise AssertionError(("expected BackendKeyData", tag))
            self.backend_key = body
            if self.receive() != IDLE:
                raise AssertionError("expected ReadyForQuery IDLE")

    @classmethod
    def connect_unix(cls, directory, *, port=5432, timeout=10, **kwargs):
        if not os.path.isabs(directory):
            raise AssertionError("expected private Unix socket directory")
        sock = socket(AF_UNIX)
        sock.settimeout(timeout)
        sock.connect(os.path.join(directory, f".s.PGSQL.{port}"))
        return cls(sock, **kwargs)

    @classmethod
    @contextmanager
    def borrowed(cls, pgconn, *, timeout=5, **kwargs):
        sock = socket(fileno=os.dup(pgconn.socket))
        sock.settimeout(timeout)
        session = cls(sock, handshake=False, **kwargs)
        try:
            yield session
        finally:
            session.close(terminate=False)

    def receive(self, *, fatal=False):
        return receive(self.reader, fatal=fatal, sqlstate_only=self.sqlstate_only)

    def exchange(self, requests, *expected):
        self.sock.sendall(requests)
        for index, frame in enumerate(expected, 1):
            actual = self.receive()
            if actual != frame:
                raise AssertionError((f"response {index}", actual, frame, requests))

    def flush(self, requests, *expected):
        self.exchange(requests + message(b"H"), *expected)

    def sync(self, requests, *expected, status=b"I"):
        self.exchange(requests + message(b"S"), *expected, (b"Z", status))

    def command(self, sql, tag, status=b"I"):
        self.exchange(query(sql), complete(tag), (b"Z", status))

    def until_ready(self, requests=b""):
        if requests:
            self.sock.sendall(requests)
        frames = []
        while not frames or frames[-1][0] != b"Z":
            frames.append(self.receive())
        return frames

    def close(self, *, terminate=True):
        try:
            if terminate:
                self.sock.sendall(message(b"X"))
                if self.reader.read(1) != b"":
                    raise AssertionError("unexpected response after final ReadyForQuery")
        finally:
            self.reader.close()
            self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close(terminate=exc[0] is None)
