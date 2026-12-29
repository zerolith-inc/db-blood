"""PostgreSQL 18.7 and Blood namespaces through the public libpq endpoint."""
import json
from pathlib import Path
import runpy
import sys

import psycopg

probe = runpy.run_path(str(Path(__file__).with_name("bytea_process.py")))
check, command, values, pq = (probe[k] for k in ("check", "command", "values", "pq"))


def statement(orm, index):
    fixture = Path(__file__).with_name("postgres") / "orm" / f"{orm}.jsonl"
    return json.loads(fixture.read_text().splitlines()[index])["sql"].split(": ", 1)[1].encode()


def namespace(conn, name, state="IDLE", *, exists=True):
    sql = f"SELECT oid FROM pg_catalog.pg_namespace WHERE nspname='{name}'"
    rows = values(command(conn, sql, f"SELECT {int(exists)}", state=state), [(b"oid", 26, 4, 0)])
    if exists:
        return int(rows[0][0])


def prisma(conn):
    pg = conn.pgconn
    check("Prisma prepare", pq.ExecStatus.COMMAND_OK, pg.prepare(b"probe", statement("prisma", 1)).status)
    description = pg.describe_prepared(b"probe")
    check("namespace bind", [19], [description.param_type(i) for i in range(description.nparams)])
    for fmt in (0, 1):
        for name in (b"public", b"absent", b"drizzle", None):
            result = pg.exec_prepared(b"probe", [name], [fmt], fmt)
            check(name, b"SELECT 1", result.command_status)
            data = values(result, [(b"exists", 16, 1, fmt), (b"version", 25, -1, fmt),
                                   (b"numeric_version", 23, 4, fmt)])
            present = name in (b"public", b"drizzle")
            check(name, bytes([present]) if fmt else (b"t" if present else b"f"), data[0][0])
            check("version", True, data[0][1].startswith(b"PostgreSQL 18.7 "))
            check("numeric_version", (180007).to_bytes(4) if fmt else b"180007", data[0][2])


def rows(conn, table, expected):
    result = command(conn, f"SELECT id FROM {table} ORDER BY id", f"SELECT {len(expected)}")
    check(table, [[str(k).encode()] for k in expected], values(result, [(b"id", 23, 4, 0)]))


def readback(conn, oid):
    check("stable schema", oid, namespace(conn, "drizzle"))
    namespace(conn, "aborted", exists=False)
    namespace(conn, "discarded", exists=False)
    rows(conn, "drizzle.history", [1, 3])
    rows(conn, "public.history", [1, 2])
    rows(conn, '"drizzle.history"', [4])
    rows(conn, '"a.b"."c"', [5])
    rows(conn, '"a"."b.c"', [6])
    result = command(conn, """SELECT c.relname, c.relpersistence FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON c.relnamespace=n.oid
        WHERE n.nspname='drizzle' ORDER BY c.relname""", "SELECT 3")
    check("namespace members", [[b"by_label", b"p"], [b"history", b"p"], [b"history_pkey", b"p"]],
          values(result, [(b"relname", 19, 64, 0), (b"relpersistence", 18, 1, 0)]))
    duplicate = command(conn, "INSERT INTO drizzle.history VALUES(1,'again')", "23505")
    check("duplicate", [b"drizzle", b"history", b"history_pkey"], [
        duplicate.error_field(k) for k in (pq.DiagnosticField.SCHEMA_NAME, pq.DiagnosticField.TABLE_NAME,
                                            pq.DiagnosticField.CONSTRAINT_NAME)])
    prisma(conn)


def exercise(conn):
    check("public", 2200, namespace(conn, "public"))
    notices = []
    conn.add_notice_handler(lambda n: notices.append((n.severity_nonlocalized, n.sqlstate)))
    public = statement("prisma", 2).split(b";", 1)[0]
    drizzle = statement("drizzle", 0)
    check("Prisma", b"CREATE SCHEMA", conn.pgconn.exec_(public).command_status)
    check("Drizzle", b"CREATE SCHEMA", conn.pgconn.exec_(drizzle).command_status)
    oid = namespace(conn, "drizzle")
    if oid < 16384:
        raise AssertionError(("user namespace", oid))
    command(conn, drizzle.decode(), "CREATE SCHEMA")
    command(conn, "SET client_min_messages = warning", "SET")
    command(conn, drizzle.decode(), "CREATE SCHEMA")
    check("skipped schemas", [("NOTICE", "42P06")] * 2, notices)
    check("no replacement", oid, namespace(conn, "drizzle"))
    command(conn, "CREATE SCHEMA drizzle", "42P06")
    command(conn, "CREATE SCHEMA pg_reserved", "42939")
    missing = command(conn, "CREATE TABLE missing.t(id int)", "3F000")
    check("schema position", b"14", missing.error_field(pq.DiagnosticField.STATEMENT_POSITION))
    command(conn, "SELECT id FROM missing.t", "42P01")
    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    command(conn, "CREATE SCHEMA aborted", "CREATE SCHEMA", state="INTRANS")
    command(conn, "CREATE TABLE aborted.t(id int)", "CREATE TABLE", state="INTRANS")
    namespace(conn, "aborted", "INTRANS")
    with psycopg.connect(conn.info.dsn, autocommit=True) as other:
        namespace(other, "aborted", exists=False)
    command(conn, "CREATE SCHEMA aborted", "42P06", state="INERROR")
    command(conn, "COMMIT", "ROLLBACK")
    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    command(conn, "SAVEPOINT s", "SAVEPOINT", state="INTRANS")
    command(conn, "CREATE SCHEMA discarded", "CREATE SCHEMA", state="INTRANS")
    command(conn, "ROLLBACK TO s", "ROLLBACK", state="INTRANS")
    command(conn, 'CREATE SCHEMA "a.b"', "CREATE SCHEMA", state="INTRANS")
    command(conn, 'CREATE TABLE "a.b".c(id int)', "CREATE TABLE", state="INTRANS")
    command(conn, "COMMIT", "COMMIT")
    command(conn, "CREATE SCHEMA a", "CREATE SCHEMA")
    for table, value in [('"drizzle.history"', 4), ('"a.b".c', 5), ('a."b.c"', 6)]:
        command(conn, f"CREATE TABLE IF NOT EXISTS {table}(id int)", "CREATE TABLE")
        command(conn, f"INSERT INTO {table} VALUES({value})", "INSERT 0 1")
    for schema, value in (("public", 2), ("drizzle", 3)):
        table = f'{schema}."history"'
        command(conn, f"CREATE TABLE {table}(id int PRIMARY KEY,label text)", "CREATE TABLE")
        command(conn, f"CREATE INDEX by_label ON {table}(label)", "CREATE INDEX")
        command(conn, f"INSERT INTO {table} VALUES(1,'one'),({value},'two')", "INSERT 0 2")
    command(conn, "CREATE TEMP TABLE history(id int)", "CREATE TABLE")
    command(conn, "INSERT INTO history VALUES(7)", "INSERT 0 1")
    rows(conn, "history", [7])
    readback(conn, oid)
    return oid


if __name__ == "__main__":
    ids = []
    probe["run"](sys.argv[1] if len(sys.argv) > 1 else None,
                 lambda conn: ids.append(exercise(conn)), lambda conn: readback(conn, ids[-1]))
