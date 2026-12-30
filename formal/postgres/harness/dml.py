"""Authenticated psql and libpq fixtures for catalog and DML comparisons."""
import os
import sys
import tempfile
from pathlib import Path

from psycopg import pq

from . import local
from .extended import check
from .sql import local_dsn, observe


def expect(conn, sql, result, state="IDLE"):
    observed = observe(conn, sql)
    check(sql, observed, dict(sql=sql, results=[result], state=state))
    return observed


def select(conn, sql, fields, rows, state="IDLE"):
    return expect(conn, sql, dict(tag=f"SELECT {len(rows)}", fields=fields, rows=rows), state)


def count(value):
    return dict(tag="SELECT 1", fields=[["count", 20, -1]], rows=[[str(value)]])


def reject_change(stage, changed, expected):
    try:
        check(stage, changed, expected)
    except AssertionError:
        return
    raise AssertionError(("missed mutation", stage))


def connect(dsn):
    conn = pq.PGconn.connect(dsn.encode())
    check("connected", conn.status, pq.ConnStatus.OK)
    check("psql target", (conn.host, conn.user, conn.db), (b"127.0.0.1", b"postgres", b"main"))
    check("SCRAM required", os.environ.get("PGREQUIREAUTH"), "scram-sha-256")
    check("password authentication", conn.used_password, True)
    return conn


def run(workload):
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, local.configured(Path(tmp)):
        root = Path(tmp)
        port = local.free_port()
        if len(sys.argv) == 1:
            server = local.postgres_reference(root, port)
        else:
            executable, = sys.argv[1:]
            data = root / "data"
            data.mkdir(mode=0o700)
            server = local.running(executable, data, port)
        with server:
            workload(local_dsn(local.HOST, port))
