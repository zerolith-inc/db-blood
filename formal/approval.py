"""A frozen two-row cascade with an identity adjustment. Abstract crash cuts."""
from dataclasses import dataclass, replace
from itertools import product


@dataclass(frozen=True)
class View:
    rows: tuple = ("keep", "parent", "referencing child")
    index: tuple = (1, 2, 3)
    sequence: int = 7
    charged: int = 1
    audit: tuple = ()
    owner: str = ""
    origin: str = ""
    version: int = 4


INITIAL = View()
# An independent observation, including main-only cascade and unrelated row.
PUBLISHED = View(("keep",), (1,), 10, 3, ("A",), "A", "review-A", 5)
# Expected *terminal* outcomes, independent of response construction.
# Denial happens before admission. Budget refusal is a label, not an HTTP code.
REJECT = {
    "source_edits_reverted": "409 stale_review",
    "target_edits_reverted": "409 stale_review",
    "policy": "409 stale_review",
    "revoked": None,
    "expired": "410 expired",
    "failed_check": "409 conflict",
    "masked_restore": "409 conflict",
    "missing_identity_consent": "409 identity_consent_required",
}


def replay(entries, fault):
    view = INITIAL
    for request in entries:
        if view.owner == request:
            if fault == "charge twice":
                view = replace(view, charged=view.charged + 2)
            continue
        count = 1 if fault == "skip cascade" else len(view.rows) - 1
        view = View(view.rows[:1], view.index[:1], max(10, view.sequence),
                    view.charged + count, view.audit + (request,), request,
                    "review-" + request, view.version + 1)
    return view


def exercise(change, remaining, stop, result_access, fault=None):
    # Reserve before validation. Limits include one unit of prior expenditure.
    limit = INITIAL.charged + remaining
    required = 2
    held = required if remaining >= required and change != "revoked" else 0
    eligible = change == "ready"
    if fault == "compare values" and change == "target_edits_reverted":
        eligible = True
    log = []
    if held and eligible and stop != "reserved":
        log.append("A")
    if stop == "reserved" and fault == "publish reservation" and held and eligible:
        log.append("A")

    # Business rejections bind their request, unlike denial before admission
    # or a crash before a durable decision. Do not assign quota errors a new API code here.
    recorded = None
    if log:
        recorded = "published"
    elif change == "ready" and stop != "reserved":
        recorded = "budget refused"
    elif stop != "reserved" and change != "revoked":
        recorded = "410 expired" if change == "expired" else "409 conflict"
        if change == "missing_identity_consent":
            recorded = "409 identity_consent_required"
        if change.endswith("_edits_reverted") or change == "policy":
            recorded = "409 stale_review"
        if fault == "wrong expiry" and change == "expired":
            recorded = "409 conflict"
        if fault == "forget conflict":
            recorded = None
    if fault == "record denial" and change == "revoked":
        recorded = "403"

    # Reopen the durable prefix. A provisional reservation becomes a charge
    # only with the effect. Nothing stays held after resolution.
    # Before publication no new state was visible. Losing a reply after
    # publication and acknowledging it differ in what the client can prove.
    visible = replay(log, fault) if stop in ("lost_reply", "acknowledged") else INITIAL
    if held and eligible and ((fault == "show reservation" and stop == "reserved") or
                              (fault == "show unpublished" and stop == "durable")):
        visible = replay(["A"], fault)
    receipt = ("403 denied" if change == "revoked" else recorded) if stop == "acknowledged" else None
    if fault == "wrong receipt" and receipt == "published":
        receipt = "409 stale_review"
    view = replay(log, fault)
    if stop in ("reserved", "durable") and visible != INITIAL:
        raise AssertionError("before publication")
    if (stop in ("lost_reply", "acknowledged") and visible != view) or (
            receipt == "published" and view != PUBLISHED):
        raise AssertionError("acknowledged state")
    held = held if fault == "leak" and not log else 0
    if held or view.charged + held > limit:
        raise AssertionError("reservation")
    published = remaining >= 2 and change == "ready" and stop != "reserved"
    expected = PUBLISHED if published else INITIAL
    if view != expected:
        raise AssertionError("atomic result")
    wanted = REJECT.get(change, "published" if remaining >= 2 else "budget refused")
    if stop == "reserved":
        wanted = None
    if recorded != wanted:
        raise AssertionError("decision mismatch")
    first = ("403 denied" if change == "revoked" else wanted) if stop == "acknowledged" else None
    if receipt != first:
        raise AssertionError("initial reply")

    # The report is now expired. Replay the recorded result even when the
    # conditions for *publication* no longer hold. Request B has no such right.
    for request in ("A", "A", "B"):
        cached = recorded if request == "A" else None
        allowed = result_access or (fault == "disclose cached" and cached == "published")
        answer = "denied" if not allowed else (cached or "no prior decision")
        if not result_access and answer != "denied":
            raise AssertionError("revoked disclosure")
        prior = wanted if request == "A" else None
        if result_access and answer != (prior or "no prior decision"):
            raise AssertionError("retry answer")
        if answer == "published":
            view = replay(log + [request], fault)
        if view != expected:
            raise AssertionError("duplicated effect")
    return "published" if published else "unchanged"


if __name__ == "__main__":
    cases = list(product(["ready", *sorted(REJECT)], (1, 2, 3),
                         ("reserved", "durable", "lost_reply", "acknowledged"), (False, True)))
    results = [exercise(*case) for case in cases]
    if len(results) != 216 or results.count("published") != 12:
        raise AssertionError("missing successful approval or rejection")
    for fault, violation in [
        ("skip cascade", "atomic result"), ("charge twice", "duplicated effect"),
        ("compare values", "atomic result"), ("publish reservation", "atomic result"),
        ("disclose cached", "revoked disclosure"), ("leak", "reservation"),
        ("forget conflict", "decision mismatch"), ("record denial", "decision mismatch"),
        ("show reservation", "before publication"), ("show unpublished", "before publication"),
        ("wrong receipt", "initial reply"), ("wrong expiry", "decision mismatch"),
    ]:
        for case in cases:
            try:
                exercise(*case, fault)
            except AssertionError as error:
                if error.args != (violation,):
                    raise
                print("Review rejected", fault, case, violation)
                break
        else:
            raise AssertionError(f"surviving mutation: {fault}")
    print("Approval: 216 schedules, 12 published, 12 counterexamples.")
