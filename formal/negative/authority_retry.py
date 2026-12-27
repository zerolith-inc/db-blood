"""Demand an executable schedule and named counterexamples from AuthorityRetry."""
from collections import Counter
from pathlib import Path
import re
import subprocess
import tempfile


FORMAL = Path(__file__).resolve().parents[1]
SOURCE = (FORMAL / "AuthorityRetry.tla").read_text()
CONFIG = (FORMAL / "AuthorityRetry.cfg").read_text()


def replace_once(text, before, after):
    if text.count(before) != 1:
        raise ValueError(f"Expected a unique match for {before!r}")
    return text.replace(before, after)


def violation(source, check, *, probe=None, action=False):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "AuthorityRetry.tla").write_text(source)
        name, config = "AuthorityRetry", CONFIG
        if probe:
            name = "Schedule"
            (work / "Schedule.tla").write_text(probe)
            config = replace_once(CONFIG, "SPECIFICATION Spec", "SPECIFICATION TraceSpec")
            config += "INVARIANT NotReached\n"
        (work / f"{name}.cfg").write_text(config)
        result = subprocess.run(
            ["tlc", "-workers", "1", f"{name}.tla"], cwd=work, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
        )
    log = result.stdout
    states = re.split(r"^State \d+: <", log, flags=re.MULTILINE)[1:]
    code, kind = (13, "Action property") if action else (12, "Invariant")
    if (result.returncode != code or f"Error: {kind} {check} is violated." not in log
            or len(states) < 2 or not states[0].startswith("Initial predicate>")):
        raise AssertionError(log)
    return states


def witness():
    # The extra counter constrains the schedule. Every action must also be
    # enabled by the original Next. A dead end is not a witness.
    steps = [
        "Dispatch", "Revoke", "Failover", 'Retry("fork")', "Recover",
        'Retry("fork")', "Retire", "Reauthorize", 'Retry("duplicate")',
        "Reuse", "DropRetry", "Finish", "Dispatch", "Commit",
        'Retry("fork")', 'Retry("changed")', 'Retry("fork")',
    ]
    cases = "\n             [] ".join(f"step = {i} -> {action}" for i, action in enumerate(steps))
    probe = rf"""
---- MODULE Schedule ----
EXTENDS AuthorityRetry, Naturals
VARIABLE step
Walk == /\ Next /\ step' = step + 1
        /\ CASE {cases}
             [] OTHER -> FALSE
TraceSpec == Init /\ step = 0 /\ [][Walk]_<<vars, step>>
NotReached == ~(step = {len(steps)} /\ leader = "new" /\ agreed.name = "B"
                /\ agreed.rights = "manage" /\ rows = <<"A">>
                /\ portal = "denied" /\ write = "denied" /\ event = <<"fork", "A">>)
====
"""
    states = violation(SOURCE, "NotReached", probe=probe)
    if len(states) != len(steps) + 1:
        raise AssertionError(states)
    print("AuthorityRetry witness:", " -> ".join(steps))


def fault(before, after, check, actions, final, *, action=False):
    states = violation(replace_once(SOURCE, before, after), check, action=action)
    path = [state.split()[0] for state in states[1:]]
    # Independent steps can be explored in either order.
    if Counter(path) != Counter(actions.split()) or final not in states[-1]:
        raise AssertionError(states)
    print(f"AuthorityRetry {check}:", " -> ".join(path), final)


witness()
fault("serving' = agreed\n", "serving' = [agreed EXCEPT !.rights = \"both\"]\n",
      "RecoveredRegistry", "Revoke Failover Recover", 'leader = "new"')
fault('serving.rights = "none"', r'serving.rights = "none" /\ (leader = "old" \/ kind # "fork")',
      "RetryAnswer", "Revoke Failover Recover Retry", 'event = <<"fork", "A">>')
fault("OTHER -> serving[kind]",
      r'kind = "fork" /\ serving.name = "B" -> serving.name [] OTHER -> serving[kind]',
      "RetryAnswer", "Retire Reuse Retry", 'event = <<"fork", "B">>')
fault('target == "A"', "target == serving.name",
      "DropTarget", "Retire Reuse DropRetry", 'event = <<"drop", "B">>')
fault("portal' = IF CanUseSQL",
      "portal' = IF CanUseSQL" + r' \/ (leader = "new" /\ rows # <<>> /\ serving.name = "A")',
      "FetchBoundary", "Dispatch Finish Revoke Failover Recover Dispatch",
      'event = <<"dispatch", "running">>')
fault("write' = IF CanUseSQL", "write' = IF CanUseSQL" + r' \/ serving.rights = "manage"',
      "WriteBoundary", "Revoke Reauthorize Commit", 'write = "committed"')
fault('!.rights = "manage"', '!.rights = "both"',
      "ManagementOnly", "Revoke Reauthorize", 'rights |-> "both"', action=True)
