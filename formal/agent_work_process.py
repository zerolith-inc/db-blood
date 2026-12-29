"""Exercise the agent controls through the release socket and SQL server."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import time
from threading import Barrier, Thread

import psycopg

workspace = runpy.run_path(str(Path(__file__).with_name("local_workspace.py")))
local, api, cli, check = (workspace[k] for k in ("local", "api", "cli", "check"))


def denied(conn, sql, code):
    try:
        conn.execute(sql)
    except psycopg.Error as error:
        check(error.sqlstate, code)
    else:
        raise AssertionError(("unexpected success", sql))


def scenario(exe, root):
    local["configure"](root)
    port = local["free_port"]()
    data, state = root / "db", root / "state"
    for directory in data, state:
        directory.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))

    def connect(name):
        return closing(psycopg.connect(workspace["dsn"](port, name), autocommit=True))

    with local["running"](exe, data, port) as (proc, main):
        prefix = "/v1/databases/" + api("GET", "/v1/context", 200)["database"]
        main.execute("CREATE TABLE t(k bigint PRIMARY KEY, v text)")
        main.execute("INSERT INTO t VALUES (1,'one'),(2,'two')")
        trial = cli("branch", "create", "trial", "--from", "main")["id"]
        check(main.execute("SELECT * FROM t ORDER BY k").fetchall(), [(1, "one"), (2, "two")])
        main.execute("BEGIN")
        tx = main.execute("SELECT zerolith.track_transaction()").fetchone()[0]
        check(cli("transaction", "show", tx)["status"], "pending")
        main.execute("UPDATE t SET v='target' WHERE k=1")
        # Leave the COMMIT reply unread. Queries on the administrator
        # socket must see one durable version before this client is closed.
        main.pgconn.send_query(b"COMMIT")
        check(main.pgconn.flush(), 0)
        deadline = time.monotonic() + 5
        while cli("transaction", "show", tx)["status"] == "pending":
            if time.monotonic() > deadline:
                raise TimeoutError("tracked COMMIT")
        main.close()
        main = psycopg.connect(workspace["dsn"](port, "main"), autocommit=True)
        check(cli("transaction", "show", "unrelated")["status"], "unknown")
        check(api("GET", prefix + "/sql-outcomes/" + tx, 200)["status"], "committed")
        main.execute("BEGIN")
        aborted = main.execute("SELECT zerolith.track_transaction()").fetchone()[0]
        main.execute("ROLLBACK")
        check(cli("transaction", "show", aborted)["status"], "aborted")
        denied(main, "SELECT zerolith.track_transaction()", "25001")
        main.execute("BEGIN")
        main.execute("SAVEPOINT s")
        denied(main, "SELECT zerolith.track_transaction()", "25001")
        main.execute("ROLLBACK")
        with connect("trial") as branch:
            branch.execute("UPDATE t SET v='conflict' WHERE k=1")
            check(cli("review", "create", "trial", "--into", "main")["status"], "blocked")
            branch.execute("UPDATE t SET v='target' WHERE k=1")
            check(cli("review", "create", "trial", "--into", "main")["status"], "empty")
            branch.execute("UPDATE t SET v='source' WHERE k=2")
            checks = root / "checks.sql"
            for sql in ["SELECT false", "SELECT NULL", "SELECT 1", "SELECT true,true",
                        "SELECT true FROM t", "DELETE FROM t", "SELECT random()"]:
                checks.write_text(sql)
                check(cli("review", "create", "trial", "--into", "main", "--checks", checks)["status"], "blocked")
            checks.write_text("SELECT NOT EXISTS (SELECT 1 FROM t WHERE k < 0)")
            def preview():
                return cli("review", "create", "trial", "--into", "main", "--checks", checks)
            def approval(report):
                return ("review", "approve", str(report["review_id"]), "--source-version",
                        str(report["source_version"]), "--target-version", str(report["target_version"]))
            stale = preview()
            check(stale["status"], "ready")
            branch.execute("UPDATE t SET v='other' WHERE k=2")
            branch.execute("UPDATE t SET v='source' WHERE k=2")
            cli(*approval(stale), error="stale_review")
            cli("review", "close", str(stale["review_id"]))
            cli("budget", "set", "postgres", "--rows", "1")
            barrier = Barrier(2, timeout=5)

            def reserve(conn):
                conn.execute("BEGIN")
                barrier.wait()
                try:
                    conn.execute("UPDATE t SET v='held' WHERE k=1")
                except psycopg.Error as error:
                    return error.sqlstate
                return "held"

            with ThreadPoolExecutor(2) as workers:
                check(sorted(workers.map(reserve, (main, branch))), ["53400", "held"])
            check(cli("budget", "show", "postgres")["reserved"]["rows"], 1)
            main.execute("ROLLBACK")
            branch.execute("ROLLBACK")
            cli("budget", "set", "postgres", "--rows", "2")
            main.execute("BEGIN")
            main.execute("SAVEPOINT hold")
            main.execute("UPDATE t SET v='discard' WHERE k=1")
            main.execute("UPDATE t SET v='discard' WHERE k=1")
            denied(branch, "UPDATE t SET v='extra' WHERE k=2", "53400")
            main.execute("ROLLBACK TO hold")
            check(cli("budget", "show", "postgres")["reserved"]["rows"], 0)
            main.execute("ROLLBACK")
            report = preview()
            check(cli("review", "show", str(report["review_id"])), report)
            check(report["source_branch_id"], trial)
            check(report["counts"], [dict(table="t", inserts=0, updates=1, deletes=0)])
            check(main.execute("SELECT v FROM t WHERE k=2").fetchone(), ("two",))
            body = dict(source_version=report["source_version"], target_version=report["target_version"])
            path = prefix + f"/reviews/{report['review_id']}/approve"
            def race(i):
                import http.client
                import socket
                with closing(http.client.HTTPConnection("localhost", timeout=5)) as conn:
                    conn.sock = socket.socket(socket.AF_UNIX)
                    conn.sock.settimeout(5)
                    conn.sock.connect(os.environ["ZEROLITH_ADMIN_SOCKET"])
                    conn.request("POST", path, json.dumps(dict(body, request_id=str(i))), {"Content-Type": "application/json"})
                    reply = conn.getresponse()
                    return reply.status, json.loads(reply.read())
            with ThreadPoolExecutor(2) as workers:
                results = sorted(workers.map(race, range(2)))
            check([s for s, _ in results], [200, 409])
            winner = results[0][1]
            check(cli("budget", "show", "postgres")["spent"]["rows"], 1)
            approved = cli("branch", "origin", "main", "--table", "t", "--key", "[2]")
            check(approved["review_id"], report["review_id"])
            check(approved["original"]["branch_id"], trial)
            check(approved["original"]["version"], report["source_version"])
            # This server has no checkpoint, so its runs exist only in the WAL.
            retained = cli("status", "--retention")
            check([retained[k] for k in ("physical_bytes", "reclaimable_bytes", "reclaimed_bytes")], [0, 0, 0])
            check(retained["encoded_estimate"] > 0, True)
            check(retained["recovery"], dict(wal_bytes=(data / "db.v2/log2-0/wal.v2").stat().st_size, checkpoint_bytes=0))
            check({r["referenced_bytes"] for r in retained["roots"]}, {0})
            main.execute("BEGIN")
            main.execute("UPDATE t SET v='lost' WHERE k=1")
            proc.kill()
            main.close()
            check(proc.wait(), -signal.SIGKILL)
    with local["running"](exe, data, port) as (_, main):
        check(api("POST", path, 200, dict(body, request_id=winner["request_id"])), winner)
        check(cli("transaction", "show", tx)["status"], "committed")
        check(main.execute("SELECT * FROM t ORDER BY k").fetchall(), [(1, "target"), (2, "source")])
        budget = cli("budget", "show", "postgres")
        check((budget["reserved"]["rows"], budget["spent"]["rows"]), (0, 1))
        # Logical v2 update with one bigint key and a six-byte text value.
        cost = 2 + 12 + 12 + 1 + 2 + 14 + 12
        check(budget["spent"]["write_bytes"], cost)
        for extra in (-1, 0, 1):
            cli("budget", "set", "postgres", "--write-bytes", str(2 * cost + extra))
            main.execute("BEGIN")
            sql = "UPDATE t SET v='target' WHERE k=1"
            if extra < 0:
                denied(main, sql, "53400")
            else:
                main.execute(sql)
                check(cli("budget", "show", "postgres")["reserved"]["write_bytes"], cost)
            main.execute("ROLLBACK")
        cli("budget", "set", "postgres", "--execution-ms", "0")
        denied(main, "SELECT * FROM t", "53400")
        cli("budget", "set", "postgres", "--execution-ms", "1")
        oversized = ",".join(f"({i},'large')" for i in range(1000, 2000))
        denied(main, "INSERT INTO t VALUES " + oversized, "53400")
        cli("budget", "set", "postgres", "--rows", "1")
        check(main.execute("SELECT * FROM t ORDER BY k").fetchall(), [(1, "target"), (2, "source")])


def more_cases(exe, root):
    local["configure"](root)
    port = local["free_port"]()
    data, state = root / "db", root / "state"
    for directory in data, state:
        directory.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))
    login = runpy.run_path(str(Path(__file__).with_name("local_portable.py")))["login"]
    with local["running"](exe, data, port) as (proc, main):
        prefix = "/v1/databases/" + api("GET", "/v1/context", 200)["database"]
        workspace["sql"](port, "main", "CREATE TABLE t(k bigint PRIMARY KEY, v text); INSERT INTO t VALUES (1,'base')",
                         "CREATE TABLE\nINSERT 0 1\n")
        source = cli("branch", "create", "trial", "--from", "main")["id"]
        with closing(psycopg.connect(workspace["dsn"](port, "trial"), autocommit=True)) as branch:
            branch.execute("CREATE TABLE fresh(k bigint PRIMARY KEY, n bigint)")
            branch.execute("INSERT INTO fresh VALUES (1,3)")
            branch.execute("CREATE INDEX by_n ON fresh(n)")
            branch.execute("ALTER TABLE t ADD COLUMN more text")
            branch.execute("CREATE INDEX by_v ON t(v)")
            branch.execute("INSERT INTO t VALUES (2,'new','detail')")
            main.execute("INSERT INTO t VALUES (3,'other')")
            main.execute("CREATE TABLE separate(k bigint PRIMARY KEY)")
            blocked = api("POST", prefix + "/reviews", 201, dict(request_id="blocked", source_branch_id=source, target_branch_id=0,
                checks=["SELECT NOT EXISTS (SELECT 1 FROM t WHERE k = 3)"]))
            check(blocked["status"], "blocked")
            report = cli("review", "create", "trial", "--into", "main")
            check(report["status"], "ready")
            invocation = ("review", "approve", str(report["review_id"]), "--source-version", str(report["source_version"]),
                          "--target-version", str(report["target_version"]), "--request-id", "publish")
            accepted = cli(*invocation)
            check(cli(*invocation), accepted)
            check(main.execute("SELECT * FROM t ORDER BY k").fetchall(), [(1, "base", None), (2, "new", "detail"), (3, "other", None)])
            check(main.execute("SELECT k FROM fresh WHERE n=3").fetchall(), [(1,)])
            main.execute("INSERT INTO t VALUES (4,'next',NULL)")
            check(main.execute("SELECT k FROM t WHERE v='new'").fetchall(), [(2,)])
        grant = cli("access", "grant", "--branch", "main", "--principal", "agent", "--sql-role", "writer",
                    "--rights", "connect,read,write", "--run-id", "r1")
        cred = api("POST", prefix + "/credentials", 201,
                   dict(request_id="login", grant_id=grant["id"], ttl_seconds=600, run_id="r1"))
        with closing(login(port, "main", cred)) as agent:
            cli("budget", "set", "agent", "--rows", "2", "--execution-ms", "200")
            agent.execute("UPDATE t SET v='worker' WHERE k=1")
            origin = cli("branch", "origin", "main", "--table", "t", "--key", '{"k":1}')
            check((origin["principal"], origin["run"]), ("agent", "r1"))
            main.execute("BEGIN")
            main.execute("UPDATE t SET v='lock' WHERE k=1")
            denied(agent, "UPDATE t SET v='denied' WHERE k=1", "53400")
            main.execute("ROLLBACK")
            check(cli("budget", "show", "agent")["spent"]["execution_ms"], 200)
            cli("budget", "set", "agent", "--execution-ms", "199", error="conflict")
        # Crash with an outstanding time grant. It must be counted once
        # even though the waiter never reaches a normal release.
        cli("budget", "set", "agent", "--execution-ms", "5000")
        main.execute("BEGIN")
        main.execute("UPDATE t SET v='holder' WHERE k=1")
        with closing(login(port, "main", cred)) as waiter:
            waiter.pgconn.send_query(b"UPDATE t SET v='lost' WHERE k=1")
            check(waiter.pgconn.flush(), 0)
            deadline = time.monotonic() + 5
            while True:
                before = cli("budget", "show", "agent")
                if before["reserved"]["execution_ms"] > 0:
                    break
                if time.monotonic() > deadline:
                    raise TimeoutError("no outstanding time grant")
            proc.kill()
            proc.wait()
    with local["running"](exe, data, port):
        recovered = cli("budget", "show", "agent")
        check(recovered["reserved"]["execution_ms"], 0)
        check(recovered["spent"]["execution_ms"] >=
              before["spent"]["execution_ms"] + before["reserved"]["execution_ms"], True)
        check(cli("budget", "show", "agent"), recovered)
        check(cli(*invocation), accepted)


def directories(root):
    local["configure"](root)
    data, state = root / "db", root / "state"
    for directory in data, state:
        directory.mkdir(mode=0o700)
    os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(state))
    return data, local["free_port"]()


def extended(conn, sql):
    result = conn.pgconn.exec_params(sql, [])
    return (result.command_status or b"").decode() or result.error_field(67).decode()


def time_limits(exe, root):
    data, port = directories(root)
    shim, offset = root / "clock.so", root / "offset"
    source = Path(__file__).with_name("postgres") / "offset_clock.c"
    subprocess.run([os.environ["BLOOD_CC"], "-shared", "-fPIC", source, "-o", shim], check=True)
    offset.write_text("0")

    def limit(*args):
        return cli("budget", "set", "postgres", *map(str, args))

    def spent():
        return cli("budget", "show", "postgres")["spent"]["execution_ms"]

    with local["running"](exe, data, port, LD_PRELOAD=str(shim), TEST_CLOCK_OFFSET=str(offset)) as (proc, main), \
            closing(psycopg.connect(workspace["dsn"](port, "main"), autocommit=True)) as peer:
        main.execute("CREATE TABLE t(k bigint PRIMARY KEY, v text)")
        main.execute("INSERT INTO t VALUES (1,'a')")

        def blocked_update(change):
            replies = []

            def update():
                try:
                    replies.append(peer.execute("UPDATE t SET v='waiter' WHERE k=1").statusmessage)
                except psycopg.Error as error:
                    replies.append(error.sqlstate)

            main.execute("BEGIN")
            main.execute("UPDATE t SET v='holder' WHERE k=1")
            waiter = Thread(target=update)
            waiter.start()
            time.sleep(0.2)
            change()
            check((waiter.is_alive(), proc.poll()), (True, None))
            main.execute("ROLLBACK")
            waiter.join(10)
            return replies

        # The wall clock steps back during a metered lock wait. Monotonic
        # accounting continues and neither session is disconnected.
        limit("--execution-ms", 100000)

        def step():
            offset.write_text("-2")
            time.sleep(0.4)
            offset.write_text("0")
            time.sleep(0.1)

        before = spent()
        check(blocked_update(step), ["UPDATE 1"])
        check(600 <= spent() - before < 5000, True)

        # Rolling back stays possible while the clock is behind.
        main.execute("BEGIN")
        tx = main.execute("SELECT zerolith.track_transaction()").fetchone()[0]
        offset.write_text("-2")
        main.execute("ROLLBACK")
        check(cli("transaction", "show", tx)["status"], "aborted")
        offset.write_text("0")

        # Raising or removing a limit applies to the statement now waiting.
        for edit in (["--execution-ms", 100000], []):
            limit("--execution-ms", spent() + 400)
            check(blocked_update(lambda: (limit(*edit), time.sleep(0.6))), ["UPDATE 1"])
        limit("--execution-ms", spent() + 200)
        try:
            blocked_update(lambda: time.sleep(0.5))
        except AssertionError as error:
            check(error.args, (((False, None), (True, None)),))
            main.execute("ROLLBACK")
        else:
            raise AssertionError("an exhausted waiter kept its statement")

        # Exhaustion refuses work but not discarding it, in either protocol.
        for run in (lambda c, s: extended(c, s), lambda c, s: (c.pgconn.exec_(s).command_status or b"").decode()):
            limit()
            with closing(psycopg.connect(workspace["dsn"](port, "main"), autocommit=True)) as conn:
                for sql in (b"BEGIN", b"SAVEPOINT s", b"UPDATE t SET v='x' WHERE k=1"):
                    run(conn, sql)
                limit("--execution-ms", spent())
                check(extended(conn, b"SELECT * FROM t"), "53400")
                check(conn.info.transaction_status.name, "INERROR")
                check(run(conn, b"ROLLBACK TO s"), "ROLLBACK")
                check(conn.info.transaction_status.name, "INTRANS")
                check(extended(conn, b"COMMIT"), "53400")
                check(run(conn, b"ROLLBACK"), "ROLLBACK")
                check(conn.info.transaction_status.name, "IDLE")

        # Metered reads leave no version behind and share durable grants.
        limit("--execution-ms", 1000000)
        log = data / "db.v2/log2-0/wal.v2"
        version, size, start = cli("status", "--retention")["version"], log.stat().st_size, spent()
        for _ in range(500):
            main.execute("SELECT * FROM t WHERE k=1")
        total = spent()
        check(total - start >= 500, True)
        check(cli("status", "--retention")["version"], version)
        check(log.stat().st_size - size < 500 * 40, True)
        check(cli("budget", "show", "postgres")["reserved"]["execution_ms"], 0)
        local["stop"](proc, main, signal.SIGTERM)
    with local["running"](exe, data, port):
        check((spent(), cli("status", "--retention")["version"]), (total, version))


def review_reports(exe, root):
    data, port = directories(root)

    def review(source, status):
        report = cli("review", "create", source, "--into", "main")
        check(report["status"], status)
        return report

    def approve(report):
        return cli("review", "approve", str(report["review_id"]), "--source-version", str(report["source_version"]),
                   "--target-version", str(report["target_version"]))

    def show(report):
        return cli("review", "show", str(report["review_id"]))

    with local["running"](exe, data, port) as (_, main):
        main.execute("CREATE TABLE t(k bigint PRIMARY KEY, v text)")
        main.execute("INSERT INTO t VALUES (1,'one'),(2,'two'),(3,'three')")
        main.execute("CREATE INDEX old ON t(v)")
        cli("branch", "create", "trial", "--from", "main", "--ttl", "6")
        with closing(psycopg.connect(workspace["dsn"](port, "trial"), autocommit=True)) as trial:
            for sql in ["CREATE TABLE fresh(k bigint PRIMARY KEY, n bigint)", "CREATE INDEX by_n ON fresh(n)",
                        "INSERT INTO fresh VALUES (1,10)", "ALTER TABLE t ADD COLUMN w text", "CREATE INDEX by_v ON t(v)",
                        "DROP INDEX old", "UPDATE t SET v='ONE' WHERE k=1"]:
                trial.execute(sql)
            first = review("trial", "ready")
            key = dict(name="k", type="bigint", constraint="primary_key")
            text = dict(name="v", type="text", constraint="nullable")
            before = dict(primary_key="t_pkey", columns=[key, text], indexes=[dict(name="old", column="v")])
            after = dict(primary_key="t_pkey", columns=[key, text, dict(text, name="w")], indexes=[dict(name="by_v", column="v")])
            fresh = dict(primary_key="fresh_pkey", columns=[key, dict(name="n", type="bigint", constraint="nullable")],
                         indexes=[dict(name="by_n", column="n")])
            check(first["schema"], [dict(table="t", before=before, after=after), dict(table="fresh", before=None, after=fresh)])
            check(first["locks"], [dict(table="t", mode="ACCESS EXCLUSIVE"), dict(table="t", mode="SHARE"),
                                   dict(table="t", mode="ROW EXCLUSIVE"), dict(table="fresh", mode="ACCESS EXCLUSIVE"),
                                   dict(table="fresh", mode="SHARE"), dict(table="fresh", mode="ROW EXCLUSIVE")])
            check((first["conflicts"], first["state"], show(first)), ([], "open", first))
            other = review("trial", "ready")
            cli("review", "close", str(other["review_id"]))
            check(show(other), dict(other, state="closed"))
            approve(first)
            check(show(first), dict(first, state="approved"))

            # The approved definitions already match. Only later work remains.
            check(review("trial", "empty")["effects"], [])
            trial.execute("INSERT INTO fresh VALUES (2,20)")
            trial.execute("INSERT INTO t VALUES (4,'four','w')")
            main.execute("INSERT INTO fresh VALUES (9,90)")
            second = review("trial", "ready")
            check(second["effects"], [["insert", "t", [4, "four", "w"]], ["insert", "fresh", [2, 20]]])
            check((second["schema"], second["locks"]), ([], [dict(table="t", mode="ROW EXCLUSIVE"), dict(table="fresh", mode="ROW EXCLUSIVE")]))
            approve(second)
            check(main.execute("SELECT k FROM fresh WHERE n=20").fetchall(), [(2,)])
            check(main.execute("SELECT * FROM fresh ORDER BY k").fetchall(), [(1, 10), (2, 20), (9, 90)])

            # Changed rows and a changed definition still conflict.
            main.execute("UPDATE fresh SET n=21 WHERE k=2")
            main.execute("UPDATE t SET v='main' WHERE k=2")
            main.execute("DELETE FROM t WHERE k=3")
            trial.execute("UPDATE t SET v='trial' WHERE k=2")
            trial.execute("UPDATE t SET v='trial' WHERE k=3")
            blocked = review("trial", "blocked")
            check([(c["table"], c["kind"], c["key"]) for c in blocked["conflicts"]],
                  [("t", "update_update", [2]), ("t", "update_delete", [3]), ("fresh", "insert_insert", [2])])
            main.execute("ALTER TABLE fresh ADD COLUMN extra text")
            changed = [c for c in review("trial", "blocked")["conflicts"] if c["kind"] == "definition"]
            check([(c["reason"], c["relation"], len(c["source"]["columns"]), len(c["target"]["columns"])) for c in changed],
                  [("relation_conflict", "fresh", 2, 3)])

        # A name alone never joins two creations. Equal contents are final.
        cli("branch", "create", "peer", "--from", "main")
        with closing(psycopg.connect(workspace["dsn"](port, "peer"), autocommit=True)) as peer:
            for conn in main, peer:
                conn.execute("CREATE TABLE twin(k bigint PRIMARY KEY)")
                conn.execute("INSERT INTO twin VALUES (1)")
                conn.execute("CREATE INDEX twin_k ON twin(k)")
            review("peer", "empty")
            peer.execute("INSERT INTO twin VALUES (2)")
            check([c["kind"] for c in review("peer", "blocked")["conflicts"]], ["definition"])
        while time.time() < first["expires_at"] + 1:
            time.sleep(0.1)
        for report in first, other:
            cli("review", "show", str(report["review_id"]), error="expired")


if __name__ == "__main__":
    for case in time_limits, review_reports:
        with tempfile.TemporaryDirectory() as directory:
            case(sys.argv[1], Path(directory))
    with tempfile.TemporaryDirectory() as directory:
        scenario(sys.argv[1], Path(directory))
    with tempfile.TemporaryDirectory() as directory:
        more_cases(sys.argv[1], Path(directory))
