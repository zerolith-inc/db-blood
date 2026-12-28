"""Replay the executor's heap and B-tree limits as literal Simple Queries."""
import os
from pathlib import Path
import random
import runpy
import string

import psycopg

observe = runpy.run_path(str(Path(__file__).with_name("queries.py")))["observe"]
SAMPLE = "".join(random.Random(42).choices(string.ascii_letters, k=3000))
LIMIT = {"error": "54000"}
TEXT = [["v", 25, -1]]


def check(db, sql, *results):
    expected = [{"tag": r} if isinstance(r, str) else r for r in results]
    actual = observe(db.pgconn, sql)
    if actual["state"] != "IDLE" or actual["results"] != expected:
        raise AssertionError((sql[:80], len(sql.encode()), expected, actual["results"], actual["state"]))


def rows(db, source, fields, expected):
    check(db, f"SELECT * FROM {source}",
          {"tag": f"SELECT {len(expected)}", "fields": fields, "rows": expected})


def index_limits(db):
    rejected = dict(LIMIT, schema_name="public", table_name="x", constraint_name="ix")
    check(db, "CREATE TABLE t(v text); INSERT INTO t VALUES ('keep'); "
          "CREATE TABLE x(v text); CREATE INDEX ix ON x(v)",
          "CREATE TABLE", "INSERT 0 1", "CREATE TABLE", "CREATE INDEX")
    check(db, f"DELETE FROM t; INSERT INTO x VALUES ('{SAMPLE}')", "DELETE 1", rejected)
    rows(db, "t", TEXT, [["keep"]])
    rows(db, "x", TEXT, [])

    # Check both stored values without an index, including the one the B-tree rejects.
    fits, exceeds = ("a" * 3000 + SAMPLE[:n] for n in (2359, 2360))
    check(db, f"CREATE TEMP TABLE probe(v text); INSERT INTO probe VALUES ('{fits}'),('{exceeds}')",
          "CREATE TABLE", "INSERT 0 2")
    sizes = db.execute("SELECT pg_column_compression(v), pg_column_size(v) FROM probe ORDER BY length(v)")
    if sizes.fetchall() != [("pglz", 2691), ("pglz", 2693)]:
        raise AssertionError("unexpected PGLZ sizes for the 2359/2360 byte suffixes")
    wide = SAMPLE * 3
    cats = "猫" * 1000
    for value in (SAMPLE[:2692], cats, fits):
        check(db, f"INSERT INTO x VALUES ('{value}')", "INSERT 0 1")
        check(db, f"UPDATE x SET v='{SAMPLE}' WHERE v='none'", "UPDATE 0")
        check(db, f"UPDATE x SET v='{SAMPLE}'", rejected)
        rows(db, "x", TEXT, [[value]])
        check(db, f"DELETE FROM x WHERE v='{value}'", "DELETE 1")
    for value in (SAMPLE[:2693], SAMPLE[:2690] + "猫", exceeds, wide[:8172]):
        check(db, f"INSERT INTO x VALUES ('{value}')", rejected)
    # At 8192 aligned bytes index_form_tuple fails before B-tree diagnostics.
    check(db, f"INSERT INTO x VALUES ('{wide[:8173]}')", LIMIT)
    rows(db, "x", TEXT, [])

    check(db, "CREATE TABLE z_pkey(v text); CREATE TABLE z(v text PRIMARY KEY); "
          f"INSERT INTO z VALUES ('{cats}')", "CREATE TABLE", "CREATE TABLE", "INSERT 0 1")
    for sql in (f"INSERT INTO z VALUES ('{SAMPLE}')", f"UPDATE z SET v='{SAMPLE}'"):
        check(db, sql, dict(rejected, table_name="z", constraint_name="z_pkey1"))
        rows(db, "z", TEXT, [[cats]])
    check(db, f"CREATE TABLE u(v text); INSERT INTO u VALUES ('ok'), ('{SAMPLE}')",
          "CREATE TABLE", "INSERT 0 2")
    check(db, "CREATE INDEX iu ON u(v)", dict(rejected, table_name="u", constraint_name="iu"))
    rows(db, "u ORDER BY v", TEXT, [[SAMPLE], ["ok"]])
    check(db, f"UPDATE u SET v='{cats}' WHERE v='{SAMPLE}'; CREATE INDEX iu ON u(v)",
          "UPDATE 1", "CREATE INDEX")
    rows(db, "u ORDER BY v", TEXT, [["ok"], [cats]])


def heap_limits(db):
    fields = [[f"k{i}", 20, -1] for i in range(1018)]
    cols = ",".join(f"k{i} bigint" for i in range(1017))
    vals = ",".join(["1"] * 1017)
    check(db, "CREATE TABLE items(id bigint PRIMARY KEY,label text NOT NULL); "
          "INSERT INTO items VALUES (1,'base'),(2,'keep'); "
          f"CREATE TABLE fit({cols}); CREATE TABLE big({cols},k1017 bigint)",
          "CREATE TABLE", "INSERT 0 2", "CREATE TABLE", "CREATE TABLE")
    check(db, f"INSERT INTO fit VALUES ({vals})", "INSERT 0 1")
    check(db, f"DELETE FROM items WHERE id=2; INSERT INTO big VALUES ({vals},1)", "DELETE 1", LIMIT)
    rows(db, "items ORDER BY id", [["id", 20, -1], ["label", 25, -1]], [["1", "base"], ["2", "keep"]])
    rows(db, "big", fields, [])
    check(db, "UPDATE fit SET k0=NULL", LIMIT)
    rows(db, "fit", fields[:-1], [["1"] * 1017])

    # With a NULL bitmap only 1001 bigints fit. The second row fails.
    tail = ",1" * 999
    before = [["1"] * 1000 + [None] * 18, ["2"] + ["1"] * 1000 + [None] * 17]
    check(db, f"INSERT INTO big VALUES (1{tail},NULL),(2{tail},1)", "INSERT 0 2")
    rows(db, "big ORDER BY k0", fields, before)
    check(db, "UPDATE big SET k1001=1 WHERE k0=0", "UPDATE 0")
    for sql in ("UPDATE big SET k1001=1", f"INSERT INTO big VALUES (3{tail},1,NULL),(4{tail},1,1)"):
        check(db, sql, LIMIT)
        rows(db, "big ORDER BY k0", fields, before)

    cols = ",".join(f"k{i} bigint" for i in range(1014))
    vals = ",".join(["1"] * 1014)
    check(db, f"CREATE TABLE mix({cols},k1014 bigint,v text); CREATE TABLE ext({cols},v text,s text); "
          f"CREATE TABLE pad(v text,{cols},k1014 bigint,s text)", "CREATE TABLE", "CREATE TABLE", "CREATE TABLE")
    compressed = "a" * 128
    s_field = [["s", 25, -1]]
    check(db, f"INSERT INTO mix VALUES ({vals},1,'猫猫猫猫猫'),({vals},1,'{compressed}')", "INSERT 0 2")
    check(db, "UPDATE mix SET v='b猫猫猫猫猫'", LIMIT)
    rows(db, "mix ORDER BY v", fields[:1015] + TEXT, [["1"] * 1015 + [v] for v in (compressed, "猫猫猫猫猫")])
    check(db, f"INSERT INTO pad VALUES ('1234567',{vals},1,'1234567')", "INSERT 0 1")
    check(db, "UPDATE pad SET v='12345678'", LIMIT)
    rows(db, "pad", TEXT + fields[:1015] + s_field, [["1234567"] + ["1"] * 1015 + ["1234567"]])

    values = []
    for value in (SAMPLE, "a" * 3000, "a" * 24):
        check(db, f"INSERT INTO ext VALUES ({vals},'{value}','12345')", "INSERT 0 1")
        check(db, "UPDATE ext SET s='123456'", LIMIT)
        # A failure on the first row can mask an undersized later value.
        check(db, f"UPDATE ext SET s='123456' WHERE v='{value}'", LIMIT)
        values.append(["1"] * 1014 + [value, "12345"])
        rows(db, "ext ORDER BY v", fields[:1014] + TEXT + s_field, sorted(values))
    inline = "a" * 23
    check(db, f"INSERT INTO ext VALUES ({vals},'{inline}','12345')", LIMIT)
    check(db, f"INSERT INTO ext VALUES ({vals},'1234567','{compressed}')", "INSERT 0 1")
    check(db, f"INSERT INTO ext VALUES ({vals},'12345678','{compressed}')", LIMIT)
    values.append(["1"] * 1014 + ["1234567", compressed])
    rows(db, "ext ORDER BY v", fields[:1014] + TEXT + s_field, sorted(values))


if __name__ == "__main__":
    host = os.environ["ZDB_REFERENCE_SOCKET"]
    with psycopg.connect(host=host, autocommit=True) as admin:
        if admin.info.server_version != 180007:
            raise RuntimeError("expected PostgreSQL 18.7")
        admin.execute("CREATE DATABASE tuple_limits")
        try:
            with psycopg.connect(host=host, dbname="tuple_limits", autocommit=True) as conn:
                index_limits(conn)
                heap_limits(conn)
        finally:
            admin.execute("DROP DATABASE tuple_limits")
    print("PostgreSQL 18.7: heap and B-tree limits, diagnostics and rollback matched.")
