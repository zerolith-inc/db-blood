"""Compare single-column ORM references and row-lock schedules on clean main endpoints."""
import json
import os
import select
from pathlib import Path
import runpy
import socket
import sys
import time

import psycopg

probe = runpy.run_path(str(Path(__file__).with_name("bytea_process.py")))
local, check = probe["local"], probe["check"]
query = local["query"]
frames = local["frames"]
wire = frames["wire"]
SOURCE = Path(__file__).with_name("postgres") / "orm"
PARENT = "CREATE TABLE authors (id integer PRIMARY KEY, name text NOT NULL UNIQUE)"
CHILD = "CREATE TABLE books (id integer PRIMARY KEY, author_id integer NOT NULL)"
INSERT = "INSERT INTO books VALUES (10,1)"
DELETE = "DELETE FROM authors WHERE id=1"
UPDATE = "UPDATE authors SET id=2 WHERE id=1"
FORCE = "SET CONSTRAINTS ALL IMMEDIATE"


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


def trials(conn, client):
    deferred = client == "django"
    metadata(conn, client)
    for sql in (UPDATE, DELETE):
        tx(conn, "BEGIN", "BEGIN")
        tx(conn, "INSERT INTO authors VALUES(1,'ivy')", "INSERT 0 1")
        tx(conn, INSERT, "INSERT 0 1")
        if deferred:
            tx(conn, sql, "UPDATE 1" if sql == UPDATE else "DELETE 1")
            query(conn, FORCE, [violation(client)], "INERROR")
        elif client == "prisma" and sql == UPDATE:
            tx(conn, sql, "UPDATE 1")
            check("cascade", [(10, 2)], conn.execute("SELECT id,author_id FROM books").fetchall())
        else:
            query(conn, sql, [violation(client, "23001" if client == "prisma" else "23503")], "INERROR")
        query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])
    tx(conn, "BEGIN", "BEGIN")
    tx(conn, "INSERT INTO authors VALUES(2,'other')", "INSERT 0 1")
    if deferred:
        tx(conn, INSERT, "INSERT 0 1")
        query(conn, "COMMIT", [violation(client)])
    else:
        query(conn, INSERT, [violation(client)], "INERROR")
        query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])
    check("rolled back", [], conn.execute("SELECT * FROM authors").fetchall())
    check("rolled back child", [], conn.execute("SELECT * FROM books").fetchall())


def sync_failure(conn):
    with socket.socket(fileno=os.dup(conn.pgconn.socket)) as sock, sock.makefile("rb") as reader:
        sock.settimeout(5)
        sock.sendall(wire["parse"]("", INSERT) + wire["bind"]("", "") +
                     wire["execute"]("") + wire["message"](b"S"))
        error = sorted([b"C23503", b"spublic", b"tbooks", b"n" + constraint("django").encode()])
        for expected in (wire["PARSED"], wire["BOUND"], wire["complete"]("INSERT 0 1"),
                         (b"E", error), (b"Z", b"I")):
            check("deferred Sync", expected, frames["receive"](reader))
    check("after Sync", [], conn.execute("SELECT * FROM books").fetchall())


def race(conn, deferred, child_first, commit, reference):
    # PostgreSQL supplies the positive lock witness. Blood must also leave
    # the waiting request outstanding until release and return the same result.
    query(conn, "INSERT INTO authors VALUES(1,'ivy')", [dict(tag="INSERT 0 1")])
    with psycopg.connect(conn.info.dsn, autocommit=True) as peer:
        tx(conn, "BEGIN", "BEGIN")
        tx(conn, INSERT if child_first else DELETE, "INSERT 0 1" if child_first else "DELETE 1")
        if deferred:
            tx(peer, "BEGIN", "BEGIN")
            tx(peer, INSERT, "INSERT 0 1")
        sql = "COMMIT" if deferred else DELETE if child_first else INSERT
        tag = "COMMIT" if deferred else "DELETE 1" if child_first else "INSERT 0 1"
        expected = [violation("django" if deferred else "sqlalchemy") if commit else dict(tag=tag)]
        peer.pgconn.send_query(sql.encode())
        if reference:
            local["reference_wait"](conn, time.monotonic() + 4)
        if select.select([peer.pgconn.socket], [], [], 0.08)[0]:
            raise AssertionError(("missing wait", sql))
        end = "COMMIT" if commit else "ROLLBACK"
        query(conn, end, [dict(tag=end)])
        if not select.select([peer.pgconn.socket], [], [], 5)[0]:
            raise AssertionError(("still blocked", sql))
        check(sql, expected, [local["response"](peer.pgconn.get_result())])
        check(sql, None, peer.pgconn.get_result())
        check(sql, "IDLE", peer.info.transaction_status.name)
    remains = commit == child_first
    check("parent after wait", [(1,)] if remains else [], conn.execute("SELECT id FROM authors").fetchall())
    check("child after wait", [(10,)] if remains else [], conn.execute("SELECT id FROM books").fetchall())
    conn.execute("DELETE FROM books")
    conn.execute("DELETE FROM authors")


def precedence(conn, reference):
    query(conn, "INSERT INTO books VALUES(1,9),(1,8)",
          [dict(error="23505", schema_name="public", table_name="books", constraint_name="books_pkey")])
    query(conn, "CREATE TABLE c(id integer PRIMARY KEY, k integer, "
                "CONSTRAINT c_pkey FOREIGN KEY(k) REFERENCES authors(id))", [dict(error="42710")])
    query(conn, "INSERT INTO authors VALUES(1,'ivy')", [dict(tag="INSERT 0 1")])
    # PostgreSQL treats changes to any ordinary unique key as key changes.
    query(conn, "ALTER TABLE authors ADD COLUMN label text", [dict(tag="ALTER TABLE")])
    tx(conn, "BEGIN", "BEGIN")
    tx(conn, "UPDATE authors SET name='elm'", "UPDATE 1")
    with psycopg.connect(conn.info.dsn, autocommit=True) as peer:
        peer.pgconn.send_query(INSERT.encode())
        if reference:
            local["reference_wait"](conn, time.monotonic() + 4)
        if select.select([peer.pgconn.socket], [], [], 0.08)[0]:
            raise AssertionError("unique key UPDATE did not block a parent lookup")
        query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])
        if not select.select([peer.pgconn.socket], [], [], 5)[0]:
            raise AssertionError("parent lookup still blocked")
        check("child insert", dict(tag="INSERT 0 1"), local["response"](peer.pgconn.get_result()))
        check("child insert", None, peer.pgconn.get_result())
    conn.execute("DELETE FROM books")
    tx(conn, "BEGIN", "BEGIN")
    tx(conn, "UPDATE authors SET label='elm'", "UPDATE 1")
    with psycopg.connect(conn.info.dsn, autocommit=True) as peer:
        peer.pgconn.send_query(INSERT.encode())
        if not select.select([peer.pgconn.socket], [], [], 5)[0]:
            raise AssertionError("non-key UPDATE blocked a parent lookup")
        check("child insert", dict(tag="INSERT 0 1"), local["response"](peer.pgconn.get_result()))
        check("child insert", None, peer.pgconn.get_result())
    query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])
    conn.execute("DELETE FROM books")
    conn.execute("DELETE FROM authors")


def index_wait(conn, reference):
    query(conn, "INSERT INTO authors VALUES(1,'ivy')", [dict(tag="INSERT 0 1")])
    query(conn, INSERT, [dict(tag="INSERT 0 1")])
    tx(conn, "BEGIN", "BEGIN")
    tx(conn, "CREATE INDEX fk_idx ON books(author_id)", "CREATE INDEX")
    with psycopg.connect(conn.info.dsn, autocommit=True) as peer:
        peer.pgconn.send_query(UPDATE.encode())
        if reference:
            local["reference_wait"](conn, time.monotonic() + 4)
        if select.select([peer.pgconn.socket], [], [], 0.08)[0]:
            raise AssertionError("cascade did not wait for index DDL")
        query(conn, "COMMIT", [dict(tag="COMMIT")])
        if not select.select([peer.pgconn.socket], [], [], 5)[0]:
            raise AssertionError("cascade still blocked")
        check("cascade", dict(tag="UPDATE 1"), local["response"](peer.pgconn.get_result()))
        check("cascade", None, peer.pgconn.get_result())
    check("new index", [(10,)], conn.execute("SELECT id FROM books WHERE author_id=2").fetchall())
    conn.execute("DELETE FROM books")
    conn.execute("DELETE FROM authors")


def exercise(conn, client, reference):
    if client == "django":
        # Validate existing rows even for an initially deferred constraint.
        tx(conn, "BEGIN", "BEGIN")
        tx(conn, PARENT, "CREATE TABLE")
        tx(conn, CHILD, "CREATE TABLE")
        tx(conn, INSERT, "INSERT 0 1")
        query(conn, emitted("django", 6), [violation("django")], "INERROR")
        query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])
    tx(conn, "BEGIN", "BEGIN")
    for sql in create(client):
        tx(conn, sql, "ALTER TABLE" if sql.lstrip().startswith("ALTER") else
           "CREATE INDEX" if sql.startswith("CREATE INDEX") else "CREATE TABLE")
    metadata(conn, client)
    query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])
    for sql in create(client):
        conn.execute(sql)
    trials(conn, client)
    if client == "prisma":
        index_wait(conn, reference)
    if client == "sqlalchemy":
        precedence(conn, reference)
        for child_first in (False, True):
            for commit in (False, True):
                race(conn, False, child_first, commit, reference)
    if client == "django":
        sync_failure(conn)
        for commit in (False, True):
            race(conn, True, False, commit, reference)
        tx(conn, "BEGIN", "BEGIN")
        tx(conn, INSERT, "INSERT 0 1")
        tx(conn, "SAVEPOINT s", "SAVEPOINT")
        query(conn, FORCE, [violation(client)], "INERROR")
        tx(conn, "ROLLBACK TO s", "ROLLBACK")
        tx(conn, "INSERT INTO authors VALUES(1,'ivy')", "INSERT 0 1")
        tx(conn, FORCE, "SET CONSTRAINTS")
        query(conn, "UPDATE books SET author_id=3", [violation(client)], "INERROR")
        query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])

    if reference:
        try:
            query(conn, INSERT, [violation(client, "23001")])
        except AssertionError as error:
            check("wrong SQLSTATE", [violation(client)], error.args[0][2]["results"])
        else:
            raise AssertionError("missed orphan diagnostic mutation")


def main(executable=None):
    import tempfile
    for client in ("sqlalchemy", "drizzle", "active_record", "prisma", "django"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local["configure"](root)
            port = local["free_port"]()
            with local["postgres_reference"](root, port):
                dsn = probe["client"]["local_dsn"](local["HOST"], port)
                with psycopg.connect(dsn, autocommit=True) as conn:
                    exercise(conn, client, True)
                with psycopg.connect(dsn, autocommit=True) as fresh:
                    trials(fresh, client)
            print(f"{client}: PostgreSQL 18.7 matched and rejected the mutation", flush=True)
            if executable:
                with local["running"](executable, root / "db", port) as (_, conn):
                    exercise(conn, client, False)
                with local["running"](executable, root / "db", port) as (_, conn):
                    trials(conn, client)
                print(f"{client}: Blood matched including restart", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
