"""Compare single-column ORM references and row-lock schedules on clean main endpoints."""
import os
import select
import socket
import sys
import time
from pathlib import Path

import psycopg

from harness import local, wire
from harness.orm import CHILD, PARENT, constraint, create, emitted, metadata, tx, violation
from harness.sql import check, expect_raises, local_dsn, query, response

INSERT = "INSERT INTO books VALUES (10,1)"
DELETE = "DELETE FROM authors WHERE id=1"
UPDATE = "UPDATE authors SET id=2 WHERE id=1"
FORCE = "SET CONSTRAINTS ALL IMMEDIATE"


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
    session = wire.WireSession(socket.socket(fileno=os.dup(conn.pgconn.socket)), handshake=False)
    try:
        session.sock.settimeout(5)
        error = sorted([b"C23503", b"spublic", b"tbooks", b"n" + constraint("django").encode()])
        session.sync(wire.parse("", INSERT) + wire.bind("", "") + wire.execute(""),
                     wire.PARSED, wire.BOUND, wire.complete("INSERT 0 1"), (b"E", error))
    finally:
        session.close(terminate=False)
    check("after Sync", [], conn.execute("SELECT * FROM books").fetchall())


def blocked(conn, peer, sql, reference, end):
    peer.pgconn.send_query(sql.encode())
    if reference:
        local.reference_wait(conn, time.monotonic() + 4)
    if select.select([peer.pgconn.socket], [], [], 0.08)[0]:
        raise AssertionError(("missing wait", sql))
    query(conn, end, [dict(tag=end)])


def peer_result(peer, sql, expected):
    if not select.select([peer.pgconn.socket], [], [], 5)[0]:
        raise AssertionError(("still blocked", sql))
    check(sql, expected, response(peer.pgconn.get_result()))
    check(sql, None, peer.pgconn.get_result())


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
        expected = violation("django" if deferred else "sqlalchemy") if commit else dict(tag=tag)
        blocked(conn, peer, sql, reference, "COMMIT" if commit else "ROLLBACK")
        peer_result(peer, sql, expected)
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
    for column in ("name", "label"):
        tx(conn, "BEGIN", "BEGIN")
        tx(conn, f"UPDATE authors SET {column}='elm'", "UPDATE 1")
        with psycopg.connect(conn.info.dsn, autocommit=True) as peer:
            if column == "name":
                blocked(conn, peer, INSERT, reference, "ROLLBACK")
            else:
                peer.pgconn.send_query(INSERT.encode())
            peer_result(peer, INSERT, dict(tag="INSERT 0 1"))
        if column == "label":
            query(conn, "ROLLBACK", [dict(tag="ROLLBACK")])
        conn.execute("DELETE FROM books")
    conn.execute("DELETE FROM authors")


def index_wait(conn, reference):
    query(conn, "INSERT INTO authors VALUES(1,'ivy')", [dict(tag="INSERT 0 1")])
    query(conn, INSERT, [dict(tag="INSERT 0 1")])
    tx(conn, "BEGIN", "BEGIN")
    tx(conn, "CREATE INDEX fk_idx ON books(author_id)", "CREATE INDEX")
    with psycopg.connect(conn.info.dsn, autocommit=True) as peer:
        blocked(conn, peer, UPDATE, reference, "COMMIT")
        peer_result(peer, UPDATE, dict(tag="UPDATE 1"))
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
        error = expect_raises(AssertionError, query, conn, INSERT, [violation(client, "23001")])
        check("wrong SQLSTATE", [violation(client)], error.args[0][2]["results"])


def main(executable=None):
    import tempfile
    for client in ("sqlalchemy", "drizzle", "active_record", "prisma", "django"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            local.configure(root)
            port = local.free_port()
            with local.postgres_reference(root, port):
                dsn = local_dsn(local.HOST, port)
                with psycopg.connect(dsn, autocommit=True) as conn:
                    exercise(conn, client, True)
                with psycopg.connect(dsn, autocommit=True) as fresh:
                    trials(fresh, client)
            print(f"{client}: PostgreSQL 18.7 matched and rejected the mutation", flush=True)
            if executable:
                with local.running(executable, root / "db", port) as (_, conn):
                    exercise(conn, client, False)
                with local.running(executable, root / "db", port) as (_, conn):
                    trials(conn, client)
                print(f"{client}: Blood matched including restart", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
