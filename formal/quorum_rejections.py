"""Reject a mispaired SQL peer and retain only completed command results."""
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import tempfile

sql = runpy.run_path(str(Path(__file__).with_name("quorum_sql.py")))
Member, restart, require, establish, accepted = (
    sql["relay"][name] for name in ("Member", "restart", "require", "establish", "accepted")
)


def files(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def scope(stack, root, traffic):
    foreign = root / "foreign"
    foreign.mkdir()
    one, three = (Member(stack, root, i, traffic) for i in (1, 3))
    two, other = (Member(stack, foreign, i, traffic, database=7) for i in (2, 3))
    require(json.loads(one.send("inspect"))["database"] != json.loads(other.send("inspect"))["database"], True)
    for leader, peer in ((one, three), (two, other)):
        require(establish(leader, peer, 1), [])
        require(accepted(leader.serve("fresh", peer)[0]), [])

    for fault in ("foreign", "same member", "nonmember", "format", "redirect"):
        before = files(root)
        probe = one.send("sql 2")
        require(probe.split()[0], "probe")
        voter = other if fault == "foreign" else three
        reply = json.loads(voter.send(probe))
        if fault == "same member":
            reply["id"] = 1
        elif fault == "nonmember":
            reply["id"] = 4
        elif fault == "format":
            reply["format"] -= 1
        result = one.send(json.dumps(reply))
        if fault == "redirect":
            # A valid preflight cannot authorize a promise on a different store.
            require(result.split()[0], "promise")
            request = json.loads(result.split(" ", 1)[1])
            for key, value in (("format", 2), ("candidate", 3), ("candidate", 4), ("target", 2)):
                packet = json.dumps({**request, key: value}, separators=(",", ":"))
                require(three.send("promise " + packet), "unavailable")
            refusal = other.send(result)
            require(refusal, "unavailable")
            result = one.send(refusal)
        require(result, "unavailable")
        require(files(root) == before, True)
        one = restart(stack, root, one, traffic)
        other = restart(stack, foreign, other, traffic)
        for leader, peer in ((one, three), (two, other)):
            require(accepted(leader.serve("fresh", peer)[0]), [])
    sql["promote"](one, three, 2)


def batch(stack, root, traffic, cut):
    one, two, three = (Member(stack, root, i, traffic) for i in (1, 2, 3))
    sql["initialize"](one, three)
    before = int(three.send("publication"))
    command = "BEGIN; UPDATE items SET label='new' WHERE id=1; COMMIT"
    expected = ["BEGIN", "UPDATE 1", "COMMIT"]
    if cut:
        expected = '{"completed":["BEGIN","UPDATE 1"],"error":"unknown"}'
    sql["query"](one, three, command, expected, cut=cut)
    require(int(three.send("publication")), before + int(cut != "before"))
    if cut:
        sql["query"](one, three, sql["SELECT"], "unavailable", 1)
    else:
        sql["query"](one, three, sql["SELECT"], sql["PARENT"], 1)
    three = restart(stack, root, three, traffic)
    sql["promote"](two, three, 2)
    sql["query"](two, three, sql["SELECT"], sql["PARENT"])


if __name__ == "__main__":
    failure = Path("target/evidence/quorum-rejections-failure.json")
    failure.parent.mkdir(parents=True, exist_ok=True)
    failure.unlink(missing_ok=True)
    for case, args in ((batch, (None,)), (batch, ("before",)), (batch, ("after",)), (scope, ())):
        traffic = []
        try:
            with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
                case(stack, Path(directory), traffic, *args)
        except Exception:
            failure.write_text(json.dumps(dict(case=case.__name__, args=args, traffic=traffic)) + "\n")
            raise
    print("Replicated SQL: election scope, redirected promise and three batch publication schedules.")
