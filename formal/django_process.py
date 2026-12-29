"""Check the native Django migration through commit and the resulting pattern index."""
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

import psycopg

probe = runpy.run_path(str(Path(__file__).with_name("foreign_process.py")))
local, check, query = probe["local"], probe["check"], probe["query"]
INDEX = "authors_name_b87ae7ca_like"
LOOKUP = """SELECT i.indisunique, pg_catalog.pg_get_indexdef(i.indexrelid),
    pg_catalog.pg_get_indexdef(i.indexrelid,0,true), pg_catalog.pg_get_indexdef(i.indexrelid,1,true)
    FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON i.indexrelid=c.oid
    WHERE c.relname='authors_name_b87ae7ca_like'"""


def migrate():
    case = runpy.run_path(str(probe["SOURCE"] / "django_case.py"))
    connection = case["connection"]
    statements = []

    def capture(execute, sql, params, many, context):
        statements.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(capture):
        case["migrate"]()
    check("generated DDL", [probe["emitted"]("django", n) for n in range(2, 8)], statements)
    check("migration commit", "IDLE", connection.connection.info.transaction_status.name)
    connection.close()


def metadata(conn):
    ddl = f"CREATE INDEX {INDEX} ON authors USING btree (name text_pattern_ops)"
    expected = [(False, ddl.replace("ON authors", "ON public.authors"), ddl, "name")]
    check("pattern index", expected, conn.execute(LOOKUP).fetchall())
    probe["metadata"](conn, "django")


def read(conn):
    metadata(conn)
    check("C sort", [("A",), ("a",), ("a",), ("e\u0301",), ("é",), ("雪",), (None,)],
          conn.execute("SELECT word FROM words ORDER BY word").fetchall())
    check("duplicates", [(1,), (7,)], conn.execute("SELECT id FROM words WHERE word='a' ORDER BY id").fetchall())
    check("ordinary ordering operator", [("é",), ("雪",)],
          conn.execute("SELECT word FROM words WHERE word >= 'é' ORDER BY word").fetchall())
    query(conn, "INSERT INTO authors VALUES(2,'ivy')",
          [dict(error="23505", schema_name="public", table_name="authors", constraint_name="authors_name_key")])


def exercise(port, reference):
    env = os.environ | dict(PGHOST=local["HOST"], PGPORT=str(port), PGDATABASE="main")
    subprocess.run([sys.executable, "-I", __file__, "--migration"], env=env, check=True)
    dsn = local["client"]["local_dsn"](local["HOST"], port)
    with psycopg.connect(dsn, autocommit=True) as conn:
        if reference:
            check("database collation", [("C", "C")], conn.execute(
                "SELECT datcollate,datctype FROM pg_database WHERE datname='main'").fetchall())
        metadata(conn)
        query(conn, "CREATE INDEX fail ON authors(id text_pattern_ops)", [dict(error="42804")])
        conn.execute("INSERT INTO authors VALUES(1,'ivy')")
        conn.execute("CREATE TABLE words(id integer,word text)")
        conn.execute("CREATE INDEX pattern ON words(word text_pattern_ops)")
        conn.execute("CREATE INDEX x ON words(word varchar_pattern_ops)")
        check("varchar opclass on text", [("CREATE INDEX x ON public.words USING btree (word varchar_pattern_ops)",)],
              conn.execute("SELECT pg_get_indexdef('x'::regclass)").fetchall())
        conn.execute("DROP INDEX x")
        conn.execute("INSERT INTO words VALUES(1,'a'),(2,'A'),(3,'é'),(4,'e\u0301'),(5,'雪'),(6,NULL),(7,'a')")
        read(conn)
        conn.execute("BEGIN")
        conn.execute("UPDATE words SET word='雪' WHERE id=1")
        check("updated index", [(1,), (5,)],
              conn.execute("SELECT id FROM words WHERE word='雪' ORDER BY id").fetchall())
        conn.execute("DROP INDEX pattern")
        conn.execute("ROLLBACK")
        read(conn)
        if reference:
            try:
                actual = conn.execute(LOOKUP).fetchone()[2]
                check("missing opclass", actual.replace(" text_pattern_ops", ""), actual)
            except AssertionError:
                pass
            else:
                raise AssertionError("missed operator class removal")
            query(conn, "CREATE UNIQUE INDEX uq ON words(word text_pattern_ops)",
                  [dict(error="23505", schema_name="public", table_name="words", constraint_name="uq")])
        else:
            for sql in ('CREATE INDEX x ON words(word COLLATE "C" text_pattern_ops)',
                        'CREATE INDEX x ON words(word COLLATE "POSIX" text_pattern_ops)',
                        "CREATE UNIQUE INDEX uq ON words(word text_pattern_ops)"):
                query(conn, sql, [dict(error="0A000")])


def main(executable=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        local["configure"](root)
        port = local["free_port"]()
        with local["postgres_reference"](root, port):
            exercise(port, True)
        print("PostgreSQL 18.7 matched the Django migration and rejected the mutation.", flush=True)
        if executable:
            with local["running"](executable, root / "db", port):
                exercise(port, False)
            with local["running"](executable, root / "db", port) as (_, conn):
                read(conn)
            print("Blood matched through Django migration commit and index recovery.")


if __name__ == "__main__":
    if sys.argv[1:] == ["--migration"]:
        migrate()
    else:
        main(*sys.argv[1:])
