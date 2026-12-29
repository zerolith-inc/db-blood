"""Run unmodified psql 18.7 and compare the catalog results behind its display."""
from copy import deepcopy
import json
from pathlib import Path
import runpy
import subprocess
import sys

HERE = Path(__file__).resolve().parent
dml = runpy.run_path(str(HERE / "psql_dml.py"))
client = dml["client"]
check = dml["check"]

# PostgreSQL 18.7 PQftable and PQftablecol pairs in describe_results.jsonl order.
# Computed outputs have no origin. Built-in catalog identifiers are fixed.
ORIGINS = [
    [[1259, 1], [2615, 2], [1259, 2]],
    [[1259, 20], [1259, 18], [1259, 15], [1259, 21], [1259, 22], [1259, 24], [1259, 25], [0, 0],
     [1259, 28], [0, 0], [1259, 9], [0, 0], [1259, 17], [1259, 27], [2601, 2]],
    [[1249, 2], [0, 0], [0, 0], [1249, 12], [0, 0], [1249, 15], [1249, 16]],
    [[1259, 2], [2610, 7], [2610, 5], [2610, 10], [2610, 11], [0, 0], [0, 0],
     [2606, 4], [2606, 5], [2606, 6], [2610, 15], [1259, 9], [2606, 20]],
    [[0, 0], [2606, 2], [0, 0], [0, 0]],
    [[2606, 2], [0, 0], [0, 0]],
    [[3256, 2], [3256, 5], [0, 0], [0, 0], [0, 0], [0, 0]],
    [[3381, 1], [0, 0], [0, 0], [3381, 3], [0, 0], [0, 0], [0, 0], [0, 0], [3381, 7]],
    [[0, 0], [0, 0], [0, 0]],
    [[0, 0]],
    [[0, 0], [1259, 18], [2611, 4], [0, 0]],
]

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


def catalog_scalars(conn, longest):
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
    names = select("SELECT a.attname,a.atttypid::regtype::text,c.relnamespace::regnamespace::text "
                   "FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON a.attrelid=c.oid "
                   "WHERE c.relname='notes' AND a.attnum>0 ORDER BY a.attnum",
                   [("attname", 19), ("atttypid", 25), ("relnamespace", 25)],
                   [["id", "bigint", "public"], ["body", "text", "public"]])
    changed = deepcopy(names)
    changed["results"][0]["rows"][0][1:] = ["20", "2200"]
    dml["reject_change"]("unrendered catalog OIDs", changed, names)
    select("SELECT conname,pg_catalog.pg_get_constraintdef(oid) FROM pg_catalog.pg_constraint "
           "WHERE conname IN ('notes_pkey','notes_body_not_null') ORDER BY conname",
           [("conname", 19), ("pg_get_constraintdef", 25)],
           [["notes_body_not_null", "NOT NULL body"], ["notes_pkey", "PRIMARY KEY (id)"]])
    select("SELECT pg_catalog.pg_get_constraintdef(oid,false)" + indexed, [("pg_get_constraintdef", 25)], [[None]])
    select("SELECT relname" + indexed + " AND relhasindex='true'", [("relname", 19)], [["notes"]])
    select("SELECT nspname" + public + " AND NOT (nspname IN ('missing',NULL))", [("nspname", 19)], [])
    boolean = ("?column?", 16)
    select(r"SELECT 'myXnotes'::text ~ '^(my\.notes)$', '猫$1'::text ~ '^(猫\$1)$'" + public,
           [boolean] * 2, [["f", "t"]])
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
    matched = select("SELECT relname FROM pg_catalog.pg_class WHERE relkind IN ('row',relname::text) "
                     "AND relname='notes'", [("relname", 19)], [["notes"]])
    changed = deepcopy(matched)
    changed["results"][0].update(tag="SELECT 0", rows=[])
    dml["reject_change"]("mixed IN row selection", changed, matched)
    select("SELECT relkind IN ('row','z'::text), relkind NOT IN ('row','z'::text,NULL), "
           "relkind IN ('row',relname), relkind=relname, relkind ~ '^r$'" + indexed,
           [boolean] * 5, [["t", "f", "t", "f", "t"]])

    # A name literal is clipped to 63 bytes. A text operand remains intact
    # unless it belongs to a group of constants coerced to a name array.
    longer = f"'{longest}b'"
    select(f"SELECT relname={longer}, relname={longer}::text, relname ~ '^({longest})$', "
           f"relname IN ({longer}::text,'z'::text), relname IN ({longer}::text,relkind::text), "
           f"relname IN ({longer}::text,CASE WHEN true THEN relkind::text ELSE 'z' END) "
           f"FROM pg_catalog.pg_class WHERE relname='{longest}'",
           [boolean] * 6, [["t", "f", "t", "t", "f", "f"]])
    # Only references to c at the IN expression's own level inhibit
    # grouping. A nested reference to n is local to the subquery.
    local = " FROM pg_catalog.pg_namespace n WHERE n.nspname='public'"
    nested = " FROM pg_catalog.pg_namespace t WHERE t.nspname='public'"
    for subquery, value in [
        ("SELECT 'z'::text" + local, "t"),
        ("SELECT n.nspname::text" + local, "t"),
        ("SELECT nspname::text FROM pg_catalog.pg_namespace WHERE oid=2200", "t"),
        ("SELECT 'z'::text", "t"),
        ("SELECT n.nspname::text FROM pg_catalog.pg_namespace n WHERE n.oid=c.relnamespace", "f"),
        ("SELECT c.relkind::text" + local, "f"),
        ("SELECT n.nspname::text" + local + " ORDER BY c.oid", "f"),
        (f"SELECT (SELECT n.nspname::text{nested}){local}", "t"),
        (f"SELECT (SELECT c.relkind::text{nested}){local}", "f"),
    ]:
        sql = f"SELECT relname IN ({longer}::text,({subquery})) FROM pg_catalog.pg_class c WHERE relname='{longest}'"
        grouped = select(sql, [boolean], [[value]])
        changed = deepcopy(grouped)
        changed["results"][0]["rows"] = [["f" if value == "t" else "t"]]
        dml["reject_change"]("IN query level", changed, grouped)

    def ordered(left, right):
        return f"SELECT {left} AS n,{right} AS n{public} ORDER BY n"

    collated = 'nspname COLLATE pg_catalog."default"'
    sub = f"(SELECT n.nspname{local})"
    for left, right, oid, value in [
        (collated, 'nspname COLLATE "default"', 19, "public"),
        ("nspname::text", "nspname::text::text", 25, "public"),
        ("'x'::text", "'x'::text::text", 25, "x"),
        ("true::text", "true::text::text", 25, "true"),
        ("nspname='public'", "nspname IN ('public')", 16, "t"),
        ("nspname<>'x'", "nspname NOT IN ('x')", 16, "t"),
        ("'public' IN (nspname)", "'public'=nspname", 16, "t"),
        ("'public' IN ('public','x')", "'public'::text IN ('public','x')", 16, "t"),
        ("'public' IN ('public',nspname::text)", "'public'::text IN ('public',nspname::text)", 16, "t"),
        ("'public' IN ('public','x',nspname::text)", "'public'::text IN (nspname::text,'public','x')", 16, "t"),
        ("oid", "oid::oid", 26, "2200"),
        ("nspname", "nspname::name", 19, "public"),
        ("true", "true::bool", 16, "t"),
        ("oid='2200'", "oid='2200'::oid", 16, "t"),
        ("oid=2200", "oid=2200::oid", 16, "t"),
        ("oid='2200'", "oid='0x898'", 16, "t"),
        ("oid=2200", "oid IN (2200)", 16, "t"),
        ("nspname IN ('x','y',nspname)", "nspname IN (nspname,'x','y')", 16, "t"),
        ("CASE WHEN true THEN 'x' ELSE 'y' END", "CASE WHEN true THEN 'x'::text ELSE 'y'::text END", 25, "x"),
        ("pg_get_indexdef(oid,0,true)", "pg_get_indexdef(oid,'00','yes')::text", 25, None),
        (sub, sub, 19, "public"),
    ]:
        select(ordered(left, right), [("n", oid)] * 2, [[value, value]])
    for left, right in [
        ("nspname", collated), ("nspname", 'nspname COLLATE "default"'),
        ("'x'", "'x'::text"), ("true::text", "'true'::text"),
        ("nspname='public'", "nspname='public'::text"),
        ("'public' IN (nspname,nspname)", "'public'::text IN (nspname,nspname)"),
        ("oid=2200", "oid='2200'::oid"),
        ("oid=2200", "oid='2200'"), ("oid IN ('2200',1)", "oid IN (2200,1)"),
        ("nspname IN ('public','h')", "nspname IN ('public'::text,'h')"),
        (sub, f"(SELECT n.nspname{local} AND false)"),
    ]:
        sql = ordered(left, right)
        expect(sql, dict(error="42702", statement_position=str(len(sql))))
    def sorted_pair(first, second):
        return ordered(*(f"(SELECT n.nspname{local} ORDER BY {term})" for term in (first, second)))

    for first, second in [
        ("1", "n.nspname"), ("nspname", "n.nspname ASC"), ("1 DESC", "n.nspname DESC"),
        ("n.nspname", "nspname,n.nspname DESC"), ("oid", "n.oid ASC,oid DESC"),
    ]:
        pair = select(sorted_pair(first, second), [("n", 19)] * 2, [["public", "public"]])
        changed = deepcopy(pair)
        changed["results"][0] = dict(error="42702", statement_position=str(len(pair["sql"])))
        dml["reject_change"]("equivalent subquery ordering", changed, pair)
    for first, second in [
        ("1", "n.nspname DESC"), ("1", "oid"), ("1", "1,oid"),
        ("oid,1", "1,oid"), ("oid", "pg_namespace.oid"),
    ]:
        sql = sorted_pair(first, second)
        expect(sql, dict(error="42702", statement_position=str(len(sql))))

    nullable = ("SELECT i.indisprimary FROM pg_catalog.pg_class t LEFT JOIN pg_catalog.pg_index i "
                "ON t.oid=i.indrelid WHERE t.relname IN ('notes','notes_pkey') ORDER BY ")
    select(nullable + "1", [("indisprimary", 16)], [["f"], ["t"], [None]])
    select(nullable + "i.indisprimary DESC", [("indisprimary", 16)], [[None], ["t"], ["f"]])

    strict = select("SELECT pg_get_constraintdef(oid,true), pg_get_constraintdef(oid,NULL), "
                    "pg_get_constraintdef(NULL,false), format_type(20,NULL) "
                    "FROM pg_catalog.pg_constraint WHERE conname='notes_pkey'",
                    [("pg_get_constraintdef", 25)] * 3 + [("format_type", 25)],
                    [["PRIMARY KEY (id)", None, None, "bigint"]])
    changed = deepcopy(strict)
    changed["results"][0]["rows"][0][1] = "PRIMARY KEY (id)"
    dml["reject_change"]("ignored NULL argument", changed, strict)

    for sql in [
        "SELECT 1 FROM pg_catalog.pg_namespace a, pg_catalog.pg_namespace a WHERE false",
        "SELECT a.nspname FROM pg_catalog.pg_namespace a, pg_catalog.pg_namespace a WHERE false",
        "SELECT 1 FROM pg_catalog.pg_namespace, pg_catalog.pg_class pg_namespace WHERE false",
        "SELECT 1 FROM pg_catalog.pg_namespace a JOIN pg_catalog.pg_class a ON a.oid=a.oid WHERE false",
        "SELECT (SELECT 1 FROM pg_catalog.pg_namespace a, pg_catalog.pg_class a) FROM pg_catalog.pg_class a WHERE false",
    ]:
        duplicate = expect(sql, dict(error="42712"))
        changed = deepcopy(duplicate)
        changed["results"][0]["error"] = "42702"
        dml["reject_change"]("duplicate range name", changed, duplicate)
    select("SELECT (SELECT a.nspname FROM pg_catalog.pg_namespace a WHERE a.nspname='public') "
           "FROM pg_catalog.pg_class a WHERE a.relname='notes'", [("nspname", 19)], [["public"]])
    expect("SELECT (SELECT a.nspname FROM pg_catalog.pg_class a WHERE false) FROM pg_catalog.pg_namespace a WHERE false",
           dict(error="42703", statement_position="16"))

    origin = conn.exec_(f"SELECT {collated}{public}".encode())
    check("COLLATE origin", (origin.ftable(0), origin.ftablecol(0)), (0, 0))
    definition = "CREATE INDEX notes_body ON public.notes USING btree (body)"
    select("SELECT pg_get_indexdef(oid), pg_get_indexdef(oid,0,false), pg_get_indexdef(oid,0,NULL), "
           "pg_get_indexdef(oid,'00','yes'), pg_get_indexdef(oid,1,false), pg_get_indexdef(oid,2,true) "
           "FROM pg_catalog.pg_class WHERE relname='notes_body'", [("pg_get_indexdef", 25)] * 6,
           [[definition, definition, None, "CREATE INDEX notes_body ON notes USING btree (body)", "body", ""]])
    select("SELECT pg_get_indexdef(oid::regclass,'0'::integer,true::boolean) "
           "FROM pg_catalog.pg_class WHERE relname='notes_body'", [("pg_get_indexdef", 25)],
           [["CREATE INDEX notes_body ON notes USING btree (body)"]])
    repeated = select("SELECT nspname,nspname" + public + " ORDER BY nspname",
                      [("nspname", 19)] * 2, [["public", "public"]])
    changed = deepcopy(repeated)
    changed["results"][0]["fields"][1][1] = 25
    dml["reject_change"]("duplicate target type", changed, repeated)
    select("SELECT nspname,pg_namespace.nspname" + public + " ORDER BY nspname",
           [("nspname", 19)] * 2, [["public", "public"]])
    select("SELECT nspname::text AS n,nspname::text AS n" + public + " ORDER BY n",
           [("n", 25)] * 2, [["public", "public"]])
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
        ("SELECT CASE WHEN false THEN pg_catalog.pg_get_indexdef(oid,0,'bogus') ELSE 'ok' END" + public, "22P02", 62),
        ("SELECT pg_catalog.pg_get_indexdef(oid,'bogus',true)" + empty, "22P02", 39),
        ("SELECT pg_get_indexdef(oid,'0'::integer,'bad'::bool)" + empty, "22P02", 41),
        ("SELECT pg_catalog.pg_get_indexdef('bogus',0,true)" + empty, "22P02", 35),
        ("SELECT pg_catalog.pg_get_indexdef(oid,'2147483648',true)" + empty, "22003", 39),
        ("SELECT pg_catalog.pg_get_indexdef('bogus',0,1)" + empty, "42883", 8),
        ("SELECT pg_catalog.pg_get_indexdef(oid,0,'true'::text)" + empty, "42883", 8),
        ("SELECT pg_catalog.pg_get_indexdef(nspname,0,true)" + empty, "42883", 8),
        ("SELECT pg_catalog.pg_get_indexdef(oid,oid,true)" + empty, "42883", 8),
        ("SELECT pg_catalog.pg_get_indexdef(oid,0)" + empty, "42883", 8),
        ('SELECT true COLLATE "default"' + empty, "42804", 13),
        ("SELECT relhasindex IN ('bogus','abc'::text) FROM pg_catalog.pg_class WHERE false", "22P02", 24),
        ("SELECT relhasindex IN ('abc'::text,'bogus') FROM pg_catalog.pg_class WHERE false", "42883", 20),
        ("SELECT relchecks='32770x' FROM pg_catalog.pg_class WHERE false", "22003", 18),
        ("SELECT relchecks='32768x' FROM pg_catalog.pg_class WHERE false", "22P02", 18),
        ("SELECT CASE WHEN false THEN '2147483650x' ELSE 1 END" + empty, "22003", 29),
        ("SELECT CASE WHEN false THEN '2147483648x' ELSE 1 END" + empty, "22P02", 29),
        ("SELECT nspname AS n,oid AS n" + public + " ORDER BY n", "42702", 91),
        ("SELECT nspname AS n,nspname::text AS n" + empty + " ORDER BY n", "42702", 90),
        ("SELECT a.nspname AS n,b.nspname AS n FROM pg_catalog.pg_namespace a, "
         "pg_catalog.pg_namespace b WHERE false ORDER BY n", "42702", 117),
        ("SELECT nspname" + empty + " ORDER BY 2", "42P10", 66),
        ("SELECT nspname" + empty + " ORDER BY 0", "42P10", 66),
        ("SELECT nspname" + empty + " ORDER BY 'x'", "42601", 66),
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

    # The grouped array is evaluated before the first comparison. A row
    # variable instead leaves separate, short-circuiting comparisons.
    multi = "(SELECT amname FROM pg_catalog.pg_am)"
    select(f"SELECT nspname IN (nspname,{multi}), nspname IN ('public',"
           "(SELECT amname FROM pg_catalog.pg_am WHERE nspname='public'))" + public,
           [boolean] * 2, [["t", "t"]])
    for op in ("IN", "NOT IN"):
        error = expect(f"SELECT nspname {op} ('public',{multi})" + public, dict(error="21000"))
        changed = deepcopy(error)
        changed["results"][0] = dict(tag="SELECT 1", fields=[["?column?", 16, -1]],
                                     rows=[["t" if op == "IN" else "f"]])
        dml["reject_change"]("skipped grouped input", changed, error)

    def union(left, right):
        return f"SELECT {left}{empty} UNION SELECT {right}{empty}"

    for left, right, oid in [("NULL", "true", 16), ("1", "oid", 26), ("NULL", "NULL", 25)]:
        result = select(union(left, right), [("?column?", oid)], [])
        changed = deepcopy(result)
        changed["results"][0]["fields"][0][1] = 705
        dml["reject_change"]("empty UNION descriptor", changed, result)
    select(union("oid", "oid") + " ORDER BY 1", [("oid", 26)], [])
    select("SELECT pg_relation_is_publishable(oid)" + empty, [("pg_relation_is_publishable", 16)], [])
    for sql, code, position in [
        (union("1", "true"), "42804", 64),
        (union("1", "1,2"), "42601", 64),
        (union("'bad'", "true"), "22P02", 8),
        (union("true", "'bad'"), "22P02", 67),
        (union("oid", "oid") + " ORDER BY absent", "42703", 120),
        ("SELECT pg_catalog.pg_relation_is_publishable(absent)" + empty, "42703", 46),
        ("SELECT pg_relation_is_publishable(true)" + empty, "42883", 8),
        ("SELECT array_to_string(absent,',')" + empty, "42703", 24),
        ("SELECT array_to_string(NULL,absent)" + empty, "42703", 29),
        ("SELECT array_to_string(oid,',')" + empty, "42883", 8),
        ("SELECT array_to_string(array(select absent from pg_catalog.pg_roles),',')" + empty, "42703", 37),
        ("SELECT pg_catalog.array_to_string(array(select rolname from pg_catalog.pg_roles where "
         "oid=any(pol.absent) order by 1),',') FROM pg_catalog.pg_policy pol WHERE false", "42703", 95),
    ]:
        error = expect(sql, dict(error=code, statement_position=str(position)))
        changed = deepcopy(error)
        changed["results"][0]["error"] = "00000"
        dml["reject_change"]("skipped catalog binding", changed, error)

    # A malformed supported array must preserve PostgreSQL's input error
    # and position, and roll back the preceding write in the same Query.
    expect("CREATE TABLE probe (k bigint)", dict(tag="CREATE TABLE"))
    prefix = "INSERT INTO probe VALUES (1); "
    candidate = len(sys.argv) > 1
    malformed = dict(error="22P02", statement_position=str(len(prefix) + 8))
    for query, failure in [
        (f"SELECT nspname IN ('public',{multi})" + public, dict(error="21000")),
        ("SELECT 'bad'::text[]" + public, malformed),
        (union("1", "true"), dict(error="42804", statement_position=str(len(prefix) + 64))),
        ("SELECT pg_catalog.pg_relation_is_publishable(absent)" + empty,
         dict(error="42703", statement_position=str(len(prefix) + 46))),
    ]:
        sql = prefix + query
        check(sql, client["observe"](conn, sql), dict(sql=sql, results=[dict(tag="INSERT 0 1"), failure], state="IDLE"))
        count = expect("SELECT count(*) FROM probe", dml["count"](0))
        changed = deepcopy(count)
        changed["results"][0]["rows"] = [["1"]]
        dml["reject_change"]("implicit batch committed", changed, count)
    for expr, field, value in [("'{ok}'::text[]", ("text", 1009), "{ok}"), ("NULL::int4[]", ("int4", 1007), None),
                               ("NULL::uuid[]", ("uuid", 2951), None)]:
        sql = "SELECT " + expr + public
        select(sql, [field], [[value]])
    # A cast with an unsupported element type still fails closed.
    unsupported = "SELECT NULL::inet[]" + public
    if candidate:
        expect(unsupported, dict(error="0A000"))
    else:
        select(unsupported, [("inet", 1041)], [[None]])
    select("SELECT k FROM probe", [("k", 20)], [])

    partition = ("SELECT confrelid FROM pg_catalog.pg_constraint WHERE confrelid IN (SELECT "
                 "pg_catalog.pg_partition_ancestors({}) UNION ALL VALUES ('1'::pg_catalog.regclass)) AND false")
    select(partition.format("'1'"), [("confrelid", 26)], [])
    expect(partition.format("absent"), dict(error="42703", statement_position="109"))
    expect(partition.format("true"), dict(error="42883", statement_position="75"))

    publication = ("SELECT (SELECT string_agg(attname, ', ') FROM pg_catalog.generate_series(0,"
                   "pg_catalog.array_upper(pr.prattrs::pg_catalog.int2[], 1)) s, pg_catalog.pg_attribute "
                   "WHERE attrelid = pr.prrelid AND attnum = prattrs[s]) FROM pg_catalog.pg_publication_rel pr WHERE false")
    valid = select(publication, [("string_agg", 25)], [])
    for source in ("attname", "', '", "0", "1", "attrelid", "pr.prrelid", "[s]"):
        sql = publication.replace(source, "[absent]" if source == "[s]" else "absent")
        error = expect(sql, dict(error="42703", statement_position=str(sql.index("absent") + 1)))
        changed = deepcopy(error)
        changed["results"] = valid["results"]
        dml["reject_change"]("unchecked publication reference", changed, error)


def index_keywords(conn):
    entries = (HERE / "postgres/keywords.tsv").read_text().splitlines()
    words = [line.split("\t") for line in entries]
    rendered = [(word, category, word if category == "U" else f'"{word}"') for word, category in words]
    if len(sys.argv) == 1:
        oracle = conn.exec_(b"SELECT word, catcode, quote_ident(word) FROM pg_get_keywords()")
        actual = [tuple(oracle.get_value(i, j).decode() for j in range(3)) for i in range(oracle.ntuples)]
        check("PostgreSQL keyword categories and quoting", sorted(actual), sorted(rendered))
        changed = actual.copy()
        changed[changed.index(("order", "R", '"order"'))] = ("order", "U", '"order"')
        dml["reject_change"]("wrong keyword category", sorted(changed), sorted(rendered))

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
        actual = sorted(result.get_value(i, 0).decode() for i in range(result.ntuples))
        check("keyword index definitions", actual, sorted(expected))
        if any(word == "order" for word, _, _ in batch):
            changed = [definition.replace('"order"', 'order') for definition in actual]
            dml["reject_change"]("unquoted reserved identifier", sorted(changed), sorted(expected))
        check("rollback", conn.exec_(b"ROLLBACK").command_status, b"ROLLBACK")


def exercise(dsn):
    check("psql version", subprocess.check_output(["psql", "--version"]).strip(), b"psql (PostgreSQL) 18.7")
    queries, oid = client["check_client"](dsn)
    # Reissue the verified hidden queries, including the one with no semicolon.
    expected = [json.loads(line) for line in (HERE / "describe_results.jsonl").read_text().splitlines()]
    check("catalog statement count", len(queries), 11)
    conn = dml["connect"](dsn)
    try:
        for i, (query, result, origins) in enumerate(zip(queries, expected, ORIGINS, strict=True)):
            if i == 0:
                result["rows"][0][0] = oid
            result["origins"] = origins
            sql = query.decode()
            observed = client["observe"](conn, sql, origins=True)
            reference = dict(sql=sql, results=[result], state="IDLE")
            check(sql, observed, reference)
            changed = deepcopy(observed)
            changed["results"][0]["origins"][0][1] += 1
            dml["reject_change"]("incorrect source attribute", changed, reference)
            if not result["rows"]:
                changed = deepcopy(observed)
                changed["results"][0]["fields"][0][1] = 0
                dml["reject_change"](sql, changed, reference)
        longest = "a" * 63
        for name, title in [(longest, longest), ("hello$world", "hello$world"), ('"my.notes"', "my.notes")]:
            script = f"CREATE TABLE {name} (k bigint);\n\\t off\n\\d public.{name}\n"
            display = (f'CREATE TABLE\nTable "public.{title}"\n'
                       'Column|Type|Collation|Nullable|Default\nk|bigint|||\n')
            check(name, client["psql"](dsn, script, script=True), (0, display.encode(), b""))
        catalog_scalars(conn, longest)
        index_keywords(conn)
    finally:
        conn.finish()
    check("transactional catalog", client["psql"](dsn, VARIANT, script=True), (0, DISPLAY, b""))
    check("unknown attribute", client["psql"](dsn, "SELECT c.absent FROM pg_catalog.pg_class c"),
          (1, b"", b"ERROR:  42703\n"))
    print("psql 18.7 CRUD, recovery, 11 catalog results, negative controls, DDL and keyword quoting matched.")


if __name__ == "__main__":
    dml["run"](exercise)
