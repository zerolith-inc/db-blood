"""M3: compare a native process with eager copies, including both sides of every diff."""
import itertools
from pathlib import Path
import runpy
import select
import signal
import subprocess
import sys
import tempfile

Copies = runpy.run_path(str(Path(__file__).with_name("branch_oracle.py")))["Copies"]


def value(v):
    return "-" if v is None else v.hex()


def lines(copies):
    heads = [history[-1] for history in copies.timeline.values()]
    for branch, cut in heads:
        rows = copies.images[branch, cut]
        yield f"view {branch} {cut}" + "".join(f" {k.hex()}={v.hex()}" for k, v in sorted(rows.items()))
    for left, right in itertools.product(heads, repeat=2):
        base, lhs, rhs = copies.diff(left, right)
        yield f"diff {left[1]} {right[1]} {base[1]}" + "".join(
            f" {side}{k.hex()}={value(old)}>{value(new)}"
            for side, edits in (("L", lhs), ("R", rhs)) for k, old, new in edits)


def scenario():
    c = Copies()
    c.images[0, 0] = {}
    yield "init", list(lines(c))
    c.edit(1, 0, {b"1": b"base", b"2": b"keep"})
    yield "seed", list(lines(c))
    c.fork(2, "trial", 0)
    yield "fork", list(lines(c))
    c.edit(3, 0, {b"1": b"parent"})
    yield "parent", list(lines(c))
    c.edit(4, 2, {b"1": None, b"2": b"child"})
    yield "child", list(lines(c))
    c.pin(5, 2, 4)
    yield "pin", list(lines(c))
    c.fork(6, "leaf", 2)
    yield "leaf", list(lines(c))
    c.edit(7, 2, {b"1": b"obsolete"})
    yield "advance", list(lines(c))
    c.drop(8, 2)
    yield "drop", list(lines(c))
    c.restore(9, "restored", 5)
    yield "restore", list(lines(c))
    c.expire(10)
    c.gc(10)
    yield "collect", list(lines(c))
    c.edit(11, 9, {b"2": b"", b"\xff": b"\x00"})
    yield "edit", list(lines(c))
    c.release(12, 5)
    yield "release", list(lines(c))
    c.gc(13)
    yield "collect-again", list(lines(c))


def compare(action, actual, expected):
    if actual != expected:
        raise AssertionError((action, actual, expected))


def controls(cases):
    final = cases["collect"]
    assert final[:3] == ["view 0 3 31=706172656e74 32=6b656570", "view 6 6 32=6368696c64",
                         "view 9 9 32=6368696c64"]
    assert "diff 6 9 4" in final
    for row, replacement in ((final[1], final[1] + " 31=62617365"), ("diff 6 9 4", "diff 6 9 1")):
        try:
            compare("counterexample", [replacement if x == row else x for x in final], final)
        except AssertionError:
            continue
        raise AssertionError("accepted resurrection or a wrong base")


def invoke(db, action, expected=None):
    p = subprocess.run([sys.argv[1], db, action, "-"], capture_output=True, text=True, timeout=10)
    compare(action, (p.returncode, p.stdout.splitlines()),
            (1, ["refused"]) if expected is None else (0, expected))


def interrupt(db, action, stop):
    with subprocess.Popen([sys.argv[1], db, action, stop], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as child:
        try:
            if not select.select([child.stdout], [], [], 10)[0] or child.stdout.read1() != b"paused\n":
                raise AssertionError((action, stop))
            invoke(db, "inspect")  # Exclusive even across a generation change.
        finally:
            child.kill()
            child.wait(timeout=10)
        compare(stop, child.returncode, -signal.SIGKILL)


def lifecycle(db, cases):
    db.mkdir()
    for action, expected in cases.items():
        if action == "fork":
            # The unflushed parent shares its log. Neither a copy nor a checkpoint.
            size = (db / "log2-0/wal.v2").stat().st_size
        if action == "collect":
            assert b"obsolete" in (db / "log2-0/wal.v2").read_bytes()
        invoke(db, action, expected)
        invoke(db, "inspect", expected)
        if action == "fork":
            tail = (db / "log2-0/wal.v2").read_bytes()[size:]
            assert tail and b"base" not in tail and b"keep" not in tail and not list(db.glob("run2-*"))
        if action == "collect":
            parent = db / "run2-1-1"
            assert b"base" in parent.read_bytes()
            stat = parent.stat()
            assert not any(b"obsolete" in p.read_bytes() for p in db.rglob("*") if p.is_file())
    assert parent.stat().st_ino == stat.st_ino and parent.stat().st_mtime_ns == stat.st_mtime_ns
    invoke(db, "inspect", cases["collect-again"])
    for file in (db / "current.v3", parent, db / "log2-2/head.v2", db / "log2-2/wal.v2"):
        data = file.read_bytes()
        file.unlink()
        invoke(db, "inspect")
        if data:
            broken = data[:-1] + bytes([data[-1] ^ 1])
            file.write_bytes(broken)
            invoke(db, "inspect")
            assert file.read_bytes() == broken
        file.write_bytes(data)
    invoke(db, "inspect", cases["collect-again"])


def mixed_history(root, cases):
    # Two independently restored directories, same database IDs and
    # generation number. A valid suffix must belong to its exact checkpoint.
    a, b = root / "left", root / "right"
    for db in (a, b):
        db.mkdir()
        for action in cases:
            if action == "edit":
                break
            if db == b and action == "child":
                action = "parent"
            subprocess.run([sys.argv[1], db, action, "-"], check=True,
                           stdout=subprocess.DEVNULL, timeout=10)
    invoke(a, "edit", cases["edit"])
    subprocess.run([sys.argv[1], b, "release", "-"], check=True, stdout=subprocess.DEVNULL, timeout=10)
    assert (a / "current.v3").read_bytes() != (b / "current.v3").read_bytes()
    for name in ("log2-1/head.v2", "log2-1/wal.v2"):
        (a / name).write_bytes((b / name).read_bytes())
    before = {p: p.read_bytes() for p in a.rglob("*") if p.is_file()}
    invoke(a, "inspect")
    assert before == {p: p.read_bytes() for p in a.rglob("*") if p.is_file()}


def crashes(db, cases, stop):
    db.mkdir()
    for action, expected in cases.items():
        if action == "collect":
            before = (db / "current.v3").read_bytes()
            interrupt(db, action, stop)
            compare(stop, (db / "current.v3").read_bytes() == before, stop == "sealed")
            for _ in range(2):
                invoke(db, "inspect", expected)
            if stop == "sealed":
                invoke(db, action, expected)
        elif action == "fork":
            interrupt(db, action, "wal_synced")
            invoke(db, "inspect", expected)
        else:
            invoke(db, action, expected)


if __name__ == "__main__":
    cases = dict(scenario())
    controls(cases)
    print(f"M3 reference: {len(cases)} stages, resurrection and wrong base rejected")
    if len(sys.argv) == 2:
        with tempfile.TemporaryDirectory() as root:
            lifecycle(Path(root, "normal"), cases)
            mixed_history(Path(root), cases)
            for stage in ("sealed", "switched"):
                crashes(Path(root, stage), cases, stage)
        print("M3 native: copies, diffs, shared parent, GC, corruption and 4 process kills checked")
