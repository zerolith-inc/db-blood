"""Compare all 44 columns and bootstrap visibility, including physical scan order."""
import sys

from harness.probe import run
from harness.sql import response


def exercise(conn):
    results = []
    for sql in [
        "SELECT * FROM information_schema.columns",
        "CREATE SCHEMA warehouse",
        "CREATE TABLE warehouse.parts (n bigint PRIMARY KEY, a integer, description text, "
        "active boolean, cost numeric(6,3), nickname varchar(7))",
        "SELECT * FROM information_schema.columns WHERE table_schema='warehouse' ORDER BY ordinal_position",
        "SELECT * FROM information_schema.columns",
    ]:
        result = response(conn.pgconn.exec_(sql.encode()))
        assert "error" not in result, (sql, result)
        results.append((sql, result))
    return results


if __name__ == "__main__":
    run(sys.argv[1], exercise)
