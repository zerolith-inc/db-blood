"""Exercise snapshot, serialization and connection reuse on both local servers."""
import sys

import psycopg

from harness.probe import run
from harness.sql import check, command, completion


def rows(c, sql, expected, state="IDLE"):
    result = command(c, sql, "SHOW" if sql.startswith("SHOW") else f"SELECT {len(expected)}", state=state)
    actual = [[result.get_value(i, j) for j in range(result.nfields)] for i in range(result.ntuples)]
    check(sql, expected, actual)


def defaults(c):
    rows(c, "SHOW transaction_isolation", [[b"read committed"]])
    rows(c, "SHOW default_transaction_isolation", [[b"read committed"]])
    rows(c, "SHOW search_path", [[b'"$user", public']])


def snapshots(a, b):
    command(a, "CREATE TABLE accounts(id int PRIMARY KEY,v int NOT NULL)", "CREATE TABLE")
    command(a, "INSERT INTO accounts VALUES(1,10),(2,20)", "INSERT 0 2")
    command(a, "CREATE TABLE charges(id integer PRIMARY KEY, aid integer REFERENCES accounts(id))", "CREATE TABLE")
    command(a, "BEGIN READ ONLY", "BEGIN", state="INTRANS")
    command(a, "UPDATE accounts SET v=0 WHERE id=99", "25006", state="INERROR")
    command(a, "ROLLBACK", "ROLLBACK")
    for level in ("read uncommitted", "read committed", "repeatable read", "serializable"):
        fixed = level in ("repeatable read", "serializable")
        command(a, "BEGIN ISOLATION LEVEL " + level, "BEGIN", state="INTRANS")
        command(a, "INSERT INTO charges VALUES(1,1)", "INSERT 0 1", state="INTRANS")
        command(a, "ROLLBACK", "ROLLBACK")
        command(a, "UPDATE accounts SET v=0 WHERE id=1", "UPDATE 1")
        command(b, "BEGIN ISOLATION LEVEL " + level, "BEGIN", state="INTRANS")
        rows(b, "SHOW transaction_isolation", [[level.encode()]], "INTRANS")
        command(a, "UPDATE accounts SET v=10 WHERE id=1", "UPDATE 1")
        command(a, "BEGIN", "BEGIN", state="INTRANS")
        command(a, "UPDATE accounts SET v=30 WHERE id=1", "UPDATE 1", state="INTRANS")
        command(a, "INSERT INTO accounts VALUES(3,40)", "INSERT 0 1", state="INTRANS")
        read = "SELECT v FROM accounts WHERE v>=10 ORDER BY v"
        before, after = [[b"10"], [b"20"]], [[b"20"], [b"30"], [b"40"]]
        rows(b, read, before, "INTRANS")
        command(a, "COMMIT", "COMMIT")
        rows(b, read, before if fixed else after, "INTRANS")
        command(b, "UPDATE accounts SET v=11 WHERE id=1", "40001" if fixed else "UPDATE 1",
                state="INERROR" if fixed else "INTRANS")
        command(b, "ROLLBACK", "ROLLBACK")
        rows(b, read, after)
        command(a, "DELETE FROM accounts WHERE id=3", "DELETE 1")
    for level in ("repeatable read", "serializable"):
        command(a, "UPDATE accounts SET v=1", "UPDATE 2")
        for c in (a, b):
            command(c, "START TRANSACTION", "START TRANSACTION", state="INTRANS")
            command(c, "SET TRANSACTION ISOLATION LEVEL " + level, "SET", state="INTRANS")
            rows(c, "SELECT count(*) FROM accounts WHERE v=1", [[b"2"]], "INTRANS")
        for i, c in enumerate((a, b), 1):
            command(c, f"UPDATE accounts SET v=0 WHERE id={i}", "UPDATE 1", state="INTRANS")
        command(a, "COMMIT", "COMMIT")
        command(b, "COMMIT", "40001" if level == "serializable" else "COMMIT")
        rows(a, "SELECT v FROM accounts ORDER BY id", [[b"0"], [b"1" if level == "serializable" else b"0"]])
    command(a, "SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL SERIALIZABLE", "SET")
    rows(a, "SHOW default_transaction_isolation", [[b"serializable"]])
    command(a, "BEGIN", "BEGIN", state="INTRANS")
    rows(a, "SHOW transaction_isolation", [[b"serializable"]], "INTRANS")
    rows(a, "SELECT 1", [[b"1"]], "INTRANS")
    command(a, "SET TRANSACTION ISOLATION LEVEL READ COMMITTED", "25001", state="INERROR")
    command(a, "ROLLBACK", "ROLLBACK")
    command(a, "RESET ALL", "RESET")
    defaults(a)


def pool(a, b):
    command(a, "SET client_min_messages=warning", "SET")
    command(a, "CREATE TEMP TABLE pool_private(id int)", "CREATE TABLE")
    check("prepare", psycopg.pq.ExecStatus.COMMAND_OK, a.pgconn.prepare(b"pooled", b"SELECT 1").status)
    command(a, "BEGIN", "BEGIN", state="INTRANS")
    command(a, "SAVEPOINT s", "SAVEPOINT", state="INTRANS")
    rows(a, "SELECT pg_advisory_xact_lock(17),pg_advisory_lock(19)", [[b"", b""]], "INTRANS")
    rows(a, "SELECT pg_advisory_lock(19)", [[b""]], "INTRANS")
    probe_sql = "SELECT pg_try_advisory_xact_lock(17),pg_try_advisory_xact_lock(19)"
    rows(b, probe_sql, [[b"f", b"f"]])
    command(a, "ROLLBACK TO s", "ROLLBACK", state="INTRANS")
    rows(b, probe_sql, [[b"t", b"f"]])
    command(a, "DISCARD ALL", "25001", state="INERROR")
    command(a, "ROLLBACK", "ROLLBACK")
    rows(a, "SELECT pg_advisory_unlock(19)", [[b"t"]])
    rows(b, probe_sql, [[b"t", b"f"]])
    command(a, "DISCARD ALL", "DISCARD ALL")
    rows(b, probe_sql, [[b"t", b"t"]])
    rows(a, "SHOW client_min_messages", [[b"notice"]])
    command(a, "SELECT * FROM pool_private", "42P01")
    result = a.pgconn.exec_prepared(b"pooled", [])
    check("discarded prepared statement", b"26000", result.error_field(psycopg.pq.DiagnosticField.SQLSTATE))
    rows(a, "SELECT pg_try_advisory_lock(-3)", [[b"t"]])
    rows(b, "SELECT pg_try_advisory_lock(-3)", [[b"f"]])
    rows(a, "SELECT pg_advisory_unlock_all()", [[b""]])
    rows(b, "SELECT pg_try_advisory_lock(-3)", [[b"t"]])


def exercise(a):
    with psycopg.connect(a.info.dsn, autocommit=True) as b:
        snapshots(a, b)
        pool(a, b)
    # Closing the socket need not finish backend cleanup before the next
    # request. A transaction lock waits for release, then expires at commit.
    a.pgconn.send_query(b"SELECT pg_advisory_xact_lock(-3)")
    completion(a, [dict(tag="SELECT 1", fields=[["pg_advisory_xact_lock", 2278, -1]], rows=[[""]])], "IDLE")
    rows(a, "SELECT pg_try_advisory_lock(-3)", [[b"t"]])


if __name__ == "__main__":
    run(sys.argv[1], exercise, defaults)
