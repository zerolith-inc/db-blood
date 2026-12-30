"""Compare SQL savepoints and subtransaction portal lifetimes on PostgreSQL and Blood."""
import os
import select as multiplex
import socket
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

import psycopg
from psycopg import pq

from harness import extended, local, wire
from harness.extended import FIELDS, check
from harness.sql import local_dsn, query
from harness.wire import (ACTIVE, BOUND, CLOSED, FAILED, IDLE, NO_DATA, PARSED, SUSPENDED,
                          bind, column, complete as done, describe, execute as fetch, message, parse, row)

SYNC = message(b"S")
ACK = PARSED, BOUND, NO_DATA


def savepoint_frames(session):
    def run(sql):
        return parse("", sql) + bind("", "") + wire.describe(b"P", "") + fetch("")

    status = wire.status
    outside, missing, blocked = ((b"E", [code]) for code in (b"C25P01", b"C3B001", b"C25P02"))

    def simple(sql, *expected):
        session.exchange(wire.query(sql), *expected)

    for sql in ["SAVEPOINT s", "RELEASE s", "ROLLBACK TO s"]:
        simple(sql, outside, IDLE)
        session.sync(run(sql), *ACK, outside)
    warning = (b"N", [b"SWARNING", b"VWARNING", b"C25P01", b"MSET LOCAL can only be used in transaction blocks"])
    simple("SET LOCAL application_name='alone'", warning, done("SET"), IDLE)
    session.sync(run("SET LOCAL application_name='alone'"), *ACK, warning, done("SET"))
    simple("INSERT INTO cycles VALUES(8); SAVEPOINT s", done("INSERT 0 1"), outside, IDLE)
    simple("BEGIN; SET application_name='root'; SAVEPOINT S; SET LOCAL application_name='middle'",
           done("BEGIN"), done("SET"), done("SAVEPOINT"), done("SET"), status("middle"), ACTIVE)
    session.sync(run("SAVEPOINT s"), *ACK, done("SAVEPOINT"), status=b"T")
    session.sync(run("SET application_name='leaf'"), *ACK, done("SET"), status("leaf"), status=b"T")
    duplicate = (b"E", [b"C23505", b"ncycles_pkey", b"spublic", b"tcycles"])
    session.sync(run("INSERT INTO cycles VALUES(1)") + run("ROLLBACK TO s"),
                 *ACK, duplicate, status("middle"), status=b"E")
    for sql in ["SAVEPOINT x", "RELEASE s"]:
        session.sync(run(sql), blocked, status=b"E")
    session.sync(run('ROLLBACK TO "S"'), *ACK, missing, status=b"E")
    session.sync(run("ROLLBACK WORK TO SAVEPOINT s"), *ACK, done("ROLLBACK"), status=b"T")
    simple("SET application_name=DEFAULT; ROLLBACK TO s", done("SET"), done("ROLLBACK"), ACTIVE)
    session.sync(run("RELEASE SAVEPOINT s"), *ACK, done("RELEASE"), status=b"T")
    simple("ROLLBACK TO s", done("ROLLBACK"), status("root"), ACTIVE)
    session.sync(run("SET LOCAL application_name='last'"), *ACK, done("SET"), status("last"), status=b"T")
    simple("RELEASE s; COMMIT", done("RELEASE"), done("COMMIT"), status("root"), IDLE)
    simple("BEGIN; SAVEPOINT a; SAVEPOINT b; RELEASE a; ROLLBACK TO b",
           done("BEGIN"), done("SAVEPOINT"), done("SAVEPOINT"), done("RELEASE"), missing, FAILED)
    simple("ROLLBACK", done("ROLLBACK"), IDLE)
    simple("BEGIN; SAVEPOINT a; SET application_name='changed'; SAVEPOINT b; ROLLBACK TO a; RELEASE b",
           done("BEGIN"), done("SAVEPOINT"), done("SET"), done("SAVEPOINT"), done("ROLLBACK"), missing, FAILED)
    simple("ROLLBACK TO a; COMMIT", done("ROLLBACK"), done("COMMIT"), IDLE)
    simple("BEGIN; RELEASE s", done("BEGIN"), missing, FAILED)
    simple("COMMIT", done("ROLLBACK"), IDLE)

    # Parse and Bind alone cannot push a boundary. The unnamed execution
    # portal is promoted on RELEASE and discarded by ROLLBACK TO itself.
    describe = wire.describe(b"P", "")
    simple("BEGIN", done("BEGIN"), ACTIVE)
    session.sync(wire.parse("", "SAVEPOINT pending") + wire.bind("", "") + describe, *ACK, status=b"T")
    session.sync(run("ROLLBACK TO pending"), *ACK, missing, status=b"E")
    simple("ROLLBACK", done("ROLLBACK"), IDLE)
    simple("BEGIN; SAVEPOINT p", done("BEGIN"), done("SAVEPOINT"), ACTIVE)
    for sql, tag in [("SAVEPOINT c", "SAVEPOINT"), ("RELEASE c", "RELEASE")]:
        session.sync(run(sql), *ACK, done(tag), status=b"T")
        session.sync(describe, NO_DATA, status=b"T")
    for _ in range(2):
        session.sync(run("ROLLBACK TO p"), *ACK, done("ROLLBACK"), status=b"T")
        session.sync(describe, (b"E", [b"C34000"]), status=b"E")
    simple("ROLLBACK", done("ROLLBACK"), IDLE)


def savepoint_sessions(dsn, observer, reference):
    def tags(*names):
        return [dict(tag=name) for name in names]

    select = "SELECT * FROM sp ORDER BY k"
    initial = dict(tag="SELECT 2", fields=FIELDS, rows=[["1", "a"], ["2", "b"]])
    query(observer, "CREATE TABLE sp(k bigint PRIMARY KEY,v text); INSERT INTO sp VALUES(1,'a'),(2,'b')",
          tags("CREATE TABLE", "INSERT 0 2"))
    with closing(psycopg.connect(dsn, autocommit=True)) as owner:
        query(owner, 'BEGIN; UPDATE sp SET v=\'keep\' WHERE k=1; SAVEPOINT "S"; '
              'ALTER TABLE sp ADD COLUMN draft text; CREATE INDEX draft_ix ON sp(v); '
              'SAVEPOINT s; DELETE FROM sp WHERE k=2; RELEASE s; INSERT INTO sp VALUES(1)',
              tags("BEGIN", "UPDATE 1", "SAVEPOINT", "ALTER TABLE", "CREATE INDEX",
                   "SAVEPOINT", "DELETE 1", "RELEASE") +
              [dict(error="23505", schema_name="public", table_name="sp", constraint_name="sp_pkey")], "INERROR")
        # The inner failure has already released the discarded row and DDL locks.
        query(observer, "BEGIN; UPDATE sp SET v='free' WHERE k=2; ROLLBACK",
              tags("BEGIN", "UPDATE 1", "ROLLBACK"))
        query(owner, 'ROLLBACK TO "S"; CREATE INDEX draft_ix ON sp(v); ROLLBACK TO "S"',
              tags("ROLLBACK", "CREATE INDEX", "ROLLBACK"), "INTRANS")
        kept = dict(initial, rows=[["1", "keep"], ["2", "b"]])
        query(owner, select, [kept], "INTRANS")
        query(observer, select, [initial])
        query(owner, "SAVEPOINT child; UPDATE sp SET v='drop' WHERE k=2; RELEASE child",
              tags("SAVEPOINT", "UPDATE 1", "RELEASE"), "INTRANS")
        query(observer, select, [initial])
        # RELEASE holds the write lock. A fresh writer after outer rollback
        # can update row 2. A waiter on the top XID may wait until commit.
        with closing(psycopg.connect(dsn, autocommit=True)) as waiter:
            with socket.socket(fileno=os.dup(waiter.pgconn.socket)) as sock, sock.makefile("rb", buffering=0) as reader:
                sock.settimeout(5)
                sql = "BEGIN; UPDATE sp SET v='waiter' WHERE k=2; ROLLBACK"
                sock.sendall(wire.query(sql))
                prefix = [done("BEGIN")]
                if reference:
                    local.reference_wait(owner, time.monotonic() + 5)
                else:
                    check(sql, wire.receive(reader), prefix.pop())
                    check("RELEASE lock", multiplex.select([sock], [], [], 0.05)[0], [])
                query(owner, 'ROLLBACK TO "S"', tags("ROLLBACK"), "INTRANS")
                query(observer, "BEGIN; UPDATE sp SET v='fresh' WHERE k=2; ROLLBACK",
                      tags("BEGIN", "UPDATE 1", "ROLLBACK"))
                if reference:
                    local.reference_wait(owner, time.monotonic() + 5)
                else:
                    check("top transaction wait", multiplex.select([sock], [], [], 0.05)[0], [])
                query(owner, "COMMIT", tags("COMMIT"))
                for frame in [*prefix, done("UPDATE 1"), done("ROLLBACK"), IDLE]:
                    check(sql, wire.receive(reader), frame)
        query(observer, select, [kept])
        query(owner, "BEGIN; UPDATE sp SET v='lost' WHERE k=1; SAVEPOINT a; DELETE FROM sp WHERE k=2",
              tags("BEGIN", "UPDATE 1", "SAVEPOINT", "DELETE 1"), "INTRANS")
    query(observer, "BEGIN; UPDATE sp SET v='probe'; ROLLBACK",
          tags("BEGIN", "UPDATE 2", "ROLLBACK"))
    query(observer, select, [kept])


def failed_output(session, observer):
    select = "SELECT * FROM cycles ORDER BY k"
    alter = "ALTER TABLE cycles ADD x text"
    initial = [["1", None], ["2", None]]
    oid = extended.readback(observer, initial)

    query = wire.query

    def start(sql, formats):
        session.command("BEGIN", "BEGIN", status=b"T")
        session.sync(parse("", sql) + bind("p", "", outputs=formats), PARSED, BOUND, status=b"T")
        session.command("SAVEPOINT s", "SAVEPOINT", status=b"T")

    # Draining a scan retains its relation even after savepoint recovery.
    start(select, [])
    session.sync(fetch("p"), row(b"1", None), row(b"2", None), done("SELECT 2"), status=b"T")
    session.command("ROLLBACK TO s", "ROLLBACK", status=b"T")
    session.sync(fetch("p"), done("SELECT 0"), status=b"T")
    session.exchange(query(alter), (b"E", [b"C55006"]), FAILED)
    session.command("ROLLBACK", "ROLLBACK")

    key = column("k", 20, 8, fmt=2, table=oid, number=1)
    value = column("v", 25, -1, fmt=2, table=oid, number=2)
    for sql, columns in [
        (select, [key, value]),
        ("SELECT 'cycles'::regclass::oid AS t", [column("t", 26, fmt=2)]),
        ("INSERT INTO cycles VALUES(3) RETURNING k", [key]),
    ]:
        start(sql, [2])
        session.sync(fetch("p"), (b"E", [b"C22023"]), status=b"E")
        session.command("ROLLBACK TO s", "ROLLBACK", status=b"T")
        session.sync(describe(b"P", "p"), wire.description(*columns), status=b"T")
        session.command(alter, "ALTER TABLE", status=b"T")
        session.sync(fetch("p"), (b"E", [b"C55000"]), status=b"E")
        session.command("ROLLBACK TO s", "ROLLBACK", status=b"T")
        session.sync(wire.close(b"P", "p"), CLOSED, status=b"T")
        session.command("COMMIT", "COMMIT")
        extended.readback(observer, initial)


def named_scopes(session, observer):
    blocked, missing, unusable = ((b"E", [code]) for code in (b"C25P02", b"C34000", b"C55000"))
    duplicate = (b"E", [b"C23505", b"ncycles_pkey", b"spublic", b"tcycles"])
    select = "SELECT * FROM cycles ORDER BY k"
    first, second = row(b"1", None), row(b"2", None)

    query = wire.query

    def plan(name, sql):
        return parse("", sql) + bind(name, "")

    def visible(keys):
        extended.execute(observer, select, dict(tag=f"SELECT {len(keys)}", fields=FIELDS,
                                                   rows=[[str(k), None] for k in keys]))

    session.command("BEGIN", "BEGIN", status=b"T")
    session.sync(plan("read", select) + plan("pending", select) +
                 plan("write", "INSERT INTO cycles VALUES(3),(4) RETURNING k") +
                 plan("bad", "INSERT INTO cycles VALUES(1) RETURNING k") +
                 plan("recover", "ROLLBACK TO s"), *([PARSED, BOUND] * 5), status=b"T")
    session.command("SAVEPOINT s", "SAVEPOINT", status=b"T")
    session.sync(plan("child", "INSERT INTO cycles VALUES(5),(6) RETURNING k") + fetch("child", 1) +
                 fetch("read", 1) + fetch("write", 1), PARSED, BOUND, row(b"5"), SUSPENDED,
                 first, SUSPENDED, row(b"3"), SUSPENDED, status=b"T")
    visible([1, 2])
    session.sync(fetch("bad") + fetch("recover"), duplicate, status=b"E")
    for request in [describe(b"P", "child"), fetch("pending"), fetch("write")]:
        session.sync(request, blocked, status=b"E")
    session.sync(fetch("recover"), done("ROLLBACK"), status=b"T")
    session.sync(fetch("read") + fetch("write") + fetch("pending"),
                 second, done("SELECT 1"), row(b"4"), done("INSERT 0 1"), first, second, done("SELECT 2"), status=b"T")
    for portal, error in [("child", missing), ("bad", unusable)]:
        session.sync(fetch(portal), error, status=b"E")
        session.command("ROLLBACK TO s", "ROLLBACK", status=b"T")
    session.command("COMMIT", "COMMIT")
    visible([1, 2])

    # RELEASE promotes both unexecuted readers and partially drained writers.
    session.exchange(query("BEGIN; SAVEPOINT outer_s; SAVEPOINT inner_s"), done("BEGIN"), done("SAVEPOINT"),
                     done("SAVEPOINT"), ACTIVE)
    session.sync(plan("read", select) + plan("write", "INSERT INTO cycles VALUES(7),(8) RETURNING k") +
                 fetch("write", 1), PARSED, BOUND, PARSED, BOUND, row(b"7"), SUSPENDED, status=b"T")
    session.exchange(query("RELEASE outer_s; SAVEPOINT again; ROLLBACK TO again"),
                     done("RELEASE"), done("SAVEPOINT"), done("ROLLBACK"), ACTIVE)
    session.sync(fetch("read") + fetch("write"),
                 first, second, done("SELECT 2"), row(b"8"), done("INSERT 0 1"), status=b"T")
    visible([1, 2])
    session.command("COMMIT", "COMMIT")
    visible([1, 2, 7, 8])


def cancelled_portals(session, waiter, holder, reference):
    def plan(name, sql):
        return parse("", sql) + bind(name, "")

    query(holder, "CREATE TABLE busy(k bigint PRIMARY KEY, v text)", [{"tag": "CREATE TABLE"}])
    session.sync(parse("read_busy", "SELECT * FROM busy"), PARSED)
    for stage in ("release", "parse", "bind", "execute"):
        writing = stage in ("release", "execute")
        lock = "INSERT INTO busy VALUES(2)" if writing else "ALTER TABLE busy ADD extra text"
        query(holder, "BEGIN; " + lock, [{"tag": "BEGIN"}, {"tag": "INSERT 0 1" if writing else "ALTER TABLE"}], "INTRANS")
        session.command("BEGIN", "BEGIN", status=b"T")
        # Preserve an unnamed parent through named SAVEPOINT and ROLLBACK TO.
        # Cancelling Parse must not consume it via a default empty portal name.
        session.sync(plan("", "SELECT * FROM cycles WHERE k=1") + plan("recover", "ROLLBACK TO s") +
                     plan("save", "SAVEPOINT s"), *([PARSED, BOUND] * 3), status=b"T")
        if writing:
            session.sync(plan("p", "INSERT INTO busy VALUES(3),(2) RETURNING *"), PARSED, BOUND, status=b"T")
        session.sync(fetch("save"), done("SAVEPOINT"), status=b"T")
        request = {"release": fetch("p", 1), "execute": fetch("p"),
                   "parse": parse("locked", "SELECT * FROM busy"), "bind": bind("locked", "read_busy")}
        session.exchange(request[stage] + SYNC)
        if reference:
            local.reference_wait(holder, time.monotonic() + 5)
        else:
            check(stage, multiplex.select([session.sock], [], [], 0.1)[0], [])
        if stage != "release":
            waiter.cancel_safe(timeout=3)
            session.exchange(b"", (b"E", [b"C57014"]), FAILED)
        query(holder, "ROLLBACK", [{"tag": "ROLLBACK"}])
        if stage == "release":
            session.exchange(b"", row(b"3", None), SUSPENDED, ACTIVE)
        session.sync(fetch("recover"), done("ROLLBACK"), status=b"T")
        session.sync(fetch(""), row(b"1", None), done("SELECT 1"), status=b"T")
        if stage == "release":
            session.sync(fetch("p"), row(b"2", None), done("INSERT 0 1"), status=b"T")
        if stage == "execute":
            session.sync(fetch("p"), (b"E", [b"C55000"]), status=b"E")
        session.command("ROLLBACK", "ROLLBACK")
        query(holder, "SELECT * FROM busy", [dict(tag="SELECT 0", fields=FIELDS, rows=[])])


def scenario(dsn, reference):
    check("libpq", pq.version(), 180007)
    with closing(psycopg.connect(dsn, autocommit=True)) as other, closing(psycopg.connect(dsn, autocommit=True)) as owner:
        observer = other.pgconn
        if reference:
            check("PostgreSQL", observer.server_version, 180007)
        extended.execute(observer, "CREATE TABLE cycles(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
        extended.execute(observer, "INSERT INTO cycles VALUES(1),(2)", {"tag": "INSERT 0 2"})
        session = wire.WireSession(socket.socket(fileno=os.dup(owner.pgconn.socket)), handshake=False)
        try:
            session.sock.settimeout(5)
            savepoint_frames(session)
            failed_output(session, observer)
            named_scopes(session, observer)
            cancelled_portals(session, owner, other, reference)
        finally:
            session.close(terminate=False)
        savepoint_sessions(dsn, other, reference)
    print(("PostgreSQL 18.7" if reference else "Blood") + ": savepoint recovery, portals, settings and locks matched.")


if __name__ == "__main__":
    dsn = local_dsn
    if len(sys.argv) == 1:
        scenario(dsn(os.environ["ZDB_REFERENCE_SOCKET"], 5432, dbname="savepoint_cycles"), True)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local.configure(root)
            data = root / "data"
            data.mkdir(mode=0o700)
            port = local.free_port()
            with local.running(sys.argv[1], data, port):
                scenario(dsn(local.HOST, port), False)
