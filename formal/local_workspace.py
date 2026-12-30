"""Exercise the local operator API, CLI and psql against one release process."""
from contextlib import ExitStack, closing
import http.client
import json
import select
import os
from pathlib import Path
import runpy
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote

import psycopg

from harness.sql import local_dsn, psql

HERE = Path(__file__).resolve().parent
local = runpy.run_path(str(HERE / "local_process.py"))
client = local["client"]
diffs = runpy.run_path(str(HERE / "postgres/logical_diff.py"))


def check(actual, expected):
    if actual != expected:
        raise AssertionError((actual, expected))


def check_sequence(observed, expected):
    """Check the real sequence first, then lose or transpose one response."""
    check(observed, expected)
    for damaged in (observed[:1] + observed[2:], [observed[1], observed[0], *observed[2:]]):
        try:
            check(damaged, expected)
        except AssertionError:
            continue
        raise AssertionError("missing or transposed response accepted")


def api(method, path, status, body=None, token=None):
    with closing(http.client.HTTPConnection("localhost", timeout=5)) as conn:
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.settimeout(5)
        conn.sock.connect(os.environ["ZEROLITH_ADMIN_SOCKET"])
        payload = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        conn.request(method, path, payload, headers)
        # Keep the socket open locally. HTTPConnection.getresponse can detach
        # it on Connection: close, hiding trailing bytes and missing EOF.
        with conn.sock.makefile("rb") as stream:
            check(stream.readline().split()[:2], [b"HTTP/1.1", str(status).encode()])
            headers = http.client.parse_headers(stream)
            check(headers.get_all("Content-Type"), ["application/json"])
            check(headers.get_all("Connection"), ["close"])
            raw = stream.read()
            check(headers.get_all("Content-Length"), [str(len(raw))])
        return json.loads(raw)


def cli(*args, error=None, token=None, executable=None):
    env = os.environ if token is None else os.environ | {"ZEROLITH_TOKEN": token}
    result = subprocess.run([executable or sys.argv[1], *args, "--json"], env=env, capture_output=True, timeout=10)
    if (result.returncode == 0) != (error is None) or result.returncode < 0:
        raise AssertionError((args, result))
    body = json.loads(result.stdout)
    if error:
        check(body["code"], error)
    return body


def long_request_ids(prefix):
    # The second ID fits under 16 KiB until it is encoded as a path segment.
    for name, key in [("long-id", "a" * 17000), ("escaped-id", "猫/?%+#" * 900)]:
        args = ("branch", "create", name, "--from", "id:0", "--request-id", key)
        receipt = cli(*args)
        check(receipt["request_id"], key)
        check(cli(*args), receipt)
        check(cli("request", "show", key), receipt)
        check(api("GET", prefix + "/requests/" + quote(key, safe=""), 200), receipt)


def early_errors(executable, root):
    env = dict(os.environ, ZEROLITH_STATE_DIR=str(root / "state"))
    env.pop("ZEROLITH_ADMIN_SOCKET", None)
    drop = ["branch", "drop", "trial"]
    create = ["branch", "create", "trial", "--from", "main", "--ttl", "0"]

    def run(args, status, expected):
        result = subprocess.run([executable, *args], env=env, capture_output=True, timeout=10)
        check(result.returncode, status)
        if not result.stdout.strip():
            raise AssertionError(("missing JSON result", args, result.stderr))
        check(json.loads(result.stdout), expected)
        return result.stderr

    invalid = dict(code="invalid", retry="fix_request")
    named = [*drop, "--request-id", "existing", "--json"]
    diagnostic = run(named, 2, dict(invalid, request_id="existing"))
    check(b"ZEROLITH_ADMIN_SOCKET" in diagnostic, True)
    env["ZEROLITH_ADMIN_SOCKET"] = str(root / "absent.sock")
    run(named, 1, dict(code="unavailable", request_id="existing", retry="same_request_id"))
    run([*create, "--request-id", "job", "--json"], 2, dict(invalid, request_id="job"))
    run([*named, "--unknown"], 2, dict(invalid, request_id="existing"))
    for args in [
        [*create[:-1], "--request-id=job", "--json"],
        [*create[:-1], "--request-id", "job", "--json"],
        ["request", "show", "job", "--unknown", "--json"],
        ["request", "show", "job", "--json", "--from", "main"],
        ["request", "show", "job", "--json", "--from", "-"],
        ["--from", "main", "request", "show", "job", "--json"],
        ["--json", "request", "show", "job", "--unknown"],
    ]:
        run(args, 2, dict(invalid, request_id="job"))
    run(["request", "show", "-", "--json", "--from", "main"], 2, dict(invalid, request_id="-"))
    for key in ["-job", "--json", '猫"=1']:
        run([*create, f"--request-id={key}", "--json"], 2, dict(invalid, request_id=key))
    # An option missing its value must not swallow the end of options or
    # hide a second request ID from the early diagnostic.
    missing_source = ["branch", "create", "trial", "--json", "--from"]
    run(["--request-id=job", *missing_source, "--", "--request-id=fake"], 2, dict(invalid, request_id="job"))
    for args in [
        [*create, "--json"],
        [*drop, "--request-id", "--json"],
        [*drop, "--json", "--request-id"],
        [*drop, "--request-id", "-job", "--json"],
        [*drop, "--request-id=", "--json"],
        [*named, "--request-id=existing"],
        [*named, "--request-id", "other"],
        [*named, "--request-id"],
        ["request", "show", "job", "--request-id=other", "--json"],
        ["--request-id=other", "request", "show", "job", "--json"],
        ["request", "show", "job", "--unknown", "--request-id=other", "--json"],
        ["request", "show", "job", "--json", "--", "other"],
        ["request", "show", "job", "other", "--json"],
        ["request", "show", "job", "-", "--json"],
        ["request", "show", "--unknown", "--json"],
        ["request", "show", "--from", "main", "--json"],
        [*create, "--json", "--", "--request-id=fake"],
        [*missing_source, "--", "--request-id=fake"],
        ["--request-id=job", *missing_source, "--request-id=other"],
    ]:
        run(args, 2, invalid)


def dsn(port, name):
    return local_dsn(local["HOST"], port, dbname=name)


def sql(port, name, statement, expected):
    check(psql(dsn(port, name), statement), (0, expected.encode(), b""))


def missing(port, name):
    conn = psycopg.pq.PGconn.connect(dsn(port, name).encode())
    try:
        check(conn.status, psycopg.pq.ConnStatus.BAD)
        check(name.encode() in conn.error_message, True)
    finally:
        conn.finish()


def revoked(result):
    check(result.status, psycopg.pq.ExecStatus.FATAL_ERROR)
    check(result.error_field(psycopg.pq.DiagnosticField.SQLSTATE), b"57P01")
    check(result.error_field(psycopg.pq.DiagnosticField.SEVERITY), b"FATAL")


def catalog():
    return {row["name"]: row for row in cli("branch", "list")["branches"]}


def compare(name, base, left, right, case):
    reply = cli("branch", "diff", "main", name)
    check(reply["base"], {"branch_id": 0, "cut": base})
    for side, item in [("left", left), ("right", right)]:
        check(reply[side], {"branch_id": item["id"], "cut": item["head"]})
    diffs["verify"](case, reply["changes"])


def read_only(conn, rows):
    query = local["query"]
    query(conn, client["SELECT"], [rows])
    query(conn, "BEGIN; DELETE FROM items", [{"tag": "BEGIN"}, {"error": "25006"}], "INERROR")
    query(conn, client["SELECT"], [{"error": "25P02"}], "INERROR")
    query(conn, "ROLLBACK", [{"tag": "ROLLBACK"}])
    query(conn, "SELECT * FROM items FOR UPDATE", [{"error": "25006"}])
    query(conn, client["SELECT"], [rows])


def revoked_view(conn):
    conn.pgconn.send_query(client["SELECT"].encode())
    revoked(local["next_result"](conn, time.monotonic() + 4, "retired view"))


def historical(executable, root):
    local["configure"](root)
    data, state = root / "db", root / "state"
    for directory in (data, state):
        directory.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))
    port = local["free_port"]()

    def connect(name):
        return closing(psycopg.connect(dsn(port, name), autocommit=True))

    def view(kind, name, identity, cut, *args):
        result = cli(kind, "view", name, *args)
        tag = "history" if kind == "branch" else "snapshot"
        target = {kind + "_id": identity, "dbname": f"{tag}:{identity}:{cut}"}
        check(result, dict(target=target, read_only=True, cut=cut))
        return result

    with local["running"](executable, data, port) as (proc, admin):
        ctx = api("GET", "/v1/context", 200)
        path = f"/v1/databases/{ctx['database']}/view"
        # Initial main has cut zero at the epoch. The time is in the window,
        # but a direct version lookup of that same predecessor is expired.
        instant = int(time.time()) - 1
        empty = view("branch", "main", 0, 0, "--at", f"at:{instant}")
        check(api("GET", f"{path}?at={instant}&branch_id=0", 200), empty)
        for query in ("", "?", "?branch_id=0", "?at=1", "?branch_id=0&version=1&at=1",
                      "?snapshot_id=1&version=2", "?snapshot_id=1&snapshot_id=1",
                      "?branch_id=0&branch_id=0", "?version=+1&branch_id=0",
                      "?branch_id=0&version=18446744073709551616", "?branch_id=0&v=1"):
            check(api("GET", path + query, 400)["code"], "invalid")
        for query in ("version=0", "at=0", "version=999999", "at=9999999999"):
            check(api("GET", path + "?branch_id=0&" + query, 410)["code"], "unavailable_version")
        sql(port, "main", client["SEED"], "CREATE TABLE\nCREATE INDEX\nINSERT 0 2\n")
        with connect(empty["target"]["dbname"]) as reader:
            local["query"](reader, client["SELECT"], [{"error": "42P01", "statement_position": "15"}])

        branch = cli("branch", "create", "past", "--from", "main")["id"]
        pin = cli("snapshot", "create", "past", "--from", "past")["id"]
        old = view("branch", "past", branch, branch, "--at", str(pin))
        check(view("branch", f"id:{branch}", branch, branch, "--at", f"at:{int(time.time())}"), old)
        check(api("GET", f"{path}?version={branch}&branch_id={branch}", 200), old)
        saved = view("snapshot", "past", pin, branch)
        check(api("GET", f"{path}?snapshot_id={pin}", 200), saved)
        history, snapshot = (item["target"]["dbname"] for item in (old, saved))
        for name in (history, snapshot, "history:bad", "snapshot:bad"):
            cli("branch", "create", name, "--from", "main")
            sql(port, "name:" + name, "UPDATE items SET label='alias' WHERE id=1", "UPDATE 1\n")
            sql(port, "name:" + name, client["SELECT"], "1|alias\n2|keep\n")
        for name in ("history:bad", "snapshot:bad", f"history:{branch}:{pin}", f"snapshot:{pin}:0"):
            missing(port, name)
        with connect(history) as reader, connect(snapshot) as pinned, connect(history) as failed:
            sql(port, "past", "ALTER TABLE items ADD v text; DELETE FROM items", "ALTER TABLE\nDELETE 2\n")
            for conn in (reader, pinned):
                read_only(conn, client["BASE"])
            for name in (history, snapshot):
                sql(port, name, client["SELECT"], "1|base\n2|keep\n")
            local["query"](failed, "SET application_name='history'", [{"tag": "SET"}])
            check(failed.info.parameter_status("application_name"), "history")
            local["query"](failed, "BEGIN; DELETE FROM items", [{"tag": "BEGIN"}, {"error": "25006"}], "INERROR")
            cli("branch", "drop", "past")
            replacement = cli("branch", "create", "past", "--from", "main")["id"]
            revoked_view(reader)
            revoked_view(failed)
            missing(port, history)
            api("GET", f"{path}?branch_id={branch}&version={branch}", 404)
            read_only(pinned, client["BASE"])
            check(view("snapshot", "past", pin, branch), saved)
        live = view("branch", "past", replacement, replacement, "--at", str(replacement))["target"]["dbname"]
        local["stop"](proc, admin, signal.SIGKILL)

    with local["running"](executable, data, port) as (proc, admin):
        missing(port, history)
        sql(port, snapshot, client["SELECT"], "1|base\n2|keep\n")
        with connect(snapshot) as pinned, connect(live) as reader:
            local["query"](pinned, "BEGIN", [{"tag": "BEGIN"}], "INTRANS")
            cli("snapshot", "drop", "past")
            new_pin = cli("snapshot", "create", "past", "--from", "main")["id"]
            revoked_view(pinned)
            missing(port, snapshot)
            api("GET", f"{path}?snapshot_id={pin}", 404)
            current = view("snapshot", "past", new_pin, catalog()["main"]["head"])
            read_only(reader, client["BASE"])
            deadline = cli("branch", "ttl", "past", "--seconds", "2")["expires_at"]
            time.sleep(max(0, deadline - time.time() + .05))
            revoked_view(reader)
            missing(port, live)
            api("GET", f"{path}?branch_id={replacement}&version={replacement}", 404)
            sql(port, current["target"]["dbname"], client["SELECT"], "1|base\n2|keep\n")
        local["stop"](proc, admin, signal.SIGTERM)


def displaced_endpoint(executable, root, replacement):
    local["configure"](root)
    data = root / "db"
    data.mkdir(mode=0o700)
    endpoint = root / "operator.sock"
    os.environ["ZEROLITH_ADMIN_SOCKET"] = str(endpoint)
    with local["running"](executable, data, local["free_port"]()) as (proc, conn):
        check(api("GET", "/v1/context", 200)["principal"], "postgres")
        endpoint.rename(root / "moved.sock")
        with socket.socket(socket.AF_UNIX) as other:
            if replacement == "file":
                endpoint.write_bytes(b"preserve me")
            else:
                other.bind(str(endpoint))
                other.listen()
            before = endpoint.stat()
            local["stop"](proc, conn, signal.SIGTERM)
            check(endpoint.exists(), True)
            check(os.path.samestat(before, endpoint.stat()), True)
            if replacement == "file":
                check(endpoint.read_bytes(), b"preserve me")
            else:
                with socket.socket(socket.AF_UNIX) as client_socket:
                    client_socket.settimeout(2)
                    client_socket.connect(str(endpoint))
                    with closing(other.accept()[0]) as peer:
                        peer.sendall(b"ok")
                        check(client_socket.recv(2), b"ok")


def operator_capacity(proc, admin, ctx):
    with ExitStack() as stack:
        peers = [stack.enter_context(socket.socket(socket.AF_UNIX)) for _ in range(33)]
        for peer in peers:
            peer.settimeout(5)
            peer.connect(os.environ["ZEROLITH_ADMIN_SOCKET"])
        queued = peers[-1]
        queued.sendall(b"GET /v1/context HTTP/1.1\r\nHost: localhost\r\n\r\n")
        local["query"](admin, "BEGIN", [{"tag": "BEGIN"}], "INTRANS")

        # A spinning loop stays runnable even when descheduled. Sample across
        # several 25 ms poll intervals, allowing for periodic housekeeping.
        stat = Path(f"/proc/{proc.pid}/stat")
        sleeping = 0
        for _ in range(10):
            check(select.select([queued], [], [], 0.01)[0], [])
            sleeping += stat.read_text().split()[2] == "S"
        local["query"](admin, "ROLLBACK", [{"tag": "ROLLBACK"}])
        check(select.select([queued], [], [], 0)[0], [])
        if sleeping < 5:
            raise AssertionError(("operator listener busy while full", sleeping))

        peers[0].close()
        with http.client.HTTPResponse(queued) as response:
            response.begin()
            check(response.status, 200)
            check(json.load(response), ctx)


def reserved_startups(proc, port):
    with local["free_descriptors"](proc, 1):
        for name in (b"main", b"branch:0", b"trial", b"name:trial"):
            with socket.create_connection((local["HOST"], port), timeout=5) as peer:
                packet = struct.pack("!I", 196608) + b"user\0postgres\0database\0" + name + b"\0\0"
                peer.sendall(b"\0")
                check(select.select([peer], [], [], 0.05)[0], [])
                peer.sendall(struct.pack("!I", len(packet) + 4)[1:] + packet)
                with peer.makefile("rb") as reader:
                    check(local["frames"]["receive"](reader), (b"E", [b"C53300"]))
                    check(reader.read(1), b"")


def list_pages(executable, root):
    local["configure"](root)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"),
                      ZEROLITH_STATE_DIR=str(root / "state"))
    (root / "state").mkdir(mode=0o700)
    with local["running"](executable, root / "db", local["free_port"]()) as (proc, admin):
        base = "/v1/databases/" + api("GET", "/v1/context", 200)["database"]
        check(api("GET", base + "/snapshots", 200), {"snapshots": []})
        names = ["\x01" * 254 + str(i) for i in range(3)]
        for kind, key, other in [("branch", "branches", "snapshots"), ("snapshot", "snapshots", "branches")]:
            path = base + "/" + key
            ids = [cli(kind, "create", name, "--from", "main")["id"] for name in names]
            full = api("GET", path, 200)
            check([r["id"] for r in full[key]], ([0] if kind == "branch" else []) + ids)
            check(cli(kind, "list"), full)
            for invalid in ("?", "?limit=0", "?limit=+1", "?limit=1&limit=2", "?cursor=x", "?branch_id=0"):
                check(api("GET", path + invalid, 400)["code"], "invalid")
            first = api("GET", path + "?limit=1", 200)
            token = first["cursor"]
            check(api("GET", path + "?limit=2&cursor=" + token, 400)["code"], "invalid")
            check(api("GET", base + "/" + other + "?limit=1&cursor=" + token, 400)["code"], "invalid")
            rows = first[key]
            for _ in full[key][1:]:
                next_path = path + "?limit=1&cursor=" + token
                page = api("GET", next_path, 200)
                check(api("GET", next_path, 200), page)
                rows.extend(page[key])
                token = page.get("cursor")
            check(token, None)
            check_sequence(rows, full[key])
            cli(kind, "drop", names[-1])
            cli(kind, "create", names[-1], "--from", "main")
            check(api("GET", next_path, 410)["code"], "unavailable_version")
        local["stop"](proc, admin, signal.SIGTERM)


def replay(executable, root):
    local["configure"](root)
    data, state = root / "db", root / "state"
    state.mkdir(mode=0o700)
    data.mkdir(mode=0o700)
    endpoint = root / "operator.sock"
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(endpoint), ZEROLITH_STATE_DIR=str(state))
    port = local["free_port"]()
    seed, _, edits = diffs["CASES"]["demo"]
    divergent = diffs["CASES"]["divergent"]
    check((divergent[0], divergent[2]), (seed, edits))
    table = "SELECT * FROM items ORDER BY id"
    main, trial = "1|base\n2|keep\n", "2|child|\n"
    with local["running"](executable, data, port) as (proc, admin):
        identity = (data / "identity.v2").read_bytes()
        check((identity[:5], len(identity)), (b"ZID2\x00", 25))
        database = identity[5:21].hex()
        ctx = api("GET", "/v1/context", 200)
        check(ctx, dict(database=database, principal="postgres"))
        check(endpoint.stat().st_mode & 0o777, 0o600)
        operator_capacity(proc, admin, ctx)
        prefix = f"/v1/databases/{database}"
        other = f"{int(database, 16) ^ 1:032x}"
        api("GET", f"/v1/databases/{other}/branches", 404)
        api("GET", f"/v1/tenants/{other}/databases/{database}/branches", 404)
        missing(port, "trial")
        sql(port, "main", seed, "CREATE TABLE\nCREATE INDEX\nINSERT 0 2\n")
        base = catalog()["main"]
        created = cli("branch", "create", "trial", "--from", "main", "--ttl", "3600")
        reserved_startups(proc, port)
        key, original = created["request_id"], created["id"]
        check(created["target"], {"branch_id": original, "dbname": f"branch:{original}"})
        check(created["source_cut"], base["head"])
        check(created["source_id"], base["id"])
        check(created["expires_at"] > time.time(), True)
        check(api("GET", prefix + "/requests/" + key, 200), created)
        check(cli("request", "show", key), created)
        check(cli("branch", "ttl", "trial", "--clear")["expires_at"], None)
        sql(port, "trial", edits[0], "ALTER TABLE\nDELETE 1\nUPDATE 1\n")
        sql(port, "main", table, main)
        sql(port, created["target"]["dbname"], table, trial)
        # The typed target remains unambiguous even when a name looks like an ID.
        alias = created["target"]["dbname"]
        cli("branch", "create", alias, "--from", "main")
        sql(port, alias, table, trial)
        sql(port, "name:" + alias, table, main)
        cli("branch", "drop", "name:" + alias)
        heads = catalog()
        check(heads["main"], base)
        compare("trial", base["head"], base, heads["trial"], "demo")
        occupied = dict(name="trial", source_branch_id=0, request_id="occupied")
        rejected = api("POST", prefix + "/branches", 409, occupied)
        check(rejected["code"], "conflict")
        local["stop"](proc, admin, signal.SIGKILL)

    with local["running"](executable, data, port) as (proc, admin):
        check(api("GET", "/v1/context", 200), ctx)
        check(catalog(), heads)
        check(cli("branch", "create", "trial", "--from", "main", "--ttl", "3600",
                  "--request-id", key), created)
        sql(port, "trial", table, trial)
        sql(port, "main", table, main)
        compare("trial", base["head"], base, heads["trial"], "demo")
        for statement, tag in zip(divergent[1], ["UPDATE 1\n", "ALTER TABLE\n"], strict=True):
            sql(port, "main", statement, tag)
        pin = cli("snapshot", "create", "save", "--from", "trial")
        check(pin["source_cut"], heads["trial"]["head"])
        check(pin["source_id"], original)
        check(cli("snapshot", "list")["snapshots"],
              [dict(id=pin["id"], name="save", scope=0, source_cut=pin["source_cut"])])
        leaf = cli("branch", "create", "leaf", "--from", "trial")
        compare("leaf", base["head"], catalog()["main"], leaf, "divergent")
        bound = psycopg.pq.PGconn.connect(dsn(port, "trial").encode())
        try:
            check(bound.status, psycopg.pq.ConnStatus.OK)
            old = cli("branch", "drop", "trial")
            check(old["id"], original)
            check(api("POST", prefix + "/branches", 409, occupied), rejected)
            missing(port, "trial")
            new = cli("branch", "create", "trial", "--from", "main")
            check(new["id"] > old["version"], True)
            check(cli("branch", "drop", "trial", "--request-id", old["request_id"]), old)
            check(catalog()["trial"]["id"], new["id"])
            missing(port, created["target"]["dbname"])
            # The old connection must not execute against either identity.
            # PQexec drains to disconnect and can replace the server error
            # with a client-side EOF. Inspect the first PGresult directly.
            bound.send_query(b"DELETE FROM items")
            result = bound.get_result()
            revoked(result)
        finally:
            bound.finish()
        restored = cli("branch", "create", "restored", "--snapshot", str(pin["id"]))
        check(restored["source_cut"], pin["source_cut"])
        check(restored["source_id"], pin["id"])
        check(cli("snapshot", "drop", "save")["id"], pin["id"])
        check(cli("snapshot", "list"), {"snapshots": []})
        sql(port, "restored", table, trial)
        sql(port, "restored", "SELECT * FROM items WHERE label='child'", trial)
        sql(port, "restored", "UPDATE items SET label='only here' WHERE id=2", "UPDATE 1\n")
        sql(port, "restored", table, "2|only here|\n")
        cli("branch", "drop", "restored")
        cli("branch", "drop", "main", error="conflict")
        cli("branch", "ttl", "main", "--seconds", "1", error="conflict")
        # Align to the first second beyond the actual published deadline.
        ttl = cli("branch", "ttl", "trial", "--seconds", "2")
        deadline = ttl["expires_at"]
        with (closing(psycopg.connect(dsn(port, "trial"), autocommit=True)) as active,
              closing(psycopg.connect(dsn(port, "trial"), autocommit=True)) as waiting):
            local["query"](active, "BEGIN; DELETE FROM items", [{"tag": "BEGIN"}, {"tag": "DELETE 2"}], "INTRANS")
            waiting.pgconn.send_query(b"SELECT * FROM items WHERE id=2; DELETE FROM items; SELECT * FROM items")
            first = local["next_result"](waiting, time.monotonic() + 4, "missing prefix")
            check((first.command_status, first.ntuples, first.get_value(0, 1)), (b"SELECT 1", 1, b"keep"))
            check(select.select([waiting.pgconn.socket], [], [], .05)[0], [])
            delay = deadline - time.time()
            if not 0 < delay <= 3:
                raise AssertionError(("invalid deadline", delay))
            time.sleep(delay + .05)
            active.pgconn.send_query(b"COMMIT")
            revoked(local["next_result"](active, time.monotonic() + 4, "expiry at commit"))
            revoked(local["next_result"](waiting, time.monotonic() + 4, "expiry while waiting"))
        missing(port, "trial")
        check(set(catalog()), {"main", "leaf"})
        # No fork, restore or explicit drop should be necessary to retire a
        # branch. The next independent edit must follow exactly one retirement.
        time.sleep(1.05)
        sentinel = cli("snapshot", "create", "after_expiry", "--from", "main")
        check(sentinel["version"], ttl["version"] + 2)
        local["stop"](proc, admin, signal.SIGKILL)

    with local["running"](executable, data, port) as (proc, admin):
        check(set(catalog()), {"main", "leaf"})
        check(cli("request", "show", key), created)
        check(api("POST", prefix + "/branches", 409, occupied), rejected)
        retired = cli("branch", "ttl", "id:" + str(new["id"]), "--clear", error="not_found")
        check(retired["version"], sentinel["version"] + 1)
        missing(port, "restored")
        sql(port, "main", table, "1|parent|\n2|keep|\n")
        sql(port, "leaf", table, trial)
        sql(port, "leaf", "SELECT * FROM items WHERE label='child'", trial)
        sql(port, "main", "SELECT * FROM items WHERE label='parent'", "1|parent|\n")
        for name in ("main", "leaf"):
            sql(port, name, "BEGIN; DROP INDEX items_label; ROLLBACK", "BEGIN\nDROP INDEX\nROLLBACK\n")
        compare("leaf", base["head"], catalog()["main"], leaf, "divergent")
        long_request_ids(prefix)
        local["stop"](proc, admin, signal.SIGTERM)
        check(endpoint.exists(), False)


def database_replay(executable, root):
    # Two independent stores share one CLI journal. Equal local IDs and request
    # IDs must still allow different payloads and return the original decisions.
    local["configure"](root)
    state = root / "state"
    state.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))
    stores = []
    for name in ("red", "blue"):
        data = root / name
        data.mkdir(mode=0o700)
        with local["running"](executable, data, local["free_port"]()):
            db = api("GET", "/v1/context", 200)["database"]
            args = ("branch", "create", name, "--from", "id:0", "--request-id", "shared")
            receipt = cli(*args)
            check((receipt["name"], receipt["id"]), (name, 1))
            stores.append((db, data, args, receipt))
    check(stores[0][0] != stores[1][0], True)
    check(len(list(state.iterdir())), 2)
    retries = []
    for i, (db, data, args, receipt) in enumerate(stores):
        other, _, changed, _ = stores[1 - i]
        with local["running"](executable, data, local["free_port"]()):
            retries.append(cli(*args))
            check(retries[-1], receipt)
            check(cli("request", "show", "shared"), receipt)
            cli(*changed, error="conflict")
            for prefix in (f"/v1/databases/{other}", f"/v1/tenants/{other}/databases/{db}"):
                api("GET", prefix + "/requests/shared", 404)
                api("GET", prefix + "/history", 404)
            for path in (f"/v1/databases/{db}/wrong", f"/v1/databases/{other}/branches",
                         f"/v1/tenants/{other}/databases/{db}/branches"):
                check(api("POST", path, 404, dict(request_id="wrong", name="unexpected", source_branch_id=0)),
                      dict(code="not_found", request_id="wrong", retry="fix_request"))
            api("GET", f"/v1/databases/{db}/requests/wrong", 404)
            # Even current bytes under an old storage key block the whole set.
            old = state / ("0" * 64)
            old.write_bytes(next(state.iterdir()).read_bytes())
            before = {p.name: p.read_bytes() for p in state.iterdir()}
            cli(*args, error="conflict")
            cli(*changed[:-1], "new", error="conflict")
            check({p.name: p.read_bytes() for p in state.iterdir()}, before)
            old.unlink()
            check(cli(*args), receipt)
            check(set(catalog()), {"main", receipt["name"]})
            api("GET", f"/v1/databases/{db}/requests/new", 404)
            history = cli("history")
            check(api("GET", f"/v1/databases/{db}/history", 200), history)
            check([(row["database"], row["branch_id"], row["operation"], row["request_id"])
                   for row in history["activity"]], [(db, 1, "fork", "shared")])
    check_sequence(retries, [store[3] for store in stores])


def activity_settings(conn):
    query = local["query"]
    query(conn, "SET application_name='prior'", [{"tag": "SET"}])
    for label in ("discard", "failed", "saved"):
        query(conn, f"BEGIN; SET application_name='{label}'; UPDATE audit_t SET v='updated'",
              [{"tag": "BEGIN"}, {"tag": "SET"}, {"tag": "UPDATE 1"}], "INTRANS")
        check(conn.info.parameter_status("application_name"), label)
        if label == "failed":
            query(conn, "INSERT INTO audit_t VALUES (1,'duplicate')",
                  [dict(error="23505", schema_name="public", table_name="audit_t",
                        constraint_name="audit_t_pkey")], "INERROR")
            check(conn.info.parameter_status("application_name"), "prior")
        command = "COMMIT" if label == "saved" else "ROLLBACK"
        query(conn, command, [{"tag": command}])
        check(conn.info.parameter_status("application_name"), "saved" if label == "saved" else "prior")


def immutable_parent(executable, root):
    local["configure"](root)
    data, state, fresh = root / "db", root / "state", root / "fresh"
    for directory in (data, state, fresh):
        directory.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))
    port = local["free_port"]()

    def create(parent, source):
        return ("branch", "create", "staging", "--parent-id", str(parent),
                "--from", f"id:{source}", "--request-id", "r")

    with local["running"](executable, data, port):
        base = "/v1/databases/" + api("GET", "/v1/context", 200)["database"]
        for name in ("A", "source"):
            api("POST", base + "/branches", 201, dict(request_id=name, name=name, source_branch_id=0))
        named = ("branch", "create", "A/staging", "--from", "id:1", "--request-id", "r")
        check(cli(*named, error="conflict")["retry"], "lookup_request")
        check(list(state.iterdir()), [])
        api("GET", base + "/requests/r", 404)
        for line in ("branch create A/staging --from id:2", "branch create staging --from source",
                     "branch create staging --from-template id:0 --at 0", "branch list",
                     "snapshot create pin --from id:2", "branch create staging --from id:2 --parent-id 2"):
            cli(*line.split(), "--parent-id", "1", error="invalid")
        for value in ("-1", "A", "18446744073709551616"):
            cli("branch", "create", "staging", "--from", "id:2", "--parent-id", value, error="invalid")
        check(list(state.iterdir()), [])
        first = cli(*create(1, 2))
        check((first["parent_id"], first["name"], first["request_id"]), (1, "staging", "r"))
        check(first["source_id"], 2)
        check(len(list(state.iterdir())), 1)
        check(api("POST", base + "/branches", 201,
                  dict(request_id="r", name="staging", parent_id=1, source_branch_id=2)), first)
        pin = cli("snapshot", "create", "pin", "--from", "id:2")
        restore = ("branch", "create", "saved", "--parent-id", "1", "--snapshot", str(pin["id"]),
                   "--request-id", "s")
        saved = cli(*restore)
        check(saved["parent_id"], 1)
        check(saved["source_id"], pin["id"])
        check(api("POST", base + "/branches", 201,
                  dict(request_id="s", name="saved", parent_id=1, snapshot_id=pin["id"])), saved)
        for name in ("A", "source"):
            cli("branch", "drop", name)
            cli("branch", "create", name, "--from", "id:0")

    with local["running"](executable, data, port):
        entries = catalog()
        parent, source = entries["A"]["id"], entries["source"]["id"]
        check(parent != 1 and source != 2, True)
        for journal in (state, fresh):
            os.environ.update(ZEROLITH_STATE_DIR=str(journal))
            cli(*named, error="conflict")
            check(cli(*create(1, 2)), first)
            check(cli(*restore), saved)
            cli(*create(parent, 2), error="conflict")
            cli(*create(1, source), error="conflict")
        check(catalog(), entries)
        check([r["request_id"] for r in cli("history")["activity"] if r["request_id"] in ("r", "s")], ["r", "s"])


def refuse(conn, *statements):
    """Every statement fails before it can reveal or change anything."""
    for statement in statements:
        for prepare in (False, True):
            try:
                conn.execute(statement, prepare=prepare)
            except psycopg.Error as error:
                check((statement, error.sqlstate), (statement, "42501"))
            else:
                raise AssertionError(("unexpected success", statement))


def scoped_access(executable, root):
    """Use only the release process to provision both the clients and their data."""
    local["configure"](root)
    data, state = root / "db", root / "state"
    for directory in (data, state):
        directory.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))
    port = local["free_port"]()
    query = "SELECT * FROM items ORDER BY id"

    def issue(grant, key, ttl=600):
        output = root / key
        args = ("access", "issue", "--grant", str(grant["id"]), "--ttl", str(ttl),
                "--request-id", key, "--output", str(output))
        receipt = cli(*args)
        check(output.stat().st_mode & 0o777, 0o600)
        password = output.read_text().strip()
        check(bool(password) and password not in json.dumps(receipt), True)
        check(cli("request", "show", key), receipt)
        check(cli(*args), receipt)
        check(output.read_text().strip() == password, True)
        return dict(receipt, password=password)

    def connect(credential, name=None):
        return psycopg.connect(host=local["HOST"], port=port, user=credential["username"],
                               password=credential["password"], sslmode="disable", connect_timeout=4,
                               dbname=name or credential["target"]["dbname"], autocommit=True)

    def refused_command(conn, statement):
        # PQexec drains through EOF and loses the structured FATAL fields.
        conn.pgconn.send_query(statement)
        revoked(local["next_result"](conn, time.monotonic() + 4, "revoked credential"))

    def denied(credential, *names):
        for name in names:
            try:
                conn = connect(credential, name)
            except psycopg.OperationalError as error:
                check("authentication failed" in str(error), True)
            else:
                conn.close()
                raise AssertionError(("unexpected admission", name))

    with local["running"](executable, data, port):
        base = "/v1/databases/" + api("GET", "/v1/context", 200)["database"]
        sql(port, "main", diffs["CASES"]["demo"][0], "CREATE TABLE\nCREATE INDEX\nINSERT 0 2\n")
        cut = str(catalog()["main"]["head"])
        for name in ("A", "B"):
            cli("branch", "create", name, "--from-template", "main", "--at", cut)
        left, right = [cli("branch", "create", f"{name}/staging", "--from", name) for name in ("A", "B")]
        grant = cli("access", "grant", "--branch", "A/staging", "--principal", "dev", "--sql-role", "writer",
                    "--rights", "connect,read,write", "--run-id", "test")
        check(api("GET", base + "/requests/" + grant["request_id"], 200), grant)
        a = issue(grant, "first")
        check(a["target"]["dbname"], left["target"]["dbname"])
        denied(a, "main", "A", "B/staging", right["target"]["dbname"], "absent",
               f"history:{left['id']}:{left['head']}")
        # Hidden and absent paths must fail at the same point in negotiation.
        def startup(name):
            params = f"user\0{a['username']}\0database\0{name}\0\0".encode()
            with socket.create_connection((local["HOST"], port), timeout=4) as sock:
                sock.sendall(struct.pack("!II", 8 + len(params), 3 << 16) + params)
                kind, length = struct.unpack("!cI", sock.recv(5, socket.MSG_WAITALL))
                return kind, sock.recv(length - 4, socket.MSG_WAITALL)
        check(startup("B/staging"), startup("absent"))
        with closing(connect(a, "A/staging")) as pool:
            check(pool.execute(query).fetchall(), [(1, "base"), (2, "keep")])
            cli("branch", "protect", "A/staging")
            check(pool.info.parameter_status("session_authorization"), "writer")
            pool.execute("UPDATE items SET label='private' WHERE id=1")
            cli("branch", "unprotect", "A/staging")
            pool.execute("BEGIN")
            pool.execute("DELETE FROM items")
            cli("access", "revoke", "--grant", str(grant["id"]))
            refused_command(pool, b"COMMIT")
        denied(a, "A/staging")
        api("POST", base + "/credentials", 404, dict(request_id="stale", grant_id=grant["id"], ttl_seconds=10))
        sql(port, "A/staging", query, "1|private\n2|keep\n")
        sql(port, "B/staging", query, "1|base\n2|keep\n")
        check(bool(cli("branch", "diff", "A", "A/staging")["changes"]["right"]), True)
        writes = cli("history", "--run-id", "test")["activity"]
        check([(r["principal"], r["branch_id"], r["scope"]) for r in writes],
              [("dev", left["id"], left["parent_id"])])
        body = dict(request_id="grant-b", scope=dict(branch_id=right["id"]), principal="reviewer",
                    rights=["connect", "read", "write"], sql_role="reader")
        other = api("POST", base + "/grants", 201, body)
        b = issue(other, "second")
        with closing(connect(b)) as conn:
            check(conn.execute(query).fetchall(), [(1, "base"), (2, "keep")])
            check(conn.pgconn.exec_(b"DELETE FROM items").error_field(psycopg.pq.DiagnosticField.SQLSTATE), b"42501")
            refuse(conn, "INSERT INTO items VALUES (9,'no')", "UPDATE items SET label='no'", "SELECT * FROM items WHERE id=1 FOR UPDATE",
                   "CREATE TEMP TABLE scratch(k bigint)", "CREATE VIEW v AS SELECT id FROM items", "DROP TABLE items",
                   "CREATE SCHEMA app", "CREATE DOMAIN d AS int", "ALTER TABLE items ADD CONSTRAINT c CHECK (id > 0)",
                   "CREATE ROLE r", "GRANT SELECT ON items TO public", "CREATE POLICY p ON items USING (true)",
                   "ALTER TABLE items ENABLE ROW LEVEL SECURITY")
            # A reader still has every read-only form and its own session.
            with conn.transaction():
                conn.execute("DECLARE c CURSOR FOR SELECT id FROM items ORDER BY id")
                check(conn.execute("FETCH ALL FROM c").fetchall(), [(1,), (2,)])
            check(conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='public'").fetchall(), [("items",)])
            conn.execute("SET search_path TO public")
            check(conn.execute("SELECT current_user, 1").fetchall(), [("reader", 1)])
            conn.execute("DISCARD ALL")
        denied(b, "A/staging", "main")
        limited = cli("access", "grant", "--branch", "B/staging", "--principal", "limited", "--sql-role", "developer",
                      "--rights", "connect,read")
        with closing(connect(issue(limited, "limited"))) as conn:
            for stmt in (b"DELETE FROM items", b"ALTER TABLE items ADD COLUMN extra text"):
                check(conn.pgconn.exec_(stmt).error_field(psycopg.pq.DiagnosticField.SQLSTATE), b"42501")
        # A developer changes definitions but never other principals' access.
        builder = cli("access", "grant", "--branch", "B/staging", "--principal", "postgres", "--sql-role", "developer",
                      "--rights", "connect,read,write,schema")
        with closing(connect(issue(builder, "builder"))) as conn:
            conn.execute("CREATE VIEW v AS SELECT id FROM items")
            conn.execute("DROP VIEW v")
            refuse(conn, "CREATE ROLE r", "GRANT SELECT ON items TO public", "CREATE POLICY p ON items USING (true)")
        pin = cli("snapshot", "create", "saved", "--from", "B/staging")
        writer = cli("access", "grant", "--branch", "A/staging", "--principal", "loader",
                     "--sql-role", "writer", "--rights", "connect,write")
        with closing(connect(issue(writer, "loader"))) as conn:
            check(conn.execute("INSERT INTO items VALUES (3,'loaded')").statusmessage, "INSERT 0 1")
            result = conn.pgconn.exec_(b"INSERT INTO items VALUES (4,'blocked') RETURNING id")
            check(result.error_field(psycopg.pq.DiagnosticField.SQLSTATE), b"42501")
            check(result.ntuples, 0)
            with conn.cursor() as cursor:
                try:
                    cursor.execute("INSERT INTO items VALUES (5,'prepared') RETURNING id", prepare=True)
                except psycopg.errors.InsufficientPrivilege:
                    pass
                else:
                    raise AssertionError("prepared INSERT returned a restricted column")
            refuse(conn, "INSERT INTO items SELECT id FROM items", "INSERT INTO items VALUES (3,'x') ON CONFLICT DO NOTHING",
                   "DECLARE c CURSOR WITH HOLD FOR SELECT * FROM items", "PREPARE q AS SELECT * FROM items",
                   "SELECT relname FROM pg_class", "WITH x AS (SELECT * FROM items) SELECT * FROM x", "DROP INDEX items_label", "SELECT count(*) FROM items")
            conn.execute("BEGIN")
            conn.execute("SAVEPOINT sp")
            for code in (b"42501", b"25P02"):
                check(conn.pgconn.exec_(query.encode()).error_field(psycopg.pq.DiagnosticField.SQLSTATE), code)
            conn.execute("ROLLBACK TO sp")
            check(conn.execute("COMMIT").statusmessage, "COMMIT")
        sql(port, "A/staging", query, "1|private\n2|keep\n3|loaded\n")
        saved = cli("access", "grant", "--snapshot", str(pin["id"]), "--principal", "viewer",
                    "--sql-role", "reader", "--rights", "read")
        snapshot = issue(saved, "pin")
        check(snapshot["target"]["dbname"], f"snapshot:{pin['id']}:{pin['source_cut']}")
        request = dict(request_id="http", grant_id=other["id"], ttl_seconds=600)
        direct = api("POST", base + "/credentials", 201, request)
        with closing(connect(direct)) as conn:
            check(conn.execute(query).fetchall(), [(1, "base"), (2, "keep")])
            api("DELETE", base + f"/credentials/{direct['id']}", 200, dict(request_id="undo"))
            refused_command(conn, query.encode())
        password = direct.pop("password")
        check(api("POST", base + "/credentials", 201, request), direct)
        api("POST", base + "/credentials", 409, dict(request, ttl_seconds=601))
        check(api("GET", base + "/requests/http", 200), direct)
        for secret in (password, a["password"], b["password"], snapshot["password"]):
            check(all(secret.encode() not in path.read_bytes() for directory in (state, data)
                      for path in directory.rglob("*") if path.is_file()), True)

    with local["running"](executable, data, port):
        denied(a, "A/staging")
        denied(dict(direct, password=password), "B/staging")
        check(cli("request", "show", "http"), direct)
        with closing(connect(b)) as conn:
            check(conn.execute(query).fetchall(), [(1, "base"), (2, "keep")])
        short = issue(other, "short", 2)
        with closing(connect(short)) as conn:
            time.sleep(max(0, short["expires_at"] - time.time() + .1))
            refused_command(conn, query.encode())
        denied(short, "B/staging")
        cli("access", "revoke", "--credential", str(short["id"]))
        cli("branch", "drop", "B/staging")
        cli("branch", "create", "B/staging", "--from", "B")
        denied(b, "B/staging", right["target"]["dbname"])
        with closing(connect(snapshot)) as conn:
            check(conn.execute(query).fetchall(), [(1, "base"), (2, "keep")])
        denied(snapshot, "B/staging")


def restricted_management(executable, root):
    """Manage two customers through the release API and CLI as two principals."""
    local["configure"](root)
    data, state = root / "db", root / "state"
    for directory in (data, state):
        directory.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))
    port = local["free_port"]()
    secrets = []

    def allow(principal, target, rights, *options):
        return cli("access", "grant", *target, "--principal", principal, "--sql-role", "writer",
                   "--rights", rights, *options)["id"]

    def issue(grant, name, ttl=600):
        output = root / name
        receipt = cli("access", "issue", "--grant", str(grant), "--ttl", str(ttl), "--output", str(output))
        secrets.append(output.read_text().strip())
        return dict(id=receipt["id"], expires_at=receipt["expires_at"], token=f"{receipt['username']}.{secrets[-1]}")

    def locked_out(token):
        for path in ("/v1/context", base + "/branches", base + "/history", base + "/requests/own"):
            check(api("GET", path, 401, token=token)["code"], "unauthorized")
        api("DELETE", f"{base}/branches/{left['id']}", 401, dict(request_id="locked"), token=token)
        cli("branch", "list", error="unauthorized", token=token)

    with local["running"](executable, data, port) as (proc, admin):
        base = "/v1/databases/" + api("GET", "/v1/context", 200)["database"]
        sql(port, "main", diffs["CASES"]["demo"][0], "CREATE TABLE\nCREATE INDEX\nINSERT 0 2\n")
        cut = str(catalog()["main"]["head"])
        roots = [cli("branch", "create", name, "--from-template", "main", "--at", cut) for name in ("A", "B")]
        left, right = [cli("branch", "create", f"{name}/staging", "--from", name) for name in ("A", "B")]
        pins = [cli("snapshot", "create", "saved", "--from", f"{name}/staging") for name in ("A", "B")]
        users = []
        for name, branch, pin in zip(("A", "B"), (left, right), pins, strict=True):
            sql(port, f"{name}/staging", f"UPDATE items SET label='{name}' WHERE id=1", "UPDATE 1\n")
            grant = allow(name, ("--branch", f"id:{branch['id']}"), "connect,read,history,export,manage")
            allow(name, ("--snapshot", str(pin["id"])), "read,manage")
            users.append(dict(name=name, branch=branch, pin=pin, grant=grant, **issue(grant, name)))
        everything = cli("history")["activity"]
        for me, other in (users, users[::-1]):
            token, own, hidden = me["token"], me["branch"]["id"], other["branch"]["id"]
            check(cli("request", "show", me["branch"]["request_id"], error="not_found", token=token)["retry"], "same_request_id")
            check(api("GET", "/v1/context", 200, token=token), dict(database=base.split("/")[-1], principal=me["name"]))
            row = next(r for r in cli("branch", "list")["branches"] if r["id"] == own)
            # The caller cannot see the authority parent, so staging is a root name.
            check(api("GET", base + "/branches", 200, token=token), {"branches": [dict(row, parent_id=None)]})
            check(cli("branch", "list", token=token), {"branches": [dict(row, parent_id=None)]})
            check([r["id"] for r in cli("snapshot", "list", token=token)["snapshots"]], [me["pin"]["id"]])
            visible = [r for r in everything if r["branch_id"] == own or r["snapshot_id"] == me["pin"]["id"]]
            check(cli("history", token=token)["activity"], visible)
            check({r["operation"] for r in visible}, {"fork", "write", "pin", "grant", "issue"})
            check(cli("history", "--limit", "2", token=token)["activity"], visible[:2])
            before = str(me["branch"]["head"])
            changes = cli("branch", "diff", "staging", "staging", "--left-version", before, token=token)["changes"]
            check(changes, dict(left=[], right=[["update", "items", [1, "base"], [1, me["name"]]]]))
            cli("branch", "view", "staging", "--at", before, token=token)
            cli("snapshot", "view", "saved", token=token)

            # A hidden identity and one that never existed must look the same.
            pin = other["pin"]["id"]
            for known in (hidden, 0, roots[0]["id"], roots[1]["id"]):
                for path in ("/history?branch_id={}", "/view?branch_id={}&version=1", f"/diff?left={own}&right={{}}",
                             f"/diff?left={{}}&right={own}"):
                    check(api("GET", base + path.format(known), 404, token=token),
                          api("GET", base + path.format(999999), 404, token=token))
                for method, options in (("DELETE", {}), ("PATCH", dict(ttl_seconds=60))):
                    replies = [api(method, f"{base}/branches/{item}", 404, dict(request_id="hidden", **options), token=token)
                               for item in (known, 999999)]
                    check(*replies)
                for path, options in (("/exports", dict(version=1)), ("/snapshots", dict(name="saved"))):
                    check(*[api("POST", base + path, 404, dict(request_id="hidden", branch_id=item, **options), token=token)
                            for item in (known, 999999)])
            check(*[api("GET", f"{base}/view?snapshot_id={item}", 404, token=token) for item in (pin, 999999)])
            check(*[api("DELETE", f"{base}/snapshots/{item}", 404, dict(request_id="hidden"), token=token)
                    for item in (pin, 999999)])
            cli("branch", "drop", f"id:{hidden}", error="not_found", token=token)
            cli("branch", "diff", "staging", f"id:{hidden}", error="not_found", token=token)
            cli("branch", "drop", f"{me['name']}/staging", error="not_found", token=token)

            # Refuse administrator operations before a name or target can matter.
            refused = dict(request_id="refused")
            for path, body in [
                ("/branches", dict(name="copy", source_branch_id=own)), ("/branches", dict(name="copy", snapshot_id=me["pin"]["id"])),
                ("/branches", dict(name="copy", template_branch_id=0, version=int(cut))),
                ("/credentials", dict(grant_id=me["grant"], ttl_seconds=5)), ("/snapshots", dict(name="saved", branch_id=own)),
                ("/snapshots", dict(name="unused", branch_id=own)),
                ("/grants", dict(scope=dict(branch_id=own), principal=me["name"], rights=["write"], sql_role="writer")),
            ]:
                check(api("POST", base + path, 403, refused | body, token=token)["code"], "forbidden")
            api("PATCH", f"{base}/branches/{own}", 403, refused | dict(protected=True), token=token)
            api("DELETE", f"{base}/grants/{other['grant']}", 403, refused, token=token)
            api("DELETE", f"{base}/credentials/{other['id']}", 403, refused, token=token)
            for path in ("/v1/databases", "/v1/imports"):
                api("POST", path, 403, refused | dict(name="mine"), token=token)
            api("GET", "/v1/requests/refused", 403, token=token)
            cli("database", "create", "mine", error="forbidden", token=token)
            api("GET", base + "/requests/refused", 404, token=token)
            api("GET", base + "/requests/hidden", 404, token=token)
        check(cli("history")["activity"], everything)

        a, b = (user["token"] for user in users)
        # Principals share neither request IDs, outcomes, journals nor cursors.
        done = [cli("branch", "ttl", f"id:{user['branch']['id']}", "--seconds", "600", "--request-id", "own",
                    token=user["token"]) for user in users]
        check([r["id"] for r in done], [left["id"], right["id"]])
        for receipt, user in zip(done, users, strict=True):
            check(cli("request", "show", "own", token=user["token"]), receipt)
        cli("request", "show", "own", error="not_found")
        cli("branch", "ttl", "staging", "--clear", token=a)
        path = base + "/history?limit=1"
        cursor = api("GET", path, 200, token=a)["cursor"]
        api("GET", f"{path}&cursor={cursor}", 404, token=b)
        api("GET", f"{path}&cursor={cursor}", 404)
        api("GET", f"{path}&cursor={cursor}", 200, token=a)
        head = next(r["head"] for r in cli("branch", "list", token=a)["branches"])
        exported = cli("branch", "export", "staging", "--at", str(head), "--output", str(root / "view"), token=a)
        check((exported["operation"], exported["id"]), ("export", left["id"]))
        last = cli("history", "--from-version", str(exported["version"]), token=a)["activity"]
        check([(r["principal"], r["operation"]) for r in last], [("A", "export")])

        # Reading both endpoints does not authorize their common base's past.
        parent = ("--branch", f"id:{roots[0]['id']}")
        reader = allow("A", parent, "read")
        url = f"{base}/diff?left={roots[0]['id']}&right={left['id']}&limit=1"
        api("GET", url, 200, token=a)
        check(cli("branch", "diff", "A", "A/staging", token=a)["changes"]["left"], [])
        sql(port, "A", "UPDATE items SET label='parent'", "UPDATE 2\n")
        api("GET", url, 403, token=a)
        allow("A", parent, "history")
        api("GET", url, 403, token=a)
        both = allow("A", parent, "read,history")
        page = api("GET", url, 200, token=a)
        follow = url + "&cursor=" + page["cursor"]
        check(len(api("GET", follow, 200, token=a)["changes"]["left"]), 1)
        cli("access", "revoke", "--grant", str(both))
        api("GET", follow, 403, token=a)
        cli("access", "revoke", "--grant", str(reader))
        api("GET", follow, 403, token=a)

        # An authorized scope manager can name a snapshot in that scope.
        owner = allow("owner", parent, "connect,read,export,manage")
        manager = issue(owner, "owner")["token"]
        cli("snapshot", "create", "saved", "--from", f"id:{roots[0]['id']}", error="conflict", token=manager)
        cli("snapshot", "create", "root", "--from", "A", token=manager)

        check(cli("snapshot", "drop", "saved", token=a)["id"], pins[0]["id"])
        check(cli("snapshot", "list", token=b)["snapshots"][0]["id"], pins[1]["id"])
        for bad in ("", "x", a + "0", a.replace("zdb_", "zdb_0"), b.split(".")[0] + "." + a.split(".")[1], "zdb_1.x"):
            locked = api("GET", "/v1/context", 401, token=bad)
            check(locked, dict(code="unauthorized", retry="fix_request"))
        for bad in ("", "a b"):
            result = subprocess.run([executable, "branch", "list", "--json"], capture_output=True, timeout=10,
                                    env=os.environ | {"ZEROLITH_TOKEN": bad})
            check((result.returncode, json.loads(result.stdout)["code"]), (2, "invalid"))

        short = issue(users[0]["grant"], "short", 2)
        check(len(cli("branch", "list", token=short["token"])["branches"]), 2)
        time.sleep(max(0, short["expires_at"] - time.time() + .05))
        locked_out(short["token"])
        spare = issue(users[0]["grant"], "spare")
        cli("access", "revoke", "--credential", str(spare["id"]))
        locked_out(spare["token"])
        check(cli("request", "show", "own", token=a), done[0])
        dropped = cli("branch", "drop", "staging", token=b)
        gone = dropped["request_id"]
        check(dropped["id"], right["id"])
        # B's credential ended with its branch. A replacement cannot revive it.
        locked_out(b)
        cli("branch", "create", "B/staging", "--from", "B")
        locked_out(b)
        viewer = issue(allow("B", ("--snapshot", str(pins[1]["id"])), "read"), "viewer")["token"]
        check(cli("branch", "list", token=viewer), {"branches": []})
        check(cli("request", "show", gone, token=viewer), dropped)
        check(api("DELETE", f"{base}/branches/{right['id']}", 200, dict(request_id=gone), token=viewer), dropped)
        cli("access", "revoke", "--grant", str(users[1]["grant"]))
        cli("request", "show", gone, error="not_found", token=viewer)
        local["stop"](proc, admin, signal.SIGKILL)

    with local["running"](executable, data, port):
        for token in (b, spare["token"], short["token"]):
            locked_out(token)
        check(cli("request", "show", "own", token=a), done[0])
        cli("access", "revoke", "--grant", str(users[0]["grant"]))
        locked_out(a)
        for secret in secrets:
            check(all(secret.encode() not in path.read_bytes() for directory in (state, data)
                      for path in directory.rglob("*") if path.is_file()), True)


def protected_paths(executable, root):
    local["configure"](root)
    data, state = root / "db", root / "state"
    for directory in (data, state):
        directory.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))
    port = local["free_port"]()
    query = "SELECT * FROM items ORDER BY id"

    def conflict(method, branch, key, **options):
        body = dict(request_id=key, **options)
        result = api(method, f"{base}/branches/{branch}", 409, body)
        check((result["code"], result["id"]), ("conflict", branch))
        return result

    def replay_creation(args, first):
        key = first["request_id"]
        check(cli(*args, "--request-id", key), first)
        check(cli("request", "show", key), first)
        check(api("GET", f"{base}/requests/{key}", 200), first)

    with local["running"](executable, data, port) as (proc, admin):
        base = "/v1/databases/" + api("GET", "/v1/context", 200)["database"]
        check(catalog()["main"]["protected"], True)
        conflict("PATCH", 0, "unprotect-main", protected=False)
        conflict("PATCH", 0, "expire-main", ttl_seconds=60)
        conflict("DELETE", 0, "drop-main")
        sql(port, "main", diffs["CASES"]["demo"][0], "CREATE TABLE\nCREATE INDEX\nINSERT 0 2\n")
        cut = str(catalog()["main"]["head"])
        template = ("--from-template", "main", "--at", cut)
        approve = ("branch", "create", "A", *template)
        a = cli(*approve)
        sql(port, "main", "DELETE FROM items", "DELETE 2\n")
        b = cli("branch", "create", "B", *template)
        for item in (a, b):
            check((item["protected"], item["parent_id"], item["source_cut"]), (True, None, int(cut)))
            check(item["source_id"], 0)
            sql(port, item["name"], query, "1|base\n2|keep\n")
        conflict("DELETE", a["id"], "drop-a")
        conflict("PATCH", a["id"], "expire-a", ttl_seconds=60)
        sql(port, "A", "UPDATE items SET label='alpha' WHERE id=1", "UPDATE 1\n")
        args = ("branch", "create", "A/staging", "--from", "A")
        left = cli(*args)
        right = cli("branch", "create", "B/staging", "--from", "B")
        team = cli("branch", "create", "A/team", "--from", "A")
        sql(port, "A/team", "DELETE FROM items", "DELETE 2\n")
        # Source and authority parent differ. Reuse the latter while the former stays live.
        nested = ("branch", "create", "A/team/staging", "--from", "A")
        child = cli(*nested)
        entries = cli("branch", "list")["branches"]
        check(entries, api("GET", base + "/branches", 200)["branches"])
        check([(r["id"], r["parent_id"], r["scope"]) for r in entries if r["name"] == "staging"],
              [(left["id"], a["id"], a["id"]), (right["id"], b["id"], b["id"]),
               (child["id"], team["id"], a["id"])])
        for row, parent in [(left, a), (right, b), (child, team)]:
            check((row["name"], row["parent_id"], row["protected"]), ("staging", parent["id"], False))
        cli(*args, error="conflict")
        missing(port, "staging")
        for name in ("A/staging", "name:A/staging", "A/team/staging", child["target"]["dbname"]):
            sql(port, name, query, "1|alpha\n2|keep\n")
        sql(port, "B/staging", query, "1|base\n2|keep\n")
        cli("branch", "create", "A/other", "--from", "B", error="not_found")
        cli("branch", "diff", "A/staging", "B/staging", error="not_found")
        check(cli("branch", "diff", "A/staging", "A/team/staging")["changes"], dict(left=[], right=[]))
        pins = [cli("snapshot", "create", "saved", "--from", name) for name in ("A/staging", "B/staging")]
        check([(p["id"], p["scope"]) for p in cli("snapshot", "list")["snapshots"]],
              [(pins[0]["id"], a["id"]), (pins[1]["id"], b["id"])])
        cli("snapshot", "view", "saved", error="invalid")
        cli("snapshot", "create", "saved", "--from", "A", error="conflict")
        pin = str(pins[0]["id"])
        cli("branch", "create", "B/copy", "--snapshot", pin, error="not_found")
        cli("branch", "ttl", "A/staging", "--seconds", "600")
        conflict("PATCH", left["id"], "live-ttl", protected=True)
        cli("branch", "ttl", "A/staging", "--clear")
        protect = cli("branch", "protect", "A/staging")
        check((protect["protected"], protect["id"]), (True, left["id"]))
        replay_creation(args, left)
        conflict("DELETE", left["id"], "drop-protected")
        conflict("PATCH", left["id"], "expire-protected", ttl_seconds=60)
        sql(port, "A/staging", "DELETE FROM items", "DELETE 2\n")
        check(cli("branch", "unprotect", "A/staging")["protected"], False)
        cli("branch", "drop", "A/staging")
        replacement = cli(*args)
        check(replacement["id"] != left["id"], True)
        check(cli("branch", "protect", "A/staging", "--request-id", protect["request_id"]), protect)
        replay_creation(args, left)
        cli("branch", "create", "A/copy", "--snapshot", pin)
        sql(port, "A/copy", query, "1|alpha\n2|keep\n")
        cli("branch", "drop", "A/team")
        missing(port, "A/team/staging")
        cli("branch", "create", "A/team", "--from", "A")
        missing(port, "A/team/staging")
        cli("branch", "drop", "A/team/staging", error="not_found")
        new_child = cli(*nested)
        check(new_child["parent_id"] != team["id"], True)
        sql(port, "A/team/staging", "DELETE FROM items", "DELETE 2\n")
        check(cli("branch", "unprotect", "A")["protected"], False)
        cli("branch", "create", "B/other", "--from", "A", error="not_found")
        replay_creation(approve, a)
        replay_creation(nested, child)
        cli("branch", "create", "A/staging", "--from", "A", "--request-id", child["request_id"], error="conflict")
        local["stop"](proc, admin, signal.SIGKILL)

    with local["running"](executable, data, port):
        for command, receipt in [(approve, a), (args, left), (nested, child)]:
            replay_creation(command, receipt)
        sql(port, child["target"]["dbname"], query, "1|alpha\n2|keep\n")
        sql(port, "A/team/staging", query, "")
        rows = {r["id"]: r for r in cli("branch", "list")["branches"]}
        check(rows[child["id"]]["parent_id"], team["id"])
        check(rows[replacement["id"]]["protected"], False)
        check((rows[a["id"]]["protected"], rows[b["id"]]["protected"]), (False, True))
        history = cli("history", "--branch-id", str(left["id"]))["activity"]
        check([r["operation"] for r in history], ["fork", "lifetime", "lifetime", "protect", "write", "unprotect", "drop"])
        check(history[3]["request_id"], protect["request_id"])
        check({r["scope"] for r in history}, {a["id"]})
        check([r["operation"] for r in cli("history", "--branch-id", str(a["id"]))["activity"]],
              ["template", "write", "unprotect"])


def activity(executable, root):
    local["configure"](root)
    data, state = root / "db", root / "state"
    for directory in (data, state):
        directory.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))
    port = local["free_port"]()
    create = ("branch", "create", "trial", "--from", "id:0", "--request-id", "original")
    with local["running"](executable, data, port) as (proc, admin):
        ctx = api("GET", "/v1/context", 200)
        path = f"/v1/databases/{ctx['database']}/history"
        check(catalog()["main"]["head"], 0)
        check(api("GET", path, 200), dict(cut=0, activity=[]))
        sql(port, "main", "CREATE TABLE audit_t(k bigint PRIMARY KEY, v text)", "CREATE TABLE\n")
        base = catalog()["main"]["head"]
        fork = cli(*create)
        old = fork["id"]
        check(cli(*create), fork)
        cli(*create[:-1], "occupied", error="conflict")
        with closing(psycopg.connect(dsn(port, "trial"), autocommit=True)) as conn:
            edit = "INSERT INTO audit_t VALUES (1,'private')"
            local["query"](conn, f"BEGIN; {edit}; ROLLBACK",
                           [{"tag": "BEGIN"}, {"tag": "INSERT 0 1"}, {"tag": "ROLLBACK"}])
            local["query"](conn, f"BEGIN; {edit}; {edit}",
                           [{"tag": "BEGIN"}, {"tag": "INSERT 0 1"}, dict(error="23505", schema_name="public",
                                    table_name="audit_t", constraint_name="audit_t_pkey")], "INERROR")
            local["query"](conn, "ROLLBACK", [{"tag": "ROLLBACK"}])
            local["query"](conn, f"BEGIN; {edit}; UPDATE audit_t SET v='changed'; COMMIT",
                           [{"tag": "BEGIN"}, {"tag": "INSERT 0 1"}, {"tag": "UPDATE 1"}, {"tag": "COMMIT"}])
            local["query"](conn, "BEGIN; DELETE FROM audit_t", [{"tag": "BEGIN"}, {"tag": "DELETE 1"}], "INTRANS")
        write = catalog()["trial"]["head"]
        pin = cli("snapshot", "create", "saved", "--from", f"id:{old}", "--request-id", "pin")["id"]
        release = cli("snapshot", "drop", f"id:{pin}", "--request-id", "release")["version"]
        drop = cli("branch", "drop", f"id:{old}", "--request-id", "drop")["version"]
        new = cli(*create[:-1], "again")["id"]
        check(cli(*create), fork)
        expected = [
            (base, "write", 0, None, None, None), (old, "fork", old, None, base, "original"),
            (write, "write", old, None, None, None), (pin, "pin", None, pin, write, "pin"),
            (release, "release", None, pin, None, "release"), (drop, "drop", old, None, None, "drop"),
            (new, "fork", new, None, base, "again"),
        ]
        result = cli("history")
        check(api("GET", path, 200), result)
        check(result["cut"], new)
        rows = result["activity"]
        check(len(rows), len(expected))
        for row, (version, operation, branch, snapshot, source, request) in zip(rows, expected, strict=True):
            check(row["time"] > 0, True)
            check(row, dict(ctx, time=row["time"], version=version, operation=operation, scope=0,
                            branch_id=branch, snapshot_id=snapshot, principal="postgres",
                            source_cut=source, request_id=request, agent_id=None, run_id=None))
        check(cli("history", "--branch-id", str(old))["activity"], [rows[i] for i in (1, 2, 5)])
        check(cli("history", "--branch-id", str(pin))["activity"], [])
        check(cli("history", "--agent-id", "a&b", "--run-id", "r")["activity"], [])
        check(cli("history", "--from-version", str(write), "--to-version", str(pin))["activity"], rows[2:4])
        for query in ["branch_id=trial", "run_id=%GG", "agent_id=", "limit=0", "limit=1&limit=2",
                      "cursor=1", "from_version=2&to_version=1", "principal=postgres", "to_version=+3"]:
            check(api("GET", path + "?" + query, 400)["code"], "invalid")
        for opts in [("--request-id", "x"), ("--limit", "0"), ("--from", "main"), ("--left-at", "1")]:
            cli("history", *opts, error="invalid")
        cli("branch", "list", "--agent-id", "x", error="invalid")
        first = cli("history", "--limit", "3")
        check(first["activity"], rows[:3])
        token = first["cursor"]
        check(len(bytes.fromhex(token)), 16)
        url = path + "?limit=3&cursor=" + token
        for option in ("branch_id=0", "run_id=a", "agent_id=b", "from_version=0", "to_version=100"):
            check(api("GET", url + "&" + option, 400)["code"], "invalid")
        cli("history", "--limit", "2", "--cursor", token, error="invalid")
        sql(port, "trial", edit, "INSERT 0 1\n")
        second = api("GET", url, 200)
        check(second["cut"], new)
        check(second["activity"], rows[3:6])
        check(cli("history", "--limit", "3", "--cursor", token), second)
        last = dict(activity=rows[6:], cut=new)
        for _ in range(2):
            check(cli("history", "--limit", "3", "--cursor", second["cursor"]), last)
        fresh = cli("history")
        check(fresh["activity"][:-1], rows)
        check(fresh["activity"][-1], dict(rows[2], branch_id=new, version=catalog()["trial"]["head"],
                                          time=fresh["activity"][-1]["time"]))
        local["stop"](proc, admin, signal.SIGKILL)
    with local["running"](executable, data, port) as (proc, admin):
        check(api("GET", url, 410)["code"], "unavailable_version")
        check(cli(*create), fork)
        check(cli("history"), fresh)
        with closing(psycopg.connect(dsn(port, "trial"), autocommit=True)) as conn:
            activity_settings(conn)
        after = cli("history")["activity"]
        check(after[:-1], fresh["activity"])
        check(after[-1], dict(rows[2], branch_id=new, version=catalog()["trial"]["head"], time=after[-1]["time"]))
        local["stop"](proc, admin, signal.SIGTERM)


def diff_pages(port, path):
    seed, left, right = diffs["CASES"]["divergent"]
    sql(port, "main", seed, "CREATE TABLE\nCREATE INDEX\nINSERT 0 2\n")
    base = catalog()["main"]["head"]
    branch = cli("branch", "create", "paged", "--from", "main")["id"]
    for stmt, tag in zip(left, ["UPDATE 1\n", "ALTER TABLE\n"], strict=True):
        sql(port, "main", stmt, tag)
    sql(port, "paged", right[0], "ALTER TABLE\nDELETE 1\nUPDATE 1\n")
    heads = catalog()
    a, b = heads["main"]["head"], heads["paged"]["head"]
    cuts = dict(base=dict(branch_id=0, cut=base), left=dict(branch_id=0, cut=a),
                right=dict(branch_id=branch, cut=b))
    edits = diffs["EXPECTED"]["divergent"]
    whole = dict(**cuts, changes=edits)
    url = f"{path}?left=0&right={branch}"
    args = ("branch", "diff", "main", "paged")
    check(api("GET", url, 200), whole)
    check(cli(*args), whole)
    page = api("GET", url + "&limit=2", 200)
    token = page.pop("cursor")
    check(len(bytes.fromhex(token)), 16)
    check(page, dict(**cuts, changes=dict(left=edits["left"], right=[])))
    resume = url + "&limit=2&cursor=" + token
    for other in [resume.replace("left=0", f"left={branch}"), resume.replace("limit=2", "limit=3"),
                  resume + f"&right_version={b}", resume + "&cursor=" + token]:
        check(api("GET", other, 400)["code"], "invalid")
    api("GET", resume.replace("/databases/", "/databases/other"), 404)
    for invalid in ["&limit=0", "&limit=1&limit=1", "&left_at=1&left_version=1",
                    "&right_version=1&right_at=2", "&left=0", "&right_at=+1",
                    "&left_version=18446744073709551616", "&cursor=", "&cursor=not-a-handle"]:
        check(api("GET", url + invalid, 400)["code"], "invalid")
    for gone in ["&left_version=0", "&right_version=0", "&right_at=0", "&left_at=9999999999",
                 "&cursor=" + "0" * 32]:
        check(api("GET", url + gone, 410)["code"], "unavailable_version")
    instant = int(time.time())
    time.sleep(max(0, instant + 1.02 - time.time()))
    sql(port, "main", "DELETE FROM items", "DELETE 2\n")
    sql(port, "paged", "DELETE FROM items", "DELETE 1\n")
    for filters, flags in [(f"left_version={a}&right_at={instant}", ("--left-version", str(a), "--right-at", str(instant))),
                           (f"left_at={instant}&right_version={b}", ("--left-at", str(instant), "--right-version", str(b)))]:
        check(api("GET", url + "&" + filters, 200), whole)
        check(cli(*args, *flags), whole)
    check(api("GET", url + f"&left_version={base}&right_version={branch}", 200)["changes"],
          dict(left=[], right=[]))
    middle = cli(*args, "--limit", "2", "--cursor", token)
    check(api("GET", resume, 200), middle)
    last = middle.pop("cursor")
    check(middle, dict(**cuts, changes=dict(left=[], right=edits["right"][:2])))
    final = dict(**cuts, changes=dict(left=[], right=edits["right"][2:]))
    end = cli(*args, "--limit", "2", "--cursor", last)
    check(end, final)
    check_sequence([page, middle, end], [
        dict(**cuts, changes=dict(left=edits["left"], right=[])),
        dict(**cuts, changes=dict(left=[], right=edits["right"][:2])),
        final,
    ])
    check(api("GET", resume.replace(token, last), 200), final)
    deadline = cli("branch", "ttl", "paged", "--seconds", "2")["expires_at"]
    time.sleep(max(0, deadline - time.time() + .05))
    check(api("GET", resume, 404)["code"], "not_found")
    cli("branch", "create", "paged", "--from", "main")
    api("GET", resume, 404)
    cli(*args, "--limit", "2", "--cursor", token, error="invalid")


def large_diff(port, path):
    # JSON encodes each SOH as six bytes. Exercise the real response ceiling
    # independently of the explicit change limit, without huge SQL commands.
    sql(port, "main", "CREATE TABLE wide(id bigint PRIMARY KEY, v text)", "CREATE TABLE\n")
    branch = cli("branch", "create", "wide", "--from", "main")["id"]
    url = f"{path}?left=0&right={branch}"
    value = "\x01" * (2 * 1024 * 1024)
    with closing(psycopg.connect(dsn(port, "wide"), autocommit=True)) as conn:
        for i in range(6):
            check(conn.execute(f"INSERT INTO wide VALUES ({i},'{value}')").statusmessage, "INSERT 0 1")
        first = api("GET", url, 200)
        second = api("GET", url + "&cursor=" + first.pop("cursor"), 200)
        before, after = first.pop("changes"), second.pop("changes")
        check(first, second)
        check([len(before["right"]), len(after["right"])], [5, 1])
        check(before["left"] + after["left"], [])
        for i, change in enumerate(before["right"] + after["right"]):
            check(change == ["insert", "wide", [i, value]], True)
        check(conn.execute(f"INSERT INTO wide VALUES (6,'{value * 6}')").statusmessage, "INSERT 0 1")
        check(api("GET", url + "&limit=6", 200)["changes"] == before, True)
        cut = catalog()["wide"]["head"]
        check(api("GET", f"{path}?left={branch}&right={branch}&left_version={cut - 1}", 413)["code"], "too_large")


def diff_process(executable, root, exercise):
    local["configure"](root)
    data = root / "db"
    (root / "state").mkdir(mode=0o700)
    os.environ.update(ZEROLITH_STATE_DIR=str(root / "state"))
    data.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"))
    port = local["free_port"]()
    with local["running"](executable, data, port) as (proc, admin):
        ctx = api("GET", "/v1/context", 200)
        exercise(port, f"/v1/databases/{ctx['database']}/diff")
        local["stop"](proc, admin, signal.SIGTERM)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        list_pages(sys.argv[1], Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        database_replay(sys.argv[1], Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        activity(sys.argv[1], Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        immutable_parent(sys.argv[1], Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        protected_paths(sys.argv[1], Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        scoped_access(sys.argv[1], Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        restricted_management(sys.argv[1], Path(tmp))
    for exercise in (diff_pages, large_diff):
        with tempfile.TemporaryDirectory() as tmp:
            diff_process(sys.argv[1], Path(tmp), exercise)
    with tempfile.TemporaryDirectory() as tmp:
        early_errors(sys.argv[1], Path(tmp))
        replay(sys.argv[1], Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        historical(sys.argv[1], Path(tmp))
    for replacement in ("file", "socket"):
        with tempfile.TemporaryDirectory() as tmp:
            displaced_endpoint(sys.argv[1], Path(tmp), replacement)
    print("M6 restricted management: two principals, hidden identities, base access, revocation and restart checked.")
    print("M6 historical views: typed psql targets, fixed rows, read-only transactions and retirement checked.")
    print("M6 local workspace: psql, HTTP, CLI, two pinned diffs, name reuse, expiry and two crash recoveries checked.")
