"""M7: restore a selected range of real Blood journal files after source disk loss.

Publication selection and transport are fixtures. Exercise host restore and
ordinary local recovery independently on the same archived journal.
"""
from itertools import product
from pathlib import Path
import fcntl
import hashlib
import json
import os
import re
import select
import signal
import struct
import runpy
import shutil
import subprocess
import sys
import tempfile

branch = runpy.run_path(str(Path(__file__).with_name("branch_process.py")))
invoke, interrupt, compare = (branch[k] for k in ("invoke", "interrupt", "compare"))
cases = dict(branch["scenario"]())
WAL, HEAD = Path("log2-1/wal.v2"), Path("log2-1/head.v2")


def lineage(work):
    shutil.copy(Path(__file__).with_name("ArchiveLineage.tla"), work)
    for fault in ("none", "position", "forget", "image", "overwrite"):
        (work / "ArchiveLineage.cfg").write_text(
            f'INIT Init\nNEXT Next\nINVARIANT ExtendsSelection Cases\nCONSTANT Fault = "{fault}"\n')
        run = subprocess.run(["tlc", "-workers", "1", "ArchiveLineage"], cwd=work,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
        if fault == "none":
            if run.returncode or "Model checking completed. No error has been found." not in run.stdout:
                raise AssertionError(run.stdout)
            compare("lineage outcomes", sorted(re.findall(
                r'^<<"lineage", "([AB])", ([23]), (TRUE|FALSE)>>$', run.stdout, re.M)),
                [("A", "2", "TRUE"), ("A", "3", "TRUE"), ("B", "2", "TRUE"), ("B", "3", "FALSE")])
            compare("retries after stale CAS", sorted(re.findall(
                r'^<<"race", (TRUE|FALSE), (\d+), (TRUE|FALSE)>>$', run.stdout, re.M)),
                [("FALSE", "3", "TRUE"), ("FALSE", "99", "FALSE"),
                 ("TRUE", "3", "TRUE"), ("TRUE", "4", "TRUE"), ("TRUE", "99", "FALSE")])
            compare("compacted histories", sorted(re.findall(
                r'^<<"compact", "([AB])", "(\w+)", (TRUE|FALSE)>>$', run.stdout, re.M)),
                [(w, phase, str(w == "A").upper()) for w in "AB" for phase in ("afterRetry", "direct", "retried")])
        else:
            witness = {
                "position": ('writer = "B"', 'selected = 3', 'published = TRUE'),
                "overwrite": ('phase = "checked"', 'selected = 3', 'published = FALSE'),
                "forget": ('writer = "A"', 'selected = 2', 'published = FALSE'),
                "image": ('writer = "B"', 'selected = 5', 'published = TRUE'),
            }[fault]
            state = {"image": "State 6:", "overwrite": "State 7:"}.get(fault, "State 5:")
            if not run.returncode or "Invariant ExtendsSelection is violated." not in run.stdout or not all(
                    line in run.stdout.split(state)[-1] for line in witness):
                raise AssertionError(run.stdout)


def schedules(work):
    shutil.copy(Path(__file__).with_name("ArchiveRestore.tla"), work)

    def check(early):
        (work / "ArchiveRestore.cfg").write_text(
            "INIT Init\nNEXT Next\nINVARIANT Exact Cases\nCONSTANT Early = " + early + "\n")
        return subprocess.run(["tlc", "-workers", "1", "ArchiveRestore"], cwd=work,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)

    good = check("FALSE")
    if good.returncode or "Model checking completed. No error has been found." not in good.stdout:
        raise AssertionError(good.stdout)
    plans = [(int(n), stop) for n, stop in re.findall(
        r'^<<"restore", (\d+), "([^"]+)">>$', good.stdout, re.M)]
    compare("TLC restore schedules", sorted(plans),
            sorted(product((11, 12), ("-", "replay", "recovery_synced"))))
    bad = check("TRUE")
    if not bad.returncode or not all(line in bad.stdout for line in (
            "Invariant Exact is violated.", "State 3:", "admitted = TRUE", "point = 12", "replayed = 11")):
        raise AssertionError(bad.stdout)
    return plans


def at13(db, action):
    lines = subprocess.check_output([sys.argv[1], db, action, "-"], text=True, timeout=10).splitlines()
    compare(action, [s for s in lines if s.startswith("view 9 ")], ["view 9 13 32= ff=00"])


def contents(db):
    return {p.relative_to(db): p.read_bytes() for p in db.rglob("*") if p.is_file()}


def run_names(manifest):
    return [Path(f"run2-{origin}-{key}") for origin, key, _, _ in
            struct.iter_unpack("<QQQI", manifest[68:-4])]


def checkpoint_identity(previous, wal, blocks):
    return hashlib.sha256(b"".join(hashlib.sha256(data).digest() for data in (previous, wal, *blocks))).digest()


def archive(db):
    db.mkdir()
    points = {}
    for action, expected in cases.items():
        if action == "collect":
            previous = (db / "current.v3").read_bytes()
            wal = (db / "log2-0/wal.v2").read_bytes()
            compare("initial manifest", (previous[:4], len(previous), previous[36:68]), (b"ZJM3", 72, bytes(32)))
        invoke(db, action, expected)
        if action == "collect":
            manifest = (db / "current.v3").read_bytes()
            blocks = [(db / name).read_bytes() for name in run_names(manifest)]
            compare("checkpoint ancestry", (manifest[:4], manifest[36:68]),
                    (b"ZJM3", checkpoint_identity(previous, wal, blocks)))
        if action in ("edit", "release"):
            # Record the acknowledged extent independently of the head decoder.
            points[11 if action == "edit" else 12] = ((db / HEAD).read_bytes(), (db / WAL).stat().st_size)
        if action == "release":
            break
    at13(db, "edit")
    files = contents(db)
    if not 0 < points[11][1] < points[12][1] < len(files[WAL]):
        raise AssertionError("missing committed WAL ranges")
    shutil.rmtree(db)
    return files, points


def stage(db, files, point):
    # Supply just the selected bytes to ordinary local recovery. Replacing
    # only head would leave a legal, independently replayable later frame.
    head, end = point
    for name, data in (files | {HEAD: head, WAL: files[WAL][:end]}).items():
        path = db / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def restored(db, position):
    # 11 and 12 have identical branch heads. Only 11 still owns pin 5.
    for _ in range(2):
        invoke(db, "inspect", cases["edit"])
    invoke(db, "release", cases["release"] if position == 11 else None)
    # Either path now ends at 12. A rejected duplicate must consume no position.
    at13(db, "edit")


def controls(root, files, points):
    for fault, point, mismatch in [
        ("head-only", (points[12][0], len(files[WAL])), "inspect"),
        ("fallback", points[11], "release"),
    ]:
        db = root / fault
        stage(db, files, point)
        if fault == "head-only":
            # Correct for a surviving local disk, wrong for external point 12.
            at13(db, "inspect")
            compare("advanced local floor", (db / HEAD).read_bytes(), files[HEAD])
        try:
            restored(db, 12)
        except AssertionError as exc:
            action, actual, _ = exc.args[0]
            compare(fault, action, mismatch)
            if fault == "fallback":
                compare("stale pin released", actual, (0, cases["release"]))
            else:
                compare("surplus frame replayed", "view 9 13 32= ff=00" in actual[1], True)
            continue
        raise AssertionError("accepted " + fault)


def damage(root, files, points):
    # An intact earlier frame remains when just the last frame is lost.
    checked = 0
    for name in (Path("run2-1-1"), WAL):
        for loss in ("missing", "corrupt"):
            db = root / (name.name + loss)
            stage(db, files, points[12])
            path = db / name
            data = path.read_bytes()
            if loss == "corrupt":
                path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
            elif name == WAL:
                path.write_bytes(data[:points[11][1]])
            else:
                path.unlink()
            before = contents(db)
            invoke(db, "inspect")
            compare("preserve damaged evidence", contents(db), before)
            checked += 1
    return checked


def publication(store, files, point):
    # Selection and object transport are fixtures. Supply the *whole* WAL.
    # The publication binds run objects in the checkpoint directory's order.
    head, end = point
    manifest = files[Path("current.v3")]
    runs = run_names(manifest)
    refs = []
    for name in [Path("current.v3"), HEAD, WAL, *runs]:
        path = store / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = head if name == HEAD else files[name]
        path.write_bytes(data)
        refs.append((path, hashlib.sha256(data[:end] if name == WAL else data).hexdigest()))
    return refs


def request(target, refs, position, end, stop="-", generation=1, database=2):
    return [sys.argv[1], target, "archive", stop, str(database), str(generation),
            str(position), str(end), *(arg for pair in refs for arg in pair)]


def refused(command):
    p = subprocess.run(command, capture_output=True, text=True, timeout=10)
    compare("refuse restore", (p.returncode, p.stdout), (1, "refused\n"))


def restore_lineage(refs, position, end):
    # Derive the receipt independently from the requested ZAP2 record.
    ids = bytes([2]) * 16
    digests = [bytes.fromhex(digest) for _, digest in refs]
    record = b"ZAP2" + ids + struct.pack("<QQQ", 1, position, end) + b"".join(digests)
    token = hashlib.sha256(record).digest()
    receipt = b"ZAL3" + digests[0] + struct.pack("<Q", end) + digests[2] + token + token
    return receipt + hashlib.sha256(receipt).digest()


def staged_lineage(root, files, points):
    refs = publication(root / "receipts", files, points[12])
    receipt = restore_lineage(refs, 12, points[12][1])
    linked = b"ZAL4" + receipt[4:-32] + bytes(range(32))
    linked += hashlib.sha256(linked).digest()
    db = root / "staged-lineage"
    stage(db, files, points[12])
    log = db / WAL.parent
    name = ".lineage.v3.blood-tmp-7-8"
    for record in (receipt, linked):
        for partial in (b"ZAL", record[:17], record, bytes(len(record))):
            (log / name).write_bytes(partial)
            invoke(db, "inspect", cases["edit"])
            compare("never promote scratch", (log / "lineage.v3").exists(), False)
            compare("retire validated scratch", (log / name).exists(), False)
        (log / "lineage.v3").write_bytes(record)
        invoke(db, "inspect", cases["edit"])
        (log / "lineage.v3").unlink()

    # Recovery must refuse the mixed namespace before repairing a torn
    # tail, collecting another log or discarding the interrupted upload.
    (db / WAL).write_bytes((db / WAL).read_bytes() + files[WAL][points[12][1]:][:3])
    scratch = db / ".archive-v2"
    scratch.mkdir()
    (scratch / "marker").write_bytes(b"preserve")
    retired = db / "log2-0"
    retired.mkdir()
    for directory, key, bad in [
        (log, name, b"ZAL2"), (retired, name, b"ZAL1"),
        (log, name, receipt[:4] + bytes(32)),
        (log, name, bytes(32) + b"ZAL1"),
        (log, name + "-extra", receipt), (log, ".lineage.blood-tmp-7-8", receipt),
        (log, "lineage.v3", receipt[:17]), (retired, "lineage.v3", linked[:172]),
    ]:
        path = directory / key
        path.write_bytes(bad)
        before = contents(db)
        invoke(db, "inspect")
        compare("preserve mixed lineage", contents(db), before)
        path.unlink()


def host_cases(root, files, points, plans):
    for position, stop in sorted(plans):
        work = root / f"host-{position}-{stop}"
        refs = publication(work / "objects", files, points[position])
        before = contents(work / "objects")
        head, end = points[position]
        target = work / "target"
        target.mkdir(mode=0o700)
        if stop != "-":
            command = request(target, refs, position, end, stop)
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
                try:
                    if not select.select([child.stdout], [], [], 10)[0] or child.stdout.read1() != b"paused\n":
                        raise AssertionError(("archive", stop))
                    compare("early publication", (target / "db.v2").exists(), False)
                    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        raise AssertionError("restore did not lock its target")
                    except BlockingIOError:
                        pass
                    finally:
                        os.close(fd)
                    invoke(target / "db.v2", "inspect")
                    refused(request(target, refs, position, end))
                finally:
                    child.kill()
                    child.wait(timeout=10)
                compare(stop, child.returncode, -signal.SIGKILL)
            compare("interrupted publication", (target / "db.v2").exists(), False)
            target = work / "retry"
            target.mkdir(mode=0o700)
        command = request(target, refs, position, end)
        p = subprocess.run(command, capture_output=True, text=True, timeout=10)
        compare("reported restore position", (p.returncode, p.stdout), (0, f"restored {position}\n"))
        expected = files | {HEAD: head, WAL: files[WAL][:end],
                            Path("log2-1/lineage.v3"): restore_lineage(refs, position, end)}
        compare("published bytes", contents(target / "db.v2"), expected)
        refused(command)
        compare("preserve target", contents(target / "db.v2"), expected)
        restored(target / "db.v2", position)
        compare("preserve archive", contents(work / "objects"), before)


def local_surplus(root, files, point, stale):
    # Keep the third frame outside the durable floor. Its genuine header
    # and every visible byte of the journal lengths must admit a torn write.
    _, end = point
    wal = files[WAL]
    for visible in (*range(60, 69), len(wal) - end):
        db, dest = root / f"floor-{visible}", root / f"objects-{visible}"
        stage(db, files, point)
        dest.mkdir(mode=0o700)
        (db / WAL).write_bytes(wal[:end + visible])
        result = subprocess.check_output([sys.argv[1], db, "publish-local", "-", dest, "-"], timeout=10)
        compare("only the durable prefix", result.split()[:2], [b"published", b"12"])
        compare("surplus preserved", (db / WAL).read_bytes(), wal[:end + visible])

    # Recompute the header CRC32C so only the inner lengths reveal the
    # boundary between the genuine surplus frame and the legacy record.
    db, dest = root / "mixed-floor", root / "mixed-objects"
    stage(db, files, point)
    dest.mkdir(mode=0o700)

    def header_crc(data):
        crc = 0xffffffff
        for byte in data[end:end + 56]:
            crc ^= byte
            for _ in range(8):
                crc = (crc >> 1) ^ (0x82f63b78 if crc & 1 else 0)
        return struct.pack("<I", crc ^ 0xffffffff)

    compare("genuine header CRC", header_crc(wal), wal[end + 56:end + 60])
    mixed = bytearray(wal + stale)
    for extra in (0, 1):
        struct.pack_into("<I", mixed, end + 52, len(mixed) - end + extra)
        mixed[end + 56:end + 60] = header_crc(mixed)
        (db / WAL).write_bytes(mixed)
        before = contents(db)
        refused([sys.argv[1], db, "publish-local", "-", dest, "-"])
        compare("mixed source unchanged", contents(db), before)
        compare("no upload", list(dest.iterdir()), [])


def legacy_staging(root, files, points):
    old = json.loads(Path(__file__).with_name("vectors").joinpath("legacy_stores.json").read_text())[0]
    stale = bytes.fromhex(old["db/log-0/wal"])
    local_surplus(root, files, points[12], stale)
    db = root / "interrupted"
    db.mkdir()
    for action, expected in cases.items():
        if action == "collect":
            interrupt(db, action, "switched")
            break
        invoke(db, action, expected)
    path = db / "log2-0/wal.v2"
    original = path.read_bytes()
    active = db / WAL
    clean = active.read_bytes()
    active.write_bytes(files[WAL] + stale)
    before = contents(db)
    refused([sys.argv[1], db, "inspect", "replay"])
    compare("mixed active generation before replay", contents(db), before)
    active.write_bytes(clean)
    # Use generation zero in its original directory. A complete local first
    # frame must not hide a legacy or foreign frame at the next boundary.
    for suffix in (stale, files[WAL]):
        path.write_bytes(original + suffix)
        before = contents(db)
        refused([sys.argv[1], db, "inspect", "-"])
        compare("unselected generation with a different stream", contents(db), before)
    # The legacy frame starts where a current frame requires change lengths.
    # Use the actual retired stream and the next genuine header, so checking
    # just the directory generation or header cannot detect this mix.
    first = int.from_bytes(original[52:56], "little")
    size = int.from_bytes(original[first + 52:first + 56], "little")
    assert stale[:4] == b"ZWL1" and 68 < size < len(stale)
    for visible in (8, size - 60):
        path.write_bytes(original[:first + 60] + stale[:visible])
        before = contents(db)
        refused([sys.argv[1], db, "inspect", "-"])
        compare("legacy frame inside a torn change", contents(db), before)
    path.write_bytes(original)
    invoke(db, "inspect", cases["collect"])
    compare("valid predecessor collected", path.exists(), False)

    refs = publication(root / "mixed", files, points[12])
    end = points[12][1]
    dest = root / "fresh"
    dest.mkdir(mode=0o700)
    for i, key in enumerate(("db/current", "db/log-0/head", "db/log-0/wal")):
        obj = refs[i][0]
        data = obj.read_bytes()
        legacy = bytes.fromhex(old[key])
        if i == 2:
            legacy *= 1 + end // len(legacy)
        obj.write_bytes(legacy)
        digest = hashlib.sha256(legacy[:end] if i == 2 else legacy).hexdigest()
        refused(request(dest, [*refs[:i], (obj, digest), *refs[i + 1:]], 12, end))
        compare("no legacy staging " + key, list(dest.iterdir()), [])
        compare("original input " + key, obj.read_bytes(), legacy)
        obj.write_bytes(data)
    wal = refs[2][0]
    # The next frame is not part of the selected publication. Its CRC
    # cannot invalidate a complete cut, but a foreign format is forbidden.
    original = wal.read_bytes()
    for offset in (56, len(original) - end - 1):
        data = bytearray(original)
        data[end + offset] ^= 1
        wal.write_bytes(data)
        selected = root / f"unpublished-{offset}"
        selected.mkdir(mode=0o700)
        result = subprocess.run(request(selected, refs, 12, end), capture_output=True, timeout=10)
        compare("surplus CRC", (result.returncode, result.stdout), (0, b"restored 12\n"))
        compare("only selected WAL", (selected / "db.v2" / WAL).read_bytes(), original[:end])
        compare("archive intact", wal.read_bytes(), data)
        restored(selected / "db.v2", 12)
    wal.write_bytes(original)
    wal.write_bytes(wal.read_bytes() + stale)
    refused(request(dest, refs, 12, end))
    compare("mixed surplus frames", list(dest.iterdir()), [])
    # The size field precedes the header CRC. A short read must not
    # bypass a length check once all four size bytes have arrived.
    for available in range(56, 60):
        data = original[:end + 52] + bytes(4) + original[end + 56:end + available]
        wal.write_bytes(data)
        refused(request(dest, refs, 12, end))
        compare("short header with impossible length", list(dest.iterdir()), [])
        compare("preserve short archive", wal.read_bytes(), data)
    combined = len(original) - end + len(stale)
    for size in (0, 75, 0xffffffff, combined, combined + 1):
        data = bytearray(original + stale)
        data[end + 52:end + 56] = size.to_bytes(4, "little")
        wal.write_bytes(data)
        refused(request(dest, refs, 12, end))
        compare("invalid surplus length", list(dest.iterdir()), [])
        compare("preserve malformed archive", wal.read_bytes(), data)

    # The inherited checkpoint is a valid publication with an empty WAL.
    checkpoint = contents(db)
    compare("empty at switch", checkpoint[WAL], b"")
    refs = publication(root / "empty", checkpoint, (checkpoint[HEAD], 0))
    wal = refs[2][0]
    wal.write_bytes(stale)
    refused(request(dest, refs, 10, 0))
    compare("legacy WAL with zero selected bytes", list(dest.iterdir()), [])
    wal.write_bytes(b"")
    result = subprocess.run(request(dest, refs, 10, 0), capture_output=True, timeout=10)
    compare("empty WAL", (result.returncode, result.stdout), (0, b"restored 10\n"))


def dependency_staging(root, files, points):
    # Even a matching object digest cannot override the manifest or head.
    store = root / "dependencies"
    refs = publication(store, files, points[12])
    head, end = points[12]
    target = root / "dependency-retry"
    target.mkdir(mode=0o700)
    old = json.loads(Path(__file__).with_name("vectors").joinpath("legacy_stores.json").read_text())[0]
    legacy = bytes.fromhex(old["db/log-0/wal"])
    last = refs[-1][0].read_bytes()
    wal = files[WAL]
    for label, index, data in [
        ("legacy run", 3, legacy),
        ("legacy last run", -1, legacy),
        ("missing last run", -1, None),
        ("short last run", -1, last[:-1]),
        ("last run checksum", -1, last[:-1] + bytes([last[-1] ^ 1])),
        ("selected WAL", 2, wal[:end - 1] + bytes([wal[end - 1] ^ 1]) + wal[end:]),
    ]:
        objects = refs.copy()
        path = refs[index][0]
        original = path.read_bytes()
        if data is None:
            path.unlink()
        else:
            path.write_bytes(data)
            objects[index] = (path, hashlib.sha256(data[:end] if index == 2 else data).hexdigest())
        before = contents(store)
        refused(request(target, objects, 12, end))
        compare("no staging for " + label, list(target.iterdir()), [])
        compare("preserve " + label, contents(store), before)
        path.write_bytes(original)
    refused(request(target, refs, 11, end))
    compare("no staging for wrong position", list(target.iterdir()), [])
    result = subprocess.run(request(target, refs, 12, end), capture_output=True, timeout=10)
    compare("retry original publication", (result.returncode, result.stdout), (0, b"restored 12\n"))
    expected = files | {HEAD: head, WAL: wal[:end],
                        Path("log2-1/lineage.v3"): restore_lineage(refs, 12, end)}
    compare("retry installed bytes", contents(target / "db.v2"), expected)


def host_faults(root, files, points):
    store = root / "objects"
    refs = publication(store, files, points[12])
    end = points[12][1]
    checked = 0

    def reject(objects=refs, position=12, extent=end, **ids):
        nonlocal checked
        target = root / f"rejected-{checked}"
        target.mkdir(mode=0o700)
        before = contents(store)
        refused(request(target, objects, position, extent, **ids))
        compare("unpublished", (target / "db.v2").exists(), False)
        compare("preserve inputs", contents(store), before)
        checked += 1

    occupied = root / "occupied"
    occupied.mkdir(mode=0o700)
    (occupied / "unrelated").write_bytes(b"keep")
    refused(request(occupied, refs, 12, end))
    compare("preserve unrelated target", contents(occupied), {Path("unrelated"): b"keep"})
    # A content digest alone used to be a valid key. Even a valid new
    # manifest under that name must be refused before staging a restore.
    legacy = store / refs[0][1]
    legacy.write_bytes(refs[0][0].read_bytes())
    dest = root / "legacy-key"
    dest.mkdir(mode=0o700)
    refused(request(dest, [(legacy, refs[0][1]), *refs[1:]], 12, end))
    compare("legacy name refusal", list(dest.iterdir()), [])
    compare("legacy object intact", legacy.read_bytes(), refs[0][0].read_bytes())
    for name in ("selected", "lineage", "identity", "current", "head", "wal", "run-1-0"):
        key = store / name
        key.write_bytes(refs[0][0].read_bytes())
        refused(request(dest, [(key, refs[0][1]), *refs[1:]], 12, end))
        compare("legacy key " + name, list(dest.iterdir()), [])
        compare("legacy input " + name, key.read_bytes(), refs[0][0].read_bytes())
    reject(database=1)
    reject(database=3)
    reject(generation=2)
    reject(position=11)
    reject(position=13)
    reject(extent=2**64 - 1)
    # Even a digest matching the supplied extent cannot replace head evidence.
    for size in (points[11][1], end + 1, len(files[WAL])):
        wal = (store / WAL, hashlib.sha256(files[WAL][:size]).hexdigest())
        reject([*refs[:2], wal, *refs[3:]], extent=size)
    reject(refs[:-1])
    reject(refs + refs[-1:])
    reject([*refs[:3], *reversed(refs[3:])])
    for i, (path, _) in enumerate(refs):
        data = path.read_bytes()
        path.unlink()
        reject()
        path.write_bytes(data)
        # Valid internal checksums are not sufficient for a different object.
        reject([*refs[:i], (path, "0" * 64), *refs[i + 1:]])
        size = end if path == store / WAL else len(data)
        corrupt = data[:size - 1] + bytes([data[size - 1] ^ 1])
        path.write_bytes(corrupt)
        reject([*refs[:i], (path, hashlib.sha256(corrupt).hexdigest()), *refs[i + 1:]])
        path.write_bytes(data)
    return checked


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        lineage(root)
        plans = schedules(root)
        files, points = archive(root / "source")
        kills = 0
        for position, stop in plans:
            db = root / f"{position}-{stop}"
            stage(db, files, points[position])
            if stop != "-":
                interrupt(db, "inspect", stop)
                kills += 1
            restored(db, position)
        damaged = damage(root, files, points)
        compare("reached", (kills, damaged), (4, 4))
        controls(root, files, points)
        staged_lineage(root, files, points)
        legacy_staging(root, files, points)
        host_cases(root, files, points, plans)
        dependency_staging(root, files, points)
        rejected = host_faults(root, files, points)
        print(f"Host restore: {len(plans)} schedules, {kills} process kills, {rejected} rejected publications.")
        print(f"ArchiveRestore: {len(plans)} TLC schedules, {kills} process kills, {damaged} damaged inputs, "
              "early admission, surplus replay and silent fallback rejected.")
