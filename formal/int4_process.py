"""Compare ordinary integer columns on PostgreSQL 18.7 and a restarted Blood server."""
import os
from pathlib import Path
import runpy
import socket
from struct import pack
import sys

probe = runpy.run_path(str(Path(__file__).with_name("bytea_process.py")))
check, command, values, pq = (probe[k] for k in ("check", "command", "values", "pq"))
LO, HI = -(1 << 31), (1 << 31) - 1
ROWS = [(LO, HI), (-2, -1), (0, None), (1, -1), (HI, LO)]


def readback(conn):
    pg = conn.pgconn
    for fmt in (0, 1):
        result = pg.exec_params(b"SELECT id, author_id FROM books ORDER BY id", None, result_format=fmt)
        check("read", b"SELECT 5", result.command_status)
        expected = [[None if n is None else pack(">i", n) if fmt else str(n).encode()
                     for n in row] for row in ROWS]
        check("ordered rows", expected, values(result, [(b"id", 23, 4, fmt), (b"author_id", 23, 4, fmt)]))
        if not result.ftable(0):
            raise AssertionError("missing table OID")
        check("origin", (result.ftable(0), 1, 2), (result.ftable(1), result.ftablecol(0), result.ftablecol(1)))
    for bound in (LO, -1, 0, HI, None):
        expected = [[pack(">i", k)] for k, v in ROWS if v is not None and bound is not None and v >= bound]
        result = pg.exec_params(b"SELECT id FROM books WHERE author_id >= $1 ORDER BY id",
                                [None if bound is None else pack(">i", bound)], [23], [1], 1)
        check(bound, f"SELECT {len(expected)}".encode(), result.command_status)
        check(bound, expected, values(result, [(b"id", 23, 4, 1)]))
    for bound in (LO-1, HI+1, -(1 << 64), 1 << 64):
        command(conn, f"SELECT id FROM books WHERE author_id={bound}", "SELECT 0")
        command(conn, f"SELECT id FROM books WHERE author_id>={bound}", "SELECT 4" if bound < LO else "SELECT 0")
    for bound in (LO-1, HI+1, -1):
        expected = [k for k, v in ROWS if v is not None and v >= bound]
        rows = command(conn, "SELECT id FROM books WHERE author_id >= $1 ORDER BY id",
                       f"SELECT {len(expected)}", params=[pack(">q", bound)], types=[20], formats=[1])
        check("int8 bound", [[str(k).encode()] for k in expected], values(rows, [(b"id", 23, 4, 0)]))
    meta = command(conn, """SELECT a.atttypid, t.typname, pg_catalog.format_type(a.atttypid,a.atttypmod)
        FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid
        JOIN pg_catalog.pg_type t ON a.atttypid=t.oid WHERE c.relname='books' AND a.attname='author_id'""",
                   "SELECT 1")
    check("catalog", [[b"23", b"int4", b"integer"]],
          values(meta, [(b"atttypid", 26, 4, 0), (b"typname", 19, 64, 0), (b"format_type", 25, -1, 0)]))


def update_plans(conn, index_statistics=False, *, reopened=False):
    pg = conn.pgconn
    frames = probe["local"]["frames"]
    wire = frames["wire"]
    bound, closed = wire["BOUND"], wire["CLOSED"]
    overflow, miss = (b"E", [b"C22003"]), wire["complete"]("UPDATE 0")
    bad, absent = str(HI+1).encode(), b"999"
    sql = b"UPDATE planned SET i=$1 WHERE b=$2"

    def prepare(name, query=sql, types=(20, 20)):
        check(query, pq.ExecStatus.COMMAND_OK, pg.prepare(name.encode(), query, types).status)

    def cycle(name, args, *expected, formats=(), close=False, execute=True, ready=b"I"):
        request = wire["bind"]("", name, args, formats)
        if close:
            request += wire["close"](b"S", name)
        if execute:
            request += wire["execute"]("")
        with socket.socket(fileno=os.dup(pg.socket)) as sock, sock.makefile("rb") as reader:
            sock.settimeout(5)
            sock.sendall(request + wire["message"](b"S"))
            for frame in (*expected, (b"Z", ready)):
                check((name, args), frame, frames["receive"](reader))

    def warm(name, args, count=5):
        for _ in range(count):
            cycle(name, args, bound, miss)

    def check_size(table, generic):
        prepare("", f"UPDATE {table} SET i=$1 WHERE b=$2".encode())
        warm("", [b"1", None])
        cycle("", [bad, absent], *((bound, miss) if generic else (overflow,)))

    if reopened:
        check_size("populated", True)
        check_size("rolled", True)
        check_size("altered", False)
        return

    command(conn, "CREATE TABLE planned(i int, b bigint)", "CREATE TABLE")
    command(conn, "INSERT INTO planned VALUES(1,1)", "INSERT 0 1")
    prepare("reuse")
    cycle("reuse", [bad, absent], overflow)
    warm("reuse", [b"1", absent], 4)
    # Neither a failed custom plan nor Describe counts. Bind without Execute does.
    check("Describe", pq.ExecStatus.COMMAND_OK, pg.describe_prepared(b"reuse").status)
    cycle("reuse", [bad, absent], overflow)
    cycle("reuse", [b"1", absent], bound, execute=False)
    cycle("reuse", [bad, absent], bound, miss)
    cycle("reuse", [bad, b"1"], bound, overflow)
    cycle("reuse", [b"9223372036854775808", absent], overflow)
    cycle("reuse", [pack(">q", LO-1), None], bound, miss, formats=[1, 0])
    cycle("reuse", [bad, b"1"], bound, closed, overflow, close=True)
    prepare("reuse")
    cycle("reuse", [bad, absent], overflow)

    # A cheap NULL custom plan keeps the average below the generic heap
    # scan. More full scans eventually make the generic plan worthwhile.
    prepare("mixed")
    cycle("mixed", [b"1", None], bound, miss)
    warm("mixed", [b"1", absent], 4)
    cycle("mixed", [bad, absent], overflow)
    warm("mixed", [b"1", absent], 3)
    cycle("mixed", [bad, absent], bound, miss)

    hit = wire["complete"]("UPDATE 1")
    for predicate, initial, expected in [(b" WHERE b=999", miss, (bound, miss)),
                                         (b" WHERE i=$1", hit, (bound, miss)),
                                         (b" WHERE b=NULL", miss, (bound, miss)),
                                         (b"", hit, (overflow,))]:
        prepare("", b"UPDATE planned SET i=$1" + predicate, [20])
        for _ in range(5):
            cycle("", [b"1"], bound, initial)
        cycle("", [bad], *expected)

    # Index creation on an empty table leaves the default estimates in use.
    command(conn, "CREATE TABLE indexed(i int, b bigint)", "CREATE TABLE")
    command(conn, "CREATE INDEX by_b ON indexed(b)", "CREATE INDEX")
    command(conn, "CREATE TABLE keyed(i int, b bigint PRIMARY KEY)", "CREATE TABLE")
    for table, nulls, expected in [("indexed", 1, (bound, miss)), ("indexed", 2, (overflow,)),
                                    ("keyed", 3, (bound, miss)), ("keyed", 4, (overflow,))]:
        prepare("", f"UPDATE {table} SET i=$1 WHERE b=$2".encode())
        warm("", [b"1", None], nulls)
        warm("", [b"1", absent], 5-nulls)
        cycle("", [bad, absent], *expected)

    # The scan is costed before an out-of-range bound becomes a known miss.
    command(conn, "CREATE TABLE single_key(i int)", "CREATE TABLE")
    command(conn, "CREATE INDEX by_i ON single_key(i)", "CREATE INDEX")
    same = b"UPDATE single_key SET i=$1 WHERE i=$1"
    for name, value in [("high", bad), ("low", str(LO-1).encode())]:
        prepare(name, same, [20])
        warm(name, [b"1"])
        command(conn, "BEGIN", "BEGIN", state="INTRANS")
        cycle(name, [value], bound, miss, ready=b"T")
        command(conn, "COMMIT", "COMMIT")
    prepare("int4_input", same, [23])
    warm("int4_input", [b"1"])
    cycle("int4_input", [bad], overflow)
    command(conn, "CREATE TABLE split_key(i int, b int)", "CREATE TABLE")
    command(conn, "CREATE INDEX split_b ON split_key(b)", "CREATE INDEX")
    for nulls, expected in [(1, (bound, miss)), (2, (overflow,))]:
        prepare("", b"UPDATE split_key SET i=$1 WHERE b=$2")
        warm("", [b"1", None], nulls)
        warm("", [b"1", absent], 5-nulls)
        cycle("", [bad, bad], *expected)

    # Revalidation keeps prior costs. The second and third sources have
    # rejected a generic plan, even though the third failed custom folding.
    for name, scans in [("first", 4), ("costed", 5), ("failed", 4)]:
        prepare(name)
        cycle(name, [b"1", None], bound, miss)
        warm(name, [b"1", absent], scans)
    cycle("failed", [bad, absent], overflow)
    command(conn, "ALTER TABLE planned ADD COLUMN note text", "ALTER TABLE")
    cycle("first", [bad, absent], bound, miss)
    cycle("costed", [bad, absent], overflow)
    cycle("failed", [bad, absent], overflow)
    result = command(conn, "SELECT i FROM planned", "SELECT 1")
    check("failed casts left the row intact", [[b"1"]], values(result, [(b"i", 23, 4, 0)]))

    command(conn, "CREATE TABLE populated(i int, b bigint)", "CREATE TABLE")
    command(conn, "INSERT INTO populated VALUES(1,1)", "INSERT 0 1")
    prepare("old", b"UPDATE populated SET i=$1 WHERE b=$2")
    warm("old", [b"1", None], 6)
    command(conn, "CREATE INDEX populated_b ON populated(b)", "CREATE INDEX")
    cycle("old", [bad, absent], overflow)
    check_size("populated", True)
    cycle("", [bad, b"1"], bound, overflow)
    command(conn, "ALTER TABLE populated ADD COLUMN note text", "ALTER TABLE")
    check_size("populated", True)

    # An in-place pg_class update outlives the index. An uncommitted
    # replacement of the table definition takes its estimate with it.
    for table in ("rolled", "altered"):
        command(conn, f"CREATE TABLE {table}(i int, b bigint)", "CREATE TABLE")
        command(conn, f"INSERT INTO {table} VALUES(1,1)", "INSERT 0 1")
        command(conn, "BEGIN", "BEGIN", state="INTRANS")
        if table == "altered":
            command(conn, f"ALTER TABLE {table} ADD note text", "ALTER TABLE", state="INTRANS")
        command(conn, f"CREATE INDEX transient ON {table}(b)", "CREATE INDEX", state="INTRANS")
        command(conn, "ROLLBACK", "ROLLBACK")
        command(conn, "DROP INDEX transient", "42704")
        check_size(table, table == "rolled")

    if index_statistics:
        # Two sequential pages plus per-tuple and projection CPU costs
        # cross the five-unit planning charge between these cardinalities.
        for count in (239, 240):
            table = f"pairs{count}"
            command(conn, f"CREATE TABLE {table}(i int, b bigint)", "CREATE TABLE")
            pairs = ",".join(f"({i},{i})" for i in range(count))
            command(conn, f"INSERT INTO {table} VALUES {pairs}", f"INSERT 0 {count}")
            command(conn, f"CREATE INDEX {table}_b ON {table}(b)", "CREATE INDEX")
            check_size(table, count == 239)


def exercise(conn, index_statistics=False):
    pg = conn.pgconn
    command(conn, "CREATE TABLE books(id INTEGER NOT NULL PRIMARY KEY)", "CREATE TABLE")
    command(conn, "ALTER TABLE books ADD COLUMN author_id int4", "ALTER TABLE")
    check("simple", b"CREATE TABLE", pg.exec_(b"CREATE TABLE copies(id int, other bigint)").command_status)
    command(conn, "INSERT INTO copies VALUES ($1,$2)", "INSERT 0 1", params=[b"-3", b"4"], types=[20, 23])
    command(conn, "INSERT INTO copies VALUES ($1,0)", "22003", params=[b"2147483648"], types=[20])
    simple = pg.exec_(b"SELECT id, other FROM copies WHERE id=-3")
    check("assignment widths", [[b"-3", b"4"]], values(simple, [(b"id", 23, 4, 0), (b"other", 20, 8, 0)]))
    check("Parse", pq.ExecStatus.COMMAND_OK,
          pg.prepare(b"write", b"INSERT INTO books VALUES ($1,$2) RETURNING id").status)
    desc = pg.describe_prepared(b"write")
    check("inference", [23, 23], [desc.param_type(i) for i in range(desc.nparams)])
    for key, val in reversed(ROWS):
        data = pack(">i", key)
        result = pg.exec_prepared(b"write", [data, None if val is None else str(val).encode()], [1, 0], 1)
        check("insert", b"INSERT 0 1", result.command_status)
        check("returning", [[data]], values(result, [(b"id", 23, 4, 1)]))
    readback(conn)
    command(conn, "CREATE INDEX by_author ON books(author_id)", "CREATE INDEX")
    readback(conn)
    for bad, fmt, code in [(b"123", 1, "08P01"), (b"12345", 1, "22P03"),
                           (b"2147483648x", 0, "22P02"), (b"2147483650x", 0, "22003"),
                           (str(LO-1).encode(), 0, "22003"), (str(HI+1).encode(), 0, "22003")]:
        command(conn, "SELECT id FROM books WHERE id=$1", code, params=[bad], types=[23], formats=[fmt])
    command(conn, "SELECT id FROM books WHERE id=$1", "42883", params=[b"1"], types=[25])
    command(conn, "INSERT INTO books VALUES ($1)", "42804", params=[b"1"], types=[25])
    sql = "UPDATE books SET author_id={} WHERE id=999"
    quoted = pg.prepare(b"bad", sql.format("'2147483648'").encode())
    check("string at Parse", b"22003", quoted.error_field(pq.DiagnosticField.SQLSTATE))
    check("position", b"28", quoted.error_field(pq.DiagnosticField.STATEMENT_POSITION))
    check("numeric Parse", pq.ExecStatus.COMMAND_OK,
          pg.prepare(b"numeric", sql.format(HI+1).encode()).status)
    # Bind alone must reject the numeric assignment, even with no matching row.
    frames = probe["local"]["frames"]
    wire = frames["wire"]
    with socket.socket(fileno=os.dup(pg.socket)) as sock, sock.makefile("rb") as reader:
        sock.settimeout(5)
        sock.sendall(wire["bind"]("", "numeric") + wire["message"](b"S"))
        check("numeric at Bind", (b"E", [b"C22003"]), frames["receive"](reader))
        check("recovered", (b"Z", b"I"), frames["receive"](reader))
    command(conn, f"INSERT INTO books VALUES(8,1),(9,{LO-1})", "22003")
    command(conn, "INSERT INTO books VALUES(8,2147483648),(9,'oops')", "22P02")
    command(conn, "INSERT INTO books VALUES(NULL,1)", "23502")
    command(conn, "INSERT INTO books VALUES(10,'-0x80000000')", "INSERT 0 1")
    command(conn, "UPDATE books SET id=$1 WHERE id=$2", "UPDATE 1", params=[b"11", pack(">i", 10)],
            types=[0, 23], formats=[0, 1])
    result = command(conn, "DELETE FROM books WHERE id=$1 RETURNING author_id", "DELETE 1", params=[b"11"])
    check("key move", [[b"-2147483648"]], values(result, [(b"author_id", 23, 4, 0)]))
    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    command(conn, "UPDATE books SET author_id=0 WHERE id=0", "UPDATE 1", state="INTRANS")
    command(conn, "DELETE FROM books WHERE id=-2", "DELETE 1", state="INTRANS")
    command(conn, "INSERT INTO books VALUES(1,1)", "23505", state="INERROR")
    command(conn, "ROLLBACK", "ROLLBACK")
    readback(conn)
    update_plans(conn, index_statistics)


def recovered(conn):
    readback(conn)
    update_plans(conn, reopened=True)


if __name__ == "__main__":
    with_stats = sys.argv[1:2] == ["--index-statistics"]
    args = sys.argv[2:] if with_stats else sys.argv[1:]
    executable = args[0] if args else None
    probe["run"](executable, lambda conn: exercise(conn, with_stats), recovered)
