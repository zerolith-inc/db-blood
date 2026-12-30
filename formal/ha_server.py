"""Fence a live SQL leader during S3 transfer and lose all three member disks."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial
from http.client import HTTPConnection
import json
from pathlib import Path
import os
import resource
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

from harness.process import compare
from harness.sql import local_dsn

HERE = Path(__file__).resolve().parent
tcp = runpy.run_path(str(HERE / "quorum_tcp.py"))
if __name__ == "__main__":
    binary, probe = sys.argv[1:]
single = runpy.run_path(str(HERE / "single_server.py"), init_globals=dict(binary=binary))
local, s3, api, cli = (single[k] for k in ("local", "s3", "api", "cli"))
database, stop, voter = (tcp[k] for k in ("DATABASE", "stop", "voter"))
voter = partial(voter, executable=binary)
HISTORY = single["HISTORY"]
NO_CLAIM = b"no claim on the S3 archive"


@contextmanager
def untouched(directory):
    """Rollback can hide a file that existed briefly. Creating one resets this timestamp."""
    os.utime(directory, ns=(0, 0))
    yield
    compare("no directory entry before the archive check",
            (directory.stat().st_mtime_ns, list(directory.iterdir())), (0, []))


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

    def leader(member, epoch, remote, refuse=False, recovered=None, stderr=None):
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
                with untouched(directory):
                    single["reject"](command)
            finally:
                directory.chmod(0o700)
            compare("no claim on invalid directory", list((root / "store/zdb").rglob("*")), [])
            key = f"database-v2/{database}/selected-v2"
            s3["request"](port, key, "PUT", b"foreign")
            with untouched(directory):
                single["reject"](command)
            compare("occupied prefix", selector.read_bytes(), b"foreign")
            single["reject"]([binary, "leader", "recover", *command[3:]])
            s3["request"](port, key, "DELETE", status=204)
            for unavailable in ([*command[:-1], "missing"], [*command[:-4], *single["endpoint"](local["free_port"]())]):
                with untouched(directory):
                    single["reject"](unavailable)
        dsn = local_dsn(local["HOST"], sql_port)
        if recovered is not None:
            # Freeze election with the candidate waiting on the real voter.
            witness.send_signal(signal.SIGSTOP)
            os.waitpid(witness.pid, os.WUNTRACED)
        try:
            # A superseded leader keeps its own management socket.
            env = local["server_env"]() | {"ZEROLITH_ADMIN_SOCKET": str(root / f"admin-{member}.sock")}
            proc = stack.enter_context(subprocess.Popen(command, env=env, stderr=stderr))
            stack.callback(stop, proc)
            deadline = time.monotonic() + 15
            arrivals = Barrier(3, timeout=3)

            def connect(stale):
                waiting = recovered is not None
                while proc.poll() is None and time.monotonic() < deadline:
                    try:
                        conn = HISTORY.connect(dsn, autocommit=True, connect_timeout=2,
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
        with HISTORY.connect(dsn, autocommit=True) as conn:
            single["sql_rows"](conn, count)

    def fenced(dsn, sessions):
        # A session admitted with a majority loses it on the next statement.
        for conn, sql in zip(sessions, (tcp["SELECT"], "INSERT INTO items VALUES (9,'lost')"), strict=True):
            try:
                conn.execute(sql)
            except psycopg.Error as error:
                compare("no majority", (error.sqlstate, conn.closed), ("57P03", True))
            else:
                raise AssertionError(("statement without a majority", sql))
        # Logins and management read names and grants from the same history.
        login = psycopg.conninfo.conninfo_to_dict(dsn)["port"]
        with HISTORY.call("login", port=login) as event:
            event["refused"] = tcp["refused_login"](login).decode()
        compare("login without a majority", event["refused"], "57P03")
        os.environ["ZEROLITH_ADMIN_SOCKET"] = str(root / "admin-1.sock")
        request = dict(request_id="fenced", name="lost", source_branch_id=0)
        compare("management read without a majority", api("GET", "/v1/context", 503),
                dict(code="unavailable", retry="retry"))
        compare("management write without a majority",
                api("POST", f"/v1/databases/{database}/branches", 503, request),
                dict(code="unavailable", request_id="fenced", retry="same_request_id"))

    def published(position, timeout=6):
        single["wait_for"](lambda: selector.exists() and
                           int.from_bytes(selector.read_bytes()[28:36], "little") == position,
                           f"missing external position {position}", timeout)
        token = selector.read_bytes()[-32:].hex()
        compare("verified external point", subprocess.check_output(status, text=True, timeout=10),
                f"profile=ha_s3 database={database} external={position} token={token}\n")
        HISTORY.position("external", position, database=database, token=token)
        return token

    if slow:
        uploads, started = [], Event()
        throttle = single["throttle"](uploads, started)
        with s3["forwarding"](port, lambda *_: True, read_body=throttle) as relay:
            proc, dsn = leader(1, 1, relay)
            with HISTORY.connect(dsn, autocommit=True) as conn:
                conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
                published(2)
                conn.execute(f"INSERT INTO items VALUES (1,'{'x' * (8 * 1024 * 1024)}')")
                published(3, timeout=18)
                compare("one slow HA WAL PUT", len(uploads) == 1 and uploads[0] > 5, True)
                started.clear()
                single["insert"](conn, 2)
                if not started.wait(5):
                    raise AssertionError("no second slow HA WAL PUT")
                proc.terminate()
                compare("shutdown during active HA upload", proc.wait(timeout=1), 0)
        # A gateway can accept the whole body and answer much later. The
        # idle-transfer timeout must not count that wait as a stall.
        buffered, held = [], Event()

        def answer_late(request, _reply):
            if request.command == "PUT" and int(request.headers["Content-Length"]) >= 8 * 1024 * 1024:
                start = time.monotonic()
                held.set()
                time.sleep(7)
                buffered.append(time.monotonic() - start)
            return True

        errors = root / "buffered.log"
        with errors.open("wb") as out, s3["forwarding"](port, answer_late) as relay:
            proc, dsn = leader(1, 2, relay, stderr=out)
            with HISTORY.connect(dsn, autocommit=True) as conn:
                compare("restart after cancellation", conn.execute("SELECT id FROM items ORDER BY id").fetchall(),
                        [(1,), (2,)])
                if not held.wait(5):
                    raise AssertionError("no buffered HA WAL PUT")
                published(3)
                published(4, timeout=15)
                compare("one buffered HA WAL PUT", len(buffered) == 1 and buffered[0] > 5, True)
                single["insert"](conn, 3)
                published(5, timeout=15)
        compare("no degraded buffered upload", b"archive degraded" in errors.read_bytes(), False)
        print("Resident ha_s3: slow WAL PUT advanced the verified external position from 2 to 3.")
        print("Resident ha_s3: WAL PUT answered 7 seconds after its body advanced the verified position from 3 to 4.")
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
            with HISTORY.connect(old, autocommit=True) as conn:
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
            held = [stack.enter_context(HISTORY.connect(old, autocommit=True)) for _ in range(4)]
            stop(standby)
            stop(witness)
            fenced(old, held[:2])
            # Per-second cleanup must also tolerate the missing voter.
            time.sleep(1.5)
            compare("isolated leader still running", original.poll(), None)
            leader(2, 2, port, refuse=True)
            witness, address = voter(stack, three, 3, log, recover=True, port=address)
            replacement, new = leader(2, 2, port, recovered=3)
            rows(new, 4)
            fenced(old, held[2:])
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
    with HISTORY.connect(new, autocommit=True) as conn:
        for n in (6, 7):
            conn.execute(f"INSERT INTO items VALUES ({n},'{payload}')")
        compare("live read", conn.execute("SELECT id FROM items ORDER BY id").fetchall(),
                [(n,) for n in range(1, 8)])
    stop(restarted)
    # Member 1 trails the witness. It must catch up in a single election.
    caught_up, new = leader(1, 4, local["free_port"]())
    with HISTORY.connect(new, autocommit=True) as conn:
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
    HISTORY.position("restore", 6, database=database, token=token)
    with single["running"](target, port) as (_, conn):
        single["sql_rows"](conn, 4)
    print("Resident ha_s3: 3 members, paused PUT, fenced leader, immediate reads, restart, disk loss, restore 6.")
    print("Resident ha_s3: bootstrap retry, concurrent logins on promotion and restart, 4 MiB catch-up.")


def live_fork(root, port, stack):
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
        with HISTORY.call("fork", database=database, epoch=1, member=1) as event, \
                subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            try:
                if not pending.wait(5):
                    raise AssertionError(("missing majority PUT", process.poll()))
                process.stdin.write(b"go\n")
                process.stdin.flush()
                if not select.select([process.stdout], [], [], 3)[0]:
                    raise AssertionError("fork blocked on S3")
                event["reply"] = process.stdout.readline().decode()
                compare("replicated fork", event["reply"], "fork 2\n")
                HISTORY.position("replicated", 2, database=database)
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
    with HISTORY.call("restore", database=database) as event:
        event["reply"] = subprocess.check_output([probe, target, "cold", "-", str(port), "-"], timeout=10, text=True)
    compare("restored child", event["reply"], "restored 2\n")
    HISTORY.position("restore", 2, database=database)
    with HISTORY.call("inspect", database=database) as event:
        output = subprocess.check_output([probe, target / "db.v2", "inspect", "-"], timeout=10, text=True)
        event["views"] = [line for line in output.splitlines() if line.startswith("view ")]
    compare("replicated branch contents", event["views"],
            ["view 0 1 31=62617365 32=6b656570", "view 2 2 31=62617365 32=6b656570"])
    print("Live ha_s3: fork on a TCP majority during PUT, both branches recovered after disk loss.")


def attempt(stack, root, member, epoch, address, remote, *, create=False, bucket="zdb", profile=True, **popen):
    """Start a leader. Return its process and DSN, or its diagnostics if it refuses."""
    with HISTORY.call("leader", member=member, epoch=epoch, create=create, bucket=bucket if profile else None) as event:
        proc, dsn, errors = start_leader(stack, root, member, epoch, address, remote, create, bucket, profile, popen)
        event.update(ready=dsn is not None, diagnostic=errors.decode())
    return proc, dsn, errors


def start_leader(stack, root, member, epoch, address, remote, create, bucket, profile, popen):
    sql_port = local["free_port"]()
    args = [*single["endpoint"](remote)[:-1], bucket] if profile else []
    command = [binary, "leader", "create" if create else "recover", root / str(member), database, str(member),
               str(epoch), "3", f"127.0.0.1:{address}", "--port", str(sql_port),
               *(["--profile", "ha_s3", *args] if profile else [])]
    errors = root / f"leader-{sql_port}.log"
    with errors.open("wb") as out:
        proc = stack.enter_context(subprocess.Popen(command, env=local["server_env"](), stderr=out, **popen))
    stack.callback(stop, proc)
    dsn = local_dsn(local["HOST"], sql_port)
    deadline = time.monotonic() + 15
    while proc.poll() is None and time.monotonic() < deadline:
        try:
            psycopg.connect(dsn).close()
            return proc, dsn, b""
        except psycopg.OperationalError:
            time.sleep(0.02)
    compare("definite leader refusal", proc.returncode, 1)
    return proc, None, errors.read_bytes()


def files(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def initialization(root, port, stack):
    """Never serve before this cluster owns the archive, and leave nothing behind on refusal."""
    local["configure"](root)
    store = root / "store"
    group = 0

    def members():
        nonlocal group
        group += 1
        base = root / f"group-{group}"
        (base / "1").mkdir(mode=0o700, parents=True)
        two, _ = voter(stack, base, 2, [])
        three, address = voter(stack, base, 3, [])
        return base, two, three, address

    def refuse_recovery(base, two, address, remote=port, diagnostic=NO_CLAIM, **options):
        # Member 2 never saw the rejected creation. Its refusal must also
        # leave the voter's ballot alone.
        stop(two)
        before = {n: files(base / n) for n in "23"}
        _, dsn, errors = attempt(stack, base, 2, 1, address, remote, **options)
        compare("no service without an archive claim", (dsn, diagnostic in errors), (None, True))
        compare("no promise without an archive claim", {n: files(base / n) for n in "23"}, before)

    def refuse_creation(base, address, remote=port, *, checked=False, **options):
        """Refuse after the archive check passed (checked) or before any local write."""
        with nullcontext() if checked else untouched(base / "1"):
            _, dsn, _ = attempt(stack, base, 1, 1, address, remote, create=True, **options)
        compare("creation refused with an empty directory", (dsn, list((base / "1").iterdir())), (None, []))

    def create_bucket(name):
        # The disposable server caches listings. A directory made behind its
        # back can stay invisible to S3 clients.
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("PUT", "/" + name)
        compare("created bucket", conn.getresponse().status, 200)
        conn.close()

    # Missing bucket and offline endpoint. Create the bucket and retry.
    base, two, _, address = members()
    refuse_creation(base, address, local["free_port"]())
    refuse_creation(base, address, bucket="later")
    refuse_recovery(base, two, address, bucket="later")
    refuse_recovery(base, two, address, local["free_port"]())
    create_bucket("later")
    proc, dsn, _ = attempt(stack, base, 1, 1, address, port, create=True, bucket="later")
    compare("creation after the bucket returns", dsn is not None, True)
    # A live leader survives an attempt to replace it using the wrong bucket.
    _, dsn2, errors = attempt(stack, base, 2, 2, address, port)
    compare("wrong bucket", (dsn2, NO_CLAIM in errors), (None, True))
    with HISTORY.connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
        single["insert"](conn, 1)
        single["sql_rows"](conn, 1)
    stop(proc)
    proc, dsn, errors = attempt(stack, base, 2, 2, address, port, bucket="later")
    compare("promotion within the claimed bucket", (dsn is not None, errors), (True, b""))
    with HISTORY.connect(dsn, autocommit=True) as conn:
        single["sql_rows"](conn, 1)
    stop(proc)

    # Fill the disk after zero bytes, within the log head, block zero and the
    # staged selector. A real partial write must roll back before any claim.
    base, two, three, address = members()

    def full(limit):
        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

    for limit in (0, 60, 61, 99):
        refuse_creation(base, address, checked=True, preexec_fn=partial(full, limit))
        compare(("no claim on a full disk", limit), list((store / "zdb").rglob("*")), [])

    # Another cluster takes the prefix right after the check before local
    # files, or after the second check that precedes the conditional claim.
    claim = f"database-v2/{database}/cluster-v1"
    for last in (1, 2):
        seen = []

        def overtake(request, reply):
            if "list-type=2" in request.path:
                seen.append(sorted(p.name.split("-")[0] for p in (base / "1").iterdir()))
                if len(seen) == last:
                    s3["request"](port, claim, "PUT", b"foreign")
            elif request.command == "PUT":
                seen.append(reply.status)
            return True

        with s3["forwarding"](port, overtake) as relay:
            refuse_creation(base, address, relay, checked=True)
        synced = [".current.v3.blood", "log2", "log2", "run2"]
        compare(("check before files and claim after sync", last), seen, [[], synced] + [412] * (last == 2))
        compare("other claim preserved", files(store / "zdb"), {Path(claim): b"foreign"})
        s3["request"](port, claim, "DELETE", status=204)
    # The reply to the claim is lost. Its unique contents still prove ownership.
    lost = []

    def drop(request, _reply):
        if request.command == "PUT" and not lost:
            lost.append(request.path)
            return False
        return True

    with s3["forwarding"](port, drop) as relay:
        proc, dsn, _ = attempt(stack, base, 1, 1, address, relay, create=True)
    compare("claim survived its lost reply", (dsn is not None, lost), (True, [f"/zdb/database-v2/{database}/cluster-v1"]))
    stop(proc)

    # Rebuild from empty disks with the same database ID, first against a bare
    # claim and then against an archive that already has a recovery point.
    for bucket in ("zdb", "archived"):
        prefix = store / bucket / f"database-v2/{database}"
        if bucket == "archived":
            create_bucket(bucket)
            base, two, three, address = members()
            proc, dsn, _ = attempt(stack, base, 1, 1, address, port, create=True, bucket=bucket)
            with HISTORY.connect(dsn, autocommit=True) as conn:
                conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
            # The first selector is empty. Wait for the schema and its OID reservation.
            single["wait_for"](lambda: single["point"](prefix / "selected-v2")[0] == 2, "no recovery point")
            single["record_point"](prefix / "selected-v2", 2)
            stop(proc)
        stop(two)
        stop(three)
        shutil.rmtree(base)
        before = files(prefix)
        base, two, three, address = members()
        refuse_creation(base, address, bucket=bucket)
        refuse_recovery(base, two, address, bucket=bucket)
        compare(("previous archive preserved", bucket), files(prefix), before)

    # A majority that never had an archive cannot adopt an existing prefix.
    base, two, three, address = members()
    proc, dsn, _ = attempt(stack, base, 1, 1, address, port, create=True, profile=False)
    with HISTORY.connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
    stop(proc)
    stop(two)
    _, dsn, errors = attempt(stack, base, 2, 2, address, port, bucket="archived")
    compare("replicated history without a claim", (dsn, NO_CLAIM in errors), (None, True))
    compare("archive preserved", files(prefix), before)
    print("Resident ha_s3: full disk, lost claim reply, missing bucket and rebuilt cluster refused or retried cleanly.")


class Operator:
    """Drive management and SQL on one owner of the database through the engine API."""

    def __init__(self, stack, *args):
        self.process = stack.enter_context(subprocess.Popen(
            [probe, *map(str, args)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True))
        stack.callback(stop, self.process)
        self.now = int(time.time())
        compare("operator", self.read(), "ready")

    def read(self):
        if not select.select([self.process.stdout], [], [], 15)[0]:
            raise AssertionError("operator timed out")
        return self.process.stdout.readline().rstrip("\n")

    def __call__(self, op, text="", *, branch=0, principal="admin", run="first", limit=0, method="", path=""):
        step = dict(op=op, now=self.now, branch=branch, principal=principal, run=run, limit=limit,
                    method=method, path=path, text=text)
        with HISTORY.call("operator", **step) as event:
            self.process.stdin.write(json.dumps(step) + "\n")
            self.process.stdin.flush()
            event["reply"] = self.read()
        return event["reply"]

    def close(self):
        self.process.stdin.write("close\n")
        self.process.stdin.flush()
        compare("operator exit", self.process.wait(timeout=10), 0)


class Trace:
    """The committed outcome of every request and row, independent of the engine's state."""

    def __init__(self):
        self.decisions, self.rows, self.guarded, self.spent = [], {0: {}}, {}, None

    def decide(self, operator, status, method, path, **body):
        text = json.dumps(body)
        reply = operator("manage", text, method=method, path=path)
        compare((method, path, body), int(reply.split(" ", 1)[0]), status)
        self.decisions.append((body["request_id"], method, path, text, reply))
        return json.loads(reply.split(" ", 1)[1])

    def verify(self, operator):
        version = operator("version")
        for request, method, path, text, reply in self.decisions:
            # The run label is audit data. The original decision still answers.
            compare(("replayed request", request), operator("manage", text, method=method, path=path, run="retry"), reply)
            compare(("recorded outcome", request), operator("outcome", request), reply)
            changed = json.dumps(dict(request_id=request, name="changed", branch_id=0))
            conflict = operator("manage", changed, method="POST", path="/snapshots")
            compare(("changed payload", request), (conflict[:4], json.loads(conflict[4:])["retry"]), ("409 ", "new_request_id"))
        roots = json.loads(operator("branches"))["branches"]
        compare("branches and protection", {r["id"]: (r["name"], r["protected"]) for r in roots}, self.guarded)
        compare("spent allowance", operator("spent", principal="agent", limit=2), self.spent)
        compare("no second allowance", operator("work", "UPDATE items SET label='over' WHERE id=2", principal="agent", limit=2),
                "error 53400")
        for branch, rows in self.rows.items():
            full = [[str(n), label] for n, label in sorted(rows.items())]
            compare(("heap", branch), json.loads(operator("heap", "SELECT id,label FROM items ORDER BY id", branch=branch)), full)
            for label in ("a", "b", "c", "d", "over"):
                sql = f"SELECT id,label FROM items WHERE label='{label}' ORDER BY id"
                expected = [row for row in full if row[1] == label]
                for access, name in (("heap", ""), ("index", "items_label")):
                    compare((access, branch, label), json.loads(operator(access, sql, branch=branch, path=name)), expected)
        compare("replays committed nothing", operator("version"), version)

    def verify_sql(self, dsn):
        rows = sorted(self.rows[0].items())
        with HISTORY.connect(dsn, autocommit=True) as conn:
            compare("server heap", conn.execute("SELECT id,label FROM items ORDER BY id").fetchall(), rows)
            for label in ("a", "b", "c", "d", "over"):
                compare(("server index", label), conn.execute(
                    f"SELECT id,label FROM items WHERE label='{label}' ORDER BY id").fetchall(),
                    [row for row in rows if row[1] == label])


class Grants:
    """Scoped credentials and administrator decisions, checked through the release server."""

    def __init__(self, root):
        self.root, self.base, self.recorded = root, f"/v1/databases/{database}", {}
        (root / "state").mkdir(mode=0o700)
        os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(root / "state"))

    def record(self, *args):
        receipt = cli(*args)
        self.recorded[receipt["request_id"]] = receipt
        return receipt

    def grant(self, principal, branch):
        return cli("access", "grant", "--branch", f"id:{branch}", "--principal", principal, "--sql-role", "writer",
                   "--rights", "connect,read,write,history,manage")["id"]

    def issue(self, grant, name):
        output = self.root / name
        receipt = cli("access", "issue", "--grant", str(grant), "--ttl", "600", "--output", str(output))
        password = output.read_text().strip()
        return dict(id=receipt["id"], user=receipt["username"], password=password, token=f"{receipt['username']}.{password}")

    def connect(self, dsn, user, name):
        return HISTORY.connect(psycopg.conninfo.make_conninfo(dsn, dbname=name, user=user["user"], password=user["password"]),
                               autocommit=True)

    def refused(self, dsn, user, name):
        try:
            self.connect(dsn, user, name).close()
        except psycopg.OperationalError as error:
            compare("SQL refusal", "authentication failed" in str(error), True)
        else:
            raise AssertionError(("admitted", name))

    def admitted(self, dsn, user, branch, rows):
        with self.connect(dsn, user, f"branch:{branch}") as conn:
            compare("scoped rows", conn.execute("SELECT id,label FROM items ORDER BY id").fetchall(), sorted(rows.items()))
        self.refused(dsn, user, "main")
        token = user["token"]
        compare("scoped branches", [r["id"] for r in cli("branch", "list", token=token)["branches"]], [branch])
        compare("scoped history", {r["branch_id"] for r in cli("history", token=token)["activity"]}, {branch})
        hidden = dict(request_id="scoped", name="stolen", source_branch_id=0)
        api("POST", f"{self.base}/branches", 403, hidden, token)
        # No branch grant conveys the administrator's agent controls.
        for method, path, body in (
                ("GET", "/budgets/dev", None), ("GET", "/storage/retention", None), ("GET", "/sql-outcomes/none", None),
                ("GET", f"/branches/{branch}/origin?table=items&key=1", None),
                ("PUT", "/budgets/dev", dict(request_id="scoped", rows=1)),
                ("POST", "/reviews", dict(request_id="scoped", source_branch_id=branch, target_branch_id=0)),
                ("POST", "/masked-branches", dict(hidden, policy=dict(columns=[])))):
            compare((method, path), api(method, self.base + path, 403, body, token)["code"], "forbidden")

    def locked_out(self, dsn, user, *names):
        for name in names:
            self.refused(dsn, user, name)
        for path in ("/v1/context", self.base + "/branches", self.base + "/requests/extend"):
            compare("management refusal", api("GET", path, 401, token=user["token"])["code"], "unauthorized")

    def outcomes(self, tracked, extended, users):
        for key, receipt in self.recorded.items():
            compare(("administrator outcome", key), cli("request", "show", key), receipt)
        compare("tracked transaction", cli("transaction", "show", tracked["key"]), tracked["outcome"])
        for user in users:
            compare("restricted outcome", api("GET", self.base + "/requests/extend", 200, token=user["token"]), extended)
        cli("review", "create", "safe", "--into", "main", error="conflict")
        cli("review", "create", "main", "--into", "safe", error="conflict")


def committed_state(root, port, stack):
    """Carry authority, request outcomes and indexes through promotion and disk loss."""
    local["configure"](root)
    access = Grants(root)
    (root / "1").mkdir(mode=0o700)
    two, _ = voter(stack, root, 2, [])
    three, address = voter(stack, root, 3, [])
    trace = Trace()

    def operate(role, directory):
        return Operator(stack, directory, "operate-local" if role == "local" else "operate", role, port, f"127.0.0.1:{address}")

    first = operate("1", root / "1")
    compare("seed", json.loads(first("sql", "CREATE TABLE items(id bigint PRIMARY KEY, label text);"
            "CREATE INDEX items_label ON items(label); INSERT INTO items VALUES (1,'a'),(2,'b'),(3,'a'),(4,NULL)")),
            ["CREATE TABLE", "CREATE INDEX", "INSERT 0 4"])
    trace.rows[0] = {1: "a", 2: "b", 3: "a", 4: None}
    trial = trace.decide(first, 201, "POST", "/branches", request_id="fork", name="trial", source_branch_id=0)["id"]
    keep = trace.decide(first, 201, "POST", "/branches", request_id="keep", name="keep", source_branch_id=0)["id"]
    trace.decide(first, 409, "POST", "/branches", request_id="taken", name="trial", source_branch_id=0)
    trace.decide(first, 200, "PATCH", f"/branches/{trial}", request_id="guard", protected=True)
    trace.decide(first, 409, "DELETE", f"/branches/{trial}", request_id="guarded-drop")
    for sql, tag in (("UPDATE items SET label='b' WHERE id=1", "UPDATE 1"), ("DELETE FROM items WHERE id=3", "DELETE 1")):
        compare("charged work", json.loads(first("work", sql, branch=trial, principal="agent", limit=2)), [tag])
    trace.rows[trial] = {1: "b", 2: "b", 4: None}
    trace.rows[keep] = {1: "a", 2: "b", 3: "a", 4: None}
    trace.guarded = {0: ("main", True), trial: ("trial", True), keep: ("keep", False)}
    trace.spent = first("spent", principal="agent", limit=2)
    compare("charged rows", trace.spent.split()[0], "2")
    compare("update main", json.loads(first("sql", "UPDATE items SET label='c' WHERE id=2")), ["UPDATE 1"])
    trace.rows[0][2] = "c"
    trace.verify(first)
    stop(first.process)
    with s3["forwarding"](port, lambda request, _: request.command != "PUT") as relay:
        leader, dsn, _ = attempt(stack, root, 1, 2, address, relay)
        shared, doomed = access.grant("dev", keep), access.grant("temp", trial)
        dev, spare, temp = (access.issue(grant, name) for grant, name in ((shared, "dev"), (shared, "spare"), (doomed, "temp")))
        access.record("budget", "set", "dev", "--rows", "10", "--execution-ms", "60000")
        with access.connect(dsn, dev, f"branch:{keep}") as conn:
            conn.execute("BEGIN")
            tracked = dict(key=conn.execute("SELECT zerolith.track_transaction()").fetchone()[0])
            conn.execute("UPDATE items SET label='d' WHERE id=4")
            conn.execute("COMMIT")
        trace.rows[keep][4] = "d"
        tracked["outcome"] = cli("transaction", "show", tracked["key"])
        compare("tracked commit", tracked["outcome"]["status"], "committed")
        extended = api("PATCH", f"{access.base}/branches/{keep}", 200,
                       dict(request_id="extend", ttl_seconds=86400), dev["token"])
        # Approve one change and mask main on the replicated log.
        change = access.record("branch", "create", "change", "--from", "main")["id"]
        with HISTORY.connect(psycopg.conninfo.make_conninfo(dsn, dbname="change"), autocommit=True) as conn:
            conn.execute("INSERT INTO items VALUES (6,'b')")
        trace.rows[0][6] = "b"
        trace.rows[change] = dict(trace.rows[0])
        review = access.record("review", "create", "change", "--into", "main")
        access.record("review", "approve", str(review["review_id"]), "--source-version", str(review["source_version"]),
                      "--target-version", str(review["target_version"]))
        policy = root / "policy.json"
        policy.write_text(json.dumps(dict(revision="v1", columns=[
            dict(table_id=16384, column_id=1, type="bigint", action="keep"),
            dict(table_id=16384, column_id=2, type="text", action="constant", value="c")])))
        safe = access.record("branch", "mask", "safe", "--from", "main", "--policy", str(policy))["id"]
        trace.rows[safe] = {n: "c" for n in trace.rows[0]}
        trace.guarded |= {change: ("change", False), safe: ("safe", False)}
        compare("replicated WAL retained", cli("status", "--retention")["recovery"]["wal_bytes"] > 0, True)
        users = ((dev, keep), (spare, keep), (temp, trial))
        for user, branch in users:
            access.admitted(dsn, user, branch, trace.rows[branch])
        access.outcomes(tracked, extended, (dev, spare))
        # Everything above is acknowledged by members 1 and 3 but not archived.
        stop(leader)
    compare("nothing archived", (root / f"store/zdb/database-v2/{database}/selected-v2").exists(), False)
    stop(two)
    leader, dsn, _ = attempt(stack, root, 2, 3, address, port)
    trace.verify_sql(dsn)
    for user, branch in users:
        access.admitted(dsn, user, branch, trace.rows[branch])
    access.outcomes(tracked, extended, (dev, spare))
    spent = cli("budget", "show", "dev")["spent"]
    compare("restricted work charged once", spent["rows"], 1)
    access.record("access", "revoke", "--credential", str(spare["id"]))
    access.locked_out(dsn, spare, f"branch:{keep}", "keep")
    access.admitted(dsn, dev, keep, trace.rows[keep])
    with HISTORY.connect(dsn, autocommit=True) as conn:
        conn.execute("INSERT INTO items VALUES (5,'a')")
        conn.execute("UPDATE items SET label='d' WHERE id=1")
    trace.rows[0].update({5: "a", 1: "d"})
    trace.verify_sql(dsn)
    stop(leader)

    promoted = operate("4", root / "2")
    trace.verify(promoted)
    trace.decide(promoted, 409, "DELETE", f"/branches/{trial}", request_id="drop-after-promotion")
    trace.decide(promoted, 200, "PATCH", f"/branches/{trial}", request_id="open", protected=False)
    trace.decide(promoted, 200, "DELETE", f"/branches/{trial}", request_id="retire")
    again = trace.decide(promoted, 201, "POST", "/branches", request_id="reuse", name="trial", source_branch_id=0)["id"]
    compare("fresh identity", again > trial, True)
    del trace.rows[trial]
    trace.rows[again] = dict(trace.rows[0])
    del trace.guarded[trial]
    trace.guarded[again] = ("trial", False)
    trace.verify(promoted)
    position = int(promoted("publish").removeprefix("published "))
    promoted.close()
    stop(three)
    for n in "123":
        shutil.rmtree(root / n)

    args = [*single["endpoint"](port), "--database-id", database]
    status = subprocess.check_output([binary, "status", "--profile", "ha_s3", *args], text=True, timeout=10)
    token = status.split("token=")[1].strip()
    compare("verified external point", status, f"profile=ha_s3 database={database} external={position} token={token}\n")
    HISTORY.position("external", position, database=database, token=token)
    target = root / "restored"
    target.mkdir(mode=0o700)
    compare("restored state", subprocess.check_output(
        [binary, "restore", *args, "--data-dir", target, "--token", token], text=True, timeout=10), f"restored {position}\n")
    HISTORY.position("restore", position, database=database, token=token)
    with single["running"](target, port) as (_, conn):
        trace.verify_sql(conn.info.dsn)
        access.admitted(conn.info.dsn, dev, keep, trace.rows[keep])
        access.locked_out(conn.info.dsn, spare, f"branch:{keep}", "keep")
        # The grant named the retired branch, not its successor's name.
        access.locked_out(conn.info.dsn, temp, f"branch:{trial}", "trial", f"branch:{again}")
        access.outcomes(tracked, extended, (dev,))
        compare("restored allowance", cli("budget", "show", "dev")["spent"]["rows"], 1)
    restored = operate("local", target / "db.v2")
    trace.verify(restored)
    restored.close()
    print(f"Resident ha_s3: {len(trace.decisions)} request outcomes, protection, spent work and index lookups "
          "matched the committed trace after promotion and disk loss.")
    print("Resident ha_s3: branch credentials, restricted management, revocation, an approval, a masked root and a "
          "tracked commit survived promotion and disk loss.")


def scenario(name, check):
    HISTORY.schedule = name
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        (root / "store/zdb").mkdir(parents=True)
        port, _ = stack.enter_context(s3["server"](root, writable=True))
        # A socket path in a removed directory would stop the next leader.
        for name in ("ZEROLITH_ADMIN_SOCKET", "ZEROLITH_STATE_DIR"):
            stack.callback(os.environ.pop, name, None)
        check(root, port, stack)


if __name__ == "__main__":
    with HISTORY.saved("ha-server"):
        scenario("failover", run)
        scenario("slow upload", partial(run, slow=True))
        scenario("live fork", live_fork)
        scenario("initialization", initialization)
        scenario("committed state", committed_state)
