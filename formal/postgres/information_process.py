"""Compare all 44 columns and bootstrap visibility, including physical scan order."""
from pathlib import Path
import runpy
import sys

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
response = runpy.run_path(str(Path(__file__).with_name("queries.py")))["response"]
reference = []


def exercise(conn):
    for n, sql in enumerate([
        "SELECT * FROM information_schema.columns",
        "CREATE SCHEMA warehouse",
        "CREATE TABLE warehouse.parts (n bigint PRIMARY KEY, a integer, description text, "
        "active boolean, cost numeric(6,3), nickname varchar(7))",
        "SELECT * FROM information_schema.columns WHERE table_schema='warehouse' ORDER BY ordinal_position",
        "SELECT * FROM information_schema.columns",
    ]):
        result = response(conn.pgconn.exec_(sql.encode()))
        assert "error" not in result, (sql, result)
        if len(reference) == n:
            reference.append(result)
            continue
        expected = reference[n]
        probe["check"](sql, expected.get("fields"), result.get("fields"))
        probe["check"](sql, expected["tag"], result["tag"])
        for i, (a, b) in enumerate(zip(expected.get("rows", []), result.get("rows", []), strict=True)):
            probe["check"]((sql, i), a, b)


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, lambda _: None)
