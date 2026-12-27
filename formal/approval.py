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
REJECT = {
    "source_edits_reverted", "target_edits_reverted", "policy", "revoked",
    "expired", "failed_check", "masked_restore", "missing_identity_consent",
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
    eligible = change not in REJECT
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
    elif stop != "reserved" and change not in ("revoked", "ready"):
        recorded = "410 expired" if change == "expired" else "409 conflict"
        if change == "missing_identity_consent":
            recorded = "409 identity_consent_required"
        if change.endswith("_edits_reverted") or change == "policy":
            recorded = "409 stale_review"
        if fault == "forget conflict":
            recorded = None
    if fault == "record denial" and change == "revoked":
        recorded = "403"

    # Reopen the durable prefix. A provisional reservation becomes a charge
    # only with the effect. Nothing stays held after resolution.
    # Before publication no new state was visible. Losing a reply after
    # publication and acknowledging it differ in what the client can prove.
    visible = replay(log, fault) if stop in ("lost_reply", "acknowledged") else INITIAL
    receipt = recorded if stop == "acknowledged" else None
    view = replay(log, fault)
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
    if (change == "revoked" or stop == "reserved") and recorded is not None:
        raise AssertionError("spurious record")

    # The report is now expired. Replay the recorded result even when the
    # conditions for *publication* no longer hold. Request B has no such right.
    for request in ("A", "A", "B"):
        cached = recorded if request == "A" else None
        allowed = result_access or (fault == "disclose cached" and cached == "published")
        answer = "denied" if not allowed else (cached or "no prior decision")
        if not result_access and answer != "denied":
            raise AssertionError("revoked disclosure")
        if result_access and request == "A" and stop != "reserved":
            if change in ("source_edits_reverted", "target_edits_reverted", "policy"):
                if answer != "409 stale_review":
                    raise AssertionError("stale retry")
            if change == "missing_identity_consent" and answer != "409 identity_consent_required":
                raise AssertionError("consent retry")
            if published and answer != "published":
                raise AssertionError("lost decision")
        if request != "A" and answer == "published":
            raise AssertionError("wrong requester")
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
        ("forget conflict", "consent retry"), ("record denial", "spurious record"),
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
    print("Approval: 216 schedules, 12 published, 8 counterexamples.")
