"""M6 Simple Query wire transcript on one disposable, empty local database."""
import os
import socket
from contextlib import ExitStack, contextmanager
from struct import pack, unpack_from

from psycopg import pq

from harness.sql import check as compare, expect_raises
# local_process.py and tls_process.py also load message and string via runpy.
from harness.wire import IDLE, column, columns, complete, description, message, query, receive, row, string

SELECT = "SELECT * FROM a ORDER BY k"
QUERIES = {
    "empty": "",
    "tables": "CREATE TABLE a(k bigint PRIMARY KEY, v text); CREATE TABLE b(k bigint PRIMARY KEY, v text)",
    "seed": "INSERT INTO a VALUES (1,NULL),(2,''),(3,'猫'); " + SELECT,
    "other": "SELECT * FROM b ORDER BY k",
    "catalog": "SELECT 'a'::regclass::oid AS a, 'b'::regclass::oid AS b",
    "parse": "BEGIN; INSERT INTO a VALUES(4,'日'); SELCT 1",
    "implicit": "INSERT INTO a VALUES(4,'tmp'); INSERT INTO a VALUES(2,'dup'); DELETE FROM a",
    "after implicit": SELECT,
    "begin": "BEGIN; INSERT INTO a VALUES(4,'private')",
    "private": SELECT,
    "failed": "INSERT INTO a VALUES(1,'dup'); ROLLBACK",
    "blocked": SELECT,
    "rollback": "ROLLBACK",
    "after rollback": SELECT,
}


def check_negotiation(host, port, ceiling):
    # Both local endpoints decline each method once. A repeat is parsed
    # as an unsupported protocol version, even across the other method.
    unix = host.startswith("/")
    address = os.path.join(host, f".s.PGSQL.{port}") if unix else (host, port)

    @contextmanager
    def connection():
        with socket.socket(socket.AF_UNIX if unix else socket.AF_INET) as sock:
            sock.settimeout(5)
            sock.connect(address)
            with sock.makefile("rb") as reader:
                yield sock, reader

    options = b"user\0postgres\0database\0main\0\0"
    for major, minor in ((0, 0), (0, 1), (0, 65535), (1, 0), (2, 0), (4, 0), (65535, 0)):
        with connection() as (sock, reader):
            sock.sendall(pack("!IHH", len(options) + 8, major, minor) + options)
            # Legacy errors (nonzero versions below 3.0) carry no SQLSTATE.
            if (0, 0) < (major, minor) < (3, 0):
                expected = (f"EFATAL:  unsupported frontend protocol {major}.{minor}: "
                            f"server supports 3.0 to {ceiling}\n\0").encode()
                compare(("legacy fatal startup response", major), expected, reader.read(len(expected)))
            else:
                compare(("unsupported protocol major", major), (b"E", [b"C0A000"]), receive(reader, fatal=True))
            compare(("data after unsupported startup", major), b"", reader.read(1))
    ssl, gss = 80877103, 80877104
    for first, other in ((ssl, gss), (gss, ssl)):
        for offers in ((first,), (first, other)):
            with connection() as (sock, reader):
                for method in offers:
                    sock.sendall(pack("!II", 8, method))
                    compare(("negotiation refusal", offers, method), b"N", reader.read(1))
                sock.sendall(pack("!II", 8, first))
                if receive(reader, fatal=True) != (b"E", [b"C0A000"]) or reader.read(1):
                    raise AssertionError(("expected fatal unsupported protocol", offers))


def exchange(sock, reader):
    empty, tables, seed, *rest = map(query, QUERIES.values())
    split = seed.index("猫".encode()) + 1
    # Require the previous ReadyForQuery before releasing the rest of a length
    # word or UTF-8 character. Send the remaining Queries without waiting.
    writes = {
        "empty": empty + tables[:3],
        "tables": tables[3:] + seed[:split],
        "seed": seed[split:] + b"".join(rest),
    }
    transcript = {}
    for stage in QUERIES:
        if stage in writes:
            sock.sendall(writes[stage])
        frames = transcript[stage] = []
        while not frames or frames[-1][0] != b"Z":
            frames.append(receive(reader))
    return transcript


def origin(frame):
    # OIDs are allocated per database. Bind the first k field of each table,
    # then check every byte of both columns and all later descriptions.
    tag, body = frame
    if tag != b"T" or not body.startswith(b"\0\x02k\0"):
        raise AssertionError(("expected two-column RowDescription", frame))
    return unpack_from("!I", body, 4)[0]


def verify(transcript):
    def check(stage, *frames, state=b"I"):
        compare(stage, [*frames, (b"Z", state)], transcript[stage])

    check("empty", (b"I", b""))
    check("tables", complete("CREATE TABLE"), complete("CREATE TABLE"))
    a = origin(transcript["seed"][1])
    b = origin(transcript["other"][0])
    if not a or not b or a == b:
        raise AssertionError(("relation OIDs", a, b))
    rows = [columns(a), row(b"1", None), row(b"2", b""), row(b"3", "猫".encode())]
    result = [*rows, complete("SELECT 3")]
    duplicate = (b"E", [b"C23505", b"na_pkey", b"spublic", b"ta"])
    check("seed", complete("INSERT 0 3"), *result)
    check("other", columns(b), complete("SELECT 0"))
    check("catalog", description(column("a", 26), column("b", 26)),
          row(str(a).encode(), str(b).encode()), complete("SELECT 1"))
    check("parse", (b"E", [b"C42601", b"P37"]))
    check("implicit", complete("INSERT 0 1"), duplicate)
    check("after implicit", *result)
    check("begin", complete("BEGIN"), complete("INSERT 0 1"), state=b"T")
    check("private", *rows, row(b"4", b"private"), complete("SELECT 4"), state=b"T")
    check("failed", duplicate, state=b"E")
    check("blocked", (b"E", [b"C25P02"]), state=b"E")
    check("rollback", complete("ROLLBACK"))
    check("after rollback", *result)


def check_connection(conn):
    """Consume a freshly authenticated local plaintext PGconn, including Terminate."""
    with ExitStack() as sockets:
        try:
            if conn.status != pq.ConnStatus.OK:
                raise RuntimeError(conn.error_message)
            if (conn.ssl_in_use or conn.full_protocol_version != 30000
                    or conn.transaction_status != pq.TransactionStatus.IDLE):
                raise AssertionError("expected idle plaintext protocol 3.0 session")
            sock = sockets.enter_context(socket.socket(fileno=os.dup(conn.socket)))
            sock.settimeout(10)
            reader = sockets.enter_context(sock.makefile("rb"))
            transcript = exchange(sock, reader)
        finally:
            conn.finish()  # libpq sends Terminate. Keep the duplicate open to check for trailing frames.
        if reader.read(1):
            raise AssertionError("unexpected response after final ReadyForQuery")
    verify(transcript)
    return transcript


def controls(transcript):
    a = origin(transcript["seed"][1])
    b = origin(transcript["other"][0])
    seed = transcript["seed"]
    result = transcript["after rollback"]
    changes = [
        ("catalog", [transcript["catalog"][0], row(str(b).encode(), str(a).encode()), complete("SELECT 1"), IDLE]),
        ("tables", transcript["tables"][:-1]),
        ("tables", [*transcript["tables"], IDLE]),
        ("seed", [*seed[:2], seed[5], *seed[2:5], seed[-1]]),
        ("seed", [*seed[:2], row(b"1", b""), *seed[3:]]),
        ("seed", [*seed[:4], row(b"3", b"?"), *seed[5:]]),
        ("parse", [(b"E", [b"C42601", b"P39"]), IDLE]),
        ("failed", [transcript["failed"][0], IDLE]),
        ("blocked", transcript["failed"]),
        ("after rollback", [columns(b), *result[1:]]),
        ("after rollback", [columns(a, number=1), *result[1:]]),
        ("after rollback", [*transcript["private"][:-1], result[-1]]),
    ]
    return check_mutations(verify, transcript, changes)


def check_mutations(verify, transcript, changes):
    """Require each altered stage to fail on the exact expected and observed values."""
    count = 0
    for stage, changed in changes:
        exc = expect_raises(AssertionError, verify, transcript | {stage: changed})
        if exc.args != ((stage, transcript[stage], changed),):
            raise exc
        count += 1
    return count
