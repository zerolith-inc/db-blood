"""Drive two SQL sessions and a fork through three local voting processes."""
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import runpy
import tempfile

relay = runpy.run_path(str(Path(__file__).with_name("quorum_process.py")))
Member, restart, require = (relay[key] for key in ("Member", "restart", "require"))
SELECT = "SELECT * FROM items ORDER BY id"
BASE = [["1", "one"], ["2", "two"]]
CHILD = [["1", "child"], ["2", "two"]]
PARENT = [["1", "new"], ["2", "two"]]


def exchange(leader, peer, command, expected, cut=None):
    """Control delivery separately from the actual vote and decision."""
    result = leader.send(command)
    decisions = []
    interrupted = False
    for _ in range(128):
        op = result.partition(" ")[0]
        if op not in ("promise", "follow", "probe", "decide"):
            break
        if op == "probe" and cut == "admission" and decisions == [False, False] and not interrupted:
            interrupted = True
            result = leader.send("offline")
            continue
        if peer is None:
            require(op, "probe")
            result = leader.send("offline")
            break
        publish = op == "decide" and json.loads(result.split(" ", 1)[1])["publish"]
        if publish and cut == "before":
            interrupted = True
            result = leader.send("offline")
            break
        reply = peer.send(result)
        if op == "decide" and reply.startswith("{"):
            decision = json.loads(reply)
            require(decision["publish"], publish)
            decisions.append(publish)
            if publish:
                require(json.loads(peer.send("publication")), len(decision["entries"]))
                if cut == "after":
                    interrupted = True
                    result = leader.send("offline")
                    break
        result = leader.send(reply)
    require(interrupted, cut is not None)
    require(result, expected)
    return decisions


def promote(leader, peer, epoch):
    require(exchange(leader, peer, f"sql {epoch}", "ready"), [True])


def query(leader, peer, sql, expected, session=0, cut=None):
    command = json.dumps(dict(session=session, branch=4 if session == 2 else 0, sql=sql))
    if isinstance(expected, list):
        expected = json.dumps(expected, separators=(",", ":"))
    decisions = exchange(leader, peer, command, expected, cut)
    if sql == SELECT and expected != "unavailable":
        require(False in decisions, True)
    if expected in ('["COMMIT"]', '["UPDATE 1"]'):
        require(True in decisions, True)


def initialize(leader, peer):
    promote(leader, peer, 1)
    query(leader, peer, "CREATE TABLE items(id bigint PRIMARY KEY,label text)", ["CREATE TABLE"])
    query(leader, peer, "BEGIN; INSERT INTO items VALUES (1,'one'); INSERT INTO items VALUES (2,'two')",
          ["BEGIN", "INSERT 0 1", "INSERT 0 1"])
    query(leader, peer, SELECT, BASE)
    query(leader, peer, SELECT, [], 1)
    query(leader, peer, "COMMIT", ["COMMIT"])
    query(leader, peer, "BEGIN; INSERT INTO items VALUES (3,'gone'); ROLLBACK",
          ["BEGIN", "INSERT 0 1", "ROLLBACK"])
    query(leader, peer, SELECT, BASE, 1)


def handoff(stack, root, traffic, one, two, three, cut):
    initialize(one, three)
    require(True in exchange(one, three, "fork", "fork 4"), True)
    query(one, three, SELECT, BASE, 2)
    query(one, three, "BEGIN; UPDATE items SET label='child' WHERE id=1", ["BEGIN", "UPDATE 1"], 2)
    before = int(three.send("publication"))
    if cut:
        query(one, three, "COMMIT", "unknown", 2, cut)
        require(int(three.send("publication")), before + int(cut == "after"))
        query(one, three, SELECT, "unavailable", 1)
        one = restart(stack, root, one, traffic)
        require(one.serve("fresh", three)[0], "unavailable")
    else:
        query(one, three, "COMMIT", ["COMMIT"], 2)
        query(one, three, "BEGIN; INSERT INTO items VALUES (3,'private')", ["BEGIN", "INSERT 0 1"])
        query(one, three, SELECT, BASE + [["3", "private"]])
        query(one, three, SELECT, BASE, 1)
    agreed = json.loads(three.send("inspect"))["entries"]
    require(len(agreed), before + 1)
    require(json.loads(two.send("inspect"))["entries"], [])
    three = restart(stack, root, three, traffic)
    # The next promise can clear the publication marker and adoption can
    # republish even an unacknowledged tail. Inspect recovery in isolation.
    require(json.loads(three.send("inspect"))["entries"], agreed)
    require(json.loads(three.send("publication")), before + int(cut != "before"))
    promote(two, three, 2)
    query(two, three, SELECT, BASE)
    query(two, three, SELECT, CHILD, 2)
    query(two, three, "UPDATE items SET label='new' WHERE id=1", ["UPDATE 1"])
    if not cut:
        for statement, session in ((SELECT, 1), ("COMMIT", 0), (SELECT, 1)):
            query(one, None, statement, "unavailable", session)
    for statement in (SELECT, "UPDATE items SET label='lost' WHERE id=1"):
        query(two, None, statement, "unavailable")
    query(two, three, SELECT, PARENT)
    one = restart(stack, root, one, traffic)
    require(json.loads(one.send("inspect"))["entries"], agreed)
    for voter in (three, one):
        two = restart(stack, root, two, traffic)
        promote(two, voter, 2)
        query(two, voter, SELECT, PARENT)
        query(two, voter, SELECT, CHILD, 2)
        recovered = json.loads(voter.send("inspect"))["entries"]
        require(recovered[:-1], agreed)
        require(recovered, json.loads(three.send("inspect"))["entries"])


def corrupt(stack, root, traffic, one, two, three, incumbent):
    initialize(one, three)
    one = restart(stack, root, one, traffic)
    committed = json.loads(three.send("inspect"))["entries"]
    invalid = committed + [[88]]
    require(json.loads(one.send("propose 1 X"))["entries"], invalid)
    leader, voter, epoch = (one, two, 1) if incumbent else (two, one, 2)
    require(exchange(leader, voter, f"sql {epoch}", "corrupt"), [])
    leader = restart(stack, root, leader, traffic)
    one, two = (leader, voter) if incumbent else (voter, leader)
    require(json.loads(one.send("inspect"))["entries"], invalid)
    blank = json.loads(two.send("inspect"))
    require((blank["entries"], blank["accepted"], two.send("publication")), ([], 0, "null"))
    promote(two, three, 3)
    query(two, three, SELECT, BASE)
    two = restart(stack, root, two, traffic)
    promote(two, one, 3)
    query(two, one, SELECT, BASE)
    require(json.loads(one.send("inspect"))["entries"], committed)
    two = restart(stack, root, two, traffic)
    require(exchange(two, one, "admission 3", "checking"), [True])
    require(exchange(two, one, "disconnect", "fenced", "admission"), [False, False, False])


def recheck(stack, root, traffic, one, two, three, command):
    require(exchange(one, three, "admission 1", "checking"), [True])
    decisions = exchange(one, three, command, "locked")
    require(decisions.count(True), 2 if command == "allocate" else 1)
    exchange(one, three, "contend", "waiting")
    require(exchange(one, three, "commit", "committed").count(True), 1)
    require(exchange(one, three, "resume", "rechecked"), [False])


ROW_RESULTS = {
    "abort": "granted", "deadlock": "deadlock", "skip": "skip", "nowait": "nowait",
    "replace": "granted", "repeatable": "serialization", "serial": "serialization",
    "suspended": "unavailable", "revoked": "unavailable",
}


def row_decision(stack, root, traffic, one, two, three, scenario):
    require(exchange(one, three, "admission 1", "checking"), [True])
    decisions = exchange(one, three, scenario, "published")
    require(decisions.count(True), 3 if scenario in ("replace", "repeatable", "serial") else 2)
    if scenario == "revoked":
        require(one.send("decide-row").partition(" ")[0], "probe")
        require(exchange(one, three, "offline", "unavailable"), [False])
        return
    expected = ROW_RESULTS[scenario]
    require(one.send("decide-row"), expected)
    if expected == "granted":
        require(exchange(one, three, "write", "written").count(True), 2)


def agreement(stack, root, traffic, one, two, three, current):
    require(exchange(one, three, "admission 1", "checking"), [True])
    previous = three.send("inspect")
    request = one.send("agreement")
    while request.startswith(("probe ", "decide ")):
        request = one.send(three.send(request))
    require(request.partition(" ")[0], "follow")
    if current:
        require(one.send(three.send(request)), "quorum_agreed")
        require(three.send("publication"), "0")
        require(exchange(one, three, "", "written"), [True])
    else:
        require(one.send(previous), "unknown")
        require(three.send("publication"), "0")


def completed(stack, root, traffic, one, two, three, scenario):
    require(exchange(one, three, "admission 1", "checking"), [True])
    decisions = exchange(one, three, scenario, "completed")
    require(decisions.count(True), 2 if scenario.startswith("advance") else 1)
    require(exchange(two, three, "admission 2", "checking"), [True])
    require(exchange(two, three, "replace-value", "updated").count(True), 1)
    require(one.send("reuse"), "unavailable")


def retained(stack, root, traffic, one, two, three, operation):
    require(exchange(one, three, "admission 1", "checking"), [True])
    if operation in ("resume", "retry"):
        exchange(one, three, "wait", "started")
        require(one.send("lock"), "waiting")
        if operation == "resume":
            require(exchange(one, three, "resume", "resumed"), [False])
            return
    else:
        require(True in exchange(one, three, "retain", "held"), True)
    require(exchange(two, three, "admission 2", "checking"), [True])
    require(True in exchange(two, three, "write", "updated"), True)
    exchange(one, None, operation, "unavailable")
    if operation != "retry":
        require(one.send("snapshot"), "original")
        exchange(one, None, "admit", "unavailable")


@contextmanager
def trial(failure, case, **variant):
    traffic = []
    try:
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            yield stack, Path(directory), traffic
    except Exception:
        failure.write_text(json.dumps(dict(case=case.__name__, **variant, traffic=traffic)) + "\n")
        raise


if __name__ == "__main__":
    failure = Path("target/evidence/quorum-sql-failure.json")
    failure.parent.mkdir(parents=True, exist_ok=True)
    failure.unlink(missing_ok=True)
    for case, variants in ((handoff, (None, "before", "after")), (corrupt, (False, True)),
                           (recheck, ("recheck", "allocate")),
                           (row_decision, ROW_RESULTS),
                           (completed, ("advance", "unchanged", "zero", "advance-zero", "held", "advance-held")),
                           (agreement, (True, False)),
                           (retained, ("read", "head", "changed", "resume", "retry"))):
        for variant in variants:
            with trial(failure, case, variant=variant) as (stack, root, traffic):
                members = [Member(stack, root, i, traffic) for i in (1, 2, 3)]
                case(stack, root, traffic, *members, variant)
    print("Replicated SQL: 3 handoffs, 2 corrupt selections, rollback, retained access, wait retries, shared allocation rechecks and rejoin.")
