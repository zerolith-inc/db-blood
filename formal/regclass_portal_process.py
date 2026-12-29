"""Compare named regclass portals across temporary namespace changes."""
import os
from pathlib import Path
import runpy
import socket
import sys

probe = runpy.run_path(str(Path(__file__).with_name("bytea_process.py")))
check, command = probe["check"], probe["command"]
frames = probe["local"]["frames"]
wire = frames["wire"]
ONE = "SELECT 'x'::regclass::oid AS a"
PAIR = ONE + ", 'y'::regclass::oid AS b"


def origin(conn, name, state):
    # OIDs vary by server. Use direct column origins independently of regclass.
    oid = command(conn, f"SELECT k FROM {name}", "SELECT 0", state=state).ftable(0)
    if not oid:
        raise AssertionError(f"missing origin for {name}")
    return str(oid).encode()


def readback(conn):
    expected = [origin(conn, name, "IDLE") for name in ("x", "y")]
    result = command(conn, PAIR, "SELECT 1")
    check("public OIDs", expected, [result.get_value(0, i) for i in range(2)])


def exercise(conn):
    for name in ("x", "y"):
        command(conn, f"CREATE TABLE {name}(k bigint PRIMARY KEY)", "CREATE TABLE")
    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    x, y = (origin(conn, name, "INTRANS") for name in ("x", "y"))
    with socket.socket(fileno=os.dup(conn.pgconn.socket)) as sock, sock.makefile("rb") as reader:
        sock.settimeout(5)

        def exchange(request, *expected):
            sock.sendall(request + wire["message"](b"S"))
            for frame in (*expected, (b"Z", b"T")):
                check(request, frame, frames["receive"](reader))

        def bind(portal, sql):
            exchange(wire["parse"](portal, sql) + wire["bind"](portal, portal),
                     wire["PARSED"], wire["BOUND"])

        def shadow(name):
            sql = f"CREATE TEMP TABLE {name}(k bigint PRIMARY KEY)"
            exchange(wire["message"](b"Q", wire["string"](sql)), wire["complete"]("CREATE TABLE"), (b"Z", b"T"))
            return origin(conn, name, "INTRANS")

        def execute(portal, *oids):
            exchange(wire["execute"](portal), wire["row"](*oids), wire["complete"]("SELECT 1"))

        bind("single", ONE)
        bind("before", PAIR)
        temp_x = shadow("x")
        execute("single", x)
        bind("between", PAIR)
        temp_y = shadow("y")
        check("distinct origins", 4, len({x, y, temp_x, temp_y}))
        bind("after", PAIR)
        execute("after", temp_x, temp_y)
        execute("between", temp_x, y)
        execute("before", x, y)
    command(conn, "ROLLBACK", "ROLLBACK")
    check("restored public origins", [x, y], [origin(conn, name, "IDLE") for name in ("x", "y")])


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, readback)
