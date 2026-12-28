"""M5 local retained_fork_recovery: real SQL, checkpoint GC and a surviving WAL."""
from pathlib import Path
import resource
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile

# Both probes use kvcheck.Gate and refuse a second opener while paused.
process = runpy.run_path(str(Path(__file__).with_name("branch_process.py")))
interrupt, invoke = process["interrupt"], process["invoke"]


def stale_checkpoint(db):
    # Remove just the synced, unpublished transaction in a private copy.
    # The old durable head still matches, so opening must succeed. Only the
    # SQL comparison can tell that a recoverable commit was skipped.
    stale = shutil.copytree(db, db.with_name("stale"))
    (stale / "log-1/wal").write_bytes(b"")
    invoke(stale, "inspect", ["verified"])
    p = subprocess.run([sys.argv[1], stale, "inspect-wal", "-"], text=True,
                       capture_output=True, timeout=10)
    if p.returncode != 1 or not p.stdout.startswith("mismatch child_only SELECT * FROM items ORDER BY id "):
        raise AssertionError(("missed stale leaf", p.returncode, p.stdout, p.stderr))


def short_write(db, frame):
    # Cap the actual append just before the second encoded heap row. The
    # writer must observe a short write, with no commit marker or ACK.
    assert frame.count(b"ZCR1") == 2
    limit = frame.rindex(b"ZCR1")
    prefix = frame[:limit]
    assert b"wal_only" in prefix and b"CMIT" not in prefix
    manifest, head, wal = db / "current", db / "log-1/head", db / "log-1/wal"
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
        invoke(db, "inspect", ["verified"])
        assert wal.read_bytes() == b"" and head.read_bytes() == before and manifest.read_bytes() == base


def crashes(db, checkpoint, write):
    db.mkdir()
    interrupt(db, "prepare", checkpoint)
    old = db / "log-0"
    if checkpoint == "switched":
        assert b"retired_only" in (old / "wal").read_bytes()
    else:
        assert not old.exists()
    for _ in range(2):
        invoke(db, "inspect", ["verified"])
    assert not old.exists()
    assert not any(b"retired_only" in run.read_bytes() for run in db.glob("run-*"))

    manifest, head, wal = db / "current", db / "log-1/head", db / "log-1/wal"
    base, before = manifest.read_bytes(), head.read_bytes()
    assert wal.read_bytes() == b""
    if write == "wal_synced":
        partial = shutil.copytree(db, db.with_name("partial"))
    interrupt(db, "edit", write)
    tail = wal.read_bytes()
    assert b"wal_only" in tail and manifest.read_bytes() == base
    assert (head.read_bytes() == before) == (write == "wal_synced")
    if write == "wal_synced":
        stale_checkpoint(db)
        short_write(partial, tail)

    interrupt(db, "inspect-wal", "replay")
    for _ in range(2):
        invoke(db, "inspect-wal", ["verified"])
        assert wal.read_bytes() == tail and head.read_bytes() != before


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        crashes(Path(root, "published"), "switched", "ack")
        crashes(Path(root, "collected"), "collected", "wal_synced")
    print("M5 local SQL: 7 process kills, repeated heap/index and schema checks, short write discarded, stale checkpoint rejected")
