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
        index_keywords(conn)
    finally:
        conn.finish()
    check("transactional catalog", client["psql"](dsn, VARIANT, script=True), (0, DISPLAY, b""))
    check("unknown attribute", client["psql"](dsn, "SELECT c.absent FROM pg_catalog.pg_class c"),
          (1, b"", b"ERROR:  42703\n"))
    print("psql 18.7 CRUD, recovery, 11 catalog results, negative controls, DDL and keyword quoting matched.")


if __name__ == "__main__":
    dml["run"](exercise)
