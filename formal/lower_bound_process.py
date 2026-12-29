"""Compare inclusive SELECT lower bounds before and after indexing and recovery."""
from pathlib import Path
import runpy
from struct import pack
import sys

probe = runpy.run_path(str(Path(__file__).with_name("bytea_process.py")))
check, command, values = probe["check"], probe["command"], probe["values"]

LO, HI = -(1 << 63), (1 << 63) - 1
NUMBERS = [LO, -1, 0, 0, 2, HI]
QUERY = "SELECT n FROM bounds WHERE n >= $1 ORDER BY n"


def readback(conn):
    for bound in [LO, -1, 0, 1, HI, None]:
        expected = [[pack(">q", n)] for n in NUMBERS if bound is not None and n >= bound]
        data = None if bound is None else pack(">q", bound)
        rows = conn.pgconn.exec_params(QUERY.encode(), [data], [20], [1], 1)
        check(bound, f"SELECT {len(expected)}".encode(), rows.command_status)
        check(bound, expected, values(rows, [(b"n", 20, 8, 1)]))
    for bound, expected in [(str(LO-1), NUMBERS), (str(HI+1), []), ("'-1'", NUMBERS[1:]), ("NULL", [])]:
        rows = command(conn, QUERY.replace("$1", bound), f"SELECT {len(expected)}")
        check(bound, [[str(n).encode()] for n in expected], values(rows, [(b"n", 20, 8, 0)]))
    for name, bound, oid, expected in [
        ("s", "雪".encode(), 25, ["雪".encode()]),
        ("b", b"\0", 17, [b"\0", b"\0\xff", b"\xff"]),
    ]:
        sql = f"SELECT {name} FROM bounds WHERE {name} >= $1 ORDER BY {name}"
        rows = conn.pgconn.exec_params(sql.encode(), [bound], None, [1], 1)
        check(name, [[v] for v in expected], values(rows, [(name.encode(), oid, -1, 1)]))
    command(conn, QUERY, "42883", params=[b"0"], types=[25])


def exercise(conn):
    command(conn, "CREATE TABLE bounds(n bigint, s text, b bytea)", "CREATE TABLE")
    command(conn, rf"INSERT INTO bounds VALUES (2,'雪','\xff'),(-1,'a','\x00ff'),(NULL,NULL,NULL),"
                  rf"(0,'z',''),({LO},NULL,'\x00'),({HI},NULL,NULL),(0,NULL,NULL)", "INSERT 0 7")
    readback(conn)
    command(conn, "CREATE INDEX by_number ON bounds(n)", "CREATE INDEX")
    readback(conn)
    command(conn, "CREATE INDEX by_string ON bounds(s)", "CREATE INDEX")
    command(conn, "CREATE INDEX by_bytes ON bounds(b)", "CREATE INDEX")
    readback(conn)


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, readback)
