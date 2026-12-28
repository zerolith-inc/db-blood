"""Compare one-key schedules with PostgreSQL, TLC traces and a statement-view oracle."""
from contextlib import ExitStack, contextmanager
from itertools import product
import json
from pathlib import Path
import re
import runpy
import select
import shutil
import subprocess
import tempfile
import time

from psycopg import pq

HERE = Path(__file__).resolve().parent
queries = runpy.run_path(str(HERE / "queries.py"))
observe = queries["observe"]
FAILURE = Path("target/evidence/tx-probe.json")
LEVELS = ("read uncommitted", "read committed", "repeatable read", "serializable")
CREATE = "CREATE TABLE tx_probe(id int PRIMARY KEY, v int NOT NULL)"
RESET = ("DELETE FROM tx_probe", "INSERT INTO tx_probe VALUES (1,10)")
READ = "SELECT v FROM tx_probe ORDER BY id"
SQL = {
    "beginA": ("A", "BEGIN ISOLATION LEVEL {}"),
    "beginB": ("B", "BEGIN ISOLATION LEVEL {}"),
    "outer": ("A", "UPDATE tx_probe SET v=v+1 WHERE id=1 RETURNING v"),
    "save": ("A", "SAVEPOINT s"),
    "inner": ("A", "UPDATE tx_probe SET v=v+2 WHERE id=1 RETURNING v"),
    "own": ("A", READ),
    "rewind": ("A", "ROLLBACK TO s"),
    "release": ("A", "RELEASE s"),
    "commit": ("A", "COMMIT"),
    "abort": ("A", "ROLLBACK"),
    "read": ("B", READ),
    "increment": ("B", "UPDATE tx_probe SET v=v+4 WHERE id=1 RETURNING v"),
    "lock": ("B", "SELECT v FROM tx_probe WHERE v=10 FOR UPDATE"),
    "after": ("B", READ),
    "endB": ("B", "COMMIT"),
    "observer": ("C", READ),
}


def schedules():
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copy(HERE.parent / "TxProbe.tla", tmp)
        Path(tmp, "TxProbe.cfg").write_text("INIT Init\nNEXT Next\nINVARIANT Cases\n")
        result = subprocess.run(["tlc", "-workers", "1", "TxProbe"], cwd=tmp, timeout=60,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if result.returncode or "Model checking completed. No error has been found." not in result.stdout:
        raise AssertionError(result.stdout)
    # B can read before resolving the savepoint, before A ends, or after A ends.
    cuts = ((1, 2), (1, 3), (2, 2), (2, 3), (3, 3))
    remaining = set(product(LEVELS, ("rewind", "release"), ("commit", "abort"), ("lock", "increment"), cuts))
    cases = {}
    for block in re.split(r"(?m)^(?=<<|Model checking completed)", result.stdout):
        if not block.startswith("<<"):
            continue
        level, history = json.loads(block.replace("<<", "[").replace(">>", "]"))
        plan, values = zip(*history)
        scope = "rewind" if "rewind" in plan else "release"
        end = "commit" if "commit" in plan else "abort"
        positions = tuple(1 + (i > plan.index(scope)) + (i > plan.index(end))
                          for i, step in enumerate(plan) if step == "read")
        if plan.count("wait") != int(positions[-1] == 2):
            raise AssertionError(("incorrect wait schedule", plan))
        remaining.remove((level, scope, end, plan[-4], positions))
        cases[level, plan] = values
    if remaining:
        raise AssertionError(("missing TLC schedules", remaining))
    return cases


def views(level, plan):
    """Reconstruct each statement's visible row without consulting either server or TLC results."""
    committed = 10
    private = {}
    snapshot = None
    failed = False
    for step in plan:
        if step == "wait":
            yield "B->A"
            continue
        actor, sql = SQL[step]
        if actor == "B" and step != "beginB":
            if snapshot is None or level in LEVELS[:2]:
                snapshot = committed
            base = snapshot
        else:
            base = committed
        visible = private.get(actor, base)
        if step in ("outer", "inner"):
            private[actor] = visible + (1 if step == "outer" else 2)
            yield private[actor]
        elif step == "save":
            saved = private.copy()
            yield "SAVEPOINT"
        elif step == "rewind":
            private = saved
            yield "ROLLBACK"
        elif step in ("commit", "abort", "endB"):
            publish = step != "abort" and not failed
            if publish:
                committed = visible
            private.pop(actor, None)
            yield "COMMIT" if publish else "ROLLBACK"
        elif step in ("lock", "increment"):
            # At statement isolation recheck against the surviving version after the wait.
            if base != committed:
                failed = True
                yield "40001"
            elif step == "lock":
                yield committed if committed == 10 else "empty"
            else:
                private[actor] = committed + 4
                yield private[actor]
        elif sql == READ:
            yield "25P02" if failed and actor == "B" else visible
        else:
            yield sql.split()[0]


def command(conn, sql):
    event = observe(conn, sql)
    if "error" in event["results"][0]:
        raise AssertionError(event)
    return event["results"][0]


@contextmanager
def sessions(dsn):
    with ExitStack() as stack:
        clients = {}
        # Release A and B before dropping our own table, including on mismatch.
        for name in "CBA":
            conn = clients[name] = pq.PGconn.connect(dsn.encode())
            stack.callback(conn.finish)
            command(conn, "SET statement_timeout='10s'")
            if name == "C":
                command(conn, CREATE)
                stack.callback(command, conn, "DROP TABLE tx_probe")
        yield clients


def wait_edge(clients):
    a, b = (clients[name].backend_pid for name in "AB")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if select.select([clients["B"].socket], [], [], 0)[0]:
            clients["B"].consume_input()
            if not clients["B"].is_busy():
                raise AssertionError(("B finished before release", queries["response"](clients["B"].get_result())))
        sql = f"SELECT {a} = ANY(pg_blocking_pids({b}))"
        if command(clients["C"], sql)["rows"] == [["t"]]:
            return
        time.sleep(0.005)
    raise AssertionError("No B -> A wait edge")


def execute(clients, level, plan, events):
    for sql in RESET:
        command(clients["C"], sql)
    pending = None
    for step in plan:
        if step == "wait":
            sql = SQL[plan[-4]][1]
            pending = sql
            # Split send and receive. C observes the blocker before A can finish.
            clients["B"].send_query(sql.encode())
            wait_edge(clients)
            events.append({"wait": "B->A", "sql": sql})
            continue
        actor, sql = SQL[step]
        if pending is not None and actor == "B":
            conn = clients["B"]
            results = [queries["response"](r) for r in iter(conn.get_result, None)]
            event = dict(sql=pending, results=results, state=pq.TransactionStatus(conn.transaction_status).name)
            pending = None
        else:
            event = observe(clients[actor], sql.format(level))
        events.append(dict(event, actor=actor))


def project(event):
    if "wait" in event:
        return event["wait"]
    result, = event["results"]
    if "error" in result:
        return result["error"]
    if "rows" not in result:
        return result["tag"]
    if not result["rows"]:
        return "empty"
    (value,), = result["rows"]
    return int(value)


def matches(events, expected):
    return tuple(map(project, events)) == expected


def controls(level, plan, events, model, oracle):
    if level != "read committed" or not {"lock", "wait", "rewind", "commit"} <= set(plan):
        return 0
    rejected = 0
    for step, value in (("read", 13), ("lock", 10), ("observer", 13), ("wait", "A->B")):
        changed = events.copy()
        i = plan.index(step)
        changed[i] = {"wait": value} if step == "wait" else {"results": [{"rows": [[str(value)]]}]}
        if matches(changed, model) or matches(changed, oracle):
            raise AssertionError(("accepted invalid trace", step, value))
        rejected += 1
    return rejected


def check(reference_dsn, candidate_dsn, cases):
    waits = statements = rejected = 0
    with sessions(reference_dsn) as reference, sessions(candidate_dsn) as candidate:
        for (level, plan), model in sorted(cases.items()):
            oracle = tuple(views(level, plan))
            left, right = [], []
            try:
                execute(reference, level, plan, left)
                execute(candidate, level, plan, right)
                for events in (left, right):
                    if not matches(events, model) or not matches(events, oracle):
                        raise AssertionError("transaction history mismatch")
                if left != right:
                    raise AssertionError("transaction response mismatch")
                rejected += controls(level, plan, left, model, oracle)
            except Exception as exc:
                FAILURE.parent.mkdir(parents=True, exist_ok=True)
                evidence = dict(setup=[CREATE, *RESET], level=level, plan=plan, model=model,
                                oracle=oracle, reference=left, candidate=right, error=str(exc))
                FAILURE.write_text(json.dumps(evidence, indent=2) + "\n")
                raise AssertionError(f"Transaction probe failed, see {FAILURE}") from exc
            waits += plan.count("wait")
            statements += len(plan) - plan.count("wait")
    return dict(tx_schedules=len(cases), tx_waits=waits, tx_statements=statements, tx_negative_controls=rejected)


def replay(reference_dsn, candidate_dsn, path=FAILURE):
    # Rebuild expectations from the checked model, never run SQL from an artifact.
    evidence = json.loads(Path(path).read_text())
    key = evidence["level"], tuple(evidence["plan"])
    return check(reference_dsn, candidate_dsn, {key: schedules()[key]})


def run(reference_dsn, candidate_dsn):
    counts = check(reference_dsn, candidate_dsn, schedules())
    if counts["tx_negative_controls"] != 8:
        raise AssertionError(("unexpected negative control count", counts))
    return counts
