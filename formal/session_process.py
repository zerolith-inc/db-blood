"""Compare Active Record's startup settings and transaction scopes over libpq."""
import json
from pathlib import Path
import runpy
import sys

import psycopg

probe = runpy.run_path(str(Path(__file__).with_name("bytea_process.py")))
check, command, values = (probe[k] for k in ("check", "command", "values"))


def show(conn, name, expected, state="IDLE"):
    result = command(conn, f"SHOW {name}", "SHOW", state=state)
    check(name, [[expected.encode()]], values(result, [(name.encode(), 25, -1, 0)]))
    if name in ("IntervalStyle", "TimeZone", "standard_conforming_strings"):
        check("ParameterStatus " + name, expected, conn.info.parameter_status(name))


def defaults(conn):
    show(conn, "client_min_messages", "notice")
    show(conn, "IntervalStyle", "postgres")


def exercise(conn):
    fixture = Path(__file__).with_name("postgres") / "orm" / "active_record.jsonl"
    requests = [json.loads(line)["sql"].removeprefix("statement: ")
                for line in fixture.read_text().splitlines()[:9]]
    for i in (0, 1, 2, 4):
        check(requests[i], b"SET", conn.pgconn.exec_(requests[i].encode()).command_status)
    show(conn, "client_min_messages", "warning")
    show(conn, "standard_conforming_strings", "on")
    show(conn, "IntervalStyle", "iso_8601")
    show(conn, "TimeZone", "UTC")
    check(requests[8], [[b"63"]], values(command(conn, requests[8], "SHOW"),
                                         [(b"max_identifier_length", 25, -1, 0)]))
    with psycopg.connect(conn.info.dsn, autocommit=True) as other:
        defaults(other)

    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    command(conn, "SET intervalstyle = sql_standard", "SET", state="INTRANS")
    command(conn, "SAVEPOINT s", "SAVEPOINT", state="INTRANS")
    command(conn, "SET LOCAL intervalstyle = postgres_verbose", "SET", state="INTRANS")
    command(conn, "SET client_min_messages = ERROR", "SET", state="INTRANS")
    show(conn, "IntervalStyle", "postgres_verbose", "INTRANS")
    show(conn, "client_min_messages", "error", "INTRANS")
    command(conn, "ROLLBACK TO s", "ROLLBACK", state="INTRANS")
    show(conn, "IntervalStyle", "sql_standard", "INTRANS")
    show(conn, "client_min_messages", "warning", "INTRANS")
    command(conn, "SET LOCAL intervalstyle = DEFAULT", "SET", state="INTRANS")
    show(conn, "IntervalStyle", "postgres", "INTRANS")
    command(conn, "COMMIT", "COMMIT")
    show(conn, "IntervalStyle", "sql_standard")

    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    command(conn, "SET intervalstyle = postgres", "SET", state="INTRANS")
    command(conn, "SET client_min_messages = bad", "22023", state="INERROR")
    command(conn, "COMMIT", "ROLLBACK")
    show(conn, "IntervalStyle", "sql_standard")
    command(conn, "SET intervalstyle = bad", "22023")
    command(conn, "SET standard_conforming_strings = bad", "22023")
    command(conn, "RESET intervalstyle", "RESET")
    command(conn, "RESET client_min_messages", "RESET")
    defaults(conn)
    command(conn, requests[2], "SET")


if __name__ == "__main__":
    probe["run"](sys.argv[1] if len(sys.argv) > 1 else None, exercise, defaults)
