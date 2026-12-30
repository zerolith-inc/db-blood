"""Observe committed cuts without opening the live writer or repairing either store."""
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from threading import Event

from harness.local import free_port
from harness.process import compare

server = runpy.run_path(str(Path(__file__).with_name("single_server.py")))
local, s3, endpoint = server["local"], server["s3"], server["endpoint"]


def snapshot(root):
    return {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in root.rglob("*") if p != root / "server.log"}


def report(data, committed, port=None, selected="none", external="none", tail=0, stable=True, degraded=False):
    profile = "local" if port is None else "single_s3"
    args = [sys.argv[1], "status", "--data-dir", data]
    if port is not None:
        args.extend(["--profile", profile, *endpoint(port)])
    if stable:
        before = snapshot(data.parent)
    run = subprocess.run(args, capture_output=True, text=True, timeout=10)
    if stable:
        compare("read-only", snapshot(data.parent) == before, True)
    if committed is None:
        compare("invalid local state", (run.returncode, run.stdout), (1, ""))
        return
    database = (data / "identity.v2").read_bytes()[5:21].hex()
    db = data / "db.v2"
    wal = next(db.glob("log2-*/wal.v2")).stat().st_size
    runs = sum(p.stat().st_size for p in db.glob("run2-*"))
    lag = committed - external if isinstance(external, int) else ("none" if port is None else "unknown")
    health = " archive=degraded" if degraded else ""
    expected = (f"profile={profile} database={database} committed={committed} "
                f"wal_bytes={wal} unconfirmed_bytes={tail} run_bytes={runs} "
                f"selected={selected} external={external} lag={lag}{health}\n")
    compare("status", (run.returncode, run.stdout), (int(external == "unavailable" or degraded), expected))


def replace(root, port, path, data=None):
    # Direct filesystem replacement can leave rclone serving stale lengths.
    # Inject faults through S3 and independently check the resulting GET.
    key = str(path.relative_to(root / "store/zdb"))
    if data is None:
        s3["request"](port, key, "DELETE", status=204)
        s3["request"](port, key, status=404)
    else:
        s3["request"](port, key, "PUT", data)
        compare(key, s3["request"](port, key)[0], data)


@contextmanager
def switch_on_get(root, port, selector, digest, replacement=None):
    # The relay has read the dependency from S3 but has not returned it yet.
    path = f"/zdb/database-v2/{selector.parent.name}/v2-{digest.hex()}"
    switched = False

    def respond(request, reply):
        nonlocal switched
        if request.command == "GET" and request.path == path and reply.status in (200, 206):
            replace(root, port, selector, replacement)
            switched = True
        return True

    with s3["forwarding"](port, respond) as relay:
        yield relay
    compare("selector switched before dependency reply", switched, True)


def interrupted_restore(root, port, selector, record, digest, target, replacement=None):
    target.mkdir(mode=0o700)
    before = target.stat().st_mtime_ns
    with switch_on_get(root, port, selector, digest, replacement) as relay:
        run = subprocess.run([sys.argv[1], "restore", *endpoint(relay), "--database-id",
                              selector.parent.name, "--data-dir", target, "--token", record[-32:].hex()],
                             capture_output=True, timeout=10)
    compare("selector changed during GET", selector.read_bytes() if selector.exists() else None, replacement)
    compare("stale restore", (run.returncode, run.stdout), (1, b""))
    compare("untouched target", (target.stat().st_mtime_ns, list(target.iterdir())), (before, []))


def upload_health(root, port):
    data, error = root / "health", root / "health.log"
    blocked = Event()
    rejected = []
    wait = server["wait_for"]

    def reject(path):
        if blocked.is_set():
            rejected.append(path)
            return True
        return False

    with s3["forwarding"](port, lambda request, reply: True, reject_put=reject) as relay, \
            error.open("wb") as out, server["running"](data, relay, stderr=out) as (_, conn):
        conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
        server["insert"](conn, 1)
        ident = (data / "identity.v2").read_bytes()[5:21].hex()
        selector = root / "store/zdb/database-v2" / ident / "selected-v2"
        scratch = data / "db.v2/.archive-v2"

        def published(n):
            return (selector.exists() and int.from_bytes(selector.read_bytes()[28:36], "little") == n
                    and not scratch.exists())

        wait(lambda: published(3), "initial archive")
        report(data, 3, relay, 3, 3)
        for n in (4, 5):
            failures = error.read_bytes().count(b"archive degraded")
            blocked.set()
            server["insert"](conn, n - 2)
            wait(lambda: error.read_bytes().count(b"archive degraded") > failures and rejected,
                 "no failed PUT")
            compare("preserved selection", int.from_bytes(selector.read_bytes()[28:36], "little"), n - 1)
            report(data, n, relay, n - 1, n - 1, stable=False, degraded=True)
            local["refused"](sys.argv[1], data, free_port(), "second writer")
            # The Linux status probe must leave both exclusive flocks intact.
            for directory in (data, data / "db.v2"):
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise AssertionError(("lost writer lock", directory))
                finally:
                    os.close(fd)
            if n == 4:
                blocked.clear()
                wait(lambda: published(4), "no retry")
                report(data, 4, relay, 4, 4)
                rejected.clear()
    report(data, 5, port, 4, 4)


def sql(root, port):
    data = root / "plain"
    with local["running"](sys.argv[1], data, free_port()) as (_, conn):
        conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
        server["insert"](conn, 1)
        conn.execute("BEGIN; UPDATE items SET label='private' WHERE id=1")
        report(data, 3)
        conn.execute("ROLLBACK")
        report(data, 3)
    report(data, None, port)
    data.chmod(0o755)
    report(data, None)
    data.chmod(0o700)
    wal = data / "db.v2/log2-0/wal.v2"
    header = wal.with_name("head.v2")
    head, saved = header.read_bytes(), wal.read_bytes()
    with local["running"](sys.argv[1], data, free_port()) as (_, conn):
        conn.execute("UPDATE items SET label='changed' WHERE id=1")
        report(data, 4)
    header.write_bytes(head)
    report(data, 3, tail=wal.stat().st_size - len(saved))
    wal.write_bytes(saved[:-1])
    report(data, None)

    data = root / "writer"
    wal = data / "db.v2/log2-0/wal.v2"

    def published(position):
        digest = sha256(wal.read_bytes()).digest()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if selector.exists():
                record = selector.read_bytes()
                if record[108:140] == digest:
                    compare("publication", int.from_bytes(record[28:36], "little"), position)
                    compare("token", sha256(record[:-32]).digest(), record[-32:])
                    return record
            time.sleep(.02)
        raise AssertionError(("missing publication", position))

    with server["running"](data, port) as (_, conn):
        database = (data / "identity.v2").read_bytes()[5:21].hex()
        prefix = "database-v2/" + database + "/"
        store = root / "store/zdb" / prefix
        selector = store / "selected-v2"
        conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
        server["insert"](conn, 1)
        prior = published(3)
        report(data, 3, port, 3, 3, stable=False)
    report(data, None)
    divergent = root / "divergent"
    shutil.copytree(data, divergent)
    offline = free_port()
    error = root / "offline.log"
    with error.open("wb") as out, server["running"](data, offline, stderr=out) as (_, conn):
        conn.execute("UPDATE items SET label='changed' WHERE id=1")
        server["wait_for"](lambda: b"archive degraded" in error.read_bytes(), "no offline failure")
        report(data, 4, offline, "unknown", "unavailable", stable=False, degraded=True)
    held = prefix + "v2-" + sha256(wal.read_bytes()).hexdigest()
    with s3["blocked_put"](port, True, held) as (relay, pending, resume):
        with server["running"](data, relay) as (proc, conn):
            if not pending.wait(5):
                raise AssertionError("missing WAL PUT")
            with local["free_descriptors"](proc, 2):
                server["insert"](conn, 2)
                report(data, 5, port, 3, 3)
            report(data, 5, port, 3, 3)
            proc.kill()
            proc.wait(timeout=5)
            resume.set()
    report(data, 5, port, 3, 3)
    with server["running"](data, port) as (_, conn):
        record = published(5)
        compare("updated", conn.execute("SELECT * FROM items ORDER BY id").fetchall(),
                [(1, "changed"), (2, "saved")])
    report(data, 5, port, 5, 5)
    with server["running"](divergent, offline) as (_, conn):
        conn.execute("UPDATE items SET label='different' WHERE id=1")
        server["insert"](conn, 2)
    report(divergent, 5, port, 5, "unavailable")
    replace(root, port, selector)
    report(data, 5, port, "unknown", "unavailable")
    wrong = bytearray(record[:-32])
    wrong[4] ^= 1
    replace(root, port, selector, wrong + sha256(wrong).digest())
    report(data, 5, port, "unknown", "unavailable")
    # A checksummed claim of an earlier position still references the full WAL.
    wrong = bytearray(record[:-32])
    wrong[28:36] = (4).to_bytes(8, "little")
    replace(root, port, selector, wrong + sha256(wrong).digest())
    report(data, 5, port, 4, "unavailable")
    replace(root, port, selector, record)
    args = [*endpoint(port), "--database-id", database]
    token = record[-32:].hex()
    for offset in (108, 44, 76):
        path = store / ("v2-" + record[offset:offset+32].hex())
        original = path.read_bytes()
        replace(root, port, path)
        compare("metadata only", subprocess.check_output(
            [sys.argv[1], "archive-status", *args], timeout=10, text=True), f"selected 5 {token}\n")
        report(data, 5, port, 5, "unavailable")
        replace(root, port, path, original[:-1] + bytes([original[-1] ^ 1]))
        report(data, 5, port, 5, "unavailable")
        replace(root, port, path, original)
    report(data, 5, port, 5, 5)

    with switch_on_get(root, port, selector, record[108:140]) as relay:
        report(data, 5, relay, 5, "unavailable", stable=False)
        compare("WAL read before selector loss", selector.exists(), False)

    replace(root, port, selector, prior)
    target = root / "retry"
    interrupted_restore(root, port, selector, prior, prior[108:140], target, record)
    compare("retry current selection", subprocess.check_output(
        [sys.argv[1], "restore", *args, "--data-dir", target, "--token", token],
        timeout=10, text=True), "restored 5\n")
    report(target, 5, port, 5, 5)


def interrupted_status(data, port):
    # Hold the token recheck after local and external checkpoint replay.
    # Account only this probe's writes, including writes to a tmpfs.
    pending, resume = Event(), Event()
    selectors = 0

    def hold(request, reply):
        nonlocal selectors
        if request.command == "GET" and request.path.endswith("/selected-v2") and reply.status == 200:
            selectors += 1
            if selectors == 2:
                pending.set()
                resume.wait(10)
                return False
        return True

    before = snapshot(data.parent)
    with s3["forwarding"](port, hold) as relay, subprocess.Popen(
            [sys.argv[1], "status", "--data-dir", data, "--profile", "single_s3", *endpoint(relay)]) as proc:
        try:
            compare("selector recheck", pending.wait(5), True)
            counters = dict(line.split(": ") for line in Path(f"/proc/{proc.pid}/io").read_text().splitlines())
        finally:
            proc.kill()
            proc.wait(timeout=5)
            resume.set()
    compare("unchanged after kill", snapshot(data.parent), before)
    compare("no status replay writes", (int(counters["wchar"]), int(counters["write_bytes"])), (0, 0))


def checkpoint(root, port):
    # The post-checkpoint WAL has two frames but represents database position 12.
    source = root / "checkpoint"
    source.mkdir()
    for action, expected in s3["fixture"]["cases"].items():
        output = subprocess.check_output([sys.argv[2], source, action, "-"], timeout=10, text=True)
        compare(action, output.splitlines(), expected)
        if action == "release":
            break
    output = subprocess.check_output([sys.argv[2], source, "publish", "-", str(port), "-"],
                                     timeout=10, text=True)
    database = "02" * 16
    data = root / "restored"
    store = root / "store/zdb/database-v2" / database
    selector = store / "selected-v2"
    record = selector.read_bytes()
    # The final run digest immediately precedes the selector token.
    interrupted_restore(root, port, selector, record, record[-64:-32], data)
    replace(root, port, selector, record)
    command = [sys.argv[1], "restore", *endpoint(port), "--database-id", database,
               "--data-dir", data, "--token", output.split()[2]]
    compare("restore", subprocess.check_output(command, timeout=10, text=True), "restored 12\n")
    report(data, 12, port, 12, 12)
    interrupted_status(data, port)
    report(data, 12, port, 12, 12)
    # Status must apply the same journal checks as restart without
    # reclaiming a numbered verification directory or repairing damage.
    journal = data / "db.v2"
    scratch = journal / ".verify-1"
    scratch.mkdir()
    (scratch / "user").write_bytes(b"keep")
    report(data, 12, port, 12, 12)
    malformed = journal / ".verify-01"
    scratch.rename(malformed)
    report(data, None, port)
    malformed.rename(scratch)
    local_run = next(journal.glob("run2-*"))
    original = local_run.read_bytes()
    local_run.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    report(data, None, port)
    local_run.write_bytes(original)
    report(data, 12, port, 12, 12)
    run = store / ("v2-" + record[140:172].hex())
    original = run.read_bytes()
    replace(root, port, run)
    report(data, 12, port, 12, "unavailable")
    replace(root, port, run, original[:-1])
    report(data, 12, port, 12, "unavailable")
    replace(root, port, run, original)
    subprocess.run([sys.argv[2], data / "db.v2", "collect-again", "-"], check=True,
                   timeout=10, capture_output=True)
    report(data, 13, port, 12, 12)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        local["configure"](base)
        root = base / "case"
        (root / "store/zdb").mkdir(parents=True)
        with s3["server"](root, writable=True) as (port, _):
            upload_health(root, port)
            sql(root, port)
            checkpoint(root, port)
    print("Status: live SQL, unconfirmed WAL, interrupted PUT, lag, retry, divergence and missing dependencies.")
