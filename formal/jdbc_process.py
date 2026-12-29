"""Compare session-private tables and the unchanged pgJDBC pool transcript."""
import os
from pathlib import Path
import runpy
import socket
import sys
import tempfile

import psycopg

probe = runpy.run_path(str(Path(__file__).with_name("bytea_process.py")))
local, client = probe["local"], probe["client"]
command, check, values = probe["command"], probe["check"], probe["values"]
TABLE = 'CREATE TEMP TABLE "Draft"(k bigint PRIMARY KEY)'


def keys(conn, name, expected, state="IDLE"):
    rows = command(conn, f"SELECT k FROM {name} ORDER BY k", f"SELECT {len(expected)}", state=state)
    check(name, [[str(n).encode()] for n in expected], values(rows, [(b"k", 20, 8, 0)]))


def bound_views(conn):
    # Bind the permanent table, then shadow it. A second portal sees
    # the temporary table as of Bind even after the same session writes.
    frames = local["frames"]
    wire = frames["wire"]
    sync = wire["message"](b"S")
    active = (b"Z", b"T")
    with socket.socket(fileno=os.dup(conn.pgconn.socket)) as sock, sock.makefile("rb") as reader:
        sock.settimeout(5)

        def exchange(request, *expected):
            sock.sendall(request + sync)
            for frame in (*expected, active):
                check(request, frame, frames["receive"](reader))

        def bind(name):
            sql = 'SELECT k FROM "Draft" ORDER BY k'
            exchange(wire["parse"](name, sql) + wire["bind"](name, name), wire["PARSED"], wire["BOUND"])

        def simple(sql, tag):
            exchange(wire["message"](b"Q", wire["string"](sql)), wire["complete"](tag), active)

        bind("before")
        simple(TABLE, "CREATE TABLE")
        simple('INSERT INTO "Draft" VALUES (3)', "INSERT 0 1")
        bind("after")
        simple('INSERT INTO "Draft" VALUES (4)', "INSERT 0 1")
        for name, value in [("before", b"9"), ("after", b"3")]:
            exchange(wire["execute"](name), wire["row"](value), wire["complete"]("SELECT 1"))


def readback(conn):
    keys(conn, '"Draft"', [9])
    keys(conn, "draft", [10, 12])
    command(conn, "SELECT * FROM scratch", "42P01")
    command(conn, "SELECT * FROM jdbc_pool", "42P01")


def exercise(conn):
    command(conn, 'CREATE TABLE "Draft"(k bigint PRIMARY KEY)', "CREATE TABLE")
    command(conn, 'INSERT INTO "Draft" VALUES (9)', "INSERT 0 1")
    command(conn, "CREATE TABLE draft(k bigint PRIMARY KEY)", "CREATE TABLE")
    command(conn, "INSERT INTO draft VALUES (10)", "INSERT 0 1")

    def tx(sql, tag):
        command(conn, sql, tag, state="INTRANS")

    tx("BEGIN", "BEGIN")
    tx(TABLE, "CREATE TABLE")
    tx('INSERT INTO "Draft" VALUES (2)', "INSERT 0 1")
    keys(conn, '"Draft"', [2], "INTRANS")
    command(conn, "ROLLBACK", "ROLLBACK")
    keys(conn, '"Draft"', [9])
    tx("BEGIN", "BEGIN")
    bound_views(conn)
    tx("INSERT INTO draft VALUES (12)", "INSERT 0 1")
    command(conn, "COMMIT", "COMMIT")
    keys(conn, '"Draft"', [3, 4])
    command(conn, TABLE, "42P07")
    command(conn, "CREATE TEMPORARY TABLE scratch(k bigint)", "CREATE TABLE")
    command(conn, 'CREATE INDEX temp_idx ON "Draft"(k)', "CREATE INDEX")
    with psycopg.connect(conn.info.dsn, autocommit=True) as peer:
        readback(peer)
        command(peer, TABLE, "CREATE TABLE")
        command(peer, 'INSERT INTO "Draft" VALUES (3)', "INSERT 0 1")
        tx("BEGIN", "BEGIN")
        tx('INSERT INTO "Draft" VALUES (5)', "INSERT 0 1")
        tx("SAVEPOINT sp", "SAVEPOINT")
        tx('DELETE FROM "Draft" WHERE k=3', "DELETE 1")
        tx("INSERT INTO draft VALUES (13)", "INSERT 0 1")
        tx("CREATE TEMP TABLE undone(k bigint)", "CREATE TABLE")
        command(conn, 'INSERT INTO "Draft" VALUES (4)', "23505", state="INERROR")
        tx("ROLLBACK TO sp", "ROLLBACK")
        tx("RELEASE sp", "RELEASE")
        command(conn, "COMMIT", "COMMIT")
        command(conn, "SELECT * FROM undone", "42P01")
        keys(peer, '"Draft"', [3])
        keys(conn, '"Draft"', [3, 4, 5])
        tx("BEGIN", "BEGIN")
        tx('DELETE FROM "Draft"', "DELETE 3")
        tx("DELETE FROM draft", "DELETE 2")
        command(conn, "ROLLBACK", "ROLLBACK")
    keys(conn, '"Draft"', [3, 4, 5])
    keys(conn, "draft", [10, 12])
    command(conn, "DROP INDEX temp_idx", "DROP INDEX")


def compare(reference_dsn, target_dsn):
    """Replay on an empty main or the dbname from a fresh branch creation receipt."""
    client["compat"]["jdbc_comparison"](reference_dsn, target_dsn, check)
    for dsn in (reference_dsn, target_dsn):
        with psycopg.connect(dsn, autocommit=True) as conn:
            exercise(conn)
        with psycopg.connect(dsn, autocommit=True) as fresh:
            readback(fresh)
    if psycopg.conninfo.conninfo_to_dict(target_dsn)["dbname"] != "main":
        with psycopg.connect(target_dsn, dbname="main", autocommit=True) as parent:
            for name in ['"Draft"', "draft", "jdbc_pool", "scratch"]:
                command(parent, f"SELECT * FROM {name}", "42P01")


def main(executable):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        local["configure"](root)
        port = local["free_port"]()
        with local["postgres_reference"](root, port):
            dsn = client["local_dsn"](local["HOST"], port)
            with local["running"](executable, root / "db", local["free_port"]()) as (_, conn):
                compare(dsn, conn.info.dsn)
        with local["running"](executable, root / "db", local["free_port"]()) as (_, conn):
            readback(conn)
        print("Blood matched pgJDBC 42.7.8 and session-private table checks including restart.")


if __name__ == "__main__":
    main(sys.argv[1])
