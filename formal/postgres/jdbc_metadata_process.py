"""Compare pgJDBC DatabaseMetaData on the two disposable servers."""
import subprocess
import sys

from harness.probe import run
from harness.sql import check


def exercise(conn):
    conn.execute("CREATE TABLE parent(id integer PRIMARY KEY)")
    conn.execute("CREATE TABLE child(id integer PRIMARY KEY, pid integer REFERENCES parent(id))")
    output = subprocess.check_output(["jdbc-metadata", str(conn.info.port)], text=True, timeout=30)
    result = dict(line.split(" ", 1) for line in output.splitlines())
    check("metadata methods", 8, len(result))
    check("getCatalogs", "[[main], [postgres], [template1]]", result["catalogs"])
    if any(value == "[]" for value in result.values()):
        raise AssertionError(result)
    return result


if __name__ == "__main__":
    run(sys.argv[1], exercise)
    print("8/8 driver calls identical")
