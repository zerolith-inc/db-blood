"""SQL fragments of target-side review. PostgreSQL has no branch or budget API."""
import os

import psycopg


def require(actual, expected):
    if actual != expected:
        raise AssertionError((actual, expected))


def veto(conn, query, state):
    try:
        with conn.transaction():
            conn.execute(query)
    except psycopg.Error as error:
        require(error.sqlstate, state)
    else:
        raise AssertionError(f"expected {state} for {query}")


def target(conn):
    conn.execute("CREATE TEMP TABLE p (id int PRIMARY KEY)")
    conn.execute("CREATE TEMP TABLE c (id int PRIMARY KEY, parent int REFERENCES p ON DELETE CASCADE)")
    conn.execute("INSERT INTO p VALUES (1), (2)")
    # The source removed p(1) without seeing these main-only references.
    conn.execute("INSERT INTO c VALUES (10,1), (11,1), (12,2)")
    tables = "SELECT ARRAY(SELECT id FROM p ORDER BY id), ARRAY(SELECT id FROM c ORDER BY id)"
    with conn.transaction(force_rollback=True):
        require(conn.execute("DELETE FROM p WHERE id=1").statusmessage, "DELETE 1")
        require(conn.execute(tables).fetchall(), [([2], [12])])
    require(conn.execute(tables).fetchall(), [([1, 2], [10, 11, 12])])
    conn.execute("CREATE TEMP TABLE r (pid int REFERENCES p ON DELETE RESTRICT)")
    conn.execute("INSERT INTO r VALUES (1)")
    veto(conn, "DELETE FROM p WHERE id=1", "23001")
    require(conn.execute(tables).fetchall(), [([1, 2], [10, 11, 12])])

    conn.execute("CREATE TEMP TABLE a(id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY)")
    conn.execute("INSERT INTO a OVERRIDING SYSTEM VALUE VALUES (1)")
    veto(conn, "INSERT INTO a DEFAULT VALUES", "23505")
    require(conn.execute("INSERT INTO a DEFAULT VALUES RETURNING id").fetchall(), [(2,)])


def validation(conn):
    # A truthy Python integer, a prefix of two rows or a NULL must not pass.
    for query, expected in [
        ("SELECT true", True), ("SELECT false", False), ("SELECT NULL::boolean", False),
        ("SELECT true WHERE false", False), ("VALUES (true), (true)", False),
        ("SELECT 1", False), ("SELECT true, true", False),
    ]:
        result = conn.execute(query)
        valid = (len(result.description) == 1 and result.description[0].type_code == 16
                 and result.fetchall() == [(True,)])
        require(valid, expected)


with psycopg.connect(host=os.environ["ZDB_REFERENCE_SOCKET"], autocommit=True) as db:
    target(db)
    validation(db)
    print("Review: cascade, rollback, restriction, identity collision and 7 result shapes matched.")
