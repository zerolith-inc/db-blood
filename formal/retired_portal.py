"""Check extended recovery after retirement of a Zerolith connection target."""
from contextlib import closing
import os
from pathlib import Path
import runpy
import signal
import socket
from struct import unpack
import sys
import tempfile

import psycopg

workspace = runpy.run_path(str(Path(__file__).with_name("local_workspace.py")))
local, cli, check = (workspace[key] for key in ("local", "cli", "check"))
frames = local["frames"]
wire = frames["wire"]


def retired(reader):
    # The ordinary frame comparator strips severity. Require a recoverable
    # diagnostic here, even if the connection happens to stay open.
    check(reader.read(1), b"E")
    length, = unpack("!I", reader.read(4))
    if not 4 <= length <= 65536:
        raise AssertionError(("invalid ErrorResponse length", length))
    body = reader.read(length - 4)
    check((len(body), body[-2:]), (length - 4, b"\0\0"))
    check(sorted(f for f in body.split(b"\0") if f[:1] in (b"C", b"S", b"V")),
          [b"C3D000", b"SERROR", b"VERROR"])


def exercise(port, target, drained):
    kind = "snapshot" if target == "snapshot" else "branch"
    name = target + ("_drained" if drained else "_first")
    created = cli(kind, "create", name, "--from", "main")
    if target == "history":
        db = cli(kind, "view", name, "--at", str(created["id"]))["target"]["dbname"]
    elif target == "snapshot":
        db = cli(kind, "view", name)["target"]["dbname"]
    else:
        db = name

    sync = wire["message"](b"S")
    select = wire["parse"]("", "SELECT * FROM t")
    bind, execute = wire["bind"]("", ""), wire["execute"]("")
    rollback = wire["parse"]("", "ROLLBACK") + bind + execute
    with closing(psycopg.connect(workspace["dsn"](port, db), autocommit=True)) as conn:
        local["query"](conn, "BEGIN", [{"tag": "BEGIN"}], "INTRANS")
        with socket.socket(fileno=os.dup(conn.pgconn.socket)) as sock, sock.makefile("rb") as reader:
            sock.settimeout(5)

            def exchange(request, *expected):
                sock.sendall(request + sync)
                for frame in expected:
                    check(frames["receive"](reader), frame)

            exchange(select + bind, wire["PARSED"], wire["BOUND"], (b"Z", b"T"))
            if drained:
                exchange(execute, wire["row"](b"7"), wire["complete"]("SELECT 1"), (b"Z", b"T"))
            cli(kind, "drop", name)
            replacement = cli(kind, "create", name, "--from", "main")
            check(replacement["id"] > created["id"], True)

            # Retry in E. No row, completion, metadata or queued recovery may
            # escape before Sync, even when the portal is already drained.
            probes = [execute, execute, wire["describe"](b"P", ""), bind]
            if target != "live":
                probes.append(wire["describe"](b"S", ""))
            for probe in probes:
                sock.sendall(probe + rollback + sync)
                retired(reader)
                check(frames["receive"](reader), (b"Z", b"E"))
            exchange(rollback, wire["PARSED"], wire["BOUND"], wire["complete"]("ROLLBACK"), (b"Z", b"I"))
            sock.sendall(select + bind + execute + sync)
            retired(reader)
            check(frames["receive"](reader), (b"Z", b"I"))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        local["configure"](root)
        for name in ("db", "state"):
            (root / name).mkdir(mode=0o700)
        os.environ.update(ZEROLITH_STATE_DIR=str(root / "state"), ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"))
        port = local["free_port"]()
        with local["running"](sys.argv[1], root / "db", port) as (proc, admin):
            local["query"](admin, "CREATE TABLE t(k bigint); INSERT INTO t VALUES (7)",
                           [{"tag": "CREATE TABLE"}, {"tag": "INSERT 0 1"}])
            for target in ("snapshot", "history", "live"):
                for drained in (True, False):
                    exercise(port, target, drained)
            local["stop"](proc, admin, signal.SIGTERM)
    print("Extended target retirement: first and drained Execute, failed retries, rollback and idle rejection checked.")
