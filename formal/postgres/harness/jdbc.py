"""Pinned pgJDBC connection pool transcript and mutations."""
import subprocess

import psycopg

from .reference import compare


def jdbc_pool(dsn):
    target = psycopg.conninfo.conninfo_to_dict(dsn)
    result = subprocess.run(["jdbc-pool", target["host"], target["port"], target["dbname"]],
                            text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise AssertionError(("pgJDBC pool", result.returncode, result.stdout, result.stderr))
    return result.stdout.splitlines()


def jdbc_comparison(left, right, record):
    key = "client/pgjdbc-pool"
    expected = [
        "pgJDBC 42.7.8",
        "insert 1 count 1 IDLE",
        "insert 2 count 1 IDLE",
        "insert 3 count 1 IDLE",
        "insert 4 count 1 OPEN",
        "pending 4 0x2a",
        "insert 1 error 23505 FAILED",
        "insert 5 error 25P02 FAILED",
        "rollback IDLE",
        "reused true autocommit true",
        "id int8 format 1",
        "payload bytea format 1",
        "row 1 0x00ff",
        "row 2 NULL",
        "row 3 0x",
        "read IDLE",
    ]
    reference = jdbc_pool(left)
    if reference != expected:
        raise AssertionError(("reference drift", key, expected, reference))
    faults = {
        "insert 1 error 23505 FAILED": "insert 1 error 23503 FAILED",
        "insert 5 error 25P02 FAILED": "insert 5 count 1 OPEN",
        "rollback IDLE": "rollback FAILED",
        "pending 4 0x2a": "",
        "reused true autocommit true": "reused false autocommit true",
        "payload bytea format 1": "payload bytea format 0",
        "row 1 0x00ff": "row 1 0xff",
        "row 2 NULL": "row 2 0x",
        "read IDLE": "row 4 0x2a\nread IDLE",
    }
    cases = [*faults.items(), ("pending 4 0x2a", "pending 4 0x2b")]
    for line, replacement in cases:
        changed = reference.copy()
        index = changed.index(line)
        changed[index:index + 1] = replacement.splitlines()
        if compare(key, reference, changed, {}) != "mismatch":
            raise AssertionError(("missed JDBC mutation", replacement))
    print(f"pgJDBC 42.7.8 on PostgreSQL 18.7: pooled rollback, {len(cases)} mutations rejected.")
    record(key, reference, jdbc_pool(right))
