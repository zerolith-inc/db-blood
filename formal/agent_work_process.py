"""Exercise the agent controls through the release socket and SQL server."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import runpy
import signal
import sys
import tempfile
import time
from threading import Barrier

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
            check(cli("status", "--retention")["physical_bytes"] > 0, True)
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


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        scenario(sys.argv[1], Path(directory))
    with tempfile.TemporaryDirectory() as directory:
        more_cases(sys.argv[1], Path(directory))
