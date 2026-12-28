"""M7: restore a selected range of real Blood journal files after source disk loss.

The archive and published byte ranges are fixtures. Only local replay, locking,
reopening and the logical observations below are exercised on the product.
"""
from itertools import product
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile

branch = runpy.run_path(str(Path(__file__).with_name("branch_process.py")))
invoke, interrupt, compare = (branch[k] for k in ("invoke", "interrupt", "compare"))
cases = dict(branch["scenario"]())
WAL, HEAD = Path("log-1/wal"), Path("log-1/head")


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


def archive(db):
    db.mkdir()
    points = {}
    for action, expected in cases.items():
        invoke(db, action, expected)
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
    for name in (Path("run-1-1"), WAL):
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


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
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
    print(f"ArchiveRestore: {len(plans)} TLC schedules, {kills} process kills, {damaged} damaged inputs, "
          "early admission, surplus replay and silent fallback rejected.")
