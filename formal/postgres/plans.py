"""Check two actual PostgreSQL access paths per query on a fixed snapshot."""
import os

import psycopg


QUERIES = {
    "ranked": "SELECT id,score,label FROM choices WHERE active ORDER BY score NULLS FIRST,id",
    "folded": "SELECT id,score,label FROM choices WHERE lower(label)='red' ORDER BY id",
}
COLUMNS = [("id", 23, -1), ("score", 23, -1), ("label", 25, -1)]
BASE = {
    "ranked": [(3, None, "Red"), (1, 4, "RED"), (2, 4, "blue")],
    "folded": [(1, 4, "RED"), (3, None, "Red"), (4, 1, "red")],
}
PRIVATE = {
    "ranked": [(2, None, "red"), (4, 1, "red"), (1, 9, "blue")],
    "folded": [(2, None, "red"), (4, 1, "red")],
}
LATEST = {
    "ranked": [(3, None, "Red"), (2, 4, "blue"), (1, 8, "green")],
    "folded": [(3, None, "Red"), (4, 1, "red")],
}


def scans(plan, relation):
    if plan.get("Relation Name") == relation:
        yield plan["Node Type"], plan.get("Index Name"), plan["Actual Loops"]
    for child in plan.get("Plans", []):
        yield from scans(child, relation)


def checked_paths(conn, sql, relation, index, stage):
    for sequential in (True, False):
        conn.execute("SET LOCAL enable_seqscan = " + ("on" if sequential else "off"))
        conn.execute("SET LOCAL enable_indexscan = " + ("off" if sequential else "on"))
        plan = conn.execute("EXPLAIN (ANALYZE, COSTS OFF, FORMAT JSON) " + sql).fetchone()[0][0]
        required = ("Seq Scan", None, 1) if sequential else ("Index Scan", index, 1)
        if list(scans(plan["Plan"], relation)) != [required]:
            raise AssertionError((stage, sql, required, plan))
        yield required


def compare(conn, stage, expected):
    for index, sql in QUERIES.items():
        for required in checked_paths(conn, sql, "choices", index, stage):
            cursor = conn.execute(sql)
            result = cursor.pgresult
            fields = [(result.fname(i).decode(), result.ftype(i), result.fmod(i))
                      for i in range(result.nfields)]
            rows = cursor.fetchall()
            if fields != COLUMNS or rows != expected[index]:
                raise AssertionError((stage, required, sql, fields, rows, expected[index]))


def check(reader, writer):
    writer.execute("CREATE TABLE choices(id int PRIMARY KEY,score int,label text,active bool)")
    writer.execute("""INSERT INTO choices VALUES (1,4,'RED',true),(2,4,'blue',true),
                      (3,NULL,'Red',true),(4,1,'red',false),(5,NULL,NULL,NULL)""")
    writer.execute("CREATE INDEX ranked ON choices(score NULLS FIRST,id) WHERE active")
    writer.execute("CREATE INDEX folded ON choices(lower(label),id)")
    writer.execute("ANALYZE choices")
    reader.execute("SET enable_bitmapscan=off")
    reader.execute("SET enable_indexonlyscan=off")
    reader.execute("SET default_transaction_isolation='repeatable read'")
    with reader.transaction():
        compare(reader, "base", BASE)
        reader.execute("SAVEPOINT local_edits")
        reader.execute("UPDATE choices SET active=true WHERE id=4")
        reader.execute("UPDATE choices SET score=NULL,label='red' WHERE id=2")
        reader.execute("DELETE FROM choices WHERE id IN (1,3)")
        reader.execute("INSERT INTO choices VALUES (1,9,'blue',true)")
        compare(reader, "private", PRIVATE)
        reader.execute("ROLLBACK TO local_edits")
        compare(reader, "rolled back", BASE)
        writer.execute("UPDATE choices SET score=8,label='green' WHERE id=1")
        compare(reader, "unchanged snapshot", BASE)
    with reader.transaction():
        compare(reader, "new snapshot", LATEST)
    # Fix the snapshot without taking a lock on either index. The physical
    # rebuild can finish while the old row versions are still protected.
    with reader.transaction():
        reader.execute("SELECT pg_current_snapshot()")
        writer.execute("UPDATE choices SET active=false,label='moved' WHERE id=3")
        writer.execute("REINDEX TABLE choices")
        compare(reader, "old snapshot on rebuilt indexes", LATEST)
    with reader.transaction():
        changed = {k: [r for r in rows if r[0] != 3] for k, rows in LATEST.items()}
        compare(reader, "after rebuild", changed)
        try:
            compare(reader, "stale expectation", LATEST)
        except AssertionError as exc:
            if exc.args[0][3:] != (COLUMNS, changed["ranked"], LATEST["ranked"]):
                raise
        else:
            raise AssertionError("stale result survived index rebuild")
    print("Matched 2 queries on 2 actual access paths at 7 visibility boundaries. Rejected stale rows.")


if __name__ == "__main__":
    options = dict(host=os.environ["ZDB_REFERENCE_SOCKET"], autocommit=True, prepare_threshold=None)
    with psycopg.connect(**options) as reader, psycopg.connect(**options) as writer:
        check(reader, writer)
