"""Require reachable fork/recovery results and distinguish four wrong transitions."""

from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

FORMAL = Path(__file__).resolve().parents[1]
MODEL = (FORMAL / "ForkRecovery.tla").read_text()
CONFIG = (FORMAL / "ForkRecovery.cfg").read_text()
OLD, NEW, ABSENT = "<<FALSE, 10, 10>>", "<<TRUE, 11, 11>>", "<<>>"


def states(text):
    for block in re.split(r"^State \d+:.*$", text, flags=re.M)[1:]:
        state = dict(re.findall(r"^/\\ (\w+) = (.+)$", block, re.M))
        # The log can span lines. Retain both event kinds even during partial replay.
        state["order"] = "".join(re.findall(r'kind \|-> "([PF])"', block))
        yield state


def run(source, violation=None):
    with TemporaryDirectory() as tmp:
        Path(tmp, "ForkRecovery.tla").write_text(source)
        Path(tmp, "ForkRecovery.cfg").write_text(CONFIG)
        result = subprocess.run(
            ["tlc", "-workers", "1", "-dump", "graph", "ForkRecovery.tla"],
            cwd=tmp, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=60,
        )
        log = result.stdout
        if violation is None:
            if result.returncode or "Model checking completed. No error has been found." not in log:
                raise SystemExit(log)
            return list(states(Path(tmp, "graph.dump").read_text()))
        if result.returncode != 12 or f"Error: Invariant {violation} is violated." not in log:
            raise SystemExit(f"Expected a TLC violation of {violation}\n{log}")
        return list(states(log))


def check_reachable():
    graph = run(MODEL)
    images = {(s["order"], s["parent"], s["child"], s["ack"])
              for s in graph if s["phase"] == '"ready"'}
    expected = set()
    for order, parent, child in [
        ("", OLD, ABSENT), ("P", NEW, ABSENT), ("F", OLD, OLD),
        ("FP", NEW, OLD), ("PF", NEW, NEW),
    ]:
        replies = ["{}", "{1}", "{2}", "{1, 2}"][:2 ** len(order)]
        expected.update((order, parent, child, ack) for ack in replies)
    if images != expected:
        raise SystemExit(f"ForkRecovery: changed recovery outcomes {images ^ expected}")
    writers = {s["writer"] for s in graph
               if s["phase"] == '"live"' and s["order"] == "F" and s["child"] == OLD}
    if writers != {'"open"', '"ddl"', '"updated"', '"aborted"'}:
        raise SystemExit(f"ForkRecovery: changed live writer cases {writers}")
    print(f"ForkRecovery: {len(graph)} states, {len(images)} recovered outcomes")


def reject(old, new, violation, depth, before=None, **expected):
    if MODEL.count(old) != 1:
        raise SystemExit(f"ForkRecovery: expected one mutation site for {old!r}")
    trace = run(MODEL.replace(old, new), violation)
    if len(trace) != depth + 1 or not expected.items() <= trace[-1].items():
        raise SystemExit(f"ForkRecovery: unexpected {violation} counterexample {trace}")
    if before and not before.items() <= trace[-2].items():
        raise SystemExit(f"ForkRecovery: unexpected state before {violation} {trace}")
    print(f"ForkRecovery: {violation} violated after {depth} steps, {expected}")


check_reachable()
reject('kind |-> "F", view |-> PriorHead', 'kind |-> "F", view |-> draft',
       "LiveCut", 4, order="F", phase='"live"', writer='"ddl"',
       applied='<<"F">>', child="<<TRUE, 10, 10>>")
reject("THEN rec.view ELSE child",
       'THEN (IF phase = "redo" THEN wal[Len(wal)].view ELSE rec.view) ELSE child',
       "ReplayCut", 7, order="FP", phase='"redo"', applied='<<"F">>', child=NEW)
reject("THEN rec.view ELSE parent",
       'THEN (IF phase = "redo" /\\ child # <<>> THEN [rec.view EXCEPT ![3] = parent[3]] '
       'ELSE rec.view) ELSE parent',
       "ParentBatch", 8, order="FP", phase='"redo"', applied='<<"F", "P">>',
       child=OLD, parent="<<TRUE, 11, 10>>")
reject(r"keep \in synced..Len(wal)",
       r'keep \in (IF phase = "redo" /\ applied = <<"P">> THEN Len(applied) ELSE synced)..Len(wal)',
       "Prefix", 8, before=dict(phase='"redo"', order="PF", applied='<<"P">>'),
       phase='"scan"', order="P", synced="2", applied=ABSENT)
