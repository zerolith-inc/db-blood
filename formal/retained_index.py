"""Compare retained row and index views with eager copies through run replacement."""

from collections import defaultdict
from copy import deepcopy
from pathlib import Path
import sys
from typing import NamedTuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from branch_oracle import MAIN, START, Mismatch, Trace, check

OLD, NEW = "column:1", "column:2"


class Row(NamedTuple):
    column: str
    value: int | None  # SQL NULL. A bare None in a delta is a deletion.
    origin: tuple[int, int]  # Logical branch identity and commit version.


def history():
    trace = Trace("retained secondary index")
    initial = {OLD: "label"}
    for i, value in enumerate([7, 7, 8, 9], 1):
        initial[f"row:{i}"] = Row(OLD, value, START)
    trace.copies.images[START] = initial.copy()
    trace.deltas.nodes[START] = (None, initial.copy())
    step = trace.step

    def edit(branch, values, column=OLD, extra=None):
        changes = dict(extra or {})
        origin = (branch, trace.t + 1)
        for key, value in values.items():
            changes[f"row:{key}"] = Row(column, value, origin)
        step("edit", branch, changes)
        return origin

    trial = step("fork", "trial", MAIN)
    saved = edit(trial, {1: 9, 3: None}, extra={"row:2": None})
    pin = step("pin", trial, saved[1])
    reader = step("read", pin)
    step("release", pin)
    obsolete = edit(trial, {1: 42})
    base = edit(trial, {1: 11})
    leaf = step("fork", "leaf", trial)
    latest = edit(leaf, {1: 11})  # Same value, different logical origin.
    late = edit(trial, {1: 99, 2: 99, 3: 99})
    main = edit(MAIN, {2: 7}, NEW, extra={OLD: None, NEW: "label"})
    return trace, trial, reader, saved, obsolete, base, latest, late, main


def roots(trace):
    d = trace.deltas
    cuts = d.visible | set(d.readers.values()) | set(d.pins.values())
    # Include each inherited fork boundary, even across retired intermediate branches.
    for cut in list(cuts):
        for node in d.path(cut):
            parent = d.nodes[node][0]
            if parent and parent[0] != node[0]:
                cuts.add(parent)
    return cuts


class Runs:
    def __init__(self, trace):
        self.runs = {cut: changes.copy() for cut, (_, changes) in trace.deltas.nodes.items()}
        self.rebuild()

    def rebuild(self):
        # Index physical versions, including stale entries. A newly added nullable
        # column reads as NULL on inherited rows still encoded under the old ID.
        self.index = defaultdict(list)
        columns = {k for run in self.runs.values() for k, v in run.items() if v == "label"}
        for cut, run in self.runs.items():
            for key, row in run.items():
                if isinstance(row, Row):
                    for column in columns:
                        value = row.value if column == row.column else None
                        self.index[column, value].append((cut, key))

    def winners(self, trace, cut):
        winners = {}
        for node in trace.deltas.path(cut):
            for key in self.runs.get(node, {}):
                winners.setdefault(key, node)
        return winners

    def replace(self, trace, cuts):
        kept = defaultdict(dict)
        for cut in cuts:
            for key, node in self.winners(trace, cut).items():
                kept[node][key] = self.runs[node][key]
        self.runs = dict(kept)
        self.rebuild()

    @staticmethod
    def matches(node, key, winners):
        return winners.get(key) == node

    def verify(self, trace, cut):
        full = trace.copies.images[cut]
        winners = self.winners(trace, cut)
        rows = {key: self.runs[node][key] for key, node in winners.items()
                if self.runs[node][key] is not None}
        check(("scan", cut), rows, full)
        column, = [k for k, v in rows.items() if v == "label"]
        # Full copies have no stale or deleted versions. Compare ordered lists
        # to retain multiplicity and compare origins even on equal-value rewrites.
        expected = defaultdict(list)
        for key, row in full.items():
            if isinstance(row, Row):
                value = {row.column: row.value}.get(column)
                expected[value].append((key, row.origin))
        probes = {value for col, value in self.index if col == column} | expected.keys()
        for value in [None, *sorted((probes - {None}) | {-1})]:
            result = [(key, self.runs[node][key].origin)
                      for node, key in self.index.get((column, value), [])
                      if self.matches(node, key, winners)]
            check(("index", cut, value), sorted(result), sorted(expected[value]))


def reject(runs, trace, cut, label, change):
    broken = deepcopy(runs)
    change(broken)
    try:
        broken.verify(trace, cut)
    except Mismatch as error:
        check("unexpected failure", error.args[0], label)
        return
    raise AssertionError(f"missed {label}")


def main():
    trace, trial, reader, saved, obsolete, base, leaf, late, head = history()
    runs = Runs(trace)

    def verify_all():
        cuts = roots(trace)
        for cut in sorted(cuts):
            runs.verify(trace, cut)
        return len(cuts)

    counts = [verify_all()]
    trace.step("drop", trial)
    trace.step("expire")
    trace.step("gc")
    check("retained cuts", roots(trace), {START, saved, base, leaf, head})
    check("retired suffix", late in trace.deltas.nodes, False)
    runs.runs = {cut: run for cut, run in runs.runs.items() if cut in trace.deltas.nodes}
    runs.rebuild()
    counts.append(verify_all())
    check("obsolete version exists", obsolete in runs.runs, True)
    runs.replace(trace, roots(trace))
    check("compaction reclaimed overwritten row", obsolete in runs.runs, False)
    counts.append(verify_all())

    def accept_stale(run):
        # Checking branch ancestry alone would let the deleted inherited row match.
        lineage = set(trace.deltas.path(saved))
        run.matches = lambda node, key, winners: node in lineage

    def reuse_by_name(run):
        for col, value in list(run.index):
            if col == NEW:
                run.index[col, value] = run.index[OLD, value]

    reject(runs, trace, saved, ("index", saved, 7), accept_stale)
    reject(runs, trace, saved, ("scan", saved), lambda r: r.runs[saved].pop("row:2"))
    reject(runs, trace, saved, ("scan", saved), lambda r: r.replace(trace, roots(trace) - {saved}))
    reject(runs, trace, saved, ("index", saved, None), lambda r: r.index[OLD, None].clear())
    reject(runs, trace, leaf, ("index", leaf, 11), lambda r: r.index[OLD, 11].append((leaf, "row:1")))
    reject(runs, trace, head, ("index", head, None), reuse_by_name)
    reject(runs, trace, leaf, ("scan", leaf), lambda r: r.runs[leaf].pop("row:1"))

    trace.step("close", reader)
    trace.step("gc")
    runs.replace(trace, roots(trace))
    check("reader-only winner reclaimed", "row:1" in runs.runs[saved], False)
    counts.append(verify_all())
    trace.step("drop", leaf[0])
    trace.step("gc")
    runs.replace(trace, roots(trace))
    check("retired deltas reclaimed", set(runs.runs), {START, head})
    counts.append(verify_all())
    check("retained populations", counts, [9, 5, 5, 4, 1])
    print(f"Retained index: cuts {counts}, 7 mutations detected")


if __name__ == "__main__":
    main()
