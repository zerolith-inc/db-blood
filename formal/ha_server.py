"""Fence a live SQL leader during S3 transfer and lose all three member disks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
from pathlib import Path
import os
import runpy
import select
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Barrier, Event
import time

import psycopg

HERE = Path(__file__).resolve().parent
tcp = runpy.run_path(str(HERE / "quorum_tcp.py"))
single = runpy.run_path(str(HERE / "single_server.py"))
local, s3, compare = (single[k] for k in ("local", "s3", "compare"))
database, stop, voter = (tcp[k] for k in ("DATABASE", "stop", "voter"))
binary = sys.argv[1]
voter = partial(voter, executable=binary)


def run(root, port, stack, *, slow=False):
    local["configure"](root)
    dirs = [root / str(n) for n in range(1, 4)]
    for path in dirs:
        path.mkdir(mode=0o700)
    one, two, three = dirs
    log = []
    standby, _ = voter(stack, two, 2, log)
    witness, address = voter(stack, three, 3, log)
    args = [*single["endpoint"](port), "--database-id", database]
    status = [binary, "status", "--profile", "ha_s3", *args]
    selector = root / f"store/zdb/database-v2/{database}/selected-v2"

    def leader(member, epoch, remote, refuse=False, recovered=None):
        # Rotate the verifier and race the previous operator against the current one.
        previous = (root / "pgpass").read_text().strip().rsplit(":", 1)[1]
        if not refuse:
            local["configure"](root)
        sql_port = local["free_port"]()
        command = [binary, "leader", "create" if epoch == 1 else "recover",
                   dirs[member-1] / str(member), database, str(member), str(epoch),
                   "3", f"127.0.0.1:{address}", "--port", str(sql_port),
                   "--profile", "ha_s3", *single["endpoint"](remote)]
        if refuse:
            result = subprocess.run(command, capture_output=True, env=local["server_env"](), timeout=10)
            compare("leader cannot restart alone", (result.returncode, result.stderr),
                    (1, b"zerolith: cannot establish WAL majority\n"))
            return
        if epoch == 1:
            single["reject"](command)
            compare("no claim before local validation", list((root / "store/zdb").rglob("*")), [])
            directory = one / "1"
            directory.mkdir(mode=0o700)
            marker = directory / "existing"
            marker.touch()
            single["reject"](command)
            marker.unlink()
            directory.chmod(0o500)
            try:
                single["reject"](command)
            finally:
                directory.chmod(0o700)
            compare("no claim on invalid directory", list((root / "store/zdb").rglob("*")), [])
            key = f"database-v2/{database}/selected-v2"
            s3["request"](port, key, "PUT", b"foreign")
            single["reject"](command)
            compare("occupied prefix", selector.read_bytes(), b"foreign")
            compare("no local bootstrap on collision", list(directory.iterdir()), [])
            single["reject"]([binary, "leader", "recover", *command[3:]])
            s3["request"](port, key, "DELETE", status=204)
            single["reject"]([*command[:-1], "missing"])
            single["reject"]([*command[:-4], *single["endpoint"](local["free_port"]())])
            compare("no local bootstrap while offline", list(directory.iterdir()), [])
        dsn = local["client"]["local_dsn"](local["HOST"], sql_port)
        if recovered is not None:
            # Freeze election with the candidate waiting on the real voter.
            witness.send_signal(signal.SIGSTOP)
            os.waitpid(witness.pid, os.WUNTRACED)
        try:
            proc = stack.enter_context(subprocess.Popen(command, env=local["server_env"]()))
            stack.callback(stop, proc)
            deadline = time.monotonic() + 15
            arrivals = Barrier(3, timeout=3)

            def connect(stale):
                waiting = recovered is not None
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        conn = psycopg.connect(dsn, autocommit=True, connect_timeout=2,
                                               **({"password": previous} if stale else {}))
                    except psycopg.OperationalError as err:
                        if "Connection refused" in str(err):
                            if waiting:
                                arrivals.wait()
                                waiting = False
                            time.sleep(0.01)
                            continue
                        if stale and not waiting and "authentication failed" in str(err):
                            return
                        raise
                    with conn:
                        if waiting or stale:
                            raise AssertionError("premature or stale admission")
                        single["sql_rows"](conn, recovered)
                        single["insert"](conn, recovered + 1)
                        return
                raise AssertionError(("ha_s3 SQL startup", proc.poll()))

            if recovered is None:
                connect(True)
            else:
                single["wait_for"](lambda: any(p.is_socket() for p in Path(f"/proc/{proc.pid}/fd").iterdir()),
                                   "candidate never connected to voter")
                with ThreadPoolExecutor(2) as pool:
                    clients = [pool.submit(connect, stale) for stale in (True, False)]
                    arrivals.wait()
                    witness.send_signal(signal.SIGCONT)
                    for client in clients:
                        client.result()
            return proc, dsn
        finally:
            if recovered is not None:
                witness.send_signal(signal.SIGCONT)

    def rows(dsn, count):
        with psycopg.connect(dsn, autocommit=True) as conn:
            single["sql_rows"](conn, count)

    def fenced(dsn):
        for sql in (tcp["SELECT"], "INSERT INTO items VALUES (9,'lost')"):
            code, out, err = local["client"]["psql"](dsn, sql)
            compare("no majority", (code, out, err.splitlines()[:1]), (2, b"", [b"FATAL:  57P03"]))

    def published(position, timeout=6):
        single["wait_for"](lambda: selector.exists() and
                           int.from_bytes(selector.read_bytes()[28:36], "little") == position,
                           f"missing external position {position}", timeout)
        token = selector.read_bytes()[-32:].hex()
        compare("verified external point", subprocess.check_output(status, text=True, timeout=10),
                f"profile=ha_s3 database={database} external={position} token={token}\n")
        return token

    if slow:
        uploads, started = [], Event()
        throttle = single["throttle"](uploads, started)
        with s3["forwarding"](port, lambda *_: True, read_body=throttle) as relay:
            proc, dsn = leader(1, 1, relay)
            with psycopg.connect(dsn, autocommit=True) as conn:
                conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
                published(2)
                conn.execute(f"INSERT INTO items VALUES (1,'{'x' * (4 * 1024 * 1024)}')")
                published(3, timeout=18)
                compare("one slow HA WAL PUT", len(uploads) == 1 and uploads[0] > 5, True)
                started.clear()
                single["insert"](conn, 2)
                if not started.wait(5):
                    raise AssertionError("no second slow HA WAL PUT")
                proc.terminate()
                compare("shutdown during active HA upload", proc.wait(timeout=1), 0)
            voter(stack, one, 1, log, recover=True)
        print("Resident ha_s3: slow WAL PUT advanced the verified external position from 2 to 3.")
        return

    pending, resume, pause, stale_cas = Event(), Event(), Event(), Event()

    def delay(request, reply):
        if request.command == "PUT" and request.path.endswith("/selected-v2") and reply.status == 412:
            stale_cas.set()
        if pause.is_set() and request.command == "PUT" and "/v2-" in request.path and reply.status == 200:
            pending.set()
            return resume.wait(10)
        return True

    with s3["forwarding"](port, delay) as relay:
        try:
            original, old = leader(1, 1, relay)
            old_pass = root / "old-pgpass"
            shutil.copy(root / "pgpass", old_pass)
            old = psycopg.conninfo.make_conninfo(old, passfile=str(old_pass))
            with psycopg.connect(old, autocommit=True) as conn:
                conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
                # CREATE publishes a durable shared OID reservation and the schema.
                published(2)
                single["insert"](conn, 1)
                stale = published(3)
                pause.set()
                single["insert"](conn, 2)
                if not pending.wait(5):
                    raise AssertionError("no held immutable PUT")
                single["insert"](conn, 3)
                single["sql_rows"](conn, 3)
                compare("previous root during upload", published(3), stale)
            stop(standby)
            stop(witness)
            fenced(old)
            leader(2, 2, port, refuse=True)
            witness, address = voter(stack, three, 3, log, recover=True, port=address)
            replacement, new = leader(2, 2, port, recovered=3)
            rows(new, 4)
            fenced(old)
            token = published(6)
        finally:
            resume.set()
        if not stale_cas.wait(5):
            raise AssertionError("missing rejection of delayed selector replacement")
        compare("surviving replacement", published(6), token)
        stop(original)
    stop(replacement)
    stop(witness)
    witness, address = voter(stack, three, 3, log, recover=True, port=address)
    restarted, new = leader(2, 3, local["free_port"](), recovered=4)
    rows(new, 5)
    payload = "x" * (2 * 1024 * 1024)
    with psycopg.connect(new, autocommit=True) as conn:
        for n in (6, 7):
            conn.execute(f"INSERT INTO items VALUES ({n},'{payload}')")
        compare("live read", conn.execute("SELECT id FROM items ORDER BY id").fetchall(),
                [(n,) for n in range(1, 8)])
    stop(restarted)
    # Member 1 trails the witness. It must catch up in a single election.
    caught_up, new = leader(1, 4, local["free_port"]())
    with psycopg.connect(new, autocommit=True) as conn:
        expected = [(n, "saved") for n in range(1, 6)] + [(6, payload), (7, payload)]
        if conn.execute("SELECT * FROM items ORDER BY id").fetchall() != expected:
            raise AssertionError("wrong recovered multi-megabyte history")
        single["insert"](conn, 8)
        compare("post-recovery write", conn.execute("SELECT id FROM items WHERE id=8").fetchall(), [(8,)])
    stop(caught_up)
    stop(witness)
    for path in dirs:
        shutil.rmtree(path)
    compare("unarchived suffix excluded", published(6), token)
    target = root / "isolated"
    target.mkdir(mode=0o700)
    restore = [binary, "restore", *args, "--data-dir", target, "--token", token]
    single["reject"]([*restore[:-1], stale])
    wal = selector.parent / ("v2-" + selector.read_bytes()[108:140].hex())
    data = wal.read_bytes()
    wal.unlink()
    single["reject"](status)
    single["reject"](restore)
    compare("no incomplete restore", list(target.iterdir()), [])
    wal.write_bytes(data)
    compare("restore", subprocess.check_output(restore, text=True, timeout=10), "restored 6\n")
    with single["running"](target, port) as (_, conn):
        single["sql_rows"](conn, 4)
    print("Resident ha_s3: 3 members, paused PUT, fenced leader, immediate reads, restart, disk loss, restore 6.")
    print("Resident ha_s3: bootstrap retry, concurrent logins on promotion and restart, 4 MiB catch-up.")


def live_fork(root, port, stack):
    probe = sys.argv[2]
    leader, two, three = (root / str(n) for n in range(1, 4))
    for path in (leader, two, three):
        path.mkdir(mode=0o700)
    standby, _ = voter(stack, two, 2, [])
    witness, address = voter(stack, three, 3, [])
    pending, resume = Event(), Event()

    def hold(request, reply):
        if request.command == "PUT" and "/v2-" in request.path and reply.status == 200:
            pending.set()
            return resume.wait(10)
        return True

    with s3["forwarding"](port, hold) as relay:
        args = [probe, leader, "ha-live", "-", str(relay), f"127.0.0.1:{address}"]
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            try:
                if not pending.wait(5):
                    raise AssertionError(("missing majority PUT", process.poll()))
                process.stdin.write(b"go\n")
                process.stdin.flush()
                if not select.select([process.stdout], [], [], 3)[0]:
                    raise AssertionError("fork blocked on S3")
                compare("replicated fork", process.stdout.readline(), b"fork 2\n")
                resume.set()
                compare("published child", process.wait(timeout=10), 0)
            finally:
                resume.set()
                if process.poll() is None:
                    process.kill()
    stop(standby)
    stop(witness)
    for path in (leader, two, three):
        shutil.rmtree(path)
    target = root / "recovered"
    target.mkdir(mode=0o700)
    compare("restored child", subprocess.check_output([probe, target, "cold", "-", str(port), "-"],
                                                      timeout=10), b"restored 2\n")
    output = subprocess.check_output([probe, target / "db.v2", "inspect", "-"], timeout=10, text=True)
    compare("replicated branch contents", [line for line in output.splitlines() if line.startswith("view ")],
            ["view 0 1 31=62617365 32=6b656570", "view 2 2 31=62617365 32=6b656570"])
    print("Live ha_s3: fork on a TCP majority during PUT, both branches recovered after disk loss.")


def scenario(check):
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        (root / "store/zdb").mkdir(parents=True)
        port, _ = stack.enter_context(s3["server"](root, writable=True))
        check(root, port, stack)


if __name__ == "__main__":
    scenario(run)
    scenario(partial(run, slow=True))
    scenario(live_fork)
