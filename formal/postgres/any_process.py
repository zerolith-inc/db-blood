"""Check inferred, text and binary array parameters and three-valued ANY."""
from pathlib import Path
import runpy
import struct
import sys

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
check, command, values = probe["check"], probe["command"], probe["values"]


def exercise(conn):
    conn.execute("CREATE TABLE choices(id integer PRIMARY KEY, label text)")
    conn.execute("""INSERT INTO choices VALUES (1,'a,b'),(2,'NULL'),(3,'c'),(4,NULL)""")
    sql = "SELECT id FROM choices WHERE id=ANY($1) ORDER BY id"
    binary = struct.pack("!15i", 2, 0, 23, 2, 1, 2, 1, 4, 1, 4, 2, 4, 1, 4, 8)
    for array, oid, fmt, expected in [
        (b"{1,2,NULL}", 0, 0, [1, 2]), (b"{}", 1007, 0, []),
        (b"{3,4}", 1005, 0, [3, 4]), (b"{2,3000000000}", 1016, 0, [2]),
        (None, 1007, 1, []), (binary, 1007, 1, [1, 2]),
    ]:
        result = command(conn, sql, f"SELECT {len(expected)}", params=[array], types=[oid], formats=[fmt])
        check("integer ANY", [[str(n).encode()] for n in expected], values(result, [(b"id", 23, 4, 0)]))
    sql = "SELECT label=ANY($1) AS matched FROM choices ORDER BY id"
    result = command(conn, sql, "SELECT 4", params=[b'{"a,b","NULL",NULL}'], types=[1009])
    check("quoted strings and NULL", [[b"t"], [b"t"], [None], [None]], values(result, [(b"matched", 16, 1, 0)]))


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, lambda _: None)
