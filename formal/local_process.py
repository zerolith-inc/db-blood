"""M6 local process acceptance. Pass the path to the foreground zerolith executable."""
from contextlib import closing, contextmanager
from pathlib import Path
from base64 import b64encode
from hashlib import pbkdf2_hmac, sha256
from hmac import digest
import os
import resource
import runpy
import secrets
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
from threading import Timer
import time

import psycopg

client = runpy.run_path(str(Path(__file__).with_name("postgres") / "local_server.py"))
frames = runpy.run_path(str(Path(__file__).with_name("postgres") / "simple_frames.py"))
HOST = "127.0.0.1"
ITEMS = client["COMMITTED"]
AFTER_CRASH = dict(ITEMS, tag="SELECT 3", rows=[*ITEMS["rows"], ["4", "durable"]])
VALUES = {"tag": "SELECT 3", "fields": [["k", 20, -1], ["v", 25, -1]],
          "rows": [["1", ""], ["2", None], ["3", "猫"]]}


def free_port():
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def configure(root):
    # Never pass the client password to the server. Use the standard
    # PostgreSQL verifier format and require SCRAM on every client.
    for name in list(os.environ):
        if name.startswith("PG"):
            del os.environ[name]
    password, salt = secrets.token_hex(24), secrets.token_bytes(16)
    salted = pbkdf2_hmac("sha256", password.encode(), salt, 4096)
    stored = sha256(digest(salted, b"Client Key", "sha256")).digest()
    server = digest(salted, b"Server Key", "sha256")
    verifier = root / "operator"
    passfile = root / "pgpass"
    for path in [verifier, passfile]:
        path.touch(mode=0o600)
    verifier.write_bytes(b"SCRAM-SHA-256$4096:" + b64encode(salt) + b"$" + b64encode(stored) + b":" + b64encode(server) + b"\n")
    passfile.write_text(f"{HOST}:*:*:postgres:{password}\n")
    os.environ.update(PGPASSFILE=str(passfile), PGREQUIREAUTH="scram-sha-256",
                      ZEROLITH_ADMIN_FILE=str(verifier))


def server_env():
    return {name: value for name, value in os.environ.items() if not name.startswith("PG")}


def command(executable, data, port):
    return [executable, "start", "--data-dir", data, "--port", str(port)]


def refused(executable, data, port, stage):
    # A hang, signal or successful exit is not an explicit rejection.
    result = subprocess.run(command(executable, data, port), env=server_env(), stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=10)
    reason = {"second writer": b"data directory in use", "damaged store": b"invalid local store"}[stage]
    if result.returncode != 1 or result.stderr != b"zerolith: " + reason + b"\n":
        raise AssertionError((stage, "expected specific refusal", result.returncode, result.stderr))


def limited_descriptors(proc, conn, port):
    # Exercise the running process under a temporary Linux soft limit.
    # The established transaction must outlive a deferred new admission.
    query(conn, "BEGIN; INSERT INTO items VALUES (8,'pending')",
          [{"tag": "BEGIN"}, {"tag": "INSERT 0 1"}], "INTRANS")
    limit = resource.prlimit(proc.pid, resource.RLIMIT_NOFILE)
    with socket.socket() as peer:
        peer.settimeout(5)
        try:
            resource.prlimit(proc.pid, resource.RLIMIT_NOFILE, (3, limit[1]))
            peer.connect((HOST, port))
            peer.sendall(bytes.fromhex("0000000804d2162f"))  # SSLRequest
            if select.select([peer], [], [], 0.1)[0] or proc.poll() is not None:
                raise AssertionError("lost the listener at the descriptor limit")
            visible = dict(ITEMS, tag="SELECT 3", rows=[*ITEMS["rows"], ["8", "pending"]])
            query(conn, client["SELECT"], [visible], "INTRANS")
            if select.select([peer], [], [], 0.1)[0]:
                raise AssertionError("listener did not defer admission")
        finally:
            if proc.poll() is None:
                resource.prlimit(proc.pid, resource.RLIMIT_NOFILE, limit)
        if peer.recv(1) != b"N":
            raise AssertionError("listener did not resume")
    query(conn, "ROLLBACK", [{"tag": "ROLLBACK"}])
    readback(conn, ITEMS)


def reserve_for_commit(proc, conn, port):
    # Linux allocates the lowest free descriptor. Leave exactly one slot,
    # enough for durable replacement of the WAL head or a new connection.
    query(conn, "CREATE TABLE pressure(k bigint PRIMARY KEY)", [{"tag": "CREATE TABLE"}])
    query(conn, "BEGIN; INSERT INTO pressure VALUES(1)",
          [{"tag": "BEGIN"}, {"tag": "INSERT 0 1"}], "INTRANS")
    used = {int(fd) for fd in os.listdir(f"/proc/{proc.pid}/fd")}
    first_free = next(fd for fd in range(len(used) + 1) if fd not in used)
    limit = resource.prlimit(proc.pid, resource.RLIMIT_NOFILE)
    with socket.socket() as peer:
        peer.settimeout(5)
        try:
            resource.prlimit(proc.pid, resource.RLIMIT_NOFILE, (first_free + 1, limit[1]))
            peer.connect((HOST, port))
            peer.sendall(bytes.fromhex("0000000804d2162f"))
            early = bool(select.select([peer], [], [], 0.15)[0])
            query(conn, "COMMIT", [{"tag": "COMMIT"}])
            if early:
                raise AssertionError("admitted a peer into the last descriptor")
        finally:
            if proc.poll() is None:
                resource.prlimit(proc.pid, resource.RLIMIT_NOFILE, limit)
        if peer.recv(1) != b"N":
            raise AssertionError("listener failed to resume after commit")
    with closing(psycopg.connect(client["local_dsn"](HOST, port), autocommit=True)) as observer:
        committed_under_pressure(observer)


def committed_under_pressure(conn):
    query(conn, "SELECT * FROM pressure", [
        {"tag": "SELECT 1", "fields": [["k", 20, -1]], "rows": [["1"]]}])


@contextmanager
def running(executable, data, port):
    dsn = client["local_dsn"](HOST, port)
    with subprocess.Popen(command(executable, data, port), env=server_env(), stdin=subprocess.DEVNULL) as proc:
        # libpq's connect_timeout does not bound a blocked Simple Query.
        watchdog = Timer(60, proc.kill)
        watchdog.start()
        try:
            deadline = time.monotonic() + 15
            while proc.poll() is None:
                try:
                    conn = psycopg.connect(dsn, autocommit=True)
                except psycopg.OperationalError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("PostgreSQL startup") from exc
                    time.sleep(0.05)
                    continue
                # Never retry a SQL mismatch after a successful handshake.
                with closing(conn):
                    yield proc, conn
                return
            raise AssertionError(("exited before PostgreSQL readiness", proc.returncode))
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()


def query(conn, sql, results, state="IDLE"):
    actual = client["observe"](conn.pgconn, sql)
    expected = dict(sql=sql, results=results, state=state)
    if actual != expected:
        raise AssertionError(("local SQL", expected, actual))


def readback(conn, items):
    query(conn, client["SELECT"], [items])
    query(conn, "SELECT * FROM t ORDER BY k", [VALUES])


def pending(conn, visible):
    query(conn, "BEGIN; INSERT INTO items VALUES(3,'private')",
          [{"tag": "BEGIN"}, {"tag": "INSERT 0 1"}], "INTRANS")
    query(conn, client["SELECT"], [visible], "INTRANS")


def stop(proc, conn, sig):
    if proc.poll() is not None:
        raise AssertionError(("exited before signal", sig, proc.returncode))
    proc.send_signal(sig)
    if sig == signal.SIGTERM:
        # Permit both abort and drain. Disconnect without COMMIT or ROLLBACK.
        conn.close()
    expected = 0 if sig == signal.SIGTERM else -signal.SIGKILL
    if proc.wait(timeout=10) != expected:
        raise AssertionError(("shutdown", sig, expected, proc.returncode))


def damaged_store(executable, data):
    # Damage the stopped store in place without assuming any file names.
    # Replace entries so we never write through a symlink or shared inode.
    for path in data.rglob("*"):
        if path.is_file():
            path.unlink()
            path.write_bytes(b"broken")

    def snapshot():
        return {p: None if p.is_dir() else p.read_bytes() for p in data.rglob("*")}

    before = snapshot()
    if not any(before.values()):
        raise AssertionError("no persistent files to damage")
    refused(executable, data, free_port(), "damaged store")
    if snapshot() != before:
        raise AssertionError("rewrote damaged store on refusal")


def protocol_errors(dsn):
    # A bad body retains framing and aborts the open transaction.
    conn = psycopg.pq.PGconn.connect(dsn.encode())
    try:
        with socket.socket(fileno=os.dup(conn.socket)) as sock, sock.makefile("rb") as reader:
            sock.settimeout(5)
            send = frames["message"]
            sock.sendall(send(b"Q", b"BEGIN\0") + send(b"Q", b"SELECT") + send(b"Q", b"ROLLBACK\0"))
            actual = [frames["receive"](reader) for _ in range(6)]
            expected = [frames["complete"]("BEGIN"), (b"Z", b"T"), (b"E", [b"C08P01"]),
                        (b"Z", b"E"), frames["complete"]("ROLLBACK"), (b"Z", b"I")]
            if actual != expected:
                raise AssertionError((expected, actual))
            sock.sendall(b"?")
            if frames["receive"](reader) != (b"E", [b"C08P01"]) or reader.read(1):
                raise AssertionError("unknown message must terminate the connection")
    finally:
        conn.finish()


def contention(dsn, holder, commit, *, half_close=False):
    query(holder, "BEGIN; UPDATE items SET label='busy' WHERE id=2",
          [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
    waiter = psycopg.pq.PGconn.connect(dsn.encode())
    try:
        with socket.socket(fileno=os.dup(waiter.socket)) as sock, sock.makefile("rb") as reader:
            sock.settimeout(5)
            sql = ["BEGIN; UPDATE items SET label='keep' WHERE label='keep'; COMMIT",
                   "UPDATE items SET label='keep' WHERE id=2"]
            if half_close:
                sql[0] = sql[0].replace("; COMMIT", "; INSERT INTO items VALUES(9,'marker'); COMMIT")
            send = frames["message"]
            sock.sendall(b"".join(send(b"Q", frames["string"](q)) for q in sql))
            # The Blood executor flushes the completed prefix on suspension.
            # Read exactly that many bytes without buffered read-ahead.
            begin = send(b"C", b"BEGIN\0")
            prefix = b""
            while len(prefix) < len(begin):
                part = sock.recv(len(begin) - len(prefix))
                if not part:
                    raise AssertionError("waiter disconnected before BEGIN")
                prefix += part
            if prefix != begin:
                raise AssertionError(("unexpected prefix", prefix))
            if half_close:
                sock.sendall(send(b"X"))
                sock.shutdown(socket.SHUT_WR)
            # Complete another round trip before releasing the holder.
            busy = dict(ITEMS, rows=[ITEMS["rows"][0], ["2", "busy"]])
            query(holder, client["SELECT"], [busy], "INTRANS")
            if select.select([sock], [], [], 0.1)[0]:
                raise AssertionError("completion or disconnect before holder release")
            if commit:
                query(holder, "COMMIT", [{"tag": "COMMIT"}])
            else:
                holder.close()
            tags = ["UPDATE 0" if commit else "UPDATE 1", "COMMIT"]
            if half_close:
                tags.insert(-1, "INSERT 0 1")
            expected = [frames["complete"](t) for t in tags]
            expected += [(b"Z", b"I"), frames["complete"]("UPDATE 1"), (b"Z", b"I")]
            actual = [frames["receive"](reader) for _ in expected]
            if actual != expected:
                raise AssertionError((expected, actual))
            if half_close and reader.read(1):
                raise AssertionError("response after Terminate")
    finally:
        waiter.finish()


def reset_waiter(dsn, holder, observer):
    # A FIN still allows reply delivery. A reset must abort the whole
    # transaction and release its earlier row while the holder is active.
    query(holder, "BEGIN; UPDATE items SET label='holder' WHERE id=2",
          [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
    waiter = psycopg.pq.PGconn.connect(dsn.encode())
    try:
        with socket.socket(fileno=os.dup(waiter.socket)) as sock:
            sock.settimeout(5)
            send = frames["message"]
            sql = "BEGIN; UPDATE items SET label='waiter' WHERE id=1; UPDATE items SET label='blocked' WHERE id=2"
            sock.sendall(send(b"Q", frames["string"](sql)))
            with sock.makefile("rb") as reader:
                for tag in ("BEGIN", "UPDATE 1"):
                    if frames["receive"](reader) != frames["complete"](tag):
                        raise AssertionError(("missing prefix before reset", tag))
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    finally:
        waiter.finish()
    observer.pgconn.send_query(b"BEGIN; UPDATE items SET label='next' WHERE id=1")
    deadline = time.monotonic() + 5
    for tag in (b"BEGIN", b"UPDATE 1", None):
        while observer.pgconn.is_busy():
            remaining = max(0, deadline - time.monotonic())
            if not select.select([observer.pgconn.socket], [], [], remaining)[0]:
                raise AssertionError("reset waiter kept its previous lock")
            observer.pgconn.consume_input()
        result = observer.pgconn.get_result()
        if (None if result is None else result.command_status) != tag:
            raise AssertionError(("after reset", tag, result))
    query(observer, "ROLLBACK", [{"tag": "ROLLBACK"}])
    query(holder, "ROLLBACK", [{"tag": "ROLLBACK"}])
    readback(observer, ITEMS)


def sessions(port):
    dsn = client["local_dsn"](HOST, port)
    # Validate admission with the same authenticated role and another database.
    other = psycopg.pq.PGconn.connect(client["local_dsn"](HOST, port, dbname="missing").encode())
    try:
        if other.status != psycopg.pq.ConnStatus.BAD or b"missing" not in other.error_message:
            raise AssertionError("unresolved database must be refused explicitly")
    finally:
        other.finish()
    protocol_errors(dsn)
    client["check_server"](HOST, port)
    frames["check_connection"](psycopg.pq.PGconn.connect(dsn.encode()))
    with closing(psycopg.connect(dsn, autocommit=True)) as first, closing(psycopg.connect(dsn, autocommit=True)) as second:
        if first.info.backend_pid == second.info.backend_pid:
            raise AssertionError("duplicate backend PID")
        query(first, "BEGIN; UPDATE items SET label='private' WHERE id=2",
              [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
        readback(second, ITEMS)
        query(first, "ROLLBACK", [{"tag": "ROLLBACK"}])
        readback(second, ITEMS)
        reset_waiter(dsn, first, second)
        contention(dsn, first, True, half_close=True)
        readback(second, dict(ITEMS, tag="SELECT 3", rows=[*ITEMS["rows"], ["9", "marker"]]))
        query(second, "DELETE FROM items WHERE id=9", [{"tag": "DELETE 1"}])
        readback(second, ITEMS)
        for commit in (True, False):
            contention(dsn, first, commit)
            readback(second, ITEMS)


def lifecycle(executable, root):
    data = root / "data"
    data.mkdir(mode=0o700)
    port = free_port()
    with running(executable, data, port) as (proc, conn):
        reserve_for_commit(proc, conn, port)
        conn.close()
        # Includes disconnect in an open transaction, reconnect and key reuse.
        sessions(port)
        other = free_port()
        if other == port:
            raise AssertionError("writer lost its listening port")
        refused(executable, data, other, "second writer")
        with closing(psycopg.connect(client["local_dsn"](HOST, port), autocommit=True)) as live:
            readback(live, ITEMS)
            limited_descriptors(proc, live, port)
            pending(live, client["PRIVATE"])
            stop(proc, live, signal.SIGTERM)

    # Reuse the contender's port after release. A previous clean shutdown
    # alone cannot account for the newly acknowledged row after SIGKILL.
    with running(executable, data, other) as (proc, conn):
        committed_under_pressure(conn)
        readback(conn, ITEMS)
        query(conn, "INSERT INTO items VALUES(4,'durable')", [{"tag": "INSERT 0 1"}])
        pending(conn, dict(ITEMS, tag="SELECT 4", rows=[*client["PRIVATE"]["rows"], ["4", "durable"]]))
        stop(proc, conn, signal.SIGKILL)

    with running(executable, data, other) as (proc, conn):
        readback(conn, AFTER_CRASH)
        stop(proc, conn, signal.SIGTERM)
    damaged_store(executable, data)


if __name__ == "__main__":
    executable, = sys.argv[1:]
    with tempfile.TemporaryDirectory() as root:
        configure(Path(root))
        lifecycle(executable, Path(root))
    print("M6 local process: startup, exclusion, disconnect, SIGTERM, SIGKILL and damaged store checked.")
