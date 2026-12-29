"""Compare the first SQLAlchemy connection through Alembic setup, before migration DDL."""
import json
import os
from pathlib import Path
import re
import runpy
import sys
import tempfile

import alembic
from alembic.migration import MigrationContext
from alembic.operations import Operations
import psycopg
from psycopg.types import TypeInfo
import sqlalchemy as sa
from sqlalchemy.orm import Session

probe = runpy.run_path(str(Path(__file__).with_name("bytea_process.py")))
local, check = probe["local"], probe["check"]
ORM = Path(__file__).with_name("postgres") / "orm" / "sqlalchemy.jsonl"
BANNER = "PostgreSQL 18.7 (Zerolith DB)"
INT4 = ("int4", 23, 1007, "integer", ",")
INT8 = ("int8", 20, 1016, "bigint", ",")
TYPES = {
    "int4": INT4, "integer": INT4,
    "int8": INT8, "bigint": INT8, "bytea": ("bytea", 17, 1001, "bytea", ","),
    "pg_catalog.text": ("text", 25, 1009, "text", ","), "no_such_type": None, "text": ("text", 25, 1009, "text", ","),
}


def initialize(conn):
    op = Operations(MigrationContext.configure(conn))
    dialect = op.get_context().dialect
    check("dialect", ("postgresql", "psycopg", (18, 7), "public", "READ COMMITTED", False, False),
          (dialect.name, dialect.driver, dialect.server_version_info, dialect.default_schema_name,
           dialect.default_isolation_level, dialect._backslash_escapes, dialect._has_native_hstore))
    with Session(bind=conn) as session:
        schema, banner = session.execute(sa.select(sa.func.current_schema().label("active"), sa.func.version())).one()
        check("current schema", "public", schema)
    raw = conn.connection.driver_connection
    for name, expected in TYPES.items():
        info = TypeInfo.fetch(raw, name)
        check(name, expected, None if info is None else
              (info.name, info.oid, info.array_oid, info.regtype, info.delimiter))
    for value, expected in [(None, []), ("INT8", [("bigint", 20)])]:
        rows = conn.exec_driver_sql("SELECT x.oid::regtype::text AS label, x.oid FROM pg_catalog.pg_type x "
                                    "WHERE pg_catalog.to_regtype(%s) = x.oid", (value,))
        check("qualified lookup", expected, [tuple(row) for row in rows])
    return banner


def observe(port):
    engine = sa.create_engine("postgresql+psycopg://", connect_args={
        "host": "127.0.0.1", "port": port, "dbname": "main", "user": "postgres",
    })
    # Trace after authentication but before SQLAlchemy's first-connect listeners.
    with tempfile.TemporaryFile() as trace:
        @sa.event.listens_for(engine, "do_connect")
        def capture(dialect, record, args, kwargs):
            raw = dialect.connect(*args, **kwargs)
            raw.pgconn.trace(trace.fileno())
            raw.pgconn.set_trace_flags(psycopg.pq.Trace.SUPPRESS_TIMESTAMPS)
            return raw

        try:
            with engine.begin() as conn:
                banner = initialize(conn)
                raw = conn.connection.driver_connection
            check("after commit", "IDLE", raw.info.transaction_status.name)
        finally:
            engine.dispose()
        trace.seek(0)
        return banner, trace.read().decode()


def type_boundaries(port):
    sql = "SELECT t.oid FROM pg_catalog.pg_type t WHERE t.oid=to_regtype(%s)"
    with psycopg.connect(host="127.0.0.1", port=port, user="postgres", dbname="main") as conn:
        conn.execute("CREATE TEMP TABLE pg_type (id bigint PRIMARY KEY)")
        conn.execute("INSERT INTO pg_type VALUES (42)")
        check("temporary shadow", [(42,)], conn.execute("SELECT id FROM pg_type").fetchall())
        check("qualified lookup", [(20,)], conn.execute(sql, ("int8",)).fetchall())
        check("literal type lookup", [(20,)], conn.execute(
            "SELECT t.oid FROM pg_catalog.pg_type t WHERE t.oid=to_regtype('int8') "
            "AND to_regtype('bigint'::text)=t.oid").fetchall())
        try:
            conn.execute(sql, (2**42,))
        except psycopg.errors.UndefinedFunction as error:
            check("bigint argument", ("42883", str(sql.index("to_regtype") + 1), "INERROR"),
                  (error.sqlstate, error.diag.statement_position, conn.info.transaction_status.name))
        else:
            raise AssertionError("accepted bigint as type name")
        conn.rollback()
        check("rollback", "IDLE", conn.info.transaction_status.name)
        check("shadow removed", [(20,)], conn.execute(sql.replace("pg_catalog.", ""), ("int8",)).fetchall())


def first_connect(trace):
    # Compare the actual frontend messages to the first transaction from orm.py.
    expected = [json.loads(line) for line in ORM.read_text().splitlines()[:9]]
    actual = []
    for kind, payload in re.findall(r'^F\t\d+\t(\w+)\t (.*?)(?=\n[FB]\t)', trace, re.M | re.S):
        if kind == "Query":
            actual.append({"session": 1, "sql": "statement: " + payload[1:-1]})
            if payload == '"ROLLBACK"':
                break
        elif kind == "Parse":
            sql = re.fullmatch(r'"" "(.*)" 1 0', payload, re.S).group(1)
            actual.append({"session": 1, "sql": "execute <unnamed>: " + sql})
        elif kind == "Bind":
            value = re.fullmatch(r'"" "" 1 0 1 \d+ (.*) 1 0', payload).group(1)
            actual[-1]["bind"] = "Parameters: $1 = " + value
    check("initialization SQL", expected, actual)


def reference_trace(port):
    banner, trace = observe(port)
    if not banner.startswith("PostgreSQL 18.7 on ") or "ErrorResponse" in trace:
        raise AssertionError((banner, trace))
    first_connect(trace)
    # Only version() contains platform/compiler identity. Validate both row
    # lengths and values before substituting the corresponding product banner.
    for prefix, overhead in [("1", 10), ("2 6 'public'", 20)]:
        def row(value):
            return f"B\t{len(value) + overhead}\tDataRow\t {prefix} {len(value)} '{value}'\n"
        check("version row", 1, trace.count(row(banner)))
        trace = trace.replace(row(banner), row(BANNER))
    return trace


def compare(reference, candidate):
    for number, (a, b) in enumerate(zip(reference.splitlines(), candidate.splitlines(), strict=True), 1):
        check(f"libpq trace line {number}", a, b)


def main(executable):
    versions = (sa.__version__, alembic.__version__, psycopg.__version__)
    check("SQLAlchemy, Alembic, Psycopg", ("2.0.54", "1.19.1", "3.3.6"), versions)
    for name in list(os.environ):
        if name.startswith("PG"):
            del os.environ[name]
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        local["configure"](root)
        port = local["free_port"]()
        with local["postgres_reference"](root, port):
            reference = reference_trace(port)
            type_boundaries(port)
        for old, new in [("'hstore'", "'absent'"), ('"array_oid" 1247 15 26', '"array_oid" 1247 15 23'),
                         ('"SELECT 0"', '"SELECT 1"'), ("ReadyForQuery\t I", "ReadyForQuery\t T")]:
            try:
                compare(reference, reference.replace(old, new, 1))
            except AssertionError:
                continue
            raise AssertionError(("missed trace mutation", old))
        print(f"SQLAlchemy, Alembic, Psycopg {versions} on PostgreSQL 18.7 rejected four mutations.", flush=True)
        port = local["free_port"]()
        with local["running"](executable, root / "db", port):
            banner, candidate = observe(port)
            check("version banner", BANNER, banner)
            compare(reference, candidate)
            type_boundaries(port)
        print("Blood matched first connect, Alembic setup, Session and type discovery before DDL.")


if __name__ == "__main__":
    main(*sys.argv[1:])
