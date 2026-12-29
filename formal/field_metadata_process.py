"""Check catalog projections behind driver field metadata with independent SQL."""
from collections import Counter
from pathlib import Path
import re
import runpy
from struct import pack
import sys

import psycopg

probe = runpy.run_path(str(Path(__file__).with_name("bytea_process.py")))
check, command, values = probe["check"], probe["command"], probe["values"]

# Reorder the joins and aliases and keep duplicate requests. Compare a
# multiset since no output order is specified. Dynamic identifiers must
# agree with the source columns and the actual namespace on this session.
QUERY = """
SELECT r.oid, f.attnum, f.attname, r.relname, ns.nspname,
       f.attnotnull OR (ty.typtype='d' AND ty.typnotnull),
       f.attidentity <> '' OR pg_catalog.pg_get_expr(def.adbin, def.adrelid) LIKE '%nextval(%'
FROM pg_catalog.pg_attribute f
JOIN pg_catalog.pg_class r ON f.attrelid = r.oid
JOIN pg_catalog.pg_type ty ON ty.oid = f.atttypid
JOIN pg_catalog.pg_namespace ns ON ns.oid = r.relnamespace
LEFT JOIN pg_catalog.pg_attrdef def ON def.adrelid = f.attrelid AND def.adnum = f.attnum
JOIN (SELECT {temp} AS rel, 2 AS pos UNION ALL SELECT {perm}, 1
      UNION ALL SELECT {temp}, 1 UNION ALL SELECT {temp}, 2
      UNION ALL SELECT {perm}, 7) requested
ON f.attnum = requested.pos AND r.oid = requested.rel
WHERE r.oid IN ({perm},{temp})
"""
FIELDS = [(b"oid", 26, 4, 1259, 1), (b"attnum", 21, 2, 1249, 5),
          (b"attname", 19, 64, 1249, 2), (b"relname", 19, 64, 1259, 2),
          (b"nspname", 19, 64, 2615, 2), (b"?column?", 16, 1, 0, 0), (b"?column?", 16, 1, 0, 0)]


def permanent_rows(conn):
    command(conn, "SELECT k FROM initial", "SELECT 0")
    row = command(conn, "SELECT k FROM shadow", "SELECT 1")
    check("permanent target", b"1", row.get_value(0, 0))


def prepared_targets(conn):
    pg = conn.pgconn
    # Only the first temporary namespace changes the search path.
    for name in ("initial", "shadow"):
        command(conn, f"CREATE TABLE {name}(k bigint)", "CREATE TABLE")
        plan = pg.prepare(name.encode(), f"INSERT INTO {name} VALUES($1)".encode())
        check("prepare", probe["pq"].ExecStatus.COMMAND_OK, plan.status)
        command(conn, f"CREATE TEMP TABLE {name}(k bigint)", "CREATE TABLE")
        check("insert", b"INSERT 0 1", pg.exec_prepared(name.encode(), [b"1"]).command_status)
    check("first namespace", b"1", command(conn, "SELECT k FROM initial", "SELECT 1").get_value(0, 0))
    command(conn, "SELECT k FROM shadow", "SELECT 0")
    with psycopg.connect(conn.info.dsn, autocommit=True) as peer:
        permanent_rows(peer)
        # Invalidate the original relation. The new lookup finds the temporary table.
        command(peer, "CREATE INDEX old_idx ON shadow(k)", "CREATE INDEX")
        check("rebind", b"INSERT 0 1", pg.exec_prepared(b"shadow", [b"2"]).command_status)
        check("temporary target", b"2", command(conn, "SELECT k FROM shadow", "SELECT 1").get_value(0, 0))
        permanent_rows(peer)

    command(conn, "CREATE INDEX new_idx ON shadow(k)", "CREATE INDEX")
    names = command(conn, """SELECT c.oid::regclass, c.oid::regclass::text FROM pg_catalog.pg_class c
        WHERE c.relname='shadow' ORDER BY c.relpersistence""", "SELECT 2")
    check("visible names", [[b"public.shadow"] * 2, [b"shadow"] * 2],
          [[names.get_value(i, j) for j in range(2)] for i in range(2)])
    definitions = command(conn, """SELECT pg_catalog.pg_get_indexdef(c.oid),
        pg_catalog.pg_get_indexdef(c.oid,0,true) FROM pg_catalog.pg_class c
        WHERE c.relname IN ('old_idx','new_idx') ORDER BY c.relpersistence""", "SELECT 2")
    public = b"CREATE INDEX old_idx ON public.shadow USING btree (k)"
    check("index owners", [[public, public], [b"CREATE INDEX new_idx ON pg_temp.shadow USING btree (k)",
          b"CREATE INDEX new_idx ON shadow USING btree (k)"]],
          values(definitions, [(b"pg_get_indexdef", 25, -1, 0)] * 2))

    # A prepared statement outlives the aborted creation of its first target.
    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    command(conn, "CREATE TABLE repl(k bigint)", "CREATE TABLE", state="INTRANS")
    plan = pg.prepare(b"retry", b"INSERT INTO repl VALUES(8)")
    check("prepare before rollback", probe["pq"].ExecStatus.COMMAND_OK, plan.status)
    command(conn, "ROLLBACK", "ROLLBACK")
    command(conn, "CREATE TEMP TABLE repl(k bigint)", "CREATE TABLE")
    check("rebind after rollback", b"INSERT 0 1", pg.exec_prepared(b"retry", []).command_status)
    check("replacement", b"8", command(conn, "SELECT k FROM repl", "SELECT 1").get_value(0, 0))


def exercise(conn):
    prepared_targets(conn)
    display = probe["local"]["client"]["psql"](
        conn.info.dsn, "CREATE TABLE z(k bigint PRIMARY KEY,v bytea);\n\\d public.z\n", script=True)
    check("permanent bytea display", (0, b"CREATE TABLE\nk|bigint||not null|\nv|bytea|||\n", b""), display)
    metadata = command(conn, """SELECT a.atttypid, a.attcollation, t.typname
        FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid=a.attrelid
        JOIN pg_catalog.pg_type t ON a.atttypid=t.oid WHERE c.relname='z' AND a.attname='v'""", "SELECT 1")
    check("permanent bytea", [[b"17", b"0", b"bytea"]],
          values(metadata, [(b"atttypid", 26, 4, 0), (b"attcollation", 26, 4, 0), (b"typname", 19, 64, 0)]))
    command(conn, "CREATE TABLE fields(label text NOT NULL)", "CREATE TABLE")
    pg = conn.pgconn
    perm = command(conn, "SELECT label FROM fields", "SELECT 0").ftable(0)
    command(conn, "CREATE TEMP TABLE fields(code bigint PRIMARY KEY, body bytea)", "CREATE TABLE")
    temp = command(conn, "SELECT body FROM fields", "SELECT 0").ftable(0)
    if not temp or not perm or temp == perm:
        raise AssertionError(("relation identity", temp, perm))
    error = command(conn, "INSERT INTO fields VALUES(NULL,NULL)", "23502")
    ns = error.error_field(probe["pq"].DiagnosticField.SCHEMA_NAME)
    if not ns or not re.fullmatch(rb"pg_temp_\d+", ns):
        raise AssertionError(("temporary schema", ns))
    for name, expected in [("z", b"public"), ("fields", ns)]:
        command(conn, f"INSERT INTO {name} VALUES(1,NULL)", "INSERT 0 1")
        for key, code in [("1", "23505"), ("NULL", "23502")]:
            error = command(conn, f"INSERT INTO {name} VALUES({key},NULL)", code)
            check((name, code), expected, error.error_field(probe["pq"].DiagnosticField.SCHEMA_NAME))
    sql = QUERY.format(temp=temp, perm=perm)
    for mode in (0, 1):
        result = pg.exec_params(sql.encode(), None, result_format=mode)
        check("catalog result", b"SELECT 4", result.command_status)
        check("origins", [(t, n) for _, _, _, t, n in FIELDS],
              [(result.ftable(i), result.ftablecol(i)) for i in range(result.nfields)])
        rows = values(result, [(label, oid, width, mode) for label, oid, width, _, _ in FIELDS])

        def field(oid, pos, name, required):
            return (pack(">I", oid) if mode else str(oid).encode(), pack(">h", pos) if mode else str(pos).encode(),
                    name, b"fields", ns if oid == temp else b"public",
                    bytes([required]) if mode else (b"t" if required else b"f"), None)

        expected = [field(temp, 1, b"code", True), field(perm, 1, b"label", True),
                    field(temp, 2, b"body", False), field(temp, 2, b"body", False)]
        check("catalog rows", Counter(expected), Counter(map(tuple, rows)))
    result = command(conn, f"""SELECT a.atttypid, pg_catalog.format_type(a.atttypid,a.atttypmod), c.relpersistence
        FROM pg_catalog.pg_class c JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
        WHERE c.oid={temp} AND a.attnum>0 ORDER BY a.attnum""", "SELECT 2")
    check("temporary attributes", [[b"20", b"bigint", b"t"], [b"17", b"bytea", b"t"]],
          values(result, [(b"atttypid", 26, 4, 0), (b"format_type", 25, -1, 0), (b"relpersistence", 18, 1, 0)]))


def readback(conn):
    permanent_rows(conn)
    command(conn, "SELECT k FROM repl", "42P01")
    command(conn, "SELECT label FROM fields", "SELECT 0")
    command(conn, "SELECT body FROM fields", "42703")


if __name__ == "__main__":
    probe["run"](sys.argv[1] if len(sys.argv) > 1 else None, exercise, readback)
