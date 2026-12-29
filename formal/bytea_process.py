"""Run bytea acceptance on PostgreSQL 18.7 and the authenticated local server."""
from pathlib import Path
import runpy
import sys
import tempfile

import psycopg
from psycopg import pq

local = runpy.run_path(str(Path(__file__).with_name("local_process.py")))
client = local["client"]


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


DATA = [b"\0\xff", None, b"", bytes(range(256)), b"\0A", b"A\\\xff"]


def readback(conn):
    for mode in (0, 1):
        rows = conn.pgconn.exec_params(b"SELECT data FROM blobs ORDER BY k", None, result_format=mode)
        check("ordered rows", b"SELECT 6", rows.command_status)
        expected = [[value if mode or value is None else b"\\x" + value.hex().encode()] for value in DATA]
        check("ordered bytea", expected, values(rows, [(b"data", 17, -1, mode)]))
    row = conn.pgconn.exec_params(b"SELECT data FROM blobs WHERE data=$1", [b"\0\xff"], [17], [1], 1)
    check("binary index lookup", [[b"\0\xff"]], values(row, [(b"data", 17, -1, 1)]))


def exercise(conn):
    command(conn, "CREATE TABLE blobs(k bigint PRIMARY KEY, data bytea)", "CREATE TABLE")
    rows = conn.pgconn.exec_(b"""SELECT a.atttypid, a.attcollation, t.typname,
        pg_catalog.format_type(a.atttypid,a.atttypmod)
        FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid
        JOIN pg_catalog.pg_type t ON a.atttypid=t.oid WHERE c.relname='blobs' AND a.attname='data'""")
    check("bytea catalog", [[b"17", b"0", b"bytea", b"bytea"]],
          values(rows, [(b"atttypid", 26, 4, 0), (b"attcollation", 26, 4, 0),
                        (b"typname", 19, 64, 0), (b"format_type", 25, -1, 0)]))
    stmt = b"INSERT INTO blobs VALUES($1,$2) RETURNING data"
    pg = conn.pgconn
    check("prepare", pq.ExecStatus.COMMAND_OK, pg.prepare(b"write", stmt).status)
    desc = pg.describe_prepared(b"write")
    check("inference", [20, 17], [desc.param_type(i) for i in range(desc.nparams)])
    for k, val in enumerate(DATA[:4]):
        result = pg.exec_prepared(b"write", [str(k).encode(), val], [0, 1], 1)
        check("write", b"INSERT 0 1", result.command_status)
        check("returning", [[val]], values(result, [(b"data", 17, -1, 1)]))
    sql = "INSERT INTO blobs VALUES (4,$1)"
    for bad in [br"\x0", br"\x0 1", br"\xGG", br"\400", br"\q", b"\\"]:
        command(conn, sql, "22023" if bad.startswith(br"\x") else "22P02", params=[bad], types=[17], formats=[0])
    command(conn, sql, "42804", params=[b"text"], types=[25])
    command(conn, sql, "INSERT 0 1", params=[br"\x00 41"], types=[17])
    command(conn, r"INSERT INTO blobs VALUES (5,'A\\\377')", "INSERT 0 1")
    command(conn, "CREATE INDEX by_data ON blobs(data)", "CREATE INDEX")
    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    command(conn, r"UPDATE blobs SET data='\x01' WHERE k=0", "UPDATE 1", state="INTRANS")
    command(conn, "ROLLBACK", "ROLLBACK")
    command(conn, "CREATE TABLE binary_keys(b bytea PRIMARY KEY)", "CREATE TABLE")
    command(conn, r"INSERT INTO binary_keys VALUES ('\xff'),(''),('\x00')", "INSERT 0 3")
    command(conn, r"INSERT INTO binary_keys VALUES ('\377')", "23505")
    check("bytewise order", [[br"\x"], [br"\x00"], [br"\xff"]],
          values(command(conn, "SELECT b FROM binary_keys ORDER BY b", "SELECT 3"), [(b"b", 17, -1, 0)]))
    readback(conn)


def run(executable, workload, recovered):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        local["configure"](root)
        port = local["free_port"]()
        with local["postgres_reference"](root, port):
            dsn = client["local_dsn"](local["HOST"], port)
            with psycopg.connect(dsn, autocommit=True) as reference:
                workload(reference)
            with psycopg.connect(dsn, autocommit=True) as fresh:
                recovered(fresh)
        print("PostgreSQL 18.7 matched", flush=True)
        if executable is None:
            return
        for action in (workload, recovered):
            with local["running"](executable, root / "db", local["free_port"]()) as (_, conn):
                action(conn)
        print("Blood matched before and after restart")


if __name__ == "__main__":
    run(sys.argv[1], exercise, readback)
