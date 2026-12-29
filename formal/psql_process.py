"""Run unmodified psql 18.7 and compare the catalog results behind its display."""
import json
from pathlib import Path
import re
import runpy
import subprocess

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
"""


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
            check(sql, client["observe"](conn, sql), dict(sql=sql, results=[result], state="IDLE"))
    finally:
        conn.finish()
    check("transactional catalog", client["psql"](dsn, VARIANT, script=True), (0, DISPLAY, b""))
    check("unknown attribute", client["psql"](dsn, "SELECT c.absent FROM pg_catalog.pg_class c"),
          (1, b"", b"ERROR:  42703\n"))
    print("psql 18.7 CRUD, recovery, 11 catalog results, 3 negative controls and transactional DDL matched.")


if __name__ == "__main__":
    dml["run"](exercise)
