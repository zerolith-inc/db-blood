"""Bounded cold restore, manifest replacement and collection over immutable objects."""
from dataclasses import dataclass, replace
from itertools import combinations, permutations


@dataclass(frozen=True)
class Manifest:
    covered: int
    directory: str
    catalog: str
    suffix: tuple[str, ...]


@dataclass(frozen=True)
class Commit:
    position: int
    key: int
    value: str | None
    committed: bool = True


# Tuples stand for directories or roots, dictionaries for runs, None for damage.
OLD = {"G": Manifest(1, "dirG", "catalogG", ("w2",)), "dirG": ("shared",),
       "catalogG": (), "shared": {1: "old"}, "w2": Commit(2, 2, "keep")}
WAL = {"w3": Commit(3, 1, "new"), "w4": Commit(4, 2, None)}
LOCAL = WAL | {"w5": Commit(5, 3, "local")}
# Trusted checkpoint and commit evidence, outside the uploaded object map.
# Values stand in for independently verified immutable object identities.
CHECKPOINT = {"G": (1, ("shared",)), "A": (2, ("shared", "runA")),
              "B": (2, ("shared", "runB"))}
RUNS = {"shared": {1: "old"}, "runA": {2: "keep"}, "runB": {2: "keep"}}
COMMITS = {"w2": Commit(2, 2, "keep"), "w3": Commit(3, 1, "new"),
           "w4": Commit(4, 2, None), "w5": Commit(5, 3, "local")}
END = {"G": 2, "A": 4, "B": 4}
BEFORE = (2, [(1, "old"), (2, "keep")])
AFTER = (4, [(1, "new")])


def replacement(name):
    directory, catalog, run = "dir" + name, "catalog" + name, "run" + name
    return WAL | {name: Manifest(2, directory, catalog, ("w3", "w4")),
                  directory: ("shared", run), catalog: (), run: {2: "keep"}}


class Incomplete(Exception):
    pass


def validate_checkpoint(objects, root, manifest, fault):
    if not isinstance(manifest, Manifest) or root not in CHECKPOINT:
        raise Incomplete(root)
    covered, runs = CHECKPOINT[root]
    if fault != "trust coverage" and manifest.covered != covered:
        raise Incomplete(root)
    if fault == "trust dependencies":
        return
    if (manifest.directory != "dir" + root or manifest.catalog != "catalog" + root
            or objects.get(manifest.directory) != runs or objects.get(manifest.catalog) != ()
            or any(objects.get(name) != RUNS[name] for name in runs)
            or any(name not in COMMITS or objects.get(name) != COMMITS[name]
                   for name in manifest.suffix)):
        raise Incomplete(root)


def closure(objects, roots, fault=None):
    todo, marked = list(roots), set()
    while todo:
        key = todo.pop()
        if key in marked:
            continue
        marked.add(key)
        obj = objects.get(key)
        if obj is None:
            raise Incomplete(key)
        if key in CHECKPOINT or isinstance(obj, Manifest):
            validate_checkpoint(objects, key, obj, fault)
            records = [objects.get(name) for name in obj.suffix]
            if any(not isinstance(r, Commit) or not r.committed for r in records):
                raise Incomplete(key)
            positions = [r.position for r in records]
            required = list(range(obj.covered + 1, END[key] + 1))
            if fault == "last position only":
                positions, required = positions[-1:], required[-1:]
            if positions != required:
                raise Incomplete(key)
            todo.extend((obj.directory, obj.catalog, *obj.suffix))
        elif isinstance(obj, tuple):
            todo.extend(obj)
    return marked


def restore(objects, root, fault):
    try:
        closure(objects, [root], fault)
    except Incomplete:
        return None
    manifest = objects[root]
    rows = {}
    for run in objects[manifest.directory]:
        rows.update(objects[run])
    for key in manifest.suffix:
        record = objects[key]
        if record.value is None:
            rows.pop(record.key, None)
        else:
            rows[record.key] = record.value
    return END[root], sorted(rows.items())


def publish(objects, selected, candidate, fault):
    # Both candidates were built from G. The selection change is atomic.
    if selected != "G" and fault != "ignore generation":
        return selected
    if fault == "manifest alone" and candidate in objects:
        return candidate
    return candidate if restore(objects, candidate, fault) is not None else selected


def sweep(objects, candidates, roots, fault):
    try:
        if fault == "direct pins only":
            roots = [r for r in roots if not isinstance(objects.get(r), tuple)]
        live = closure(objects, roots, fault)
        if fault != "skip revalidation":
            candidates = candidates - live
    except Incomplete:
        return objects
    return {k: v for k, v in objects.items() if k not in candidates}


class Mismatch(AssertionError):
    pass


def expect(trace, actual, expected):
    if actual != expected:
        raise Mismatch(trace, actual, expected)


def publication(fault):
    staged = replacement("A")
    for count in range(len(staged) + 1):
        for subset in combinations(staged, count):
            uploads = {k: staged[k] for k in subset}
            objects = OLD | uploads
            expect("before publication", restore(objects, "G", fault), BEFORE)
            selected = publish(objects | uploads, "G", "A", fault)
            complete = count == len(staged)
            expect(f"upload {subset}", selected, "A" if complete else "G")
            expect("cold restart", restore(objects, selected, fault), AFTER if complete else BEFORE)
            uncovered = {k for k, r in LOCAL.items() if r.position > END[selected]}
            expect("local WAL retained", uncovered, {"w5"} if complete else {"w3", "w4", "w5"})
    objects = OLD | staged
    for suffix in [("w4",), ("w3",), ("w3", "w3", "w4"), ("w4", "w3"), ("w3", "w4", "w5")]:
        invalid = objects | LOCAL | {"A": replace(objects["A"], suffix=suffix)}
        expect(f"WAL {suffix}", publish(invalid, "G", "A", fault), "G")
        expect("invalid replay", restore(invalid, "A", fault), None)
        expect("uncertain WAL", sweep(invalid, {"G"}, ["A"], fault), invalid)
    tentative = objects | {"w4": replace(objects["w4"], committed=False)}
    expect("uncommitted", publish(tentative, "G", "A", fault), "G")
    expect("tentative replay", restore(tentative, "A", fault), None)
    anchor = objects["A"]
    for case, changes in [
        ("false coverage", {"A": replace(anchor, covered=3, suffix=("w4",))}),
        ("wrong directory", {"A": replace(anchor, directory="dirG")}),
        ("wrong catalog", {"A": replace(anchor, catalog="catalogG")}),
        ("run substitution", {"dirA": ("shared", "runB"), "runB": {2: "keep"}}),
        ("wrong run contents", {"runA": {2: "stale"}}),
        ("wrong WAL identity", {"A": replace(anchor, suffix=("copy", "w4")), "copy": WAL["w3"]}),
        ("wrong WAL contents", {"w3": replace(WAL["w3"], value="bad")}),
    ]:
        invalid = objects | changes
        expect(case, publish(invalid, "G", "A", fault), "G")
        expect(f"restore {case}", restore(invalid, "A", fault), None)
        expect(f"sweep {case}", sweep(invalid, {"G"}, ["A"], fault), invalid)
    for root, required in [("G", set(OLD)), ("A", set(staged) | {"shared"})]:
        for key in sorted(required):
            broken = objects.copy()
            del broken[key]
            for damaged in (broken, broken | {key: None}):
                expect(f"damage {root}/{key}", restore(damaged, root, fault), None)
                if root == "A":
                    expect("incomplete publication", publish(damaged, "G", root, fault), "G")
                # Even the unreferenced other manifest must stay if marking fails.
                other = "G" if root == "A" else "A"
                expect("uncertain collection", sweep(damaged, {other}, [root], fault), damaged)


def collection(fault):
    for winner, loser in permutations("AB"):
        keep = replacement(winner) | {"shared": OLD["shared"]}
        objects = OLD | replacement("A") | replacement("B")
        selected = publish(objects, "G", winner, fault)
        expect("retry after lost reply", publish(objects, selected, winner, fault), winner)
        selected = publish(objects, selected, loser, fault)
        expect(f"stale {loser} after {winner}", selected, winner)
        garbage = objects.keys() - closure(objects, [selected])
        late = sweep(objects, garbage, [selected, "G"], fault)
        expect("mark then pin G", late, OLD | keep)
        child = {"child-cut": ("G",)}
        late = sweep(objects | child, garbage, [selected, "child-cut"], fault)
        expect("mark then fork G", late, OLD | keep | child)
        expect("late child view", restore(late, "G", fault), BEFORE)
        for order in permutations(("child", "reader")):
            pins = {"child": "child-cut", "reader": "G"}
            current = objects | child
            for release in (None, *order):
                if release:
                    del pins[release]
                roots = [selected, *pins.values()]
                marked = closure(current, roots)
                current = sweep(current, current.keys() - marked, roots, fault)
                required = OLD | keep if pins else keep
                if "child" in pins:
                    required = required | child
                expect(f"release {release}", current, required)
                expect("winner after GC", restore(current, selected, fault), AFTER)
                if pins:
                    expect("pinned reader or child", restore(current, "G", fault), BEFORE)


def accounting(fault):
    sizes = {"shared": 10, "private": 3}
    objects = {"first": ("shared", "private"), "second": ("shared",),
               "private": {}, "shared": {}}

    def size(keys):
        return sum(sizes.get(key, 0) for key in keys)

    owners = {"first", "second"}
    expect("physical", size(objects), 13)
    for owner, referenced, marginal in [("first", 13, 3), ("second", 10, 0)]:
        held = closure(objects, [owner])
        expect("referenced", size(held), referenced)
        for reader in (set(), {"private"}, set()):
            other = closure(objects, (owners - {owner}) | reader)
            expect("marginal", size(held - other), 0 if reader else marginal)
    candidates = objects.keys() - closure(objects, ["second"])
    pinned = sweep(objects, candidates, ["second", "private"], fault)
    expect("reader holds private run", size(pinned), 13)
    remaining = pinned.keys() - closure(pinned, ["second"])
    expect("released before deletion", (size(pinned), size(remaining)), (13, 3))
    expect("physical after deletion", size(sweep(pinned, remaining, ["second"], fault)), 10)


def check(fault=None):
    publication(fault)
    collection(fault)
    accounting(fault)


if __name__ == "__main__":
    check()
    for mutation, witness in [
        ("manifest alone", "upload ('A',)"),
        ("last position only", "WAL ('w4',)"),
        ("trust coverage", "false coverage"),
        ("trust dependencies", "wrong directory"),
        ("ignore generation", "stale B after A"),
        ("skip revalidation", "mark then pin G"),
        ("direct pins only", "mark then fork G"),
    ]:
        try:
            check(mutation)
        except Mismatch as error:
            if error.args[0] != witness:
                raise
            print(f"Rejected {mutation} at {witness}")
        else:
            raise AssertionError(f"survived: {mutation}")
    print("Archive restore, reachability and run accounting passed.")
