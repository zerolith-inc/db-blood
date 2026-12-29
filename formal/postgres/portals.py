"""Compare extended-query frames on the disposable PostgreSQL 18.7 Unix socket."""
import os
from socket import AF_UNIX, socket
from struct import pack, unpack
import time
import unittest

import psycopg


def string(value):
    return value.encode() + b"\0"


def message(tag, body=b""):
    return tag + pack("!I", len(body) + 4) + body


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
SERIES = "SELECT n FROM (VALUES (1),(2),(3)) AS t(n) ORDER BY n"


class Portals(unittest.TestCase):
    def setUp(self):
        self.sock = socket(AF_UNIX)
        self.addCleanup(self.sock.close)
        self.sock.settimeout(10)
        directory = os.environ["ZDB_REFERENCE_SOCKET"]
        self.assertTrue(os.path.isabs(directory), "expected private Unix socket directory")
        self.sock.connect(os.path.join(directory, ".s.PGSQL.5432"))
        self.reader = self.sock.makefile("rb")
        self.addCleanup(self.reader.close)
        startup = pack("!I", 3 << 16) + b"user\0postgres\0database\0postgres\0\0"
        self.sock.sendall(message(b"", startup))
        self.assertEqual(self.receive(), (b"R", pack("!I", 0)))
        settings = {}
        while True:
            tag, body = self.receive()
            if tag != b"S":
                break
            key, value, _ = body.split(b"\0")
            settings[key] = value
        self.assertEqual(settings[b"server_version"].split()[0], b"18.7")
        self.assertEqual(settings[b"TimeZone"], b"UTC")
        self.assertEqual(settings[b"DateStyle"], b"ISO, YMD")
        self.assertEqual(settings[b"IntervalStyle"], b"postgres")
        self.assertEqual(tag, b"K")
        self.backend_key = body
        self.assertEqual(self.receive(), (b"Z", b"I"))

    def tearDown(self):
        self.sock.sendall(message(b"X"))
        self.assertEqual(self.reader.read(1), b"", "unexpected response after final ReadyForQuery")

    def receive(self):
        tag = self.reader.read(1)
        self.assertTrue(tag, "unexpected end of PostgreSQL responses")
        length, = unpack("!I", self.reader.read(4))
        body = self.reader.read(length - 4)
        self.assertEqual(len(body), length - 4)
        if tag == b"E":
            # Keep SQLSTATE, excluding localized messages and source locations.
            body = next(field[1:] for field in body.split(b"\0") if field.startswith(b"C"))
        return tag, body

    def exchange(self, requests, *expected):
        self.sock.sendall(requests)
        for index, frame in enumerate(expected, 1):
            self.assertEqual(self.receive(), frame, f"response {index} to {requests!r}")

    def flush(self, requests, *expected):
        # Read these frames before sending any more input. Extra frames would
        # displace the following expected response, including a premature Z.
        self.exchange(requests + message(b"H"), *expected)

    def sync(self, requests, *expected, status=b"I"):
        self.exchange(requests + message(b"S"), *expected, (b"Z", status))

    def command(self, sql, tag, status=b"I"):
        self.exchange(message(b"Q", string(sql)), complete(tag), (b"Z", status))

    def test_exact_limit_requires_another_execute(self):
        self.flush(parse("q", SERIES) + bind("p", "q") + execute("p", 2),
                   PARSED, BOUND, row(b"1"), row(b"2"), SUSPENDED)
        self.flush(execute("p", 1), row(b"3"), SUSPENDED)
        self.sync(execute("p", 1) + execute("p"), complete("SELECT 0"), complete("SELECT 0"))

    def test_short_batch_and_unlimited_remainder(self):
        for limit in (2, 0):
            with self.subTest(limit=limit):
                self.sync(parse("", SERIES) + bind("", "") + execute("", 2) + execute("", limit),
                          PARSED, BOUND, row(b"1"), row(b"2"), SUSPENDED,
                          row(b"3"), complete("SELECT 1"))

    def test_bind_fixes_own_write_boundary(self):
        self.command("BEGIN", "BEGIN", b"T")
        self.command("CREATE TEMP TABLE items(k bigint)", "CREATE TABLE", b"T")
        self.command("INSERT INTO items VALUES(1)", "INSERT 0 1", b"T")
        self.sync(parse("", "SELECT * FROM items ORDER BY k") + bind("", ""), PARSED, BOUND, status=b"T")
        # A separate portal is necessary: nonempty Simple Query and a
        # second unnamed Bind each replace the unnamed SELECT portal.
        self.sync(parse("", "INSERT INTO items VALUES(2)") + bind("writer", "") + execute("writer"),
                  PARSED, BOUND, complete("INSERT 0 1"), status=b"T")
        self.sync(execute("") + execute(""), row(b"1"), complete("SELECT 1"), complete("SELECT 0"), status=b"T")
        self.command("ROLLBACK", "ROLLBACK")

    def test_unlimited_and_empty(self):
        self.sync(parse("", SERIES) + bind("", "") + execute(""),
                  PARSED, BOUND, row(b"1"), row(b"2"), row(b"3"), complete("SELECT 3"))
        self.sync(parse("", "SELECT 1 AS n WHERE false") + bind("", "")
                  + describe(b"P", "") + execute("", 1),
                  PARSED, BOUND, description(column("n")), complete("SELECT 0"))

    def test_no_data_and_zero_columns(self):
        for sql, terminal in [("", (b"I", b"")),
                              ("CREATE TEMP TABLE empty(i int)", complete("CREATE TABLE"))]:
            with self.subTest(sql=sql):
                self.sync(parse("", sql) + describe(b"S", "") + bind("", "")
                          + describe(b"P", "") + execute("", 1),
                          PARSED, parameters(), NO_DATA, BOUND, NO_DATA, terminal)
        self.sync(parse("", "SELECT") + describe(b"S", "") + bind("", "")
                  + describe(b"P", "") + execute(""),
                  PARSED, parameters(), description(), BOUND, description(), row(), complete("SELECT 1"))

    def test_formats_belong_to_each_portal(self):
        sql = "SELECT $1::int AS k, $2::text AS v, $3::bytea AS b"
        binary = pack("!i", -42)
        text = "日本語".encode()
        plain = description(column("k"), column("v", 25, -1), column("b", 17, -1))
        mixed = description(column("k", fmt=1), column("v", 25, -1), column("b", 17, -1, fmt=1))
        self.flush(parse("q", sql) + describe(b"S", "q"),
                   PARSED, parameters(23, 25, 17), plain)
        self.flush(bind("a", "q", [binary, text, b"\0\xff"], [1, 0, 1], [1, 0, 1])
                   + describe(b"P", "a") + bind("b", "q", [b"7", b"", None])
                   + describe(b"P", "b") + describe(b"S", "q"),
                   BOUND, mixed, BOUND, plain, parameters(23, 25, 17), plain)
        self.flush(execute("a", 1) + execute("b") + describe(b"P", "a"),
                   row(binary, text, b"\0\xff"), SUSPENDED,
                   row(b"7", b"", None), complete("SELECT 1"), mixed)
        self.sync(execute("a") + bind("", "q", [binary, None, b""], [1], [1])
                  + describe(b"P", "") + execute(""),
                  complete("SELECT 0"), BOUND,
                  description(column("k", fmt=1), column("v", 25, -1, fmt=1),
                              column("b", 17, -1, fmt=1)),
                  row(binary, None, b""), complete("SELECT 1"))

    def test_input_and_output_formats_are_independent(self):
        binary = pack("!i", -42)
        self.sync(parse("q", "SELECT $1::int AS i, $2::bytea AS b")
                  + bind("p", "q", [b"-42", br"\x00ff"], outputs=[1])
                  + describe(b"S", "q") + execute("p")
                  + bind("t", "q", [binary, b"\0\xff"], inputs=[1]) + execute("t"),
                  PARSED, BOUND, parameters(23, 17), description(column("i"), column("b", 17, -1)),
                  row(binary, b"\0\xff"), complete("SELECT 1"),
                  BOUND, row(b"-42", br"\x00ff"), complete("SELECT 1"))

    def relation_oid(self, name):
        # Map this session's generated relation OID via an independent SQL lookup.
        self.exchange(message(b"Q", string(f"SELECT '{name}'::regclass::oid AS id")),
                      description(column("id", 26)))
        tag, body = self.receive()
        oid = int(body[6:])
        self.assertGreater(oid, 0)
        self.assertEqual((tag, body), row(str(oid).encode()))
        self.assertEqual(self.receive(), complete("SELECT 1"))
        self.assertEqual(self.receive(), (b"Z", b"I"))
        return oid

    def test_describe_attribute_origins(self):
        self.command("CREATE TEMP TABLE items(id int, label varchar(5))", "CREATE TABLE")
        oid = self.relation_oid("items")
        sql = "SELECT label AS renamed, id + 1 AS computed, id FROM items"
        expected = description(column("renamed", 1043, -1, 9, table=oid, number=2),
                               column("computed"), column("id", table=oid, number=1))
        self.sync(parse("q", sql) + describe(b"S", "q") + bind("p", "q")
                  + describe(b"P", "p") + execute("p"),
                  PARSED, parameters(), expected, BOUND, expected, complete("SELECT 0"))

    def test_empty_simple_query_keeps_unnamed_portal(self):
        self.command("BEGIN", "BEGIN", b"T")
        self.sync(parse("", SERIES) + bind("", "") + execute("", 1),
                  PARSED, BOUND, row(b"1"), SUSPENDED, status=b"T")
        self.exchange(message(b"Q", string("")), (b"I", b""), (b"Z", b"T"))
        self.sync(execute("") + bind("b", ""),
                  row(b"2"), row(b"3"), complete("SELECT 2"), (b"E", b"26000"), status=b"E")
        self.command("ROLLBACK", "ROLLBACK")

    def test_exact_returning(self):
        self.command("CREATE TEMP TABLE events(i int)", "CREATE TABLE")
        self.sync(parse("add", "INSERT INTO events VALUES (1),(2),(3) RETURNING 1")
                  + bind("p", "add") + execute("p", 3) + execute("p"),
                  PARSED, BOUND, row(b"1"), row(b"1"), row(b"1"), SUSPENDED, complete("INSERT 0 0"))
        self.sync(parse("", "SELECT i FROM events ORDER BY i") + bind("", "") + execute(""),
                  PARSED, BOUND, row(b"1"), row(b"2"), row(b"3"), complete("SELECT 3"))

    def test_flush_does_not_commit_or_recover(self):
        self.command("CREATE TEMP TABLE events(i int PRIMARY KEY)", "CREATE TABLE")
        sql = "INSERT INTO events VALUES($1)"
        self.flush(parse("add", sql) + describe(b"S", "add")
                   + bind("", "add", [b"1"]) + describe(b"P", "") + execute(""),
                   PARSED, parameters(23), NO_DATA, BOUND, NO_DATA, complete("INSERT 0 1"))
        self.flush(bind("", "add", [b"1"]) + execute(""), BOUND, (b"E", b"23505"))
        self.sync(bind("", "add", [b"2"]) + execute("") + close(b"S", "add"))
        self.sync(bind("", "add", [b"3"]) + execute("")
                  + parse("", "SELECT i FROM events ORDER BY i") + bind("", "") + execute(""),
                  BOUND, complete("INSERT 0 1"), PARSED, BOUND, row(b"3"), complete("SELECT 1"))

    def test_insert_returning_completion_and_early_close(self):
        self.command("CREATE TEMP TABLE events(i int)", "CREATE TABLE")
        self.sync(parse("add", "INSERT INTO events VALUES (1),(2),(3) RETURNING 1")
                  + bind("p", "add") + execute("p", 1) + execute("p"),
                  PARSED, BOUND, row(b"1"), SUSPENDED, row(b"1"), row(b"1"), complete("INSERT 0 2"))
        self.flush(bind("p", "add") + execute("p", 1), BOUND, row(b"1"), SUSPENDED)
        self.sync(parse("", "SELECT count(*) FROM events") + bind("", "") + execute("")
                  + close(b"P", "p"),
                  PARSED, BOUND, row(b"6"), complete("SELECT 1"), CLOSED)
        self.sync(parse("", "SELECT i FROM events ORDER BY i") + bind("", "") + execute(""),
                  PARSED, BOUND, row(b"1"), row(b"1"), row(b"2"), row(b"2"),
                  row(b"3"), row(b"3"), complete("SELECT 6"))

    def test_independent_names_and_close(self):
        self.flush(parse("q", SERIES) + bind("q", "q") + execute("q", 1)
                   + close(b"S", "q") + close(b"S", "q"),
                   PARSED, BOUND, row(b"1"), SUSPENDED, CLOSED, CLOSED)
        self.flush(parse("q", "SELECT 9") + execute("q") + close(b"P", "q") + close(b"P", "q"),
                   PARSED, row(b"2"), row(b"3"), complete("SELECT 2"), CLOSED, CLOSED)
        self.sync(bind("q", "q") + execute("q"), BOUND, row(b"9"), complete("SELECT 1"))
        self.sync(close(b"S", "q") + describe(b"S", "q"), CLOSED, (b"E", b"26000"))

    def test_duplicate_completed_portal(self):
        self.sync(parse("q", "SELECT 7") + bind("p", "q") + execute("p")
                  + bind("p", "q") + close(b"S", "q"),
                  PARSED, BOUND, row(b"7"), complete("SELECT 1"), (b"E", b"42P03"))
        self.sync(bind("p", "q") + close(b"P", "p") + execute("p"),
                  BOUND, CLOSED, (b"E", b"34000"))

    def cancel_blocked_select(self, holder, request):
        pid, _ = unpack("!II", self.backend_key)
        with holder.transaction():
            holder.execute("LOCK TABLE items IN ACCESS EXCLUSIVE MODE")
            self.sock.sendall(request)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                blockers = holder.execute("SELECT pg_blocking_pids(%s)", (pid,)).fetchone()[0]
                if blockers == [holder.info.backend_pid]:
                    break
                time.sleep(0.005)
            else:
                self.fail("replacement SELECT did not wait for ACCESS EXCLUSIVE")
            with socket(AF_UNIX) as cancel:
                cancel.settimeout(5)
                cancel.connect(self.sock.getpeername())
                cancel.sendall(message(b"", pack("!I", 80877102) + self.backend_key))
                self.assertEqual(cancel.recv(1), b"")
            self.assertEqual(self.receive(), (b"E", b"57014"))
            self.assertEqual(self.receive(), (b"Z", b"I"))

    def test_unnamed_replacement(self):
        self.flush(parse("", SERIES) + bind("", "") + bind("p", "") + execute("", 1)
                   + parse("", "SELECT 8") + execute("", 1),
                   PARSED, BOUND, BOUND, row(b"1"), SUSPENDED, PARSED, row(b"2"), SUSPENDED)
        self.flush(bind("", "") + execute("") + execute("p", 1),
                   BOUND, row(b"8"), complete("SELECT 1"), row(b"1"), SUSPENDED)
        self.sync(close(b"S", "") + execute("p"),
                  CLOSED, row(b"2"), row(b"3"), complete("SELECT 2"))
        self.sync(bind("", ""), (b"E", b"26000"))

        # A replacement retires the old DELETE even if cancelled during analysis.
        sql = "SELECT * FROM items"
        with psycopg.connect(host=os.environ["ZDB_REFERENCE_SOCKET"], autocommit=True) as holder:
            holder.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text NOT NULL)")
            holder.execute("INSERT INTO items VALUES (1,'base'), (2,'keep')")
            for request in (parse("", sql) + message(b"S"), message(b"Q", string(sql))):
                with self.subTest(request=request):
                    self.sync(parse("", "DELETE FROM items"), PARSED)
                    self.cancel_blocked_select(holder, request)
                    self.sync(bind("", "") + execute(""), (b"E", b"26000"))
                    self.assertEqual(holder.execute("SELECT * FROM items ORDER BY id").fetchall(),
                                     [(1, "base"), (2, "keep")])
            holder.execute("DROP TABLE items")

    def test_simple_query_replaces_unnamed_objects(self):
        for request, code in [(execute(""), b"34000"), (bind("", ""), b"26000")]:
            with self.subTest(request=request):
                self.command("BEGIN", "BEGIN", b"T")
                self.sync(parse("", SERIES) + parse("q", "SELECT 8") + bind("", "")
                          + bind("p", "") + execute("p", 1),
                          PARSED, PARSED, BOUND, BOUND, row(b"1"), SUSPENDED, status=b"T")
                self.command("SAVEPOINT s", "SAVEPOINT", b"T")
                self.sync(execute("p") + bind("second", "q") + execute("second") + request,
                          row(b"2"), row(b"3"), complete("SELECT 2"), BOUND,
                          row(b"8"), complete("SELECT 1"), (b"E", code), status=b"E")
                self.command("ROLLBACK", "ROLLBACK")
                self.sync(close(b"S", "q"), CLOSED)

    def test_read_only_portal_replacement(self):
        # Historical Blood sessions use a pinned cut. Match their read-only
        # command boundary on a regular table (temporary tables allow writes).
        self.command("CREATE TABLE pinned_rows(k bigint)", "CREATE TABLE")
        self.command("INSERT INTO pinned_rows VALUES(7)", "INSERT 0 1")
        select = parse("", "SELECT * FROM pinned_rows")
        refused = b"E", b"25P02"
        for sql, code, descriptor in [
            ("INSERT INTO pinned_rows VALUES(9223372036854775808)", b"22003", refused),
            ("INSERT INTO pinned_rows VALUES(8)", b"25006", NO_DATA),
            ("SELECT * FROM pinned_rows FOR UPDATE", b"25006", NO_DATA),
        ]:
            with self.subTest(sql=sql):
                self.command("BEGIN READ ONLY", "BEGIN", b"T")
                self.sync(select + bind("", ""), PARSED, BOUND, status=b"T")
                self.exchange(message(b"Q", string(sql)), (b"E", code), (b"Z", b"E"))
                self.sync(describe(b"P", ""), descriptor, status=b"E")
                self.sync(execute(""), refused, status=b"E")
                self.command("ROLLBACK", "ROLLBACK")
        fields = description(column("k", 20, 8, table=self.relation_oid("pinned_rows"), number=1))
        for sql, statement, code, retry in [
            ("INSERT INTO pinned_rows VALUES(9223372036854775808)", NO_DATA, b"22003", (b"I", b"")),
            ("SELECT * FROM pinned_rows FOR UPDATE", fields, b"25006", refused),
            ("SELECT * FROM pinned_rows WHERE xmin=1 FOR SHARE", fields, b"25006", refused),
        ]:
            with self.subTest(bind=sql):
                self.command("BEGIN READ ONLY", "BEGIN", b"T")
                self.sync(parse("", sql) + describe(b"S", "") + bind("", ""),
                          PARSED, parameters(), statement, (b"E", code), status=b"E")
                self.sync(describe(b"P", ""), NO_DATA, status=b"E")
                self.sync(execute(""), retry, status=b"E")
                self.command("ROLLBACK", "ROLLBACK")
        self.sync(select + bind("", "") + execute(""), PARSED, BOUND, row(b"7"), complete("SELECT 1"))
        self.command("BEGIN READ ONLY", "BEGIN", b"T")
        self.sync(select + bind("", ""), PARSED, BOUND, status=b"T")
        self.sync(parse("lock", "SELECT * FROM pinned_rows FOR UPDATE") + bind("p", "lock"),
                  PARSED, (b"E", b"25006"), status=b"E")
        self.sync(describe(b"P", "p"), NO_DATA, status=b"E")
        self.sync(execute("p"), refused, status=b"E")
        self.sync(describe(b"P", ""), refused, status=b"E")
        self.command("ROLLBACK", "ROLLBACK")
        self.sync(select + bind("", "") + execute(""), PARSED, BOUND, row(b"7"), complete("SELECT 1"))
        self.command("DROP TABLE pinned_rows", "DROP TABLE")

    def test_implicit_sync_expires_both_portals_only(self):
        self.sync(parse("q", SERIES) + parse("", SERIES), PARSED, PARSED)
        for portal, statement in [("p", "q"), ("", "")]:
            with self.subTest(portal=portal):
                self.sync(bind(portal, statement) + execute(portal, 1),
                          BOUND, row(b"1"), SUSPENDED)
                self.sync(describe(b"P", portal), (b"E", b"34000"))

    def test_explicit_sync_and_transaction_end(self):
        for end in ("COMMIT", "ROLLBACK"):
            for name in ("p", ""):
                with self.subTest(end=end, portal=name):
                    self.command("BEGIN", "BEGIN", b"T")
                    statement = "q" if name else ""
                    self.sync(parse(statement, SERIES) + bind(name, statement) + execute(name, 1),
                              PARSED, BOUND, row(b"1"), SUSPENDED, status=b"T")
                    self.sync(execute(name, 1), row(b"2"), SUSPENDED, status=b"T")
                    # Use a separate extended portal so Simple Query cannot erase "".
                    self.sync(parse("end", end) + bind("control", "end") + execute("control"),
                              PARSED, BOUND, complete(end))
                    self.sync(execute(name), (b"E", b"34000"))
                    self.sync(bind("new", statement) + execute("new", 1)
                              + close(b"S", statement) + close(b"S", "end"),
                              BOUND, row(b"1"), SUSPENDED, CLOSED, CLOSED)

    def test_savepoint_scope_and_position(self):
        self.command("BEGIN", "BEGIN", b"T")
        self.sync(parse("q", SERIES) + bind("outer", "q"), PARSED, BOUND, status=b"T")
        self.command("SAVEPOINT s", "SAVEPOINT", b"T")
        self.sync(bind("inner", "q") + execute("outer", 1) + execute("inner", 1),
                  BOUND, row(b"1"), SUSPENDED, row(b"1"), SUSPENDED, status=b"T")
        self.command("ROLLBACK TO s", "ROLLBACK", b"T")
        self.sync(execute("outer", 1) + execute("inner"),
                  row(b"2"), SUSPENDED, (b"E", b"34000"), status=b"E")
        self.sync(b"", status=b"E")
        self.command("ROLLBACK TO s", "ROLLBACK", b"T")
        self.sync(bind("inner", "q") + execute("inner", 1),
                  BOUND, row(b"1"), SUSPENDED, status=b"T")
        self.command("RELEASE s", "RELEASE", b"T")
        self.sync(execute("inner") + execute("outer"), row(b"2"), row(b"3"),
                  complete("SELECT 2"), row(b"3"), complete("SELECT 1"), status=b"T")
        self.command("COMMIT", "COMMIT")


if __name__ == "__main__":
    unittest.main()
