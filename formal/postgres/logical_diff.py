"""M6 logical diff fixtures. PostgreSQL supplies the views, not the expected edits.

Each side starts at a copy of the same committed database. Verify normalized
changes only. The caller must check endpoint identities, cuts and pagination
before passing a complete candidate to verify(). Never execute candidate SQL.
"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import tempfile

import psycopg
from psycopg.sql import Identifier, SQL

SEED = """CREATE TABLE items (id bigint PRIMARY KEY, label text NOT NULL);
   CREATE INDEX items_label ON items(label);
   INSERT INTO items VALUES (1, 'base'), (2, 'keep');"""
TRIAL = """ALTER TABLE items ADD COLUMN child_only text;
   DELETE FROM items WHERE id = 1;
   UPDATE items SET label = 'child' WHERE id = 2;"""

# Seed, left and right. Each string is a separate Simple Query on that side.
CASES = {
    "demo": (SEED, [], [TRIAL]),
    "divergent": (SEED, ["UPDATE items SET label = 'parent' WHERE id = 1",
                         "ALTER TABLE items ADD COLUMN parent_only text"], [TRIAL]),
    "edits": (
        SEED + " CREATE TABLE bag(v text); INSERT INTO bag VALUES (NULL),(NULL),('');",
        ["BEGIN; ALTER TABLE items ADD COLUMN pending text; CREATE INDEX lost ON items(pending); ROLLBACK",
         "CREATE INDEX side_idx ON items(id)",
         "UPDATE items SET label = 'left' WHERE id = 1",
         "UPDATE items SET id = 3 WHERE id = 2",
         "INSERT INTO bag VALUES (NULL),(NULL)"],
        ["UPDATE items SET label = 'draft' WHERE id = 2",
         "UPDATE items SET label = 'keep' WHERE id = 2",
         "ALTER TABLE items ADD COLUMN note text",
         "CREATE INDEX side_idx ON items(note)",
         "UPDATE items SET label = 'right' WHERE id = 1",
         "UPDATE items SET note = 'new' WHERE id = 1",
         "DELETE FROM bag; INSERT INTO bag VALUES (''),(''),(''),(NULL)"]),
    "created": (
        SEED,
        ["CREATE TABLE events (id bigint PRIMARY KEY, label text)",
         "INSERT INTO events VALUES (2, 'left'), (1, NULL)"],
        ["CREATE TABLE events (id bigint PRIMARY KEY, label text)",
         "INSERT INTO events VALUES (3, 'right'), (1, NULL)"]),
    "replacement": (
        SEED,
        ["BEGIN; DROP INDEX items_label; CREATE INDEX items_label ON items(label); ROLLBACK"],
        ["DROP INDEX items_label; CREATE INDEX items_label ON items(label)"]),
}

# Ordered JSON fixtures, not a wire format. Row images use the schema of
# their own cut. Counts are before/after multiplicities of the entire row.
# Each create introduces an object on that side. No physical IDs are exposed.
CHILD = [
    ["add_column", "items", "child_only", "text", "nullable"],
    ["delete", "items", [1, "base"]],
    ["update", "items", [2, "keep"], [2, "child", None]],
]
EXPECTED = {
    "demo": {"left": [], "right": CHILD},
    "divergent": {
        "left": [["add_column", "items", "parent_only", "text", "nullable"],
                 ["update", "items", [1, "base"], [1, "parent", None]]],
        "right": CHILD,
    },
    "edits": {
        "left": [["count", "bag", [None], 2, 4],
                 ["create_index", "items", "side_idx", "id"],
                 ["update", "items", [1, "base"], [1, "left"]],
                 ["delete", "items", [2, "keep"]],
                 ["insert", "items", [3, "keep"]]],
        "right": [["count", "bag", [None], 2, 1],
                  ["count", "bag", [""], 1, 3],
                  ["add_column", "items", "note", "text", "nullable"],
                  ["create_index", "items", "side_idx", "note"],
                  ["update", "items", [1, "base"], [1, "right", "new"]]],
    },
    "created": {
        "left": [["create_table", "events", [["id", "bigint", "primary_key"], ["label", "text", "nullable"]]],
                 ["insert", "events", [1, None]],
                 ["insert", "events", [2, "left"]]],
        "right": [["create_table", "events", [["id", "bigint", "primary_key"], ["label", "text", "nullable"]]],
                  ["insert", "events", [1, None]],
                  ["insert", "events", [3, "right"]]],
    },
    "replacement": {
        "left": [],
        "right": [["drop_index", "items", "items_label", "label"],
                  ["create_index", "items", "items_label", "label"]],
    },
}


def verify(case, candidate):
    """Compare both ordered sides, including edits that would cancel on replay."""
    # JSON distinguishes boolean and integer keys that Python considers equal.
    if json.dumps(candidate, sort_keys=True) != json.dumps(EXPECTED[case], sort_keys=True):
        raise AssertionError(("logical diff", case, EXPECTED[case], candidate))


def relations(conn):
    return dict(conn.execute("""
        SELECT oid, relname FROM pg_class
        WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'i')
    """).fetchall())


def snapshot(conn, inherited, side):
    # Compare OIDs only within one database, before and after its own edits.
    # A fresh relation belongs to its side even if both sides chose the same
    # name and definition. Replay allocates unrelated OIDs for fresh objects.
    origins = {name: ("base", inherited[oid]) if oid in inherited else (side, name)
               for oid, name in relations(conn).items()}
    columns = conn.execute("""
        SELECT table_name, column_name, data_type, is_nullable, column_default
        FROM information_schema.columns WHERE table_schema = 'public'
        ORDER BY table_name, ordinal_position
    """).fetchall()
    indexes = conn.execute("""
        SELECT tablename, indexname, indexdef FROM pg_indexes
        WHERE schemaname = 'public' ORDER BY tablename, indexname
    """).fetchall()
    tables = sorted({name for name, *_ in columns})
    rows = {name: conn.execute(SQL("SELECT * FROM {} ORDER BY 1").format(Identifier(name))).fetchall()
            for name in tables}
    return dict(columns=columns, indexes=indexes, rows=rows, origins=origins)


def reconstruct(base, changes, side):
    # Consume the full before-images before any schema edits, then add
    # after-images at their new widths. Discard the replay between sides.
    with base.transaction(force_rollback=True):
        inherited = relations(base)
        for op, table, *args in changes:
            if op in ("delete", "update"):
                old = args[0]
                removed = base.execute(SQL("DELETE FROM {} WHERE id = %s RETURNING *").format(
                    Identifier(table)), (old[0],)).fetchall()
                if removed != [tuple(old)]:
                    raise AssertionError(("old row", old, removed))
            elif op == "count":
                row, before, after = args
                removed = base.execute(SQL("DELETE FROM {} WHERE v IS NOT DISTINCT FROM %s").format(
                    Identifier(table)), row).rowcount
                if removed != before:
                    raise AssertionError(("old count", row, before, removed))
                for _ in range(after):
                    base.execute(SQL("INSERT INTO {} VALUES (%s)").format(Identifier(table)), row)

        for change in changes:
            match change:
                case ["create_table", table, [["id", "bigint", "primary_key"], [name, "text", "nullable"]]]:
                    base.execute(SQL("CREATE TABLE {} (id bigint PRIMARY KEY, {} text)").format(
                        Identifier(table), Identifier(name)))
                case ["add_column", table, name, "text", "nullable"]:
                    base.execute(SQL("ALTER TABLE {} ADD COLUMN {} text").format(
                        Identifier(table), Identifier(name)))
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
                    inserted = base.execute(SQL("INSERT INTO {} VALUES ({}) RETURNING *").format(
                        Identifier(table), SQL(",").join(SQL("%s") for _ in row)), row).fetchone()
                    if inserted != tuple(row):
                        raise AssertionError(("new row", row, inserted))
                case ["delete", _, _] | ["count", _, _, _, _]:
                    pass
                case _:
                    raise AssertionError(("unexpected change", change))
        return snapshot(base, inherited, side)


def check_view(case, side, expected, actual):
    for part in ("columns", "indexes", "rows", "origins"):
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
        ("demo", "right", CHILD[1:]),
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
    elif case == "replacement":
        bad_views = [("right", "origins", []), ("left", "origins", right)]
        bad_images = [("old index", [["drop_index", "items", "items_label", "id"], right[1]])]
    for side, part, changes in bad_views:
        actual = reconstruct(base, changes, side)
        reject((case, side, part), check_view, case, side, views[side], actual)
        reject(("logical diff", case), verify, case, EXPECTED[case] | {side: changes})
    for image, changes in bad_images:
        reject((image,), reconstruct, base, changes, "right")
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
                    oid, = base.execute("SELECT 'items'::regclass::oid").fetchone()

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
                        # Same inherited relation OID, different committed definitions.
                        if conn.execute("SELECT 'items'::regclass::oid").fetchone() != (oid,):
                            raise AssertionError(("changed inherited OID", case, side))
                        views[side] = snapshot(conn, inherited, side)

                with connect("base") as base:
                    for side, view in views.items():
                        check_view(case, side, view, reconstruct(base, EXPECTED[case][side], side))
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
