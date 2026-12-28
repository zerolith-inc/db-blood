"""Exercise standalone bootstrap and refusal through the real foreground server."""
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile

local = runpy.run_path(str(Path(__file__).resolve().parents[1] / "local_process.py"))
keys = {"identity": "identity.v2", "db/current": "db.v2/current.v3",
        "db/log-0/head": "db.v2/log2-0/head.v2", "db/log-0/wal": "db.v2/log2-0/wal.v2"}


def snapshot(root):
    return {str(p.relative_to(root)): None if p.is_dir() else p.read_bytes()
            for p in root.rglob("*")}


def rejection(binary, root, files):
    with tempfile.TemporaryDirectory(dir=root) as name:
        data = Path(name)
        for key, value in files.items():
            f = data / key
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(value)
        before = snapshot(data)
        local["refused"](binary, data, local["free_port"](), "damaged store")
        if snapshot(data) != before:
            raise AssertionError(("modified on refusal", list(files)))


def create(binary, data):
    data.mkdir(mode=0o700)
    for attempt in range(2):
        with local["running"](binary, data, local["free_port"]()) as (_, conn):
            if not attempt:
                conn.execute("CREATE TABLE t (id bigint PRIMARY KEY)")
            if conn.execute("SELECT * FROM t").fetchall() != []:
                raise AssertionError("unexpected rows")
    return {k: v for k, v in snapshot(data).items() if v is not None}


def legacy_cuts(kv, root, wal):
    # Even an empty or three-byte tail would be ambiguous under the new
    # name. The old key alone must fence recovery for every cut.
    db = root / "cuts"
    db.mkdir()
    subprocess.run([kv, db, "init", "-"], check=True, capture_output=True, timeout=10)
    for end in range(len(wal) + 1):
        (db / "wal").write_bytes(wal[:end])
        before = snapshot(db)
        result = subprocess.run([kv, db, "inspect", "-"], capture_output=True, timeout=10)
        if (result.returncode, result.stdout, snapshot(db)) != (1, b"refused\n", before):
            raise AssertionError(("legacy WAL", end))
    return len(wal) + 1


def check(binary, kv, root):
    local["configure"](root)
    a, b = (create(binary, root / name) for name in ("a", "b"))
    if a["identity.v2"][5:21] == b["identity.v2"][5:21]:
        raise AssertionError("identical new databases")
    for path in keys.values():
        rejection(binary, root, a | {path: b[path]})

    # Never collect another database that was placed under a stale log name.
    misplaced = {"db.v2/log2-1/" + path.removeprefix("db.v2/"): data
                 for path, data in b.items() if path.startswith("db.v2/")}
    rejection(binary, root, a | misplaced)

    # Captured with 19640ef after CREATE TABLE t1 / t3 and verified by
    # reopening each database. Never synthesize old bytes from new output.
    fixtures = Path(__file__).resolve().parents[1] / "vectors" / "legacy_stores.json"
    one, three = [{k: bytes.fromhex(v) for k, v in f.items()} for f in json.loads(fixtures.read_text())]
    for current, old, tmp in (
        ("db/current", one["db/current"], "db.v2/.current.v3.blood-tmp-7-8"),
        ("db/log-0/head", one["db/log-0/head"], "db.v2/log2-0/.head.v2.blood-tmp-7-8"),
        ("db/log-0/head", one["db/log-0/head"], "db.v2/log2-77/.head.v2.blood-tmp-7-8"),
    ):
        new = keys[current]
        for bad in (old, b[new], b[new][:20], bytes(20) + old):
            rejection(binary, root, a | {tmp: bad})
        rejection(binary, root, a | {tmp.split(".blood-tmp-")[0] + ".blood-tmp-bad": a[new]})
        # An unsynced write can leave the full length with only zeroes.
        for image in (b"", a[new][:3], a[new][:19], a[new], bytes(len(a[new]))):
            scratch = root / "scratch"
            shutil.copytree(root / "a", scratch)
            file = scratch / tmp
            file.parent.mkdir(exist_ok=True)
            file.write_bytes(image)
            with local["running"](binary, scratch, local["free_port"]()) as (_, conn):
                if conn.execute("SELECT * FROM t").fetchall() != []:
                    raise AssertionError("temporary file was promoted")
            shutil.rmtree(scratch)
    # Captured with 2db429e command.prepare for t/d/agent, branch drop id:7
    # and request ID r. The target ID precedes the format tag.
    journal = bytes.fromhex(
        "07000000000000005a434a310100000000000000740100000000000000640500"
        "0000000000006167656e74010000000000000072060000000000000044454c45"
        "54450b000000000000002f6272616e636865732f3712000000000000007b2272"
        "6571756573745f6964223a2272227dced73ee2"
    )
    wal = keys["db/log-0/wal"]
    repair = a | {wal: a[wal] + b"ZW"}
    rejection(binary, root, repair | {"db.v2/run2-3-7": journal})
    # A full copy or a single displaced file under a different generation
    # is not evidence of an interrupted switch.
    for leaf in ("head.v2", "wal.v2"):
        rejection(binary, root, repair | {"db.v2/log2-77/" + leaf: a["db.v2/log2-0/" + leaf]})
    for n, old in [(1, one), (3, three)]:
        if old["identity"][:37] != b"ZID1\0" + bytes([n]) * 16 + bytes([2]) * 16:
            raise AssertionError("legacy identity")
        rejection(binary, root, old)
        rejection(binary, root, a | old)
        valid = (1).to_bytes(8, "little") + b"keep"
        wal = keys["db/log-0/wal"]
        repairable = a | {wal: a[wal] + b"ZW", "db.v2/run2-3-1": valid}
        # Even a file named for the little-endian ID at its start can be
        # a complete legacy record. Never collect it as an abandoned run.
        for value in old.values():
            run_id = int.from_bytes(value[:8], "little")
            rejection(binary, root, repairable | {f"db.v2/run2-1-{run_id}": value})
        rejection(binary, root, repairable | {"db.v2/" + k: v for k, v in old.items()})
        rejection(binary, root, repairable | {
            "db.v2/head": old["db/log-0/head"], "db.v2/wal": old["db/log-0/wal"],
        })
        for key, value in old.items():
            rejection(binary, root, repairable | {"db.v2/" + Path(key).name: value})
        for key in ("log2-01", "log2-+1", "log2-retired"):
            rejection(binary, root, repairable | {"db.v2/" + key + "/wal.v2": a[wal]})
        for name in ("run2-0-1", "run2-1-1"):
            rejection(binary, root, a | {"db.v2/" + name: old["db/log-0/wal"]})
        for name in ("run2-0-1", "run2-01-1", "run2-1-01", "run2-1-2"):
            rejection(binary, root, a | {"db.v2/" + name: valid})
        for path, new in keys.items():
            rejection(binary, root, a | {new: old[path]})
        for path, value in {
            "db.v2/.current.blood-tmp-7-8": old["db/current"],
            "identity": old["identity"], "db.v2/current": old["db/current"],
            "db.v2/log-77/wal": old["db/log-0/wal"], "db.v2/run-7-1": b"keep",
            "db.v2/log2-0/wal": old["db/log-0/wal"], "db.v2/log2-0/head": old["db/log-0/head"],
            "db.v2/log2-77/wal.v2": old["db/log-0/wal"],
            "db.v2/log2-0/lineage": b"ZAL1", "db.v2/log2-0/lineage.v3": b"ZAL2",
        }.items():
            # A torn new tail and an obsolete run make early repair or GC observable.
            wal = keys["db/log-0/wal"]
            for run in (b"keep", valid):
                rejection(binary, root, a | {path: value, wal: a[wal] + b"ZW", "db.v2/run2-7-1": run})
        wal = keys["db/log-0/wal"]
        rejection(binary, root, a | {wal: a[wal] + old["db/log-0/wal"]})
        # Collection must validate every frame of an abandoned generation,
        # even if the first frame belongs to this database.
        for suffix in (old["db/log-0/wal"], b[wal]):
            rejection(binary, root, a | {"db.v2/log2-77/wal.v2": a[wal] + suffix})
    cuts = legacy_cuts(kv, root, one["db/log-0/wal"])
    print(f"Storage format: two legacy stores, mixed generations, four foreign files and {cuts} WAL cuts refused.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        check(*sys.argv[1:], Path(directory))
