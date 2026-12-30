"""SQL from the pinned ORM transcripts and shared foreign-key observations."""
import json
from pathlib import Path

from .sql import check, query

SOURCE = Path("formal/postgres/orm")
PARENT = "CREATE TABLE authors (id integer PRIMARY KEY, name text NOT NULL UNIQUE)"
CHILD = "CREATE TABLE books (id integer PRIMARY KEY, author_id integer NOT NULL)"


def emitted(client, line):
    record = json.loads((SOURCE / (client + ".jsonl")).read_text().splitlines()[line - 1])
    return record["sql"].removeprefix("statement: ")


def create(client):
    if client == "sqlalchemy":
        return [emitted(client, 11), emitted(client, 12), emitted(client, 13)]
    if client == "django":
        return [emitted(client, i) for i in (2, 3, 4, 6, 7)]
    if client == "drizzle":
        return [emitted(client, i) for i in (5, 6, 7)]
    if client == "active_record":
        # Keep the emitted named foreign key independent of SERIAL support.
        return [PARENT, emitted(client, 12).replace("serial", "integer"), emitted(client, 14)]
    return [PARENT, CHILD, emitted(client, 3).split("-- AddForeignKey\n")[1]]


def constraint(client):
    return {"prisma": "books_author_id_fkey", "django": "books_author_id_c90d3b48_fk_authors_id",
            "active_record": "fk_rails_53d51ce16a"}.get(client, "books_author_id_fkey")


def violation(client, code="23503"):
    return dict(error=code, schema_name="public", table_name="books", constraint_name=constraint(client))


def metadata(conn, client):
    deferred = client == "django"
    cascade = client == "prisma"
    definition = "FOREIGN KEY (author_id) REFERENCES authors(id)"
    if deferred:
        definition += " DEFERRABLE INITIALLY DEFERRED"
    if cascade:
        definition += " ON UPDATE CASCADE ON DELETE RESTRICT"
    sql = """SELECT f.conname, f.condeferrable, f.condeferred, f.convalidated, f.confupdtype,
        f.confdeltype, p.relname, i.relname, pg_catalog.pg_get_constraintdef(f.oid,true)
        FROM pg_catalog.pg_constraint f JOIN pg_catalog.pg_class c ON f.conrelid=c.oid
        JOIN pg_catalog.pg_class p ON f.confrelid=p.oid JOIN pg_catalog.pg_class i ON f.conindid=i.oid
        WHERE c.relname='books' AND f.contype='f'"""
    expected = [(constraint(client), deferred, deferred, True, "c" if cascade else "a",
                 "r" if cascade else "a", "authors", "authors_pkey", definition)]
    check(client, expected, conn.execute(sql).fetchall())


def tx(conn, sql, tag):
    query(conn, sql, [dict(tag=tag)], "INTRANS")


def statement(orm, index):
    fixture = SOURCE / f"{orm}.jsonl"
    return json.loads(fixture.read_text().splitlines()[index])["sql"].split(": ", 1)[1].encode()
