"""Check extended recovery after retirement of a Zerolith connection target."""
import os
import runpy
import signal
import socket
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from struct import unpack

import psycopg

from harness import wire

workspace = runpy.run_path(str(Path(__file__).with_name("local_workspace.py")))
local, cli, check = (workspace[key] for key in ("local", "cli", "check"))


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

    sync = wire.message(b"S")
    select = wire.parse("", "SELECT * FROM t")
    bind, execute = wire.bind("", ""), wire.execute("")
    rollback = wire.parse("", "ROLLBACK") + bind + execute
    with closing(psycopg.connect(workspace["dsn"](port, db), autocommit=True)) as conn:
        local["query"](conn, "BEGIN", [{"tag": "BEGIN"}], "INTRANS")
        session = wire.WireSession(socket.socket(fileno=os.dup(conn.pgconn.socket)), handshake=False)
        try:
            session.sock.settimeout(5)
            session.sync(select + bind, wire.PARSED, wire.BOUND, status=b"T")
            if drained:
                session.sync(execute, wire.row(b"7"), wire.complete("SELECT 1"), status=b"T")
            cli(kind, "drop", name)
            replacement = cli(kind, "create", name, "--from", "main")
            check(replacement["id"] > created["id"], True)

            # Retry in E. No row, completion, metadata or queued recovery may
            # escape before Sync, even when the portal is already drained.
            probes = [execute, execute, wire.describe(b"P", ""), bind]
            if target != "live":
                probes.append(wire.describe(b"S", ""))
            for probe in probes:
                session.sock.sendall(probe + rollback + sync)
                retired(session.reader)
                check(session.receive(), wire.FAILED)
            session.sync(rollback, wire.PARSED, wire.BOUND, wire.complete("ROLLBACK"))
            session.sock.sendall(select + bind + execute + sync)
            retired(session.reader)
            check(session.receive(), wire.IDLE)
        finally:
            session.close(terminate=False)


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
