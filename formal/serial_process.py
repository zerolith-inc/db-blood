"""Compare SERIAL defaults and INSERT target binding on PostgreSQL 18.7 and Blood."""
from pathlib import Path
import runpy
import sys

import psycopg

schema = runpy.run_path(str(Path(__file__).with_name("schema_process.py")))
check, command, values, pq = (schema[k] for k in ("check", "command", "values", "pq"))
statement = schema["statement"]
TABLE = "drizzle.__drizzle_migrations"
COLUMNS = [(b"id", 23, 4, 0), (b"hash", 25, -1, 0), (b"created_at", 20, 8, 0)]
HASH = b"6bc14182c8e5f23549daa1b3c343f3f5dd12ec4b9d6693a6eb20abc8e1db4bea"
TIME = b"1704067200000"


def insert(conn, body, expected, *, state="IDLE", params=None):
    sql = f"INSERT INTO {TABLE} {body} RETURNING *"
    result = command(conn, sql, f"INSERT 0 {len(expected)}", state=state, params=params)
    check(sql, expected, values(result, COLUMNS))


def rows(conn):
    expected = [[b"1", HASH, TIME], [b"3", b"second", b"11"], [b"5", b"five", None],
                [b"6", b"six", None], [b"9", b"nine", None]]
    result = command(conn, f"SELECT * FROM {TABLE} ORDER BY id", "SELECT 5")
    check("published rows only", expected, values(result, COLUMNS))


def private(conn):
    create = "CREATE TABLE p(note text, key SERIAL PRIMARY KEY)"
    write = "INSERT INTO p DEFAULT VALUES RETURNING key"
    for end in ("ROLLBACK", "COMMIT"):
        command(conn, "BEGIN", "BEGIN", state="INTRANS")
        command(conn, create, "CREATE TABLE", state="INTRANS")
        command(conn, "SAVEPOINT s", "SAVEPOINT", state="INTRANS")
        for expected in (b"1", b"2"):
            result = command(conn, write, "INSERT 0 1", state="INTRANS")
            check("private sequence", [[expected]], values(result, [(b"key", 23, 4, 0)]))
            if expected == b"1":
                command(conn, "ROLLBACK TO s", "ROLLBACK", state="INTRANS")
        command(conn, end, end)
    result = command(conn, write, "INSERT 0 1")
    check("published private sequence", b"3", result.get_value(0, 0))


def latest(conn, expected):
    result = conn.pgconn.exec_(statement("drizzle", 2))
    check("Drizzle latest", f"SELECT {len(expected)}".encode(), result.command_status)
    check("latest migration", expected, values(result, COLUMNS))


def limits(conn):
    pg = conn.pgconn
    for suffix, expected in [("ORDER BY id DESC", [9, 6, 5, 3, 1]), ("ORDER BY id DESC LIMIT 2", [9, 6]),
                             ("ORDER BY id LIMIT 2", [1, 3]), ("LIMIT 0", [])]:
        result = command(conn, f"SELECT id FROM {TABLE} {suffix}", f"SELECT {len(expected)}")
        check(suffix, [[str(i).encode()] for i in expected], values(result, COLUMNS[:1]))
    result = command(conn, f"SELECT hash FROM {TABLE} ORDER BY id DESC LIMIT 2", "SELECT 2")
    check("hidden sort key", [[b"nine"], [b"six"]], values(result, COLUMNS[1:2]))
    command(conn, f"SELECT missing FROM {TABLE} LIMIT -1", "42703")
    for i, where in enumerate(("", "WHERE id=NULL")):
        name = f"negative{i}".encode()
        sql = f"SELECT id FROM {TABLE} {where} LIMIT -1"
        check("prepare negative limit", pq.ExecStatus.COMMAND_OK, pg.prepare(name, sql.encode()).status)
        check("describe negative limit", pq.ExecStatus.COMMAND_OK, pg.describe_prepared(name).status)
        error = pg.exec_prepared(name, [])
        check(sql, b"2201W", error.error_field(pq.DiagnosticField.SQLSTATE))
        check(sql, "IDLE", conn.info.transaction_status.name)
        check("close negative limit", pq.ExecStatus.COMMAND_OK, pg.close_prepared(name).status)


def exercise(conn):
    pg = conn.pgconn
    for i, tag in [(0, b"CREATE SCHEMA"), (1, b"CREATE TABLE")]:
        check("Drizzle", tag, pg.exec_(statement("drizzle", i)).command_status)
    latest(conn, [])
    check("prepare", pq.ExecStatus.COMMAND_OK, pg.prepare(b"migration", statement("drizzle", 7)).status)
    desc = pg.describe_prepared(b"migration")
    check("inference", [25, 20], [desc.param_type(i) for i in range(desc.nparams)])
    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    check("migration", b"INSERT 0 1", pg.exec_prepared(b"migration", [HASH, TIME]).command_status)
    command(conn, "COMMIT", "COMMIT")
    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    insert(conn, "(hash) VALUES('abort')", [[b"2", b"abort", None]], state="INTRANS")
    command(conn, "ROLLBACK", "ROLLBACK")
    check("skip existing", b"CREATE TABLE", pg.exec_(statement("drizzle", 1)).command_status)
    insert(conn, "(created_at,hash) VALUES($1,$2)", [[b"3", b"second", b"11"]], params=[b"11", b"second"])
    latest(conn, [[b"1", HASH, TIME]])
    command(conn, f"INSERT INTO {TABLE}(hash) VALUES(NULL)", "23502")
    command(conn, f"INSERT INTO {TABLE}(id,hash) VALUES(5,'five')", "INSERT 0 1")
    latest(conn, [[b"5", b"five", None]])
    duplicate = command(conn, f"INSERT INTO {TABLE}(hash) VALUES('duplicate')", "23505")
    check("duplicate", [b"drizzle", b"__drizzle_migrations", b"__drizzle_migrations_pkey"], [
        duplicate.error_field(k) for k in (pq.DiagnosticField.SCHEMA_NAME, pq.DiagnosticField.TABLE_NAME,
                                            pq.DiagnosticField.CONSTRAINT_NAME)])
    for body, code, token in [("(hash,hash) VALUES('a','b')", "42701", "hash"),
                              ("(bad) VALUES(1)", "42703", "bad"),
                              ("(id,hash) VALUES(42)", "42601", "hash"),
                              ("(hash) VALUES('a',1)", "42601", "1")]:
        sql = f"INSERT INTO {TABLE}{body}"
        error = command(conn, sql, code)
        check(sql, str(sql.rindex(token) + 1).encode(), error.error_field(pq.DiagnosticField.STATEMENT_POSITION))
    command(conn, f"INSERT INTO {TABLE} VALUES(NULL,'explicit')", "23502")
    insert(conn, "(id,hash) VALUES(DEFAULT,'six')", [[b"6", b"six", None]])
    command(conn, f"INSERT INTO {TABLE}(hash) VALUES('seven'),(NULL),('skip')", "23502")
    insert(conn, "(hash) VALUES('nine')", [[b"9", b"nine", None]])
    rows(conn)
    limits(conn)
    command(conn, f"CREATE INDEX by_key ON {TABLE}(id)", "CREATE INDEX")
    limits(conn)
    private(conn)
    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    command(conn, "SAVEPOINT s", "SAVEPOINT", state="INTRANS")
    insert(conn, "(hash) VALUES('gone')", [[b"10", b"gone", None]], state="INTRANS")
    command(conn, "ROLLBACK TO s", "ROLLBACK", state="INTRANS")
    with psycopg.connect(conn.info.dsn, autocommit=True) as other:
        command(other, "BEGIN", "BEGIN", state="INTRANS")
        insert(other, "(hash) VALUES('other')", [[b"11", b"other", None]], state="INTRANS")
        command(other, "ROLLBACK", "ROLLBACK")
    command(conn, "ROLLBACK", "ROLLBACK")


def recovered(conn):
    rows(conn)
    limits(conn)
    insert(conn, "(hash) VALUES('next'),('last')", [[b"12", b"next", None], [b"13", b"last", None]])


if __name__ == "__main__":
    schema["probe"]["run"](sys.argv[1] if len(sys.argv) > 1 else None, exercise, recovered)
