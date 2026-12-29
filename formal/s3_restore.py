"""Publish and restore a verified journal from a disposable path-style S3 endpoint."""
import hashlib
import json
import os
import re
import runpy
import select
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit

from harness.process import paused

fixture = runpy.run_path(str(Path(__file__).with_name("archive_restore.py")))
HEAD, WAL, compare = (fixture[name] for name in ("HEAD", "WAL", "compare"))


@contextmanager
def server(root, writable=False):
    log = root / "server.log"
    with log.open("wb") as out, subprocess.Popen(
        ["rclone", "serve", "s3", root / "store", "--config", "/dev/null",
         "--addr", "127.0.0.1:0", *(() if writable else ("--read-only",)), "-vv"],
        env={"PATH": os.environ["PATH"], "HOME": str(root)},
        stdout=out, stderr=subprocess.STDOUT,
    ) as child:
        try:
            deadline = time.monotonic() + 10
            while child.poll() is None and time.monotonic() < deadline:
                match = re.search(r"Starting s3 server on \[http://127\.0\.0\.1:(\d+)/\]", log.read_text())
                if match:
                    yield int(match[1]), log
                    return
                time.sleep(0.02)
            raise AssertionError(log.read_text())
        finally:
            child.terminate()
            child.wait(timeout=10)


def gets(log):
    return re.findall(r"serve s3: GET OBJECT Bucket: zdb Object: (\S+)", log.read_text())


def check_reads(observed, required):
    compare("S3 GETs", sorted(observed), sorted(required))


def verify_fixture(port, log, objects, missing):
    # Check the independent HTTP observations before counting the candidate's GETs.
    start = len(gets(log))
    for key, expected in objects.items():
        body, _ = request(port, key, status=404 if key == missing else 200)
        if key == missing:
            compare("S3 error", b"<Code>NoSuchKey</Code>" in body, True)
        else:
            compare(key, body, expected)
    observed = gets(log)[start:]
    check_reads(observed, objects)
    try:
        check_reads(observed[:-1], objects)
    except AssertionError as error:
        compare("missing GET", error.args[0][0], "S3 GETs")
    else:
        raise AssertionError("accepted missing GET")


def scenario(root):
    files, points = fixture["archive"](root / "source")
    head, end = points[12]
    local = root / "local"
    prefix = local / "database-v2/db-2"
    refs = [(str(path.relative_to(local)), digest)
            for path, digest in fixture["publication"](prefix, files, points[12])]
    # The transport accepts simple path segments without dot characters.
    for path in list(prefix.rglob("*")):
        if path.is_file():
            path.rename(path.with_name(path.name.replace(".", "-")))
    refs = [(key.replace(".", "-"), digest) for key, digest in refs]
    # Leave valid local copies in the probe's working directory even for
    # failing keys. A filesystem fallback would incorrectly restore them.
    run, wal = refs[3][0], refs[2][0]
    prefix_key = str(Path(run).parent) + "/run2-"
    missing, short, excess = run + "-missing", wal + "-short", run + "-excess"
    objects = {key: (local / key).read_bytes() for key, _ in refs}
    for key, original in [(missing, run), (short, wal), (excess, run)]:
        (local / key).write_bytes(objects[original])
    objects[short] = files[WAL][:end - 1]
    objects[excess] = objects[run] + b"!"
    for key, data in objects.items():
        path = root / "store/zdb" / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def restore(label, replace=None, fault=None):
        target = root / label
        target.mkdir(mode=0o700)
        selected = [((replace or {}).get(key, key), digest) for key, digest in refs]
        command = fixture["request"](target, selected, 12, end)
        command[:4] = [Path(sys.argv[1]).resolve(), target, "s3", str(port)]
        start = len(gets(log))
        reject = replace or fault or label == "offline"
        intervals, runs = [], []

        def observe(request, reply):
            key = request.path.removeprefix("/zdb/")
            if key.startswith(prefix_key):
                runs.append((key, request.headers.get("Range"), reply.status))
            if key != wal:
                return True
            intervals.append((request.headers.get("Range"), reply.status))
            # Keep the actual bytes intact so a digest check alone would pass.
            if fault == "ignored":
                reply.status = 200
            elif fault == "shifted":
                reply.headers.replace_header("Content-Range", f"bytes 1-{end}/{len(files[WAL])}")
            elif fault == "extent":
                reply.headers.replace_header("Content-Range", f"bytes 0-{end - 1}/{end - 1}")
            elif fault == "changed" and len(intervals) > 1:
                reply.headers.replace_header("ETag", '"other"')
            return True

        with (nullcontext(port) if label == "offline" else forwarding(port, observe)) as relay:
            command[3] = str(relay)
            result = subprocess.run(command, cwd=local if reject else root,
                                    text=True, capture_output=True, timeout=10)
        observed = gets(log)[start:]
        if reject:
            compare(label, (result.returncode, result.stdout), (1, "refused\n"))
            compare("untouched destination", list(target.iterdir()), [])
            if fault:
                compare("fault reached", len(intervals), 2 if fault == "changed" else 1)
            if replace:
                compare(label, list(replace.values())[0] in observed, True)
            return
        compare(label, (result.returncode, result.stdout), (0, "restored 12\n"))
        # This fixture has one surplus frame with one change. Its payload
        # and footer must not be requested or installed.
        compare("WAL reads", intervals,
                [(f"bytes=0-{end - 1}", 206), (f"bytes={end}-{end + 67}", 206)])
        compare("run reads", runs, [(key, f"bytes=0-{len(objects[key]) - 1}", 206) for key, _ in refs[3:]])
        check_reads(observed, [key for key, _ in refs] + [wal])
        compare("installed", fixture["contents"](target / "db.v2"),
                files | {HEAD: head, WAL: files[WAL][:end],
                         Path("log2-1/lineage.v3"): fixture["restore_lineage"](selected, 12, end)})

    with server(root) as (port, log):
        verify_fixture(port, log, objects | {missing: None}, missing)
        restore("first")
        restore("404", {run: missing})
        restore("short", {wal: short})
        restore("excess", {run: excess})
        for fault in ("ignored", "shifted", "extent", "changed"):
            restore(fault, fault=fault)
        restore("retry")
    restore("offline")
    for target in ("first", "retry"):
        fixture["restored"](root / target / "db.v2", 12)
    print("S3 restore: exact WAL ranges, position 12 of 13, two reopens each, "
          "404, short WAL and offline refused without publication.")


def request(port, key, method="GET", data=None, headers=None, status=200):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, "/zdb/" + key, data, headers or {})
        response = conn.getresponse()
        body = response.read()
        compare((method, key), response.status, status)
        return body, response.getheader("ETag")
    finally:
        conn.close()


def conditions(port):
    create = {"If-None-Match": "*"}
    request(port, "probe", "PUT", b"a", create)
    body, tag = request(port, "probe")
    compare("first write", body, b"a")
    request(port, "probe", "PUT", b"b", create, 412)
    request(port, "probe", "PUT", b"c", {"If-Match": tag})
    request(port, "probe", "PUT", b"d", {"If-Match": tag}, 412)
    compare("stale write", request(port, "probe")[0], b"c")


def live_model(root):
    shutil.copy(Path(__file__).with_name("LiveArchive.tla"), root)
    for fault in ("none", "follow", "forget"):
        (root / "LiveArchive.cfg").write_text(
            f'INIT Init\nNEXT Next\nINVARIANT Boundary Cases\nCONSTANT Fault = "{fault}"\n')
        run = subprocess.run(["tlc", "-workers", "1", "LiveArchive"], cwd=root,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        if fault == "none":
            if run.returncode or "Model checking completed. No error has been found." not in run.stdout:
                raise AssertionError(run.stdout)
            compare("completed retries", sorted(re.findall(
                r'^<<"retry", (TRUE|FALSE), 14>>$', run.stdout, re.M)), ["FALSE", "TRUE"])
        elif not run.returncode or "Invariant Boundary is violated." not in run.stdout or (
                'phase = "done"' if fault == "follow" else 'phase = "retried"') not in run.stdout:
            raise AssertionError(run.stdout)


@contextmanager
def blocked_put(port, lose, wal, alter_list=None, list_page=None):
    # Forward to the real S3 endpoint. Withhold the response to the
    # new WAL PUT until after the writer has synchronized and collected.
    pending, resume = Event(), Event()

    def respond(request, reply):
        if wal and request.command == "PUT" and request.path == "/zdb/" + wal:
            if reply.status != 200:
                raise AssertionError((request.path, reply.status))
            pending.set()
            return resume.wait(10) and not lose
        return True

    with forwarding(port, respond, alter_list=alter_list, list_page=list_page) as proxy:
        try:
            yield proxy, pending, resume
        finally:
            resume.set()


@contextmanager
def forwarding(port, respond, *, reject_put=None, alter_list=None, list_page=None, read_body=None):
    class Relay(BaseHTTPRequestHandler):
        def forward(self):
            if list_page and self.command == "GET" and "list-type=2" in self.path:
                body = list_page(parse_qs(urlsplit(self.path).query))
                self.send_response_only(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                data = read_body(self.rfile, length) if read_body else self.rfile.read(length)
                if len(data) != length:
                    return  # The writer cancelled before the relay received the body.
                if self.command == "PUT" and reject_put is not None and reject_put(self.path):
                    self.send_response_only(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                conn.request(self.command, self.path, data, dict(self.headers))
                reply = conn.getresponse()
                body = reply.read()
                if alter_list and self.command == "GET" and "list-type=2" in self.path:
                    body = alter_list(body)
                if not respond(self, reply):
                    return
                self.send_response_only(reply.status)
                length = reply.getheader("Content-Length") if self.command == "HEAD" else str(len(body))
                if length is not None:
                    self.send_header("Content-Length", length)
                if reply.getheader("Content-Range"):
                    self.send_header("Content-Range", reply.getheader("Content-Range"))
                if reply.getheader("ETag"):
                    self.send_header("ETag", reply.getheader("ETag"))
                self.end_headers()
                self.wfile.write(body)
            finally:
                conn.close()

        do_GET = do_HEAD = do_PUT = forward

    with HTTPServer(("127.0.0.1", 0), Relay) as relay:
        worker = Thread(target=relay.serve_forever, args=(0.02,))
        worker.start()
        try:
            yield relay.server_port
        finally:
            relay.shutdown()
            worker.join()


def live(root, lose, fork=False):
    (root / "store/zdb").mkdir(parents=True)
    files, points = fixture["archive"](root / "fixture")
    source = root / "writer"
    fixture["stage"](source, files, points[11])
    prefix = "database-v2/" + "02" * 16 + "/"
    key = prefix + "selected-v2"
    receipts = {}
    for position, point in points.items():
        refs = fixture["publication"](root / str(position), files, point)
        receipts[position] = fixture["restore_lineage"](refs, position, point[1])
    old, pinned = (receipts[pos][-64:-32].hex() for pos in (11, 12))

    def command(db, action, token="-", endpoint=None):
        return [sys.argv[1], db, action, "-", str(endpoint or port), token]

    def cold(label, position):
        selected, _ = request(port, key)
        compare(label, int.from_bytes(selected[28:36], "little"), position)
        token = selected[-32:].hex()
        target = root / label
        target.mkdir(mode=0o700)
        output = subprocess.check_output(command(target, "cold"), text=True, timeout=10)
        compare(label, output, f"restored {position}\n")
        db = target / "db.v2"
        if position in points:
            head, end = points[position]
            compare(label, fixture["contents"](db), files | {
                HEAD: head, WAL: files[WAL][:end], Path("log2-1/lineage.v3"): receipts[position]})
            fixture["restored"](db, position)
        else:
            for _ in range(2):
                lines = subprocess.check_output([sys.argv[1], db, "inspect", "-"], text=True, timeout=10)
                if fork:
                    compare("fork at 13", [s for s in lines.splitlines() if s.startswith("view 15 ")],
                            ["view 15 15 32= ff=0d"])
                compare("live row", [s for s in lines.splitlines() if s.startswith("view 9 ")],
                        ["view 9 13 32= ff=0d"])
            fixture["invoke"](db, "release")
        return token

    with server(root, writable=True) as (port, _):
        output = subprocess.check_output(command(source, "publish"), text=True, timeout=10)
        compare("initial", output, f"published 11 {old}\n")
        wal = prefix + "v2-" + hashlib.sha256(files[WAL][:points[12][1]]).hexdigest()
        with blocked_put(port, lose, wal) as (proxy, pending, resume):
            with subprocess.Popen(command(source, "live-fork" if fork else "live", old, proxy), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, bufsize=0) as child:
                def step(line):
                    child.stdin.write(b"go\n")
                    if not select.select([child.stdout], [], [], 3)[0]:
                        raise AssertionError(("blocked writer", line))
                    compare("writer", child.stdout.readline(), line)

                try:
                    if not pending.wait(3):
                        raise AssertionError("missing live PUT")
                    step(b"synced 13\n")
                    compare("durable head", (source / HEAD).read_bytes()[36:52],
                            (3).to_bytes(8, "little") + (source / WAL).stat().st_size.to_bytes(8, "little"))
                    step(b"checkpoint 14\n")
                    if fork:
                        step(b"fork 15\n")
                    compare("collected", (source / "log2-1").exists(), False)
                    fixture["invoke"](source, "inspect")
                    compare("during PUT", cold("before", 11), old)
                    resume.set()
                    output, _ = child.communicate(timeout=10)
                    compare("live publication", (child.returncode, output),
                            (1, b"refused\n") if lose else (0, f"published 12 {pinned}\n".encode()))
                finally:
                    child.kill()
                    child.wait(timeout=10)
        expected = old if lose else pinned
        compare("after PUT", cold("after", 11 if lose else 12), expected)
        output = subprocess.check_output(command(source, "advance-live", expected), text=True, timeout=10)
        shutil.rmtree(source)
        final = 15 if fork else 14
        token = cold("retry", final)
        compare("post-GC publication", output, f"published {final} {token}\n")
    if fork:
        print("Live S3: forked 15 during PUT and recovered the child after disk loss.")
        return
    print(f"Live S3: 11 -> {'lost PUT' if lose else '12'} -> 14, commit and GC during transfer.")


def redirect(root):
    root.mkdir()
    files, points = fixture["archive"](root / "fixture")
    source = root / "writer"
    fixture["stage"](source, files, points[11])
    other = root / "other"
    for bucket in (root / "store/zdb", root / "store/other", other / "store/zdb"):
        bucket.mkdir(parents=True)
    with server(root, writable=True) as (port, _), server(other, writable=True) as (second, _):
        result = subprocess.run([sys.argv[1], source, "redirect-live", "-", str(port), str(second)],
                                capture_output=True, text=True, timeout=10)
        for bucket in (root / "store/other", other / "store/zdb"):
            compare("no redirected selector", list(bucket.rglob("selected-v2")), [])
        compare("original destination", (result.returncode, result.stdout.startswith("published 11 ")), (0, True))
        shutil.rmtree(source)
        source.mkdir(mode=0o700)
        output = subprocess.check_output([sys.argv[1], source, "cold", "-", str(port), "-"],
                                         text=True, timeout=10)
        compare("original restore", output, "restored 11\n")
        fixture["restored"](source / "db.v2", 11)
    print("Live S3: rejected bucket and endpoint changes, restored 11 from the original destination.")


def quiescent_retry(root, port=None):
    root.mkdir(exist_ok=True)
    files, points = fixture["archive"](root / "fixture")
    source, objects = root / "writer", root / "objects"
    if port:
        objects = root / "store/zdb/database-v2" / ("02" * 16)
    objects.mkdir(mode=0o700, parents=True)
    fixture["stage"](source, files, points[11])
    for folder in (source, objects):
        (folder / ".verify-0").mkdir()
        (folder / ".verify-0/user").write_bytes(b"keep")

    def command(db, token="-", stop="-", action="publish"):
        return [sys.argv[1], db, action if port else action + "-local", stop, str(port or objects), token]

    def publish_at(position, expected="-"):
        out = subprocess.check_output(command(source, expected), text=True, timeout=10)
        token = (objects / "selected-v2").read_bytes()[-32:].hex()
        compare("publication", out, f"published {position} {token}\n")
        return token

    def cold(position):
        target = root / str(position)
        target.mkdir(mode=0o700)
        out = subprocess.check_output(command(target, action="cold"), text=True, timeout=10)
        compare("cold restore", out, f"restored {position}\n")
        fixture["restored"](target / "db.v2", position)

    def reject_invalid_source():
        interrupted = fixture["contents"](source)
        original_objects = fixture["contents"](objects)
        fixture["refused"](command(source, old))
        compare("invalid source", fixture["contents"](source), interrupted)
        compare("unchanged archive", fixture["contents"](objects), original_objects)

    old = publish_at(11)
    # The journal permits numbered verification directories, but does not
    # own them. Reject other spellings and file types before either path
    # can modify the source or the selected archive.
    for name in (".verify-", ".verify-01", ".verify-18446744073709551616", ".verify-other", ".archive-v20"):
        unexpected = source / name
        unexpected.mkdir()
        (unexpected / "user").write_bytes(b"keep")
        reject_invalid_source()
        fixture["invoke"](source, "inspect")
        compare("preserve unexpected directory", (unexpected / "user").read_bytes(), b"keep")
        shutil.rmtree(unexpected)
    for name in (".verify-1", ".archive-v2"):
        unexpected = source / name
        unexpected.write_bytes(b"keep")
        reject_invalid_source()
        fixture["invoke"](source, "inspect")
        compare("preserve unexpected file", unexpected.read_bytes(), b"keep")
        unexpected.unlink()
    fixture["invoke"](source, "release", fixture["cases"]["release"])
    before = fixture["contents"](source)
    # Stop after all uploads to separate immutable objects from replay scratch.
    with paused(command(source, old, "uploaded")):
        stored = fixture["contents"](objects)
    for stop in ("replay", "recovery_synced"):
        with paused(command(source, old, stop)):
            fixture["refused"](command(source, old))
            fixture["invoke"](source, "inspect")
        copies = sum(p.read_bytes() == before[WAL] for folder in (source, objects)
                     for p in folder.rglob(WAL.name)) - 1
        compare(("scratch copies", stop), copies, 1)
        compare("selector", (objects / "selected-v2").read_bytes(), stored[Path("selected-v2")])
        wal = before[WAL]
        # The last checksum is outside the receipt for 11. Checking only
        # the WAL identity and the previously selected prefix misses it.
        for offset in (0, -1):
            damaged = bytearray(wal)
            damaged[offset] ^= 1
            (source / WAL).write_bytes(damaged)
            reject_invalid_source()
        (source / WAL).write_bytes(wal)
    replay = source / ".archive-v2" / ("replay-" + "02" * 16)
    compare("private replay", fixture["contents"](replay).get(WAL), before[WAL])
    cold(11)
    current = source / "current.v3"
    current.rename(root / "current.v3")
    reject_invalid_source()
    (root / "current.v3").rename(current)
    publish_at(12, old)
    for folder, original, changed in ((source, before, Path("log2-1/lineage.v3")), (objects, stored, Path("selected-v2"))):
        compare("unrelated files", (folder / ".verify-0/user").read_bytes(), b"keep")
        compare("scratch cleanup", fixture["contents"](folder), original | {changed: (folder / changed).read_bytes()})
    compare("scratch removed", (source / ".archive-v2").exists(), False)
    cold(12)
    print(f"Quiescent {'S3' if port else 'local'}: repeated SIGKILL, one replay, restore 11 then 12.")


def interrupted_carry(root, case):
    db, objects = root / "db", root / "objects"
    db.mkdir(mode=0o700, parents=True)
    objects.mkdir(mode=0o700)
    invoke, cases = fixture["invoke"], fixture["cases"]
    invoke(db, "init", cases["init"])

    def publish(token="-", stop="-"):
        return [sys.argv[1], db, "publish-local", stop, objects, token]

    selector = objects / "selected-v2"
    if case in ("scratch", "selector", "installed"):
        subprocess.check_call(publish(), stdout=subprocess.DEVNULL, timeout=10)
        invoke(db, "seed", cases["seed"])
        prior = (db / "log2-0/lineage.v3").read_bytes(), selector.read_bytes()
        if case == "scratch":
            path, data = db / ".archive-v2/log2-0/wal.v2", b"ZWL1"
        elif case == "installed":
            body = b"ZAP1" + bytes([1]) * 16 + prior[1][4:-32]
            path, data = selector, body + hashlib.sha256(body).digest()
        else:
            path, data = objects / ".selected-v2.blood-tmp-7-8", b"ZAP1"
        with paused(publish(prior[1][-32:].hex(), "replay"), resume=True):
            path.parent.mkdir(mode=0o700, exist_ok=True)
            path.write_bytes(data)
        compare("mixed bytes preserved", path.read_bytes(), data)
        compare(case, (db / "log2-0/lineage.v3").read_bytes(), prior[0])
        compare("installed selector", selector.read_bytes(), data if case == "installed" else prior[1])
        return

    invoke(db, "seed", cases["seed"])
    subprocess.check_call(publish(), stdout=subprocess.DEVNULL, timeout=10)
    token = selector.read_bytes()[-32:].hex()
    if case in ("retired", "partial", "republish", "foreign-temp", "valid-temp"):
        fixture["interrupt"](db, "collect", "switched")
        previous = db / "log2-0"
        if case in ("foreign-temp", "valid-temp"):
            # The switch already synced removal of every temporary receipt.
            # Even an exact copy of the retired receipt is now misplaced.
            owner = db / "log2-1" if case == "foreign-temp" else previous
            staged = previous / ".lineage.v3.blood-tmp-7-8"
            staged.write_bytes((owner / "lineage.v3").read_bytes())
            before = fixture["contents"](root)
            fixture["refused"](publish(token))
            invoke(db, "inspect")
            compare("preserve retired staging", fixture["contents"](root), before)
            staged.unlink()
        if case in ("partial", "republish"):
            (previous / "wal.v2").unlink()
        if case != "partial":
            output = subprocess.check_output(publish(token), text=True, timeout=10)
            compare("published after switch", output, f"published 2 {selector.read_bytes()[-32:].hex()}\n")
        for _ in range(2):
            invoke(db, "inspect", cases["seed"])
        return
    other = root / "other"
    shutil.copytree(db, other)
    invoke(db, "fork", cases["fork"])
    fixture["interrupt"](db, "collect", "sealed")
    if case == "retry":
        output = subprocess.check_output(publish(token), text=True, timeout=10)
        compare("published after stop", output, f"published 2 {selector.read_bytes()[-32:].hex()}\n")
        invoke(db, "inspect", cases["fork"])
        return

    receipt = Path("log2-1/lineage.v3")
    original = (db / receipt).read_bytes()
    if case in ("manifest", "repeat"):
        # Complete the identical checkpoint elsewhere to obtain its selector.
        peer = root / "peer"
        shutil.copytree(db, peer)
        invoke(peer, "collect", cases["fork"])
        staged = (peer / "current.v3").read_bytes()
        compare("staged identity", hashlib.sha256(staged).digest(), original[4:36])
        (db / ".current.v3.blood-tmp-7-8").write_bytes(staged)
        if case == "repeat":
            # Recovery can abandon this switch. The next checkpoint may
            # reuse the generation number after an additional edit.
            invoke(db, "parent", cases["parent"])
            invoke(db, "collect", cases["parent"])
            invoke(db, "inspect", cases["parent"])
            return
        invoke(other, "collect", cases["seed"])
        foreign = (other / receipt).read_bytes()
        assert foreign[76:-32] == original[76:-32] and foreign[4:36] != original[4:36]
        (db / receipt).write_bytes(foreign)
    else:
        altered = bytearray(original[:-32])
        altered[108] ^= 1
        (db / receipt).write_bytes(altered + hashlib.sha256(altered).digest())
    before = fixture["contents"](db)
    invoke(db, "inspect")
    compare("refused carry", fixture["contents"](db), before)


def legacy_namespace(root):
    bucket = root / "store/zdb"
    prefix = "database-v2/" + "02" * 16 + "/"
    objects = bucket / prefix
    objects.mkdir(parents=True)
    files, points = fixture["archive"](root / "fixture")
    source, target = root / "writer", root / "cold"
    fixture["stage"](source, files, points[11])
    target.mkdir(mode=0o700)

    def command(action):
        return [sys.argv[1], source if action == "publish" else target, action, "-", str(port), "-"]

    def snapshot():
        return fixture["contents"](source), fixture["contents"](bucket), list(target.iterdir())

    def reject(name, mixed=False, data=b"legacy"):
        request(port, prefix + name, "PUT", data)
        prior = snapshot()
        fixture["refused"](command("publish"))
        if mixed:
            fixture["refused"](command("cold"))
        compare(name, snapshot(), prior)
        request(port, prefix + name, "DELETE", status=204)

    with server(root, writable=True) as (port, _):
        old = json.loads(Path(__file__).with_name("vectors").joinpath("legacy_stores.json").read_text())[0]
        wal = "db/log-0/wal"
        reject(wal, data=bytes.fromhex(old[wal]))
        for name in ("lineage", "wal", "head", "current", "identity", "selected",
                     "run-1-0", hashlib.sha256(b"legacy").hexdigest()):
            reject(name)

        # An interrupted V2 upload can leave more than one page of immutable
        # objects. Only the last page contains the obsolete WAL key.
        other = "database-v2/" + "03" * 16 + "/wal"
        request(port, other, "PUT", b"other")
        nested = prefix + "db.v2/log2-0/wal.v2"
        request(port, nested, "PUT", files[WAL])
        for i in range(65):
            data = bytes([i])
            request(port, prefix + "v2-" + hashlib.sha256(data).hexdigest(), "PUT", data)
        reject("wal")
        # Replace listing responses only. An ignored parser error would let
        # the clean archive publish. The real endpoint serves all object I/O.
        def empty_page(body):
            body = re.sub(b"<Contents>.*?</Contents>", b"", body, flags=re.S)
            return re.sub(b"<KeyCount>.*?</KeyCount>", b"<KeyCount>0</KeyCount>", body)

        for fault in ("prefix", "repeat", "no-progress", "empty", "missing-token", "doctype"):
            pages = []

            def damage(body):
                pages.append(body)
                if fault == "prefix":
                    return body.replace(prefix.encode(), b"elsewhere/")
                if fault == "repeat":
                    return pages[0]
                if fault == "no-progress":
                    if len(pages) == 1:
                        return body
                    return re.sub(b"<NextContinuationToken>.*?</NextContinuationToken>",
                                  b"<NextContinuationToken>fresh</NextContinuationToken>", pages[0])
                if fault == "empty":
                    return empty_page(body)
                if fault == "missing-token":
                    return re.sub(b"<NextContinuationToken>.*?</NextContinuationToken>", b"", body)
                return body.replace(b"<ListBucketResult ", b'<!DOCTYPE ListBucketResult><ListBucketResult ')

            prior = snapshot()
            with blocked_put(port, False, None, damage) as (relay, _, _):
                cmd = command("publish")
                cmd[4] = str(relay)
                fixture["refused"](cmd)
            compare(fault, len(pages), 2 if fault in ("repeat", "no-progress") else 1)
            compare(fault, snapshot(), prior)

        # Between checks an external writer can still add an obsolete key.
        # Only the final pause already owns a durable preparation receipt.
        for stop in ("uploaded", "replay", "archive_prepared"):
            cmd = command("publish")
            cmd[3] = stop
            before = fixture["contents"](source)
            with paused(cmd, resume=True):
                request(port, prefix + "wal", "PUT", b"late")
                stored = fixture["contents"](bucket)
                if stop == "archive_prepared":
                    before = fixture["contents"](source)
                    compare("durable preparation", Path("log2-1/lineage.v3") in before, True)
            compare(stop, snapshot(), (before, stored, []))
            request(port, prefix + "wal", "DELETE", status=204)

        result = subprocess.check_output(command("publish"), text=True, timeout=10)
        token = (objects / "selected-v2").read_bytes()[-32:].hex()
        compare("reuse V2 prefix", result, f"published 11 {token}\n")
        # The last page contains the legacy key. A terminal response with
        # no keys cannot satisfy the preceding page's continuation.
        request(port, prefix + "wal", "PUT", b"legacy")
        prior = snapshot()
        for action in ("publish", "cold"):
            pages = []

            def empty_last(body):
                pages.append(body)
                return empty_page(body) if b"<IsTruncated>false</IsTruncated>" in body else body

            with blocked_put(port, False, None, empty_last) as (relay, _, _):
                cmd = command(action)
                cmd[4] = str(relay)
                fixture["refused"](cmd)
            compare("terminal continuation", len(pages), 2)
            compare("omitted WAL", (prefix + "wal</Key>").encode() in pages[1], True)
            compare(action, snapshot(), prior)
        request(port, prefix + "wal", "DELETE", status=204)
        reject("lineage", mixed=True)
        reject("wal", mixed=True)
        reject(wal, mixed=True, data=bytes.fromhex(old[wal]))
        compare("exact retry", subprocess.check_output(command("publish"), text=True, timeout=10), result)
        compare("clean restore", subprocess.check_output(command("cold"), text=True, timeout=10), "restored 11\n")
        compare("other database", request(port, other)[0], b"other")
        compare("nested V2", request(port, nested)[0], files[WAL])
    print("S3 namespace: old keys alone and mixed, paged V2 retry, separate database and cold restore.")


def listing_boundary(root, limit=65536):
    prefix = "database-v2/" + "02" * 16 + "/"
    objects = root / "store/zdb" / prefix
    (root / "store/zdb").mkdir(parents=True)
    files, points = fixture["archive"](root / "fixture")
    source = root / "writer"
    fixture["stage"](source, files, points[11])
    with server(root, writable=True) as (port, _):
        output = subprocess.check_output([sys.argv[1], source, "publish", "-", str(port), "-"],
                                         text=True, timeout=10)
        selection = (objects / "selected-v2").read_bytes()
        compare("first selection", output, f"published 11 {selection[-32:].hex()}\n")
        # Supply sorted, one-key pages of unselected V2 objects before the
        # real keys. All object reads and writes still go through rclone.
        padding = limit - len(list(objects.iterdir()))

        def cold(expected):
            names = sorted(p.name for p in objects.iterdir())
            page = 0
            token = ""

            def listing(query):
                nonlocal page, token
                compare("prefix", query["prefix"], [prefix])
                compare("opaque cursor", query.get("continuation-token", [""]), [token])
                name = f"orphan/v2-{page:064x}" if page < padding else names[page - padding]
                page += 1
                more = page < padding + len(names)
                token = f"+/{limit + 1 - page}="
                cursor = f"<NextContinuationToken>{token}</NextContinuationToken>" if more else ""
                return (f"<ListBucketResult><Name>zdb</Name><Prefix>{prefix}</Prefix>"
                        f"<MaxKeys>64</MaxKeys><KeyCount>1</KeyCount>"
                        f"<Contents><Key>{prefix}{name}</Key></Contents>"
                        f"<IsTruncated>{str(more).lower()}</IsTruncated>{cursor}</ListBucketResult>").encode()

            target = root / str(expected)
            target.mkdir(mode=0o700)
            with blocked_put(port, False, None, list_page=listing) as (relay, _, _):
                result = subprocess.run([sys.argv[1], target, "cold", "-", str(relay), "-"],
                                        capture_output=True, text=True, timeout=90)
            compare("selected across upload", (page, result.returncode, result.stdout),
                    (expected, 0, "restored 11\n"))
            compare("unchanged selector", (objects / "selected-v2").read_bytes(), selection)
            fixture["restored"](target / "db.v2", 11)

        cold(limit)
        wal = files[WAL][:points[12][1]]
        request(port, prefix + "v2-" + hashlib.sha256(wal).hexdigest(), "PUT", wal, {"If-None-Match": "*"})
        cold(limit + 1)
    print(f"S3 listing: restored 11 on {limit} and {limit + 1} one-key pages across an unselected PUT.")


def publish(root):
    (root / "store/zdb").mkdir(parents=True)
    files, points = fixture["archive"](root / "original")
    # Two complete sources with different WAL extents and a third writer
    # whose edit at 12 conflicts with the winner's pin release.
    first, winner, other = (root / name for name in ("first", "winner", "other"))
    for db, position in [(first, 11), (winner, 12), (other, 11)]:
        fixture["stage"](db, files, points[position])
    for _ in range(2):
        subprocess.run([sys.argv[1], other, "edit", "-"], check=True,
                       stdout=subprocess.DEVNULL, timeout=10)

    prefix = "database-v2/" + "02" * 16 + "/"
    key = prefix + "selected-v2"
    refs = {pos: fixture["publication"](root / str(pos), files, point) for pos, point in points.items()}
    receipts = {pos: fixture["restore_lineage"](refs[pos], pos, point[1]) for pos, point in points.items()}
    old, new = (receipts[pos][-64:-32].hex() for pos in (11, 12))
    wal = prefix + "v2-" + refs[12][2][1]
    for pos in points:
        shutil.rmtree(root / str(pos))

    def command(db, token="-", stop="-", action="publish"):
        return [sys.argv[1], db, action, stop, str(port), token]

    def published(db, expected, position, token):
        output = subprocess.check_output(command(db, expected), text=True, timeout=10)
        compare("publication", output, f"published {position} {token}\n")

    def selected(token):
        data, _ = request(port, key)
        compare("selection", data[-32:].hex(), token)
        compare("record checksum", hashlib.sha256(data[:-32]).digest(), data[-32:])

    def cold(label, position):
        target = root / label
        target.mkdir(mode=0o700)
        start = len(gets(log))
        output = subprocess.check_output(command(target, action="cold"), text=True, timeout=10)
        compare(label, output, f"restored {position}\n")
        check_reads(gets(log)[start:], [prefix + "selected", key, *(prefix + "v2-" + digest for _, digest in refs[position])])
        head, end = points[position]
        compare("cold bytes", fixture["contents"](target / "db.v2"),
                files | {HEAD: head, WAL: files[WAL][:end], Path("log2-1/lineage.v3"): receipts[position]})
        fixture["restored"](target / "db.v2", position)

    with server(root, writable=True) as (port, log):
        conditions(port)
        with paused(command(other, "-", "archive_prepared"), resume=True):
            request(port, key, status=404)
            published(first, "-", 11, old)
        selected(old)
        published(first, "-", 11, old)
        # An existing key is only reusable after checking its actual bytes.
        request(port, wal, "PUT", b"wrong")
        fixture["refused"](command(winner, old))
        compare("immutable collision", request(port, wal)[0], b"wrong")
        selected(old)
        request(port, wal, "DELETE", status=204)
        with paused(command(winner, old, "archive_prepared")):
            selected(old)
        cold("previous", 11)
        shutil.rmtree(root / "previous")
        with paused(command(other, old, "archive_prepared"), resume=True):
            with paused(command(winner, old, "archived")):
                selected(new)
        selected(new)
        published(winner, old, 12, new)
        fixture["refused"](command(other, new))
        selected(new)
        for db in (first, winner, other):
            shutil.rmtree(db)
        cold("cold", 12)
        cold("again", 12)
        request(port, wal, "DELETE", status=204)
        target = root / "missing"
        target.mkdir(mode=0o700)
        fixture["refused"](command(target, action="cold"))
        compare("missing dependency", (target / "db.v2").exists(), False)
        selected(new)
    print("S3 publication: conditional create and replace, stale writers, immutable collision, "
          "interruption and lost reply, 11 -> 12, cold restores and missing WAL.")


def checkpoint_race(root, last):
    # B is a copy made after preparing 3. For the longer schedule a
    # second copy can still win at 4 after B has already won at 3.
    (root / "store/zdb").mkdir(parents=True)
    a, b, c = (root / name for name in "ABC")
    a.mkdir(mode=0o700)
    key = "database-v2/" + "02" * 16 + "/selected-v2"
    for action in ("init", "seed", "fork"):
        fixture["invoke"](a, action, fixture["cases"][action])

    def command(db, token="-", stop="-"):
        return [sys.argv[1], db, "publish", stop, str(port), token]

    def publish_at(db, token, position):
        out = subprocess.check_output(command(db, token), text=True, timeout=10)
        selected = request(port, key)[0][-32:].hex()
        compare("checkpoint publication", out, f"published {position} {selected}\n")
        return selected

    with server(root, writable=True) as (port, log):
        old = publish_at(a, "-", 2)
        fixture["invoke"](a, "parent", fixture["cases"]["parent"])
        with paused(command(a, old, "archive_prepared")):
            pass
        shutil.copytree(a, b)
        for position in range(4, last + 1):
            fixture["invoke"](a, "collect", fixture["cases"]["parent"])
            compare("collected", (a / f"log2-{position - 4}").exists(), False)
            with paused(command(a, old, "archive_prepared"), resume=position == last):
                compare("prior selection", request(port, key)[0][-32:].hex(), old)
                if position == last:
                    winner = publish_at(b, old, 3)
            if position == 4 and last > 4:
                shutil.copytree(a, c)
        compare("stale CAS", request(port, key)[0][-32:].hex(), winner)
        fixture["refused"](command(a, old))
        if last > 4:
            start = len(gets(log))
            with paused(command(a, winner, "archive_prepared"), resume=True):
                reads = gets(log)[start:]
                # The last GET after the selector supplies the proof for 3.
                proof = reads[reads.index(key) + 1:][-1]
                winner = publish_at(c, winner, 4)
            # The newer proof for 4 is also required. Locate it while
            # stopping before the conditional write, then damage it.
            probe = shutil.copytree(a, root / "probe")
            start = len(gets(log))
            with paused(command(probe, winner, "archive_prepared")):
                reads = gets(log)[start:]
                needed = reads[reads.index(key) + 1:][-1]
            compare("separate candidates", proof != needed, True)
            data = request(port, needed)[0]
            request(port, needed, "DELETE", status=204)
            fixture["refused"](command(a, winner))
            request(port, needed, "PUT", data[:-1] + bytes([data[-1] ^ 1]))
            fixture["refused"](command(a, winner))
            compare("unproven successor", request(port, key)[0][-32:].hex(), winner)
            request(port, needed, "PUT", data)
        publish_at(a, winner, last)
        shutil.rmtree(a)
        target = root / "cold"
        target.mkdir(mode=0o700)
        out = subprocess.check_output([sys.argv[1], target, "cold", "-", str(port), "-"],
                                      text=True, timeout=10)
        compare("checkpoint restore", out, f"restored {last}\n")
        fixture["invoke"](target / "db.v2", "inspect", fixture["cases"]["parent"])
    print(f"S3 checkpoint: stale CAS, verified retry and cold restore at {last}.")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[2] == "--live-fork":
        live(Path(sys.argv[3]), False, fork=True)
        raise SystemExit
    with tempfile.TemporaryDirectory() as tmp:
        scenario(Path(tmp))
        live_model(Path(tmp))
        redirect(Path(tmp) / "redirect")
        live(Path(tmp) / "live", False)
        live(Path(tmp) / "lost", True)
        live(Path(tmp) / "fork-live", False, fork=True)
        quiescent_retry(Path(tmp) / "retry")
        remote = Path(tmp) / "retry-s3"
        (remote / "store/zdb").mkdir(parents=True)
        with server(remote, writable=True) as (port, _):
            quiescent_retry(remote, port)
        for case in ("retry", "manifest", "tokens", "scratch", "selector", "installed", "repeat",
                     "retired", "partial", "republish", "foreign-temp", "valid-temp"):
            interrupted_carry(Path(tmp) / "carry" / case, case)
        legacy_namespace(Path(tmp) / "namespace")
        listing_boundary(Path(tmp) / "listing")
        publish(Path(tmp) / "publish")
        for last in (4, 6):
            checkpoint_race(Path(tmp) / f"race-{last}", last)
