"""Dense PostgreSQL type-resolution oracle. Run only via tools/postgres."""
import json
import os
from pathlib import Path

from psycopg import pq


# Insertion order fixes the row/column order of the compact reference file.
# Each tuple is (declared type, left input, right input). Unknowns have no cast.
SAMPLES = {
    "i2": ("smallint", "7", "2"),
    "i4": ("integer", "7", "2"),
    "i8": ("bigint", "7", "2"),
    "num": ("numeric(6,2)", "7.25", "2.50"),
    "f4": ("real", "7.25", "2.5"),
    "f8": ("double precision", "7.25", "2.5"),
    "bool": ("boolean", "TRUE", "FALSE"),
    "text": ("text", "'12345'", "'2'"),
    "vc": ("varchar(3)", "'7'", "'22'"),
    "char": ("character(2)", "'7'", "'2'"),
    "bytes": ("bytea", "'\\x0041'", "'\\xff'"),
    "uuid": ("uuid", "'00000000-0000-0000-0000-000000000001'", "'00000000-0000-0000-0000-000000000002'"),
    "date": ("date", "'2024-03-01'", "'2024-02-29'"),
    "time": ("time(2)", "'03:12:13.42'", "'01:00'"),
    "ts": ("timestamp(3)", "'2024-03-01 03:00'", "'2024-02-29 02:30'"),
    "tz": ("timestamptz", "'2024-03-01 03:00+01'", "'2024-02-29 01:30+00'"),
    "span": ("interval", "'2 hours'", "'1 hour'"),
    "json": ("jsonb", "'7'", "'2'"),
    "ia": ("integer[]", "'{1,NULL}'", "'{2,3}'"),
    "ta": ("text[]", "'{one,NULL}'", "'{two}'"),
    "literal": (None, "'7'", "'2'"),
    "null": (None, "NULL", "NULL"),
}
TARGETS = tuple(k for k, (t, _, _) in SAMPLES.items() if t)
NUMBERS = ("i2", "i4", "i8", "num", "f4", "f8")
TEMPLATES = {
    "eq": "{x} = {y}",
    "lt": "{x} < {y}",
    "plus": "{x} + {y}",
    "minus": "{x} - {y}",
    "case": "CASE WHEN TRUE THEN {x} ELSE {y} END",
    "coalesce": "COALESCE({x}, {y})",
    "greatest": "GREATEST({x}, {y})",
    "array": "ARRAY[{x}, {y}]",
    "multiply": "{x} * {y}",
    "divide": "{x} / {y}",
    "remainder": "{x} % {y}",
    "cast": "CAST({x} AS {target})",
    "assign": "INSERT INTO dst_{right} VALUES ({x}) RETURNING v",
}


def operand(key, side):
    sample = SAMPLES[key]
    value = sample[side]
    return f"({value}::{sample[0]})" if sample[0] else value


def statement(op, left, right):
    expr = TEMPLATES[op].format(x=operand(left, 1), y=operand(right, 2),
                                target=SAMPLES[right][0], right=right)
    return expr if op == "assign" else f"SELECT {expr} AS v"


def grids():
    for op in TEMPLATES:
        if op in ("cast", "assign"):
            yield op, tuple(SAMPLES), TARGETS
        elif op in ("multiply", "divide", "remainder"):
            yield op, NUMBERS, NUMBERS
        else:
            yield op, tuple(SAMPLES), tuple(SAMPLES)


class StoredValueMismatch(AssertionError):
    pass


def observe(conn, op, left, right):
    sql = statement(op, left, right)
    result = conn.exec_(sql.encode())
    if conn.transaction_status != pq.TransactionStatus.IDLE:
        raise AssertionError(f"not idle after {sql}")
    if result.status == pq.ExecStatus.FATAL_ERROR:
        state = result.error_field(pq.DiagnosticField.SQLSTATE).decode()
        position = result.error_field(pq.DiagnosticField.STATEMENT_POSITION)
        if not state.startswith(("22", "42", "0A")):
            raise AssertionError((sql, result.error_message))
        value = ["error", state, int(position) if position else None]
        inserted = 0
    else:
        tag = b"INSERT 0 1" if op == "assign" else b"SELECT 1"
        if (result.status != pq.ExecStatus.TUPLES_OK or result.command_status != tag
                or result.nfields != 1 or result.ntuples != 1 or result.fname(0) != b"v"):
            raise AssertionError((sql, result.command_status, result.error_message))
        raw = result.get_value(0, 0)
        value = [result.ftype(0), result.fmod(0), None if raw is None else raw.decode()]
        inserted = 1
    if op == "assign":
        cleared = conn.exec_(f"DELETE FROM dst_{right} RETURNING v".encode())
        if (cleared.status != pq.ExecStatus.TUPLES_OK or cleared.ntuples != inserted
                or cleared.command_status != f"DELETE {inserted}".encode()
                or cleared.nfields != 1 or cleared.fname(0) != b"v"
                or conn.transaction_status != pq.TransactionStatus.IDLE):
            raise AssertionError((sql, "unexpected stored rows", cleared.command_status))
        if inserted:
            if (cleared.ftype(0), cleared.fmod(0)) != (result.ftype(0), result.fmod(0)):
                raise AssertionError((sql, "stored type differs from RETURNING"))
            if cleared.get_value(0, 0) != raw:
                raise StoredValueMismatch((sql, raw, cleared.get_value(0, 0)))
    return value


def setup(conn):
    if conn.status != pq.ConnStatus.OK:
        raise RuntimeError(conn.error_message)
    for name in TARGETS:
        sql = f"CREATE TEMP TABLE dst_{name}(v {SAMPLES[name][0]})"
        result = conn.exec_(sql.encode())
        if result.status != pq.ExecStatus.COMMAND_OK:
            raise AssertionError((sql, result.error_message))


def check(conn, path):
    setup(conn)
    rows = iter(path.read_text().splitlines())
    count = 0
    for op, lefts, rights in grids():
        header = json.loads(next(rows))
        if header != [op, *rights]:
            raise AssertionError(f"Unexpected matrix header for {op}: {header}")
        for left in lefts:
            row = json.loads(next(rows))
            if row[0] != left or len(row) != len(rights) + 1:
                raise AssertionError(f"Invalid row for {op} {left}")
            for right, expected in zip(rights, row[1:], strict=True):
                actual = observe(conn, op, left, right)
                if expected != actual:
                    raise AssertionError(f"{op} {left} {right}: {statement(op, left, right)}"
                                         f"\nexpected {expected}\nobserved {actual}")
                count += 1
    if next(rows, None) is not None:
        raise AssertionError("Unexpected extra matrix entries")
    print(f"Matched {count} ordered expression and assignment cases.")


def check_rejection(conn):
    # Test the checker after the matrix, only on this connection's temporary table.
    trigger = conn.exec_(b"""
        CREATE FUNCTION pg_temp.replace_value() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN UPDATE dst_i4 SET v=999; RETURN NULL; END $$;
        CREATE TRIGGER change_stored AFTER INSERT ON dst_i4
        FOR EACH ROW EXECUTE FUNCTION pg_temp.replace_value()
    """)
    if trigger.command_status != b"CREATE TRIGGER":
        raise AssertionError(trigger.error_message)
    try:
        observe(conn, "assign", "i2", "i4")
    except StoredValueMismatch as exc:
        if exc.args[0][1:] == (b"7", b"999"):
            return
        raise
    raise AssertionError("accepted inconsistent stored value")


if __name__ == "__main__":
    connection = pq.PGconn.connect(b"host=" + os.environb[b"ZDB_REFERENCE_SOCKET"])
    try:
        check(connection, Path(__file__).with_name("resolution.jsonl"))
        check_rejection(connection)
    finally:
        connection.finish()
