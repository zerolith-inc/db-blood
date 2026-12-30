"""Run Phase 1 acceptance on release processes in the local, single_s3 and ha_s3 profiles.

--mode three-profiles covers durability, branching and management in every profile.
--mode full also requires every other Phase 1 workflow. A missing, skipped or
failing workflow fails the run. Each workflow runs in its own process and
directory. The parent audits the saved client histories independently.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from copy import deepcopy
import fcntl
from functools import partial
from hashlib import sha256
import http.client
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import runpy
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
import tomllib

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
from client_history import History, brief, incomplete
from harness.checksum import crc32c
from harness.local import postgres_reference

EVIDENCE = Path("target/evidence")
REPORT = EVIDENCE / "phase1-acceptance.json"
GAP = 3
DATABASE = "02" * 16
CLIENTS = {
    "psql": "formal/postgres/local_server.py", "sqlalchemy": "formal/orm_process.py",
    "django": "formal/orm_process.py", "active_record": "formal/orm_process.py",
    "drizzle": "formal/orm_process.py", "prisma": "formal/orm_process.py",
    "pgjdbc": "formal/jdbc_process.py", "sqlx": "verification/rust/sqlx/compare.py",
    "dbeaver": "formal/dbeaver_process.py",
}
SCRIPTS = {
    "customer_isolation/scopes_and_credentials": "formal/local_workspace.py",
    "customer_isolation/portable": "formal/local_portable.py",
    "agent_work/review_budget_origin_retention_tracking": "formal/agent_work_process.py",
    "agent_work/masking": "formal/workspace_protection_process.py",
    "tls/verify_full_scram": "formal/tls_process.py",
    "transfer_cases": "formal/transfer_process.py",
    "sql_surface": "formal/postgres/surface_report.py",
}


class Gap(Exception):
    """The candidate or its verifier is absent. This is never a pass."""


def require(ok, *reason):
    if not ok:
        raise AssertionError(reason)


# The parent replays these saved events without any engine state.

def state_after(events):
    """Apply acknowledged commits in client order. A restore rewinds to its named cut."""
    branches, cuts = {"main": {}}, {}
    for event in events:
        if event["kind"] == "commit":
            rows = branches.setdefault(event["branch"], {})
            for key in event["deleted"]:
                del rows[key]
            rows.update(event["rows"])
        elif event["kind"] == "branched":
            branches[event["branch"]] = dict(branches[event["source"]])
        elif event["kind"] == "cut":
            cuts[event["name"]] = deepcopy(branches)
        elif event["kind"] == "rewind":
            branches = deepcopy(cuts[event["name"]])
    return cuts


def audit(history, schedule, needs=()):
    """Check a single job against the schedule requested by the parent."""
    events = history["events"]
    require(history["schedules"] == [schedule] and all(e["schedule"] == schedule for e in events),
            "wrong schedule", schedule, history["schedules"])
    missing = incomplete([schedule], events)
    require(not missing, "incomplete history", missing)
    recovered = 0
    cuts, reported = state_after(events), {}
    for event in events:
        if event["kind"] == "recovered":
            expected = sorted(map(list, cuts[event["cut"]].get(event["branch"], {}).items()))
            require(event["rows"] == expected, "recovered rows", schedule, event["cut"], event["branch"])
            recovered += 1
        if event["kind"] != "position":
            continue
        database, position, token = event.get("database"), event["position"], event.get("token")
        require(isinstance(event["source"], str) and event["source"].strip()
                and type(position) is int and position >= 0, "invalid durable position", schedule, event)
        prior = reported.get(database)
        if event["source"] == "restore":
            require(prior and prior[0] == position and token == prior[1],
                    "restore position", schedule, prior, (position, token))
        else:
            require(not prior or prior[0] <= position, "reported position went backwards", schedule, prior, position)
            reported[database] = position, token
    positions = [{k: e.get(k) for k in ("schedule", "source", "position", "database", "token")}
                 for e in events if e["kind"] == "position"]
    require("recovered" not in needs or recovered, "missing recovered rows", schedule)
    missing = set(needs) - {"recovered"} - {p["source"] for p in positions}
    require(not missing, "missing durable evidence", sorted(missing))
    return positions, recovered


def verdict(required, workflows):
    """Name every required workflow that did not pass and every executed one that failed."""
    unmet = {name: workflows.get(name, {}).get("status", "missing") for name in required}
    unmet |= {name: item["status"] for name, item in workflows.items() if item["status"] == "failed"}
    return {name: status for name, status in unmet.items() if status != "passed"}


def rejected(check, *args):
    try:
        check(*args)
    except AssertionError:
        return True
    return False


def challenge(history, schedule, needs=()):
    """Damage one observation at a time in an accepted history."""
    positions, recovered = audit(history, schedule, needs)
    faults = {}

    def fault(name, change):
        damaged = deepcopy(history)
        change(damaged["events"])
        require(rejected(audit, damaged, schedule, needs), "accepted fault", name)
        faults[name] = "rejected"

    def last(events, kind, **fields):
        return next(e for e in reversed(events) if e["kind"] == kind and all(e.get(k) == v for k, v in fields.items()))

    kinds = {e["kind"] for e in history["events"]}
    if "recovered" in kinds:
        fault("dropped commit", lambda es: last(es, "recovered")["rows"].pop())
        fault("changed row", lambda es: last(es, "recovered")["rows"][-1].__setitem__(1, "damaged"))
    if any(e["kind"] == "position" and e["source"] == "restore" for e in history["events"]):
        for change in (-1, 1):
            fault(f"restore position {change:+}", lambda es, n=change: last(es, "position", source="restore").update(
                position=last(es, "position", source="restore")["position"] + n))
        fault("restore token", lambda es: last(es, "position", source="restore").update(token="0" * 64))
    fault("no durable position", lambda es: es.__setitem__(slice(None), [e for e in es if e["kind"] != "position"]))
    fault("no client calls", lambda es: es.__setitem__(slice(None), [e for e in es if "returned" not in e]))
    return positions, recovered, faults


def challenge_verdict(required, workflows):
    """Every required workflow must change the verdict when it is skipped, failed or absent."""
    accepted = {name: dict(status="passed") for name in required}
    require(not verdict(required, accepted), "rejected complete run")
    for name in required:
        for status in ("skipped", "failed", "gap", None):
            damaged = {k: v for k, v in accepted.items() if k != name} | ({name: dict(status=status)} if status else {})
            require(name in verdict(required, damaged), "accepted unmet workflow", name, status)
    require("extra" in verdict(required, accepted | {"extra": dict(status="failed")}), "accepted failed workflow")


def self_test():
    call = dict(schedule="s", kind="sql", invoked=1, returned=2)
    events = [
        call, dict(schedule="s", kind="commit", branch="main", rows={"1": "a", "2": "b"}, deleted=[]),
        dict(schedule="s", kind="branched", branch="trial", source="main"),
        dict(schedule="s", kind="commit", branch="trial", rows={"2": "child"}, deleted=["1"]),
        dict(schedule="s", kind="position", source="external", position=4, database="d", token="t"),
        dict(schedule="s", kind="cut", name="external"),
        dict(schedule="s", kind="commit", branch="main", rows={"3": "unarchived"}, deleted=[]),
        dict(schedule="s", kind="position", source="restore", position=4, database="d", token="t"),
        dict(schedule="s", kind="rewind", name="external"),
        dict(schedule="s", kind="recovered", cut="external", branch="trial", rows=[["2", "child"]]),
        dict(schedule="s", kind="recovered", cut="external", branch="main", rows=[["1", "a"], ["2", "b"]]),
    ]
    history = dict(schedules=["s"], events=events)
    _, _, faults = challenge(history, "s", ("external", "restore", "recovered"))
    late = deepcopy(history)
    late["events"][-1]["rows"].append(["3", "unarchived"])
    require(rejected(audit, late, "s"), "accepted a commit after the restored cut")
    leaked = deepcopy(history)
    leaked["events"][-1]["rows"][1][1] = "child"
    require(rejected(audit, leaked, "s"), "accepted a child write on the parent")
    require(rejected(audit, dict(schedules=["s", "skipped"], events=events), "s"), "accepted an empty schedule")
    require(rejected(audit, history, "s", ("replicated",)), "accepted a missing position source")
    # A single position cannot fail a monotonicity or restore check by accident.
    sample = dict(schedules=["s"], events=[call, dict(events[4], position=0)])
    audit(sample, "s", ("external",))
    require(rejected(audit, sample, "other"), "accepted another job's schedule")
    require(rejected(audit, dict(sample, events=sample["events"] + [dict(call, schedule="other")]), "s"),
            "accepted an event from another job")
    mislabeled = dict(sample, events=sample["events"] + [dict(events[4], source="recovered")])
    require(rejected(audit, mislabeled, "s", ("external", "recovered")), "accepted a position as recovered rows")
    invalid = [dict(position=-1), dict(position=False), dict(position=1.0), dict(source=" ")]
    for fields in invalid:
        damaged = dict(sample, events=[call, dict(events[4], **fields)])
        require(rejected(audit, damaged, "s"), "accepted invalid position", fields)
    required = [*required_workflows("full")]
    challenge_verdict(required, {})
    print(f"Acceptance controls: {len(faults) + 7 + len(invalid)} damaged histories and {4 * len(required) + 1} unmet verdicts rejected.")


# The remaining functions run in one workflow's own process.

def isolate():
    """Enter a network with only loopback. Parallel workflows then cannot take each other's ports."""
    uid, gid = os.getuid(), os.getgid()
    os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)
    for name, text in (("setgroups", "deny"), ("uid_map", f"{uid} {uid} 1"), ("gid_map", f"{gid} {gid} 1")):
        Path("/proc/self", name).write_text(text)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        fcntl.ioctl(sock, 0x8914, struct.pack("16sH14x", b"lo", 1))  # SIOCSIFFLAGS, IFF_UP


def load(name, binary, probe):
    """Each job has a dedicated process. Only load the fixtures it uses."""
    global BINARY, PROBE, HISTORY, HOST, ha, single, local, s3, compare
    BINARY, PROBE = binary, probe
    # Both branch scenarios use the HA harness's operator for offline edits.
    if name.startswith("ha_s3/") or name in ("local/branches", "single_s3/recovery"):
        ha = runpy.run_path(str(HERE / "ha_server.py"), init_globals=dict(binary=binary, probe=probe))
        single = ha["single"]
    elif name.startswith("single_s3/"):
        single = runpy.run_path(str(HERE / "single_server.py"), init_globals=dict(binary=binary))
    else:
        from harness.process import compare
        local = runpy.run_path(str(HERE / "local_process.py"))
        HOST, HISTORY = local["HOST"], History()
        return
    local, s3, compare, HISTORY = (single[k] for k in ("local", "s3", "compare", "HISTORY"))
    HOST = local["HOST"]


def note(kind, **fields):
    HISTORY.events.append(dict(schedule=HISTORY.schedule, kind=kind, at=time.monotonic_ns(), **fields))


def committed(branch, rows, deleted=()):
    """Record rows only after the client received the commit acknowledgement."""
    note("commit", branch=branch, rows={str(k): brief(v) for k, v in rows.items()}, deleted=[*map(str, deleted)])


def recovered(cut, branch, rows):
    note("recovered", cut=cut, branch=branch, rows=sorted([str(k), brief(v)] for k, v in rows))
    current = [e for e in HISTORY.events if e["schedule"] == HISTORY.schedule]
    compare((cut, branch), current[-1]["rows"], sorted(map(list, state_after(current)[cut].get(branch, {}).items())))


def query_rows(conn, cut, branch, columns=("id", "label")):
    """Compare a primary key scan with every label lookup on the release server."""
    cursor = conn.execute("SELECT * FROM items ORDER BY id")
    compare(("columns", branch), tuple(c.name for c in cursor.description), columns)
    rows = [row[:2] for row in cursor.fetchall()]
    for label in {label for _, label in rows} | {"absent"}:
        found = conn.execute(f"SELECT id FROM items WHERE label='{label}' ORDER BY id").fetchall()
        compare(("label lookup", branch, label), found, [(k,) for k, v in rows if v == label])
    recovered(cut, branch, rows)


def zerolith(*args, status=0):
    run = subprocess.run([BINARY, *map(str, args)], capture_output=True, text=True, timeout=15)
    compare(("zerolith", args), run.returncode, status)
    return run.stdout


def fields(line):
    return dict(part.split("=", 1) for part in line.split())


def local_position(data):
    info = fields(zerolith("status", "--data-dir", data))
    compare("local status", (info["profile"], info["external"]), ("local", "none"))
    HISTORY.position("local", int(info["committed"]), database=info["database"])


def prepared(data, profile):
    """Create an empty store with the branch probe's fixed database ID."""
    (data / "db.v2").mkdir(mode=0o700, parents=True)
    data.chmod(0o700)
    subprocess.run([PROBE, data / "db.v2", "init", "-"], check=True, capture_output=True, timeout=10)
    identity = b"ZID2" + bytes([profile]) + bytes.fromhex(DATABASE)
    (data / "identity.v2").write_bytes(identity + crc32c(identity).to_bytes(4, "little"))


SEED = ["CREATE TABLE items(id bigint PRIMARY KEY, label text)", "CREATE INDEX items_label ON items(label)",
        "INSERT INTO items VALUES (1,'base'),(2,'keep')"]
MAIN = ("id", "label", "parent_only")
TRIAL = ("id", "label", "child_only")


def diverge(run):
    """Change rows and columns differently on both sides of a new fork."""
    note("branched", branch="trial", source="main")
    run("trial", "ALTER TABLE items ADD child_only text")
    run("trial", "DELETE FROM items WHERE id=1")
    committed("trial", {}, [1])
    run("trial", "UPDATE items SET label='from-trial' WHERE id=2")
    committed("trial", {2: "from-trial"})
    run("main", "ALTER TABLE items ADD parent_only text")
    run("main", "UPDATE items SET label='from-main' WHERE id=1")
    committed("main", {1: "from-main"})


def operator(stack, data):
    return ha["Operator"](stack, data / "db.v2", "operate-local", "local", 1, f"{HOST}:1")


def fork_by_probe(stack, data):
    """Fork through the engine's management API while the server is stopped."""
    control = operator(stack, data)
    reply = control("manage", json.dumps(dict(request_id="fork", name="trial", source_branch_id=0)),
                    method="POST", path="/branches")
    require(reply.startswith("201 "), "fork", reply)
    trial = json.loads(reply[4:])["id"]
    diverge(lambda name, sql: compare(sql, control("sql", sql, branch=trial if name == "trial" else 0)[:2], '["'))
    control.close()
    return trial


def probe_rows(stack, data, cut, trial):
    """Force heap and index reads on both branches and check their separate columns."""
    control = operator(stack, data)
    for name, branch, own, other in (("main", 0, "parent_only", "child_only"), ("trial", trial, "child_only", "parent_only")):
        rows = json.loads(control("heap", "SELECT id,label FROM items ORDER BY id", branch=branch))
        for label in {label for _, label in rows} | {"absent"}:
            sql = f"SELECT id,label FROM items WHERE label='{label}' ORDER BY id"
            for access, index in (("heap", ""), ("index", "items_label")):
                compare((access, name, label), json.loads(control(access, sql, branch=branch, path=index)),
                        [row for row in rows if row[1] == label])
        json.loads(control("sql", f"SELECT {own} FROM items", branch=branch))
        compare(("inherited column", name), control("sql", f"SELECT {other} FROM items", branch=branch), "error 42703")
        recovered(cut, name, rows)
    control.close()


def local_lifecycle(root, stack, port):
    data = root / "data"
    data.mkdir(mode=0o700)
    # check_server loads the schema and rows with psql and libpq. It also
    # checks an aborted batch, a duplicate key and an uncommitted disconnect.
    with local["running"](BINARY, data, local["free_port"]()) as (proc, conn):
        local["client"]["check_server"](HOST, conn.info.port)
        committed("main", {1: "固", 2: "keep"})
        with HISTORY.connect(conn.info.dsn, autocommit=True) as writer:
            writer.execute("INSERT INTO items VALUES (4,'durable')")
            committed("main", {4: "durable"})
            writer.execute("BEGIN; INSERT INTO items VALUES (5,'pending')")
            local["refused"](BINARY, data, local["free_port"](), "second writer")
            local_position(data)
            note("cut", name="SIGKILL")
            local["stop"](proc, conn, signal.SIGKILL)
            writer.close()
    with local["running"](BINARY, data, local["free_port"]()) as (proc, conn):
        with HISTORY.connect(conn.info.dsn, autocommit=True) as reader:
            query_rows(reader, "SIGKILL", "main")
        local_position(data)
        local["stop"](proc, conn, signal.SIGTERM)
    local["damaged_store"](BINARY, data)


def seed(conn):
    for sql in SEED:
        conn.execute(sql)
    committed("main", {1: "base", 2: "keep"})


def local_branches(root, stack, port):
    data = root / "data"
    prepared(data, 0)
    with local["running"](BINARY, data, local["free_port"]()) as (proc, conn):
        with HISTORY.connect(conn.info.dsn, autocommit=True) as writer:
            seed(writer)
        local["stop"](proc, conn, signal.SIGKILL)
    trial = fork_by_probe(stack, data)
    for cut in ("first SIGKILL", "second SIGKILL"):
        with local["running"](BINARY, data, local["free_port"]()) as (proc, conn):
            with HISTORY.connect(conn.info.dsn, autocommit=True) as writer:
                key = 3 if cut.startswith("first") else 4
                writer.execute(f"INSERT INTO items VALUES ({key},'parent',NULL)")
                committed("main", {key: "parent"})
                note("cut", name=cut)
                query_rows(writer, cut, "main", MAIN)
            local_position(data)
            local["stop"](proc, conn, signal.SIGKILL)
        probe_rows(stack, data, cut, trial)


def external_cut(data, port, selector):
    """Require the reported lag to reach zero, then record the exact selection."""
    def caught_up():
        run = subprocess.run([BINARY, "status", "--data-dir", data, "--profile", "single_s3", *single["endpoint"](port)],
                             capture_output=True, text=True, timeout=10)
        info = fields(run.stdout) if run.returncode == 0 else {}
        return info.get("lag") == "0" and single["point"](selector)[0] == int(info["external"])

    single["wait_for"](caught_up, "external point never caught up", timeout=10)
    position, token = single["point"](selector)
    args = [*single["endpoint"](port), "--database-id", selector.parent.name]
    compare("reported token", zerolith("archive-status", *args), f"selected {position} {token}\n")
    HISTORY.position("external", position, database=selector.parent.name, token=token)
    return position, token


def restored(target, port, database, position, token, cut="external"):
    target.mkdir(mode=0o700)
    args = [*single["endpoint"](port), "--database-id", database]
    single["reject"]([BINARY, "restore", *args, "--data-dir", target, "--token", "0" * 64])
    compare("nothing installed for another token", list(target.iterdir()), [])
    compare("restore", zerolith("restore", *args, "--data-dir", target, "--token", token), f"restored {position}\n")
    HISTORY.position("restore", position, database=database, token=token)
    note("rewind", name=cut)


def single_recovery(root, stack, port):
    data = root / "data"
    prepared(data, 1)
    selector = root / f"store/zdb/database-v2/{DATABASE}/selected-v2"
    hold, pending, resume = Event(), Event(), Event()

    def delay(request, reply):
        if hold.is_set() and not resume.is_set() and request.command == "PUT" and "/v2-" in request.path:
            pending.set()
            return resume.wait(15)
        return True

    with s3["forwarding"](port, delay) as relay, single["running"](data, relay) as (proc, conn):
        seed(conn)
        before = external_cut(data, port, selector)
        hold.set()
        try:
            for key in (3, 4):
                conn.execute(f"INSERT INTO items VALUES ({key},'during')")
                committed("main", {key: "during"})
                require(pending.wait(5), "no WAL PUT in flight")
            compare("selection during the PUT", single["point"](selector), before)
        finally:
            resume.set()
        external_cut(data, port, selector)
        proc.terminate()
        compare("shutdown", proc.wait(timeout=10), 0)
    trial = fork_by_probe(stack, data)
    with single["running"](data, port) as (proc, conn):
        note("cut", name="external")
        query_rows(conn, "external", "main", MAIN)
        position, token = external_cut(data, port, selector)
    # These rows are acknowledged locally but never reach S3.
    with single["running"](data, local["free_port"]()) as (proc, conn):
        conn.execute("INSERT INTO items VALUES (9,'unarchived',NULL)")
        committed("main", {9: "unarchived"})
        note("cut", name="offline")
        query_rows(conn, "offline", "main", MAIN)
        proc.kill()
        proc.wait(timeout=5)
    shutil.rmtree(data)
    target = root / "restored"
    restored(target, port, DATABASE, position, token)
    probe_rows(stack, target, "external", trial)
    with single["running"](target, port) as (_, conn):
        query_rows(conn, "external", "main", MAIN)
        conn.execute("INSERT INTO items VALUES (5,'after',NULL)")
        committed("main", {5: "after"})
        note("cut", name="after restore")
        query_rows(conn, "after restore", "main", MAIN)
        external_cut(target, port, selector)


def single_fork_in_flight(root, stack, port):
    # This helper starts its own endpoint and takes the probe as its executable.
    nested = root / "live"
    nested.mkdir()
    with HISTORY.call("live fork", database=DATABASE):
        subprocess.run([sys.executable, "-I", HERE / "s3_restore.py", PROBE, "--live-fork", nested],
                       check=True)
    single["record_point"](nested / f"store/zdb/database-v2/{DATABASE}/selected-v2", 15)


class Link:
    """A TCP link to one voter. cut() keeps both processes alive but drops their traffic."""

    def __init__(self, stack, target):
        self.target, self.up, self.epoch = target, True, 0
        self.listener = stack.enter_context(socket.create_server((HOST, 0)))
        self.port = self.listener.getsockname()[1]
        # Wake accept before ExitStack closes the listener.
        stack.callback(self.listener.shutdown, socket.SHUT_RDWR)
        Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                peer, _ = self.listener.accept()
            except OSError:
                return
            epoch = self.epoch if self.up else None
            try:
                voter = socket.create_connection((HOST, self.target), timeout=5)
            except OSError:
                peer.close()
                continue
            voter.settimeout(None)
            for source, sink in ((peer, voter), (voter, peer)):
                Thread(target=self.pump, args=(source, sink, epoch), daemon=True).start()

    def pump(self, source, sink, epoch):
        try:
            while data := source.recv(65536):
                if epoch == self.epoch:
                    sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def cut(self):
        self.up, self.epoch = False, self.epoch + 1

    def heal(self):
        self.up = True


def lead(stack, root, member, epoch, peer, address, remote):
    """Create at epoch 1 or recover the selected member with one voter."""
    port = local["free_port"]()
    command = [BINARY, "leader", "create" if epoch == 1 else "recover", root / str(member), DATABASE, str(member),
               str(epoch), str(peer), f"{HOST}:{address}", "--port", str(port), "--profile", "ha_s3",
               *single["endpoint"](remote)]
    with HISTORY.call("leader", member=member, epoch=epoch, peer=peer):
        proc = stack.enter_context(subprocess.Popen(command, env=local["server_env"]()))
        stack.callback(ha["stop"], proc)
        dsn = local["client"]["local_dsn"](HOST, port)
        deadline = time.monotonic() + 20
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                return proc, stack.enter_context(HISTORY.connect(dsn, autocommit=True))
            except ha["psycopg"].OperationalError:
                time.sleep(0.02)
        raise AssertionError(("leader startup", member, epoch, proc.poll()))


def fenced(dsn, sessions):
    """Without a majority, admitted sessions lose their next statement and new logins are refused."""
    for conn, sql in zip(sessions, ("SELECT id FROM items ORDER BY id", "INSERT INTO items VALUES (99,'lost')"), strict=True):
        try:
            conn.execute(sql)
        except ha["psycopg"].Error as error:
            compare("fenced", (error.sqlstate, conn.closed), ("57P03", True))
        else:
            raise AssertionError(("statement without a majority", sql))
    port = ha["psycopg"].conninfo.conninfo_to_dict(dsn)["port"]
    with HISTORY.call("login", port=port) as event:
        event["refused"] = ha["tcp"]["refused_login"](port).decode()
    compare("fenced login", event["refused"], "57P03")


def ha_position(selector, port, position):
    single["wait_for"](lambda: single["point"](selector)[0] == position,
                       ("external position", position, single["point"](selector)[0]), timeout=15)
    token = single["point"](selector)[1]
    compare("verified external point",
            zerolith("status", "--profile", "ha_s3", *single["endpoint"](port), "--database-id", DATABASE),
            f"profile=ha_s3 database={DATABASE} external={position} token={token}\n")
    HISTORY.position("external", position, database=DATABASE, token=token)
    return token


def settled(selector):
    """Wait until the archive stops advancing while no client is writing."""
    seen = [None, 0]

    def quiet():
        current = single["point"](selector)[0]
        if current is None or current != seen[0]:
            seen[:] = current, time.monotonic()
        return current is not None and time.monotonic() - seen[1] > 1

    single["wait_for"](quiet, "archive never settled", timeout=15)
    return seen[0]


def ha_partition(root, stack, port):
    (root / "1").mkdir(mode=0o700)
    stop, voter = ha["stop"], partial(ha["voter"], stack, root)
    standby, _ = voter(2, [])
    witness, address = voter(3, [])
    link = Link(stack, address)
    selector = root / f"store/zdb/database-v2/{DATABASE}/selected-v2"
    original, old = lead(stack, root, 1, 1, 3, link.port, port)
    require((selector.parent / "cluster-v1").is_file(), "missing cluster claim")
    seed(old)
    old.execute("CREATE TABLE payloads(id bigint PRIMARY KEY, body text)")
    # No earlier write can finish after this one. Count single commits from here.
    position = settled(selector)

    def write(conn, key, label, table="items"):
        nonlocal position
        conn.execute(f"INSERT INTO {table} VALUES ({key},'{label}')")
        committed("main" if table == "items" else table, {key: label})
        position += 1

    def check(conn, cut):
        query_rows(conn, cut, "main")
        recovered(cut, "payloads", conn.execute("SELECT * FROM payloads ORDER BY id").fetchall())

    write(old, 3, "first")
    ha_position(selector, port, position)
    note("cut", name="partition")
    held = [stack.enter_context(HISTORY.connect(old.info.dsn, autocommit=True)) for _ in range(6)]
    # Isolate a running leader from its running voter. The other two members
    # elect member 2 directly while the first leader still accepts sockets.
    link.cut()
    fenced(old.info.dsn, held[:2])
    stop(standby)
    second, new = lead(stack, root, 2, 2, 3, address, port)
    check(new, "partition")
    write(new, 4, "majority")
    fenced(old.info.dsn, held[2:4])
    link.heal()
    fenced(old.info.dsn, held[4:])
    compare("processes on both sides", (original.poll(), witness.poll()), (None, None))
    payload = "x" * (2 * 1024 * 1024)
    for key in (1, 2):
        write(new, key, payload, "payloads")
    note("cut", name="promotion")
    # The old leader rejoins as a voter several megabytes behind. Stop
    # member 3 so that only the caught-up member 1 can complete the majority.
    stop(original)
    stop(second)
    stop(witness)
    rejoined, address = voter(1, [], recover=True)
    third, conn = lead(stack, root, 2, 3, 1, address, port)
    check(conn, "promotion")
    write(conn, 7, "rejoined")
    note("cut", name="rejoin")
    held = [stack.enter_context(HISTORY.connect(conn.info.dsn, autocommit=True)) for _ in range(2)]
    stop(rejoined)
    fenced(conn.info.dsn, held)
    rejoined, _ = voter(1, [], recover=True, port=address)
    with HISTORY.connect(conn.info.dsn, autocommit=True) as fresh:
        check(fresh, "rejoin")
        write(fresh, 8, "recovered")
    note("cut", name="external")
    token = ha_position(selector, port, position)
    stop(third)
    stop(rejoined)
    # Member 1 alone must hold every acknowledged row before the disks go.
    witness, address = voter(3, [], recover=True)
    last, conn = lead(stack, root, 1, 4, 3, address, local["free_port"]())
    check(conn, "external")
    stop(last)
    stop(witness)
    for member in "123":
        shutil.rmtree(root / member)
    target = root / "restored"
    restored(target, port, DATABASE, position, token)
    with single["running"](target, port) as (_, conn):
        check(conn, "external")
        write(conn, 10, "after")
        note("cut", name="after restore")
        check(conn, "after restore")



def reuse(name):
    """Run one existing profile schedule with its own assertions and history."""
    module, function = name.split(".")

    def run(root, stack, port):
        if module == "ha":
            check = {"slow": partial(ha["run"], slow=True)}.get(function) or ha[function]
            check(root, port, stack)
        else:
            single[function](root, port)
    return run


def cli(*args):
    with HISTORY.call("cli", args=list(args)) as event:
        run = subprocess.run([BINARY, *args, "--json"], capture_output=True, text=True, timeout=15)
        event.update(status=run.returncode, reply=brief(run.stdout))
        compare(("cli", args, run.stderr), run.returncode, 0)
    return json.loads(run.stdout)


def api(path):
    with HISTORY.call("http", path=path) as event, socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(10)
        sock.connect(os.environ["ZEROLITH_ADMIN_SOCKET"])
        conn = http.client.HTTPConnection("localhost")
        conn.sock = sock
        conn.request("GET", path)
        reply = conn.getresponse()
        body = reply.read()
        event.update(status=reply.status, reply=brief(body))
        compare(("GET", path), reply.status, 200)
    return json.loads(body)


def operator_socket(root):
    (root / "state").mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "admin.sock"), ZEROLITH_STATE_DIR=str(root / "state"))


@contextmanager
def on(conn, name):
    dsn = local["client"]["local_dsn"](HOST, conn.info.port, dbname=name)
    with HISTORY.connect(dsn, autocommit=True) as other:
        yield other


def compare_diff(conn, cut, trial):
    """Require the CLI and HTTP diff to agree and SQL to read both branches."""
    database = api("/v1/context")["database"]
    result = cli("branch", "diff", "main", "trial")
    compare("HTTP diff", api(f"/v1/databases/{database}/diff?left=0&right={trial}"), result)
    changes = json.dumps(result["changes"], ensure_ascii=False)
    compare("diff contents", [text in changes for text in ("from-main", "from-trial", "parent_only", "child_only")], [True] * 4)
    for name, columns in (("main", MAIN), ("trial", TRIAL)):
        with on(conn, name) as reader:
            query_rows(reader, cut, name, columns)
    return result


def managed(profile, root, stack, port):
    """Create, edit, diff and recover a branch through the release executable alone."""
    operator_socket(root)
    data = root / "data"
    hold, pending, resume = Event(), Event(), Event()

    def delay(request, reply):
        if hold.is_set() and not resume.is_set() and request.command == "PUT" and "/v2-" in request.path:
            pending.set()
            return resume.wait(15)
        return True

    @contextmanager
    def serving(remote, epoch=1):
        if profile == "ha_s3":
            with ExitStack() as members:
                if epoch == 1:
                    (root / "1").mkdir(mode=0o700)
                    ha["voter"](members, root, 2, [])
                _, address = ha["voter"](members, root, 3, [], recover=epoch > 1)
                yield lead(members, root, min(epoch, 2), epoch, 3, address, remote)
        elif profile == "single_s3":
            with single["running"](data, remote) as server:
                yield server
        else:
            data.mkdir(mode=0o700, exist_ok=True)
            with local["running"](BINARY, data, local["free_port"]()) as server:
                yield server

    def edit(conn):
        def run(name, sql):
            with on(conn, name) as writer:
                writer.execute(sql)
        with on(conn, "main") as writer:
            seed(writer)
        if port is not None:
            hold.set()
            with on(conn, "main") as writer:
                writer.execute("INSERT INTO items VALUES (3,'during')")
            committed("main", {3: "during"})
            require(pending.wait(5), "no WAL PUT in flight")
        trial = cli("branch", "create", "trial", "--from", "main")["id"]
        diverge(run)
        resume.set()
        note("cut", name="crash")
        return trial, compare_diff(conn, "crash", trial)

    with ExitStack() as relays:
        remote = relays.enter_context(s3["forwarding"](port, delay)) if port is not None else None
        with serving(remote) as (proc, conn):
            trial, before = edit(conn)
            database = api("/v1/context")["database"]
            proc.kill()
            proc.wait(timeout=5)
    with serving(port, 2) as (proc, conn):
        compare("diff after recovery", compare_diff(conn, "crash", trial), before)
        if port is None:
            local_position(data)
            return
        selector = root / f"store/zdb/database-v2/{database}/selected-v2"
        newest = max(before[side]["cut"] for side in ("left", "right"))
        single["wait_for"](lambda: (single["point"](selector)[0] or 0) >= newest, "branches never archived", timeout=15)
        position, token = single["point"](selector)
        HISTORY.position("external", position, database=database, token=token)
        proc.kill()
        proc.wait(timeout=5)
    for path in [data] if profile == "single_s3" else [root / n for n in "123"]:
        shutil.rmtree(path)
    target = root / "restored"
    restored(target, port, database, position, token, "crash")
    with single["running"](target, port) as (_, conn):
        compare("diff after restore", compare_diff(conn, "crash", trial), before)


def client_workflow(name, branch, root, stack, port):
    """Replay one client on PostgreSQL 18.7 and an empty main or fresh fork."""
    verifier = ROOT / CLIENTS[name]
    if not verifier.is_file():
        raise Gap(f"{CLIENTS[name]} is not in this revision")
    if branch:
        operator_socket(root)
    if name == "sqlx" and not (driver := ROOT / "verification/rust/target/debug/sqlx-pool").is_file():
        raise Gap("build the SQLx client first: nix develop .#rust-reference -c verification/rust/tools/verify sqlx")
    module = runpy.run_path(str(verifier)) if name != "psql" else {}
    dsn = local["client"]["local_dsn"]
    if name != "psql":
        reference = local["free_port"]()
        (root / "reference").mkdir()
        shutil.copy(root / "operator", root / "reference/operator")
        stack.enter_context(postgres_reference(root / "reference", reference))
    with local["running"](BINARY, root / "data", local["free_port"]()) as (_, conn):
        target, database = conn.info.port, "main"
        if branch:
            database = cli("branch", "create", "trial", "--from", "main")["name"]
        if name == "psql":
            local["client"]["check_client"](dsn(HOST, target, dbname=database))
            if branch:
                compare("parent", local["client"]["psql"](conn.info.dsn, "SELECT * FROM notes"), (1, b"", b"ERROR:  42P01\n"))
        elif name == "pgjdbc":
            module["compare"](dsn(HOST, reference), dsn(HOST, target, dbname=database))
        elif name == "sqlx":
            module["compare"](driver, reference, target, database)
        else:
            module["compare"](name, reference, target, database)


def script_workflow(name, root, binary):
    """Run a dedicated verifier on the same executable. Its absence is a gap."""
    script = ROOT / SCRIPTS[name]
    if not script.is_file():
        detail = f"{SCRIPTS[name]} is not in this revision"
        if name.startswith("tls/"):
            from harness.local import HOST, configure, free_port, running
            configure(root)
            with running(binary, root / "data", free_port()) as (_, conn), \
                    socket.create_connection((HOST, conn.info.port), timeout=5) as peer:
                peer.sendall(bytes.fromhex("0000000804d2162f"))
                detail += f" and the server answered SSLRequest with {peer.recv(1)!r}"
        raise Gap(detail)
    surface = EVIDENCE / "sql-surface.json"
    if name == "sql_surface":
        surface.unlink(missing_ok=True)
    run = subprocess.run([sys.executable, "-I", script, binary], stdout=subprocess.PIPE, text=True)
    print(run.stdout, end="", flush=True)
    require(run.returncode == 0 and run.stdout.strip(), "verifier", name, run.returncode)
    if name == "sql_surface":
        report = json.loads(surface.read_text())
        require(report["executable_sha256"] == sha256(Path(binary).read_bytes()).hexdigest(), "wrong surface candidate")
        different = {group: counts for group, counts in report["summary"].items() if set(counts) - {"matched"}}
        require(report["cases"] and not different, "SQL differences", different)


# name: (function, durable evidence its saved history must contain, claim)
PROFILES = {
    "local/lifecycle": (local_lifecycle, ("local", "recovered"),
                        "Bootstrap, psql and libpq load, second writer refusal, SIGKILL recovery, damaged store refusal."),
    "local/branches": (local_branches, ("local", "recovered"),
                       "Divergent rows and columns on parent and child through two SIGKILLs. The branch probe forks and edits the child."),
    "single_s3/preflight": (reuse("single.bootstrap"), ("local",),
                            "Missing bucket, offline endpoint, denied PUT, occupied prefix and lost replies leave no local state."),
    "single_s3/transfer": (reuse("single.transfer_progress"), ("selector",),
                           "PUT longer than 5 seconds, reply 7 seconds after the body and prompt SIGTERM during a stalled transfer."),
    "single_s3/fork_in_flight": (single_fork_in_flight, ("selector",),
                                 "The branch probe forks during a held WAL PUT and restores the child after disk loss."),
    "single_s3/recovery": (single_recovery, ("external", "restore", "recovered"),
                           "Commits during a held WAL PUT, disk loss, restore to the reported cut, both branches and a new commit."),
    "ha_s3/preflight": (reuse("ha.initialization"), ("selector",),
                        "No member file before the S3 check, cluster-v1 claim, full disk, lost claim reply and rebuilt members."),
    "ha_s3/transfer": (reuse("ha.slow"), ("external",),
                       "PUT longer than 5 seconds, reply 7 seconds after the body and prompt SIGTERM during an upload."),
    "ha_s3/fork_in_flight": (reuse("ha.live_fork"), ("replicated", "restore"),
                             "The branch probe forks on a majority during a held PUT and restores after losing all disks."),
    "ha_s3/failover": (reuse("ha.run"), ("external", "restore"),
                       "Quorum loss, promotion with concurrent logins, 4 MiB catch-up and restore without the unarchived suffix."),
    "ha_s3/partition": (ha_partition, ("external", "restore", "recovered"),
                        "Live leader cut off from its voter, majority progress, rejoin 4 MiB behind, quorum loss and full disk loss."),
    "ha_s3/committed_state": (reuse("ha.committed_state"), ("external", "restore"),
                              "Branch catalog, protection, request outcomes, heap and index reads after promotion and restore."),
}
MANAGED = {f"{profile}/management": (partial(managed, profile), ("local" if profile == "local" else "restore", "recovered"),
                                     "Fork, edit, CLI and HTTP diff and recovery through the release executable alone.")
           for profile in ("local", "single_s3", "ha_s3")}
OTHERS = {name: (partial(script_workflow, name), None, path) for name, path in SCRIPTS.items()} | {
    f"clients/{name}/{'branch' if branch else 'main'}": (partial(client_workflow, name, branch), None, path)
    for name, path in CLIENTS.items() for branch in (False, True)}
WORKFLOWS = PROFILES | MANAGED | OTHERS


def required_workflows(mode):
    return PROFILES | MANAGED if mode == "three-profiles" else WORKFLOWS


def history_name(name):
    return "phase1/" + name.replace("/", "-")


def job(name, binary, probe):
    for key in list(os.environ):
        if key.startswith(("PG", "ZEROLITH_")):
            del os.environ[key]
    function, needs, _ = WORKFLOWS[name]
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="zdb-phase1.") as tmp, ExitStack() as stack:
        root, port = Path(tmp), None
        try:
            if name in SCRIPTS:
                function(root, binary)
                return 0
            load(name, binary, probe)
            local["configure"](root)
            if name.startswith(("single_s3/", "ha_s3/")) and name != "single_s3/fork_in_flight":
                (root / "store/zdb").mkdir(parents=True)
                port, _ = stack.enter_context(s3["server"](root, writable=True))
            if needs is None:
                HISTORY.schedule = name
                function(root, stack, port)
                return 0
            with HISTORY.saved(history_name(name)):
                HISTORY.schedule = name
                function(root, stack, port)
        except Gap as gap:
            print(f"Gap: {gap}", flush=True)
            return GAP
    return 0


def execute(name, args, isolated):
    """Run one workflow, then audit and damage its history in the parent."""
    _, needs, claim = WORKFLOWS[name]
    base = EVIDENCE / history_name(name)
    history = base.with_suffix(".json")
    for path in (history, base.with_name(base.name + "-failure.json")):
        path.unlink(missing_ok=True)
    command = [sys.executable, "-I", str(Path(__file__).resolve()), "--job", name, *(["--isolate"] if isolated else []), args.zerolith, args.branchcheck]
    started = time.monotonic()
    log = base.with_suffix(".log")
    item = dict(status="failed", checks=claim, command=command, log=str(log))
    try:
        with log.open("wb") as out:
            code = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, timeout=900).returncode
        text = log.read_text(errors="replace")
        if code == GAP:
            item.update(status="gap", reason=text.rsplit("Gap: ", 1)[1].strip())
        elif code:
            item["reason"] = text[-2000:]
        elif needs is None:
            item["status"] = "passed"
        else:
            raw = history.read_bytes()
            saved = json.loads(raw)
            positions, recovered_views, controls = challenge(saved, name, needs)
            item.update(controls=controls, history=str(history),
                        history_sha256=sha256(raw).hexdigest(), positions=positions,
                        client_calls=sum("invoked" in e for e in saved["events"]), recovered_views=recovered_views,
                        status="passed")
    except Exception as error:
        item["reason"] = repr(error)[:2000]
    item["seconds"] = round(time.monotonic() - started, 1)
    print(f"{item['status']:7} {name} ({item['seconds']}s)", flush=True)
    return item


def tool(*command):
    try:
        run = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except OSError as error:
        return f"unavailable: {error}"
    return (run.stdout or run.stderr).strip().splitlines()[0] if run.returncode == 0 else f"unavailable: exit {run.returncode}"


def environment():
    clients = {name: version(name) for name in ("psycopg", "SQLAlchemy", "alembic", "Django")}
    modules = Path(os.environ.get("ZDB_ORM_MODULES", "/nonexistent"))
    for name in ("drizzle-orm", "@prisma/client"):
        package = modules / name / "package.json"
        clients[name] = json.loads(package.read_text())["version"] if package.is_file() else "unavailable"
    clients["activerecord"] = tool("ruby", "-e", 'require "active_record"; puts ActiveRecord.version')
    clients["pgjdbc"] = "42.7.8"
    lock = ROOT / "verification/rust/sqlx/Cargo.lock"
    clients["sqlx"] = "unavailable"
    if lock.is_file():
        with lock.open("rb") as file:
            packages = tomllib.load(file)["package"]
        clients["sqlx"], = [p["version"] for p in packages if p["name"] == "sqlx"]
    return dict(kernel=platform.release(), machine=platform.machine(), cpus=os.cpu_count(), python=platform.python_version(),
                blood=tool("blood", "--version"), postgresql=tool("postgres", "--version"), psql=tool("psql", "--version"),
                rclone=tool("rclone", "version"), clients=clients)


def main(args):
    git = partial(subprocess.check_output, text=True, cwd=ROOT)
    os.chdir(ROOT)
    (EVIDENCE / "phase1").mkdir(parents=True, exist_ok=True)
    REPORT.unlink(missing_ok=True)
    required = [*required_workflows(args.mode)]
    challenge_verdict(required, {})
    digests = {path: sha256(Path(path).read_bytes()).hexdigest() for path in (args.zerolith, args.branchcheck)}
    dirty = git(["git", "status", "--porcelain"]).splitlines()
    report = dict(
        flow="phase_one_acceptance", mode=args.mode, accepted=False, phase_one="pending",
        revision=git(["git", "rev-parse", "HEAD"]).strip(), dirty=dirty, executable_sha256=digests[args.zerolith],
        probe_sha256=digests[args.branchcheck], command=[sys.executable, *sys.argv], environment=environment(),
        limitations=[
            "All processes share one Linux host. S3 is a loopback rclone server and promotion is directed by the operator.",
            "The branch probe calls the engine management API in process while the server is stopped. It cannot diff an SQL store. Only */management covers the release CLI, HTTP API and branch diffs.",
            "local/branches and single_s3/recovery install the probe's fixed database ID before the server first opens the store.",
            "The caller must build both executables from the recorded revision. tools/verify acceptance does so.",
        ])
    # Without private networks a parallel job can take a port that another just chose.
    isolated = subprocess.run([sys.executable, "-I", __file__, "--isolate", "--self-test"], capture_output=True).returncode == 0
    workers = max(2, min(6, (os.cpu_count() or 2) // 2)) if isolated else 1
    report["environment"].update(private_networks=isolated, parallel_workflows=workers)
    with ThreadPoolExecutor(workers) as pool:
        workflows = dict(zip(required, pool.map(lambda name: execute(name, args, isolated), required)))
    unmet = verdict(required, workflows)
    changed = [path for path, digest in digests.items() if sha256(Path(path).read_bytes()).hexdigest() != digest]
    if changed:
        unmet["executables"] = f"changed during the run: {changed}"
    if args.mode == "full" and dirty:
        unmet["revision"] = "uncommitted changes"
    profiles = {}
    for profile in ("local", "single_s3", "ha_s3"):
        own = {name: item for name, item in workflows.items() if name.startswith(profile + "/")}
        profiles[profile] = dict(
            status="passed" if all(item["status"] == "passed" for item in own.values()) else "failed",
            positions=[p for item in own.values() for p in item.get("positions", [])],
            histories={name: item["history"] for name, item in own.items() if "history" in item})
    report.update(accepted=not unmet, unmet=unmet, profiles=profiles, workflows=workflows)
    if args.mode == "full" and not unmet:
        report["phase_one"] = "full matrix passed"
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    for name, item in workflows.items():
        if item["status"] != "passed":
            print(f"{item['status']}: {name}: {item['reason']}")
    passed = sum(item["status"] == "passed" for item in workflows.values())
    print(f"Phase 1 {args.mode}: {passed}/{len(workflows)} workflows passed, {len(unmet)} requirements unmet. Evidence: {REPORT}")
    return bool(unmet)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("three-profiles", "full"), default="full")
    parser.add_argument("--job", choices=WORKFLOWS, help=argparse.SUPPRESS)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("zerolith", nargs="?", type=lambda path: str(Path(path).resolve()))
    parser.add_argument("branchcheck", nargs="?", type=lambda path: str(Path(path).resolve()))
    parser.add_argument("--isolate", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.isolate:
        isolate()
    if options.self_test:
        self_test()
        raise SystemExit
    if not options.branchcheck:
        parser.error("pass the release zerolith and branchcheck executables")
    raise SystemExit(job(options.job, options.zerolith, options.branchcheck) if options.job else main(options))
