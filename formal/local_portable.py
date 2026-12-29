"""Move one historical SQL image between unrelated release processes."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import subprocess
import sys
import tempfile

import psycopg

workspace = runpy.run_path(str(Path(__file__).with_name("local_workspace.py")))
local, api, cli, sql, catalog, check = (workspace[key] for key in ("local", "api", "cli", "sql", "catalog", "check"))


def login(port, name, credential):
    return psycopg.connect(host=local["HOST"], port=port, user=credential["username"],
                           password=credential["password"], sslmode="disable", connect_timeout=4,
                           dbname=name, autocommit=True)


def source(exe, root, output):
    local["configure"](root)
    port = local["free_port"]()
    seed, _, edits = workspace["diffs"]["CASES"]["demo"]
    with local["running"](exe, root / "db", port) as (proc, admin):
        db = api("GET", "/v1/context", 200)["database"]
        sql(port, "main", seed, "CREATE TABLE\nCREATE INDEX\nINSERT 0 2\n")
        template = str(catalog()["main"]["head"])
        for customer in ("A", "B"):
            cli("branch", "create", customer, "--from-template", "main", "--at", template)
        child = cli("branch", "create", "A/staging", "--from", "A")["id"]
        cli("branch", "create", "B/staging", "--from", "B")
        sql(port, "B/staging", "UPDATE items SET label='other' WHERE id=2", "UPDATE 1\n")
        sql(port, "A/staging", edits[0], "ALTER TABLE\nDELETE 1\nUPDATE 1\n")
        grant = cli("access", "grant", "--branch", "A/staging", "--principal", "dev", "--sql-role", "reader",
                    "--rights", "connect,read")
        credential = api("POST", f"/v1/databases/{db}/credentials", 201,
                         dict(request_id="old-login", grant_id=grant["id"], ttl_seconds=600))
        with closing(login(port, "A/staging", credential)) as reader:
            check(reader.execute("SELECT id FROM items").fetchall(), [(2,)])
        cut = next(row["head"] for row in cli("branch", "list")["branches"] if row["id"] == child)
        sql(port, "A/staging", "SELECT * FROM items ORDER BY id", "2|child|\n")
        sql(port, "B/staging", "SELECT * FROM items ORDER BY id", "1|base\n2|other\n")
        sql(port, "A/staging", "UPDATE items SET label='later'; CREATE TABLE later_table(k bigint)",
            "UPDATE 1\nCREATE TABLE\n")
        cmd = ("branch", "export", "A/staging", "--at", str(cut), "--output")
        result = cli(*cmd, output)
        key = result["request_id"]
        check((result["operation"], result["id"], result["source_cut"]), ("export", child, cut))
        check(result["sha256"], sha256(output.read_bytes()).hexdigest())
        check(output.stat().st_mode & 0o777, 0o600)
        check("artifact" in result, False)
        path = f"/v1/databases/{db}/exports"
        check(api("POST", path, 409, dict(request_id=key, branch_id=child, version=cut+1))["code"], "conflict")
        check(api("POST", path, 410, dict(request_id="future", branch_id=child, version=cut+1000))["code"],
              "unavailable_version")
        blocked = root / "occupied"
        blocked.write_bytes(b"untouched")
        cli(*cmd, blocked, error="delivery_failed")
        check(blocked.read_bytes(), b"untouched")
        cli("branch", "drop", "A/staging")
        cli("branch", "create", "A/staging", "--from", "A")
        local["stop"](proc, admin, signal.SIGKILL)
    with local["running"](exe, root / "db", port) as (proc, admin):
        sql(port, "A/staging", "SELECT * FROM items ORDER BY id", "1|base\n2|keep\n")
        sql(port, "B/staging", "SELECT * FROM items ORDER BY id", "1|base\n2|other\n")
        check(cli("request", "show", key), result)
        check(cli(*cmd, root / "retry", "--request-id", key), result)
        check((root / "retry").exists(), False)
        local["stop"](proc, admin, signal.SIGTERM)
    return db, result["sha256"], credential


def lost_reply(body, interrupted=False):
    # Wait for the committed status, then discard the entire response body.
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(10)
        sock.connect(os.environ["ZEROLITH_ADMIN_SOCKET"])
        payload = json.dumps(body).encode()
        sock.sendall(b"POST /v1/imports HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                     b"Content-Length: %d\r\n\r\n" % len(payload) + payload)
        with sock.makefile("rb") as stream:
            if interrupted:
                check(stream.read(), b"")
            else:
                check(stream.readline().split()[:2], [b"HTTP/1.1", b"201"])


def install(exe, root, output, digest, original, credential):
    local["configure"](root)
    store = root / "databases"
    store.mkdir(mode=0o700)
    os.environ["ZEROLITH_DATABASES_DIR"] = str(store)
    port = local["free_port"]()
    cmd = ("branch", "import", "copy", "--input", output, "--admin", "postgres", "--sha256", digest)
    request = dict(request_id="move", name="copy", admin="postgres", sha256=digest, artifact=output.read_bytes().hex())
    lookup = "/v1/requests/move"
    shim = root / "interrupt.so"
    subprocess.run([os.environ["BLOOD_CC"], "-shared", "-fPIC", Path(__file__).with_name("portable_publish.c"),
                    "-o", shim], check=True)
    with local["running"](exe, root / "operator-db", port, LD_PRELOAD=str(shim)) as (proc, admin):
        lost_reply(request, interrupted=True)
        check(proc.wait(timeout=10), -signal.SIGKILL)
        check(len(list(store.glob(".stage-*/decision"))), 1)
        check(list(store.glob("import-*")), [])
    with local["running"](exe, root / "operator-db", port) as (proc, admin):
        api("GET", lookup, 404)
        operator = api("GET", "/v1/context", 200)["database"]
        damaged = output.read_bytes()[:-1]
        for changes in [dict(sha256="0"*64), dict(artifact=damaged.hex(), sha256=sha256(damaged).hexdigest()),
                        dict(admin=""), dict(name="../outside")]:
            check(api("POST", "/v1/imports", 400, request | changes)["code"], "invalid")
            api("GET", lookup, 404)
        lost_reply(request)
        local["stop"](proc, admin, signal.SIGKILL)
    with local["running"](exe, root / "operator-db", port) as (proc, admin):
        saved = api("GET", lookup, 200)
        check((saved["operation"], saved["name"], saved["admin"], saved["version"], saved["sha256"]),
              ("import", "copy", "postgres", 1, digest))
        check(saved["database"] in (original, operator), False)
        moved = output.rename(root / "moved")
        check(cli("request", "show", "move"), saved)
        fork = cli("branch", "create", "trial", "--from", "id:0", "--request-id", "move")
        check(cli("request", "show", "move"), fork)
        check(cli("request", "show", "move", "--operator"), saved)
        moved.rename(output)
        for _ in range(2):
            check(cli(*cmd, "--request-id", "move"), saved)
        api("POST", "/v1/imports", 409, request | dict(name="changed"))
        api("POST", "/v1/imports", 409, request | dict(artifact=damaged.hex(), sha256=sha256(damaged).hexdigest()))
        denied = cli(*cmd, "--request-id", "occupied", error="conflict")
        check(api("GET", "/v1/requests/occupied", 409), denied)
        check(cli("request", "show", "occupied", error="conflict"), denied)
        check(cli("request", "show", "occupied", "--operator", error="conflict"), denied)
        long_id = "x"*17000
        check(api("POST", "/v1/imports", 409, request | dict(request_id=long_id)),
              api("GET", "/v1/requests/" + long_id, 409))
        local["stop"](proc, admin, signal.SIGKILL)
    data = Path(saved["data_dir"])
    check(data.resolve().is_relative_to(store), True)
    for attempt in range(2):
        with local["running"](exe, data, port) as (proc, admin):
            check(api("GET", "/v1/context", 200)["database"], saved["database"])
            check(api("GET", lookup, 200), saved)
            if not attempt:
                check(cli("request", "show", "move"), saved)
                absent = cli("branch", "drop", "id:999999", "--request-id", "move", error="not_found")
                check(cli("request", "show", "move", error="not_found"), absent)
            else:
                check(cli("request", "show", "move", error="not_found")["code"], "not_found")
            check(cli("request", "show", "move", "--operator"), saved)
            check(cli("request", "show", "occupied", error="conflict"), denied)
            check(cli(*cmd, "--request-id", "occupied", error="conflict"), denied)
            check(list(catalog()), ["main"])
            cli("request", "show", "old-login", error="not_found")
            try:
                old = login(port, "main", credential)
            except psycopg.OperationalError as error:
                check("authentication failed" in str(error), True)
            else:
                old.close()
                raise AssertionError("imported source credential")
            check(catalog()["main"]["protected"], True)
            sql(port, "main", "SELECT * FROM items ORDER BY id", "2|child|\n" + ("3|new|\n" if attempt else ""))
            sql(port, "main", "SELECT id FROM items WHERE label='child'", "2\n")
            sql(port, "main", "SELECT id FROM items WHERE label='later'", "")
            duplicate = "INSERT INTO items VALUES (2,'duplicate',NULL)"
            check(workspace["client"]["psql"](workspace["dsn"](port, "main"), duplicate),
                  (1, b"", b"ERROR:  23505\n"))
            local["query"](admin, duplicate, [dict(error="23505", schema_name="public", table_name="items",
                                                   constraint_name="items_pkey")])
            local["query"](admin, "INSERT INTO items VALUES (4,NULL,NULL)",
                           [dict(error="23502", schema_name="public", table_name="items", column_name="label")])
            if not attempt:
                sql(port, "main", "CREATE TABLE later_table(k bigint); INSERT INTO items VALUES (3,'new',NULL)",
                    "CREATE TABLE\nINSERT 0 1\n")
            local["stop"](proc, admin, signal.SIGKILL)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "state").mkdir(mode=0o700)
        os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "admin.sock"), ZEROLITH_STATE_DIR=str(root / "state"))
        output = root / "view"
        with tempfile.TemporaryDirectory(dir=root) as src:
            original, digest, credential = source(sys.argv[1], Path(src), output)
        check(Path(src).exists(), False)
        install(sys.argv[1], root, output, digest, original, credential)
    print("Portable SQL: historical export, independent import, lost reply, restart and overwrite refusal checked.")
