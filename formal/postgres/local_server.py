"""M6 local clients. Run against a disposable, empty main database only.

The reference owns a private PostgreSQL process. A product harness supplies
its already listening endpoint to check_server() and owns its lifetime.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile

import psycopg
from psycopg import pq

HERE = Path(__file__).resolve().parent
compat = runpy.run_path(str(HERE / "compat.py"))
observe = compat["observe"]

# Keep the psql input identical to the M5 demonstration, including the
# deliberately failing batch. The second CREATE proves the first rolled back.
DEMO = [case["sql"] for case in map(json.loads, (HERE / "direct_sql.jsonl").read_text().splitlines())
        if case["branch"] == "demo_main" and case["sql"].startswith("CREATE TABLE")]
BAD_SEED, SEED = DEMO
SELECT = "SELECT * FROM items ORDER BY id"
DUPLICATE = {"error": "23505", "schema_name": "public", "table_name": "items",
             "constraint_name": "items_pkey"}
BASE = {"tag": "SELECT 2", "fields": [["id", 20, -1], ["label", 25, -1]],
        "rows": [["1", "base"], ["2", "keep"]]}
COMMITTED = dict(BASE, rows=[["1", "固"], ["2", "keep"]])
PRIVATE = dict(COMMITTED, tag="SELECT 3", rows=[*COMMITTED["rows"], ["3", "private"]])

# Every entry is one Simple Query message on the same connection.
QUERIES = [
    ("empty", "", [{"empty": True}], "IDLE"),
    ("comment", " -- comment", [{"empty": True}], "IDLE"),
    ("values", "CREATE TABLE t(k bigint PRIMARY KEY,v text); "
     "INSERT INTO t VALUES(1,''),(2,NULL),(3,'猫'); SELECT * FROM t ORDER BY k",
     [{"tag": "CREATE TABLE"}, {"tag": "INSERT 0 3"},
      {"tag": "SELECT 3", "fields": [["k", 20, -1], ["v", 25, -1]],
       "rows": [["1", ""], ["2", None], ["3", "猫"]]}], "IDLE"),
    ("parse", "BEGIN; INSERT INTO items VALUES (3,'日'); SELCT 1",
     [{"error": "42601", "statement_position": "42"}], "IDLE"),
    ("after parse", SELECT, [BASE], "IDLE"),
    ("implicit", "INSERT INTO items VALUES(3,'tmp'); INSERT INTO items VALUES(2,'dup'); "
     "DELETE FROM items", [{"tag": "INSERT 0 1"}, DUPLICATE], "IDLE"),
    ("after implicit", SELECT, [BASE], "IDLE"),
    ("commit", "BEGIN; UPDATE items SET label='固' WHERE id=1; COMMIT; "
     "INSERT INTO items VALUES(2,'dup')",
     [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}, {"tag": "COMMIT"}, DUPLICATE], "IDLE"),
    ("after commit", SELECT, [COMMITTED], "IDLE"),
    ("begin", "BEGIN; INSERT INTO items VALUES(3,'private')",
     [{"tag": "BEGIN"}, {"tag": "INSERT 0 1"}], "INTRANS"),
    ("failed", "INSERT INTO items VALUES(1,'dup')", [DUPLICATE], "INERROR"),
    ("blocked", SELECT, [{"error": "25P02"}], "INERROR"),
    ("rollback", "ROLLBACK", [{"tag": "ROLLBACK"}], "IDLE"),
    ("after rollback", SELECT, [COMMITTED], "IDLE"),
    ("uncommitted", "BEGIN; INSERT INTO items VALUES(3,'private')",
     [{"tag": "BEGIN"}, {"tag": "INSERT 0 1"}], "INTRANS"),
    ("before disconnect", SELECT, [PRIVATE], "INTRANS"),
]


def psql(dsn, sql):
    result = subprocess.run(["psql", "-XAt", "-w", "-v", "ON_ERROR_STOP=1",
                             "-v", "VERBOSITY=sqlstate", "-d", dsn, "-c", sql],
                            capture_output=True, env=dict(os.environ, LC_ALL="C"), timeout=10)
    return result.returncode, result.stdout, result.stderr


def verify(transcript):
    def check(stage, expected):
        observed = transcript[stage]
        if observed != expected:
            raise AssertionError((stage, expected, observed))

    check("psql duplicate", (1, b"CREATE TABLE\nCREATE INDEX\n", b"ERROR:  23505\n"))
    check("psql seed", (0, b"CREATE TABLE\nCREATE INDEX\nINSERT 0 2\n", b""))
    check("psql read", (0, b"1|base\n2|keep\n", b""))
    check("startup", (30000, b"UTF8", True, pq.TransactionStatus.IDLE))
    for stage, sql, results, state in QUERIES:
        check(stage, dict(sql=sql, results=results, state=state))
    check("reconnect", (0, "1|固\n2|keep\n".encode(), b""))


def check_server(host, port, *, user="postgres", dbname="main"):
    """Check a fresh server, leaving the committed prefix for a restart probe."""
    dsn = psycopg.conninfo.make_conninfo(
        host=host, port=port, user=user, dbname=dbname, connect_timeout=5,
        sslmode="disable", gssencmode="disable", client_encoding="UTF8", max_protocol_version="3.0")
    transcript = {
        "psql duplicate": psql(dsn, BAD_SEED),
        "psql seed": psql(dsn, SEED),
        "psql read": psql(dsn, SELECT),
    }

    conn = pq.PGconn.connect(dsn.encode())
    try:
        if conn.status != pq.ConnStatus.OK:
            raise RuntimeError(conn.error_message)
        transcript["startup"] = (conn.full_protocol_version, conn.parameter_status(b"client_encoding"),
                                 conn.backend_pid > 0, conn.transaction_status)
        for stage, sql, _, _ in QUERIES:
            transcript[stage] = observe(conn, sql)
    finally:
        # Finish with an open transaction. A psycopg connection context
        # manager would issue COMMIT on normal exit and hide this boundary.
        conn.finish()
    transcript["reconnect"] = psql(dsn, SELECT)
    verify(transcript)
    return transcript


def controls(transcript):
    detected = 0

    def reject(stage, changed):
        nonlocal detected
        try:
            verify({**transcript, stage: changed})
        except AssertionError as exc:
            if exc.args != ((stage, transcript[stage], changed),):
                raise
            detected += 1
        else:
            raise AssertionError(f"missed mutation: {stage}")

    reject("psql seed", (0, b"CREATE TABLE\nCREATE INDEX\n", b""))
    reject("startup", (30000, b"UTF8", False, pq.TransactionStatus.IDLE))
    reject("empty", dict(transcript["empty"], results=[]))
    values = deepcopy(transcript["values"])
    values["results"][-1]["rows"][1][1] = ""
    reject("values", values)
    reject("parse", dict(transcript["parse"], results=[{"error": "42601", "statement_position": "44"}]))
    commit = deepcopy(transcript["commit"])
    del commit["results"][2]
    reject("commit", commit)
    reject("after commit", transcript["after implicit"])
    reject("failed", dict(transcript["failed"], state="IDLE"))
    reject("blocked", dict(transcript["blocked"], results=[{"error": "23505"}]))
    reject("rollback", dict(transcript["rollback"], state="INERROR"))
    reject("reconnect", (0, "1|固\n2|keep\n3|private\n".encode(), b""))
    return detected


if __name__ == "__main__":
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, compat["endpoint"](Path(tmp) / "ref") as dsn:
        with psycopg.connect(dsn, autocommit=True) as admin:
            admin.execute("CREATE DATABASE main")
            transcript = check_server(admin.info.host, admin.info.port)
        detected = controls(transcript)
    print(f"M6 PostgreSQL 18.7: 4 psql calls, {len(QUERIES)} Simple Queries and {detected} negative controls.")
