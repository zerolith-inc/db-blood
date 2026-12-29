"""M6 local process acceptance. Pass the path to the foreground zerolith executable."""
from contextlib import ExitStack, closing, contextmanager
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
startup = runpy.run_path(str(Path(__file__).with_name("postgres") / "startup.py"))
frames = runpy.run_path(str(Path(__file__).with_name("postgres") / "simple_frames.py"))
response = runpy.run_path(str(Path(__file__).with_name("postgres") / "queries.py"))["response"]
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


@contextmanager
def postgres_reference(root, port):
    """Use the configured verifier on TCP. Only bootstrap uses the private Unix socket."""
    data = root / "pg"
    subprocess.run(["initdb", "-D", data, "-U", "postgres", "--no-locale", "-E", "UTF8",
                    "--auth-local=trust", "--auth-host=reject"], check=True, stdout=subprocess.DEVNULL)
    (data / "pg_hba.conf").write_text(
        "local postgres postgres trust\nhostnossl main postgres 127.0.0.1/32 scram-sha-256\n"
    )
    ctl = ["pg_ctl", "-D", data, "-w", "-s"]
    try:
        options = f"-k {root} -h {HOST} -p {port}"
        subprocess.run([*ctl, "-o", options, "-l", root / "log", "start"], check=True)
        with psycopg.connect(host=str(root), port=port, user="postgres", dbname="postgres",
                             require_auth="none", autocommit=True) as admin:
            if admin.info.server_version != 180007:
                raise AssertionError("expected PostgreSQL 18.7")
            admin.execute("CREATE DATABASE main")
            verifier = (root / "operator").read_text().strip()
            admin.execute(psycopg.sql.SQL("ALTER ROLE postgres PASSWORD {}").format(verifier))
        yield
    finally:
        if (data / "postmaster.pid").exists():
            subprocess.run([*ctl, "-m", "immediate", "stop"], check=True)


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
    with socket.socket() as peer:
        peer.settimeout(5)
        with free_descriptors(proc, 0):
            peer.connect((HOST, port))
            peer.sendall(bytes.fromhex("0000000804d2162f"))  # SSLRequest
            if select.select([peer], [], [], 0.1)[0] or proc.poll() is not None:
                raise AssertionError("lost the listener at the descriptor limit")
            visible = dict(ITEMS, tag="SELECT 3", rows=[*ITEMS["rows"], ["8", "pending"]])
            query(conn, client["SELECT"], [visible], "INTRANS")
            if select.select([peer], [], [], 0.1)[0]:
                raise AssertionError("listener did not defer admission")
        if peer.recv(1) != b"N":
            raise AssertionError("listener did not resume")
    query(conn, "ROLLBACK", [{"tag": "ROLLBACK"}])
    readback(conn, ITEMS)


def disconnect_cases(dsn, observer, proc=None, port=None):
    terminate = frames["message"](b"X", b"")
    commit = frames["message"](b"Q", b"COMMIT\0")
    # Cut after the tag, inside the length or before the last body byte.
    cases = [(terminate, b"", False), (terminate[:1], terminate[1:], True)]
    cases.extend((commit[:end], b"", True) for end in (1, 3, -1))
    for data, tail, half_close in cases:
        with closing(psycopg.connect(dsn, autocommit=True)) as conn, socket.socket() as queued:
            queued.settimeout(3)
            query(conn, "BEGIN; UPDATE items SET label='private' WHERE id=2",
                  [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
            with ExitStack() as limit, socket.socket(fileno=os.dup(conn.pgconn.socket)) as sock:
                if proc is not None:
                    limit.enter_context(free_descriptors(proc, 0))
                    queued.connect((HOST, port))
                    queued.sendall(struct.pack("!II", 8, 80877103))
                # Complete this session's first Query while admission is deferred.
                query(conn, "UPDATE items SET label='pending' WHERE id=2", [{"tag": "UPDATE 1"}], "INTRANS")
                if proc is not None and select.select([queued], [], [], 0.05)[0]:
                    raise AssertionError("expected deferred startup")
                sock.settimeout(3)
                sock.sendall(data)
                if half_close:
                    if select.select([sock], [], [], 0.05)[0]:
                        raise AssertionError(("premature response to incomplete input", data))
                    if tail:
                        sock.sendall(tail)
                    sock.shutdown(socket.SHUT_WR)
                if sock.recv(1):
                    raise AssertionError(("unexpected reply on disconnect", data))
                # Check lock release before restoring the listener. This
                # transaction rolls back and requires no durable commit.
                query(observer, "BEGIN; UPDATE items SET label='acquired' WHERE id=2; ROLLBACK",
                      [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}, {"tag": "ROLLBACK"}])
            if proc is not None and queued.recv(1) != b"N":
                raise AssertionError("admission did not recover")
        if proc is None:
            query(observer, client["SELECT"], [ITEMS])
        else:
            readback(observer, ITEMS)


def check_wal_slot(proc, *, replenishing=False):
    limit, _ = resource.prlimit(proc.pid, resource.RLIMIT_NOFILE)
    used = {int(fd) for fd in os.listdir(f"/proc/{proc.pid}/fd")}
    # With no startup open the loop can briefly probe /dev/null in the
    # last slot. A retained standby still fails the second sample and COMMIT.
    if replenishing and sum(fd < limit for fd in used) == limit:
        time.sleep(0.001)
        used = {int(fd) for fd in os.listdir(f"/proc/{proc.pid}/fd")}
    if limit - sum(fd < limit for fd in used) != 1:
        raise AssertionError(("expected one free WAL descriptor", limit, used))
    return next(fd for fd in range(limit) if fd not in used)


def reserve_for_commit(proc, conn, port):
    query(conn, "CREATE TABLE pressure(k bigint PRIMARY KEY)", [{"tag": "CREATE TABLE"}])
    query(conn, "BEGIN; INSERT INTO pressure VALUES(1)",
          [{"tag": "BEGIN"}, {"tag": "INSERT 0 1"}], "INTRANS")
    # A negotiation reply proves acceptance, not consumption of the WAL
    # descriptor. Check the actual slot while the startup is still open.
    with free_descriptors(proc, 1):
        with socket.create_connection((HOST, port), timeout=5) as peer:
            negotiate(peer)
            check_wal_slot(proc)
            query(conn, "COMMIT", [{"tag": "COMMIT"}])
        with socket.create_connection((HOST, port), timeout=5) as peer:
            reject_startup(peer)
    dsn = client["local_dsn"](HOST, port)
    with closing(psycopg.connect(dsn, autocommit=True)) as observer:
        committed_under_pressure(observer)
        restored_logins(proc, port, dsn)


def restored_logins(proc, port, dsn):
    # Keep the first login open so it cannot free capacity for the batch.
    with ExitStack() as stack:
        for count in (1, 2):
            with socket.socket() as idle:
                idle.settimeout(3)
                try:
                    with free_descriptors(proc, 1):
                        idle.connect((HOST, port))
                        negotiate(idle)
                        check_wal_slot(proc)
                        proc.send_signal(signal.SIGSTOP)
                        if not os.WIFSTOPPED(os.waitpid(proc.pid, os.WUNTRACED)[1]):
                            raise AssertionError("server did not pause")
                    # Queue all TCP connects after restoration but before
                    # the server can replenish or classify the first one.
                    logins = [psycopg.generators.connect(dsn) for _ in range(count)]
                    for login in logins:
                        next(login)
                finally:
                    proc.send_signal(signal.SIGCONT)
                for login in logins:
                    pgconn = psycopg.waiting.wait_conn(login, timeout=5)
                    conn = stack.enter_context(closing(psycopg.Connection(pgconn)))
                    committed_under_pressure(conn)


def committed_under_pressure(conn):
    query(conn, "SELECT * FROM pressure", [
        {"tag": "SELECT 1", "fields": [["k", 20, -1]], "rows": [["1"]]}])


@contextmanager
def running(executable, data, port, **extra_env):
    dsn = client["local_dsn"](HOST, port)
    with subprocess.Popen(command(executable, data, port), env=server_env() | extra_env, stdin=subprocess.DEVNULL) as proc:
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


def next_result(conn, deadline, failure):
    while conn.pgconn.is_busy():
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([conn.pgconn.socket], [], [], remaining)[0]:
            raise AssertionError(failure)
        conn.pgconn.consume_input()
    return conn.pgconn.get_result()


def negotiate(sock):
    sock.sendall(struct.pack("!II", 8, 80877103))  # SSLRequest
    if sock.recv(1) != b"N":
        raise AssertionError("missing startup negotiation")


def cancel_across_stall(proc, waiter, *, holder=None, queued_port=None, early=None, reset=False, lower=False):
    # Freeze the loop in place of a long synchronous SQL statement.
    cancel = waiter.pgconn.cancel_conn()
    poll = psycopg.pq.PollingStatus
    try:
        with ExitStack() as stack:
            if holder is None:
                cancel.start()
                # Prove the reserved startup was accepted before the stall.
                sock = stack.enter_context(socket.socket(fileno=os.dup(cancel.socket)))
                sock.settimeout(3)
                negotiate(sock)
                if lower:
                    # Keep the WAL hole below the soft limit but exclude
                    # the accepted socket. Closing it cannot add capacity.
                    spare = check_wal_slot(proc)
                    _, hard = resource.prlimit(proc.pid, resource.RLIMIT_NOFILE)
                    resource.prlimit(proc.pid, resource.RLIMIT_NOFILE, (spare + 1, hard))
                    check_wal_slot(proc)
            proc.send_signal(signal.SIGSTOP)
            try:
                if not os.WIFSTOPPED(os.waitpid(proc.pid, os.WUNTRACED)[1]):
                    raise AssertionError("server did not pause")
                if queued_port is not None:
                    stack.enter_context(socket.create_connection((HOST, queued_port), timeout=3))
                if holder is not None:
                    cancel.start()
                if early is not None:
                    # Send libpq's unmodified packet on the negotiated socket
                    # that the server accepted before either SQL connection.
                    os.dup2(early.fileno(), cancel.socket)
                if cancel.poll() != poll.WRITING or cancel.poll() != poll.READING:
                    raise AssertionError(("libpq did not send cancellation", cancel.error_message))
                if reset:
                    with socket.socket(fileno=os.dup(holder.pgconn.socket)) as sock:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    holder.close()
                elif early is None:
                    time.sleep(0.35)  # Pass the 250 ms deadline with the complete request queued.
                if holder is not None and not reset:
                    holder.pgconn.send_query(b"COMMIT")
            finally:
                proc.send_signal(signal.SIGCONT)
            cancel_eof(cancel)
    finally:
        cancel.finish()


@contextmanager
def free_descriptors(proc, count):
    # Set the limit just below the next free slot. Include occupied
    # descriptors above the WAL spare so closing the holder frees a slot.
    used = {int(fd) for fd in os.listdir(f"/proc/{proc.pid}/fd")}
    free = [fd for fd in range(max(used) + count + 2) if fd not in used]
    limit = resource.prlimit(proc.pid, resource.RLIMIT_NOFILE)
    try:
        resource.prlimit(proc.pid, resource.RLIMIT_NOFILE, (free[count], limit[1]))
        yield
    finally:
        if proc.poll() is None:
            resource.prlimit(proc.pid, resource.RLIMIT_NOFILE, limit)


def completion(conn, expected, state):
    deadline = time.monotonic() + 10
    results = []
    while (result := next_result(conn, deadline, "missing completion")) is not None:
        results.append(response(result))
    if results != expected or conn.info.transaction_status.name != state:
        raise AssertionError(("completion", expected, state, results, conn.info.transaction_status.name))


def send_cancel(stack, conn):
    cancel = conn.pgconn.cancel_conn()
    stack.callback(cancel.finish)
    cancel.start()
    poll = psycopg.pq.PollingStatus
    status = cancel.poll()
    if status == poll.WRITING:  # TCP connect, skipped on the private Unix socket
        status = cancel.poll()
    if status != poll.READING:
        raise AssertionError(("libpq did not send cancellation", cancel.error_message))
    return cancel


def cancel_eof(cancel):
    if not select.select([cancel.socket], [], [], 3)[0] or cancel.poll() != psycopg.pq.PollingStatus.OK:
        raise AssertionError(("cancellation did not receive EOF", cancel.error_message))


# Enough rows to observe a single INSERT while it runs.
BATCH = 40000


def synchronous_insert(proc, conn, suffix="", *, holder=None):
    # Wait for CPU time in the synchronous batch, not just wall time
    # since the send. A completed batch would not test this ordering.
    sql = "INSERT INTO work VALUES " + ",".join(f"({i})" for i in range(BATCH)) + suffix
    if holder is not None:
        # Force the long INSERT to run in the resumed suffix of one Query.
        query(holder, f"BEGIN; INSERT INTO work VALUES ({BATCH})",
              [{"tag": "BEGIN"}, {"tag": "INSERT 0 1"}], "INTRANS")
        sql = f"BEGIN; INSERT INTO work VALUES ({BATCH}); " + sql + "; COMMIT"
    stat = Path(f"/proc/{proc.pid}/stat")
    start = int(stat.read_text().split()[13])
    conn.pgconn.send_query(sql.encode())
    if holder is not None:
        first = next_result(conn, time.monotonic() + 5, "missing BEGIN before lock wait")
        if first is None or response(first) != {"tag": "BEGIN"} or not conn.pgconn.is_busy():
            raise AssertionError("expected suspended INSERT")
        start = int(stat.read_text().split()[13])
        # The same event loop may resume the waiter before flushing ROLLBACK.
        holder.pgconn.send_query(b"ROLLBACK")
    deadline = time.monotonic() + 5
    while int(stat.read_text().split()[13]) < start + 3:
        if time.monotonic() >= deadline or select.select([conn.pgconn.socket], [], [], 0.002)[0]:
            raise AssertionError("missed synchronous insert")
    # The process may already have passed three ticks on our first read.
    if select.select([conn.pgconn.socket], [], [], 0)[0]:
        raise AssertionError("insert already replied")


def fatal_after_commit(conn, suffix):
    query(conn, "BEGIN; INSERT INTO t VALUES(7)", [{"tag": "BEGIN"}, {"tag": "INSERT 0 1"}], "INTRANS")
    # Read through EOF directly. libpq can discard a result when the backend dies.
    with socket.socket(fileno=os.dup(conn.pgconn.socket)) as sock, sock.makefile("rb") as reader:
        sock.settimeout(5)
        sock.sendall(frames["message"](b"Q", b"COMMIT; " + suffix + b"\0"))
        commit = frames["receive"](reader)
        error = frames["receive"](reader, fatal=True)
        if commit != frames["complete"]("COMMIT") or error != (b"E", [b"C57P01"]) or reader.read(1):
            raise AssertionError(("expected COMMIT, FATAL 57P01 and EOF", commit, error))


def rollback_clock(executable, root):
    data = root / "rollback-clock"
    with running(executable, data, free_port()) as (proc, conn):
        query(conn, "CREATE TABLE t(k bigint PRIMARY KEY)", [{"tag": "CREATE TABLE"}])
        stop(proc, conn, signal.SIGTERM)

    clock = root / "clock.so"
    source = Path(__file__).with_name("postgres") / "rollback_clock.c"
    subprocess.run([os.environ["BLOOD_CC"], "-shared", "-fPIC", source, "-o", clock], check=True)
    wal = data / "db.v2/log2-0/wal.v2"
    with running(executable, data, free_port(), LD_PRELOAD=str(clock), TEST_UTC=str(int(time.time())),
                 TEST_WAL=str(wal), TEST_OFFSET=str(wal.stat().st_size)) as (proc, conn):
        fatal_after_commit(conn, b"SELECT * FROM t")
        stop(proc, conn, signal.SIGKILL)
    with running(executable, data, free_port()) as (_, conn):
        query(conn, "SELECT * FROM t", [{"tag": "SELECT 1", "fields": [["k", 20, -1]], "rows": [["7"]]}])


def commit_clock(executable, root, resumed):
    data = root / f"clock-{resumed}"
    wal = data / "db.v2/log2-0/wal.v2"
    port = free_port()
    with running(executable, data, port) as (proc, conn), ExitStack() as stack:
        query(conn, "CREATE TABLE work(i bigint PRIMARY KEY)", [{"tag": "CREATE TABLE"}])
        holder = None
        tags = [{"tag": f"INSERT 0 {BATCH}"}]
        if resumed:
            holder = stack.enter_context(closing(psycopg.connect(client["local_dsn"](HOST, port), autocommit=True)))
            tags = [{"tag": "INSERT 0 1"}, *tags, {"tag": "COMMIT"}]
        offset = wal.stat().st_size
        synchronous_insert(proc, conn, holder=holder)
        proc.send_signal(signal.SIGSTOP)
        try:
            if not os.WIFSTOPPED(os.waitpid(proc.pid, os.WUNTRACED)[1]) or wal.stat().st_size != offset:
                raise AssertionError("missed pre-commit pause")
            # The server records integer UTC seconds. Even a dispatch just
            # before SIGSTOP must fall strictly outside the allowed range.
            paused = int(time.time())
            time.sleep(1)
            earliest = int(time.time())
            if earliest <= paused:
                raise AssertionError("wall clock did not advance")
        finally:
            proc.send_signal(signal.SIGCONT)
        completion(conn, tags, "IDLE")
        latest = int(time.time())
        if resumed:
            completion(holder, [{"tag": "ROLLBACK"}], "IDLE")
        stop(proc, conn, signal.SIGKILL)

    with running(executable, data, free_port()) as (_, conn):
        count = BATCH + 1 if resumed else BATCH
        query(conn, "SELECT * FROM work ORDER BY i", [
            {"tag": f"SELECT {count}", "fields": [["i", 20, -1]], "rows": [[str(i)] for i in range(count)]}])
        # One journal append has a 60-byte ZWL2 header, two lengths,
        # an empty key and a ZBE1 value (version, UTC seconds, edit kind).
        frame = wal.read_bytes()[offset:]
        if not frame.startswith(b"ZWL2") or struct.unpack_from("<I", frame, 52)[0] != len(frame):
            raise AssertionError("expected exactly one WAL frame")
        magic, stamp, kind = struct.unpack_from("<4s8xQB", frame, 68)
        if (magic, kind) != (b"ZBE1", 1) or not earliest <= stamp <= latest:
            raise AssertionError(("WAL commit time", resumed, magic, kind, stamp, earliest, latest))


def reference_wait(holder, deadline):
    # PostgreSQL buffers the prefix. Observe the wait in this private cluster.
    while not holder.execute("SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                             "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))").fetchone()[0]:
        if time.monotonic() >= deadline:
            raise AssertionError("missing PostgreSQL lock wait")
        time.sleep(0.005)


def cancel_after_sync(holder, waiter, observer, proc=None, *, deferred_reader=None):
    # Query A has no lock wait. PostgreSQL interrupts the sleep. Blood
    # currently finishes synchronous work before processing the cancel.
    # In either case the same session's Query B must be unaffected.
    full = deferred_reader is not None
    query(holder, "BEGIN; UPDATE items SET label='holder' WHERE id=2",
          [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
    with ExitStack() as stack, ExitStack() as limit:
        if proc is None:
            waiter.pgconn.send_query(b"SELECT pg_sleep(10)")
            deadline = time.monotonic() + 5
            while not observer.execute("SELECT EXISTS (SELECT FROM pg_stat_activity "
                                      "WHERE wait_event='PgSleep')").fetchone()[0]:
                if time.monotonic() >= deadline:
                    raise AssertionError("missed PostgreSQL sleep")
                time.sleep(0.005)
            expected = [{"error": "57014"}]
        else:
            query(observer, "CREATE TABLE work(i bigint PRIMARY KEY)", [{"tag": "CREATE TABLE"}])
            if full:
                # A durable commit itself needs a descriptor.
                query(waiter, "BEGIN", [{"tag": "BEGIN"}], "INTRANS")
            limit.enter_context(free_descriptors(proc, 0 if full else 1))
            synchronous_insert(proc, waiter, "; ROLLBACK" if full else "")
            expected = [{"tag": f"INSERT 0 {BATCH}"}]
            if full:
                expected.append({"tag": "ROLLBACK"})
        cancel = send_cancel(stack, waiter)
        if proc is not None and select.select([waiter.pgconn.socket], [], [], 0)[0]:
            raise AssertionError("synchronous INSERT already replied at cancellation send")
        completion(waiter, expected, "IDLE")
        waiter.pgconn.send_query(b"BEGIN; UPDATE items SET label='next' WHERE id=2; COMMIT")
        if full:
            # Force another round trip before sampling the sockets. A
            # stalled event loop must not pass the missing-prefix check.
            query(deferred_reader, client["SELECT"], [client["BASE"]])
            # Queue a second read followed by FIN. This socket was
            # accepted before B's, so B can dispatch first on recovery.
            reader = deferred_reader.pgconn
            reader.send_query(client["SELECT"].encode())
            with socket.socket(fileno=os.dup(reader.socket)) as sock:
                sock.shutdown(socket.SHUT_WR)
            ready = select.select([cancel.socket, waiter.pgconn.socket, reader.socket], [], [], 0.1)[0]
            if cancel.socket in ready:
                raise AssertionError("cancellation did not defer at zero capacity")
            if waiter.pgconn.socket in ready:
                raise AssertionError("next Query started before deferred cancellation")
            if reader.socket in ready:
                raise AssertionError("reader crossed a deferred Query boundary")
            limit.close()
        tags = [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}, {"tag": "COMMIT"}]
        deadline = time.monotonic() + 5
        if proc is None:
            reference_wait(holder, deadline)
        else:
            prefix = next_result(waiter, deadline, "missing next wait")
            if prefix is None or response(prefix) != tags.pop(0) or not waiter.pgconn.is_busy():
                raise AssertionError("missing BEGIN before second Query wait")
        cancel_eof(cancel)
        if full:
            completion(deferred_reader, [client["BASE"]], "IDLE")
        query(holder, "COMMIT", [{"tag": "COMMIT"}])
        completion(waiter, tags, "IDLE")
        query(observer, client["SELECT"], [dict(client["BASE"], rows=[["1", "base"], ["2", "next"]])])
        if full:
            query(observer, "SELECT * FROM work", [{"tag": "SELECT 0", "fields": [["i", 20, -1]], "rows": []}])


def cancel_before_next(proc, holder, waiter, observer, dsn):
    # Both holders stay connected. Keep the second Query waiting until
    # the first is finished and check which transaction actually commits.
    with ExitStack() as stack:
        second = stack.enter_context(closing(psycopg.connect(dsn, autocommit=True)))
        query(observer, "INSERT INTO items VALUES(3,'orig')", [{"tag": "INSERT 0 1"}])
        for conn, key in ((holder, 2), (second, 3)):
            query(conn, f"BEGIN; UPDATE items SET label='holder' WHERE id={key}",
                  [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
        sock = stack.enter_context(socket.socket(fileno=os.dup(waiter.pgconn.socket)))
        sock.settimeout(5)
        reader = stack.enter_context(sock.makefile("rb"))
        batch = ("UPDATE items SET label='early' WHERE id=1; UPDATE items SET label='blocked' WHERE id=2",
                 "BEGIN; UPDATE items SET label='next' WHERE id=3; COMMIT")
        sock.sendall(b"".join(frames["message"](b"Q", frames["string"](sql)) for sql in batch))
        if frames["receive"](reader) != frames["complete"]("UPDATE 1"):
            raise AssertionError("missing private prefix before first wait")
        with free_descriptors(proc, 1):
            cancel = send_cancel(stack, waiter)
            visible = dict(client["BASE"], tag="SELECT 3", rows=[*client["BASE"]["rows"], ["3", "orig"]])
            query(observer, client["SELECT"], [visible])
            query(holder, "COMMIT", [{"tag": "COMMIT"}])
            actual = [frames["receive"](reader) for _ in range(3)]
            if actual != [(b"E", [b"C57014"]), (b"Z", b"I"), frames["complete"]("BEGIN")]:
                raise AssertionError(("wrong cancellation target", actual))
            cancel_eof(cancel)
        query(second, "ROLLBACK", [{"tag": "ROLLBACK"}])
        expected = [frames["complete"]("UPDATE 1"), frames["complete"]("COMMIT"), (b"Z", b"I")]
        actual = [frames["receive"](reader) for _ in expected]
        if actual != expected:
            raise AssertionError(("late cancellation", actual))
        query(observer, client["SELECT"], [dict(visible, rows=[["1", "base"], ["2", "holder"], ["3", "next"]])])


def cancel_at_release(executable, root, case, waiter_first):
    port = free_port()
    dsn = client["local_dsn"](HOST, port)
    with running(executable, root / f"{case}-{waiter_first}", port) as (proc, observer), ExitStack() as stack:
        query(observer, client["SEED"], [{"tag": "CREATE TABLE"}, {"tag": "CREATE INDEX"}, {"tag": "INSERT 0 2"}])
        if case == "ordinary":
            early = stack.enter_context(socket.create_connection((HOST, port), timeout=3))
            negotiate(early)
        reader = None
        if case == "boundary_full":
            reader = stack.enter_context(closing(psycopg.connect(dsn, autocommit=True)))
        waiter, holder = [stack.enter_context(closing(psycopg.connect(dsn, autocommit=True))) for _ in range(2)]
        if not waiter_first:
            waiter, holder = holder, waiter
        if case in ("boundary", "boundary_full"):
            cancel_after_sync(holder, waiter, observer, proc, deferred_reader=reader)
            return
        if case == "held":
            cancel_before_next(proc, holder, waiter, observer, dsn)
            return
        if case not in ("ordinary", "restore", "full"):
            stack.enter_context(free_descriptors(proc, 1 if case in ("reset", "refill") else 2))
        if case == "during":
            query(holder, "CREATE TABLE work(i bigint PRIMARY KEY)", [{"tag": "CREATE TABLE"}])
        query(holder, "BEGIN; UPDATE items SET label='holder' WHERE id=2",
              [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
        if case == "during":
            waiter.pgconn.send_query(b"BEGIN; UPDATE items SET label='blocked' WHERE id=2; COMMIT")
            prefix = "BEGIN"
        else:
            waiter.pgconn.send_query(b"UPDATE items SET label='early' WHERE id=1; UPDATE items SET label='blocked' WHERE id=2")
            prefix = "UPDATE 1"
        first = next_result(waiter, time.monotonic() + 5, "missing prefix")
        if first is None or response(first) != {"tag": prefix} or not waiter.pgconn.is_busy():
            raise AssertionError("expected lock wait before release")
        tags = [{"tag": "COMMIT"}]
        if case == "during":
            synchronous_insert(proc, holder, "; COMMIT")
            waiter.cancel_safe(timeout=5)
            tags.insert(0, {"tag": f"INSERT 0 {BATCH}"})
        elif case in ("restore", "full"):
            # With one free descriptor the standby may already have
            # served the cancel. At zero the listener must actually defer.
            with free_descriptors(proc, 1 if case == "restore" else 0):
                cancel = send_cancel(stack, waiter)
                query(observer, client["SELECT"], [client["BASE"]])
                if case == "restore":
                    check_wal_slot(proc)
                    query(observer, "BEGIN; CREATE TABLE probe(i bigint); COMMIT",
                          [{"tag": "BEGIN"}, {"tag": "CREATE TABLE"}, {"tag": "COMMIT"}])
                elif select.select([cancel.socket], [], [], 0)[0]:
                    raise AssertionError("listener did not defer at zero capacity")
            holder.pgconn.send_query(b"COMMIT")
            cancel_eof(cancel)
        elif case == "refill":
            cancel_across_stall(proc, waiter, lower=True)
            completion(waiter, [{"error": "57014"}], "IDLE")
            check_wal_slot(proc, replenishing=True)
            query(holder, "COMMIT", tags)
            return
        elif case == "reset":
            cancel_across_stall(proc, waiter, holder=holder, reset=True)
        elif case == "queued":
            idle = stack.enter_context(socket.create_connection((HOST, port), timeout=3))
            negotiate(idle)
            cancel_across_stall(proc, waiter, holder=holder, queued_port=port)
        else:
            cancel_across_stall(proc, waiter, holder=holder, early=early)
        if case != "reset":
            completion(holder, tags, "IDLE")
        completion(waiter, [{"error": "57014"}], "INERROR" if case == "during" else "IDLE")
        if case == "during":
            query(waiter, "ROLLBACK", [{"tag": "ROLLBACK"}])
        expected = client["BASE"] if case == "reset" else dict(client["BASE"], rows=[["1", "base"], ["2", "holder"]])
        query(observer, client["SELECT"], [expected])
        query(waiter, "BEGIN; UPDATE items SET label='next' WHERE id=2; COMMIT",
              [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}, {"tag": "COMMIT"}])
        query(observer, client["SELECT"], [dict(client["BASE"], rows=[["1", "base"], ["2", "next"]])])


def cancel_waiter(holder, waiter, *, reference=False, stall=None):
    busy = dict(ITEMS, rows=[ITEMS["rows"][0], ["2", "busy"]])
    for explicit in (True, False):
        query(holder, "BEGIN; UPDATE items SET label='busy' WHERE id=2",
              [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
        if explicit:
            query(waiter, "BEGIN", [{"tag": "BEGIN"}], "INTRANS")
        waiter.pgconn.send_query(b"UPDATE items SET label='early' WHERE id=1; "
                                 b"UPDATE items SET label='blocked' WHERE id=2; DELETE FROM items")
        deadline = time.monotonic() + 5
        results = []
        if reference:
            reference_wait(holder, deadline)
        else:
            # Blood flushes the completed prefix on suspension.
            prefix = next_result(waiter, deadline, "missing prefix before cancellation")
            if prefix is not None:
                results.append(response(prefix))
            if results != [{"tag": "UPDATE 1"}] or not waiter.pgconn.is_busy():
                raise AssertionError(("expected suspended UPDATE", results))
        if stall is not None and explicit:
            cancel_across_stall(stall, waiter)
        else:
            waiter.cancel_safe(timeout=3)
        deadline = time.monotonic() + 5
        while (result := next_result(waiter, deadline, "waiter did not cancel")) is not None:
            results.append(response(result))
        state = waiter.info.transaction_status.name
        if results != [{"tag": "UPDATE 1"}, {"error": "57014"}] or state != ("INERROR" if explicit else "IDLE"):
            raise AssertionError(("cancelled Query", explicit, results, state))
        if explicit:
            query(waiter, client["SELECT"], [{"error": "25P02"}], "INERROR")
            query(waiter, "ROLLBACK", [{"tag": "ROLLBACK"}])
        query(waiter, client["SELECT"], [ITEMS])
        query(holder, client["SELECT"], [busy], "INTRANS")
        query(holder, "COMMIT", [{"tag": "COMMIT"}])
        query(waiter, client["SELECT"], [busy])
        query(waiter, "UPDATE items SET label='keep' WHERE id=2", [{"tag": "UPDATE 1"}])
        query(holder, client["SELECT"], [ITEMS])


def setting_wait(holder, waiter, *, reference=False):
    # A final read can release its pinned view without publishing a write.
    original = waiter.info.parameter_status("application_name")
    query(waiter, "SET application_name = 'reading'; " + client["SELECT"], [{"tag": "SET"}, ITEMS])
    if waiter.info.parameter_status("application_name") != "reading":
        raise AssertionError("lost SET before read-only batch completion")
    query(waiter, "SET application_name = DEFAULT", [{"tag": "SET"}])
    if waiter.info.parameter_status("application_name") != original:
        raise AssertionError("failed to reset after read-only batch")

    # Use the same connection for the two waits. The successful commit
    # establishes the value that cancellation of the next Query restores.
    done, receive = frames["complete"], frames["receive"]
    status = startup["status"]
    idle = (b"Z", b"I")
    with socket.socket(fileno=os.dup(waiter.pgconn.socket)) as sock, sock.makefile("rb") as reader:
        sock.settimeout(5)

        def send(sql):
            sock.sendall(frames["message"](b"Q", frames["string"](sql)))

        def expect(*expected):
            for frame in expected:
                actual = receive(reader)
                if frame != actual:
                    raise AssertionError(("SET during wait", frame, actual))

        for cancel, nested in ((False, False), (True, False), (False, True)):
            query(holder, "BEGIN; UPDATE items SET label='busy' WHERE id=2",
                  [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
            if cancel:
                send("BEGIN; SET application_name = 'visible'")
                expect(done("BEGIN"), done("SET"), status("visible"), (b"Z", b"T"))
            sql = "UPDATE items SET label='keep' WHERE id=2; COMMIT"
            if cancel:
                send("SET application_name = 'pending'; " + sql)
                prefix = [done("SET")]
            else:
                name = "resumed" if nested else "saved"
                send(f"BEGIN; SET application_name = '{name}'; " + ("BEGIN; " if nested else "") + sql)
                prefix = [done("BEGIN"), done("SET")]
                if nested:
                    prefix.extend([startup["NESTED"], done("BEGIN")])
            if reference:
                reference_wait(holder, time.monotonic() + 5)
            else:
                expect(*prefix)
                prefix = []
            if cancel:
                waiter.cancel_safe(timeout=3)
                expect(*prefix, (b"E", [b"C57014"]), status("saved"), (b"Z", b"E"))
                send("ROLLBACK")
                expect(done("ROLLBACK"), idle)
            query(holder, "ROLLBACK", [{"tag": "ROLLBACK"}])
            if not cancel:
                expect(*prefix, done("UPDATE 1"), done("COMMIT"), status(name), idle)
        send("SET application_name = DEFAULT")
        expect(done("SET"), status(original), idle)


def cancel_reference():
    if psycopg.pq.version() != 180007:
        raise RuntimeError("expected libpq 18.7")
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, client["compat"]["endpoint"](Path(tmp) / "pg") as dsn:
        with (closing(psycopg.connect(dsn, autocommit=True, max_protocol_version="3.0")) as holder,
              closing(psycopg.connect(dsn, autocommit=True, max_protocol_version="3.0")) as waiter,
              closing(psycopg.connect(dsn, autocommit=True, max_protocol_version="3.0")) as observer):
            query(holder, client["SEED"] + " UPDATE items SET label='固' WHERE id=1",
                  [{"tag": "CREATE TABLE"}, {"tag": "CREATE INDEX"}, {"tag": "INSERT 0 2"}, {"tag": "UPDATE 1"}])
            disconnect_cases(dsn, observer)
            setting_wait(holder, waiter, reference=True)
            cancel_waiter(holder, waiter, reference=True)
            query(holder, "UPDATE items SET label='base' WHERE id=1", [{"tag": "UPDATE 1"}])
            cancel_after_sync(holder, waiter, observer)
            # PostgreSQL supplies the fatal frame order, independent of the local clock policy.
            query(observer, "CREATE TEMP TABLE t(k bigint PRIMARY KEY)", [{"tag": "CREATE TABLE"}])
            fatal_after_commit(observer, b"DO $$ BEGIN PERFORM pg_terminate_backend(pg_backend_pid()); END $$")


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
        result = next_result(observer, deadline, "reset waiter kept its previous lock")
        if (None if result is None else result.command_status) != tag:
            raise AssertionError(("after reset", tag, result))
    query(observer, "ROLLBACK", [{"tag": "ROLLBACK"}])
    query(holder, "ROLLBACK", [{"tag": "ROLLBACK"}])
    readback(observer, ITEMS)


def reject_startup(peer):
    with peer.makefile("rb") as reader:
        packet = struct.pack("!I", 196608) + b"user\0postgres\0database\0main\0\0"
        # Split the length word across a read without any queued successor.
        peer.sendall(b"\0")
        if select.select([peer], [], [], 0.05)[0]:
            raise AssertionError("incomplete startup received a response")
        peer.sendall(struct.pack("!I", len(packet) + 4)[1:] + packet)
        result = frames["receive"](reader)
        if result != (b"E", [b"C53300"]) or reader.read(1):
            raise AssertionError(("normal startup consumed cancellation reserve", result))


def cancel_under_pressure(proc, port, holder, waiter):
    with free_descriptors(proc, 2):
        with socket.create_connection((HOST, port), timeout=4) as peer:
            reject_startup(peer)
        # A connection still waiting for its startup packet must release
        # this slot in bounded time, even if no other client disconnects.
        with socket.create_connection((HOST, port), timeout=4) as idle:
            idle.sendall(b"\0")
            cancel_waiter(holder, waiter)
            if idle.recv(1):
                raise AssertionError("partial startup was admitted")
        cancel_waiter(holder, waiter, stall=proc)
        # Thirteen serial 250 ms timeouts would exceed cancel_safe's 3 s.
        with ExitStack() as stack:
            queued = [stack.enter_context(socket.create_connection((HOST, port), timeout=4))
                      for _ in range(13)]
            cancel_waiter(holder, waiter)
            if any(peer.recv(1) for peer in queued):
                raise AssertionError("idle startup was admitted")
        # A delayed cancellation must not target a later wait.
        query(holder, "BEGIN; UPDATE items SET label='later' WHERE id=2",
              [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
        waiter.pgconn.send_query(b"BEGIN; UPDATE items SET label='next' WHERE id=2; ROLLBACK")
        deadline = time.monotonic() + 5
        if response(next_result(waiter, deadline, "missing next wait")) != {"tag": "BEGIN"}:
            raise AssertionError("expected a new wait")
        query(holder, "ROLLBACK", [{"tag": "ROLLBACK"}])
        answers = []
        while (result := next_result(waiter, deadline, "later wait stalled")) is not None:
            answers.append(response(result))
        if answers != [{"tag": "UPDATE 1"}, {"tag": "ROLLBACK"}]:
            raise AssertionError(("late cancel", answers))
        readback(waiter, ITEMS)


def sessions(proc, port):
    frames["check_negotiation"](HOST, port, "3.0")
    dsn = client["local_dsn"](HOST, port)
    # Validate admission with the same authenticated role and another database.
    for name in ("missing", "trial"):
        other = psycopg.pq.PGconn.connect(client["local_dsn"](HOST, port, dbname=name).encode())
        try:
            if other.status != psycopg.pq.ConnStatus.BAD or name.encode() not in other.error_message:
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
        setting_wait(first, second)
        cancel_waiter(first, second)
        cancel_under_pressure(proc, port, first, second)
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
        identity = (data / "identity.v2").read_bytes()
        if len(identity) != 25 or identity[:5] != b"ZID2\x00" or identity[5:21] == bytes(16):
            raise AssertionError("missing standalone database identity")
        startup["jdbc_startup"](port, root / "pgpass", local=True)
        print("M6 local: pgJDBC startup and standalone application_name changes matched.")
        reserve_for_commit(proc, conn, port)
        conn.close()
        # Includes disconnect in an open transaction, reconnect and key reuse.
        sessions(proc, port)
        other = free_port()
        if other == port:
            raise AssertionError("writer lost its listening port")
        refused(executable, data, other, "second writer")
        with closing(psycopg.connect(client["local_dsn"](HOST, port), autocommit=True)) as live:
            readback(live, ITEMS)
            limited_descriptors(proc, live, port)
            disconnect_cases(client["local_dsn"](HOST, port), live, proc, port)
            pending(live, client["PRIVATE"])
            stop(proc, live, signal.SIGTERM)

    # Reuse the contender's port after release. A previous clean shutdown
    # alone cannot account for the newly acknowledged row after SIGKILL.
    with running(executable, data, other) as (proc, conn):
        if (data / "identity.v2").read_bytes() != identity:
            raise AssertionError("local identity changed on restart")
        committed_under_pressure(conn)
        readback(conn, ITEMS)
        query(conn, "INSERT INTO items VALUES(4,'durable')", [{"tag": "INSERT 0 1"}])
        pending(conn, dict(ITEMS, tag="SELECT 4", rows=[*client["PRIVATE"]["rows"], ["4", "durable"]]))
        stop(proc, conn, signal.SIGKILL)

    with running(executable, data, other) as (proc, conn):
        if (data / "identity.v2").read_bytes() != identity:
            raise AssertionError("local identity changed on restart")
        readback(conn, AFTER_CRASH)
        stop(proc, conn, signal.SIGTERM)
    damaged_store(executable, data)


if __name__ == "__main__":
    executable, = sys.argv[1:]
    for name in list(os.environ):
        if name.startswith("PG"):
            del os.environ[name]
    cancel_reference()
    with tempfile.TemporaryDirectory() as root:
        configure(Path(root))
        rollback_clock(executable, Path(root))
        for resumed in (False, True):
            commit_clock(executable, Path(root), resumed)
        lifecycle(executable, Path(root))
        for order in (True, False):
            cancel_at_release(executable, Path(root), "refill", order)
            with running(executable, Path(root) / f"refill-{order}", free_port()) as (_, conn):
                query(conn, client["SELECT"], [dict(client["BASE"], rows=[["1", "base"], ["2", "holder"]])])
        for case in ("during", "queued", "ordinary", "reset", "restore", "full", "held", "boundary", "boundary_full"):
            for waiter_first in (True, False):
                cancel_at_release(executable, Path(root), case, waiter_first)
    print("M6 Query boundary: PostgreSQL 18.7 and both local connection orders checked.")
    print("M6 commit clock: direct and resumed INSERT times checked after restart.")
    print("M6 WAL reserve: commit after lower descriptor limit during cancellation recovered in both orders.")
    print("M6 deferred cancellation: zero free descriptors, independent read and next commit in both orders.")
    print("M6 admission: ordinary logins after recovery and rollback on truncated Query at FIN checked.")
    print("M6 local process: startup, exclusion, cancel, descriptor recovery, disconnect, SIGTERM, SIGKILL and damaged store checked.")
