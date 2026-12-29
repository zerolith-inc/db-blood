"""Fetch one selected publication from a disposable path-style S3 endpoint."""
from contextlib import contextmanager
from http.client import HTTPConnection
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import time

fixture = runpy.run_path(str(Path(__file__).with_name("archive_restore.py")))
HEAD, WAL, compare = (fixture[name] for name in ("HEAD", "WAL", "compare"))


@contextmanager
def server(root):
    log = root / "server.log"
    with log.open("wb") as out, subprocess.Popen(
        ["rclone", "serve", "s3", root / "store", "--config", "/dev/null",
         "--addr", "127.0.0.1:0", "--read-only", "-vv"],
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
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", "/zdb/" + key)
            response = conn.getresponse()
            body = response.read()
            if key == missing:
                compare(key, response.status, 404)
                compare("S3 error", b"<Code>NoSuchKey</Code>" in body, True)
            else:
                compare(key, (response.status, body), (200, expected))
        finally:
            conn.close()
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
            compare("unpublished", (target / "db.v2").exists(), False)
            if replace:
                compare(label, list(replace.values())[0] in observed, True)
            return
        compare(label, (result.returncode, result.stdout), (0, "restored 12\n"))
        check_reads(observed, [key for key, _ in refs])
        compare("installed", fixture["contents"](target / "db.v2"),
                files | {HEAD: head, WAL: files[WAL][:end]})

    with server(root) as (port, log):
        verify_fixture(port, log, objects | {missing: None}, missing)
        restore("first")
        restore("404", {run: missing})
        restore("short", {wal: short})
        restore("retry")
    restore("offline")
    for target in ("first", "retry"):
        fixture["restored"](root / target / "db.v2", 12)
    print(f"S3 restore: {len(refs)} GETs twice, position 12 of 13, two reopens each, "
          "404, short WAL and offline refused without publication.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        scenario(Path(tmp))
