"""Exercise arbiter selection, RETURNING, duplicate targets and rollback."""
from pathlib import Path
import runpy
import sys

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
command, check, values = probe["command"], probe["check"], probe["values"]
FIELDS = [(b"id", 23, 4, 0), (b"v", 25, -1, 0)]


def readback(conn):
    result = command(conn, "SELECT * FROM records ORDER BY id", "SELECT 3")
    check("committed replacements", [[b"1", b"b"], [b"2", b"z"], [b"3", b"c"]], values(result, FIELDS))


def exercise(conn):
    conn.execute("CREATE TABLE records(id int PRIMARY KEY, v text UNIQUE)")
    insert = "INSERT INTO records VALUES"
    update = " ON CONFLICT(id) DO UPDATE SET v=excluded.v"
    command(conn, insert + "(1,'a')", "INSERT 0 1")
    result = command(conn, insert + "(1,'b'),(2,'z'),(2,'z') ON CONFLICT DO NOTHING RETURNING *", "INSERT 0 1")
    check("only inserted", [[b"2", b"z"]], values(result, FIELDS))
    command(conn, insert + "(1,'b')" + update + " WHERE false RETURNING *", "INSERT 0 0")
    result = command(conn, insert + "(1,'b'),(3,'c')" + update + " RETURNING *", "INSERT 0 2")
    check("updated and inserted", [[b"1", b"b"], [b"3", b"c"]], values(result, FIELDS))
    command(conn, insert + "(7,'z') ON CONFLICT(v) DO NOTHING", "INSERT 0 0")
    command(conn, insert + "(7,'z') ON CONFLICT(id) DO NOTHING", "23505")
    command(conn, insert + "(1,'x'),(1,'y')" + update, "21000")
    command(conn, insert + "(7,'x'),(7,'y')" + update, "21000")
    command(conn, insert + "(1,'z')" + update, "23505")
    readback(conn)


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, readback)
