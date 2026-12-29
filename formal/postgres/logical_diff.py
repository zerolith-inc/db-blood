"""M6 logical diff fixtures. PostgreSQL supplies the views, not the expected edits.

Each side starts at a copy of the same committed database. Verify normalized
changes only. The caller must check endpoint identities, cuts and pagination
before passing a complete candidate to verify(). Never execute candidate SQL.
"""
from collections import Counter
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import tempfile

import psycopg
from psycopg.sql import Identifier, SQL


def fixtures():
    # One transcript per line. Each SQL string is a separate Simple Query.
    # Row images use their own cut's schema. Counts cover the entire row.
    cases, expected = {}, {}
    path = Path(__file__).resolve().parents[1] / "vectors" / "logical_diff.tsv"
    for line in path.read_text().splitlines():
        case, seed, left, right, changes = line.split("\t")
        if case in cases:
            raise ValueError(f"duplicate logical diff case: {case}")
        cases[case] = (json.loads(seed), json.loads(left), json.loads(right))
        expected[case] = json.loads(changes)
    required = {"demo", "divergent", "edits", "created", "replacement", "created_bag",
                "primary_name", "moved_index", "added_primary", "index_to_bag", "added_primary_row", "same_first", "dropped"}
    if missing := required - cases.keys():
        raise ValueError(f"missing logical diff cases: {missing}")
    return cases, expected


CASES, EXPECTED = fixtures()


def verify(case, candidate):
    """Compare both ordered sides, including edits that would cancel on replay."""
    # JSON distinguishes boolean and integer keys that Python considers equal.
    if json.dumps(candidate, sort_keys=True) != json.dumps(EXPECTED[case], sort_keys=True):
        raise AssertionError(("logical diff", case, EXPECTED[case], candidate))


def relations(conn, *, tables_only=False):
    return dict(conn.execute("""
        SELECT oid, relname FROM pg_class
        WHERE relnamespace = 'public'::regnamespace
          AND (relkind = 'r' OR (relkind = 'i' AND NOT %s))
    """, (tables_only,)).fetchall())


def duplicate_key(conn):
    # Probe the committed and reconstructed primary_name table alike. A
    # savepoint keeps the surrounding reconstruction usable after the error.
    try:
        with conn.transaction(force_rollback=True):
            conn.execute("INSERT INTO t(id) VALUES (1), (1)")
    except psycopg.errors.UniqueViolation as exc:
        return exc.sqlstate, exc.diag.constraint_name
    raise AssertionError("duplicate primary key accepted")


def table_columns(conn):
    return conn.execute("""
        SELECT table_name, column_name, data_type, is_nullable, column_default
        FROM information_schema.columns WHERE table_schema = 'public'
        ORDER BY table_name, ordinal_position
    """).fetchall()


def snapshot(conn, inherited, case, side):
    # Compare OIDs only within one database, before and after its own edits.
    # A fresh relation belongs to its side even if both sides chose the same
    # name and definition. Replay allocates unrelated OIDs for fresh objects.
    origins = {name: ("base", inherited[oid]) if oid in inherited else (side, name)
               for oid, name in relations(conn).items()}
    columns = table_columns(conn)
    indexes = conn.execute("""
        SELECT tablename, indexname, indexdef FROM pg_indexes
        WHERE schemaname = 'public' ORDER BY tablename, indexname
    """).fetchall()
    tables = sorted({name for name, *_ in columns})
    # The order of tied rows is unspecified. Compare complete rows with
    # multiplicity here. verify() separately checks the ordered edit stream.
    rows = {name: Counter(conn.execute(SQL("SELECT * FROM {}").format(Identifier(name))))
            for name in tables}
    duplicate = duplicate_key(conn) if case in ("primary_name", "added_primary") and side == "right" else None
    return dict(columns=columns, indexes=indexes, rows=rows, origins=origins, duplicate=duplicate)


def insert_row(base, table, row):
    inserted = base.execute(SQL("INSERT INTO {} VALUES ({}) RETURNING *").format(
        Identifier(table), SQL(",").join(SQL("%s") for _ in row)), row).fetchone()
    if inserted != tuple(row):
        raise AssertionError(("new row", row, inserted))


def reconstruct(base, changes, case, side):
    # Consume the full before-images before any schema edits, then add
    # after-images at their new widths. Discard the replay between sides.
    with base.transaction(force_rollback=True):
        inherited = relations(base)
        columns = table_columns(base)
        for op, table, *args in changes:
            if op in ("delete", "update"):
                old = args[0]
                removed = base.execute(SQL("DELETE FROM {} WHERE id = %s RETURNING *").format(
                    Identifier(table)), (old[0],)).fetchall()
                if removed != [tuple(old)]:
                    raise AssertionError(("old row", old, removed))
            elif op == "count":
                row, before, after = args
                names = [name for owner, name, *_ in columns if owner == table]
                width = len(names)
                if len(row) < width or (after == 0 and len(row) != width):
                    raise AssertionError(("old width", row, width))
                # An inherited index has no table columns. Inherited rows can
                # match a wider image only through NULL extension.
                removed = 0
                if names and all(value is None for value in row[width:]):
                    match_row = SQL(" AND ").join(
                        SQL("{} IS NOT DISTINCT FROM %s").format(Identifier(name)) for name in names)
                    removed = base.execute(SQL("DELETE FROM {} WHERE {}").format(
                        Identifier(table), match_row), row[:width]).rowcount
                if removed != before:
                    raise AssertionError(("old count", row, before, removed))

        for change in changes:
            match change:
                case ["create_table", table, [["id", "bigint", "primary_key"], [name, "text", "nullable"]]]:
                    base.execute(SQL("CREATE TABLE {} (id bigint PRIMARY KEY, {} text)").format(
                        Identifier(table), Identifier(name)))
                case ["create_table", table, [["id", "bigint", "primary_key"],
                                              [name, "text", "nullable"]], str(constraint)]:
                    base.execute(SQL("CREATE TABLE {} (id bigint CONSTRAINT {} PRIMARY KEY, {} text)").format(
                        Identifier(table), Identifier(constraint), Identifier(name)))
                case ["create_table", table, [["v", "text", "nullable"]]]:
                    base.execute(SQL("CREATE TABLE {} (v text)").format(Identifier(table)))
                case ["add_column", table, name, "bigint", "primary_key", *names] if len(names) <= 1:
                    clause = SQL("CONSTRAINT {} ").format(Identifier(names[0])) if names else SQL("")
                    base.execute(SQL("ALTER TABLE {} ADD COLUMN {} bigint {}PRIMARY KEY").format(
                        Identifier(table), Identifier(name), clause))
                case ["add_column", table, name, "text", "nullable"]:
                    base.execute(SQL("ALTER TABLE {} ADD COLUMN {} text").format(
                        Identifier(table), Identifier(name)))
                case ["drop_table", table]:
                    if base.execute(SQL("SELECT 1 FROM {} LIMIT 1").format(Identifier(table))).fetchone():
                        raise AssertionError(("missing before-image", table))
                    base.execute(SQL("DROP TABLE {}").format(Identifier(table)))
                case ["drop_index", table, name, column]:
                    old = base.execute("""
                        SELECT pg_get_indexdef(indexrelid, 1, false) FROM pg_index
                        WHERE indexrelid = %s::regclass AND indrelid = %s::regclass
                        AND indnatts = 1
                    """, (name, table)).fetchone()
                    if old != (column,):
                        raise AssertionError(("old index", change, old))
                    base.execute(SQL("DROP INDEX {}").format(Identifier(name)))
                case ["create_index", table, name, column]:
                    base.execute(SQL("CREATE INDEX {} ON {} ({})").format(
                        Identifier(name), Identifier(table), Identifier(column)))
                case ["insert", table, row] | ["update", table, _, row]:
                    insert_row(base, table, row)
                case ["count", table, row, _, after]:
                    for _ in range(after):
                        insert_row(base, table, row)
                case ["delete", _, _]:
                    pass
                case _:
                    raise AssertionError(("unexpected change", change))
        return snapshot(base, inherited, case, side)


def check_view(case, side, expected, actual):
    for part in ("columns", "duplicate", "indexes", "rows", "origins"):
        if expected[part] != actual[part]:
            raise AssertionError((case, side, part, expected[part], actual[part]))


def reject(label, check, *args):
    try:
        check(*args)
    except AssertionError as exc:
        if exc.args[0][:len(label)] != label:
            raise
    else:
        raise AssertionError(("missed mutation", label))


def candidate_controls():
    # One alteration per candidate. Some (e.g. reporting a reverted edit)
    # leave the reconstructed endpoint unchanged and require exact comparison.
    left, right = EXPECTED["edits"]["left"], EXPECTED["edits"]["right"]
    mutations = [
        ("demo", "right", EXPECTED["demo"]["right"][1:]),
        ("divergent", "left", []),
        ("divergent", "left", [*EXPECTED["divergent"]["left"],
                               ["update", "items", [2, "keep"], [2, "keep", None]]]),
        ("edits", "right", [*right, ["update", "items", [2, "keep"], [2, "draft", None]]]),
        ("edits", "left", [*left[:3], ["update", "items", [2, "keep"], [3, "keep"]]]),
        ("edits", "left", [*left, ["add_column", "items", "pending", "text", "nullable"]]),
        ("edits", "left", [*left, ["counter", "items", 3]]),
        ("edits", "right", [*right, ["locator", "bag", 4]]),
        ("edits", "right", [right[1], right[0], *right[2:]]),
    ]
    for case, side, changes in mutations:
        reject(("logical diff", case), verify, case, EXPECTED[case] | {side: changes})
    return len(mutations)


def replay_controls(case, base, views):
    # Challenge the fixtures themselves against PostgreSQL, then require the
    # same mutations to fail as candidate output.
    left, right = EXPECTED[case]["left"], EXPECTED[case]["right"]
    bad_views, bad_images = [], []
    if case == "edits":
        bad_views = [
            ("right", "columns", [*right, ["add_column", "items", "pending", "text", "nullable"]]),
            ("right", "indexes", [*right[:3], left[1], right[4]]),
            ("right", "rows", [["count", "bag", [None], 2, 0], *right[1:]]),
        ]
        bad_images = [
            ("old count", [["count", "bag", [None], 1, 1], *right[1:]]),
            ("old row", [*right[:-1], ["update", "items", [1, "left"], [1, "right", "new"]]]),
            ("new row", [*right[:-1], ["update", "items", [1, "base"], [1, "right"]]]),
        ]
    elif case == "created":
        for name in ("events", "events_pkey"):
            if views["left"]["origins"][name] == views["right"]["origins"][name]:
                raise AssertionError(("conflated independent creations", name))
        bad_views = [
            ("left", "columns", []),
            ("left", "rows", left[:1]),
            ("right", "rows", [right[0], right[2]]),  # omitted the row common to both sides
            ("right", "rows", left),
        ]
    elif case == "created_bag":
        bad_views = [
            ("right", "rows", [right[0], ["count", "bag", [None], 0, 1], right[2]]),
            ("right", "rows", right[:2]),  # omitted the empty strings
        ]
        bad_images = [
            ("old count", [right[0], ["count", "bag", [None], 1, 2], right[2]]),
        ]
    elif case == "index_to_bag":
        bad_images = [("old count", [*right[:2], ["count", "bag", [None], 1, 1]])]
    elif case == "same_first":
        bad_views = [("right", "rows", [*right[:2], ["count", "t", ["x", 3], 0, 1]])]
    elif case == "added_primary_row":
        bad_views = [("right", "rows", [right[0], ["count", "t", ["ok", 2], 0, 1]])]
        bad_images = [("old count", [right[0], ["count", "t", ["ok", 1], 1, 1]])]
    elif case == "dropped":
        bad_views = [("right", "rows", right[:-1])]
        bad_images = [("missing before-image", right[1:])]
    elif case == "replacement":
        bad_views = [("right", "origins", []), ("left", "origins", right)]
        bad_images = [("old index", [["drop_index", "items", "items_label", "id"], right[1]])]
    elif case in ("primary_name", "added_primary"):
        if views["right"]["duplicate"] != ("23505", "t_pkey1"):
            raise AssertionError(("primary key diagnostic", views["right"]["duplicate"]))
        bad_views = [("right", "duplicate", [right[0][:-1]])]
    elif case == "moved_index":
        # Creating i on a before releasing z's i must fail with 42P07.
        reversed_edits = right[::-1]
        try:
            reconstruct(base, reversed_edits, case, "right")
        except psycopg.errors.DuplicateTable:
            pass
        else:
            raise AssertionError("index name reused before drop")
        reject(("logical diff", case), verify, case, EXPECTED[case] | {"right": reversed_edits})
        return 1
    for side, part, changes in bad_views:
        actual = reconstruct(base, changes, case, side)
        reject((case, side, part), check_view, case, side, views[side], actual)
        reject(("logical diff", case), verify, case, EXPECTED[case] | {side: changes})
    for image, changes in bad_images:
        reject((image,), reconstruct, base, changes, case, "right")
        reject(("logical diff", case), verify, case, EXPECTED[case] | {"right": changes})
    return len(bad_views) + len(bad_images)


def replay(dsn):
    detected = 0
    with psycopg.connect(dsn, autocommit=True) as admin:
        if admin.info.server_version != 180007:
            raise RuntimeError("expected PostgreSQL 18.7")

        def connect(side):
            return psycopg.connect(dsn, dbname="diff_" + side, autocommit=True)

        for case, (seed, left, right) in CASES.items():
            with ExitStack() as stack:
                admin.execute("CREATE DATABASE diff_base")
                stack.callback(admin.execute, "DROP DATABASE diff_base")
                with connect("base") as base:
                    base.execute(seed)
                    tables = relations(base, tables_only=True)

                views = {}
                for side, queries in (("left", left), ("right", right)):
                    name = Identifier("diff_" + side)
                    admin.execute(SQL("CREATE DATABASE {} TEMPLATE diff_base").format(name))
                    stack.callback(admin.execute, SQL("DROP DATABASE {}").format(name))
                    with connect(side) as conn:
                        inherited = relations(conn)
                        for query in queries:
                            conn.execute(query)
                    with connect(side) as conn:
                        # Exactly the dropped tables must lose their original OIDs.
                        dropped = {name for op, name, *_ in EXPECTED[case][side] if op == "drop_table"}
                        remaining = relations(conn, tables_only=True)
                        expected = {oid: table for oid, table in tables.items() if table not in dropped}
                        actual = {oid: table for oid, table in remaining.items() if oid in tables}
                        if actual != expected:
                            raise AssertionError(("unexpected inherited OIDs", case, side, expected, actual))
                        views[side] = snapshot(conn, inherited, case, side)

                with connect("base") as base:
                    for side, view in views.items():
                        check_view(case, side, view, reconstruct(base, EXPECTED[case][side], case, side))
                    verify(case, json.loads(json.dumps(EXPECTED[case])))
                    detected += replay_controls(case, base, views)
    detected += candidate_controls()
    print(f"M6 logical diff: {len(CASES)} pairs reconstructed on PostgreSQL 18.7, "
          f"{detected} mutations rejected.")


if __name__ == "__main__":
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    if socket := os.environ.get("ZDB_REFERENCE_SOCKET"):
        replay(psycopg.conninfo.make_conninfo(host=socket, port=5432, user="postgres",
                                              dbname="postgres", connect_timeout=3))
    else:
        endpoint = runpy.run_path(str(Path(__file__).with_name("compat.py")))["endpoint"]
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, endpoint(Path(tmp) / "ref") as dsn:
            replay(dsn)
