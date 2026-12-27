"""Finite reference for safe_wake in decision_recovery_cases.

One suspension, three independent blockers, two connections scoped to A and
one epoch change. Two committed records distinguish partial from full replay.
The grant and branch are authoritative inputs, independent of compute caches.
No wall clock, process crash, quorum protocol or fairness assumption.
"""
from collections import deque
from dataclasses import dataclass, replace


PREFIX = ("catalog", "rows")
CLIENTS = (1, 2)


@dataclass(frozen=True)
class State:
    busy: frozenset = frozenset(("transaction", "pin", "publication"))
    suspension_taken: bool = False
    requests: tuple = ("absent", "absent")
    branch: str = "A"
    grant: bool = True
    epoch: int = 1
    owner: int = 0
    authority: int = 0
    replay: tuple = ()

    def answer(self, client, status):
        replies = list(self.requests)
        replies[client - 1] = status
        return replace(self, requests=tuple(replies))


def transitions(s, fault):
    if not s.suspension_taken:
        for work in sorted(s.busy):
            yield f"finish {work}", replace(s, busy=s.busy - {work})
        if not s.busy or fault == "interrupt work":
            yield "suspend", replace(s, suspension_taken=True)
        else:
            yield "veto", s
        return

    if s.grant:
        yield "revoke", replace(s, grant=False)
    if s.branch == "A":
        yield "expire A", replace(s, branch="expired")
    if s.branch == "expired":
        yield "create B", replace(s, branch="B")

    # A previous owner may have replayed the entire log. Its authority is
    # fenced even if the bytes of the newly required prefix are identical.
    if s.epoch == 1 and s.owner:
        yield "replace epoch", replace(s, epoch=2, owner=0)
    if s.owner and s.authority != s.epoch:
        yield "establish authority", replace(s, authority=s.epoch, replay=())
    if s.authority == s.epoch and len(s.replay) < len(PREFIX):
        record = PREFIX[len(s.replay)]
        yield f"replay {record}", replace(s, replay=s.replay + (record,))

    for i in CLIENTS:
        status = s.requests[i - 1]
        if status == "absent":
            valid = s.grant and s.branch == "A"
            yield f"arrive {i}", s.answer(i, "queued" if valid else "denied")
        if status != "queued":
            continue
        if not s.owner or (fault == "split wake" and s.owner != i):
            yield f"claim {i}", replace(s, owner=i)

        current = s.authority == s.epoch or (fault == "old authority" and s.owner != 0)
        replayed = len(s.replay) == len(PREFIX) or (fault == "partial replay" and len(s.replay) == 1)
        if not current or not replayed:
            yield f"wait {i}", s
            continue
        permitted = s.grant or fault == "cached grant"
        matches = s.branch == "A" or (fault == "follow name" and s.branch == "B")
        yield f"decide {i}", s.answer(i, "served" if permitted and matches else "denied")


def violation(s, t):
    """Check observable changes against the pre-decision state."""
    if t.suspension_taken and s.busy:
        return "IdleOnly"
    if s.epoch == t.epoch and s.owner and s.owner != t.owner:
        return "SingleOwner"
    if t.authority != s.authority and (not s.owner or t.authority != s.epoch):
        return "OwnerAuthority"
    if s.authority != t.authority and t.replay:
        return "FreshReplay"
    if t.replay != PREFIX[:len(t.replay)]:
        return "OrderedReplay"
    for before, after in zip(s.requests, t.requests):
        if before == after:
            continue
        if before == "absent":
            if after != ("queued" if s.branch == "A" and s.grant else "denied"):
                return "Admission"
        elif before != "queued":
            return "TerminalAnswer"
        elif after not in {"denied", "served"}:
            return "LostRequest"
        elif not s.owner or s.authority != s.epoch:
            return "CurrentAuthority"
        elif s.replay != PREFIX:
            return "CompleteReplay"
        elif after == "served" and not s.grant:
            return "CurrentGrant"
        elif after == "served" and s.branch != "A":
            return "BoundIdentity"
        elif s.grant and s.branch == "A" and after != "served":
            return "ValidRequest"


def explore(fault=None):
    initial = State()
    paths = {initial: ()}
    queue = deque([initial])
    reached = set()
    while queue:
        s = queue.popleft()
        for action, t in transitions(s, fault):
            path = paths[s] + (action,)
            if error := violation(s, t):
                return error, path
            if t not in paths:
                paths[t] = path
                queue.append(t)
            if action == "veto" and len(s.busy) == 1:
                reached.update(s.busy)
            if action.startswith("wait"):
                reached.add("wait for authority" if s.epoch != s.authority else "wait for replay")
            if action.startswith("decide") and s.requests == ("queued", "queued"):
                if s.branch == "B" and s.grant:
                    reached.add("name reuse")
                if s.branch == "A" and not s.grant:
                    reached.add("revocation")
            if (action == "replace epoch" and s.requests == ("queued", "queued")
                    and s.replay == PREFIX):
                reached.add("replace with two waiting")
            if (action.startswith("decide") and t.requests == ("served", "served")
                    and t.epoch == 2):
                reached.add(f"owner {t.owner}")
    required = {"transaction", "pin", "publication", "wait for authority", "wait for replay",
                "name reuse", "revocation", "replace with two waiting", "owner 1", "owner 2"}
    if missing := required - reached:
        raise AssertionError(f"unreachable: {sorted(missing)}")
    print(f"Wake: {len(paths)} states, {len(required)} witnesses")
    return None, ()


def main():
    if (result := explore())[0]:
        raise AssertionError(result)
    for fault, expected in (
        ("interrupt work", "IdleOnly"),
        ("split wake", "SingleOwner"),
        ("old authority", "CurrentAuthority"),
        ("partial replay", "CompleteReplay"),
        ("cached grant", "CurrentGrant"),
        ("follow name", "BoundIdentity"),
    ):
        error, path = explore(fault)
        if error != expected or not path:
            raise AssertionError((fault, expected, error, path))
        print(f"Wake {error}:", " -> ".join(path))


if __name__ == "__main__":
    main()
