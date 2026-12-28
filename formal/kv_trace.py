"""Enumerate KVTrace's finite language, then match complete native process traces."""
from itertools import product
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile

PROBE = Path(sys.argv[1]).resolve()
CUTS = ("before", "written", "wal_synced", "head_synced", "published", "ack", "-")
EDITS = {"a": {"01": "61", "02": "61"}, "b": {"01": None, "02": "", "03": "ff00"}}


def tlc(work, model, config):
    (work / f"{model}.cfg").write_text(config)
    result = subprocess.run(["tlc", "-workers", "1", model], cwd=work,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60)
    if result.returncode or "Model checking completed. No error has been found." not in result.stdout:
        raise AssertionError(result.stdout)
    return result.stdout


def language(work):
    shutil.copy(Path(__file__).with_name("KVTrace.tla"), work)
    out = tlc(work, "KVTrace", "INIT Seed\nNEXT Generate\nINVARIANT Cases\n")
    # The pinned TLC pretty-prints nested sequences over multiple lines.
    # This model emits only sequences of string literals, no other TLA values.
    cases = set()
    for block in re.split(r"(?m)^(?=<<|Model checking completed)", out):
        if not block.startswith("<<"):
            continue
        label, plan = json.loads(block.replace("<<", "[").replace(">>", "]"))
        key = tuple(map(tuple, plan))
        if label != "KV" or key in cases or len(key) != 2:
            raise AssertionError(block)
        cases.add(key)
    required = set(product(product(EDITS, CUTS), repeat=2))
    if cases != required:
        raise AssertionError(("unexpected TLC population", required ^ cases))
    return cases


def snapshots(wal):
    # Full copies, independent of the index and its search algorithm.
    versions = [{}]
    for batch in wal:
        rows = versions[-1].copy()
        for key, value in EDITS[batch].items():
            if value is None:
                rows.pop(key, None)
            else:
                rows[key] = value
        versions.append(rows)
    return [str(i) + "".join(f" {k}={v}" for k, v in sorted(rows.items()))
            for i, rows in enumerate(versions)]


def invoke(db, action, stop="-"):
    cmd = [PROBE, db, action, stop, "trace"]
    if stop == "-":
        return subprocess.check_output(cmd, stdin=subprocess.DEVNULL, text=True, timeout=10).splitlines()
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        out = b""
        try:
            while not out.endswith(b"paused\n"):
                if len(out) > 4096 or not select.select([proc.stdout], [], [], 10)[0]:
                    raise AssertionError(("missed stop", cmd, out))
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    raise AssertionError(("early exit", cmd, out))
                out += chunk
        finally:
            proc.kill()
            proc.wait(timeout=10)
        if proc.returncode != -signal.SIGKILL or proc.stdout.read():
            raise AssertionError(("failed to stop", cmd))
        return out.decode().splitlines()


def observe(output, rows):
    i = 0
    while i < len(output) and output[i].startswith("@"):
        i += 1
    if output[i:] != rows:
        raise AssertionError(dict(expected=rows, observed=output))
    return [stage[1:] for stage in output[:i]]


def run(db, plan):
    db.mkdir()
    if observe(invoke(db, "init"), snapshots([])) != ["opened"]:
        raise AssertionError("missing initial open")
    history, events = [], []
    for action, stop in plan:
        if stop != "before":
            history.append(action)
        rows = snapshots(history) if stop == "-" else ["paused"]
        events.append(observe(invoke(db, action, stop), rows))
    opens = [observe(invoke(db, "inspect"), snapshots(history)) for _ in range(2)]
    return plan, events, history, opens


def controls(trace):
    plan, (first, last), wal, opened = trace
    early = last.copy()
    early.remove("ack")
    early.insert(early.index("published"), "ack")
    for bad in (early, [s for s in last if s != "wal_synced"], last[1:], ["replay"] + last):
        yield plan, [first, bad], wal, opened
    yield plan, [first, last], wal, opened[:-1]
    yield plan, [first, last], wal, [opened[0], opened[1][:-1]]


def sequence(value):
    if isinstance(value, str):
        return json.dumps(value)
    return "<<" + ",".join(map(sequence, value)) + ">>"


def validate(work, traces):
    records = [f"<<{sequence(t)},TRUE>>" for t in traces.values()]
    sample = traces[(("a", "-"), ("b", "-"))]
    records.extend(f"<<{sequence(t)},FALSE>>" for t in controls(sample))
    (work / "Observed.tla").write_text(
        "---- MODULE Observed ----\nEXTENDS KVTrace\nData == <<\n" + ",\n".join(records) +
        "\n>>\nStart == Begin(Data)\nWalk == Follow(Data)\nAccept == Matches(Data)\n====\n")
    out = tlc(work, "Observed", "INIT Start\nNEXT Walk\nINVARIANT Accept\n")
    if f" {3 * len(records)} distinct states found" not in out:
        raise AssertionError(out)
    return len(records) - len(traces)


with tempfile.TemporaryDirectory() as tmp:
    work = Path(tmp)
    cases = language(work)
    traces = {}
    for i, plan in enumerate(sorted(cases)):
        try:
            traces[plan] = run(work / str(i), plan)
        except Exception as exc:
            raise AssertionError(("KVTrace", plan, str(exc))) from exc
    evidence = Path("target/evidence/kv-traces.json")
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(json.dumps(list(traces.values()), indent=2) + "\n")
    rejected = validate(work, traces)
    if rejected != 6:
        raise AssertionError(("unexpected negative controls", rejected))
    print(f"KVTrace: {len(cases)} TLC schedules, two reopens each, {rejected} invalid traces rejected.")
