"""Compare the controlled handoff runs, including their intermediate decisions."""
import json
from pathlib import Path
import re
import sys


def expected(prefix, arrival):
    final = prefix + ["C"]
    return [
        ["send1", ["A"]], ["sync1", ["A", "B"]],
        ["duplicate1", []], ["cached3", []], ["isolate1", prefix],
        ["promise3", 2], ["restart3", 2], ["append1to3", []],
        ["delayed3", []], ["fresh1", []], ["arrival1", arrival],
        ["fresh2", prefix], ["sync2", final], ["sync3", final],
        ["publish2", final], ["rejoin1", final],
    ]


def check(runs):
    # Key by the injected schedule, never by an observed read or final WAL.
    required = {f"{sync}-{reply}": expected(prefix, arrival)
                for sync, prefix in (("one", ["A"]), ("two", ["A", "B"]))
                for reply, arrival in (("drop", []), ("deliver", ["A"]))}
    if runs != required:
        raise AssertionError(("unexpected handoff histories", runs, required))


def challenge(runs):
    # Even correct final rows cannot excuse a missing event or a fresh
    # success from 1 disguised as delivery of the packet in flight.
    trace = runs["two-deliver"]
    for bad in (trace[:-1], trace[:9] + [["fresh1", ["A"]]] + trace[10:],
                trace[:11] + [["fresh2", ["A"]]] + trace[12:]):
        try:
            check({**runs, "two-deliver": bad})
        except AssertionError:
            continue
        raise AssertionError(("accepted invalid observations", bad))


def witnesses(log):
    # TLC prints only sequences of strings and integers, sometimes multiline.
    runs = {}
    for block in re.split(r"(?m)^(?=<<|Model checking completed)", log):
        if not block.startswith("<<"):
            continue
        trace = json.loads(block.replace("<<", "[").replace(">>", "]"))
        events = dict(trace)
        sync = "two" if events["isolate1"] == ["A", "B"] else "one"
        reply = "deliver" if events["arrival1"] else "drop"
        key = f"{sync}-{reply}"
        if key in runs:
            raise AssertionError(("duplicate TLC witness", key))
        runs[key] = trace
    return runs


if __name__ == "__main__":
    runs = witnesses(Path(sys.argv[1]).read_text())
    check(runs)
    challenge(runs)
    target = Path(__file__).resolve().parents[2] / "target/evidence/quorum-handoff.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(runs, indent=2, sort_keys=True) + "\n")
    print(f"Handoff: {len(runs)} complete TLC traces, AC and ABC after rejoin.")
