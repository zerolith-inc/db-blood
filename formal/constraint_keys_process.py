"""Compare constraint and index key ordinals with PostgreSQL 18.7."""
from collections import Counter
from pathlib import Path
import runpy
import sys

from psycopg import pq

foreign = runpy.run_path(str(Path(__file__).with_name("foreign_process.py")))
check = foreign["check"]


def emitted(client, line):
    return foreign["emitted"](client, line).removeprefix("execute <unnamed>: ")


RAILS = emitted("active_record", 15)
DJANGO = emitted("django", 9)
# Exercise the inner generator with varying dimensions independently of the outer aggregate.
INNER = "SELECT " + emitted("sqlalchemy", 16).split("JOIN (SELECT ", 1)[1].split(") AS con ON", 1)[0]
KEYS = """SELECT c.conname, c.contype, c.conkey, c.confkey, c.conkey[1], c.confkey[1],
       c.conkey[2], c.connamespace, c.conrelid, c.confrelid
       FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_class t ON c.conrelid=t.oid
       WHERE t.relname='books' ORDER BY c.conname"""
INDEX = """SELECT i.indkey, i.indnkeyatts, i.indnullsnotdistinct, i.indkey[0], i.indkey[1]
           FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class t ON t.oid=i.indrelid
           WHERE t.relname='authors'"""
VARIANT = ['CREATE TABLE authors (label text UNIQUE, "key.id" integer PRIMARY KEY)',
           'CREATE TABLE books (id integer PRIMARY KEY, dummy text, "author,id" integer REFERENCES authors("key.id"))']


def observe(conn, sql, fmt, ids, params=None):
    r = conn.pgconn.exec_params(sql.encode(), params, result_format=fmt)
    if r.status != pq.ExecStatus.TUPLES_OK:
        raise AssertionError((sql, r.error_message))
    fields = [(r.fname(i), r.ftype(i), r.ftable(i), r.ftablecol(i), r.fsize(i), r.fmod(i), r.fformat(i))
              for i in range(r.nfields)]
    rows = []
    for j in range(r.ntuples):
        row = []
        for i in range(r.nfields):
            value = r.get_value(j, i)
            if value is not None and r.ftype(i) == 26:
                oid = int.from_bytes(value) if fmt else int(value)
                if oid not in (0, 2200) and (r.ftable(i), r.ftablecol(i)) != (1249, 3):
                    value = ids[oid]
            row.append(value)
        rows.append(tuple(row))
    return fields, rows if sql == KEYS else Counter(rows)


def snapshot(conn):
    ids = {conn.pgconn.exec_(f"SELECT * FROM {name}".encode()).ftable(0): name for name in ("authors", "books")}
    check("distinct tables", 2, len(ids))
    authors = next(oid for oid, name in ids.items() if name == "authors")
    owners = conn.execute("""SELECT c.oid,c.conindid FROM pg_catalog.pg_constraint c
        JOIN pg_catalog.pg_class t ON c.conrelid=t.oid
        WHERE t.relname IN ('authors','books') AND c.contype IN ('u','p') ORDER BY c.conname""").fetchall()
    check("distinct constraint and backing index OIDs", 2 * len(owners), len({oid for pair in owners for oid in pair}))
    results = []
    for fmt in (0, 1):
        for sql in (RAILS, DJANGO, KEYS, INDEX):
            results.append(observe(conn, sql, fmt, ids))
        for dimension, kind in [(b"1", b"u"), (b"1", b"p"), (b"2", b"p"), (b"1", b"x")]:
            results.append(observe(conn, INNER, fmt, ids, [dimension, kind, str(authors).encode()]))
        for statement, params in [
            (emitted("sqlalchemy", 16), [b"1", b"u", str(authors).encode()]),
            (emitted("sqlalchemy", 17), [b"always", b"a", b"start", b"increment", b"minvalue", b"maxvalue",
                                         b"cache", b"cycle", b"", b"0", b"0", b"r", b"p", b"f", b"v", b"m",
                                         b"pg_catalog", b"books"]),
            (emitted("sqlalchemy", 18), [b"t", b"0", b"d"]),
            (emitted("sqlalchemy", 19), [b"e"]),
            (emitted("django", 10), None),
            (emitted("active_record", 17), None),
            ("""SELECT attrelid, array_agg(attname ORDER BY attnum DESC),
                       array_agg(attname::text ORDER BY attnum), min(attnum), bool_and(attnotnull)
                FROM pg_attribute WHERE attrelid='authors'::regclass AND attnum > 0 GROUP BY attrelid""", None),
        ]:
            results.append(observe(conn, statement, fmt, ids, params))
    return (ids, owners), results


def compare(client, expected, actual):
    for i, (before, after) in enumerate(zip(expected, actual, strict=True)):
        check((client, i), before, after)


def run(client, ddl, executable):
    reference = []
    identities = []

    def exercise(conn):
        for sql in ddl:
            conn.execute(sql)
        ids, results = snapshot(conn)
        if not reference:
            check("one foreign key", 1, results[0][1].total())
            if client == "variant":
                check("non-first pair", (b"{3}", b"{2}"), next(iter(results[0][1]))[9:11])
                wrong = observe(conn, RAILS.replace("c.conkey[1]", "c.confkey[1]"), 0, ids[0])
                try:
                    compare(client, results, [wrong, *results[1:]])
                except AssertionError as error:
                    check("wrong column", (client, 0), error.args[0][0])
                else:
                    raise AssertionError("accepted a swapped column")
            reference.extend(results)
        else:
            compare(client, reference, results)
        identities.append(ids)
        with conn.transaction(force_rollback=True):
            conn.execute("CREATE TEMP TABLE books (id integer PRIMARY KEY)")
            check("temporary shadow", [], conn.execute(RAILS.replace("t3.nspname = ANY (current_schemas(false))",
                                                                   "pg_catalog.pg_table_is_visible(t1.oid)")).fetchall())
            check("temporary constraints", 2, len(conn.execute(DJANGO).fetchall()))
        compare(client, reference, snapshot(conn)[1])

    def reopened(conn):
        ids, results = snapshot(conn)
        check("stable OIDs", identities[-1], ids)
        compare(client, reference, results)

    foreign["probe"]["run"](executable, exercise, reopened)


if __name__ == "__main__":
    for name, statements in [
        ("active_record", [emitted("active_record", i) for i in range(10, 15)]),
        ("django", [emitted("django", i) for i in range(2, 8)]),
        ("sqlalchemy", foreign["create"]("sqlalchemy")),
        ("variant", VARIANT),
    ]:
        run(name, statements, sys.argv[1] if len(sys.argv) > 1 else None)
