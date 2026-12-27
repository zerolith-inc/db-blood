"""Differential check for .ael/branch_oracle.k. No product code or disk format."""

from copy import deepcopy
from itertools import product

# Each successful create gets its operation number as identity. Cuts are
# (branch identity, database position). None denotes absence, never SQL NULL.
MAIN = 0
START = (MAIN, 0)
ITEMS = {"row:1": "base", "row:2": "keep", "column:1": "label"}


class Copies:
    """Keep every full image, even after it can no longer be requested."""

    def __init__(self):
        self.images = {START: ITEMS.copy()}
        self.lineage = {START: [START]}
        self.names = {MAIN: "main"}
        self.timeline = {MAIN: [START]}
        self.positions = {0: {MAIN: START}}
        self.pins = {}
        self.readers = {}

    def publish(self, t):
        # Record every branch head at this database commit, even unchanged ones.
        self.positions[t] = {i: cuts[-1] for i, cuts in self.timeline.items()}

    def resolve(self, branch, version):
        history = self.timeline.get(branch)
        if not history:
            return None
        if version is None:
            return history[-1]
        return self.positions.get(version, {}).get(branch)

    def create(self, t, name, source):
        if name in self.names.values():
            return "occupied"
        cut = (t, t)
        self.names[t] = name
        self.timeline[t] = [cut]
        self.images[cut] = self.images[source].copy()
        self.lineage[cut] = self.lineage[source] + [cut]
        self.publish(t)

    def fork(self, t, name, branch, version=None):
        source = self.resolve(branch, version)
        if source is None:
            return "unavailable"
        return self.create(t, name, source)

    def edit(self, t, branch, changes):
        if branch not in self.names:
            return "retired"
        prev = self.timeline[branch][-1]
        image = self.images[prev].copy()
        for key, value in changes.items():
            if value is None:
                image.pop(key, None)
            else:
                image[key] = value
        cut = (branch, t)
        self.timeline[branch].append(cut)
        self.images[cut] = image
        self.lineage[cut] = self.lineage[prev] + [cut]
        self.publish(t)

    def drop(self, t, branch):
        if branch == MAIN:
            return "reserved"
        del self.names[branch]
        del self.timeline[branch]
        self.publish(t)

    def pin(self, t, branch, version):
        cut = self.resolve(branch, version)
        if cut is None:
            return "unavailable"
        self.pins[t] = cut
        self.publish(t)

    def restore(self, t, name, pin):
        if pin not in self.pins:
            return "released"
        return self.create(t, name, self.pins[pin])

    def read(self, t, pin):
        if pin not in self.pins:
            return "released"
        self.readers[t] = self.pins[pin]

    def release(self, t, pin):
        del self.pins[pin]
        self.publish(t)

    def close(self, t, reader):
        del self.readers[reader]

    def expire(self, t):
        self.positions.clear()
        for history in self.timeline.values():
            del history[:-1]

    def gc(self, t):
        # No reclamation in the oracle. Retain ground truth for later checks.
        pass

    def diff(self, left, right):
        for a, b in zip(self.lineage[left], self.lineage[right]):
            if a != b:
                break
            base = a  # Single database, all paths begin at START.
        before = self.images[base]

        def compare(after):
            return [(k, before.get(k), after.get(k))
                    for k in sorted(before.keys() | after.keys())
                    if before.get(k) != after.get(k)]

        return base, compare(self.images[left]), compare(self.images[right])


class Deltas:
    """Store an immutable predecessor and only the changed keys per cut."""

    def __init__(self):
        self.nodes = {START: (None, ITEMS.copy())}
        self.ids = {"main": MAIN}
        self.heads = {MAIN: START}
        self.visible = {START}
        self.positions = {0}
        self.pins = {}
        self.readers = {}

    def append(self, branch, t, previous, delta):
        cut = (branch, t)
        self.nodes[cut] = (previous, delta.copy())
        self.heads[branch] = cut
        self.visible.add(cut)
        self.positions.add(t)

    def resolve(self, branch, version):
        if version is None:
            return self.heads.get(branch)
        if version not in self.positions:
            return None
        # Only a change to this branch can advance its view.
        return max((cut for cut in self.visible if cut[0] == branch and cut[1] <= version),
                   default=None)

    def fork(self, t, name, branch, version=None):
        source = self.resolve(branch, version)
        if source is None:
            return "unavailable"
        return self.attach(t, name, source)

    def attach(self, t, name, source):
        if name in self.ids:
            return "occupied"
        self.ids[name] = t
        self.append(t, t, source, {})

    def edit(self, t, branch, changes):
        if branch not in self.heads:
            return "retired"
        self.append(branch, t, self.heads[branch], changes)

    def drop(self, t, branch):
        if branch == MAIN:
            return "reserved"
        del self.heads[branch]
        self.ids = {name: i for name, i in self.ids.items() if i != branch}
        self.visible = {cut for cut in self.visible if cut[0] != branch}
        self.positions.add(t)

    def pin(self, t, branch, version):
        cut = self.resolve(branch, version)
        if cut is None:
            return "unavailable"
        self.pins[t] = cut
        self.positions.add(t)

    def restore(self, t, name, pin):
        if pin not in self.pins:
            return "released"
        return self.attach(t, name, self.pins[pin])

    def read(self, t, pin):
        if pin not in self.pins:
            return "released"
        self.readers[t] = self.pins[pin]

    def release(self, t, pin):
        del self.pins[pin]
        self.positions.add(t)

    def close(self, t, reader):
        del self.readers[reader]

    def expire(self, t):
        self.positions.clear()
        self.visible = set(self.heads.values())

    def gc(self, t):
        live = set()
        for cut in self.visible | set(self.pins.values()) | set(self.readers.values()):
            while cut is not None and cut not in live:
                live.add(cut)
                cut = self.nodes[cut][0]
        self.nodes = {cut: self.nodes[cut] for cut in live}

    def path(self, cut, stop=None):
        while cut != stop:
            yield cut
            cut = self.nodes[cut][0]

    def scan(self, cut):
        newest = {}
        for node in self.path(cut):
            for key, value in self.nodes[node][1].items():
                newest.setdefault(key, value)
        return {k: v for k, v in newest.items() if v is not None}

    def diff(self, left, right):
        ancestors = set(self.path(left))
        base = next(c for c in self.path(right) if c in ancestors)
        original = self.scan(base)

        def net(head):
            last = {}
            for c in self.path(head, base):
                for key, value in self.nodes[c][1].items():
                    last.setdefault(key, value)
            return [(k, original.get(k), v) for k, v in sorted(last.items())
                    if v != original.get(k)]

        return base, net(left), net(right)


class Mismatch(AssertionError):
    pass


def check(label, actual, expected):
    if actual != expected:
        raise Mismatch(label, actual, expected)


class Trace:
    def __init__(self, name):
        self.name = name
        self.copies = Copies()
        self.deltas = Deltas()
        self.t = 0

    def step(self, op, *args, error=None):
        self.t += 1
        try:
            for model in (self.copies, self.deltas):
                if error:
                    before = deepcopy(vars(model))
                result = getattr(model, op)(self.t, *args)
                check(type(model).__name__, result, error)
                if error:
                    check("failed operation changed state", vars(model), before)
            self.compare(collected=op == "gc")
        except Exception as exc:
            exc.add_note(f"{self.name} step {self.t} {op}{args}")
            raise
        return self.t

    def compare(self, collected=False):
        a, b = self.copies, self.deltas
        heads = {i: cuts[-1] for i, cuts in a.timeline.items()}
        visible = {c for cuts in a.timeline.values() for c in cuts}
        check("identities", b.ids, {name: i for i, name in a.names.items()})
        check("heads", b.heads, heads)
        check("versions", b.visible, visible)
        check("committed positions", b.positions, set(a.positions))
        for branch, version in visible | set(product(heads, a.positions)):
            check(("resolve", branch, version),
                  b.resolve(branch, version), a.resolve(branch, version))
        check("pins", b.pins, a.pins)
        check("readers", b.readers, a.readers)
        roots = visible | set(a.pins.values()) | set(a.readers.values())
        if collected:
            check("reachable", set(b.nodes), {p for c in roots for p in a.lineage[c]})
        for cut in sorted(roots):
            check(("view", cut), b.scan(cut), a.images[cut])
        for left, right in product(heads.values(), repeat=2):
            base, ldiff, rdiff = b.diff(left, right)
            check(("diff", left, right), (base, ldiff, rdiff), a.diff(left, right))
            for head, changes in ((left, ldiff), (right, rdiff)):
                image = a.images[base].copy()
                for key, old, new in changes:
                    check("old", image.get(key), old)
                    if new is None:
                        del image[key]
                    else:
                        image[key] = new
                check(("replay", head), image, a.images[head])

    def must_detect(self, label, collected=False):
        try:
            self.compare(collected)
        except Mismatch as exc:
            check("mutation failed for unexpected reason", exc.args[0], label)
            return
        raise AssertionError(f"undetected mutation: {self.name}")


def lifecycle():
    trace = Trace("lifecycle")
    step = trace.step
    trial = step("fork", "trial", MAIN)
    step("edit", MAIN, {"row:1": "parent", "column:2": "parent_only"})
    saved = step("edit", trial, {"row:1": None, "row:2": "child", "column:3": "child_only"})
    pin = step("pin", trial, saved)
    leaf = step("fork", "leaf", trial)
    step("edit", trial, {"row:1": "again", "row:2": "late"})
    old = step("fork", "old", trial, saved)
    step("fork", "old", MAIN, error="occupied")
    step("fork", "bad", trial, 0, error="unavailable")
    step("fork", "future", MAIN, trace.t + 10, error="unavailable")
    step("gc")
    step("drop", trial)
    replacement = step("fork", "trial", MAIN)
    step("edit", trial, {"row:1": "stale"}, error="retired")
    step("edit", replacement, {"row:1": "new"})
    step("fork", "bad", trial, saved, error="unavailable")
    step("drop", old)
    step("expire")
    step("gc")
    step("fork", "expired", MAIN, 0, error="unavailable")
    step("pin", MAIN, 0, error="unavailable")
    reader = step("read", pin)
    step("restore", "trial", pin, error="occupied")
    restored = step("restore", "restored", pin)
    step("release", pin)
    step("read", pin, error="released")
    step("restore", "bad", pin, error="released")
    step("edit", restored, {"row:2": "other", "column:3": "renamed"})
    step("gc")
    step("close", reader)
    retained = step("drop", restored)
    step("gc")
    check("leaf", trace.deltas.scan((leaf, leaf)),
          {"column:1": "label", "column:3": "child_only", "row:2": "child"})
    # Revert a row update. Reusing the same column name under another
    # identity is still a drop + create, even when the definitions agree.
    step("edit", leaf, {"row:2": "temporary"})
    step("edit", leaf, {"row:2": "child", "column:3": None, "column:4": "child_only"})
    sibling = step("fork", "sibling", leaf, retained)
    changed = step("edit", sibling, {"row:2": "sibling"})
    check("replacement diff", trace.deltas.diff(trace.deltas.heads[leaf], (sibling, changed)),
          ((leaf, leaf), [("column:3", "child_only", None), ("column:4", None, "child_only")],
           [("row:2", "child", "sibling")]))
    return trace.t


def database_positions():
    trace = Trace("database positions")
    step = trace.step
    trial = step("fork", "trial", MAIN)
    other = step("edit", MAIN, {"row:1": "parent", "column:2": "parent_only"})
    early = step("fork", "early", trial, other)
    later = step("edit", trial, {"row:1": "child", "column:3": "child_only"})
    old = step("fork", "old", trial, other)
    pin = step("pin", trial, other)
    check("selected trial version", trace.deltas.pins[pin], (trial, trial))
    for child in (early, old):
        check("selected predecessor", trace.deltas.nodes[child, child][0], (trial, trial))
        check("selected view", trace.deltas.scan((child, child)), ITEMS)
    step("pin", trial, 0, error="unavailable")
    missing = step("pin", trial, trace.t + 10, error="unavailable")
    step("fork", "gap", trial, missing, error="unavailable")
    step("read", pin)
    step("drop", MAIN, error="reserved")
    step("expire")
    step("gc")
    step("fork", "expired", trial, other, error="unavailable")
    step("pin", trial, other, error="unavailable")
    step("pin", trial, later, error="unavailable")
    step("fork", "expired_head", trial, later, error="unavailable")
    live = step("fork", "live", trial)
    check("implicit head", trace.deltas.nodes[live, live][0], (trial, later))
    restored = step("restore", "restored", pin)
    check("restored predecessor", trace.deltas.scan((restored, restored)), ITEMS)
    fresh = step("pin", trial, restored)
    check("unchanged since expiry", trace.deltas.pins[fresh], (trial, later))
    return trace.t


def protected_main():
    trace = Trace("only main")
    trace.step("drop", MAIN, error="reserved")
    return trace.t


def independent_roots():
    trace = Trace("independent roots")
    step = trace.step
    source = step("fork", "source", MAIN)
    saved = step("edit", source, {"row:1": None})
    step("edit", source, {"row:1": "later"})
    pin = step("pin", source, saved)
    step("drop", source)
    step("expire")
    step("gc")  # Only the named snapshot reaches saved.
    restored = step("restore", "restored", pin)
    reader = step("read", pin)
    step("release", pin)
    step("edit", restored, {"row:1": "new"})
    step("drop", restored)
    step("gc")  # Only this reader reaches saved.
    step("close", reader)
    step("gc")
    check("last reference released", set(trace.deltas.nodes), {START})
    return trace.t


def divergent_edits():
    steps = 0
    for edits in product(("keep", "update", "delete"), repeat=3):
        trace = Trace(f"divergent edits {edits}")
        child = trace.step("fork", "child", MAIN)
        leaf = trace.step("fork", "leaf", child)
        for branch, edit in zip((MAIN, child, leaf), edits):
            if edit != "keep":
                value = None if edit == "delete" else f"by-{branch}"
                trace.step("edit", branch, {"row:1": value})
        trace.step("drop", child)
        trace.step("expire")
        trace.step("gc")
        steps += trace.t
    return steps


def deep_chain():
    trace = Trace("100 generations")
    step = trace.step
    previous = MAIN
    for i in range(1, 101):
        child = step("fork", f"g{i}", previous)
        if i == 1:
            step("edit", child, {"row:1": None, "column:2": "inherited"})
        step("edit", child, {"row:2": str(i)})
        step("edit", previous, {"row:1": "too late"})
        if previous != MAIN:
            step("drop", previous)
        step("expire")
        step("gc")
        previous = child
    check("last generation", trace.deltas.scan(trace.deltas.heads[previous]),
          {"row:2": "100", "column:1": "label", "column:2": "inherited"})
    return trace.t


def mutations():
    trace = Trace("follow parent head")
    child = trace.step("fork", "child", MAIN)
    later = trace.step("edit", MAIN, {"row:1": "later"})
    trace.deltas.nodes[child, child] = ((MAIN, later), {})
    trace.must_detect(("view", (child, child)))

    trace = Trace("lose deletion")
    child = trace.step("fork", "child", MAIN)
    deletion = trace.step("edit", child, {"row:1": None})
    trace.deltas.nodes[child, deletion][1].clear()
    trace.must_detect(("view", (child, deletion)))

    trace = Trace("collect an active reader")
    child = trace.step("fork", "child", MAIN)
    pin = trace.step("pin", child, child)
    trace.step("read", pin)
    trace.step("drop", child)
    trace.step("release", pin)
    trace.step("gc")
    del trace.deltas.nodes[child, child]
    trace.must_detect("reachable", collected=True)

    trace = Trace("same image, wrong base")
    child = trace.step("fork", "child", MAIN)
    leaf = trace.step("fork", "leaf", child)
    trace.deltas.nodes[leaf, leaf] = (START, {})
    trace.must_detect(("diff", (child, child), (leaf, leaf)))


if __name__ == "__main__":
    steps = lifecycle() + independent_roots() + divergent_edits() + deep_chain()
    mutations()
    print(f"branch oracle: {steps} steps, 100 generations, 4 mutations detected")
    extra = database_positions() + protected_main()
    print(f"branch selectors: {extra} steps, database positions and protected main")
