"""Compare the first Alembic table and its direct effects on an empty main."""
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile

import alembic
from alembic.migration import MigrationContext
from alembic.operations import Operations
import psycopg
import sqlalchemy as sa

probe = runpy.run_path(str(Path(__file__).with_name("sqlalchemy_process.py")))
local, check = probe["local"], probe["check"]
query = local["query"]
DDL = json.loads(probe["ORM"].read_text().splitlines()[10])
DJANGO = json.loads(probe["ORM"].with_name("django.jsonl").read_text().splitlines()[1])
AUTHOR = [["id", 23, -1], ["name", 25, -1]]


def migrate(port):
    engine = sa.create_engine("postgresql+psycopg://", connect_args={
        "host": "127.0.0.1", "port": port, "dbname": "main", "user": "postgres",
    })
    emitted = []

    @sa.event.listens_for(engine, "after_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        emitted.append(({"session": 1, "sql": "statement: " + statement}, cursor.statusmessage))

    try:
        with engine.begin() as conn:
            op = Operations(MigrationContext.configure(conn))
            op.create_table("authors", sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
                            sa.Column("name", sa.Text, nullable=False, unique=True))
            check("first migration", [(DDL, "CREATE TABLE")], emitted)
            raw = conn.connection.driver_connection
        check("migration commit", "IDLE", raw.info.transaction_status.name)
    finally:
        engine.dispose()


def duplicate(table, constraint):
    return dict(error="23505", schema_name="public", table_name=table, constraint_name=constraint)


def readback(conn):
    query(conn, "SELECT * FROM authors ORDER BY id",
          [dict(tag="SELECT 2", fields=AUTHOR, rows=[["1", "ivy"], ["2", "雪"]])])
    query(conn, "SELECT * FROM authors WHERE name='ivy'",
          [dict(tag="SELECT 1", fields=AUTHOR, rows=[["1", "ivy"]])])
    query(conn, "INSERT INTO authors VALUES(3,'雪')", [duplicate("authors", "authors_name_key")])
    query(conn, "INSERT INTO authors VALUES(1,'oak')", [duplicate("authors", "authors_pkey")])
    query(conn, "DROP INDEX authors_name_key", [dict(error="2BP01")])
    query(conn, "SELECT a.attname, a.attnotnull FROM pg_catalog.pg_attribute a "
          "JOIN pg_catalog.pg_class t ON t.oid=a.attrelid WHERE t.relname='authors' "
          "AND a.attname IN ('id','name') ORDER BY a.attname",
          [dict(tag="SELECT 2", fields=[["attname", 19, -1], ["attnotnull", 16, -1]],
                rows=[["id", "t"], ["name", "t"]])])
    query(conn, "SELECT c.conname,c.contype,i.indisprimary,i.indisunique,"
          "pg_catalog.pg_get_constraintdef(c.oid,true),pg_catalog.pg_get_indexdef(i.indexrelid,0,true) "
          "FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_index i ON i.indexrelid=c.conindid "
          "JOIN pg_catalog.pg_class t ON t.oid=i.indrelid WHERE t.relname='authors' ORDER BY c.conname",
          [dict(tag="SELECT 2", fields=[["conname", 19, -1], ["contype", 18, -1],
                                        ["indisprimary", 16, -1], ["indisunique", 16, -1],
                                        ["pg_get_constraintdef", 25, -1], ["pg_get_indexdef", 25, -1]],
                rows=[["authors_name_key", "u", "f", "t", "UNIQUE (name)",
                       "CREATE UNIQUE INDEX authors_name_key ON authors USING btree (name)"],
                      ["authors_pkey", "p", "t", "t", "PRIMARY KEY (id)",
                       "CREATE UNIQUE INDEX authors_pkey ON authors USING btree (id)"]])])
    query(conn, "INSERT INTO aliases VALUES (7,'red',8)", [duplicate("aliases", "aliases_label_key1")])
    query(conn, "SELECT c.conname, c.contype FROM pg_catalog.pg_constraint c "
          "JOIN pg_catalog.pg_class t ON t.oid=c.conrelid WHERE t.relname='authors' ORDER BY c.conname",
          [dict(tag="SELECT 4", fields=[["conname", 19, -1], ["contype", 18, -1]],
                rows=[["authors_id_not_null", "n"], ["authors_name_key", "u"],
                      ["authors_name_not_null", "n"], ["authors_pkey", "p"]])])


def django_create(conn):
    query(conn, "BEGIN", [dict(tag="BEGIN")], "INTRANS")
    query(conn, DJANGO["sql"].removeprefix("statement: "), [dict(tag="CREATE TABLE")], "INTRANS")
    query(conn, "INSERT INTO authors VALUES(1,'ivy')", [dict(tag="INSERT 0 1")], "INTRANS")
    query(conn, "INSERT INTO authors VALUES(2,'ivy')", [duplicate("authors", "authors_name_key")], "INERROR")
    query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])


def exercise(conn):
    query(conn, "INSERT INTO authors VALUES(1,'ivy'),(2,'雪')", [dict(tag="INSERT 0 2")])
    for values, column in [("3,NULL", "name"), ("NULL,'oak'", "id")]:
        query(conn, f"INSERT INTO authors VALUES({values})",
              [dict(error="23502", schema_name="public", table_name="authors", column_name=column)])
    query(conn, "BEGIN; UPDATE authors SET name='elm' WHERE id=2; UPDATE authors SET name='ivy' WHERE id=2",
          [dict(tag="BEGIN"), dict(tag="UPDATE 1"), duplicate("authors", "authors_name_key")], "INERROR")
    query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])
    query(conn, "INSERT INTO authors VALUES (3,'elm'),(4,'elm')", [duplicate("authors", "authors_name_key")])
    query(conn, "INSERT INTO authors VALUES (3,'elm'); DELETE FROM authors WHERE name='elm'",
          [dict(tag="INSERT 0 1"), dict(tag="DELETE 1")])
    query(conn, "CREATE TABLE labels(k text UNIQUE)", [dict(tag="CREATE TABLE")])
    query(conn, "INSERT INTO labels VALUES(NULL),(NULL),('leaf')", [dict(tag="INSERT 0 3")])
    query(conn, "INSERT INTO labels VALUES('leaf')", [duplicate("labels", "labels_k_key")])
    query(conn, "CREATE TABLE aliases_label_key(i integer)", [dict(tag="CREATE TABLE")])
    ddl = ("CREATE TABLE aliases(UNIQUE(label), id integer, label text, rank bigint, PRIMARY KEY(id), "
           "UNIQUE(rank), UNIQUE(id), UNIQUE(label))")
    query(conn, f"BEGIN; {ddl}; ROLLBACK", [dict(tag=t) for t in ("BEGIN", "CREATE TABLE", "ROLLBACK")])
    query(conn, ddl, [dict(tag="CREATE TABLE")])
    query(conn, "INSERT INTO aliases VALUES(NULL,NULL,NULL)",
          [dict(error="23502", schema_name="public", table_name="aliases", column_name="id")])
    query(conn, "INSERT INTO aliases VALUES(1,NULL,NULL),(2,NULL,NULL),(3,'red',4)", [dict(tag="INSERT 0 3")])
    query(conn, "INSERT INTO aliases VALUES(4,'blue',4)", [duplicate("aliases", "aliases_rank_key")])
    query(conn, "UPDATE aliases SET label=NULL WHERE id=3; UPDATE aliases SET label='red' WHERE id=2",
          [dict(tag="UPDATE 1"), dict(tag="UPDATE 1")])
    query(conn, "SELECT * FROM aliases ORDER BY id",
          [dict(tag="SELECT 3", fields=[["id", 23, -1], ["label", 25, -1], ["rank", 20, -1]],
                rows=[["1", None, None], ["2", "red", None], ["3", None, "4"]])])
    for clause, code in [("UNIQUE(z)", "42703"), ("PRIMARY KEY(z)", "42703"),
                         ("PRIMARY KEY(i), PRIMARY KEY(i)", "42P16")]:
        sql = f"CREATE TABLE t(i int, {clause})"
        query(conn, sql, [dict(error=code, statement_position=str(sql.rindex(clause.split(", ")[-1]) + 1))])
    table, column = "猫" * 20, "山" * 19
    query(conn, f"CREATE TABLE {table} ({column} text, UNIQUE ({column}))", [dict(tag="CREATE TABLE")])
    query(conn, f"INSERT INTO {table} VALUES('x'),('x')", [duplicate(table, "猫" * 9 + "_" + "山" * 9 + "_key")])
    readback(conn)


def main(executable=None):
    check("versions", ("2.0.54", "1.19.1", "3.3.6"), (sa.__version__, alembic.__version__, psycopg.__version__))
    for name in list(os.environ):
        if name.startswith("PG"):
            del os.environ[name]
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        local["configure"](root)
        port = local["free_port"]()
        with local["postgres_reference"](root, port):
            with psycopg.connect(local["client"]["local_dsn"]("127.0.0.1", port), autocommit=True) as conn:
                django_create(conn)
            migrate(port)
            with psycopg.connect(local["client"]["local_dsn"]("127.0.0.1", port), autocommit=True) as conn:
                exercise(conn)
                try:
                    query(conn, "INSERT INTO authors VALUES(3,'ivy')", [duplicate("authors", "authors_pkey")])
                except AssertionError as error:
                    check("detected wrong constraint", [duplicate("authors", "authors_name_key")],
                          error.args[0][2]["results"])
                else:
                    raise AssertionError("missed constraint mutation")
            with psycopg.connect(local["client"]["local_dsn"]("127.0.0.1", port), autocommit=True) as conn:
                readback(conn)
        print("PostgreSQL 18.7 matched Alembic and rejected a swapped constraint name.", flush=True)
        if executable is None:
            return
        with local["running"](executable, root / "db", port) as (_, conn):
            django_create(conn)
            migrate(port)
            exercise(conn)
        with local["running"](executable, root / "db", port) as (_, conn):
            readback(conn)
        print("Blood matched the first Alembic table, constraints and restart.")


if __name__ == "__main__":
    main(*sys.argv[1:])
