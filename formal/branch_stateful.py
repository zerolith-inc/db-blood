"""Generate shrinkable native branch schedules against eager copies."""
from collections import Counter
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

from hypothesis import given, seed, settings, strategies as st

oracle = runpy.run_path(str(Path(__file__).with_name("branch_process.py")))
Copies, lines, compare = oracle["Copies"], oracle["lines"], oracle["compare"]
SEED = 1807
EXAMPLES = 64

# A reader is the last reference to the deletion at cut 3 during GC.
READER = [("edit", 0, 49, 2), ("fork", 0, None), ("edit", 2, 49, 0), ("pin", 2, None),
          ("read", 4), ("drop", 2), ("release", 4), ("expire",), ("close",),
          ("fork", 0, 1), ("checkpoint",), ("reopen",)]


def choose(draw, c, version):
    ops = ["edit", "edit", "checkpoint", "expire"]
    if version:
        ops.append("reopen")
    if len(c.names) < 4:
        ops.append("fork")
        if c.pins:
            ops.append("restore")
    if len(c.names) > 1:
        ops.append("drop")
    if len(c.pins) < 3:
        ops.append("pin")
    if c.pins:
        ops.append("release")
        if not c.readers:
            ops.append("read")
    if c.readers:
        ops.append("close")
    op = draw(st.sampled_from(ops))
    if op in ("read", "release", "restore"):
        return op, draw(st.sampled_from(list(c.pins)))
    if op == "drop":
        return op, draw(st.sampled_from(list(c.names)[1:]))
    if op in ("pin", "fork", "edit"):
        branch = draw(st.sampled_from(list(c.names)))
        if op == "edit":
            return op, branch, draw(st.sampled_from([49, 50, 255])), draw(st.integers(0, 4))
        # Explicit selectors include expired and pre-creation positions.
        return op, branch, draw(st.one_of(st.none(), st.integers(0, version)))
    return (op,)


def view(c, label, cut):
    return f"{label} {cut[1]}" + "".join(f" {k.hex()}={v.hex()}" for k, v in sorted(c.images[cut].items()))


def schedule(draw):
    c = Copies()
    c.images[0, 0] = {}
    version, now = 0, 1
    calls, expected = [], []
    count = len(READER) if draw is None else draw(st.integers(1, 32)) + 1
    for step in range(1, count + 1):
        if draw is None:
            op, *args = READER[step - 1]
        elif step == count:
            op, args = "reopen", []
        else:
            op, *args = choose(draw, c, version)
        if op == "expire":
            now += 86401
            c.expire(version)
            op = "checkpoint"
        calls.append(" ".join("head" if x is None else str(x) for x in (now, op, *args)))
        if op == "read":
            compare("acquire reference reader", c.read(0, *args), None)
        elif op == "close":
            c.close(version, 0)
        elif op == "reopen":
            c.readers.clear()
        else:
            t = version + 1
            if op == "edit":
                branch, key, v = args
                value = None if v == 0 else b"" if v == 1 else bytes([v])
                error = c.edit(t, branch, {bytes([key]): value})
            elif op == "checkpoint":
                error = c.publish(t)
            elif op in ("fork", "restore"):
                error = getattr(c, op)(t, step, *args)
            else:
                error = getattr(c, op)(t, *args)
            if error is None:
                version = t
                expected.append(f"ack {version}")
            else:
                assert error == "unavailable"
                expected.append("invalid")
        expected.extend(lines(c))
        expected.extend(view(c, f"pin {i}", cut) for i, cut in c.pins.items())
        expected.extend(view(c, "reader", cut) for cut in c.readers.values())
    return calls, expected


def main(executable):
    evidence = Path("target/evidence/branch-stateful.json")
    evidence.parent.mkdir(exist_ok=True, parents=True)
    report = dict(seed=SEED, revision=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
                  cases=[])
    counts = Counter()

    def run(draw=None):
        calls, expected = schedule(draw)
        case = dict(calls=calls)
        with tempfile.TemporaryDirectory() as root:
            try:
                proc = subprocess.run([executable, root, *calls], capture_output=True, text=True, timeout=10)
                case.update(observed=proc.stdout.splitlines(), status=proc.returncode)
                proc.check_returncode()
                compare(calls, case["observed"], expected)
            except Exception as error:
                case.update(error=repr(error), expected=expected)
                evidence.write_text(json.dumps(dict(report, failure=case)))
                raise
        report["cases"].append(case)
        counts.update(call.split()[1] for call in calls)
        return case["observed"]

    observed = run()
    last = max(i for i, row in enumerate(observed) if row.startswith("reader "))
    compare("held deletion", observed[last], "reader 3")
    wrong = observed.copy()
    wrong[last] += " 31=02"
    try:
        compare("resurrected reader", wrong, observed)
    except AssertionError:
        pass
    else:
        raise AssertionError("accepted a reader falling back to the parent")

    @seed(SEED)
    @settings(max_examples=EXAMPLES, database=None, deadline=None)
    @given(st.data())
    def generated(data):
        run(data.draw)

    generated()
    assert len(report["cases"]) >= EXAMPLES + 1
    assert set(counts) == {"edit", "fork", "drop", "pin", "restore", "read", "release", "close",
                           "checkpoint", "reopen"}
    evidence.write_text(json.dumps(report))
    print(f"M3 stateful: {len(report['cases'])} schedules, {dict(counts)}, reader resurrection rejected")


if __name__ == "__main__":
    main(sys.argv[1])
