"""Shared PostgreSQL results, assertions and client commands."""
import os
import select
import subprocess
import time
import unittest

import psycopg
from psycopg import pq


def response(result):
    if result.status == pq.ExecStatus.EMPTY_QUERY:
        return {"empty": True}
    if result.status == pq.ExecStatus.FATAL_ERROR:
        fields = pq.DiagnosticField
        error = {"error": result.error_field(fields.SQLSTATE).decode()}
        for field in (fields.STATEMENT_POSITION, fields.SCHEMA_NAME, fields.TABLE_NAME,
                      fields.COLUMN_NAME, fields.DATATYPE_NAME, fields.CONSTRAINT_NAME):
            value = result.error_field(field)
            if value is not None:
                error[field.name.lower()] = value.decode()
        return error
    if result.status not in (pq.ExecStatus.COMMAND_OK, pq.ExecStatus.TUPLES_OK):
        raise RuntimeError(result.error_message)
    out = {"tag": result.command_status.decode()}
    if result.status == pq.ExecStatus.TUPLES_OK:
        out["fields"] = [
            [result.fname(i).decode(), result.ftype(i), result.fmod(i)]
            for i in range(result.nfields)
        ]
        out["rows"] = [
            [None if (v := result.get_value(row, col)) is None else v.decode()
             for col in range(result.nfields)]
            for row in range(result.ntuples)
        ]
    return out


def observe(conn, sql, *, origins=False):
    conn.send_query(sql.encode())
    results = []
    while (result := conn.get_result()) is not None:
        item = response(result)
        if origins and "fields" in item:
            item["origins"] = [[result.ftable(i), result.ftablecol(i)] for i in range(result.nfields)]
        results.append(item)
    return {"sql": sql, "results": results, "state": pq.TransactionStatus(conn.transaction_status).name}


def scans(plan, relation):
    if plan.get("Relation Name") == relation:
        yield plan["Node Type"], plan.get("Index Name"), plan["Actual Loops"]
    for child in plan.get("Plans", []):
        yield from scans(child, relation)


def checked_paths(conn, sql, relation, index, stage):
    for sequential in (True, False):
        conn.execute("SET LOCAL enable_seqscan = " + ("on" if sequential else "off"))
        conn.execute("SET LOCAL enable_indexscan = " + ("off" if sequential else "on"))
        plan = conn.execute("EXPLAIN (ANALYZE, COSTS OFF, FORMAT JSON) " + sql).fetchone()[0][0]
        required = ("Seq Scan", None, 1) if sequential else ("Index Scan", index, 1)
        if list(scans(plan["Plan"], relation)) != [required]:
            raise AssertionError((stage, sql, required, plan))
        yield required


def psql(dsn, sql, *, script=False):
    result = subprocess.run(["psql", "-XAt", "-w", "-v", "ON_ERROR_STOP=1",
                             "-v", "VERBOSITY=sqlstate", "-d", dsn, *([] if script else ["-c", sql])],
                            input=sql.encode() if script else None, capture_output=True, env=dict(os.environ, LC_ALL="C"), timeout=10)
    return result.returncode, result.stdout, result.stderr


def local_dsn(host, port, user="postgres", dbname="main"):
    return psycopg.conninfo.make_conninfo(
        host=host, port=port, user=user, dbname=dbname, connect_timeout=5,
        sslmode="disable", gssencmode="disable", client_encoding="UTF8", max_protocol_version="3.0")


def query(conn, sql, results, state="IDLE"):
    actual = observe(conn.pgconn, sql)
    expected = dict(sql=sql, results=results, state=state)
    if actual != expected:
        raise AssertionError(("local SQL", expected, actual))


def check(stage, expected, actual):
    if expected != actual:
        raise AssertionError((stage, expected, actual))


def command(conn, sql, tag, *, params=None, types=None, formats=None, state="IDLE"):
    result = conn.pgconn.exec_params(sql.encode(), params, types, formats)
    error = result.error_field(pq.DiagnosticField.SQLSTATE)
    check(sql, (tag, state), ((error or result.command_status).decode(), conn.info.transaction_status.name))
    return result


def values(result, columns):
    check("fields", columns, [(result.fname(i), result.ftype(i), result.fsize(i), result.fformat(i))
                              for i in range(result.nfields)])
    return [[result.get_value(i, j) for j in range(result.nfields)] for i in range(result.ntuples)]


def next_result(conn, deadline, failure):
    while conn.pgconn.is_busy():
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([conn.pgconn.socket], [], [], remaining)[0]:
            raise AssertionError(failure)
        conn.pgconn.consume_input()
    return conn.pgconn.get_result()


def completion(conn, expected, state):
    deadline = time.monotonic() + 10
    results = []
    while (result := next_result(conn, deadline, "missing completion")) is not None:
        results.append(response(result))
    if results != expected or conn.info.transaction_status.name != state:
        raise AssertionError(("completion", expected, state, results, conn.info.transaction_status.name))


TABLE_LOCK_MATRIX = {
    "ACCESS SHARE":           ".......X",
    "ROW SHARE":              "......XX",
    "ROW EXCLUSIVE":          "....XXXX",
    "SHARE UPDATE EXCLUSIVE": "...XXXXX",
    "SHARE":                  "..XX.XXX",
    "SHARE ROW EXCLUSIVE":    "..XXXXXX",
    "EXCLUSIVE":              ".XXXXXXX",
    "ACCESS EXCLUSIVE":       "XXXXXXXX",
}
ROW_LOCK_MATRIX = {
    "KEY SHARE":     "...X",
    "SHARE":         "..XX",
    "NO KEY UPDATE": ".XXX",
    "UPDATE":        "XXXX",
}


def sql_outcome(conn, sql):
    try:
        cur = conn.execute(sql)
        return cur.fetchall() if cur.description else cur.statusmessage
    except psycopg.Error as exc:
        if not exc.sqlstate:
            raise
        return exc.sqlstate


def wait_for_blocker(observer, waiter, blocker, future, *, snapshot=False, timeout=5.0):
    fn = "pg_safe_snapshot_blocking_pids" if snapshot else "pg_blocking_pids"
    stmt = f"SELECT {fn}(%s::int)"
    pid, expected = waiter.info.backend_pid, blocker.info.backend_pid
    deadline = time.monotonic() + timeout
    blockers = ()
    while time.monotonic() < deadline:
        if future.done():
            raise AssertionError(f"{pid} finished before release by {expected}: {future.result()}")
        blockers = observer.execute(stmt, (pid,)).fetchone()[0]
        if expected in blockers:
            return future
        time.sleep(0.005)
    raise AssertionError(f"Expected {pid} to wait on {expected}, last blockers {blockers}")


def expect_raises(exc_type, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc_type as exc:
        return exc
    raise AssertionError(("unexpected success", getattr(fn, "__name__", fn), args))


def check_mutations(verify, transcript, changes):
    """Require each altered stage to fail on the exact expected and observed values."""
    count = 0
    for stage, changed in changes:
        exc = expect_raises(AssertionError, verify, transcript | {stage: changed})
        if exc.args != ((stage, transcript[stage], changed),):
            raise exc
        count += 1
    return count


def expect_sqlstate(conn, sql, code):
    exc = expect_raises(psycopg.Error, conn.execute, sql)
    if exc.sqlstate != code:
        raise AssertionError((sql, exc.sqlstate, code))
    return exc


class Schedule(unittest.TestCase):
    """Isolated per-test PostgreSQL schema and accounts fixture for lock/isolation schedules."""

    def connect(self):
        return psycopg.connect(host=os.environ["ZDB_REFERENCE_SOCKET"], autocommit=True, prepare_threshold=None)

    def client(self):
        conn = self.connect()
        self.addCleanup(conn.close)
        return conn

    def accounts(self, owner, clients, name, *, timeout=False):
        schema = psycopg.sql.Identifier(name)
        owner.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(schema))

        def configure(conn):
            conn.execute(psycopg.sql.SQL("SET search_path TO {}").format(schema))
            if timeout:
                conn.execute("SET statement_timeout='10s'")
            return conn

        for conn in clients:
            configure(conn)
        owner.execute("CREATE TABLE accounts (id int PRIMARY KEY, v int NOT NULL)")
        owner.execute("INSERT INTO accounts VALUES (1,10), (2,20)")
        self.session = lambda: configure(self.client())

    def expect(self, conn, sql, expected):
        self.assertEqual(sql_outcome(conn, sql), expected)

    def begin(self, *clients):
        for conn in clients:
            conn.execute("BEGIN")
