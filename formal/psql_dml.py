"""Frozen PostgreSQL 18.7 observations for the DML used by the psql workflow."""
import os
import socket
from functools import partial

from psycopg import pq

from harness import wire
from harness.dml import connect, count, expect, reject_change, run
from harness.extended import check, execute

FIELDS = [["v", 25, -1], ["k", 20, -1]]


def delete_portal(conn, simple):
    simple("CREATE TABLE victim(k bigint PRIMARY KEY)", {"tag": "CREATE TABLE"})
    simple("INSERT INTO victim VALUES (1)", {"tag": "INSERT 0 1"})
    oid = conn.exec_(b"SELECT k FROM victim").ftable(0)
    if not oid:
        raise AssertionError("missing victim origin")
    fields = wire.description(wire.column("k", 20, 8, table=oid, number=1))
    describe = wire.describe(b"P", "p")
    execute = wire.execute("p")
    simple("BEGIN", {"tag": "BEGIN"}, "INTRANS")
    with socket.socket(fileno=os.dup(conn.socket)) as sock, sock.makefile("rb") as reader:
        sock.settimeout(5)

        def sync(request, *expected):
            sock.sendall(request + wire.message(b"S"))
            for frame in (*expected, (b"Z", b"T")):
                check(request, wire.receive(reader), frame)

        sql = "DELETE FROM victim WHERE k=1 RETURNING *"
        sync(wire.parse("q", sql) + wire.bind("p", "q") + describe,
             wire.PARSED, wire.BOUND, fields)
        simple("ALTER TABLE victim ADD COLUMN a text", {"tag": "ALTER TABLE"}, "INTRANS")
        sync(describe + execute, fields, wire.row(b"1"), wire.complete("DELETE 1"))
        sync(execute, wire.complete("DELETE 0"))
    simple("COMMIT", {"tag": "COMMIT"})
    simple("SELECT count(*) FROM victim", count(0))


def exercise(dsn):
    conn = connect(dsn)
    try:
        simple = partial(expect, conn)

        def bound(sql, args, result, state="IDLE"):
            return execute(conn, sql, result, state, values=args)

        simple("CREATE TABLE edited(k bigint PRIMARY KEY, v text NOT NULL)", {"tag": "CREATE TABLE"})
        simple("CREATE INDEX edited_value ON edited(v)", {"tag": "CREATE INDEX"})
        simple("SELECT count(*) FROM edited", count(0))
        simple("INSERT INTO edited VALUES (3,'seed'),(7,'left')", {"tag": "INSERT 0 2"})
        simple("BEGIN", {"tag": "BEGIN"}, "INTRANS")
        simple("UPDATE edited SET v='tmp' WHERE k=3", {"tag": "UPDATE 1"}, "INTRANS")
        simple("DELETE FROM edited WHERE k=3 RETURNING v,k",
               dict(tag="DELETE 1", fields=FIELDS, rows=[["tmp", "3"]]), "INTRANS")
        simple("ROLLBACK", {"tag": "ROLLBACK"})

        update = "UPDATE edited SET v=$1 WHERE k=$2"
        check("prepare", conn.prepare(b"u", update.encode()).status, pq.ExecStatus.COMMAND_OK)
        desc = conn.describe_prepared(b"u")
        types = [desc.param_type(i) for i in range(desc.nparams)]
        check("update bind types", types, [25, 20])
        reject_change("update bind types", types[::-1], [25, 20])
        bound(update, [b"new", b"3"], {"tag": "UPDATE 1"})
        bound(update, [b"never", b"4"], {"tag": "UPDATE 0"})
        bound("SELECT count(*) FROM edited WHERE v=$1", [b"new"], count(1))
        bound("SELECT count(*) FROM edited WHERE v=$1", [None], count(0))
        simple("BEGIN", {"tag": "BEGIN"}, "INTRANS")
        bound(update, [None, b"3"], dict(error="23502", schema_name="public",
                                         table_name="edited", column_name="v"), "INERROR")
        simple("SELECT count(*) FROM edited", {"error": "25P02"}, "INERROR")
        simple("ROLLBACK", {"tag": "ROLLBACK"})
        delete = "DELETE FROM edited WHERE k=$1 RETURNING v,k"
        for key in (None, b"4"):
            bound(delete, [key], dict(tag="DELETE 0", fields=FIELDS, rows=[]))
        result = bound(delete, [b"3"], dict(tag="DELETE 1", fields=FIELDS, rows=[["new", "3"]]))
        if not result.ftable(0) or result.ftable(0) != result.ftable(1):
            raise AssertionError("missing DELETE origin")
        check("DELETE source positions", [result.ftablecol(i) for i in range(2)], [2, 1])
        simple("SELECT count(*) FROM edited", count(1))
        simple("SELECT v,k FROM edited", dict(tag="SELECT 1", fields=FIELDS, rows=[["left", "7"]]))
        delete_portal(conn, simple)
    finally:
        conn.finish()
    print("Simple and extended UPDATE, filtered DELETE RETURNING and count(*) matched.")


if __name__ == "__main__":
    run(exercise)
