"""Compare SQL savepoints and subtransaction portal lifetimes on PostgreSQL and Blood."""
from contextlib import closing
import os
from pathlib import Path
import runpy
import select as multiplex
import socket
import sys
import tempfile
import time

import psycopg
from psycopg import pq

extended = runpy.run_path(str(Path(__file__).with_name("extended_process.py")))
local, frames, wire, check, FIELDS = (extended[k] for k in ("local", "frames", "wire", "check", "FIELDS"))


def savepoint_frames(exchange, run):
    done, status = wire["complete"], local["startup"]["status"]
    idle, active, failed = (b"Z", b"I"), (b"Z", b"T"), (b"Z", b"E")
    sync = wire["message"](b"S")
    ack = wire["PARSED"], wire["BOUND"], wire["NO_DATA"]
    outside, missing, blocked = ((b"E", [code]) for code in (b"C25P01", b"C3B001", b"C25P02"))

    def simple(sql, *expected):
        exchange(wire["message"](b"Q", wire["string"](sql)), *expected)

    for sql in ["SAVEPOINT s", "RELEASE s", "ROLLBACK TO s"]:
        simple(sql, outside, idle)
        exchange(run(sql) + sync, *ack, outside, idle)
    warning = (b"N", [b"SWARNING", b"VWARNING", b"C25P01", b"MSET LOCAL can only be used in transaction blocks"])
    simple("SET LOCAL application_name='alone'", warning, done("SET"), idle)
    exchange(run("SET LOCAL application_name='alone'") + sync, *ack, warning, done("SET"), idle)
    simple("INSERT INTO cycles VALUES(8); SAVEPOINT s", done("INSERT 0 1"), outside, idle)
    simple("BEGIN; SET application_name='root'; SAVEPOINT S; SET LOCAL application_name='middle'",
           done("BEGIN"), done("SET"), done("SAVEPOINT"), done("SET"), status("middle"), active)
    exchange(run("SAVEPOINT s") + sync, *ack, done("SAVEPOINT"), active)
    exchange(run("SET application_name='leaf'") + sync, *ack, done("SET"), status("leaf"), active)
    duplicate = (b"E", [b"C23505", b"ncycles_pkey", b"spublic", b"tcycles"])
    exchange(run("INSERT INTO cycles VALUES(1)") + run("ROLLBACK TO s") + sync,
             *ack, duplicate, status("middle"), failed)
    for sql in ["SAVEPOINT x", "RELEASE s"]:
        exchange(run(sql) + sync, blocked, failed)
    exchange(run('ROLLBACK TO "S"') + sync, *ack, missing, failed)
    exchange(run("ROLLBACK WORK TO SAVEPOINT s") + sync, *ack, done("ROLLBACK"), active)
    simple("SET application_name=DEFAULT; ROLLBACK TO s", done("SET"), done("ROLLBACK"), active)
    exchange(run("RELEASE SAVEPOINT s") + sync, *ack, done("RELEASE"), active)
    simple("ROLLBACK TO s", done("ROLLBACK"), status("root"), active)
    exchange(run("SET LOCAL application_name='last'") + sync, *ack, done("SET"), status("last"), active)
    simple("RELEASE s; COMMIT", done("RELEASE"), done("COMMIT"), status("root"), idle)
    simple("BEGIN; SAVEPOINT a; SAVEPOINT b; RELEASE a; ROLLBACK TO b",
           done("BEGIN"), done("SAVEPOINT"), done("SAVEPOINT"), done("RELEASE"), missing, failed)
    simple("ROLLBACK", done("ROLLBACK"), idle)
    simple("BEGIN; SAVEPOINT a; SET application_name='changed'; SAVEPOINT b; ROLLBACK TO a; RELEASE b",
           done("BEGIN"), done("SAVEPOINT"), done("SET"), done("SAVEPOINT"), done("ROLLBACK"), missing, failed)
    simple("ROLLBACK TO a; COMMIT", done("ROLLBACK"), done("COMMIT"), idle)
    simple("BEGIN; RELEASE s", done("BEGIN"), missing, failed)
    simple("COMMIT", done("ROLLBACK"), idle)

    # Parse and Bind alone cannot push a boundary. The unnamed execution
    # portal is promoted on RELEASE and discarded by ROLLBACK TO itself.
    describe = wire["describe"](b"P", "")
    simple("BEGIN", done("BEGIN"), active)
    exchange(wire["parse"]("", "SAVEPOINT pending") + wire["bind"]("", "") + describe + sync, *ack, active)
    exchange(run("ROLLBACK TO pending") + sync, *ack, missing, failed)
    simple("ROLLBACK", done("ROLLBACK"), idle)
    simple("BEGIN; SAVEPOINT p", done("BEGIN"), done("SAVEPOINT"), active)
    for sql, tag in [("SAVEPOINT c", "SAVEPOINT"), ("RELEASE c", "RELEASE")]:
        exchange(run(sql) + sync, *ack, done(tag), active)
        exchange(describe + sync, wire["NO_DATA"], active)
    for _ in range(2):
        exchange(run("ROLLBACK TO p") + sync, *ack, done("ROLLBACK"), active)
        exchange(describe + sync, (b"E", [b"C34000"]), failed)
    simple("ROLLBACK", done("ROLLBACK"), idle)


def savepoint_sessions(dsn, observer, reference):
    query = local["query"]

    def command(tag):
        return {"tag": tag}

    select = "SELECT * FROM sp ORDER BY k"
    initial = dict(tag="SELECT 2", fields=FIELDS, rows=[["1", "a"], ["2", "b"]])
    query(observer, "CREATE TABLE sp(k bigint PRIMARY KEY,v text); INSERT INTO sp VALUES(1,'a'),(2,'b')",
          [command("CREATE TABLE"), command("INSERT 0 2")])
    with closing(psycopg.connect(dsn, autocommit=True)) as owner:
        query(owner, 'BEGIN; UPDATE sp SET v=\'keep\' WHERE k=1; SAVEPOINT "S"; '
              'ALTER TABLE sp ADD COLUMN draft text; CREATE INDEX draft_ix ON sp(v); '
              'SAVEPOINT s; DELETE FROM sp WHERE k=2; RELEASE s; INSERT INTO sp VALUES(1)',
              [command(tag) for tag in ["BEGIN", "UPDATE 1", "SAVEPOINT", "ALTER TABLE", "CREATE INDEX",
                                         "SAVEPOINT", "DELETE 1", "RELEASE"]] +
              [dict(error="23505", schema_name="public", table_name="sp", constraint_name="sp_pkey")], "INERROR")
        # The inner failure has already released the discarded row and DDL locks.
        query(observer, "BEGIN; UPDATE sp SET v='free' WHERE k=2; ROLLBACK",
              [command("BEGIN"), command("UPDATE 1"), command("ROLLBACK")])
        query(owner, 'ROLLBACK TO "S"; CREATE INDEX draft_ix ON sp(v); ROLLBACK TO "S"',
              [command("ROLLBACK"), command("CREATE INDEX"), command("ROLLBACK")], "INTRANS")
        kept = dict(initial, rows=[["1", "keep"], ["2", "b"]])
        query(owner, select, [kept], "INTRANS")
        query(observer, select, [initial])
        query(owner, "SAVEPOINT child; UPDATE sp SET v='drop' WHERE k=2; RELEASE child",
              [command("SAVEPOINT"), command("UPDATE 1"), command("RELEASE")], "INTRANS")
        query(observer, select, [initial])
        # RELEASE holds the write lock. A fresh writer after outer rollback
        # can update row 2. A waiter on the top XID may wait until commit.
        with closing(psycopg.connect(dsn, autocommit=True)) as waiter:
            with socket.socket(fileno=os.dup(waiter.pgconn.socket)) as sock, sock.makefile("rb", buffering=0) as reader:
                sock.settimeout(5)
                sql = "BEGIN; UPDATE sp SET v='waiter' WHERE k=2; ROLLBACK"
                sock.sendall(wire["message"](b"Q", wire["string"](sql)))
                prefix = [wire["complete"]("BEGIN")]
                if reference:
                    local["reference_wait"](owner, time.monotonic() + 5)
                else:
                    check(sql, frames["receive"](reader), prefix.pop())
                    check("RELEASE lock", multiplex.select([sock], [], [], 0.05)[0], [])
                query(owner, 'ROLLBACK TO "S"', [command("ROLLBACK")], "INTRANS")
                query(observer, "BEGIN; UPDATE sp SET v='fresh' WHERE k=2; ROLLBACK",
                      [command("BEGIN"), command("UPDATE 1"), command("ROLLBACK")])
                if reference:
                    local["reference_wait"](owner, time.monotonic() + 5)
                else:
                    check("top transaction wait", multiplex.select([sock], [], [], 0.05)[0], [])
                query(owner, "COMMIT", [command("COMMIT")])
                for frame in [*prefix, wire["complete"]("UPDATE 1"), wire["complete"]("ROLLBACK"), (b"Z", b"I")]:
                    check(sql, frames["receive"](reader), frame)
        query(observer, select, [kept])
        query(owner, "BEGIN; UPDATE sp SET v='lost' WHERE k=1; SAVEPOINT a; DELETE FROM sp WHERE k=2",
              [command("BEGIN"), command("UPDATE 1"), command("SAVEPOINT"), command("DELETE 1")], "INTRANS")
    query(observer, "BEGIN; UPDATE sp SET v='probe'; ROLLBACK",
          [command("BEGIN"), command("UPDATE 2"), command("ROLLBACK")])
    query(observer, select, [kept])


def failed_output(exchange, observer):
    parse, bind, fetch, describe = (wire[k] for k in ("parse", "bind", "execute", "describe"))
    done, column, row, send = (wire[k] for k in ("complete", "column", "row", "message"))
    sync, idle, active, failed = send(b"S"), (b"Z", b"I"), (b"Z", b"T"), (b"Z", b"E")
    select = "SELECT * FROM cycles ORDER BY k"
    alter = "ALTER TABLE cycles ADD x text"
    initial = [["1", None], ["2", None]]
    oid = extended["readback"](observer, initial)

    def query(sql):
        return send(b"Q", wire["string"](sql))

    def start(sql, formats):
        exchange(query("BEGIN"), done("BEGIN"), active)
        exchange(parse("", sql) + bind("p", "", outputs=formats) + sync, wire["PARSED"], wire["BOUND"], active)
        exchange(query("SAVEPOINT s"), done("SAVEPOINT"), active)

    # Draining a scan retains its relation even after savepoint recovery.
    start(select, [])
    exchange(fetch("p") + sync, row(b"1", None), row(b"2", None), done("SELECT 2"), active)
    exchange(query("ROLLBACK TO s"), done("ROLLBACK"), active)
    exchange(fetch("p") + sync, done("SELECT 0"), active)
    exchange(query(alter), (b"E", [b"C55006"]), failed)
    exchange(query("ROLLBACK"), done("ROLLBACK"), idle)

    key = column("k", 20, 8, fmt=2, table=oid, number=1)
    value = column("v", 25, -1, fmt=2, table=oid, number=2)
    for sql, columns in [
        (select, [key, value]),
        ("SELECT 'cycles'::regclass::oid AS t", [column("t", 26, fmt=2)]),
        ("INSERT INTO cycles VALUES(3) RETURNING k", [key]),
    ]:
        start(sql, [2])
        exchange(fetch("p") + sync, (b"E", [b"C22023"]), failed)
        exchange(query("ROLLBACK TO s"), done("ROLLBACK"), active)
        exchange(describe(b"P", "p") + sync, wire["description"](*columns), active)
        exchange(query(alter), done("ALTER TABLE"), active)
        exchange(fetch("p") + sync, (b"E", [b"C55000"]), failed)
        exchange(query("ROLLBACK TO s"), done("ROLLBACK"), active)
        exchange(wire["close"](b"P", "p") + sync, wire["CLOSED"], active)
        exchange(query("COMMIT"), done("COMMIT"), idle)
        extended["readback"](observer, initial)


def named_scopes(exchange, observer):
    parse, bind, fetch, describe = (wire[k] for k in ("parse", "bind", "execute", "describe"))
    parsed, bound, suspended = (wire[k] for k in ("PARSED", "BOUND", "SUSPENDED"))
    row, done, send = wire["row"], wire["complete"], wire["message"]
    sync, idle, active, failed = send(b"S"), (b"Z", b"I"), (b"Z", b"T"), (b"Z", b"E")
    blocked, missing, unusable = ((b"E", [code]) for code in (b"C25P02", b"C34000", b"C55000"))
    duplicate = (b"E", [b"C23505", b"ncycles_pkey", b"spublic", b"tcycles"])
    select = "SELECT * FROM cycles ORDER BY k"
    first, second = row(b"1", None), row(b"2", None)

    def query(sql):
        return send(b"Q", wire["string"](sql))

    def plan(name, sql):
        return parse("", sql) + bind(name, "")

    def visible(keys):
        extended["execute"](observer, select, dict(tag=f"SELECT {len(keys)}", fields=FIELDS,
                                                   rows=[[str(k), None] for k in keys]))

    exchange(query("BEGIN"), done("BEGIN"), active)
    exchange(plan("read", select) + plan("pending", select) +
             plan("write", "INSERT INTO cycles VALUES(3),(4) RETURNING k") +
             plan("bad", "INSERT INTO cycles VALUES(1) RETURNING k") +
             plan("recover", "ROLLBACK TO s") + sync, *([parsed, bound] * 5), active)
    exchange(query("SAVEPOINT s"), done("SAVEPOINT"), active)
    exchange(plan("child", "INSERT INTO cycles VALUES(5),(6) RETURNING k") + fetch("child", 1) +
             fetch("read", 1) + fetch("write", 1) + sync, parsed, bound, row(b"5"), suspended,
             first, suspended, row(b"3"), suspended, active)
    visible([1, 2])
    exchange(fetch("bad") + fetch("recover") + sync, duplicate, failed)
    for request in [describe(b"P", "child"), fetch("pending"), fetch("write")]:
        exchange(request + sync, blocked, failed)
    exchange(fetch("recover") + sync, done("ROLLBACK"), active)
    exchange(fetch("read") + fetch("write") + fetch("pending") + sync,
             second, done("SELECT 1"), row(b"4"), done("INSERT 0 1"), first, second, done("SELECT 2"), active)
    for portal, error in [("child", missing), ("bad", unusable)]:
        exchange(fetch(portal) + sync, error, failed)
        exchange(query("ROLLBACK TO s"), done("ROLLBACK"), active)
    exchange(query("COMMIT"), done("COMMIT"), idle)
    visible([1, 2])

    # RELEASE promotes both unexecuted readers and partially drained writers.
    exchange(query("BEGIN; SAVEPOINT outer_s; SAVEPOINT inner_s"), done("BEGIN"), done("SAVEPOINT"),
             done("SAVEPOINT"), active)
    exchange(plan("read", select) + plan("write", "INSERT INTO cycles VALUES(7),(8) RETURNING k") +
             fetch("write", 1) + sync, parsed, bound, parsed, bound, row(b"7"), suspended, active)
    exchange(query("RELEASE outer_s; SAVEPOINT again; ROLLBACK TO again"),
             done("RELEASE"), done("SAVEPOINT"), done("ROLLBACK"), active)
    exchange(fetch("read") + fetch("write") + sync,
             first, second, done("SELECT 2"), row(b"8"), done("INSERT 0 1"), active)
    visible([1, 2])
    exchange(query("COMMIT"), done("COMMIT"), idle)
    visible([1, 2, 7, 8])


def cancelled_portals(exchange, waiter, sock, holder, reference):
    parse, bind, fetch = (wire[k] for k in ("parse", "bind", "execute"))
    row, done, send = wire["row"], wire["complete"], wire["message"]
    parsed, bound = wire["PARSED"], wire["BOUND"]
    sync, idle, active, failed = send(b"S"), (b"Z", b"I"), (b"Z", b"T"), (b"Z", b"E")
    query = local["query"]

    def simple(sql):
        return send(b"Q", wire["string"](sql))

    def plan(name, sql):
        return parse("", sql) + bind(name, "")

    query(holder, "CREATE TABLE busy(k bigint PRIMARY KEY, v text)", [{"tag": "CREATE TABLE"}])
    exchange(parse("read_busy", "SELECT * FROM busy") + sync, parsed, idle)
    for stage in ("release", "parse", "bind", "execute"):
        writing = stage in ("release", "execute")
        lock = "INSERT INTO busy VALUES(2)" if writing else "ALTER TABLE busy ADD extra text"
        query(holder, "BEGIN; " + lock, [{"tag": "BEGIN"}, {"tag": "INSERT 0 1" if writing else "ALTER TABLE"}], "INTRANS")
        exchange(simple("BEGIN"), done("BEGIN"), active)
        # Preserve an unnamed parent through named SAVEPOINT and ROLLBACK TO.
        # Cancelling Parse must not consume it via a default empty portal name.
        exchange(plan("", "SELECT * FROM cycles WHERE k=1") + plan("recover", "ROLLBACK TO s") +
                 plan("save", "SAVEPOINT s") + sync, *([parsed, bound] * 3), active)
        if writing:
            exchange(plan("p", "INSERT INTO busy VALUES(3),(2) RETURNING *") + sync, parsed, bound, active)
        exchange(fetch("save") + sync, done("SAVEPOINT"), active)
        request = {"release": fetch("p", 1), "execute": fetch("p"),
                   "parse": parse("locked", "SELECT * FROM busy"), "bind": bind("locked", "read_busy")}
        exchange(request[stage] + sync)
        if reference:
            local["reference_wait"](holder, time.monotonic() + 5)
        else:
            check(stage, multiplex.select([sock], [], [], 0.1)[0], [])
        if stage != "release":
            waiter.cancel_safe(timeout=3)
            exchange(b"", (b"E", [b"C57014"]), failed)
        query(holder, "ROLLBACK", [{"tag": "ROLLBACK"}])
        if stage == "release":
            exchange(b"", row(b"3", None), wire["SUSPENDED"], active)
        exchange(fetch("recover") + sync, done("ROLLBACK"), active)
        exchange(fetch("") + sync, row(b"1", None), done("SELECT 1"), active)
        if stage == "release":
            exchange(fetch("p") + sync, row(b"2", None), done("INSERT 0 1"), active)
        if stage == "execute":
            exchange(fetch("p") + sync, (b"E", [b"C55000"]), failed)
        exchange(simple("ROLLBACK"), done("ROLLBACK"), idle)
        query(holder, "SELECT * FROM busy", [dict(tag="SELECT 0", fields=FIELDS, rows=[])])


def scenario(dsn, reference):
    check("libpq", pq.version(), 180007)
    with closing(psycopg.connect(dsn, autocommit=True)) as other, closing(psycopg.connect(dsn, autocommit=True)) as owner:
        observer = other.pgconn
        if reference:
            check("PostgreSQL", observer.server_version, 180007)
        extended["execute"](observer, "CREATE TABLE cycles(k bigint PRIMARY KEY, v text)", {"tag": "CREATE TABLE"})
        extended["execute"](observer, "INSERT INTO cycles VALUES(1),(2)", {"tag": "INSERT 0 2"})
        with socket.socket(fileno=os.dup(owner.pgconn.socket)) as sock, sock.makefile("rb") as reader:
            sock.settimeout(5)

            def exchange(request, *expected):
                sock.sendall(request)
                for frame in expected:
                    check(request, frames["receive"](reader), frame)

            def run(sql):
                return wire["parse"]("", sql) + wire["bind"]("", "") + wire["describe"](b"P", "") + wire["execute"]("")

            savepoint_frames(exchange, run)
            failed_output(exchange, observer)
            named_scopes(exchange, observer)
            cancelled_portals(exchange, owner, sock, other, reference)
        savepoint_sessions(dsn, other, reference)
    print(("PostgreSQL 18.7" if reference else "Blood") + ": savepoint recovery, portals, settings and locks matched.")


if __name__ == "__main__":
    dsn = local["client"]["local_dsn"]
    if len(sys.argv) == 1:
        scenario(dsn(os.environ["ZDB_REFERENCE_SOCKET"], 5432, dbname="savepoint_cycles"), True)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local["configure"](root)
            data = root / "data"
            data.mkdir(mode=0o700)
            port = local["free_port"]()
            with local["running"](sys.argv[1], data, port):
                scenario(dsn(local["HOST"], port), False)
