"""Compare one locked SQLx client on two disposable SCRAM loopback servers."""
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

import psycopg

ROOT = Path(__file__).resolve().parents[3]
local = runpy.run_path(str(ROOT / "formal/local_process.py"))


CONNECTED = "connected 180007"
FIELDS = "id INT8 Binary payload BYTEA Binary "
COMMITTED = [
    FIELDS + "-4294967297 Some([0, 255])",
    FIELDS + "2 None",
    FIELDS + "3 Some([])",
]
PENDING = FIELDS + "4 Some([42])"
EXPECTED = [
    CONNECTED,
    "insert 2 count 1",
    "insert -4294967297 count 1",
    "insert 3 count 1",
    "insert 4 count 1",
    "pending in_transaction=true", *COMMITTED, PENDING,
    "insert 2 error 23505",
    "insert 5 error 25P02",
    "reused in_transaction=false", *COMMITTED,
    CONNECTED,
    "reconnected in_transaction=false", *COMMITTED,
]


def check(expected, actual):
    if expected != actual:
        raise AssertionError(("SQLx transcript", expected, actual))


def controls(reference):
    cases = [
        ("insert 4 count 1", ["insert 4 count 0"]),
        (PENDING, [FIELDS + "4 Some([0])"]),
        ("insert 2 error 23505", ["insert 2 error 25P02"]),
        ("insert 5 error 25P02", ["insert 5 count 1"]),
        ("reused in_transaction=false", [CONNECTED, "reused in_transaction=false"]),
        (COMMITTED[0], [COMMITTED[0].replace("Binary", "Text")]),
        (COMMITTED[1], [FIELDS + "2 Some([])"]),
        (COMMITTED[2], [COMMITTED[2], PENDING]),
        (CONNECTED, []),
    ]
    for original, replacement in cases:
        changed = reference.copy()
        # For repeated rows and connection events, corrupt the final checkout.
        index = len(changed) - 1 - changed[::-1].index(original)
        changed[index:index + 1] = replacement
        try:
            check(reference, changed)
        except AssertionError:
            continue
        raise AssertionError(("missed SQLx mutation", original, replacement))
    print(f"SQLx 0.9.1 on PostgreSQL 18.7 matched the transcript and rejected {len(cases)} mutations.",
          flush=True)


def observe(client, port, database):
    env = dict(os.environ, PGHOST="127.0.0.1", PGPORT=str(port), PGUSER="postgres", PGDATABASE=database)
    result = subprocess.run([client], env=env, capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise AssertionError(("SQLx", result.returncode, result.stdout, result.stderr))
    return result.stdout.splitlines()


def compare(client, reference_port, target_port, database="main"):
    """Replay on an empty main or the dbname from a fresh branch creation receipt."""
    reference = observe(client, reference_port, "main")
    check(EXPECTED, reference)
    controls(reference)
    check(reference, observe(client, target_port, database))
    if database != "main":
        dsn = local["client"]["local_dsn"](local["HOST"], target_port)
        with psycopg.connect(dsn, autocommit=True) as parent:
            result = parent.pgconn.exec_(b"SELECT * FROM sqlx_pool")
            check(b"42P01", result.error_field(psycopg.pq.DiagnosticField.SQLSTATE))


def main(client, executable):
    for name in list(os.environ):
        if name.startswith("PG"):
            del os.environ[name]
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        local["configure"](root)
        port = local["free_port"]()
        with local["postgres_reference"](root, port):
            target = local["free_port"]()
            with local["running"](executable, root / "db", target):
                compare(client, port, target)
        print("Blood main matched SQLx prepared transactions, rollback, reuse and reconnect.")


if __name__ == "__main__":
    main(*sys.argv[1:])
