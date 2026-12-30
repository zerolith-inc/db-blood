"""Seeded native M3 replay. SimDisk edges 1/2/7 precede append or follow WAL/head sync."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import random
import runpy
import select
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
Copies = runpy.run_path(str(ROOT / "formal/branch_oracle.py"))["Copies"]
SITES = {1: "before_append", 2: "wal_synced", 7: "head_synced"}
SEEDS = range(12)


def generate(seed):
    rng = random.Random(seed)
    # Enable sites once per run. Toss a second coin at each eligible batch.
    enabled = [edge for edge in SITES if rng.randrange(2)]
    calls = []

    def call(op, branch=0, edge=0, now=1):
        fields = [now, edge, op, branch]
        if op in ("seed", "delete", "link"):
            nodes = rng.sample(range(1, 5), 4)
            successors = dict(zip(nodes, nodes[1:] + nodes[:1]))
            fields.extend(successors[k] for k in range(1, 5))
        calls.append(" ".join(map(str, fields)))

    call("seed")
    call("fork")
    call("delete", 2)
    call("pin", 2)
    for _ in range(8):
        edge = rng.choice(enabled) if enabled and rng.randrange(2) else 0
        call("link", rng.choice([0, 2]), edge)
    call("drop", 2)
    call("checkpoint", now=100000)
    call("restore", 4, now=100000)
    call("release", 4, now=100000)
    call("checkpoint", now=100000)
    call("link", now=100000)  # Prove progress after recovery and expiry.
    return calls, enabled, rng.getstate()


def observe(executable, calls):
    replies = []
    with subprocess.Popen([executable, *calls], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            for call in calls:
                if not select.select([proc.stdout], [], [], 10)[0]:
                    raise TimeoutError(call)
                reply = proc.stdout.readline()
                if not reply:
                    raise AssertionError(("missing reply", call, replies))
                replies.append(reply.decode().strip())
                # Out-of-band notification. Until it arrives the independent
                # reader cannot open its handle and observe the writer's disk.
                proc.stdin.write(b"x")
                proc.stdin.flush()
            out, _ = proc.communicate(timeout=10)
            if proc.returncode:
                raise AssertionError(("probe exit", proc.returncode, replies))
        finally:
            if proc.poll() is None:
                proc.kill()
    return replies, out.decode().splitlines()


def require(condition, rule, *detail):
    if not condition:
        raise AssertionError(rule, *detail)


def invariant(rows, previous, deleted):
    # Check order before reducing a scan to a map. Traverse exactly one ring.
    keys = [key for key, _ in rows]
    require(keys == sorted(set(keys)), "scan order", rows)
    require(not deleted or 5 not in keys, "resurrection", rows)
    values = dict(rows)
    seen, at = set(), 1
    while at in values and at not in seen:
        seen.add(at)
        at = values[at][-1]
    require(at == 1 and seen == {1, 2, 3, 4}, "cycle", rows)
    stamps = {int.from_bytes(values[k][:8], "little") for k in seen}
    require(len(stamps) == 1 and min(stamps) >= previous, "stale version", rows)
    return min(stamps)


def verify(calls, replies, observations):
    copies = Copies()
    copies.images[0, 0] = {}
    lines = iter(observations)
    counts, last = Counter(), {}
    version, previous_time = 0, None

    def read(branch, selector, cut):
        line = next(lines, "").split()
        label = [str(step), str(branch), str(selector)]
        expected = "unavailable" if cut is None else str(cut[1])
        require(line[:4] == label + [expected], "view order or cut", label, expected, line)
        rows = [(int(key, 16), bytes.fromhex(value))
                for key, value in (field.split("=") for field in line[4:])]
        if cut and cut[1]:
            # The fork inherits key 5. Its first write deletes it forever.
            head = selector == "head"
            stamp = invariant(rows, last.get(branch, 0) if head else 0, branch != 0 and cut[1] >= 3)
            if head:
                last[branch] = stamp
            counts["cycles"] += 1
        image = copies.images[cut] if cut else {}
        require(rows == sorted(image.items()), "full copy", label, rows, image)

    for step, (call, reply) in enumerate(zip(calls, replies, strict=True), 1):
        now, edge, op, branch, *links = call.split()
        edge, branch = int(edge), int(branch)
        if edge != 1:  # A frame that crossed WAL sync must survive without a reply.
            version += 1
            if links:
                changes = {k: step.to_bytes(8, "little") + bytes([int(link)])
                           for k, link in enumerate(links, 1)}
                if op == "seed":
                    changes[5] = b"\x01"
                if op == "delete":
                    changes[5] = None
                copies.edit(version, branch, changes)
            elif op == "fork":
                copies.fork(version, "trial", branch)
            elif op == "pin":
                copies.pin(version, branch, None)
            elif op == "drop":
                copies.drop(version, branch)
            elif op == "restore":
                copies.restore(version, "trial", branch)
            elif op == "release":
                copies.release(version, branch)
            elif op == "checkpoint":
                if now != previous_time:
                    copies.expire(version)
                copies.publish(version)
            else:
                raise ValueError(call)
        previous_time = now
        if edge:
            require(reply == f"{step} {now} unknown {edge}", "missed cut", call, reply)
        else:
            prefix, _, edges = reply.rpartition(" ")
            require(prefix == f"{step} {now} ack {version}" and
                    (int(edges) > 7 if op == "checkpoint" else edges == "7"), "ack", call, reply)
        for b in copies.timeline:
            read(b, "head", copies.resolve(b, None))
            for v in range(step + 1):
                read(b, v, copies.resolve(b, v))
        for pin, cut in copies.pins.items():
            read(pin, "pin", cut)
        counts[SITES[edge] if edge else "ack"] += 1
    require(next(lines, None) is None, "extra view")
    return counts


def first_failure(executable, calls, rule):
    """Replay shorter prefixes without renumbering database identities."""
    for end in range(1, len(calls) + 1):
        prefix = calls[:end]
        trace = observe(executable, prefix)
        try:
            verify(prefix, *trace)
        except AssertionError as error:
            if error.args[0] == rule:
                return dict(rule=rule, calls=prefix, replies=trace[0], observations=trace[1])
            raise
    raise AssertionError(("could not reproduce", rule))


def controls(evidence):
    ring = [(i, b"\x01" + bytes(7) + bytes([i % 4 + 1])) for i in range(1, 5)]
    for rule, rows, previous in [
        ("scan order", ring + ring[:1], 0),
        ("resurrection", ring + [(5, b"\x01")], 0),
        ("cycle", ring[1:], 0),
        ("stale version", ring, 2),
    ]:
        try:
            invariant(rows, previous, True)
        except AssertionError as error:
            if error.args[0] == rule:
                continue
            raise
        raise AssertionError(("surviving control", rule))

    # Change one real implementation rule in a private build. Compilation
    # failures, crashes and unrelated mismatches never count as kills.
    with tempfile.TemporaryDirectory() as tmp:
        for src in ROOT.glob("*.blood"):
            shutil.copy(src, tmp)
        if (ROOT / "package.lock").exists():
            shutil.copy(ROOT / "package.lock", tmp)
        shutil.copytree(ROOT / "pkg", Path(tmp, "pkg"))
        path = Path(tmp, "pkg/branches/views.blood")
        src = path.read_text()
        site = "latest.insert(changes[i].key.clone(), i)"
        require(src.count(site) == 1, "unbuildable mutant: missing or ambiguous site")
        path.write_text(src.replace(site, "if !latest.contains(changes[i].key) { " + site + " }"))
        built = subprocess.run(["blood", "build", "zerolith.nativeprobe.main", "--release", "-o", "mutant"],
                               cwd=tmp, timeout=120)
        require(built.returncode == 0, "unbuildable first-write-wins mutant")
        calls = generate(0)[0]
        executable = Path(tmp, "mutant")
        trace = observe(executable, calls)
        try:
            verify(calls, *trace)
        except AssertionError as error:
            if error.args[0] != "resurrection":
                raise
            witness = first_failure(executable, calls, "resurrection")
            require(len(witness["calls"]) == 3, "unexpected killing prefix", witness)
            (evidence / "first-write-wins.json").write_text(json.dumps(witness))
            return
        raise AssertionError("surviving first-write-wins mutant")


if __name__ == "__main__":
    evidence = ROOT / "target/evidence"
    evidence.mkdir(exist_ok=True, parents=True)
    controls(evidence)
    totals = Counter()
    report = dict(revision=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                  generator=sha256(Path(__file__).read_bytes()).hexdigest(), initial="empty main@0",
                  sites=SITES, cases=[])
    artifact = evidence / "native-replay.json"
    for seed in SEEDS:
        schedule = generate(seed)
        calls, enabled, _ = schedule
        attempts = []
        case = dict(seed=seed, enabled=enabled, calls=calls)
        report["cases"].append(case)
        try:
            for _ in range(3):
                replay = generate(seed)
                require(replay == schedule, "generator drift")
                trace = observe(sys.argv[1], replay[0])
                attempts.append(trace)
                require(trace == attempts[0], "replay drift")
            case["replays"] = len(attempts)
            case["replies"], case["observations"] = trace
            case["counts"] = verify(calls, *trace)
            totals.update(case["counts"])
        except Exception as error:
            case.update(error=repr(error), attempts=attempts)
            artifact.write_text(json.dumps(report))
            error.add_note(f"M3 replay seed={seed} calls={calls}")
            if isinstance(error, AssertionError) and error.args and "observations" in case:
                case["witness"] = first_failure(sys.argv[1], calls, error.args[0])
                artifact.write_text(json.dumps(report))
            raise
    artifact.write_text(json.dumps(report))
    require(all(totals[site] for site in SITES.values()), "unreached fault", totals)
    print(f"M3 replay: {len(SEEDS)} seeds x 3, {dict(totals)}, first-write-wins mutant killed")
