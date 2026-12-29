"""Replay Prisma's named keys and standalone unique index on clean main databases."""
from pathlib import Path
import runpy
import sys
import tempfile

import psycopg

foreign = runpy.run_path(str(Path(__file__).with_name("foreign_process.py")))
local, check, query = foreign["local"], foreign["check"], foreign["query"]
# The public schema bootstrap is a separate capability. Keep the remaining
# four statements, comments and statement boundaries exactly as emitted.
migration = foreign["emitted"]("prisma", 3)
ddl = migration[migration.index("-- CreateTable"):]
tags = [dict(tag=t) for t in ("CREATE TABLE", "CREATE TABLE", "CREATE INDEX", "ALTER TABLE")]
build = 'CREATE UNIQUE INDEX "Alias Key" ON aliases(label)'


def duplicate(table, name):
    return dict(error="23505", schema_name="public", table_name=table, constraint_name=name)


def catalog(conn, *, mutation=False):
    rows = conn.execute("""
        SELECT i.relname,x.indisprimary,x.indisunique,pg_catalog.pg_get_indexdef(i.oid,0,true),i.oid
        FROM pg_catalog.pg_class i JOIN pg_catalog.pg_index x ON i.oid=x.indexrelid
        JOIN pg_catalog.pg_class t ON t.oid=x.indrelid
        WHERE t.relname IN ('authors','aliases') ORDER BY i.relname""").fetchall()
    expected = [
        ("Alias Key", False, True, 'CREATE UNIQUE INDEX "Alias Key" ON aliases USING btree (label)'),
        ("My PK", True, True, 'CREATE UNIQUE INDEX "My PK" ON aliases USING btree (id)'),
        ("aliases_other_key", False, True, "CREATE UNIQUE INDEX aliases_other_key ON aliases USING btree (other)"),
        ("authors_name_key", False, True, "CREATE UNIQUE INDEX authors_name_key ON authors USING btree (name)"),
        ("authors_pkey", True, True, "CREATE UNIQUE INDEX authors_pkey ON authors USING btree (id)"),
    ]
    check("index flags and definitions", expected, [row[:4] for row in rows])
    indexes = {row[0]: row[4] for row in rows}
    constraints = conn.execute("""
        SELECT c.conname,c.contype,c.conindid,c.oid
        FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_class t ON t.oid=c.conrelid
        WHERE t.relname IN ('authors','aliases') AND c.contype IN ('p','u') ORDER BY c.conname""").fetchall()
    owned = [("My PK", "p"), ("aliases_other_key", "u"), ("authors_pkey", "p")]
    if mutation:
        owned.insert(0, ("Alias Key", "u"))
    check("constraint ownership", [(name, kind, indexes[name]) for name, kind in owned],
          [row[:3] for row in constraints])
    identities = list(indexes.values()) + [row[3] for row in constraints]
    check("distinct constraint and index identities", 8, len(set(identities)))
    return identities


def exercise(conn):
    query(conn, "BEGIN", [dict(tag="BEGIN")], "INTRANS")
    query(conn, ddl, tags, "INTRANS")
    foreign["metadata"](conn, "prisma")
    query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])
    query(conn, ddl, tags)
    query(conn, 'CREATE TABLE aliases (CONSTRAINT "My PK" PRIMARY KEY (id), '
          'id integer, label text, other integer UNIQUE)', [dict(tag="CREATE TABLE")])
    for sql, code in [
        ('CREATE TABLE other (id integer, CONSTRAINT "My PK" PRIMARY KEY (id))', "42P07"),
        ('CREATE TABLE other (id integer, CONSTRAINT other_id_not_null PRIMARY KEY (id))', "42710"),
        ('CREATE UNIQUE INDEX "My PK" ON aliases(label)', "42P07"),
        ('CREATE UNIQUE INDEX nope ON aliases(missing)', "42703"),
        ('DROP INDEX "My PK"', "2BP01"),
        ('DROP INDEX aliases_other_key', "2BP01"),
    ]:
        query(conn, sql, [dict(error=code)])
    missing = "CREATE TABLE other (id integer, CONSTRAINT gone PRIMARY KEY (missing))"
    query(conn, missing, [dict(error="42703", statement_position=str(missing.index("CONSTRAINT") + 1))])
    query(conn, "INSERT INTO aliases VALUES(1,'x',1),(2,'x',2),(3,NULL,NULL),(4,NULL,NULL)",
          [dict(tag="INSERT 0 4")])
    query(conn, build, [duplicate("aliases", "Alias Key")])
    query(conn, "UPDATE aliases SET label='y' WHERE id=2", [dict(tag="UPDATE 1")])
    query(conn, build, [dict(tag="CREATE INDEX")])
    query(conn, "BEGIN", [dict(tag="BEGIN")], "INTRANS")
    query(conn, 'DROP INDEX "Alias Key"', [dict(tag="DROP INDEX")], "INTRANS")
    query(conn, "INSERT INTO aliases VALUES(5,'x',NULL)", [dict(tag="INSERT 0 1")], "INTRANS")
    query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])
    query(conn, "INSERT INTO aliases VALUES(5,'x',NULL)", [duplicate("aliases", "Alias Key")])
    query(conn, 'DROP INDEX "Alias Key"', [dict(tag="DROP INDEX")])
    query(conn, build, [dict(tag="CREATE INDEX")])
    query(conn, "INSERT INTO authors VALUES(1,'ivy'),(2,'elm')", [dict(tag="INSERT 0 2")])
    query(conn, "INSERT INTO books VALUES(10,1,NULL)", [dict(tag="INSERT 0 1")])
    return catalog(conn)


def readback(conn, ids):
    check("reopened catalog", ids, catalog(conn))
    foreign["metadata"](conn, "prisma")
    query(conn, "INSERT INTO aliases VALUES(1,'new',NULL)", [duplicate("aliases", "My PK")])
    query(conn, "INSERT INTO aliases VALUES(5,'new',NULL),(6,'x',NULL)", [duplicate("aliases", "Alias Key")])
    query(conn, "UPDATE aliases SET label='y' WHERE id=1", [duplicate("aliases", "Alias Key")])
    check("atomic backfill and writes", [(1, "x"), (2, "y"), (3, None), (4, None)],
          conn.execute("SELECT id,label FROM aliases ORDER BY id").fetchall())
    check("indexed read", [(1,)], conn.execute("SELECT id FROM aliases WHERE label='x'").fetchall())
    query(conn, "INSERT INTO authors VALUES(3,'ivy')", [duplicate("authors", "authors_name_key")])
    query(conn, "UPDATE authors SET name='elm' WHERE id=1", [duplicate("authors", "authors_name_key")])
    query(conn, "DELETE FROM authors WHERE id=1", [foreign["violation"]("prisma", "23001")])
    query(conn, "BEGIN", [dict(tag="BEGIN")], "INTRANS")
    foreign["tx"](conn, "UPDATE authors SET id=3 WHERE id=1", "UPDATE 1")
    check("cascade", [(10, 3)], conn.execute("SELECT id,author_id FROM books").fetchall())
    query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])
    check("rollback", [(10, 1)], conn.execute("SELECT id,author_id FROM books").fetchall())


def main(executable=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        local["configure"](root)
        port = local["free_port"]()
        with local["postgres_reference"](root, port):
            dsn = foreign["probe"]["client"]["local_dsn"](local["HOST"], port)
            with psycopg.connect(dsn, autocommit=True) as conn:
                ids = exercise(conn)
                readback(conn, ids)
                try:
                    catalog(conn, mutation=True)
                except AssertionError as error:
                    check("mutation", "constraint ownership", error.args[0][0])
                else:
                    raise AssertionError("standalone index accepted as a constraint")
            with psycopg.connect(dsn, autocommit=True) as fresh:
                readback(fresh, ids)
        print("Prisma keys: PostgreSQL 18.7 matched and rejected the ownership mutation", flush=True)
        if executable:
            with local["running"](executable, root / "db", port) as (_, conn):
                ids = exercise(conn)
                readback(conn, ids)
            with local["running"](executable, root / "db", port) as (_, conn):
                readback(conn, ids)
            print("Prisma keys: Blood matched including restart", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
