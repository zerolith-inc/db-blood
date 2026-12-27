"""Generate and shrink changes to identities, cuts and references together."""
import sys
from pathlib import Path

from hypothesis import given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
from branch_oracle import MAIN, Trace

operations = st.sampled_from(["edit", "fork", "drop", "pin", "restore", "read",
                              "release", "close", "expire", "gc"])
index = st.integers(0, 7)


@given(st.lists(st.tuples(operations, index, index), min_size=1, max_size=40))
@settings(derandomize=True, database=None, max_examples=200, deadline=None)
def generated(events):
    trace = Trace("generated")
    model = trace.copies
    step = trace.step

    def choose(items, i):
        return sorted(items)[i % len(items)]

    for op, i, j in events:
        branch = choose(model.names, i)
        name = f"work-{j % 3}"
        collision = "occupied" if name in model.names.values() else None
        if op == "edit":
            step(op, branch, {f"row:{j % 3}": None if j < 3 else f"v{i}"})
        elif op == "fork":
            step(op, name, branch, error=collision)
        elif op == "drop" and len(model.names) > 1:
            step(op, choose(set(model.names) - {MAIN}, i))
        elif op == "pin":
            version = choose(model.timeline[branch], j)[1]
            if version not in model.positions:
                step(op, branch, version, error="unavailable")
                version = None  # The live head remains independently usable.
            step(op, branch, version)
        elif op == "restore" and model.pins:
            step(op, name, choose(model.pins, i), error=collision)
        elif op in ("read", "release") and model.pins:
            step(op, choose(model.pins, i))
        elif op == "close" and model.readers:
            step(op, choose(model.readers, i))
        elif op in ("expire", "gc"):
            step(op)
        else:
            # No applicable object. Probe a definitely absent immutable ID.
            step("edit", -1, {"row:1": "invalid"}, error="retired")
    step("gc")


if __name__ == "__main__":
    generated()
    print("Hypothesis: generated branch lifecycle histories match complete copies.")
