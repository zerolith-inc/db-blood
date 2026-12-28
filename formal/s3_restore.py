"""Publish and restore a verified journal from a disposable path-style S3 endpoint."""
from contextlib import contextmanager
from http.client import HTTPConnection
import hashlib
import os
from pathlib import Path
import re
import runpy
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time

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
    prefix = local / "tenant-1/db-2"
    refs = [(str(path.relative_to(local)), digest)
            for path, digest in fixture["publication"](prefix, files, points[12])]
    # Leave valid local copies in the probe's working directory even for
    # failing keys. A filesystem fallback would incorrectly restore them.
    run, wal = refs[3][0], refs[2][0]
    missing, short = run + "-missing", wal + "-short"
    objects = {key: (local / key).read_bytes() for key, _ in refs}
    for key, original in [(missing, run), (short, wal)]:
        (local / key).write_bytes(objects[original])
    objects[short] = files[WAL][:end - 1]
    for key, data in objects.items():
        path = root / "store/zdb" / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def restore(label, replace=None):
        target = root / label
        target.mkdir(mode=0o700)
        selected = [((replace or {}).get(key, key), digest) for key, digest in refs]
        command = fixture["request"](target, selected, 12, end)
        command[:4] = [Path(sys.argv[1]).resolve(), target, "s3", str(port)]
        start = len(gets(log))
        reject = replace or label == "offline"
        result = subprocess.run(command, cwd=local if reject else root,
                                text=True, capture_output=True, timeout=10)
        observed = gets(log)[start:]
        if reject:
            compare(label, (result.returncode, result.stdout), (1, "refused\n"))
            compare("unpublished", (target / "db").exists(), False)
            if replace:
                compare(label, list(replace.values())[0] in observed, True)
            return
        compare(label, (result.returncode, result.stdout), (0, "restored 12\n"))
        check_reads(observed, [key for key, _ in refs])
        compare("installed", fixture["contents"](target / "db"),
                files | {HEAD: head, WAL: files[WAL][:end],
                         Path("log-1/lineage"): fixture["restore_lineage"](selected, 12, end)})

    with server(root) as (port, log):
        verify_fixture(port, log, objects | {missing: None}, missing)
        restore("first")
        restore("404", {run: missing})
        restore("short", {wal: short})
        restore("retry")
    restore("offline")
    for target in ("first", "retry"):
        fixture["restored"](root / target / "db", 12)
    print(f"S3 restore: {len(refs)} GETs twice, position 12 of 13, two reopens each, "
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


@contextmanager
def paused(command, resume=False):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            if not select.select([child.stdout], [], [], 10)[0] or child.stdout.read1() != b"paused\n":
                raise AssertionError(("pause", command))
            yield
            if resume:
                output, _ = child.communicate(b"go\n", timeout=10)
                compare("stale completion", (child.returncode, output), (1, b"refused\n"))
                return
        finally:
            child.kill()
            child.wait(timeout=10)
        compare(command[3], child.returncode, -signal.SIGKILL)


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

    prefix = "01" * 16 + "/" + "02" * 16 + "/"
    key = prefix + "selected"
    refs = {pos: fixture["publication"](root / str(pos), files, point) for pos, point in points.items()}
    receipts = {pos: fixture["restore_lineage"](refs[pos], pos, point[1]) for pos, point in points.items()}
    old, new = (receipts[pos][-64:-32].hex() for pos in (11, 12))
    wal = prefix + refs[12][2][1]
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
        check_reads(gets(log)[start:], [key, *(prefix + digest for _, digest in refs[position])])
        head, end = points[position]
        compare("cold bytes", fixture["contents"](target / "db"),
                files | {HEAD: head, WAL: files[WAL][:end], Path("log-1/lineage"): receipts[position]})
        fixture["restored"](target / "db", position)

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
        compare("missing dependency", (target / "db").exists(), False)
        selected(new)
    print("S3 publication: conditional create and replace, stale writers, immutable collision, "
          "interruption and lost reply, 11 -> 12, cold restores and missing WAL.")


def checkpoint_race(root, last):
    # B is a copy made after preparing 3. For the longer schedule a
    # second copy can still win at 4 after B has already won at 3.
    (root / "store/zdb").mkdir(parents=True)
    a, b, c = (root / name for name in "ABC")
    a.mkdir(mode=0o700)
    key = "01" * 16 + "/" + "02" * 16 + "/selected"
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
            compare("collected", (a / f"log-{position - 4}").exists(), False)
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
        fixture["invoke"](target / "db", "inspect", fixture["cases"]["parent"])
    print(f"S3 checkpoint: stale CAS, verified retry and cold restore at {last}.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        scenario(Path(tmp))
        publish(Path(tmp) / "publish")
        for last in (4, 6):
            checkpoint_race(Path(tmp) / f"race-{last}", last)
