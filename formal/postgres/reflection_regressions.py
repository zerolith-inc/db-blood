"""PostgreSQL 18.7 regressions for extended UPDATE, deferred DDL and reflection."""
from pathlib import Path
import runpy
import sys

import sqlalchemy as sa

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
command, check = probe["command"], probe["check"]


def exercise(conn):
    command(conn, "CREATE TABLE u(id int PRIMARY KEY,v varchar(3),n integer)", "CREATE TABLE")
    command(conn, "INSERT INTO u VALUES (1,'a',1)", "INSERT 0 1")
    for predicate in ("id IN (77,78)", "n IS NULL", "id=77"):
        for col, value, oid, code in [("v", b"long", 25, "22001"), ("n", b"2147483648", 20, "22003")]:
            command(conn, f"UPDATE u SET {col}=$1 WHERE {predicate}", code, params=[value], types=[oid])
    command(conn, "CREATE TABLE p(id integer PRIMARY KEY)", "CREATE TABLE")
    create = "CREATE TABLE c(id integer PRIMARY KEY,pid integer)"
    command(conn, create, "CREATE TABLE")
    fk = "ALTER TABLE c ADD CONSTRAINT fk FOREIGN KEY(pid) REFERENCES p(id) DEFERRABLE INITIALLY DEFERRED"
    command(conn, fk, "ALTER TABLE")
    command(conn, "INSERT INTO p VALUES(1),(2)", "INSERT 0 2")
    command(conn, "INSERT INTO c VALUES(1,1)", "INSERT 0 1")
    for sql in ["SELECT c.id FROM c LEFT JOIN p ON c.pid=p.id WHERE ctid IS NULL",
                "SELECT ctid FROM pg_class c JOIN pg_index i ON i.indexrelid=c.oid"]:
        command(conn, sql, "42703")
    command(conn, "SELECT c.id FROM c CROSS JOIN p WHERE ctid IS NULL", "42703")
    command(conn, "SELECT c.id FROM c, p WHERE ctid IS NULL", "42702")
    command(conn, "SELECT pg_class.relname FROM pg_class c", "42P01")
    command(conn, "SELECT x.relname FROM pg_class c", "42P01")
    for drop_parent in (True, False):
        command(conn, "BEGIN", "BEGIN", state="INTRANS")
        command(conn, "DELETE FROM p WHERE id=1", "DELETE 1", state="INTRANS")
        command(conn, "DROP TABLE c", "DROP TABLE", state="INTRANS")
        if drop_parent:
            command(conn, "DROP TABLE p", "55006", state="INERROR")
            command(conn, "ROLLBACK", "ROLLBACK")
        else:
            command(conn, create, "CREATE TABLE", state="INTRANS")
            command(conn, "COMMIT", "COMMIT")
    command(conn, "SELECT * FROM p", "SELECT 1")
    command(conn, "DROP TABLE c", "DROP TABLE")
    command(conn, "DROP TABLE p", "DROP TABLE")
    engine = sa.create_engine("postgresql+psycopg://", connect_args=dict(
        host=conn.info.host, port=conn.info.port, dbname="main", user="postgres"))
    try:
        with engine.connect() as c:
            check("table comment", {"text": None}, sa.inspect(c).get_table_comment("u"))
            table = sa.Table("u", sa.MetaData(), autoload_with=c)
            check("autoload", ["id", "v", "n"], list(table.columns.keys()))
            metadata = sa.MetaData()
            metadata.reflect(bind=c)
            check("reflect", ["u"], list(metadata.tables))
        for i in range(300):
            command(conn, f"CREATE TABLE w{i}(id integer PRIMARY KEY)", "CREATE TABLE")
        with engine.connect() as c:
            inspect = sa.inspect(c)
            keys = inspect.get_multi_pk_constraint()
            indexes = inspect.get_multi_indexes()
            check("table count", (301, 301), (len(keys), len(indexes)))
            for i in range(300):
                name = f"w{i}"
                check(name, ["id"], keys[None, name]["constrained_columns"])
                check(name, [], indexes[None, name])
    finally:
        engine.dispose()


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, lambda _: None)
