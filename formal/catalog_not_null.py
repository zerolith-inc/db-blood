"""PostgreSQL 18.7 NOT NULL catalog rows on the supported public table surface."""
from pathlib import Path
import runpy
import subprocess
import sys

dml = runpy.run_path(str(Path(__file__).with_name("psql_dml.py")))
client, check = dml["client"], dml["check"]
JOIN = (" FROM pg_catalog.pg_constraint c JOIN pg_catalog.pg_class t"
        " ON c.conrelid=t.oid WHERE t.relname=")
DISPLAY = b"""Table "public.nn"
Column|Type|Collation|Nullable|Default
k|bigint||not null|
order|text||not null|
nullable|text|||
Indexes:
    "nn_pkey" PRIMARY KEY, btree (k)
    "nn_order" btree ("order")
"""


def exercise(dsn):
    check("psql version", subprocess.check_output(["psql", "--version"]).strip(), b"psql (PostgreSQL) 18.7")
    conn = dml["connect"](dsn)
    try:
        def expect(sql, result, state="IDLE"):
            observed = client["observe"](conn, sql)
            check(sql, observed, dict(sql=sql, results=[result], state=state))
            return observed["results"][0]["rows"] if "rows" in result else None

        def select(sql, fields, rows, state="IDLE"):
            return expect(sql, dict(tag=f"SELECT {len(rows)}", fields=fields, rows=rows), state)

        expect("CREATE TABLE t(v text NOT NULL)", dict(tag="CREATE TABLE"))
        sql = "SELECT c.contype" + JOIN + "'t'"
        observed = select(sql, [["contype", 18, -1]], [["n"]])
        dml["reject_change"]("missing NOT NULL", observed[:-1], [["n"]])

        # Named constraint syntax is outside the current Blood grammar.
        named = "CREATE TABLE named(v text CONSTRAINT present NOT NULL)"
        if len(sys.argv) == 1:
            expect(named, dict(tag="CREATE TABLE"))
            names = [["present"]]
        else:
            expect(named, dict(error="0A000"))
            names = []
        select("SELECT c.conname" + JOIN + "'named'", [["conname", 19, -1]], names)

        expect('CREATE TABLE nn(k bigint PRIMARY KEY, "order" text NOT NULL, nullable text)',
               dict(tag="CREATE TABLE"))
        expect('CREATE INDEX nn_order ON nn("order")', dict(tag="CREATE INDEX"))
        expect("CREATE TABLE explicit(k bigint NOT NULL PRIMARY KEY)", dict(tag="CREATE TABLE"))
        check("table description", client["psql"](dsn, "\\t off\n\\d public.nn\n", script=True), (0, DISPLAY, b""))
        select("SELECT t.relname,a.attnum,a.attname,a.attnotnull FROM pg_catalog.pg_attribute a"
               " JOIN pg_catalog.pg_class t ON a.attrelid=t.oid"
               " WHERE t.relname IN ('nn','nn_pkey','nn_order') AND a.attnum>0 ORDER BY t.relname,a.attnum",
               [["relname", 19, -1], ["attnum", 21, -1], ["attname", 19, -1], ["attnotnull", 16, -1]],
               [["nn", "1", "k", "t"], ["nn", "2", "order", "t"], ["nn", "3", "nullable", "f"],
                ["nn_order", "1", "order", "f"], ["nn_pkey", "1", "k", "f"]])

        fields = [["conname", 19, -1], ["contype", 18, -1], ["condeferrable", 16, -1],
                  ["condeferred", 16, -1], ["conindid", 26, -1], ["conparentid", 26, -1],
                  ["confrelid", 26, -1], ["conperiod", 16, -1], ["pg_get_constraintdef", 25, -1],
                  ["oid", 26, -1]]
        seen = set()

        def constraints(table, expected, state="IDLE"):
            sql = ("SELECT c.conname,c.contype,c.condeferrable,c.condeferred,c.conindid,c.conparentid,"
                   "c.confrelid,c.conperiod,pg_catalog.pg_get_constraintdef(c.oid,true),c.oid"
                   + JOIN + f"'{table}' ORDER BY c.conname")
            observed = client["observe"](conn, sql)
            rows = observed["results"][0]["rows"]
            check(sql, len(rows), len(expected))
            ids, wanted = [], []
            for row, (name, kind, index, definition) in zip(rows, expected, strict=True):
                oid = row[-1]
                check("user constraint OID", 16384 <= int(oid) <= 4294967295, True)
                ids.append(oid)
                wanted.append([name, kind, "f", "f", index, "0", "0", "f", definition, oid])
            check("unique constraint OIDs", len(set(ids)), len(ids))
            result = dict(tag=f"SELECT {len(wanted)}", fields=fields, rows=wanted)
            check(sql, observed, dict(sql=sql, results=[result], state=state))
            expect(sql, result, state)
            return ids

        def primary(table):
            query = f"SELECT oid FROM pg_catalog.pg_class WHERE relname='{table}_pkey'"
            index = client["observe"](conn, query)["results"][0]["rows"][0][0]
            check("primary index OID", 16384 <= int(index) <= 4294967295, True)
            select(query, [["oid", 26, -1]], [[index]])
            return (table + "_pkey", "p", index, "PRIMARY KEY (k)")

        base = [("t_v_not_null", "n", "0", "NOT NULL v")]
        first = constraints("t", base)
        for ids in (first, constraints("explicit", [("explicit_k_not_null", "n", "0", "NOT NULL k"),
                                                   primary("explicit")]),
                    constraints("nn", [("nn_k_not_null", "n", "0", "NOT NULL k"),
                                       ("nn_order_not_null", "n", "0", 'NOT NULL "order"'), primary("nn")])):
            check("distinct across relations", seen.isdisjoint(ids), True)
            seen.update(ids)

        # Equal byte budgets shrink the column first. Clip each part at a
        # UTF-8 boundary and rebalance for the collision number.
        table, prefix = "猫" * 15, "a" * 30
        expect(f"CREATE TABLE {table}({prefix}x text NOT NULL, {prefix}y text NOT NULL)",
               dict(tag="CREATE TABLE"))
        select("SELECT c.conname,pg_catalog.pg_get_constraintdef(c.oid,true)" + JOIN +
               f"'{table}' ORDER BY c.oid", [["conname", 19, -1], ["pg_get_constraintdef", 25, -1]],
               [["猫" * 9 + "_" + "a" * 26 + "_not_null", "NOT NULL " + prefix + "x"],
                ["猫" * 8 + "_" + "a" * 26 + "_not_null1", "NOT NULL " + prefix + "y"]])

        added = base + [("t_x_not_null", "n", "0", "NOT NULL x")]
        alter = "ALTER TABLE t ADD COLUMN x text NOT NULL"
        expect("BEGIN", dict(tag="BEGIN"), "INTRANS")
        expect(alter, dict(tag="ALTER TABLE"), "INTRANS")
        during = constraints("t", added, "INTRANS")
        check("stable existing constraint", during[:1], first)
        expect("ROLLBACK", dict(tag="ROLLBACK"))
        check("rollback", constraints("t", base), first)
        expect(alter, dict(tag="ALTER TABLE"))
        after = constraints("t", added)
        check("stable after retry", after[:1], first)
        check("fresh OID after rollback", after[1] not in seen | {during[1]}, True)
        check("no alias during ADD", during[1] not in seen, True)
    finally:
        conn.finish()
    print("NOT NULL constraint rows, identities, attributes, psql and transactional DDL matched.")


if __name__ == "__main__":
    dml["run"](exercise)
