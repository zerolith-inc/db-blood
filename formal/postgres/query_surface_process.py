"""Compare complete Simple Query replies on fresh PostgreSQL and Blood stores."""
from pathlib import Path
import runpy
import sys

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
observe = runpy.run_path(str(Path(__file__).with_name("queries.py")))["observe"]

QUERIES = [
    "SELECT current_user, session_user, current_schema(), current_schemas(true), current_schemas(false)",
    "SELECT datname, datallowconn, datistemplate FROM pg_database WHERE datname=current_database()",
    "SELECT boot_val FROM pg_settings WHERE name = 'search_path'",
    "SELECT n.oid,n.*,d.description FROM pg_catalog.pg_namespace n LEFT OUTER JOIN pg_catalog.pg_description d ON d.objoid=n.oid AND d.objsubid=0 AND d.classoid='pg_namespace'::regclass ORDER BY nspname",
    "CREATE SCHEMA team",
    "SET search_path TO team, public",
    "SHOW search_path",
    "SELECT current_schema, current_schemas(false)",
    "CREATE TABLE items(id integer PRIMARY KEY, tag text, flag boolean, n integer)",
    "INSERT INTO items VALUES (1,'red',true,3),(2,'red',false,4),(3,'blue',NULL,1),(4,NULL,true,NULL)",
    "RESET search_path",
    "SELECT * FROM items",
    "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema='team' AND table_name='items')",
    "SELECT column_name, ordinal_position FROM information_schema.columns WHERE table_schema='team' AND table_name='items' ORDER BY 2",
    "SET search_path TO team",
    "SELECT i.id, i.tag FROM items i WHERE flag OR (NOT flag AND n>3) ORDER BY 2 NULLS FIRST,1 DESC",
    "SELECT id FROM items WHERE n<=3 AND tag NOT LIKE 'r%' AND id NOT IN (1,4) ORDER BY 1",
    "SELECT DISTINCT tag FROM items ORDER BY 1 NULLS FIRST",
    "SELECT id,coalesce(tag,'none'),nullif(n,3),greatest(n,2),least(n,2),CASE WHEN flag THEN n+2 ELSE 0 END FROM items ORDER BY 1",
    "SELECT id,n*2,n-1,n/2,n%2,n::bigint FROM items ORDER BY 1",
    "SELECT tag,count(*),count(n),sum(n),min(n),max(n) FROM items GROUP BY tag ORDER BY 1",
    "SELECT count(*),sum(n) FROM items WHERE false GROUP BY ()",
    "SELECT tag,count(*) FROM items GROUP BY tag HAVING count(*)>1 ORDER BY tag",
    "CREATE TABLE more(id integer PRIMARY KEY,label text)",
    "INSERT INTO more VALUES(1,'One'),(5,'Five')",
    "SELECT i.id,m.label FROM items i LEFT JOIN more m ON i.id=m.id ORDER BY 1",
    "SELECT i.id,m.id FROM items i RIGHT JOIN more m ON i.id=m.id ORDER BY 2",
    "SELECT i.id,m.id FROM items i FULL JOIN more m ON i.id=m.id ORDER BY 2,1",
    "SELECT * FROM items FULL JOIN more USING(id) ORDER BY 1",
    "SELECT i.id,m.id FROM items i CROSS JOIN more m ORDER BY 1,2",
    "SELECT id FROM items i WHERE NOT EXISTS (SELECT 1 FROM more m WHERE m.id=i.id) ORDER BY 1",
    "SELECT id,(SELECT label FROM more m WHERE m.id=i.id) FROM items i ORDER BY 1",
    "SELECT id FROM items UNION SELECT id FROM more ORDER BY 1",
    "SELECT id FROM items UNION ALL SELECT id FROM more ORDER BY 1",
    "WITH selected AS (SELECT id,tag FROM items WHERE flag) SELECT id FROM selected ORDER BY id",
    "WITH RECURSIVE t(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM t WHERE n<4) SELECT n FROM t ORDER BY n",
    "SELECT id,row_number() OVER (ORDER BY id),rank() OVER (ORDER BY tag),dense_rank() OVER (ORDER BY tag) FROM items ORDER BY id",
    "SELECT id,sum(n) OVER (ORDER BY id ROWS BETWEEN 1 PRECEDING AND CURRENT ROW) FROM items ORDER BY id",
    "SELECT id,rank() OVER (PARTITION BY flag ORDER BY n),sum(n) OVER (PARTITION BY tag ORDER BY id) FROM items ORDER BY id",
    "SELECT id,sum(n) OVER (ORDER BY n GROUPS BETWEEN 1 PRECEDING AND CURRENT ROW),sum(n) OVER (ORDER BY n RANGE BETWEEN 1 PRECEDING AND CURRENT ROW) FROM items ORDER BY id",
    "SELECT tag,avg(n) FROM items GROUP BY tag ORDER BY 1",
    "SELECT i.id,m.label FROM items i LEFT JOIN more m ON i.id=m.id ORDER BY i.id",
    "CREATE TABLE notes(id integer PRIMARY KEY,item_id integer REFERENCES items(id))",
    "INSERT INTO notes VALUES (1,1)",
    "CREATE TEMP TABLE ephemeral(id integer)",
    "INSERT INTO ephemeral VALUES(1)",
    "BEGIN READ ONLY",
    "SELECT * FROM ephemeral FOR UPDATE",
    "UPDATE ephemeral SET id=2 RETURNING id",
    "COMMIT",
    "SELECT * FROM ephemeral",
    "SELECT datcollate,datctype FROM pg_database WHERE datname=current_database()",
]
EXPECTED = []


def window_counts(conn):
    """Exercise a single partition across the former million-member work boundary."""
    conn.execute("CREATE TABLE window_rows(k integer)")
    conn.execute("INSERT INTO window_rows VALUES " + ",".join(f"({i})" for i in range(1000)))
    for size in (1000, 1001):
        if size == 1001:
            conn.execute("INSERT INTO window_rows VALUES (NULL)")
        for arg, count in (("*", size), ("k", 1000)):
            sql = f"SELECT count({arg}) OVER () AS n FROM window_rows"
            observed = observe(conn.pgconn, sql)
            expected = dict(tag=f"SELECT {size}", fields=[["n", 20, -1]], rows=[[str(count)]] * size)
            if observed["state"] != "IDLE" or observed["results"] != [expected]:
                raise AssertionError((sql, size, str(observed)[:250]))
    sql = """SELECT k, count(*) OVER (ORDER BY k ROWS UNBOUNDED PRECEDING),
                    count(k) OVER (PARTITION BY k % 2),
                    count(*) OVER (ORDER BY k ROWS UNBOUNDED PRECEDING EXCLUDE CURRENT ROW)
             FROM window_rows WHERE k < 3 ORDER BY k"""
    if conn.execute(sql).fetchall() != [(0, 1, 2, 0), (1, 2, 1, 1), (2, 3, 2, 2)]:
        raise AssertionError("changing window frame, partition or exclusion")


def exercise(conn):
    window_counts(conn)
    reference = not EXPECTED
    failures = []
    for i, sql in enumerate(QUERIES):
        result = observe(conn.pgconn, sql)
        if reference:
            error = result["results"][0].get("error")
            if error != ("42P01" if sql == "SELECT * FROM items" else None):
                raise AssertionError(result)
            EXPECTED.append(result)
        elif EXPECTED[i] != result:
            failures.append((i, EXPECTED[i], result))
    print(f"{len(QUERIES)-len(failures)}/{len(QUERIES)} matched")
    if failures:
        for failure in failures:
            print(failure)
        raise AssertionError(len(failures))


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, lambda _: None)
