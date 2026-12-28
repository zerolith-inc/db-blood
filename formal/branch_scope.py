"""Bounded protected_scope oracle, independent of Blood and storage layout.

Two databases reuse local IDs and a third receives an export. Two customers share one approved template cut.
A grant denotes current access to one specific target. Review and restore
assume all other prerequisites, including administrator rights, are met.
Each trusted export has one table and one row per cut. CRC models accidental
damage only. Authentication and the actual file format are outside this model.
"""
import json
from dataclasses import dataclass, replace
from itertools import product
from zlib import crc32


MAIN, A, B, LEFT, RIGHT, MASKED, NEW, WORK = [(1, "branch", i) for i in range(8)]
PIN_A, PIN_B = [(1, "pin", i) for i in (LEFT[2], RIGHT[2])]
OTHER = (2, "branch", LEFT[2])
UNKNOWN = (1, "branch", 99)
CREATE_A = (1, "owner", "create-A")
CREATE_B = (1, "owner", "create-B")
CREATE_OTHER = (2, "owner", "create-A")


@dataclass(frozen=True)
class Entry:
    root: tuple
    name: str
    parent: tuple | None
    cuts: tuple
    mask_root: tuple | None = None
    template: tuple | None = None

    @property
    def masked(self):
        return self.mask_root is not None


def cut(value, counter):
    return {"schema": "items(id, value)", "rows": [[1, value]], "sequence": counter}


def expect(rule, got, wanted, *inputs):
    if got != wanted:
        raise AssertionError(rule, inputs, got, wanted)


class Catalog:
    def __init__(self, fault):
        self.fault = fault
        self.live = {}
        self.outcomes = {}
        self.protected = set()

    def create(self, target, entry):
        for key, old in self.live.items():
            if key[:2] != target[:2] or old.name != entry.name:
                continue
            pin = target[1] == "pin"
            same_namespace = old.root == entry.root if pin or self.fault == "scope names" else old.parent == entry.parent
            if same_namespace or self.fault == ("global pins" if pin else "global names"):
                return False
        self.live[target] = entry
        return True

    def from_template(self, source, position, target, name):
        # The operator approved exactly this version, even if the head moved.
        entry = self.live[source]
        if entry.root != (target[0], "branch", 0):
            return False
        if entry.masked and self.fault != "masked template":
            return False
        if not 0 <= position < len(entry.cuts):
            return False
        index = {"moving template": -1, "first template": 0}.get(self.fault, position)
        if not self.create(target, Entry(target, name, None, (entry.cuts[index],), template=source)):
            return False
        if self.fault != "unprotected template":
            self.protected.add(target)
        return True

    def can_read(self, grants, target):
        if target not in self.live:
            return False
        if self.fault == "local ID":
            return any(g[1:] == target[1:] for g in grants)
        if self.fault == "ignore kind":
            return any(g[::2] == target[::2] for g in grants)
        if self.fault == "inherit grants" and self.live[target].template in grants:
            return True
        return target in grants

    def same_scope(self, source, destination):
        root = self.live[source].root
        if self.fault == "unprotect" and root not in self.protected:
            return True
        return root == self.live[destination].root

    def transfer(self, grants, source, destination):
        # An ordinary restore from a pin, or a review into another branch.
        if not all(self.can_read(grants, t) for t in (source, destination)):
            return False
        entry = self.live[source]
        pin = source[1] == "pin"
        if not self.same_scope(source, destination):
            return self.fault == ("foreign restore" if pin else "foreign review")
        if pin:
            return True
        masked = entry.masked or (self.live[destination].masked and self.fault != "masked target")
        return source != destination and (not masked or self.fault == "masked review")

    def outcome(self, request, result_grants):
        if self.fault == "global request":
            request = (1, *request[1:])
        target = self.outcomes.get(request)
        if target not in result_grants and self.fault != "cached outcome":
            return None
        if self.fault == "follow name" and target == LEFT:
            return next(t for t, e in self.live.items() if e.root == A and e.name == "staging")
        return target

    def inspect(self, grants, target, base, request):
        listing = tuple(t for t in self.live if self.can_read(grants, t)
                        and (t[0] == target[0] or self.fault == "foreign listing"))
        allowed = self.can_read(grants, target)
        history = self.live[target].cuts if allowed else None
        if self.fault == "existence" and not allowed and target in self.live:
            history = "forbidden"
        diff = None
        if allowed and (self.can_read(grants, base) or self.fault == "one endpoint"):
            same_mask = self.live[target].mask_root == self.live[base].mask_root
            if self.fault == "boolean mask":
                same_mask = self.live[target].masked == self.live[base].masked
            if ((self.same_scope(target, base) or self.fault == "foreign diff")
                    and (same_mask or self.fault == "raw diff")):
                diff = self.live[base].cuts[-1], history[-1]
        return listing, history, diff, self.outcome(request, grants)

    def dispatch(self, grants, credential, requested, pooled):
        # A checked-out session can be discarded and freshly admitted.
        if credential != requested and self.fault != "switch DSN":
            return None
        if self.can_read(grants, requested):
            if pooled is None or (pooled != requested and self.fault != "reuse pool"):
                pooled = requested
            return self.live[pooled].cuts[-1]

    def export(self, grants, source, position, release):
        if not self.can_read(grants, source):
            return None
        entry = self.live[source]
        if not 0 <= position < len(entry.cuts):
            return None
        if self.fault == "masked only" and not entry.masked:
            return None
        data = dict(entry.cuts[position], masked=entry.masked)
        if self.fault == "include history":
            data["history"] = entry.cuts
        payload = json.dumps(data).encode()
        if self.can_read(release, source) or self.fault == "skip recheck":
            return payload, crc32(payload)

    def publish(self, target, package):
        payload, checksum = package
        if any(t[0] == target[0] for t in self.live) and self.fault != "overwrite":
            return False
        if crc32(payload) != checksum and self.fault != "ignore damage":
            return False
        data = json.loads(payload)
        masked = data.pop("masked") and self.fault != "lose marker"
        self.live[target] = Entry(target, "main", None, (data,), mask_root=target if masked else None)
        self.protected.add(target)
        return True


def accepts_identity(records, database, fault):
    # Logical identity components, not a parser for the product byte formats.
    return all((origin[-1:] if fault == "strip tenant" else origin) == (database,)
               for origin in records)


def exercise(fault=None):
    expect("CurrentStore", accepts_identity([(1,), (1,)], 1, fault), True)
    expect("OtherStore", accepts_identity([(1,), (2,)], 1, fault), False)
    for legacy in [(10, 1), (11, 1)]:
        expect("LegacyStore", accepts_identity([legacy], 1, fault), False)
        expect("MixedStore", accepts_identity([(1,), legacy], 1, fault), False)
    c = Catalog(fault)
    seed = cut("approved", 2)
    left, right = cut("A private", 3), cut("B private", 4)
    original = cut("not for sharing", 1)
    c.create(MAIN, Entry(MAIN, "main", None, (original, seed)))
    c.protected.add(MAIN)
    for root, name, stage, pin, value, request in (
        (A, "A", LEFT, PIN_A, left, CREATE_A), (B, "B", RIGHT, PIN_B, right, CREATE_B),
    ):
        if root == B:
            c.live[MAIN] = replace(c.live[MAIN], cuts=(original, seed, cut("unapproved", 8)))
        expect("CreateRoot", c.from_template(MAIN, 1, root, name), True, name)
        expect("RootProtection", root in c.protected, True, name)
        expect("TemplateCut", c.live[root].cuts, (seed,), name)
        workspace = Entry(root, "staging", root, (seed, value))
        expect("CreateWorkspace", c.create(stage, workspace), True, name, "staging")
        checkpoint = Entry(root, "checkpoint", stage, (value,))
        expect("CreatePin", c.create(pin, checkpoint), True, name, "checkpoint")
        expect("DuplicateWorkspace", c.create(NEW, workspace), False, name)
        expect("DuplicatePin", c.create((1, "pin", 7), checkpoint), False, name)
        c.outcomes[request] = stage
    other_root = (2, "branch", A[2])
    c.create(OTHER, Entry(other_root, "staging", other_root, (cut("other DB", 5),)))
    c.outcomes[CREATE_OTHER] = OTHER
    c.create(MASKED, Entry(A, "masked", A, (cut("safe", 6), cut("later", 7)), mask_root=MASKED))

    # Compare each projection against the direct grant set, including empty
    # and full authority. A branch grant is independent of its pin's grant.
    targets = (MAIN, A, LEFT, PIN_A, B, RIGHT, PIN_B, OTHER, MASKED)
    checked = set()
    for bits in product((False, True), repeat=len(targets)):
        grants = {t for t, enabled in zip(targets, bits) if enabled}
        listing = tuple(t for t in targets if t in grants and t[0] == 1)
        for root, stage, value, request in ((A, LEFT, left, CREATE_A), (B, RIGHT, right, CREATE_B)):
            observed = c.inspect(grants, stage, root, request)
            expect("Listing", observed[0], listing, grants)
            if stage not in grants:
                absent = c.inspect(grants, UNKNOWN, root, (1, "owner", "unknown"))
                expect("Hidden", observed, absent, stage, grants)
            else:
                expect("History", observed[1], (seed, value), stage)
                expect("TwoEndpoints", observed[2], (seed, value) if root in grants else None, grants)
                expect("Outcome", observed[3], stage, root)
            expect("Review", c.transfer(grants, stage, root), {stage, root} <= grants, grants)
        expect("Restore", c.transfer(grants, PIN_A, A), {PIN_A, A} <= grants, grants)
        checked.add(frozenset(grants))
    expect("GrantSets", len(checked), 512)

    # Compare the same query with B and all its metadata actually absent.
    visible = {A, LEFT, PIN_A}
    absent = Catalog(fault)
    absent.live = {t: e for t, e in c.live.items() if e.root != B}
    absent.outcomes = {k: v for k, v in c.outcomes.items() if k != CREATE_B}
    expect("HiddenSibling", c.inspect(visible, RIGHT, A, CREATE_B),
           absent.inspect(visible, RIGHT, A, CREATE_B))
    all_access = set(targets)
    for source, rule in ((LEFT, "NoForeignReview"), (PIN_A, "NoForeignRestore"),
                         (MASKED, "NoMaskedReview")):
        expect(rule, c.transfer(all_access, source, A if source == MASKED else B), False)
    expect("NoMaskedTarget", c.transfer(all_access, LEFT, MASKED), False)
    expect("RawDiff", c.inspect(all_access, MASKED, LEFT, CREATE_A)[2], None)
    sibling, descendant = (1, "branch", 9), (1, "branch", 10)
    c.create(sibling, Entry(A, "other-mask", A, (cut("independent", 9),), mask_root=sibling))
    c.create(descendant, Entry(A, "demo", MASKED, (cut("child", 8),), mask_root=MASKED))
    masks = {sibling, descendant, MASKED}
    expect("IndependentMasks", c.inspect(masks, sibling, MASKED, CREATE_A)[2], None)
    expect("SanitizedDiff", c.inspect(masks, descendant, MASKED, CREATE_A)[2],
           (cut("later", 7), cut("child", 8)))
    expect("ForeignDiff", c.inspect(all_access, LEFT, B, CREATE_A)[2], None)
    expect("NoMainReview", c.transfer(all_access, LEFT, MAIN), False)
    expect("NoCustomerTemplate", c.from_template(A, 0, WORK, "C"), False)
    expect("CreateWork", c.create(WORK, Entry(A, "test", A, (seed,))), True)
    nested = (1, "branch", 8)
    expect("NestedName", c.create(nested, Entry(A, "staging", WORK, (seed,))), True)
    c.protected.remove(A)
    expect("UnprotectedRoot", c.transfer(all_access, LEFT, A), True)
    expect("PeerReview", c.transfer(all_access | {WORK}, LEFT, WORK), True)
    expect("ImmutableScope", c.transfer(all_access, LEFT, B), False)
    c.protected.add(A)
    for requested in (LEFT, RIGHT, OTHER):
        expect("Credential", c.dispatch(all_access, LEFT, requested, None),
               left if requested == LEFT else None, requested)
    expect("Pool", c.dispatch({RIGHT}, RIGHT, RIGHT, LEFT), right)
    expect("Revoke", c.dispatch(set(), LEFT, LEFT, LEFT), None)

    del c.live[LEFT]
    expect("Recreate", c.create(NEW, Entry(A, "staging", A, (seed,))), True)
    expect("StaleView", c.inspect(all_access, LEFT, A, CREATE_A)[1], None)
    expect("StaleCredential", c.dispatch(all_access | {NEW}, LEFT, NEW, LEFT), None)
    expect("IndependentPin", c.dispatch({PIN_A}, PIN_A, PIN_A, None), left)
    # Result access to the old identity is independent of current SQL access.
    expect("ResultRevoked", c.outcome(CREATE_A, {NEW}), None)
    expect("RecordedIdentity", c.outcome(CREATE_A, {LEFT}), LEFT)
    expect("RequestScope", c.outcome(CREATE_OTHER, all_access), OTHER)
    expect("RequestOwner", c.outcome((1, "guest", "create-A"), all_access), None)

    expect("ExportGrant", c.export({RIGHT}, MASKED, 0, {MASKED}), None)
    expect("ExportRevoked", c.export({MASKED}, MASKED, 0, set()), None)
    expect("UnavailableCut", c.export({MASKED}, MASKED, 2, {MASKED}), None)
    package = c.export({MASKED}, MASKED, 0, {MASKED})
    payload, checksum = package
    expect("SingleCut", json.loads(payload), dict(cut("safe", 6), masked=True))
    normal = c.export({A}, A, 0, {A})
    expect("OrdinaryExport", normal is not None, True)
    independent = Catalog(fault)
    restored = (4, "branch", MAIN[2])
    expect("OrdinaryImport", independent.publish(restored, normal), True)
    expect("OrdinaryView", independent.live[restored], Entry(restored, "main", None, (seed,)))
    fresh = (3, "branch", MAIN[2])
    before = c.live.copy()
    expect("NoOverwrite", c.publish(MAIN, package), False)
    damaged = payload.replace(b"safe", b"lost")
    expect("Damage", c.publish(fresh, (damaged, checksum)), False)
    expect("AtomicImport", c.live, before)
    c = Catalog(fault)  # Open a destination with no access to the source store.
    expect("Publish", c.publish(fresh, package), True)
    expect("ProtectedMain", c.protected, {fresh})
    expect("FreshRoot", c.live[fresh], Entry(fresh, "main", None, (cut("safe", 6),), mask_root=fresh))
    expect("NoGrant", c.dispatch(all_access, fresh, fresh, None), None)
    expect("OldCredential", c.dispatch({fresh}, MAIN, fresh, None), None)
    expect("MaskedTemplate", c.from_template(fresh, 0, (3, "branch", 1), "C"), False)
    expect("ImportedCut", c.dispatch({fresh}, fresh, fresh, None), cut("safe", 6))
    return len(checked)


def main():
    print(f"BranchScope: {exercise()} grant sets")
    for fault, expected in (
        ("foreign listing", "Listing"), ("raw diff", "RawDiff"), ("boolean mask", "IndependentMasks"),
        ("foreign diff", "ForeignDiff"), ("scope names", "NestedName"), ("first template", "TemplateCut"),
        ("unprotected template", "RootProtection"), ("masked target", "NoMaskedTarget"),
        ("masked only", "OrdinaryExport"),
        ("strip tenant", "LegacyStore"), ("global names", "CreateWorkspace"), ("global pins", "CreatePin"),
        ("local ID", "Listing"), ("ignore kind", "Listing"), ("inherit grants", "Listing"),
        ("existence", "Hidden"), ("one endpoint", "TwoEndpoints"),
        ("cached outcome", "Hidden"), ("foreign restore", "NoForeignRestore"),
        ("foreign review", "NoForeignReview"), ("masked review", "NoMaskedReview"),
        ("unprotect", "ImmutableScope"), ("switch DSN", "Credential"),
        ("reuse pool", "Pool"), ("follow name", "RecordedIdentity"), ("global request", "RequestScope"),
        ("moving template", "TemplateCut"), ("masked template", "MaskedTemplate"),
        ("include history", "SingleCut"), ("overwrite", "NoOverwrite"), ("skip recheck", "ExportRevoked"),
        ("ignore damage", "Damage"), ("lose marker", "FreshRoot"),
    ):
        try:
            exercise(fault)
        except AssertionError as error:
            if error.args[0] != expected:
                raise
            print(f"BranchScope rejected {fault} through {expected}", error.args[1:])
        else:
            raise AssertionError(f"undetected fault: {fault}")


if __name__ == "__main__":
    main()
