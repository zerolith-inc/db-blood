"""Fence a live SQL leader during S3 transfer and lose all three member disks."""
from contextlib import ExitStack
from functools import partial
from pathlib import Path
import runpy
import select
import shutil
import subprocess
import sys
import tempfile
from threading import Event
import time

import psycopg

HERE = Path(__file__).resolve().parent
tcp = runpy.run_path(str(HERE / "quorum_tcp.py"))
single = runpy.run_path(str(HERE / "single_server.py"))
local, s3, compare = (single[k] for k in ("local", "s3", "compare"))
database, stop, voter = (tcp[k] for k in ("DATABASE", "stop", "voter"))
binary = sys.argv[1]
voter = partial(voter, executable=binary)


def run(root, port, stack):
    local["configure"](root)
    dirs = [root / str(n) for n in range(1, 4)]
    for path in dirs:
        path.mkdir(mode=0o700)
    one, two, three = dirs
    (one / "1").mkdir(mode=0o700)
    log = []
    standby, _ = voter(stack, two, 2, log)
    witness, address = voter(stack, three, 3, log)
    args = [*single["endpoint"](port), "--database-id", database]
    status = [binary, "status", "--profile", "ha_s3", *args]
    selector = root / f"store/zdb/database-v2/{database}/selected-v2"

    def leader(member, epoch, remote, refuse=False):
        # Reissue the verifier on each promotion and restart. Try the prior
        # operator credential before allowing the first SQL on this listener.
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
        proc = stack.enter_context(subprocess.Popen(command, env=local["server_env"]()))
        stack.callback(stop, proc)
        dsn = local["client"]["local_dsn"](local["HOST"], sql_port)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                psycopg.connect(dsn, password=previous, connect_timeout=2)
            except psycopg.OperationalError as err:
                if "authentication failed" in str(err):
                    return proc, dsn
                time.sleep(0.02)
                continue
            raise AssertionError("admitted a stale credential")
        raise AssertionError(("ha_s3 SQL startup", proc.poll()))

    def rows(dsn, count):
        with psycopg.connect(dsn, autocommit=True) as conn:
            single["sql_rows"](conn, count)

    def fenced(dsn):
        for sql in (tcp["SELECT"], "INSERT INTO items VALUES (9,'lost')"):
            code, out, err = local["client"]["psql"](dsn, sql)
            compare("no majority", (code, out, err.splitlines()[:1]), (2, b"", [b"FATAL:  57P03"]))

    def published(position):
        single["wait_for"](lambda: selector.exists() and
                           int.from_bytes(selector.read_bytes()[28:36], "little") == position,
                           f"missing external position {position}")
        token = selector.read_bytes()[-32:].hex()
        compare("verified external point", subprocess.check_output(status, text=True, timeout=10),
                f"profile=ha_s3 database={database} external={position} token={token}\n")
        return token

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
            replacement, new = leader(2, 2, port)
            rows(new, 3)  # First SQL after election, before any additional write.
            fenced(old)
            with psycopg.connect(new, autocommit=True) as conn:
                single["insert"](conn, 4)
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
    restarted, new = leader(2, 3, local["free_port"]())
    rows(new, 4)
    with psycopg.connect(new, autocommit=True) as conn:
        single["insert"](conn, 5)
    rows(new, 5)
    stop(restarted)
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
    scenario(live_fork)
