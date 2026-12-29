"""Run unmodified psql 18.7 and compare the catalog results behind its display."""
from copy import deepcopy
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys

from psycopg import pq

HERE = Path(__file__).resolve().parent
dml = runpy.run_path(str(HERE / "psql_dml.py"))
client = dml["client"]
check = dml["check"]

VARIANT = r"""CREATE TABLE library (label text, code bigint NOT NULL);
CREATE INDEX by_label ON library(label);
BEGIN;
ALTER TABLE library ADD COLUMN extra bigint;
CREATE INDEX by_extra ON library(extra);
\t off
\d public.library
\t on
ROLLBACK;
DROP INDEX by_label;
\t off
\d public.library
\t on
SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod) AS kind, a.attnotnull FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class t ON t.oid = a.attrelid WHERE t.relname = 'library' AND a.attnum > 0 ORDER BY a.attnum DESC;
CREATE TABLE x("order" text PRIMARY KEY);
\t off
\d public.x
"""
DISPLAY = b"""CREATE TABLE
CREATE INDEX
BEGIN
ALTER TABLE
CREATE INDEX
Table "public.library"
Column|Type|Collation|Nullable|Default
label|text|||
code|bigint||not null|
extra|bigint|||
Indexes:
    "by_extra" btree (extra)
    "by_label" btree (label)
ROLLBACK
DROP INDEX
Table "public.library"
Column|Type|Collation|Nullable|Default
label|text|||
code|bigint||not null|
code|bigint|t
label|text|f
CREATE TABLE
Table "public.x"
Column|Type|Collation|Nullable|Default
order|text||not null|
Indexes:
    "x_pkey" PRIMARY KEY, btree ("order")
"""


def catalog_scalars(conn):
    def expect(sql, result):
        observed = client["observe"](conn, sql)
        reference = dict(sql=sql, results=[result], state="IDLE")
        check(sql, observed, reference)
        return observed

    def select(sql, fields, rows):
        return expect(sql, dict(tag=f"SELECT {len(rows)}", fields=[[name, oid, -1] for name, oid in fields],
                                rows=rows))

    public = " FROM pg_catalog.pg_namespace WHERE nspname='public'"
    indexed = " FROM pg_catalog.pg_class WHERE relname='notes'"
    select("SELECT relhasindex" + indexed, [("relhasindex", 16)], [["t"]])
    select("SELECT relname" + indexed + " AND relhasindex='true'", [("relname", 19)], [["notes"]])
    select("SELECT nspname" + public + " AND NOT (nspname IN ('missing',NULL))", [("nspname", 19)], [])
    boolean = ("?column?", 16)
    truth = select("SELECT nspname IN ('missing',NULL), nspname IN (NULL,'public'), "
                   "nspname NOT IN ('missing',NULL), NULL IN ('x','y'), nspname IN ('x','y')" + public,
                   [boolean] * 5, [[None, "t", None, None, "f"]])
    changed = deepcopy(truth)
    changed["results"][0]["rows"][0][0] = "f"
    dml["reject_change"]("unknown IN", changed, truth)

    select("SELECT CASE WHEN false THEN 1 ELSE '001' END, CASE relhasindex WHEN 'yes' THEN 'ok' END, "
           "'on'=relhasindex, relhasindex IN (NULL,'1'), '000'=relchecks, relchecks='00', relkind='row'" + indexed,
           [("case", 23), ("case", 25)] + [boolean] * 5, [["1", "ok", "t", "t", "t", "t", "t"]])
    select("SELECT relkind='row', relkind='row'::text, 'r'::text=relkind, "
           "CASE WHEN true THEN 'x' ELSE 'y'::text END, true::text" + indexed,
           [boolean] * 3 + [("case", 25), ("text", 25)], [["t", "f", "t", "x", "true"]])
    select("SELECT '2200'=oid, oid='0x898', oid=2200, '00002200'=oid" + public,
           [boolean] * 4, [["t", "t", "t", "f"]])
    cases = ("SELECT CASE WHEN true THEN '0042' ELSE 1 END, CASE WHEN false THEN 1 END, "
             "CASE WHEN true THEN 'yes' ELSE false END, CASE WHEN true THEN nspname ELSE NULL END, "
             "CASE WHEN NULL THEN 'a' ELSE 'b' END, NULL, ''")
    types = [("case", 23), ("case", 23), ("case", 16), ("case", 19), ("case", 25), ("?column?", 25), ("?column?", 25)]
    select(cases + public, types, [["42", None, "t", "public", "b", None, ""]])
    select(cases + public + " AND false", types, [])
    origin = conn.exec_(("SELECT nspname, CASE WHEN true THEN NULL ELSE nspname END" + public).encode())
    check("CASE origin", [(origin.ftable(i), origin.ftablecol(i)) for i in range(2)], [(2615, 2), (0, 0)])

    empty = " FROM pg_catalog.pg_namespace WHERE false"
    for sql, code, position in [
        ("SELECT CASE WHEN true THEN 'oops' ELSE 1 END" + public, "22P02", 28),
        ("SELECT CASE WHEN false THEN 'oops' ELSE 1 END" + empty, "22P02", 29),
        ("SELECT CASE WHEN true THEN 1 WHEN false THEN 'oops' END" + empty, "22P02", 46),
        ("SELECT CASE WHEN true THEN 1 ELSE 'oops' END" + empty, "22P02", 35),
        ("SELECT CASE WHEN true THEN '2147483648' ELSE 1 END" + empty, "22003", 28),
        ("SELECT CASE WHEN true THEN 1 ELSE nspname END" + empty, "42804", 28),
        ("SELECT CASE WHEN false THEN 0 ELSE '42'::text END" + empty, "42804", 29),
        ("SELECT CASE WHEN 1 THEN 1 END" + empty, "42804", 18),
        ("SELECT CASE WHEN true THEN 1 WHEN missing THEN 1 END" + empty, "42703", 35),
        ("SELECT CASE WHEN true THEN relkind ELSE 'z'::text END" + indexed, "42804", 28),
        ("SELECT nspname" + empty + " ORDER BY CASE WHEN false THEN 'oops' ELSE 1 END", "22P02", 87),
        ("SELECT relname FROM pg_catalog.pg_class WHERE false AND relhasindex='bogus'", "22P02", 69),
        ("SELECT relname FROM pg_catalog.pg_class WHERE false AND relhasindex IN (true, 'bogus')", "22P02", 79),
        ("SELECT relname FROM pg_catalog.pg_class WHERE false AND relhasindex='true'::text", "42883", 68),
    ]:
        error = expect(sql, dict(error=code, statement_position=str(position)))
        changed = deepcopy(error)
        changed["results"][0]["statement_position"] = "0"
        dml["reject_change"]("catalog error position", changed, error)


def index_keywords(conn):
    entries = (HERE / "postgres/keywords.tsv").read_text().splitlines()
    words = [line.split("\t") for line in entries]
    rendered = [(word, category, word if category == "U" else f'"{word}"') for word, category in words]
    if len(sys.argv) == 1:
        oracle = conn.exec_(b"SELECT word, catcode, quote_ident(word) FROM pg_get_keywords()")
        actual = [tuple(oracle.get_value(i, j).decode() for j in range(3)) for i in range(oracle.ntuples)]
        check("PostgreSQL keyword categories and quoting", sorted(actual), sorted(rendered))

    # Keep each catalog small and reuse the same index names after rollback.
    query = b"""SELECT pg_catalog.pg_get_indexdef(i.indexrelid, 0, true)
                FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class t ON t.oid = i.indrelid
                WHERE t.relname = 'keyword_probe'"""
    for start in range(0, len(rendered), 40):
        batch = rendered[start:start + 40]
        columns = ", ".join(f'"{word}" text' for word, _, _ in batch)
        indexes = "".join(f'CREATE INDEX idx{i} ON keyword_probe ("{word}");'
                          for i, (word, _, _) in enumerate(batch))
        setup = conn.exec_(f"BEGIN; CREATE TABLE keyword_probe ({columns}); {indexes}".encode())
        check("keyword indexes", setup.command_status, b"CREATE INDEX")
        result = conn.exec_(query)
        expected = [f"CREATE INDEX idx{i} ON keyword_probe USING btree ({name})"
                    for i, (_, _, name) in enumerate(batch)]
        check("keyword index definitions", sorted(result.get_value(i, 0).decode() for i in range(result.ntuples)),
              sorted(expected))
        check("rollback", conn.exec_(b"ROLLBACK").command_status, b"ROLLBACK")


def exercise(dsn):
    check("psql version", subprocess.check_output(["psql", "--version"]).strip(), b"psql (PostgreSQL) 18.7")
    write, read = client["check_client"](dsn)
    client["client_controls"](write, read)
    # Reissue the verified hidden queries, including the one with no semicolon.
    # Compare names and type OIDs even on the seven empty result sets.
    queries = re.findall(rb"/\*+ QUERY \*+/\n(.*?)/\*+/\n\n", read[1], re.S)
    expected = [json.loads(line) for line in (HERE / "describe_results.jsonl").read_text().splitlines()]
    check("catalog statement count", len(queries), 11)
    conn = pq.PGconn.connect(dsn.encode())
    try:
        for i, (query, result) in enumerate(zip(queries, expected, strict=True)):
            if i == 0:
                result["rows"][0][0] = re.search(rb"'([0-9]+)'", queries[1])[1].decode()
            sql = query.decode()
            observed = client["observe"](conn, sql)
            reference = dict(sql=sql, results=[result], state="IDLE")
            check(sql, observed, reference)
            if not result["rows"]:
                changed = deepcopy(observed)
                changed["results"][0]["fields"][0][1] = 0
                dml["reject_change"](sql, changed, reference)
        catalog_scalars(conn)
        index_keywords(conn)
    finally:
        conn.finish()
    check("transactional catalog", client["psql"](dsn, VARIANT, script=True), (0, DISPLAY, b""))
    check("unknown attribute", client["psql"](dsn, "SELECT c.absent FROM pg_catalog.pg_class c"),
          (1, b"", b"ERROR:  42703\n"))
    print("psql 18.7 CRUD, recovery, 11 catalog results, negative controls, DDL and keyword quoting matched.")


if __name__ == "__main__":
    dml["run"](exercise)
