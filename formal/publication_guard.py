"""Faults after archive replay, before receipt sync and selector replacement."""
from hashlib import sha256
from pathlib import Path
import json
import runpy
import shutil
import subprocess
import sys
import tempfile

s3 = runpy.run_path(str(Path(__file__).with_name("s3_restore.py")))
fixture, compare, WAL, HEAD = (s3[k] for k in ("fixture", "compare", "WAL", "HEAD"))


def check(root, port=None):
    root.mkdir(exist_ok=True)
    files, points = fixture["archive"](root / "fixture")
    source = root / "source"
    fixture["stage"](source, files, points[11])
    objects = root / "store/zdb/database-v2" / ("02" * 16) if port else root / "objects"
    if not port:
        objects.mkdir(mode=0o700, parents=True)
    selector = objects / "selected-v2"
    receipt = source / "log2-1/lineage.v3"

    def command(db, action, expected="-", pause="-", endpoint=port):
        return [sys.argv[1], db, action if port else action + "-local", pause,
                str(endpoint or objects), expected]

    def publish(position, expected="-"):
        out = subprocess.check_output(command(source, "publish", expected), timeout=10, text=True)
        record = selector.read_bytes()
        compare("publication", out, f"published {position} {record[-32:].hex()}\n")
        return record

    def cold(position):
        target = root / "restore"
        target.mkdir(mode=0o700)
        out = subprocess.check_output(command(target, "cold"), timeout=10, text=True)
        compare("cold restore", out, f"restored {position}\n")
        db = target / "db.v2"
        if position == 11:
            fixture["restored"](db, 11)
        else:
            compare("restored history", (db / WAL).read_bytes(), (source / WAL).read_bytes())
            fixture["at13"](db, "inspect")
        shutil.rmtree(target)

    def reject_legacy(mixed):
        key = "db/log-0/wal"
        legacy = json.loads(Path(__file__).with_name("vectors").joinpath("legacy_stores.json").read_text())[0]
        (objects / key).parent.mkdir(parents=True)
        (objects / key).write_bytes(bytes.fromhex(legacy[key]))
        before = fixture["contents"](root)
        fixture["refused"](command(source, "publish"))
        if mixed:
            target = root / "refused"
            target.mkdir(mode=0o700)
            fixture["refused"](command(target, "cold"))
            target.rmdir()
        compare("nested legacy WAL", fixture["contents"](root), before)
        shutil.rmtree(objects / "db")

    if not port:
        reject_legacy(False)
        with s3["paused"](command(source, "publish", pause="replay"), resume=True):
            selector.write_bytes(b"ZAP1")
        compare("unexpected selector", selector.read_bytes(), b"ZAP1")
        compare("no initial receipt", receipt.exists(), False)
        selector.unlink()
        with s3["paused"](command(source, "publish", pause="archive_prepared"), resume=True):
            prepared = receipt.read_bytes()
            selector.write_bytes(b"")
        compare("empty selector is present", selector.read_bytes(), b"")
        compare("initial preparation", receipt.read_bytes(), prepared)
        selector.unlink()
    prior = publish(11)
    old = prior[-32:].hex()
    if port:
        key = "database-v2/" + "02" * 16 + "/v2-" + prior[108:140].hex()
        with s3["paused"](command(source, "retry-live", old, "authorized"), resume=True):
            s3["request"](port, key, "DELETE", status=204)
        compare("retry selector", selector.read_bytes(), prior)
        s3["request"](port, key, status=404)
        compare("repaired retry", publish(11, old), prior)
    else:
        reject_legacy(True)
    cold(11)
    fixture["invoke"](source, "release", fixture["cases"]["release"])
    fixture["at13"](source, "edit")
    data = (source / WAL).read_bytes()
    candidate = objects / ("v2-" + sha256(data).hexdigest())

    if port:
        # Reversing edit and release gives another valid history through
        # 13 with the same WAL extent and a different head and digest.
        other = root / "other"
        fixture["stage"](other, files, points[11])
        for action in ("edit", "release", "inspect"):
            subprocess.run([sys.argv[1], other, action, "-"], check=True,
                           stdout=subprocess.DEVNULL, timeout=10)
        before = receipt.read_bytes()
        original = {name: (source / name).read_bytes() for name in (WAL, HEAD)}
        for name, content in original.items():
            replacement = (other / name).read_bytes()
            compare(name, (len(replacement), replacement == content), (len(content), False))
        listings = 0

        def replace(body):
            nonlocal listings
            listings += 1
            # One page each at admission, after upload and after replay.
            if listings == 3:
                for name in original:
                    shutil.copyfile(other / name, source / name)
            return body

        with s3["blocked_put"](port, False, None, replace) as (relay, _, _):
            fixture["refused"](command(source, "publish", old, endpoint=relay))
        compare("post-replay listing", listings, 3)
        compare("previous receipt", receipt.read_bytes(), before)
        compare("previous selector", selector.read_bytes(), prior)
        compare("replacement", (source / WAL).read_bytes(), (other / WAL).read_bytes())
        subprocess.run([sys.argv[1], source, "inspect", "-"], check=True,
                       stdout=subprocess.DEVNULL, timeout=10)
        cold(11)
        for name, content in original.items():
            (source / name).write_bytes(content)

    if port:
        # Reopen the writer and pin an identical copy before the old
        # worker can finish. Both the old worker and selector are genuine.
        with s3["paused"](command(source, "closed-live", old, "authorized"), resume=True):
            compare("replacement pin", (source / ".archive-v2" / WAL).read_bytes(), data)
    else:
        with s3["paused"](command(source, "publish", old, "archive_prepared"), resume=True):
            prepared = receipt.read_bytes()
            body = b"ZAP1" + bytes([1]) * 16 + prior[4:-32]
            replacement = body + sha256(body).digest()
            selector.write_bytes(replacement)
        compare("installed replacement", selector.read_bytes(), replacement)
        compare("durable preparation", receipt.read_bytes(), prepared)
        selector.write_bytes(prior)
        moved = root / "moved"
        with s3["paused"](command(source, "publish", old, "archive_prepared"), resume=True):
            objects.rename(moved)
            objects.mkdir(mode=0o700)
        objects.rmdir()
        moved.rename(objects)
    compare("retained selection", selector.read_bytes(), prior)
    cold(11)

    # Mutate the server through its API so the conditional retry also sees
    # the deletion in rclone's directory cache.
    def remove_candidate():
        if port:
            s3["request"](port, candidate.relative_to(root / "store/zdb").as_posix(), "DELETE", status=204)
        else:
            candidate.unlink()

    for fault in ("missing", "corrupt"):
        with s3["paused"](command(source, "publish", old, "archive_prepared"), resume=True):
            compare("uploaded WAL", candidate.read_bytes(), data)
            prepared = receipt.read_bytes()
            remove_candidate()
            if fault == "corrupt":
                damaged = data[:-1] + bytes([data[-1] ^ 1])
                if port:
                    s3["request"](port, candidate.relative_to(root / "store/zdb").as_posix(), "PUT", damaged)
                else:
                    candidate.write_bytes(damaged)
        compare(fault, selector.read_bytes(), prior)
        compare("durable preparation", receipt.read_bytes(), prepared)
        cold(11)
        if fault == "corrupt":
            remove_candidate()
    publish(13, old)
    cold(13)
    print(f"Publication guards ({'S3' if port else 'local'}): retained 11, retried and restored 13.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check(Path(directory) / "local")
        remote = Path(directory) / "remote"
        (remote / "store/zdb").mkdir(parents=True)
        with s3["server"](remote, writable=True) as (port, _):
            check(remote, port)
