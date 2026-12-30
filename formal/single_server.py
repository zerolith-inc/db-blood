"""Single-writer SQL, delayed S3 publication and explicit disaster restore."""
from contextlib import contextmanager
from functools import partial
from hashlib import sha256
from pathlib import Path
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Timer
import time
from urllib.parse import parse_qs, urlsplit

import psycopg

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from client_history import History
from harness.local import free_port
from harness.process import compare
from harness.sql import local_dsn

workspace = runpy.run_path(str(HERE / "local_workspace.py"))
local = workspace["local"]
s3 = runpy.run_path(str(HERE / "s3_restore.py"))
if "binary" not in globals():
    binary = sys.argv[1]
api = workspace["api"]
cli = partial(workspace["cli"], executable=binary)
HISTORY = History()


def point(selected):
    """Read a complete selector. The disposable server replaces it in place."""
    record = selected.read_bytes() if selected.exists() else b""
    if len(record) < 140 or sha256(record[:-32]).digest() != record[-32:]:
        return None, None
    return int.from_bytes(record[28:36], "little"), record[-32:].hex()


def record_point(selected, expected=None):
    wait_for(lambda: point(selected)[0] is not None, "no complete selector")
    position, token = point(selected)
    if expected is not None:
        compare("verified selector position", position, expected)
    HISTORY.position("selector", position, database=selected.parent.name, token=token)


def query(conn, sql, results, state="IDLE"):
    with HISTORY.call("sql", session=conn.session, port=conn.info.port, sql=sql, expected=results):
        local["query"](conn, sql, results, state)


def model(root):
    shutil.copy(HERE / "SingleServer.tla", root)
    for fault in ("none", "early", "rewind", "drop", "surplus", "stale"):
        (root / "SingleServer.cfg").write_text(
            f'INIT Init\nNEXT Next\nINVARIANT Boundary Cases\nCONSTANT Fault = "{fault}"\n')
        run = subprocess.run(["tlc", "-workers", "1", "SingleServer"], cwd=root,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        if fault == "none":
            if run.returncode or "No error has been found." not in run.stdout:
                raise AssertionError(run.stdout)
            compare("restore coverage", set(re.findall(
                r'^<<"restored", (TRUE|FALSE), (\d+)>>$', run.stdout, re.M)),
                {("TRUE", "1"), ("TRUE", "3"), ("FALSE", "1"), ("FALSE", "2"), ("FALSE", "3")})
            compare("late publication", '<<"refused", 1, 2>>' in run.stdout, True)
        elif not run.returncode or "Invariant Boundary is violated." not in run.stdout:
            raise AssertionError((fault, run.stdout))
    print("SingleServer: verified disk and selector cuts, rejected five faulty schedules.", flush=True)


def endpoint(port):
    return ["--s3-port", str(port), "--bucket", "zdb"]


def command(data, port, remote):
    return local["command"](binary, data, port) + ["--profile", "single_s3", *endpoint(remote)]


@contextmanager
def running(data, remote, *, stderr=None, **extra_env):
    port = free_port()
    dsn = local_dsn(local["HOST"], port)
    with subprocess.Popen(command(data, port, remote), env=local["server_env"]() | extra_env, stderr=stderr) as proc:
        watchdog = Timer(25, proc.kill)
        watchdog.start()
        try:
            deadline = time.monotonic() + 10
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    conn = HISTORY.connect(dsn, autocommit=True)
                except psycopg.OperationalError:
                    time.sleep(0.03)
                    continue
                with conn:
                    yield proc, conn
                return
            raise AssertionError(("single_s3 startup", proc.poll()))
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()


def sql_rows(conn, count):
    compare("SQL rows", conn.execute("SELECT * FROM items ORDER BY id").fetchall(),
            [(n, "saved") for n in range(1, count + 1)])


def insert(conn, n):
    conn.execute(f"INSERT INTO items VALUES ({n},'saved')")


def reject(args):
    run = subprocess.run(args, timeout=10, capture_output=True)
    compare(("refused", args), run.returncode, 1)


def bootstrap(root, port):
    data = root / "bootstrap"
    data.mkdir(mode=0o700)
    bucket = root / "store/zdb"

    def refuse(remote, name="zdb"):
        args = command(data, free_port(), remote)
        args[-1] = name
        with subprocess.Popen(args, env=local["server_env"](), stderr=subprocess.PIPE) as proc:
            try:
                wait_for(lambda: proc.poll() is not None or any(data.iterdir()), "startup hung")
                compare(("empty on refusal", name), list(data.iterdir()), [])
                compare("startup rejected", proc.returncode, 1)
                compare("no writer announced", b"single_s3 database" in proc.stderr.read(), False)
            finally:
                if proc.poll() is None:
                    proc.kill()

    refuse(port, "missing")
    refuse(free_port())
    denied = []
    with s3["forwarding"](port, lambda req, reply: True,
                          reject_put=lambda path: denied.append(path) or True) as relay:
        refuse(relay)
    compare("attempted immutable PUT", len(denied), 1)

    # The database ID is generated under the writer lock. Occupy that exact
    # prefix on the real endpoint before delivering the listing to the writer.
    occupied = []

    def collide(req, reply):
        query = urlsplit(req.path).query
        prefix, = parse_qs(query)["prefix"]
        occupied.append(prefix + "selected-v2")
        s3["request"](port, occupied[-1], "PUT", b"foreign")
        listing, _ = s3["request"](port, "?" + query)
        req.send_response_only(200)
        req.send_header("Content-Length", str(len(listing)))
        req.end_headers()
        req.wfile.write(listing)
        return False

    with s3["forwarding"](port, collide) as relay:
        refuse(relay)
    foreign, = occupied
    compare("occupied prefix preserved", s3["request"](port, foreign)[0], b"foreign")

    for fault in ("PUT", "GET"):
        lost = []

        def interrupt(req, reply):
            if req.command == fault and "/v2-" in req.path:
                lost.append((req.path.removeprefix("/zdb/"), reply.status))
                return False
            return True

        with s3["forwarding"](port, interrupt) as relay:
            refuse(relay)
        (key, status), = lost
        compare("lost successful response", status, 200)
        compare("empty WAL key", Path(key).name, "v2-" + sha256(b"").hexdigest())
        compare("unselected WAL", s3["request"](port, key)[0], b"")
        compare("no selector", list((bucket / key).parent.iterdir()), [bucket / key])

    with running(data, port) as (_, conn):
        ident = (data / "identity.v2").read_bytes()[5:21].hex()
        compare("new prefix", ident != Path(key).parent.name, True)
        conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
        insert(conn, 1)
    # The writer has exited. Record its durable local head, archived or not.
    head = (data / "db.v2/log2-0/head.v2").read_bytes()
    HISTORY.position("local", int.from_bytes(head[36:44], "little"), database=ident)
    with running(data, free_port()) as (_, conn):
        sql_rows(conn, 1)
    compare("other database preserved", s3["request"](port, foreign)[0], b"foreign")
    print("Resident single_s3: refused unavailable or occupied storage, retried and reopened offline.")


def descriptor_pressure(root, port, free):
    data = root / f"pressure-{free}"
    first, fail = Event(), Event()
    # Pause the selector retry and the first GET installing the scratch replay.
    stops = [(Event(), Event()) for _ in range(2)]

    def respond(request, reply):
        selector = request.path.endswith("/selected-v2")
        # Only stall replay after failing the initial selector read. Bootstrap
        # and namespace checks also issue GETs before this point.
        if request.command != "GET" or not (selector or (first.is_set() and "/v2-" in request.path)):
            return True
        if selector and not first.is_set():
            first.set()
            if not fail.wait(10):
                return False
            request.send_response_only(503)
            request.send_header("Content-Length", "0")
            request.end_headers()
            return False
        pending, resume = stops[0 if selector else 1]
        pending.set()
        return resume.wait(10)

    log = root / f"pressure-{free}.log"
    with log.open("wb") as out, s3["forwarding"](port, respond) as relay, \
            running(data, relay, stderr=out) as (proc, holder):
        with HISTORY.connect(holder.info.dsn, autocommit=True) as waiter:
            holder.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
            if not first.wait(3):
                raise AssertionError("missing initial selector GET")
            # Observe failure before returning any capacity. The SQL owner
            # may need to retry removing its pin after the limit is restored.
            with local["free_descriptors"](proc, 0 if free == 2 else free):
                fail.set()
                deadline = time.monotonic() + 3
                while b"archive degraded" not in log.read_bytes():
                    if time.monotonic() >= deadline:
                        raise AssertionError(("missing archive failure", log.read_text()))
                    time.sleep(0.01)
            if free != 2:
                compare("initial pin released", (data / "db.v2/.archive-v2").exists(), False)
            ident = (data / "identity.v2").read_bytes()[5:21].hex()
            key = f"database-v2/{ident}/selected-v2"
            selected = root / "store/zdb" / key
            try:
                with local["free_descriptors"](proc, free):
                    holder.execute("INSERT INTO items VALUES (1,'固')")
                    for index, (pending, resume) in enumerate(stops):
                        if not pending.wait(4):
                            raise AssertionError(("missing held GET", free, index))
                        start = time.monotonic()
                        if index == 0:
                            holder.execute("INSERT INTO items VALUES (2,'keep')")
                        local["cancel_waiter"](holder, waiter)
                        compare("no premature publication", selected.exists(), False)
                        if time.monotonic() - start >= 4:
                            raise AssertionError(("SQL waited for S3", free, index))
                        resume.set()
                    digest = sha256((data / "db.v2/log2-0/wal.v2").read_bytes()).digest()
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline:
                        # The disposable server replaces files in place. Poll its
                        # disk so a GET never races an unfinished write.
                        if selected.exists() and selected.read_bytes()[108:140] == digest:
                            break
                        time.sleep(0.03)
                    else:
                        raise AssertionError(("missing publication after retry", free))
                    record_point(selected)
            finally:
                for _, resume in stops:
                    resume.set()
    with running(data, free_port()) as (_, conn):
        query(conn, local["client"]["SELECT"], [local["ITEMS"]])


def wait_for(check, failure, timeout=6):
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() >= deadline:
            raise AssertionError(failure)
        time.sleep(0.02)


def limited_store(root, name):
    """Return a data directory, its environment and a setter for its reported free space."""
    data, sample, shim = root / name, root / f"{name}.free", root / f"{name}.so"
    subprocess.run([os.environ["BLOOD_CC"], "-shared", "-fPIC", HERE / "durable_space.c",
                    "-o", shim], check=True)

    def capacity(blocks=65536, files=65536, unit=4096):
        staging = sample.with_suffix(".tmp")
        staging.write_text(f"{blocks} {files} {unit}")
        staging.replace(sample)

    return data, dict(LD_PRELOAD=str(shim), TEST_SPACE=str(sample), TEST_JOURNAL=str(data / "db.v2")), capacity


def managed_space(root, port):
    """Refuse administrator work and new execution time on a full disk, then accept the retry."""
    data, env, capacity = limited_store(root, "managed")
    state = root / "managed-state"
    state.mkdir(mode=0o700)
    settings = dict(ZEROLITH_ADMIN_SOCKET=str(root / "managed.sock"), ZEROLITH_STATE_DIR=str(state))
    os.environ.update(settings)
    capacity()
    try:
        with running(data, port, **env) as (proc, conn):
            conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
            insert(conn, 1)
            base = "/v1/databases/" + api("GET", "/v1/context", 200)["database"]
            cli("budget", "set", "postgres", "--execution-ms", "60000")
            conn.execute("BEGIN")
            tracked = conn.execute("SELECT zerolith.track_transaction()").fetchone()[0]
            insert(conn, 2)
            cli("branch", "create", "brief", "--from", "main", "--ttl", "2")
            capacity(0)
            # One durable grant can cover several short statements first.
            for _ in range(200):
                try:
                    conn.execute("SELECT id FROM items")
                except psycopg.Error as error:
                    compare("no space for execution time", error.sqlstate, "53100")
                    break
            else:
                raise AssertionError("unbounded execution time on a full disk")
            query(conn, "ROLLBACK", [{"tag": "ROLLBACK"}])
            compare("lost rollback evidence", cli("transaction", "show", tracked)["status"], "unknown")
            request = dict(request_id="full", name="later", source_branch_id=0)
            compare("management refusal", api("POST", base + "/branches", 503, request),
                    dict(code="unavailable", request_id="full", retry="same_request_id"))
            api("GET", base + "/requests/full", 404)
            cli("budget", "show", "postgres")
            # The expired branch closes at once. Its retirement waits for space.
            wait_for(lambda: [r["name"] for r in cli("branch", "list")["branches"]] == ["main"], "branch outlived its TTL")
            version = cli("status", "--retention")["version"]
            time.sleep(1.5)
            compare("server survived failed cleanup", proc.poll(), None)
            # A history read moves the durable retention bound, so it waits too.
            compare("history refusal", cli("history", error="unavailable"), dict(code="unavailable", retry="retry"))
            compare("no retirement yet", cli("status", "--retention")["version"], version)
            capacity()
            compare("retry after space returns", api("POST", base + "/branches", 201, request)["request_id"], "full")
            sql_rows(conn, 1)
            wait_for(lambda: "expire" in {r["operation"] for r in cli("history")["activity"]}, "no retirement after space returned")
            # The archive resumes past every decision made after space returned.
            ident = (data / "identity.v2").read_bytes()[5:21].hex()
            selector = root / "store/zdb/database-v2" / ident / "selected-v2"
            final = cli("history")["activity"][-1]["version"]
            wait_for(lambda: (point(selector)[0] or 0) >= final, "archive did not pass the retirement")
            record_point(selector)
    finally:
        for name in settings:
            del os.environ[name]
    print("Resident single_s3: management, execution time, rollback and expiry on a full disk.", flush=True)


def durable_space(root, port):
    data, env, capacity = limited_store(root, "space")
    journal = data / "db.v2"
    log = journal / "log2-0"
    wal = log / "wal.v2"

    def durable():
        return {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                for p in data.rglob("*") if ".archive-v2" not in p.parts and p.is_file()}

    def probe(remote=port):
        return subprocess.run([binary, "status", "--data-dir", data, "--profile", "single_s3",
                               *endpoint(remote)], text=True, capture_output=True, timeout=10)

    def limit(expected, remote=port):
        status = probe(remote)
        fields = [f for f in status.stdout.split() if f.startswith("limit=")]
        compare("limiting resource", (status.returncode, fields), (1, ["limit=" + expected]))

    def caught_up():
        return selector.exists() and selector.read_bytes()[108:140] == sha256(wal.read_bytes()).digest()

    capacity()
    with running(data, port, **env) as (_, conn):
        conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
        insert(conn, 1)
        ident = (data / "identity.v2").read_bytes()[5:21].hex()
        selector = root / "store/zdb/database-v2" / ident / "selected-v2"
        wait_for(caught_up, "initial archive")
        record_point(selector)
        previous = selector.read_bytes()

    failures = 0
    online = Event()

    def outage(request, reply):
        nonlocal failures
        if online.is_set():
            return True
        request.send_response_only(503)
        request.send_header("Content-Length", "0")
        request.end_headers()
        failures += 1
        return False

    refused = [{"error": "53100"}]
    write = "INSERT INTO items VALUES (3,'saved')"
    with s3["forwarding"](port, outage) as relay:
        with running(data, relay, **env) as (_, conn):
            wait_for(lambda: failures >= 2, "no repeated S3 failure")
            insert(conn, 2)
            sql_rows(conn, 2)
            before = durable()
            conn.execute("BEGIN")
            insert(conn, 3)
            capacity(0)
            query(conn, "COMMIT", refused)
            limit("blocks")
            sql_rows(conn, 2)
            # 8 MiB recovery floor, two five-block images (two directories,
            # selector, head and one WAL block each), receipt, append and head.
            compare("single WAL block", 0 < wal.stat().st_size < 2048, True)
            capacity(2048 + 10 + 1 + 1)
            query(conn, write, refused)
            limit("blocks")
            # The pin is smaller than the refused append. Even a successful
            # retry must leave the last foreground refusal visible.
            attempts = failures
            wait_for(lambda: failures >= attempts + 2, "no smaller pin retry")
            limit("blocks")
            capacity(files=0)
            query(conn, "BEGIN; CREATE TABLE denied(id bigint)", [{"tag": "BEGIN"}, *refused], "INERROR")
            limit("inodes")
            query(conn, "ROLLBACK", [{"tag": "ROLLBACK"}])
            # The extended protocol commits an implicit transaction at Sync.
            result = conn.pgconn.exec_params(write.encode(), [])
            compare("Sync refusal", result.error_field(psycopg.pq.DiagnosticField.SQLSTATE), b"53100")
            for blocks, files, unit in [("unknown", 1, 4096), (65536, 65536, 0),
                                        (2**64 - 1, 65536, 4096), (65536, 2**64 - 1, 4096)]:
                capacity(blocks, files, unit)
                query(conn, write, refused)
                limit("sample", relay)
            sql_rows(conn, 2)
            compare("no WAL, head, OID or selector change", durable(), before)
            compare("preserved external cut", selector.read_bytes(), previous)
            capacity(0)
        # Recovery must not depend on making a new pin. Observe an actual
        # retry interval without permitting even a selector GET under pressure.
        stopped = failures
        error = root / "space.log"
        with error.open("wb") as out, running(data, relay, stderr=out, **env) as (_, conn):
            # No foreground admission attempt can supply a reason here.
            sql_rows(conn, 2)
            for reason, blocks, files in [("blocks", 0, 65536), ("inodes", 65536, 0), ("sample", "unknown", 1)]:
                capacity(blocks, files)
                attempts = error.read_bytes().count(b"archive degraded")
                wait_for(lambda: error.read_bytes().count(b"archive degraded") >= attempts + 2, "no pin retry")
                status = probe()
                compare("pin pressure during reads", (status.returncode, status.stdout.split()[-5:]),
                        (1, ["selected=3", "external=3", "lag=1", "archive=degraded", "limit=" + reason]))
            compare("no transfer before pin", failures, stopped)
            compare("read-only restart", durable(), before)
            capacity()
            wait_for(lambda: failures > stopped, "no transfer after pin retry")
            status = probe()
            compare("pin limit cleared", (status.returncode, status.stdout.split()[-2:]),
                    (1, ["lag=1", "archive=degraded"]))
        capacity(0)
        stopped = failures
        with error.open("wb") as out, running(data, relay, stderr=out, **env) as (_, conn):
            sql_rows(conn, 2)
            query(conn, write, refused)
            wait_for(lambda: error.read_bytes().count(b"archive degraded") >= 2, "no pin retry")
            limit("blocks")
            compare("no transfer under pressure", failures, stopped)
            compare("no scratch", (journal / ".archive-v2").exists(), False)
            compare("offline restart", durable(), before)
            capacity()
            insert(conn, 3)
            sql_rows(conn, 3)
            wait_for(lambda: failures > stopped, "no pin after foreground admission")
            compare("still offline", selector.read_bytes(), previous)
            status = probe()
            compare("admitted with archive still offline", (status.returncode, status.stdout.split()[-2:]),
                    (1, ["lag=2", "archive=degraded"]))
            online.set()
            wait_for(caught_up, "archive did not catch up after pressure")
            record_point(selector)
    with running(data, free_port()) as (_, conn):
        sql_rows(conn, 3)
    print("Resident single_s3: durable space, offline reads, rollback, restart and catch-up.", flush=True)


def throttle(uploads, started=None):
    def read_body(source, length):
        if length < 8 * 1024 * 1024:
            return source.read(length)
        start = time.monotonic()
        body = bytearray()
        while len(body) < length:
            chunk = source.read(min(131072, length - len(body)))
            if not chunk:
                return b""
            body.extend(chunk)
            if started is not None and len(body) == len(chunk):
                started.set()
            time.sleep(0.1)
        uploads.append(time.monotonic() - start)
        return body
    return read_body


def transfer_progress(root, port):
    data, log = root / "slow", root / "slow.log"
    uploads, started = [], Event()
    with log.open("wb") as out, s3["forwarding"](port, lambda *_: True, read_body=throttle(uploads, started)) as relay, \
            running(data, relay, stderr=out) as (proc, conn):
        conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
        conn.execute(f"INSERT INTO items VALUES (1,'{'x' * (8 * 1024 * 1024)}')")
        database = (data / "identity.v2").read_bytes()[5:21].hex()
        selected = root / f"store/zdb/database-v2/{database}/selected-v2"
        deadline = time.monotonic() + 15
        while point(selected)[0] != 3:
            if b"archive degraded" in log.read_bytes() or time.monotonic() >= deadline:
                raise AssertionError(("active upload did not progress", log.read_text()))
            time.sleep(0.05)
        record_point(selected, 3)
        compare("one slow WAL PUT", len(uploads) == 1 and uploads[0] > 5, True)
        started.clear()
        insert(conn, 2)
        if not started.wait(4):
            raise AssertionError("no second slow WAL PUT")
        proc.terminate()
        compare("shutdown during active upload", proc.wait(timeout=1), 0)

    # A buffering gateway can have the whole request before the upstream
    # store starts receiving it. Delay the reply beyond the stall timeout.
    buffered = []

    def forward(request, reply):
        if int(request.headers.get("Content-Length", 0)) >= 8 * 1024 * 1024:
            buffered.append(request.path)
            time.sleep(7)
        return True

    with s3["forwarding"](port, forward) as relay, running(data, relay) as (_, conn):
        compare("restart after cancellation", conn.execute("SELECT id FROM items ORDER BY id").fetchall(),
                [(1,), (2,)])
        wait_for(lambda: point(selected)[0] == 4, "buffered upload did not publish", timeout=15)
        record_point(selected, 4)
        compare("one buffered WAL PUT", len(buffered), 1)

    stalled, release = Event(), Event()

    def stall(request, reply):
        stalled.set()
        release.wait(12)
        return False

    with s3["forwarding"](port, stall) as relay, running(data, relay) as (proc, conn):
        try:
            if not stalled.wait(3):
                raise AssertionError("no archive request to stall")
            insert(conn, 3)
            proc.terminate()
            compare("shutdown during stalled S3", proc.wait(timeout=1), 0)
        finally:
            release.set()
    print("Resident single_s3: slow WAL PUT completed and stalled S3 did not block shutdown.")


def check(root, port):
    data = root / "source"
    local["configure"](root)
    HISTORY.schedule = "bootstrap"
    bootstrap(root, port)
    HISTORY.schedule = "transfer_progress"
    transfer_progress(root, port)
    HISTORY.schedule = "durable_space"
    durable_space(root, port)
    HISTORY.schedule = "managed_space"
    managed_space(root, port)
    for free in (3, 2, 4):
        HISTORY.schedule = f"descriptor_pressure {free}"
        descriptor_pressure(root, port, free)
    print("Resident single_s3: retry, replay, cancellation and commits with 2–4 free descriptors.", flush=True)
    HISTORY.schedule = "restore"
    plain = root / "local"
    with local["running"](binary, plain, free_port()) as (_, conn):
        conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
        insert(conn, 1)
        sql_rows(conn, 1)
    print("Default local SQL accepted.", flush=True)
    log = data / "db.v2/log2-0"
    wal = log / "wal.v2"

    def selected():
        return s3["request"](port, key)[0]

    def catch_up():
        # No rotations or clock-only records in this workload. Independently
        # compare the durable frame count and full WAL to the S3 selector.
        position = int.from_bytes((log / "head.v2").read_bytes()[36:44], "little")
        digest = sha256(wal.read_bytes()).digest()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            stored = root / "store/zdb" / key
            if stored.is_file() and stored.read_bytes()[108:140] == digest:
                record = selected()
                if record[108:140] == digest:
                    compare("selector", record[:20], b"ZAP2" + ident[5:21])
                    compare("committed position", int.from_bytes(record[28:36], "little"), position)
                    compare("selector checksum", sha256(record[:-32]).digest(), record[-32:])
                    token = record[-32:].hex()
                    compare("reported cut", subprocess.check_output(status, timeout=10, text=True),
                            f"selected {position} {token}\n")
                    HISTORY.position("selector", position, database=database, token=token, wal_sha256=digest.hex())
                    return position, token
            time.sleep(0.03)
        raise AssertionError(("never published WAL", position, digest.hex()))

    with running(data, port) as (_, conn):
        ident = (data / "identity.v2").read_bytes()
        compare("profile", ident[:5], b"ZID2\1")
        database = ident[5:21].hex()
        prefix = f"database-v2/{database}/"
        key = prefix + "selected-v2"
        args = [*endpoint(port), "--database-id", database]
        status = [binary, "archive-status", *args]
        reject(command(plain, free_port(), port))
        reject(command(data, free_port(), port))
        local_id = (plain / "identity.v2").read_bytes()[5:21].hex()
        reject([*status[:-1], local_id])
        conn.execute("CREATE TABLE items(id bigint PRIMARY KEY, label text)")
        insert(conn, 1)
        first, stale = catch_up()
        prior = selected()
    reject(local["command"](binary, data, free_port()))
    with running(data, free_port()) as (_, conn):
        sql_rows(conn, 1)
        insert(conn, 2)
        sql_rows(conn, 2)
    held = prefix + "v2-" + sha256(wal.read_bytes()).hexdigest()
    with s3["blocked_put"](port, True, held) as (relay, pending, resume):
        with running(data, relay) as (proc, conn):
            if not pending.wait(5):
                raise AssertionError("No pinned WAL PUT")
            start = time.monotonic()
            conn.execute("BEGIN; INSERT INTO items VALUES (99,'aborted'); ROLLBACK")
            insert(conn, 3)
            sql_rows(conn, 3)
            compare("prior selector during transfer", selected(), prior)
            if time.monotonic() - start >= 4:
                raise AssertionError("SQL waited for the 5s S3 timeout")
            proc.kill()
            proc.wait(timeout=5)
            resume.set()
    with running(data, free_port()) as (_, conn):
        sql_rows(conn, 3)
        compare("interrupted publication", selected(), prior)
    held = prefix + "v2-" + sha256(wal.read_bytes()).hexdigest()
    with s3["blocked_put"](port, False, held) as (relay, pending, resume):
        with running(data, relay) as (_, conn):
            if not pending.wait(5):
                raise AssertionError("No retry after offline recovery")
            insert(conn, 4)
            sql_rows(conn, 4)
            compare("still pinned", selected(), prior)
            resume.set()
            position, token = catch_up()
            compare("commit only", position, first + 3)
    with running(data, free_port()) as (_, conn):
        insert(conn, 5)
        sql_rows(conn, 5)
    shutil.rmtree(data)
    target = root / "restored"
    target.mkdir(mode=0o700)
    restore = [binary, "restore", *args, "--data-dir", target, "--token", token]
    reject([*restore[:-1], stale])
    other = f"{int(database, 16) ^ 1:032x}"
    reject([other if x == database else x for x in restore])
    record = selected()
    for missing in (key, prefix + "v2-" + record[108:140].hex()):
        path = root / "store/zdb" / missing
        original = path.read_bytes()
        path.unlink()
        if missing == key:
            reject(status)
        reject(restore)
        compare("unpublished", list(target.iterdir()), [])
        path.write_bytes(original)
    compare("reported restore", subprocess.check_output(restore, timeout=10, text=True),
            f"restored {position}\n")
    HISTORY.position("restore", position, database=database, token=token)
    reject(restore)
    compare("restored identity", (target / "identity.v2").read_bytes(), ident)
    with running(target, port) as (proc, conn):
        sql_rows(conn, 4)
        insert(conn, 6)
        log = target / "db.v2/log2-0"
        wal = log / "wal.v2"
        compare("restored publication", catch_up()[0], position + 1)
        proc.terminate()
        compare("shutdown", proc.wait(timeout=10), 0)
    with running(target, port) as (_, conn):
        compare("post-restore restart", conn.execute("SELECT * FROM items ORDER BY id").fetchall(),
                [(n, "saved") for n in (1, 2, 3, 4, 6)])
    print("Resident single_s3: delayed PUT, rollback, offline restart, retry, exact restore, new commit.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        model(root)
        (root / "store/zdb").mkdir(parents=True)
        with s3["server"](root, writable=True) as (port, _), HISTORY.saved("single-server"):
            s3["conditions"](port)
            check(root, port)
