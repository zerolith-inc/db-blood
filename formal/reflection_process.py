"""Compare SQLAlchemy's single and multi-table FK reflection and the underlying Bind results."""
import json
from pathlib import Path
import runpy
import sys
import tempfile

import psycopg
from psycopg import pq
import sqlalchemy as sa

probe = runpy.run_path(str(Path(__file__).with_name("foreign_process.py")))
local, check = probe["local"], probe["check"]
SOURCE = probe["SOURCE"] / "sqlalchemy.jsonl"
SQL = json.loads(SOURCE.read_text().splitlines()[13])["sql"].removeprefix("execute <unnamed>: ")
FK = dict(name="books_author_id_fkey", constrained_columns=["author_id"], referred_schema=None,
          referred_table="authors", referred_columns=["id"], options={}, comment=None)
FIELDS = [(b"relname", 19, 1259, 2), (b"conname", 19, 2606, 2), (b"anon_1", 25, 0, 0),
          (b"nspname", 19, 2615, 2), (b"description", 25, 2609, 4)]
BOOK = [b"books", b"books_author_id_fkey", b"FOREIGN KEY (author_id) REFERENCES authors(id)", b"public", None]


def native(port, create):
    engine = sa.create_engine("postgresql+psycopg://", connect_args={
        "host": local["HOST"], "port": port, "dbname": "main", "user": "postgres",
    })
    try:
        with engine.begin() as conn:
            if create:
                for statement in probe["create"]("sqlalchemy"):
                    conn.exec_driver_sql(statement)
            inspect = sa.inspect(conn)
            check("books FK", [FK], inspect.get_foreign_keys("books"))
            check("authors FK", [], inspect.get_foreign_keys("authors"))
            check("empty vs missing", {(None, "authors"): [], (None, "books"): [FK]},
                  inspect.get_multi_foreign_keys(filter_names=["authors", "books", "missing"]))
            conn.exec_driver_sql("CREATE TEMP TABLE books(id integer)")
            check("temporary shadow", [], sa.inspect(conn).get_foreign_keys("books"))
    finally:
        engine.dispose()


def bound(pg, table, pretty=b"\x01", kind=b"f", relation=b"r"):
    result = pg.exec_prepared(b"reflect", [pretty, kind, relation, b"p", b"f", b"v", b"m", b"pg_catalog", table],
                              [1] + [0] * 8)
    if result.status == pq.ExecStatus.FATAL_ERROR:
        return result.error_field(pq.DiagnosticField.SQLSTATE)
    check("Bind status", pq.ExecStatus.TUPLES_OK, result.status)
    return [[result.get_value(i, j) for j in range(result.nfields)] for i in range(result.ntuples)]


def reflect(conn):
    pg = conn.pgconn
    result = pg.prepare(b"reflect", SQL.encode(), [16] + [0] * 8)
    check("Parse", pq.ExecStatus.COMMAND_OK, result.status)
    desc = pg.describe_prepared(b"reflect")
    check("parameter types", [16] + [1043] * 8, [desc.param_type(i) for i in range(desc.nparams)])
    check("field identities", FIELDS, [(desc.fname(i), desc.ftype(i), desc.ftable(i), desc.ftablecol(i))
                                       for i in range(desc.nfields)])
    check("initial", [BOOK], bound(pg, b"books"))
    return pg


def observe(conn):
    pg = reflect(conn)
    check("empty", [[b"authors", None, None, None, None]], bound(pg, b"authors"))
    check("missing", [], bound(pg, b"missing"))
    check("unknown kind", [[b"books", None, None, None, None]], bound(pg, b"books", kind=None))
    check("excluded relation", [], bound(pg, b"books", relation=None))
    check("strict display", [[*BOOK[:2], None, *BOOK[3:]]], bound(pg, b"books", pretty=None))
    check("empty bool", b"08P01", bound(pg, b"books", pretty=b""))
    check("long bool", b"22P03", bound(pg, b"books", pretty=b"\0\1"))
    check("recovered", [BOOK], bound(pg, b"books", pretty=b"\xff"))
    conn.execute('CREATE SCHEMA "a.b"')
    conn.execute("CREATE TABLE other (k integer REFERENCES authors(id))")
    check("unrelated key", [[b"other", b"other_k_fkey", b"FOREIGN KEY (k) REFERENCES authors(id)", b"public", None]],
          bound(pg, b"other"))
    rows = conn.execute("""SELECT t.relkind = ANY(ARRAY['x'::VARCHAR,NULL::VARCHAR]),
                           t.relkind = ANY(ARRAY['r'::VARCHAR,NULL::VARCHAR])
                           FROM pg_catalog.pg_class t WHERE t.relname='books'""").fetchall()
    check("NULL array equality", [(None, True)], rows)
    for alias in ("c", "pg_class"):
        sql = f"SELECT pg_catalog.pg_class.relname FROM pg_catalog.pg_class AS {alias}"
        local["query"](conn, sql, [dict(error="42P01", statement_position="8")])
    conn.execute("BEGIN")
    conn.execute("CREATE TEMP TABLE books(id integer)")
    check("visibility", [(False, "p"), (True, "t")], conn.execute("""
        SELECT pg_catalog.pg_table_is_visible(t.oid),t.relpersistence
        FROM pg_catalog.pg_class t WHERE t.relname='books' ORDER BY t.relpersistence""").fetchall())
    check("shadowed", [[b"books", None, None, None, None]], bound(pg, b"books"))
    conn.execute("ROLLBACK")
    check("restored", [BOOK], bound(pg, b"books"))


def main(executable=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        local["configure"](root)
        port = local["free_port"]()
        with local["postgres_reference"](root, port):
            native(port, True)
            with psycopg.connect(local["client"]["local_dsn"](local["HOST"], port), autocommit=True) as conn:
                observe(conn)
                try:
                    check("wrong key", [BOOK], bound(conn.pgconn, b"other"))
                except AssertionError:
                    pass
                else:
                    raise AssertionError("missed wrong table")
        print("PostgreSQL 18.7 matched SQLAlchemy FK reflection and rejected the mutation.", flush=True)
        if executable:
            with local["running"](executable, root / "db", port) as (_, conn):
                native(port, True)
                observe(conn)
            with local["running"](executable, root / "db", port) as (_, conn):
                native(port, False)
                reflect(conn)
            print("Blood matched both native reflection calls and repeated Bind through restart.")


if __name__ == "__main__":
    main(*sys.argv[1:])
