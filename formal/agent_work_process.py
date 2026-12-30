"""Exercise the agent controls through the release socket and SQL server."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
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
        used = cli("budget", "show", "postgres")["spent"]["execution_ms"]
        cli("budget", "set", "postgres", "--execution-ms", str(used + 5))
        stream = b"".join(f"{i}\tlarge\n".encode() for i in range(1000, 61000)) + b"1\t2\t3\n"
        try:
            with main.cursor().copy("COPY t FROM STDIN") as copy:
                copy.write(stream)
        except psycopg.Error as exc:
            check(exc.sqlstate, "53400")
        else:
            raise AssertionError("expected COPY execution limit 53400")
        check(cli("budget", "show", "postgres")["spent"]["execution_ms"], used + 5)
        used = cli("budget", "show", "postgres")["spent"]["execution_ms"]
        cli("budget", "set", "postgres", "--execution-ms", str(used + 20))
        main.execute("BEGIN")
        with main.cursor().copy("COPY t FROM STDIN") as copy:
            for i in range(1000, 1050):
                copy.write(f"{i}\tsmall\n".encode())
        main.execute("ROLLBACK")
        check(cli("budget", "show", "postgres")["spent"]["execution_ms"] < used + 20, True)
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


def simple(conn, sql):
    result = conn.pgconn.exec_(sql)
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
        for run in extended, simple:
            limit()
            with closing(psycopg.connect(workspace["dsn"](port, "main"), autocommit=True)) as conn:
                for sql in (b"BEGIN", b"SAVEPOINT s", b"UPDATE t SET v='x' WHERE k=1"):
                    run(conn, sql)
                limit("--execution-ms", spent())
                check(extended(conn, b"SELECT * FROM t"), "53400")
                check(conn.info.transaction_status.name, "INERROR")
                check(run(conn, b"ROLLBACK TO s"), "ROLLBACK")
                check(conn.info.transaction_status.name, "INTRANS")
                # COMMIT publishes work, so exhaustion refuses it. That fails
                # the transaction, and the next COMMIT can only roll it back.
                check(run(conn, b"COMMIT"), "53400")
                check(conn.info.transaction_status.name, "INERROR")
                check(run(conn, b"COMMIT"), "ROLLBACK")
                check(conn.info.transaction_status.name, "IDLE")
                check(run(conn, b"COMMIT"), "53400")
        limit()
        check(main.execute("SELECT * FROM t").fetchall(), [(1, "waiter")])

        # Parse, Bind and Describe can also wait for a table lock.
        describe = lambda pg: pg.send_describe_prepared(b"x")
        for send in lambda pg: pg.send_prepare(b"y", b"SELECT * FROM t"), lambda pg: pg.send_query_prepared(b"x", []), describe:
            limit()
            # psycopg follows DDL on a session with cached plans by DEALLOCATE,
            # which this build does not support. Take the lock elsewhere.
            with closing(psycopg.connect(workspace["dsn"](port, "main"), autocommit=True)) as holder, \
                    closing(psycopg.connect(workspace["dsn"](port, "main"), autocommit=True)) as conn:
                conn.pgconn.prepare(b"x", b"SELECT * FROM t")
                holder.execute("BEGIN")
                holder.execute("ALTER TABLE t ADD COLUMN w text")
                before = spent()
                limit("--execution-ms", before + 200)
                send(conn.pgconn)
                conn.pgconn.flush()
                deadline = time.monotonic() + 5
                while conn.pgconn.is_busy():
                    if time.monotonic() > deadline:
                        raise TimeoutError("unmetered extended lock wait")
                    time.sleep(0.01)
                    conn.pgconn.consume_input()
                check(conn.pgconn.get_result().error_field(67), b"53400")
                check(spent(), before + 200)
                # With nothing left, a wait ends at once on a live connection.
                while conn.pgconn.get_result():
                    pass
                result = conn.pgconn.describe_prepared(b"x") if send is describe else conn.pgconn.exec_prepared(b"x", [])
                check(result.error_field(67), b"53400")
                check(conn.info.transaction_status.name, "IDLE")
                holder.execute("ROLLBACK")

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
            check(second["effects"], [["insert", "fresh", [2, 20]], ["insert", "t", [4, "four", "w"]]])
            check((second["schema"], second["locks"]), ([], [dict(table="fresh", mode="ROW EXCLUSIVE"), dict(table="t", mode="ROW EXCLUSIVE")]))
            approve(second)
            check(main.execute("SELECT k FROM fresh WHERE n=20").fetchall(), [(2,)])
            check(main.execute("SELECT * FROM fresh ORDER BY k").fetchall(), [(1, 10), (2, 20), (9, 90)])

            # Edits on both sides since the approval still conflict.
            main.execute("UPDATE fresh SET n=21 WHERE k=2")
            main.execute("UPDATE t SET v='main' WHERE k=2")
            main.execute("DELETE FROM t WHERE k=3")
            trial.execute("UPDATE t SET v='trial' WHERE k=2")
            trial.execute("UPDATE t SET v='trial' WHERE k=3")
            trial.execute("UPDATE fresh SET n=22 WHERE k=2")
            blocked = review("trial", "blocked")
            check([(c["table"], c["kind"], c["key"]) for c in blocked["conflicts"]],
                  [("fresh", "update_update", [2]), ("t", "update_update", [2]), ("t", "update_delete", [3])])
            main.execute("ALTER TABLE fresh ADD COLUMN extra text")
            check([c for c in review("trial", "blocked")["conflicts"] if c["kind"] == "definition"], [])
            trial.execute("ALTER TABLE fresh ADD COLUMN other bigint")
            changed = [c for c in review("trial", "blocked")["conflicts"] if c["kind"] == "definition"]
            check([(c["reason"], c["relation"], len(c["source"]["columns"]), len(c["target"]["columns"])) for c in changed],
                  [("schema_conflict", "fresh", 3, 3)])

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


def repeated_reviews(exe, root):
    data, port = directories(root)

    def review(source, target, effects, conflicts=()):
        report = cli("review", "create", source, "--into", target)
        check(report["effects"], effects)
        check([(c["table"], c["kind"], c["key"]) for c in report["conflicts"]], list(conflicts))
        check(report["status"], "blocked" if conflicts else "ready" if effects else "empty")
        return report

    def publish(source, target):
        report = cli("review", "create", source, "--into", target)
        check(report["status"], "ready")
        cli("review", "approve", str(report["review_id"]), "--source-version", str(report["source_version"]),
            "--target-version", str(report["target_version"]))

    def creator(branch):
        return cli("branch", "origin", branch, "--table", "fresh", "--key", "1")["original"]

    def connect(name):
        return psycopg.connect(workspace["dsn"](port, name), autocommit=True)

    with local["running"](exe, data, port) as (_, main):
        main.execute("CREATE TABLE t(k bigint PRIMARY KEY, v text)")
        main.execute("INSERT INTO t VALUES (1,'one'),(2,'two')")
        cli("branch", "create", "staging", "--from", "main")
        trial_id = cli("branch", "create", "trial", "--from", "staging")["id"]
        with closing(connect("trial")) as trial, closing(connect("staging")) as staging:
            for sql in ["CREATE TABLE fresh(k bigint PRIMARY KEY, n bigint)", "CREATE INDEX by_n ON fresh(n)",
                        "INSERT INTO fresh VALUES (1,10),(2,20),(3,30)", "CREATE INDEX by_v ON t(v)", "UPDATE t SET v='ONE' WHERE k=1"]:
                trial.execute(sql)
            publish("trial", "staging")
            publish("staging", "main")
            # Both hops name the first creation, so any route matches it.
            check(creator("main"), creator("staging"))
            check(creator("main")["branch_id"], trial_id)
            for source, target in ("trial", "staging"), ("staging", "main"), ("trial", "main"), ("main", "trial"):
                review(source, target, [])

            # A second edit or deletion of approved rows is an ordinary change.
            trial.execute("UPDATE fresh SET n=11 WHERE k=1")
            trial.execute("DELETE FROM fresh WHERE k=2")
            trial.execute("UPDATE t SET v='uno' WHERE k=1")
            edits = [["update", "fresh", [1, 10], [1, 11]], ["delete", "fresh", [2, 20]], ["update", "t", [1, "ONE"], [1, "uno"]]]
            review("trial", "main", edits)
            review("trial", "staging", edits)

            # What the target removed or changed after approval stays that way.
            main.execute("DELETE FROM fresh WHERE k=3")
            main.execute("DROP INDEX by_n")
            main.execute("DROP INDEX by_v")
            review("trial", "main", edits)
            main.execute("UPDATE t SET v='main' WHERE k=1")
            review("trial", "main", edits[:2], [("t", "update_update", [1])])
            main.execute("UPDATE t SET v='ONE' WHERE k=1")

            # Columns can follow each other on old and new tables.
            for name in "w", "z":
                trial.execute(f"ALTER TABLE t ADD COLUMN {name} text")
                trial.execute(f"ALTER TABLE fresh ADD COLUMN {name} text")
                publish("trial", "main")
            check(main.execute("SELECT * FROM t ORDER BY k").fetchall(), [(1, "uno", None, None), (2, "two", None, None)])
            check(main.execute("SELECT * FROM fresh").fetchall(), [(1, 11, None, None)])

            # Trial reaches staging directly and staging reaches main. The two
            # latest common versions of staging and main then cross.
            staging.execute("INSERT INTO fresh VALUES (5,50)")
            publish("staging", "main")
            trial.execute("INSERT INTO fresh VALUES (6,60,'w','z')")
            publish("trial", "main")
            publish("trial", "staging")
            main.execute("DELETE FROM fresh WHERE k=5")
            main.execute("DELETE FROM fresh WHERE k=6")
            review("staging", "main", [])
            staging.execute("INSERT INTO fresh VALUES (7,70,NULL,NULL)")
            review("staging", "main", [["insert", "fresh", [7, 70, None, None]]])
            # The crossed versions disagree on a row that both sides settled.
            # Neither is a safe base, so a remaining difference needs a person.
            staging.execute("UPDATE t SET v='staging' WHERE k=2")
            publish("staging", "main")
            trial.execute("UPDATE t SET v='trial' WHERE k=2")
            trial.execute("UPDATE fresh SET n=12 WHERE k=1")
            for conn, name in (staging, "staging"), (main, "main"):
                conn.execute("UPDATE t SET v='trial' WHERE k=2")
                publish("trial", name)
            review("staging", "main", [])
            main.execute("UPDATE t SET v='main' WHERE k=2")
            review("staging", "main", [], [("t", "update_update", [2])])
            main.execute("UPDATE t SET v='trial' WHERE k=2")
            staging.execute("INSERT INTO fresh VALUES (8,80,NULL,NULL)")
            last = [["insert", "fresh", [8, 80, None, None]]]
            review("staging", "main", last)
        cli("branch", "drop", "trial")
        review("staging", "main", last)
    with local["running"](exe, data, port) as (_, main):
        review("staging", "main", last)
        publish("staging", "main")
        check(main.execute("SELECT * FROM fresh ORDER BY k").fetchall(),
              [(1, 12, None, None), (7, 70, None, None), (8, 80, None, None)])


def relational_reviews(exe, root):
    """Reviews over constraints whose effects or violations exist only on the target."""
    data, port = directories(root)

    def review(source, status, reasons=()):
        report = cli("review", "create", source, "--into", "main")
        check((report["status"], sorted({(c["kind"], c["table"], c["relation"]) for c in report["conflicts"]})), (status, sorted(reasons)))
        return report

    def approve(report, *flags, **expected):
        return cli("review", "approve", str(report["review_id"]), "--source-version", str(report["source_version"]),
                   "--target-version", str(report["target_version"]), *flags, **expected)

    def on(name, *statements):
        with closing(psycopg.connect(workspace["dsn"](port, name), autocommit=True)) as conn:
            for statement in statements:
                conn.execute(statement)

    def fork(name):
        cli("branch", "create", name, "--from", "main")

    def rows(conn, table, order="id"):
        return conn.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall()

    with local["running"](exe, data, port) as (_, main):
        for statement in [
            "CREATE TABLE p(id bigint PRIMARY KEY, code text UNIQUE)",
            "CREATE TABLE c(id bigint PRIMARY KEY, parent bigint REFERENCES p(id) ON DELETE CASCADE)",
            "CREATE TABLE g(id bigint PRIMARY KEY, child bigint REFERENCES c(id) ON DELETE SET NULL)",
            "CREATE TABLE d(id bigint PRIMARY KEY, parent bigint DEFAULT 1 REFERENCES p(id) ON DELETE SET DEFAULT)",
            "CREATE TABLE r(id bigint PRIMARY KEY, parent bigint REFERENCES p(id) ON DELETE RESTRICT)",
            "CREATE TABLE n(id bigint PRIMARY KEY, parent bigint REFERENCES p(id))",
            "INSERT INTO p VALUES (1,'one'),(2,'two'),(3,'three'),(4,'four'),(5,'five')",
            "INSERT INTO c VALUES (10,2)"]:
            main.execute(statement)

        # The source deletes a parent without seeing references that only
        # main contains. A review follows actions through several tables.
        fork("cascade")
        on("cascade", "DELETE FROM c WHERE id=10", "DELETE FROM p WHERE id=2")
        for statement in ["INSERT INTO c VALUES (11,2),(12,2),(13,3)", "INSERT INTO g VALUES (20,11),(21,13)", "INSERT INTO d VALUES (30,2),(31,3)"]:
            main.execute(statement)
        before = [rows(main, table) for table in "pcgd"]
        report = review("cascade", "ready")
        check(sorted(map(json.dumps, report["effects"])), sorted(map(json.dumps, [
            ["delete", "c", [10, 2]], ["delete", "p", [2, "two"]],
            ["delete", "c", [11, 2], "c_parent_fkey"], ["delete", "c", [12, 2], "c_parent_fkey"],
            ["update", "g", [20, 11], [20, None], "g_child_fkey"], ["update", "d", [30, 2], [30, 1], "d_parent_fkey"]])))
        check(sorted(report["foreign_key_actions"], key=lambda a: a["table"]), [
            dict(constraint="c_parent_fkey", table="c", event="DELETE", action="CASCADE", rows=2),
            dict(constraint="d_parent_fkey", table="d", event="DELETE", action="SET DEFAULT", rows=1),
            dict(constraint="g_child_fkey", table="g", event="DELETE", action="SET NULL", rows=1)])
        check(sorted((c["table"], c["inserts"], c["updates"], c["deletes"]) for c in report["counts"]),
              [("c", 0, 0, 3), ("d", 0, 1, 0), ("g", 0, 1, 0), ("p", 0, 0, 1)])
        check(report["rows"], 6)
        check({lock["mode"] for lock in report["locks"] if lock["table"] in "cgd"}, {"ROW EXCLUSIVE", "ROW SHARE"} & {lock["mode"] for lock in report["locks"]})
        check([rows(main, table) for table in "pcgd"], before)
        check(cli("review", "show", str(report["review_id"])), report)
        # A target row that arrives after the review makes it stale.
        main.execute("INSERT INTO c VALUES (14,2)")
        approve(report, error="stale_review")
        report = review("cascade", "ready")
        check(report["rows"], 7)
        approve(report)
        check([rows(main, table) for table in "pcgd"], [
            [(1, "one"), (3, "three"), (4, "four"), (5, "five")], [(13, 3)], [(20, None), (21, 13)], [(30, 1), (31, 3)]])
        check(main.execute("SELECT id FROM p WHERE code='two'").fetchall(), [])
        check(review("cascade", "empty")["effects"], [])

        # RESTRICT and NO ACTION keep the target row and block instead.
        for table, kind in [("r", "restrict"), ("n", "foreign_key")]:
            name = f"block-{table}"
            fork(name)
            on(name, "DELETE FROM p WHERE id=4")
            main.execute(f"INSERT INTO {table} VALUES (40,4)")
            report = review(name, "blocked", [(kind, table, f"{table}_parent_fkey")])
            approve(report, error="conflict")
            main.execute(f"DELETE FROM {table}")
            review(name, "ready")

        # Uniqueness and references can break only on the target.
        fork("keys")
        on("keys", "INSERT INTO p VALUES (6,'six')", "INSERT INTO c VALUES (15,5)")
        main.execute("INSERT INTO p VALUES (7,'six')")
        review("keys", "blocked", [("unique", "p", "p_code_key")])
        main.execute("DELETE FROM p WHERE id IN (5,7)")
        review("keys", "blocked", [("foreign_key", "c", "c_parent_fkey")])
        on("keys", "DELETE FROM c WHERE id=15")
        approve(review("keys", "ready"))
        denied(main, "INSERT INTO p VALUES (8,'six')", "23505")

        # Exchange two unique values. Every index entry must survive.
        fork("swap")
        on("swap", "UPDATE p SET code='tmp' WHERE id=1", "UPDATE p SET code='one' WHERE id=3", "UPDATE p SET code='three' WHERE id=1")
        approve(review("swap", "ready"))
        for id, code in [(1, "three"), (3, "one")]:
            check(main.execute("SELECT id FROM p WHERE code=%s", (code,)).fetchall(), [(id,)])
            denied(main, f"INSERT INTO p VALUES (9,'{code}')", "23505")

        # A moved key takes the target's rows along and never deletes them.
        # Keys that change places move once, whatever order the edits had.
        for statement in ["CREATE TABLE kp(id bigint PRIMARY KEY, v text)",
                          "CREATE TABLE kc(id bigint PRIMARY KEY, p bigint REFERENCES kp(id) ON DELETE CASCADE ON UPDATE CASCADE)",
                          "INSERT INTO kp VALUES (1,'a'),(2,'b'),(3,'c')", "INSERT INTO kc VALUES (10,1)"]:
            main.execute(statement)
        fork("moves")
        on("moves", "UPDATE kp SET id=99 WHERE id=1", "UPDATE kp SET id=1 WHERE id=2", "UPDATE kp SET id=2 WHERE id=99",
           "UPDATE kp SET id=5 WHERE id=3")
        main.execute("INSERT INTO kc VALUES (11,1),(12,2),(13,3)")
        report = review("moves", "ready")
        check(report["foreign_key_actions"], [dict(constraint="kc_p_fkey", table="kc", event="UPDATE", action="CASCADE", rows=3)])
        approve(report)
        check(rows(main, "kp"), [(1, "b"), (2, "a"), (5, "c")])
        check(rows(main, "kc"), [(10, 2), (11, 2), (12, 1), (13, 5)])
        # The source still knows the row that it moved before the approval.
        on("moves", "UPDATE kp SET id=6 WHERE id=5")
        main.execute("INSERT INTO kc VALUES (14,5)")
        approve(review("moves", "ready"))
        check(main.execute("SELECT id FROM kc WHERE p=6 ORDER BY id").fetchall(), [(13,), (14,)])
        # NO ACTION has nowhere to move the row.
        main.execute("INSERT INTO n VALUES (41,3)")
        fork("fixed")
        on("fixed", "DELETE FROM n WHERE id=41", "DELETE FROM c WHERE parent=3", "DELETE FROM d WHERE parent=3", "UPDATE p SET id=33 WHERE id=3")
        main.execute("INSERT INTO n VALUES (42,3)")
        report = review("fixed", "blocked", [("foreign_key", "n", "n_parent_fkey")])
        check([action["event"] for action in report["foreign_key_actions"]], ["UPDATE"])
        main.execute("DELETE FROM n")

        # Definitions apply to rows the source never held.
        fork("rules")
        on("rules", "ALTER TABLE p ADD CONSTRAINT short CHECK (code <> 'overlong')", "ALTER TABLE p ADD COLUMN size bigint DEFAULT 5 NOT NULL")
        main.execute("INSERT INTO p VALUES (8,'overlong')")
        review("rules", "blocked", [("check", "p", "short")])
        main.execute("UPDATE p SET code='eight' WHERE id=8")
        report = review("rules", "ready")
        check([c["table"] for c in report["constraints"]], ["p"])
        check(any("short CHECK" in text for text in report["constraints"][0]["added"]), True)
        approve(report)
        check(main.execute("SELECT id, code, size FROM p WHERE id=8").fetchall(), [(8, "eight", 5)])
        denied(main, "INSERT INTO p(id,code) VALUES (9,'overlong')", "23514")
        check(main.execute("INSERT INTO p(id,code) VALUES (9,'nine') RETURNING size").fetchall(), [(5,)])
        check(review("rules", "empty")["effects"], [])

        # A new relation with every kind of definition.
        fork("schema")
        on("schema", "CREATE SCHEMA app", "CREATE DOMAIN positive AS int CHECK (VALUE > 0)",
           "CREATE TABLE app.line(a bigint, b int, parent bigint REFERENCES p(id) ON DELETE CASCADE, live boolean, amount numeric(6,2) CHECK (amount > 0), PRIMARY KEY (a,b))",
           "CREATE UNIQUE INDEX one_live ON app.line(parent) WHERE live", "CREATE VIEW codes AS SELECT code FROM p",
           "INSERT INTO app.line VALUES (1,1,1,true,2.5),(1,2,1,false,NULL)")
        report = review("schema", "ready")
        check([e[0] for e in report["effects"] if e[0].startswith("create")],
              ["create_schema", "create_domain", "create_table", "create_unique_index", "create_view"])
        approve(report)
        check(rows(main, "app.line", "b"), [(1, 1, 1, True, Decimal("2.50")), (1, 2, 1, False, None)])
        check(main.execute("SELECT 3::positive").fetchall(), [(3,)])
        check(main.execute("SELECT code FROM codes ORDER BY code").fetchall()[0], ("eight",))
        for statement, state in [("INSERT INTO app.line VALUES (1,2,NULL,NULL,1)", "23505"), ("INSERT INTO app.line VALUES (2,1,1,true,1)", "23505"),
                                 ("INSERT INTO app.line VALUES (2,1,77,false,1)", "23503"), ("INSERT INTO app.line VALUES (2,1,1,false,0)", "23514")]:
            denied(main, statement, state)
        check(review("schema", "empty")["effects"], [])
        # Later work on the approved relation still compares by its origin.
        on("schema", "UPDATE app.line SET amount=9 WHERE b=2", "DELETE FROM app.line WHERE b=1")
        main.execute("INSERT INTO app.line VALUES (1,3,3,NULL,7)")
        report = review("schema", "ready")
        check(report["effects"], [["delete", "app.line", [1, 1, 1, "t", "2.50"]], ["update", "app.line", [1, 2, 1, "f", None], [1, 2, 1, "f", "9.00"]]])
        approve(report)
        main.execute("UPDATE app.line SET amount=3 WHERE b=2")
        on("schema", "UPDATE app.line SET amount=4 WHERE b=2")
        report = cli("review", "create", "schema", "--into", "main")
        check([(c["table"], c["kind"], c["key"]) for c in report["conflicts"]], [("app.line", "update_update", [1, 2])])

        # Branch positions stay independent. Only consent moves main's.
        main.execute("CREATE TABLE seq(id int GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, v text)")
        main.execute("INSERT INTO seq(v) VALUES ('a')")
        fork("ids")
        on("ids", "INSERT INTO seq(v) VALUES ('b'),('c')", "INSERT INTO seq(v) VALUES ('gone')", "DELETE FROM seq WHERE v='gone'")
        report = review("ids", "ready")
        check(report["identity_advances"], [{"table": "seq", "column": "id", "from": 1, "to": 3}])
        approve(report, error="identity_consent_required")
        check(rows(main, "seq"), [(1, "a")])
        report = review("ids", "ready")
        approve(report, "--allow-identity-advance")
        check(main.execute("INSERT INTO seq(v) VALUES ('d') RETURNING id").fetchall(), [(4,)])
        # A later source value below main's position never moves it back.
        on("ids", "INSERT INTO seq(id,v) VALUES (-5,'low')")
        report = review("ids", "ready")
        check(report["identity_advances"], [])
        approve(report)
        check(main.execute("INSERT INTO seq(v) VALUES ('e') RETURNING id").fetchall(), [(5,)])
        on("ids", "INSERT INTO seq(id,v) VALUES (5,'clash')")
        check([c["kind"] for c in cli("review", "create", "ids", "--into", "main")["conflicts"]], ["insert_insert"])

        # Privileges and policies never change through a data review.
        fork("roles")
        on("roles", "CREATE ROLE helper", "GRANT SELECT ON p TO helper")
        check(review("roles", "blocked")["warnings"], ["unsupported_authorization"])
        # A table that only main removed is not the source's business.
        fork("dropped")
        on("dropped", "INSERT INTO n VALUES (50,1)")
        main.execute("DROP TABLE d")
        approve(review("dropped", "ready"))
        # Rows that only the target contains count against the approver.
        main.execute("INSERT INTO p VALUES (60,'sixty')")
        fork("charged")
        on("charged", "DELETE FROM p WHERE id=60")
        main.execute("INSERT INTO c VALUES (61,60),(62,60)")
        cli("budget", "set", "postgres", "--rows", "2")
        approve(review("charged", "ready"), error="conflict")
        cli("budget", "set", "postgres", "--rows", "3")
        approve(review("charged", "ready"))
        check(cli("budget", "show", "postgres")["spent"]["rows"], 3)
        cli("budget", "set", "postgres", "--rows", "1000")
        final = {table: rows(main, table) for table in ("p", "c", "g", "n", "seq")}
    with local["running"](exe, data, port) as (_, main):
        check({table: rows(main, table) for table in final}, final)
        denied(main, "DELETE FROM p WHERE id=1", "23503")
        main.execute("DELETE FROM c WHERE parent=3")
        main.execute("DELETE FROM p WHERE id=3")
        check(rows(main, "app.line", "b"), [(1, 2, 1, False, Decimal("3.00"))])


if __name__ == "__main__":
    for case in time_limits, review_reports, repeated_reviews, relational_reviews:
        with tempfile.TemporaryDirectory() as directory:
            case(sys.argv[1], Path(directory))
    with tempfile.TemporaryDirectory() as directory:
        scenario(sys.argv[1], Path(directory))
    with tempfile.TemporaryDirectory() as directory:
        more_cases(sys.argv[1], Path(directory))
    print("Agent work: time limits, reviewed publication, budgets, row origins, retention and tracked outcomes checked.")
