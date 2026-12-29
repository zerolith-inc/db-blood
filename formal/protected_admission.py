"""Observe foreground grants by durable write order on the local SQL server."""
from contextlib import ExitStack, closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import runpy
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time

import psycopg

workspace = runpy.run_path(str(Path(__file__).with_name("local_workspace.py")))
local, cli, check = (workspace[key] for key in ("local", "cli", "check"))
frames = local["frames"]


@contextmanager
def stopped(proc):
    proc.send_signal(signal.SIGSTOP)
    try:
        check(os.WIFSTOPPED(os.waitpid(proc.pid, os.WUNTRACED)[1]), True)
        yield
    finally:
        proc.send_signal(signal.SIGCONT)


@contextmanager
def stepping(proc):
    # Pause after every socket write so verifier scheduling cannot
    # change how much of the protected burst runs before an observation.
    gate = Path(os.environ["ZEROLITH_STATE_DIR"]) / "step"

    def until(*sockets):
        for _ in range(100):
            if ready := select.select(sockets, [], [], 0)[0]:
                return ready
            proc.send_signal(signal.SIGCONT)
            check(os.WIFSTOPPED(os.waitpid(proc.pid, os.WUNTRACED)[1]), True)
        raise AssertionError("no response in 100 sends")

    with stopped(proc):
        gate.touch()
        try:
            yield until
        finally:
            gate.unlink()


@contextmanager
def during_burst(proc, cut, count):
    database = workspace["api"]("GET", "/v1/context", 200)["database"]
    with closing(http.client.HTTPConnection("localhost", timeout=5)) as conn:
        with stepping(proc) as until:
            yield until
            # Queue the CLI's GET before resuming. The operator serves it
            # alongside the next grant, regardless of verifier scheduling.
            conn.sock = socket.socket(socket.AF_UNIX)
            conn.sock.settimeout(5)
            conn.sock.connect(os.environ["ZEROLITH_ADMIN_SOCKET"])
            conn.request("GET", f"/v1/databases/{database}/history")
        with conn.getresponse() as response:
            check(response.status, 200)
            delta = json.load(response)["cut"] - cut
            if not 0 < delta < count:
                raise AssertionError(("expected a cut during the burst", delta, count))


def raw_socket(stack, conn):
    sock = stack.enter_context(socket.socket(fileno=os.dup(conn.pgconn.socket)))
    sock.settimeout(5)
    return sock, stack.enter_context(sock.makefile("rb"))


def burst(stack, conn, start, count):
    # Each complete Simple Query commits separately. All frames fit in one
    # socket read. Do not infer execution order from TCP response timing.
    sock, reader = raw_socket(stack, conn)
    sock.sendall(b"".join(frames["message"](b"Q", frames["string"](
        f"INSERT INTO items VALUES ({i},'ok')")) for i in range(start, start + count)))

    def drain():
        for _ in range(count):
            check(frames["receive"](reader), frames["complete"]("INSERT 0 1"))
            check(frames["receive"](reader), (b"Z", b"I"))

    return drain


def writes(after):
    rows = cli("history", "--from-version", str(after + 1))["activity"]
    return [row["branch_id"] for row in rows if row["operation"] == "write"]


def alternating(observed, a, b):
    if observed not in ([a, b] * 4, [b, a] * 4):
        raise AssertionError(("protected branch turns", a, b, observed))


def cancel_queued(proc, main, work):
    # Queue both sockets in one poll batch. The first protected response
    # witnesses a grant after intake, while the work Query still has none.
    with ExitStack() as stack:
        sock, reader = raw_socket(stack, work)
        for explicit in (False, True):
            if explicit:
                local["query"](work, "BEGIN; UPDATE items SET label='private' WHERE id=1",
                               [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
            queries = ("INSERT INTO items VALUES (4,'cancelled')",
                       "COMMIT" if explicit else "INSERT INTO items VALUES (5,'next')")
            cut = cli("history")["cut"]
            with during_burst(proc, cut, 60) as until:
                sock.sendall(b"".join(frames["message"](b"Q", frames["string"](sql)) for sql in queries))
                drain = burst(stack, main, 200 if explicit else 100, 60)
                check(until(main.pgconn.socket), [main.pgconn.socket])
                check(select.select([sock], [], [], 0)[0], [])
                cancel = local["send_cancel"](stack, work)
                until(sock)
                local["cancel_eof"](cancel)
                check(frames["receive"](reader), (b"E", [b"C57014"]))
                check(frames["receive"](reader), (b"Z", b"E" if explicit else b"I"))
            check(frames["receive"](reader), frames["complete"]("ROLLBACK" if explicit else "INSERT 0 1"))
            check(frames["receive"](reader), (b"Z", b"I"))
            drain()
            check(work.execute("SELECT * FROM items ORDER BY id").fetchall(),
                  [(1, "base"), (2, "keep"), (5, "next")])


def cancel_extended(proc, main, work):
    # Flush cannot exempt the next Parse from the foreground queue.
    # Its cancellation must discard Bind and Execute through Sync.
    wire = frames["wire"]
    with ExitStack() as stack:
        sock, reader = raw_socket(stack, work)
        with during_burst(proc, cli("history")["cut"], 60) as until:
            sock.sendall(wire["message"](b"H") + wire["parse"]("", "DELETE FROM items")
                         + wire["bind"]("", "") + wire["execute"]("") + wire["message"](b"S"))
            drain = burst(stack, main, 300, 60)
            check(until(main.pgconn.socket, sock), [main.pgconn.socket])
            cancel = local["send_cancel"](stack, work)
            until(sock)
            local["cancel_eof"](cancel)
            check(frames["receive"](reader), (b"E", [b"C57014"]))
        check(frames["receive"](reader), (b"Z", b"I"))
        drain()
        check(work.execute("SELECT * FROM items ORDER BY id").fetchall(), [(1, "base"), (2, "keep")])


def cancel_replacement(proc, main, work):
    # PostgreSQL 18.7: block SELECT behind ACCESS EXCLUSIVE, cancel at
    # its ungranted relation lock, then try the old DELETE after recovery.
    wire = frames["wire"]
    sync, idle = wire["message"](b"S"), (b"Z", b"I")
    bind = wire["bind"]("", "")
    select_sql = "SELECT * FROM items"
    cases = [
        (bind + sync, False),
        (wire["describe"](b"S", "") + sync, False),
        (wire["execute"]("") + sync, False),
        (wire["message"](b"P", b"\0bad") + sync, False),
        (wire["message"](b"Q", b"bad"), False),
        (wire["parse"]("", select_sql) + sync, True),
        (wire["message"](b"Q", frames["string"](select_sql)), True),
    ]
    for i, (request, replaces) in enumerate(cases):
        with ExitStack() as stack:
            sock, reader = raw_socket(stack, work)

            def pair():
                return frames["receive"](reader), frames["receive"](reader)

            sock.sendall(wire["parse"]("", "DELETE FROM items") + sync)
            check(pair(), (wire["PARSED"], idle))
            with during_burst(proc, cli("history")["cut"], 12) as until:
                sock.sendall(request)
                drain = burst(stack, main, 600 + i * 12, 12)
                check(until(main.pgconn.socket, sock), [main.pgconn.socket])
                cancel = local["send_cancel"](stack, work)
                until(sock)
                local["cancel_eof"](cancel)
                check(frames["receive"](reader), (b"E", [b"C57014"]))
            check(frames["receive"](reader), idle)
            drain()
            if replaces:
                sock.sendall(bind + wire["execute"]("") + sync)
                check(pair(), ((b"E", [b"C26000"]), idle))
            else:
                sock.sendall(bind + sync)
                check(pair(), (wire["BOUND"], idle))
            check(work.execute("SELECT * FROM items ORDER BY id", prepare=False).fetchall(), [(1, "base"), (2, "keep")])


def history_turns(proc, connect, rival, live, a):
    cut = workspace["catalog"]()["main"]["head"]
    history = f"history:0:{cut}"
    cli("branch", "create", history, "--from", "main")
    pin = cli("snapshot", "create", "saved", "--from", "main")["id"]
    reader = connect(f"history:{a}:{a}")

    def contest(view, view_first, previous=rival):
        # A live and historical connection to A share one turn. B must
        # yield to protected A after winning, and win after live A.
        query = workspace["client"]["SELECT"]
        local["query"](previous, query, [workspace["client"]["BASE"]])
        with stepping(proc) as until:
            for conn in (view, rival):
                conn.pgconn.send_query(query.encode())
            check(until(view.pgconn.socket, rival.pgconn.socket),
                  [(view if view_first else rival).pgconn.socket])
        for conn in (view, rival):
            local["completion"](conn, [workspace["client"]["BASE"]], "IDLE")

    contest(connect("name:" + history), False)
    contest(connect(f"snapshot:{pin}:{cut}"), False)
    contest(connect(history), True)
    contest(reader, True)
    contest(reader, False, previous=live)
    cli("branch", "unprotect", "A")
    contest(reader, False)
    cli("branch", "protect", "A")
    contest(reader, True)


def expired_waiter(proc, stack, connect, main):
    cli("branch", "create", "locked", "--from", "main")
    holder, waiter = connect("locked"), connect("locked")
    spare_id = cli("branch", "create", "spare", "--from", "main")["id"]
    spare = connect("spare")
    local["query"](holder, "BEGIN; UPDATE items SET label='held' WHERE id=2",
                   [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
    ttl = cli("branch", "ttl", "locked", "--seconds", "2")
    # Two spare grants and possibly one retirement also advance the cut.
    with during_burst(proc, ttl["version"] + 2, 12) as until:
        waiter.pgconn.send_query(b"UPDATE items SET label='private' WHERE id=1; DELETE FROM items")
        until(waiter.pgconn.socket)
        prefix = local["next_result"](waiter, time.monotonic() + 5, "missing suspended prefix")
        check((prefix.command_status, waiter.pgconn.is_busy()), (b"UPDATE 1", True))
        # The older waiter retries before spare wins. Keep one more
        # spare Query ready so there is no idle poll before main arrives.
        drain_spare = burst(stack, spare, 50, 2)
        until(spare.pgconn.socket)
        drain = burst(stack, main, 60, 12)
        until(main.pgconn.socket)
        check(time.time() < ttl["expires_at"], True)
        time.sleep(ttl["expires_at"] - time.time() + .05)
        until(waiter.pgconn.socket)
        workspace["revoked"](local["next_result"](waiter, time.monotonic() + 5, "blocked expiry"))
    drain_spare()
    drain()
    check(writes(ttl["version"]), [spare_id] * 2 + [0] * 12)


def sync_while_locked(proc, main, holder, waiter):
    # Give main the last grant. Sync in the explicit transaction keeps
    # the lock, so even repeated wakeups cannot give the waiter a turn.
    check(main.execute("SELECT * FROM items ORDER BY id").fetchone(), (1, "base"))
    with ExitStack() as stack:
        sock, reader = raw_socket(stack, holder)
        remaining = 8
        with stepping(proc) as until:
            sock.sendall(frames["message"](b"S") * remaining)
            finish = burst(stack, main, 80, 1)
            while main.pgconn.socket not in until(main.pgconn.socket, sock):
                check(frames["receive"](reader), (b"Z", b"T"))
                remaining -= 1
                if not remaining:
                    raise AssertionError("explicit Sync pipeline drained before main")
        finish()
        for _ in range(remaining):
            check(frames["receive"](reader), (b"Z", b"T"))
        check(select.select([waiter.pgconn.socket], [], [], 0)[0], [])


def sync_release(proc, stack, connect, main, spare, a, x, *, cancel=False, full=False):
    holder, waiter = connect("A"), connect("A")
    wire = frames["wire"]
    sock, reader = raw_socket(stack, holder)
    sock.sendall(wire["parse"]("", "UPDATE items SET label='held' WHERE id=2")
                 + wire["bind"]("", "") + wire["execute"]("") + wire["message"](b"H"))
    for frame in (wire["PARSED"], wire["BOUND"], frames["complete"]("UPDATE 1")):
        check(frames["receive"](reader), frame)

    cut = cli("history")["cut"]
    with stepping(proc) as until:
        waiter.pgconn.send_query(b"UPDATE items SET label='prefix' WHERE id=1; "
                                 b"UPDATE items SET label='resumed' WHERE id=2")
        until(waiter.pgconn.socket)
        prefix = local["next_result"](waiter, time.monotonic() + 5, "missing suspended prefix")
        check((prefix.command_status, waiter.pgconn.is_busy()), (b"UPDATE 1", True))
        # Spare work proves the protected retry has blocked. For the
        # rotation check, leave another grant ready to prevent an idle poll.
        drain_spare = burst(stack, spare, (398 if full else 399) if cancel else 400, 1 if cancel else 2)
        until(spare.pgconn.socket)
        sock.sendall(wire["message"](b"S"))
        if cancel:
            gate = Path(os.environ["ZEROLITH_STATE_DIR"]) / "commit"
            if full:
                # Blood 0.0.25 uses backlog 128. Fill the Linux queue
                # before Sync, including the last accepted connection.
                for _ in range(129):
                    stack.enter_context(socket.create_connection(("127.0.0.1", int(main.info.port)), timeout=5))
            gate.touch()
            try:
                proc.send_signal(signal.SIGCONT)
                check(os.WIFSTOPPED(os.waitpid(proc.pid, os.WUNTRACED)[1]), True)
                check(gate.exists(), False)
                request = local["send_cancel"](stack, waiter)
            finally:
                gate.unlink(missing_ok=True)
        else:
            drain = burst(stack, main, 400, 12)
    check(frames["receive"](reader), (b"Z", b"I"))
    if cancel:
        local["cancel_eof"](request)
        local["completion"](waiter, [{"error": "57014"}], "IDLE")
        drain_spare()
        check(waiter.execute("SELECT * FROM items ORDER BY id").fetchall()[:2],
              [(1, "base"), (2, "held")])
        check(writes(cut), [x, a])
        return
    local["completion"](waiter, [{"tag": "UPDATE 1"}], "IDLE")
    drain_spare()
    drain()
    check(waiter.execute("SELECT * FROM items ORDER BY id").fetchall()[:2],
          [(1, "prefix"), (2, "resumed")])
    check(writes(cut), [x, x, a, 0, a] + [0] * 11)


def moved_index(proc, stack, connect, main, spare, a, x, *, cancel=False):
    # Open the reader before DROP for retry order, but enqueue DROP
    # first at the lock. Both prefixes must arrive while the mover holds t.
    mover, locker, reader, drop = [connect("B" if cancel else "A") for _ in range(4)]
    mover.execute("CREATE TABLE t(v text); CREATE TABLE u(k bigint); CREATE INDEX ix ON t(v)")
    mover.execute("BEGIN; DROP INDEX ix; CREATE INDEX ix ON u(k)")
    locker.execute("BEGIN; SELECT * FROM u")
    cut = cli("history")["cut"]
    with stepping(proc) as until:
        for conn, sql in [(drop, b"DROP INDEX ix"),
                          (reader, b"SELECT * FROM t; INSERT INTO items VALUES (700,'read')")]:
            conn.pgconn.send_query(b"SELECT * FROM items WHERE id=1; " + sql)
            until(conn.pgconn.socket)
            prefix = local["next_result"](conn, time.monotonic() + 5, "missing suspended prefix")
            check((prefix.command_status, conn.pgconn.is_busy()), (b"SELECT 1", True))
        drain_spare = burst(stack, spare, 720, 1) if cancel else burst(stack, spare, 700, 2)
        until(spare.pgconn.socket)
        mover.pgconn.send_query(b"COMMIT")
        if cancel:
            until(mover.pgconn.socket)
            # Pause inside the retry that releases t and queues on u.
            gate = Path(os.environ["ZEROLITH_STATE_DIR"]) / "retry"
            gate.touch()
            try:
                proc.send_signal(signal.SIGCONT)
                check(os.WIFSTOPPED(os.waitpid(proc.pid, os.WUNTRACED)[1]), True)
                check(gate.exists(), False)
                request = local["send_cancel"](stack, reader)
            finally:
                gate.unlink(missing_ok=True)
        else:
            drain = burst(stack, main, 700, 12)
    local["completion"](mover, [{"tag": "COMMIT"}], "IDLE")
    drain_spare()
    if cancel:
        local["cancel_eof"](request)
        local["completion"](reader, [{"error": "57014"}], "IDLE")
        check(reader.execute("SELECT * FROM items WHERE id=700").fetchall(), [])
        check(select.select([drop.pgconn.socket], [], [], 0)[0], [])
        locker.execute("COMMIT")
        local["completion"](drop, [{"tag": "DROP INDEX"}], "IDLE")
        check(writes(cut), [x, a, a])
        return
    drain()
    check(select.select([drop.pgconn.socket], [], [], 0)[0], [])
    local["completion"](reader, [{"tag": "SELECT 0", "fields": [["v", 25, -1]], "rows": []},
                                 {"tag": "INSERT 0 1"}], "IDLE")
    locker.execute("COMMIT")
    local["completion"](drop, [{"tag": "DROP INDEX"}], "IDLE")
    check(writes(cut), [x, x, 0, a, 0, a] + [0] * 10 + [a])


def expired_query(proc, stack, connect, main):
    cli("branch", "create", "pending", "--from", "main")
    work, idle = connect("pending"), connect("pending")
    ttl = cli("branch", "ttl", "pending", "--seconds", "2")
    with during_burst(proc, ttl["version"], 12) as until:
        work.pgconn.send_query(b"DELETE FROM items")
        drain = burst(stack, main, 500, 12)
        check(until(main.pgconn.socket, work.pgconn.socket), [main.pgconn.socket])
        check(time.time() < ttl["expires_at"], True)
        time.sleep(ttl["expires_at"] - time.time() + .05)
        until(work.pgconn.socket)
        workspace["revoked"](local["next_result"](work, time.monotonic() + 5, "queued expiry"))
    drain()
    check(writes(ttl["version"]), [0] * 12)

    # Empty Queries remain legal on the expired connection. They must
    # not monopolize dispatch while the protected branch is ready.
    sock, reader = raw_socket(stack, idle)

    def empty_reply():
        check(frames["receive"](reader), (b"I", b""))
        check(frames["receive"](reader), (b"Z", b"I"))

    remaining = 8
    with stepping(proc) as until:
        sock.sendall(frames["message"](b"Q", frames["string"]("")) * remaining)
        finish = burst(stack, main, 512, 1)
        while main.pgconn.socket not in until(main.pgconn.socket, sock):
            empty_reply()
            remaining -= 1
            if not remaining:
                raise AssertionError("expired connection drained before main")
    finish()
    for _ in range(remaining):
        empty_reply()
    check(writes(ttl["version"]), [0] * 13)


def exercise(root):
    local["configure"](root)
    data, state = root / "db", root / "state"
    for directory in (data, state):
        directory.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))
    port = local["free_port"]()
    library = root / "admission_send.so"
    source = Path(__file__).with_name("admission_send.c")
    subprocess.run([os.environ["BLOOD_CC"], "-shared", "-fPIC", source, "-o", library], check=True)
    env = dict(LD_PRELOAD=str(library), TEST_STEP=str(state / "step"), TEST_COMMIT=str(state / "commit"),
               TEST_RETRY=str(state / "retry"))
    with local["running"](sys.argv[1], data, port, **env) as (proc, main), ExitStack() as stack:
        def connect(name):
            return stack.enter_context(closing(psycopg.connect(workspace["dsn"](port, name), autocommit=True)))

        workspace["sql"](port, "main", workspace["diffs"]["CASES"]["demo"][0], "CREATE TABLE\nCREATE INDEX\nINSERT 0 2\n")
        template = ("--from-template", "main", "--at", str(workspace["catalog"]()["main"]["head"]))
        a, b = [cli("branch", "create", name, *template)["id"] for name in ("A", "B")]
        x, y = [cli("branch", "create", name + "/job", "--from", name)["id"] for name in ("A", "B")]
        one = connect("B")
        many = [connect(name) for name in ("A", f"branch:{a}", "name:A", "A")]
        left, right = connect("A/job"), connect("B/job")

        cli("branch", "create", "queued", "--from", "main")

        history_turns(proc, connect, one, many[0], a)
        expired_waiter(proc, stack, connect, main)

        # A locked protected Query cannot consume every grant. The first
        # work write must finish while the holder is still in its transaction.
        holder, waiter = connect("A"), connect("A")
        local["query"](holder, "BEGIN; UPDATE items SET label='held' WHERE id=2",
                       [{"tag": "BEGIN"}, {"tag": "UPDATE 1"}], "INTRANS")
        waiter.pgconn.send_query(b"UPDATE items SET label='private' WHERE id=1; DELETE FROM items")
        prefix = local["next_result"](waiter, time.monotonic() + 5, "missing suspended prefix")
        check((prefix.command_status, waiter.pgconn.is_busy()), (b"UPDATE 1", True))
        local["query"](left, "INSERT INTO items VALUES (3,'spare')", [{"tag": "INSERT 0 1"}])
        sync_while_locked(proc, main, holder, waiter)
        # A still has four runnable sessions. Its blocked fifth session
        # cannot count as a grant and give B consecutive turns.
        cut = cli("history")["cut"]
        with stopped(proc):
            drains = [burst(stack, one, 4, 4)]
            drains.extend(burst(stack, conn, 4 + i, 1) for i, conn in enumerate(many))
        for drain in drains:
            drain()
        alternating(writes(cut), a, b)
        try:
            alternating([a, a, b, b] * 2, a, b)
        except AssertionError:
            pass
        else:
            raise AssertionError("consecutive protected grants accepted")

        cut = cli("history")["cut"]
        with local["free_descriptors"](proc, 1):
            with stopped(proc):
                drains = [burst(stack, conn, 10, 2) for conn in (main, left, right)]
                cancel = local["send_cancel"](stack, waiter)
            local["cancel_eof"](cancel)
            local["completion"](waiter, [{"error": "57014"}], "IDLE")
            for drain in drains:
                drain()
        local["query"](holder, "ROLLBACK", [{"tag": "ROLLBACK"}])
        observed = writes(cut)
        check(observed[:2], [0, 0])
        check(sorted(observed[2:]), [x, x, y, y])

        # Reclassify an existing connection in both directions. Send a
        # complete write before expiry but resume the server after it.
        cli("branch", "unprotect", "B")
        cut = cli("history")["cut"]
        with stopped(proc):
            drains = [burst(stack, conn, 20, 1) for conn in (one, many[0])]
        for drain in drains:
            drain()
        check(writes(cut), [a, b])
        cli("branch", "protect", "B")
        cli("branch", "create", "short", "--from", "main")
        short = connect("short")
        ttl = cli("branch", "ttl", "short", "--seconds", "2")
        with stopped(proc):
            short.pgconn.send_query(b"DELETE FROM items")
            drains = [burst(stack, one, 30, 4)]
            drains.extend(burst(stack, conn, 30 + i, 1) for i, conn in enumerate(many))
            drains.extend(burst(stack, conn, 30, 3) for conn in (left, right))
            check(time.time() < ttl["expires_at"], True)
            time.sleep(ttl["expires_at"] - time.time() + .05)
        workspace["revoked"](local["next_result"](short, time.monotonic() + 5, "queued expiry"))
        for drain in drains:
            drain()
        observed = writes(ttl["version"])
        alternating(observed[:8], a, b)
        check(sorted(observed[8:]), [x] * 3 + [y] * 3)

        cancel_extended(proc, main, connect("queued"))
        cancel_replacement(proc, main, connect("queued"))
        cancel_queued(proc, main, connect("queued"))
        sync_release(proc, stack, connect, main, left, a, x, cancel=True)
        with ExitStack() as intake:
            sync_release(proc, intake, connect, main, left, a, x, cancel=True, full=True)
        sync_release(proc, stack, connect, main, left, a, x)
        moved_index(proc, stack, connect, main, left, a, x)
        moved_index(proc, stack, connect, main, left, b, x, cancel=True)
        expired_query(proc, stack, connect, main)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        exercise(Path(tmp))
    print("Local SQL: protected live and historical turns, spare work, cancellation, queued and blocked expiry checked.")
