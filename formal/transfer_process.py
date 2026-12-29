"""Run the COPY, pool reset and key ordering reference against both servers.

Each method of the unmodified PostgreSQL reference runs on PostgreSQL 18.7 and
on the release server, before and after a SIGKILL. A second schedule streams
rows into permanent tables on both servers. It compares every observation,
including the exported bytes after recovery.
"""
from contextlib import closing
from io import StringIO
import os
from pathlib import Path
import runpy
import socket
from struct import pack
import sys
import tempfile
import time
import unittest

import psycopg
from psycopg import pq

HERE = Path(__file__).resolve().parent
reference = runpy.run_path(str(HERE / "postgres/transfer.py"))
local = runpy.run_path(str(HERE / "local_process.py"))
METHODS = ["test_abandoned", "test_binary", "test_binary_copydone", "test_csv", "test_keys", "test_pool",
           "test_savepoint"]
COLUMNS = "k,n,f,b,j,a,t,at"
CREATE = """CREATE TABLE incoming(k int PRIMARY KEY, n numeric(8,2), f float8, b bytea, j jsonb, a int[],
    t text NOT NULL DEFAULT 'unset', at timestamptz, CONSTRAINT small CHECK (n < 1000))"""
TEXT = ('1\t1.005\t0.1\t\\\\x00ff\t{"b": [1, null], "a": "\\\\u65e5"}\t[0:1]={3,NULL}\ttab\\tline\\nback\\\\slash 日本\t'
        '2024-02-29 12:00:00+09\n2\t\\N\t-Infinity\t\\\\x\t\\N\t{}\t\t\\N\n').encode()
CSV = ('k;t;b\n3;"semi;colon ""quoted""\r\nsecond line";\n4;"";"\\x00"\n5;" padded ";\\xff\n').encode()
SIGNATURE = b"PGCOPY\n\xff\r\n\x00" + pack("!II", 0, 0)
BINARY = SIGNATURE + pack("!hiiiiiii", 3, 4, 6, -1, 0, 4, 2, 0) + pack("!h", -1)


def check(stage, expected, actual):
    if expected != actual:
        raise AssertionError((stage, expected, actual))


def methods(dsn):
    """Point the reference at one server without changing its assertions."""
    class Case(reference["Reference"]):
        def connection(self):
            conn = psycopg.connect(dsn, autocommit=True, prepare_threshold=None)
            self.addCleanup(conn.close)
            return conn

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Case)
    discovered = sorted(test._testMethodName for test in suite)
    check("reference methods", [], sorted(set(METHODS) - set(discovered)))
    log = StringIO()
    result = unittest.TextTestRunner(stream=log, verbosity=2).run(suite)
    check(log.getvalue(), (len(discovered), 0, 0, 0, True),
          (result.testsRun, len(result.skipped), len(result.expectedFailures),
           len(result.unexpectedSuccesses), result.wasSuccessful()))
    return len(discovered)


def outcome(pg):
    """The final status of the current command and the session state after it."""
    codes = []
    while result := pg.get_result():
        code = result.error_field(pq.DiagnosticField.SQLSTATE) or result.command_status
        codes.append(code.decode())
        if result.status in (pq.ExecStatus.COPY_IN, pq.ExecStatus.COPY_OUT):
            break
    return *codes, pq.TransactionStatus(pg.transaction_status).name


def begin(pg, sql, extended):
    if extended:
        check(sql, pq.ExecStatus.COMMAND_OK, pg.prepare(b"copying", sql.encode()).status)
        pg.send_query_prepared(b"copying", None)
    else:
        pg.send_query(sql.encode())
    result = pg.get_result()
    formats = [result.fformat(i) for i in range(result.nfields)]
    return result, (pq.ExecStatus(result.status).name, formats)


def close_statement(pg, extended):
    if extended and pg.transaction_status != pq.TransactionStatus.INERROR:
        pg.exec_(b"DEALLOCATE copying")


def send(conn, sql, data, *, chunk=1, extended=False, abandon=None):
    pg = conn.pgconn
    result, opened = begin(pg, sql, extended)
    if result.status != pq.ExecStatus.COPY_IN:
        failure = (result.error_field(pq.DiagnosticField.SQLSTATE) or b"").decode()
        return opened, failure, outcome(pg)
    for at in range(0, len(data), chunk):
        pg.put_copy_data(data[at:at + chunk])
    pg.put_copy_end(abandon)
    ending = outcome(pg)
    close_statement(pg, extended)
    return opened, ending


def receive(conn, sql, *, extended=False):
    pg = conn.pgconn
    result, opened = begin(pg, sql, extended)
    if result.status != pq.ExecStatus.COPY_OUT:
        failure = (result.error_field(pq.DiagnosticField.SQLSTATE) or b"").decode()
        return opened, failure, outcome(pg)
    data = []
    while (part := pg.get_copy_data(0))[0] > 0:
        data.append(bytes(part[1]))
    ending = outcome(pg)
    close_statement(pg, extended)
    return opened, b"".join(data), ending


def run(conn, sql):
    result = conn.pgconn.exec_(sql.encode())
    code = (result.error_field(pq.DiagnosticField.SQLSTATE) or result.command_status).decode()
    rows = [[result.get_value(i, j) for j in range(result.nfields)] for i in range(result.ntuples)]
    return code, rows, conn.info.transaction_status.name


def exports(conn):
    """Everything a client can read back, in every format and both protocols."""
    seen = [run(conn, "SELECT * FROM incoming ORDER BY k"), run(conn, "SELECT * FROM lines ORDER BY k,parent")]
    for options in ("", "(FORMAT csv, HEADER, NULL 'none', DELIMITER ';')", "(FORMAT binary)"):
        for extended in (False, True):
            seen.append(receive(conn, f"COPY (SELECT * FROM incoming ORDER BY k) TO STDOUT {options}", extended=extended))
    seen.append(receive(conn, "COPY lines(parent,k) TO STDOUT (FORMAT csv, DELIMITER '|', NULL 'none')"))
    return seen


def dropped(conn, dsn, sql, data):
    """Lose the connection in the middle of a stream, without CopyDone."""
    with closing(psycopg.connect(dsn, autocommit=True)) as other:
        other.execute("BEGIN")
        other.execute("INSERT INTO incoming(k) VALUES (90)")
        pg = other.pgconn
        begin(pg, sql, False)
        pg.put_copy_data(data)
        pg.flush()
        with socket.socket(fileno=os.dup(pg.socket)) as peer:
            peer.shutdown(socket.SHUT_RDWR)
    # The key is free once the server has rolled that transaction back.
    return run(conn, "INSERT INTO incoming(k) VALUES (90)"), run(conn, "DELETE FROM incoming WHERE k=90"), run(conn, "SELECT count(*) FROM incoming")


def load(conn, dsn):
    """Fill permanent tables through every input path and failure."""
    seen = [run(conn, CREATE), run(conn, "CREATE TABLE lines(k bigint PRIMARY KEY, parent int REFERENCES incoming(k))")]
    count = "SELECT count(*), min(k), max(k) FROM incoming"
    seen += [send(conn, "COPY incoming FROM STDIN", TEXT),
             send(conn, "COPY incoming(k,t,b) FROM STDIN (FORMAT csv, HEADER, DELIMITER ';')", CSV, chunk=3, extended=True),
             send(conn, "COPY incoming(k,b,a) FROM STDIN (FORMAT binary)", SIGNATURE + pack("!hiii", 3, 4, 6, -1)
                  + pack("!i", -1) + pack("!h", -1)),
             send(conn, "COPY lines FROM STDIN (FORMAT csv)", b"".join(b"%d,%d\n" % (i, i % 5 + 1) for i in range(2000)),
                  chunk=701), run(conn, count)]
    late = b"".join(b"%d\tlate\n" % i for i in range(100, 400))
    # Each failure follows accepted rows. None of those rows may remain.
    for line in (b"1\tduplicate\n", b"x\tnot a number\n", b"500\n", b"500\ttoo\tmany\n", b"\\N\tno key\n", b"500\t\\N\n",
                 b"500\t\xff\n"):
        seen += [send(conn, "COPY incoming(k,t) FROM STDIN", late + line, chunk=997), run(conn, count)]
    seen += [send(conn, "COPY incoming(k,n) FROM STDIN", b"500\t1000\n"), send(conn, "COPY lines FROM STDIN", b"5000\t77\n"),
             send(conn, "COPY incoming(k,t) FROM STDIN", late, chunk=100, abandon=b"stop"),
             send(conn, "COPY incoming(k,t) FROM STDIN (FORMAT csv)", b'500,"open'),
             send(conn, "COPY incoming(k) FROM STDIN (FORMAT binary)", BINARY),
             send(conn, "COPY incoming(k,k) FROM STDIN", b""), send(conn, "COPY incoming(absent) FROM STDIN", b""),
             send(conn, "COPY absent FROM STDIN", b""), receive(conn, "COPY absent TO STDOUT"),
             dropped(conn, dsn, "COPY incoming(k,t) FROM STDIN", late), run(conn, count)]
    # A failed COPY keeps the block unusable until it returns to a savepoint.
    seen += [run(conn, "BEGIN"), send(conn, "COPY incoming(k,t) FROM STDIN", b"7\tkept\n"), run(conn, "SAVEPOINT s"),
             send(conn, "COPY incoming(k,t) FROM STDIN", late + b"7\tagain\n", chunk=4096), run(conn, "SELECT 1"),
             send(conn, "COPY incoming(k,t) FROM STDIN", b""), run(conn, "ROLLBACK TO s"), run(conn, count),
             send(conn, "COPY incoming(k,t) FROM STDIN", b"8\talso kept\n", extended=True), run(conn, "COMMIT"),
             run(conn, "BEGIN READ ONLY"), send(conn, "COPY incoming(k) FROM STDIN", b""), run(conn, "ROLLBACK")]
    seen += [run(conn, "TRUNCATE incoming"), run(conn, "TRUNCATE TABLE incoming RESTRICT"), run(conn, "BEGIN"),
             run(conn, "TRUNCATE incoming CASCADE"), run(conn, "SELECT count(*) FROM lines"), run(conn, "ROLLBACK"),
             run(conn, "SELECT count(*) FROM lines"), run(conn, "TRUNCATE lines"),
             send(conn, "COPY lines(parent,k) FROM STDIN (NULL 'none')", b"1\t10\nnone\t11\n")]
    return seen + exports(conn)


def recovered(conn, before):
    """Compare the reopened tables with the last reply, then keep writing."""
    after = exports(conn)
    check("contents after restart", before[-len(after):], after)
    binary = receive(conn, "COPY incoming TO STDOUT (FORMAT binary)")[1]
    seen = [run(conn, "CREATE TABLE again(k int PRIMARY KEY, n numeric, f float8, b bytea, j jsonb, a int[], t text, at timestamptz)"),
            send(conn, "COPY again FROM STDIN (FORMAT binary)", binary, chunk=5),
            run(conn, "SELECT count(*) FROM again x JOIN incoming y ON x.k=y.k AND x.t=y.t"),
            receive(conn, "COPY (SELECT * FROM again ORDER BY k) TO STDOUT (FORMAT binary)"),
            send(conn, "COPY incoming(k) FROM STDIN", b"1\n"), send(conn, "COPY incoming(k) FROM STDIN", b"9\n"),
            run(conn, "TRUNCATE again, lines"), run(conn, "SELECT count(*) FROM again")]
    return after + seen + exports(conn)


def controls(expected):
    """A lost row, a changed code and a swapped format must each be noticed."""
    places = {type(value): i for i, value in enumerate(expected) if value}
    for i in {*places.values(), len(expected) - 1}:
        try:
            check("control", expected, [*expected[:i], ("altered",), *expected[i + 1:]])
        except AssertionError:
            continue
        raise AssertionError(("missed mutation", i))


def main(executable=None):
    started = time.monotonic()
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        local["configure"](root)
        port = local["free_port"]()
        with local["postgres_reference"](root, port):
            dsn = local["client"]["local_dsn"](local["HOST"], port)
            count = methods(dsn)
            with psycopg.connect(dsn, autocommit=True) as conn:
                first = load(conn, dsn)
            with psycopg.connect(dsn, autocommit=True) as conn:
                second = recovered(conn, first)
        controls(first)
        print(f"PostgreSQL 18.7: {count} reference methods and {len(first) + len(second)} stream observations.", flush=True)
        if executable is None:
            return
        for stage in ("before", "after"):
            port = local["free_port"]()
            dsn = local["client"]["local_dsn"](local["HOST"], port)
            with local["running"](executable, root / "db", port) as (proc, conn):
                check("method count", count, methods(dsn))
                actual = load(conn, dsn) if stage == "before" else recovered(conn, first)
                expected = first if stage == "before" else second
                for i, (want, got) in enumerate(zip(expected, actual, strict=True)):
                    check((stage, i), want, got)
                proc.kill()
        print(f"Blood: {count} reference methods before and after SIGKILL, "
              f"{len(first) + len(second)} stream observations matched ({time.monotonic() - started:.1f}s).")


if __name__ == "__main__":
    main(*sys.argv[1:])
