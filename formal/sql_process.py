"""M5 local retained_fork_recovery: real SQL, checkpoint GC and a surviving WAL."""
from pathlib import Path
import resource
import runpy
import shutil
import signal
import struct
import subprocess
import sys
import tempfile

# Both probes use kvcheck.Gate and refuse a second opener while paused.
process = runpy.run_path(str(Path(__file__).with_name("branch_process.py")))
interrupt, invoke = process["interrupt"], process["invoke"]


def verified(version, edits=0):
    # Count back from the checkpoint so earlier OID allocations don't matter.
    # After main: trial edit, pin, fork leaf. After leaf: drop trial, restore,
    # release, edit restored, drop restored, checkpoint.
    leaf = version - 6
    cut = version + edits if edits else leaf
    return [f"verified main {leaf - 3} leaf {leaf} {cut}"]


def check_head(data, commits, size):
    # Each new WAL generation starts at zero. ZHD2 stores the local version
    # and required prefix length after its magic and three 16-byte IDs.
    assert len(data) == 60 and data.startswith(b"ZHD2")
    process["compare"]("WAL head", struct.unpack_from("<QQ", data, 36), (commits, size))


def inspect_wal(db):
    return subprocess.run([sys.argv[1], db, "inspect-wal", "-"], text=True,
                          capture_output=True, timeout=10)


def duplicate_publication(db, version):
    # A same-value update advances the leaf but passes all row and index checks.
    duplicate = shutil.copytree(db, db.with_name("duplicate"))
    invoke(duplicate, "repeat", [])
    p = inspect_wal(duplicate)
    observed = p.stdout.splitlines()
    if p.returncode != 0 or observed != verified(version, 2) or observed == verified(version, 1):
        raise AssertionError(("missed duplicate publication", p.returncode, p.stdout, p.stderr))


def stale_checkpoint(db, version):
    # Remove just the synced, unpublished transaction in a private copy.
    # The old durable head still matches, so opening must succeed. Require
    # the SQL comparison itself to detect the missing commit.
    stale = shutil.copytree(db, db.with_name("stale"))
    (stale / "log2-1/wal.v2").write_bytes(b"")
    invoke(stale, "inspect", verified(version))
    p = inspect_wal(stale)
    if p.returncode != 1 or not p.stdout.startswith("mismatch child_only SELECT * FROM items ORDER BY id "):
        raise AssertionError(("missed stale leaf", p.returncode, p.stdout, p.stderr))


def short_write(db, frame, version):
    # Cap the actual append just before the second encoded heap row. The
    # writer must observe a short write, with no commit marker or ACK.
    assert frame.count(b"ZCR1") == 2
    limit = frame.rindex(b"ZCR1")
    prefix = frame[:limit]
    assert b"wal_only" in prefix and b"CMIT" not in prefix
    manifest, head, wal = db / "current.v3", db / "log2-1/head.v2", db / "log2-1/wal.v2"
    base, before = manifest.read_bytes(), head.read_bytes()
    limits = resource.getrlimit(resource.RLIMIT_FSIZE)
    # Inherit a blocked SIGXFSZ so a retry gets EFBIG and reaches the
    # uncertain-outcome barrier instead of terminating on the signal.
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGXFSZ})
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limits[1]))
        interrupt(db, "edit", "unknown")
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, limits)
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    assert wal.read_bytes() == prefix and head.read_bytes() == before
    for _ in range(2):
        invoke(db, "inspect", verified(version))
        assert wal.read_bytes() == b"" and head.read_bytes() == before and manifest.read_bytes() == base


def crashes(db, checkpoint, write):
    db.mkdir()
    interrupt(db, "prepare", checkpoint)
    old = db / "log2-0"
    if checkpoint == "switched":
        assert b"retired_only" in (old / "wal.v2").read_bytes()
    else:
        assert not old.exists()
    # The catalog metadata run starts with the reserved ID, ZBC1 and version.
    meta = (db / f"run2-1-{2**64 - 1}").read_bytes()
    assert meta[8:12] == b"ZBC1"
    version, = struct.unpack_from("<Q", meta, 12)
    manifest, head, wal = db / "current.v3", db / "log2-1/head.v2", db / "log2-1/wal.v2"
    base, before = manifest.read_bytes(), head.read_bytes()
    check_head(before, 0, 0)
    assert wal.read_bytes() == b""
    for _ in range(2):
        invoke(db, "inspect", verified(version))
        assert wal.read_bytes() == b"" and head.read_bytes() == before and manifest.read_bytes() == base
    assert not old.exists()
    assert not any(b"retired_only" in run.read_bytes() for run in db.glob("run2-*"))

    if write == "wal_synced":
        partial = shutil.copytree(db, db.with_name("partial"))
    interrupt(db, "edit", write)
    tail = wal.read_bytes()
    assert b"wal_only" in tail and manifest.read_bytes() == base
    stopped = head.read_bytes()
    if write == "wal_synced":
        assert stopped == before
        stale_checkpoint(db, version)
        short_write(partial, tail, version)
    else:
        check_head(stopped, 1, len(tail))

    interrupt(db, "inspect-wal", "replay")
    assert head.read_bytes() == stopped
    published = stopped if write == "ack" else None
    for _ in range(2):
        invoke(db, "inspect-wal", verified(version, 1))
        if published is None:
            published = head.read_bytes()
            check_head(published, 1, len(tail))
        assert wal.read_bytes() == tail and head.read_bytes() == published and manifest.read_bytes() == base
    if write == "ack":
        duplicate_publication(db, version)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        crashes(Path(root, "published"), "switched", "ack")
        crashes(Path(root, "collected"), "collected", "wal_synced")
    print("M5 local SQL: 7 process kills, repeated heap/index and schema checks, short write discarded, stale checkpoint rejected")
