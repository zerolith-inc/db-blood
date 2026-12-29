"""M6 local clients. Run against a disposable, empty main database only.

The reference owns a private PostgreSQL process. A product harness supplies
its already listening endpoint to check_server() and owns its lifetime.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
import re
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


CLIENT_SCRIPT = r"""CREATE TABLE notes (id bigint PRIMARY KEY, body text NOT NULL);
CREATE INDEX notes_body ON notes(body);
INSERT INTO notes VALUES (2,'keep');
INSERT INTO notes VALUES ($1,$2)
\bind 1 '猫 夕'
\g
SELECT * FROM notes WHERE id=$1
\bind 1
\g
BEGIN;
UPDATE notes SET body=$1 WHERE id=$2
\bind '次' 1
\g
SAVEPOINT s;
\set ON_ERROR_STOP off
INSERT INTO notes VALUES ($1,$2)
\bind 1 'duplicate'
\g
\echo duplicate :SQLSTATE
\set ON_ERROR_STOP on
ROLLBACK TO s;
COMMIT;
"""
CLIENT_READBACK = r"""SELECT * FROM notes ORDER BY id;
\t off
\set ECHO_HIDDEN on
\d public.notes
\t on
DELETE FROM notes WHERE id=$1 RETURNING *
\bind 1
\g
SELECT count(*) FROM notes;
SELECT * FROM notes ORDER BY id;
"""
CLIENT_OUTPUT = """CREATE TABLE
CREATE INDEX
INSERT 0 1
INSERT 0 1
1|猫 夕
BEGIN
UPDATE 1
SAVEPOINT
duplicate 23505
ROLLBACK
COMMIT
""".encode()
READBACK_OUTPUT = """1|次
2|keep
Table "public.notes"
Column|Type|Collation|Nullable|Default
id|bigint||not null|
body|text||not null|
Indexes:
    "notes_pkey" PRIMARY KEY, btree (id)
    "notes_body" btree (body)
1|次
DELETE 1
1
2|keep
""".encode()


def psql(dsn, sql, *, script=False):
    result = subprocess.run(["psql", "-XAt", "-w", "-v", "ON_ERROR_STOP=1",
                             "-v", "VERBOSITY=sqlstate", "-d", dsn, *([] if script else ["-c", sql])],
                            input=sql.encode() if script else None, capture_output=True, env=dict(os.environ, LC_ALL="C"), timeout=10)
    return result.returncode, result.stdout, result.stderr


def verify_client(write, read):
    # psql emits its catalog SQL with ECHO_HIDDEN. Only the generated OID
    # of public.notes varies. Preserve every reference to that same OID.
    code, stdout, stderr = read
    hidden = re.compile(rb"/\*+ QUERY \*+/\n(.*?)/\*+/\n\n", re.S)
    statements = hidden.findall(stdout)
    queries = b"".join(statements)
    ids = set(re.findall(rb"'([0-9]+)'", queries))
    if len(ids) != 1 or int(next(iter(ids))) == 0:
        raise AssertionError(("notes OID", ids))
    oid = ids.pop()
    normalized = queries.replace(b"'" + oid + b"'", b"'<notes>'")
    if normalized != (HERE / "describe_notes.sql").read_bytes():
        raise AssertionError(("psql catalog queries", queries))
    actual = write, (code, hidden.sub(b"", stdout), stderr)
    expected = (0, CLIENT_OUTPUT, b"ERROR:  23505\n"), (0, READBACK_OUTPUT, b"")
    if actual != expected:
        raise AssertionError(("psql client", expected, actual))
    return statements, oid.decode()


def check_client(dsn):
    write = psql(dsn, CLIENT_SCRIPT, script=True)
    # Require the updated value to survive the session that committed it.
    read = psql(dsn, CLIENT_READBACK, script=True)
    description = verify_client(write, read)
    client_controls(write, read)
    return description


def client_controls(write, read):
    code, output, stderr = read
    for changed, expected in [
        (output.replace(b"2|keep\n", b""), "psql client"),
        (output.replace(b"notes_body", b"wrong_index"), "psql client"),
        (output.replace(b"pg_catalog.pg_class", b"pg_catalog.pg_type"), "psql catalog queries"),
    ]:
        try:
            verify_client(write, (code, changed, stderr))
        except AssertionError as exc:
            if exc.args[0][0] != expected:
                raise
        else:
            raise AssertionError(("missed psql mutation", expected))


def verify(transcript):
    stages = [stage for stage, *_ in QUERIES]
    if len(set(stages)) != 16 or list(transcript) != [
        "psql duplicate", "psql seed", "psql read", "startup", *stages, "reconnect", "reuse"
    ]:
        raise AssertionError("missing, repeated or out-of-order observations")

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
    check("reuse", (0, b"BEGIN\nINSERT 0 1\nROLLBACK\n", b""))
    check("reconnect", (0, "1|固\n2|keep\n".encode(), b""))


def local_dsn(host, port, user="postgres", dbname="main"):
    return psycopg.conninfo.make_conninfo(
        host=host, port=port, user=user, dbname=dbname, connect_timeout=5,
        sslmode="disable", gssencmode="disable", client_encoding="UTF8", max_protocol_version="3.0")


def check_server(host, port, *, user="postgres", dbname="main"):
    """Check a fresh server, leaving the committed prefix for a restart probe."""
    version = subprocess.check_output(["psql", "--version"], env=dict(os.environ, LC_ALL="C"), timeout=5)
    if version.strip() != b"psql (PostgreSQL) 18.7":
        raise RuntimeError(f"unexpected psql client: {version!r}")
    dsn = local_dsn(host, port, user, dbname)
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
    transcript["reuse"] = psql(dsn, "BEGIN; INSERT INTO items VALUES(3,'retry'); ROLLBACK")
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
    reject("reuse", (1, b"BEGIN\n", b"ERROR:  55P03\n"))
    return detected


def reference(dsn):
    with psycopg.connect(dsn, autocommit=True) as admin:
        if admin.info.server_version != 180007:
            raise RuntimeError("expected PostgreSQL 18.7")
        admin.execute("CREATE DATABASE main")
        try:
            transcript = check_server(admin.info.host, admin.info.port)
            client = local_dsn(admin.info.host, admin.info.port)
            check_client(client)
            detected = controls(transcript)
            wire = runpy.run_path(str(HERE / "simple_frames.py"))
            wire["check_negotiation"](admin.info.host, admin.info.port, "3.2")
            frames = wire["check_connection"](pq.PGconn.connect(client.encode()))
            rejected = wire["controls"](frames)
        finally:
            admin.execute("DROP DATABASE main")
    print(f"M6 PostgreSQL 18.7: 5 psql calls, {len(QUERIES)} Simple Queries and {detected} negative controls.")
    print(f"M6 PostgreSQL 18.7: {len(frames)} Simple Queries on one socket, {rejected} mutations rejected.")
    print("psql catalog: 11 queries, 3 mutations rejected.")
    print("psql 18.7: bound CRUD, savepoint recovery and table description matched.")


if __name__ == "__main__":
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    if socket := os.environ.get("ZDB_REFERENCE_SOCKET"):
        reference(psycopg.conninfo.make_conninfo(host=socket, port=5432, user="postgres",
                                                 dbname="postgres", connect_timeout=3))
    else:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, compat["endpoint"](Path(tmp) / "ref") as dsn:
            reference(dsn)
