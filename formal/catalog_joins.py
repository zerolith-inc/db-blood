"""Compare psql and selective catalog joins at 30 indexed tables."""
from copy import deepcopy
from pathlib import Path
import runpy
import subprocess
import sys

dml = runpy.run_path(str(Path(__file__).with_name("psql_dml.py")))
client, check = dml["client"], dml["check"]

DISPLAY = b"""Table "public.j17"
Column|Type|Collation|Nullable|Default
k|bigint||not null|
Indexes:
    "j17_pkey" PRIMARY KEY, btree (k)
"""
SOURCES = " FROM pg_catalog.pg_class t, pg_catalog.pg_class x, pg_catalog.pg_index i"


def exercise(dsn):
    check("psql version", subprocess.check_output(["psql", "--version"]).strip(), b"psql (PostgreSQL) 18.7")
    conn = dml["connect"](dsn)
    try:
        def expect(sql, result):
            observed = client["observe"](conn, sql)
            check(sql, observed, dict(sql=sql, results=[result], state="IDLE"))
            return observed

        def select(sql, fields, rows):
            return expect(sql, dict(tag=f"SELECT {len(rows)}", fields=fields, rows=rows))

        for n in range(30):
            expect(f"CREATE TABLE j{n:02}(k bigint PRIMARY KEY)", dict(tag="CREATE TABLE"))
        name = ["relname", 19, -1]
        select("SELECT relname FROM pg_catalog.pg_class WHERE relname='j17'", [name], [["j17"]])
        if len(sys.argv) > 1:
            # Engine guard, not a PostgreSQL error. All 60 * 60 * 30 rows survive.
            expect("SELECT t.relname" + SOURCES, dict(error="54000"))
        display = client["psql"](dsn, "\\t off\n\\d public.j17\n", script=True)
        check("indexed table description", display, (0, DISPLAY, b""))
        dml["reject_change"]("missing index", (0, DISPLAY.split(b"Indexes:")[0], b""), display)

        # No single-source restriction is available before the third range.
        select("SELECT t.relname, x.relname FROM pg_catalog.pg_index i, pg_catalog.pg_class t,"
               " pg_catalog.pg_class x WHERE x.oid=i.indexrelid AND t.oid=i.indrelid"
               " AND x.relname IN ('j17_pkey','j06_pkey') ORDER BY x.relname",
               [name, name], [["j06", "j06_pkey"], ["j17", "j17_pkey"]])

        # Keep duplicates from the other alias and reverse the table names.
        sql = ("SELECT t.relname, i.indisprimary" + SOURCES +
               " WHERE i.indrelid=t.oid AND x.relname IN ('j00','j01')"
               " AND t.relname IN ('j06','j17') ORDER BY t.relname DESC")
        rows = select(sql, [name, ["indisprimary", 16, -1]], [["j17", "t"]] * 2 + [["j06", "t"]] * 2)
        changed = deepcopy(rows)
        changed["results"][0]["rows"].pop()
        dml["reject_change"]("lost duplicate", changed, rows)

        # Only the index has no pg_index entry as a table. Its NULL extension
        # must be visible to WHERE, but cannot satisfy ordinary equality.
        outer = ("SELECT t.relname, i.indisprimary FROM pg_catalog.pg_class t"
                 " LEFT JOIN pg_catalog.pg_index i ON t.oid=i.indrelid,"
                 " pg_catalog.pg_class x, pg_catalog.pg_index p"
                 " WHERE x.oid=p.indexrelid AND x.relname='j06_pkey'"
                 " AND t.relname IN ('j17','j17_pkey') AND i.indisprimary")
        fields = [name, ["indisprimary", 16, -1]]
        select(outer + " IS NULL", fields, [["j17_pkey", None]])
        empty = select(outer + " = NULL", fields, [])
        changed = deepcopy(empty)
        changed["results"][0]["fields"][1][1] = 25
        dml["reject_change"]("empty descriptor", changed, empty)

        # No complete row reaches the function, even for a non-index OID.
        select("SELECT t.relname FROM pg_catalog.pg_class t, pg_catalog.pg_inherits i"
               " WHERE pg_catalog.pg_get_indexdef(t.oid,0,true) IS NULL", [name], [])

        for sql in ("SELECT i.absent" + SOURCES + " WHERE false",
                    "SELECT t.relname" + SOURCES + " WHERE false AND i.absent",
                    "SELECT t.relname" + SOURCES + " WHERE false ORDER BY i.absent"):
            expect(sql, dict(error="42703", statement_position=str(sql.index("i.absent") + 1)))

        if len(sys.argv) > 1:
            expect("CREATE TABLE cap_src(i bigint)", dict(tag="CREATE TABLE"))
            expect("CREATE TABLE cap_dst(i bigint)", dict(tag="CREATE TABLE"))
            expect("CREATE VIEW cap_v AS SELECT i FROM cap_src", dict(tag="CREATE VIEW"))
            expect("INSERT INTO cap_src SELECT * FROM generate_series(1, 50000)", dict(tag="INSERT 0 50000"))
            expect("INSERT INTO cap_src SELECT * FROM generate_series(50001, 100000)", dict(tag="INSERT 0 50000"))
            select("SELECT sum(i) FROM cap_src", [["sum", 1700, -1]], [["5000050000"]])
            expect("INSERT INTO cap_src VALUES (100001)", dict(tag="INSERT 0 1"))
            expect("INSERT INTO cap_dst SELECT * FROM cap_src", dict(error="54000"))
            expect("INSERT INTO cap_dst SELECT * FROM cap_v", dict(error="54000"))
            select("SELECT count(*) FROM cap_dst", [["count", 20, -1]], [["0"]])
    finally:
        conn.finish()
    print("psql 18.7 table description, selective catalog joins and NULL controls matched.")


if __name__ == "__main__":
    dml["run"](exercise)
