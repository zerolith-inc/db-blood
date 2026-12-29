"""Compare snapshot materialization, empty sources and conflict arbitration."""
from pathlib import Path
import runpy
import sys

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
command, check, values = probe["command"], probe["check"], probe["values"]


def readback(conn):
    result = command(conn, "SELECT * FROM dest ORDER BY id", "SELECT 4")
    check("snapshot", [[b"1", b"one"], [b"2", b"two"], [b"11", b"one"], [b"12", b"two"]],
          values(result, [(b"id", 23, 4, 0), (b"v", 25, -1, 0)]))


def exercise(conn):
    conn.execute("CREATE TABLE src(id integer PRIMARY KEY,v text)")
    conn.execute("CREATE TABLE dest(id integer PRIMARY KEY,v text)")
    command(conn, "INSERT INTO src VALUES(1,'one'),(2,'two'),(3,NULL)", "INSERT 0 3")
    result = command(conn, "INSERT INTO dest(v,id) SELECT v,id FROM src WHERE v IS NOT NULL ORDER BY id RETURNING id", "INSERT 0 2")
    check("returning", [[b"1"], [b"2"]], values(result, [(b"id", 23, 4, 0)]))
    command(conn, "INSERT INTO dest SELECT * FROM dest WHERE false", "INSERT 0 0")
    command(conn, "INSERT INTO dest SELECT id+10,v FROM dest", "INSERT 0 2")
    command(conn, "INSERT INTO dest SELECT * FROM src WHERE id<3 ON CONFLICT DO NOTHING", "INSERT 0 0")
    command(conn, "INSERT INTO dest SELECT * FROM src ORDER BY id DESC", "23505")
    readback(conn)


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, readback)
