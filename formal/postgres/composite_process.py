"""Compare ordered composite keys and cascades across a server restart."""
from pathlib import Path
import runpy
import sys

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
response = runpy.run_path(str(Path(__file__).with_name("queries.py")))["response"]
reference = {}


def compare(conn, phase, sql):
    results = [response(conn.pgconn.exec_(query.encode())) for query in sql]
    for query, result in zip(sql, results):
        expected = "23505" if query in ("INSERT INTO pair VALUES (7,3)", "INSERT INTO pair VALUES (7,2)") else None
        if query == "SET CONSTRAINTS ALL IMMEDIATE":
            expected = "23505"
        assert result.get("error") == expected, (query, result)
    probe["check"](phase, reference.setdefault(phase, results), results)


def exercise(conn):
    compare(conn, "create", [
        "CREATE TABLE pair(a int,b int, PRIMARY KEY(b,a))",
        "CREATE TABLE edge(x int,y int, UNIQUE(y,x), FOREIGN KEY(x,y) REFERENCES pair MATCH FULL ON UPDATE CASCADE)",
        "INSERT INTO pair VALUES (7,2),(7,3),(8,2)",
        "INSERT INTO edge VALUES (2,7),(3,7),(2,8)",
        "INSERT INTO pair VALUES (7,3)",
        "UPDATE pair SET a=9,b=10 WHERE b=3",
        "CREATE TABLE slots(n integer UNIQUE DEFERRABLE INITIALLY DEFERRED)",
        "INSERT INTO slots VALUES (1),(2)",
        "BEGIN",
        "INSERT INTO slots VALUES (2)",
        "SET CONSTRAINTS ALL IMMEDIATE",
        "ROLLBACK",
        "UPDATE slots SET n=3-n",
    ])


def restart(conn):
    compare(conn, "restart", [
        "SELECT * FROM edge ORDER BY x,y",
        "SELECT conname,conkey,confkey,confmatchtype,pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid='edge'::regclass ORDER BY conname",
        "SELECT indkey,indnatts,indnkeyatts,pg_get_indexdef(indexrelid) FROM pg_index WHERE indrelid='pair'::regclass",
        "INSERT INTO pair VALUES (7,2)",
    ])


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, restart)
