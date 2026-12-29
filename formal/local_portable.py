"""Move one historical SQL image between unrelated release processes."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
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


def frame(stream):
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        head += stream.read(1) or b"\r\n\r\n"
    return head + stream.read(int(re.search(rb"content-length: (\d+)", head, re.I)[1]))


def killed_cli(exe, root, args, delivered):
    """Kill the CLI at its first send, before or after the server's decision.

    Return the automatic request ID and arguments saved in the private journal.
    """
    state, real = Path(os.environ["ZEROLITH_STATE_DIR"]), os.environ["ZEROLITH_ADMIN_SOCKET"]
    before = set(state.iterdir())
    relay = root / "relay.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.settimeout(10)
        listener.bind(str(relay))
        listener.listen()
        with subprocess.Popen([exe, *args, "--json"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=os.environ | {"ZEROLITH_ADMIN_SOCKET": str(relay)}) as proc:
            try:
                for method in (b"GET", b"POST"):
                    with closing(listener.accept()[0]) as peer, peer.makefile("rb") as stream:
                        request = frame(stream)
                        check(request.split()[0], method)
                        reply = b""
                        if method == b"GET" or delivered:
                            with socket.socket(socket.AF_UNIX) as server:
                                server.settimeout(10)
                                server.connect(real)
                                server.sendall(request)
                                with server.makefile("rb") as answer:
                                    reply = answer.read()
                        if method == b"POST":
                            proc.kill()
                            check(proc.wait(timeout=10), -signal.SIGKILL)
                            check((proc.stdout.read(), proc.stderr.read()), (b"", b""))
                            check(reply.split(b" ", 2)[1:2], [b"201"] if delivered else [])
                        else:
                            peer.sendall(reply)
            finally:
                proc.kill()
    relay.unlink()
    record, = set(state.iterdir()) - before
    check(state.stat().st_mode & 0o777, 0o700)
    return json.loads(re.search(rb'\{"request_id".*?\}', record.read_bytes())[0])


def recover(exe, root, args, saved, delivered):
    intent = killed_cli(exe, root, args, delivered)
    key = intent.pop("request_id")
    check(intent, saved)
    show = ("request", "show", key, "--operator")
    if delivered:
        receipt = cli(*show)
    else:
        check(cli(*show, error="not_found")["retry"], "same_request_id")
        receipt = cli(*args, "--request-id", key)
    for _ in range(2):
        check(cli(*args, "--request-id", key), receipt)
        check(cli(*show), receipt)
        check(cli("request", "show", key), receipt)
    changed = [*args[:2], "changed", *args[3:], "--request-id", key]
    check(cli(*changed, error="conflict")["request_id"], key)
    return receipt


def create(exe, root, output, digest):
    """Provision empty databases beside imports in one operator catalog."""
    port = local["free_port"]()
    store = Path(os.environ["ZEROLITH_DATABASES_DIR"])
    install_args = ("branch", "import", "{}", "--input", str(output), "--admin", "postgres", "--sha256", digest)
    with local["running"](exe, root / "operator-db", port) as (proc, admin):
        made = {}
        for delivered in (False, True):
            name = f"app-{delivered}"
            made[name] = recover(exe, root, ("database", "create", name), dict(name=name), delivered)
            check((made[name]["operation"], made[name]["name"], made[name]["admin"], made[name]["version"], made[name]["main_id"]),
                  ("create", name, "postgres", 0, 0))
            name = f"view-{delivered}"
            args = [name if word == "{}" else word for word in install_args]
            made[name] = recover(exe, root, args, dict(name=name, admin="postgres", sha256=digest), delivered)
            check(made[name]["operation"], "import")
        check(len({row["database"] for row in made.values()}), 4)
        published = {path.name for path in store.iterdir()}
        # Names and request IDs are shared by both kinds of creation.
        taken = [cli("database", "create", name, "--request-id", f"taken-{name}", error="conflict") for name in ("app-True", "copy")]
        imported = [word if word != "{}" else "app-True" for word in install_args]
        taken.append(cli(*imported, "--request-id", "taken-import", error="conflict"))
        key = made["app-True"]["request_id"]
        for path, body in [("/v1/databases", dict(name="app-False")),
                           ("/v1/imports", dict(name="app-True", admin="postgres", sha256=digest, artifact=output.read_bytes().hex()))]:
            check(api("POST", path, 409, dict(body, request_id=key))["code"], "conflict")
        check(api("POST", "/v1/databases", 200, dict(name="app-True", request_id=key)), made["app-True"])
        for body in (dict(name="a/b"), dict(name=""), dict(name="x", admin="other"), {}):
            check(api("POST", "/v1/databases", 400, dict(body, request_id="bad"))["code"], "invalid")
        api("GET", "/v1/requests/bad", 404)
        check(len({path.name for path in store.iterdir()} - published), len(taken))
        local["stop"](proc, admin, signal.SIGKILL)
    with local["running"](exe, root / "operator-db", port) as (proc, admin):
        for receipt in made.values():
            check(cli("request", "show", receipt["request_id"], "--operator"), receipt)
            check(api("GET", "/v1/requests/" + receipt["request_id"], 200), receipt)
        for receipt in taken:
            check(cli("request", "show", receipt["request_id"], "--operator", error="conflict"), receipt)
        local["stop"](proc, admin, signal.SIGTERM)
    fresh = made["app-False"]
    for attempt in range(2):
        with local["running"](exe, Path(fresh["data_dir"]), port) as (proc, admin):
            check(api("GET", "/v1/context", 200)["database"], fresh["database"])
            row, = cli("branch", "list")["branches"]
            check((row["id"], row["name"], row["protected"]), (0, "main", True))
            if not attempt:
                check((row["head"], cli("history")["activity"]), (0, []))
                sql(port, "main", "CREATE TABLE only_here(k bigint)", "CREATE TABLE\n")
            sql(port, "main", "SELECT * FROM only_here", "")
            local["stop"](proc, admin, signal.SIGKILL)
    with local["running"](exe, Path(made["app-True"]["data_dir"]), port) as (proc, admin):
        local["query"](admin, "SELECT * FROM only_here", [dict(error="42P01", statement_position="15")])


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
        check(list(store.glob("database-*")), [])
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


RELATIONAL = [
    "CREATE SCHEMA app",
    "CREATE DOMAIN positive AS int CHECK (VALUE > 0)",
    "CREATE ROLE limited",
    "CREATE TABLE parent(id int GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, code varchar(4) UNIQUE,"
    " label text DEFAULT 'none' NOT NULL)",
    "INSERT INTO parent(id, code, label) VALUES (11, 'a', 'first'), (12, 'b', 'second')",
    "INSERT INTO parent(code, label) VALUES ('c', 'third')",
    "CREATE TABLE child(id bigint PRIMARY KEY, parent int REFERENCES parent(id) ON DELETE CASCADE,"
    " qty int CHECK (qty > 0), total int GENERATED ALWAYS AS (qty * 10) STORED, flag boolean, price numeric(6,2), raw bytea)",
    "INSERT INTO child(id, parent, qty, flag, price, raw) VALUES (1, 11, 2, true, 3.5, '\\x00ff'), (2, 12, 3, NULL, NULL, NULL)",
    "CREATE TABLE app.item(a bigint, b bigint, note text, PRIMARY KEY (a, b))",
    "INSERT INTO app.item VALUES (1, 1, 'one'), (1, 2, 'two')",
    "CREATE UNIQUE INDEX child_live ON child(qty) WHERE flag",
    "CREATE INDEX child_parent ON child(parent) INCLUDE (qty)",
    "CREATE INDEX parent_lower ON parent(lower(label))",
    "CREATE VIEW labels AS SELECT label FROM parent",
    "GRANT SELECT ON parent TO limited",
    "ALTER TABLE parent ENABLE ROW LEVEL SECURITY",
    "CREATE POLICY only_a ON parent TO limited USING (code = 'a')",
]
CONTENTS = [
    ("SELECT id, code, label FROM parent ORDER BY id", [(1, "c", "third"), (11, "a", "first"), (12, "b", "second")]),
    ("SELECT id, parent, qty, total, flag, price::text, raw FROM child ORDER BY id",
     [(1, 11, 2, 20, True, "3.50", b"\0\xff"), (2, 12, 3, 30, None, None, None)]),
    ("SELECT a, b, note FROM app.item ORDER BY b", [(1, 1, "one"), (1, 2, "two")]),
    ("SELECT label FROM labels ORDER BY label", [("first",), ("second",), ("third",)]),
    ("SELECT 5::positive", [(5,)]),
]
REJECTED = [
    ("INSERT INTO parent(id, code) VALUES (50, 'a')", "23505"),
    ("INSERT INTO child(id, parent) VALUES (3, 99)", "23503"),
    ("INSERT INTO child(id, qty) VALUES (3, 0)", "23514"),
    ("INSERT INTO child(id, qty, flag) VALUES (3, 2, true)", "23505"),
    ("INSERT INTO app.item VALUES (1, 2, 'again')", "23505"),
    ("UPDATE parent SET label=NULL", "23502"),
    ("SELECT 0::positive", "23514"),
    ("SET ROLE limited", "22023"),
]


def definitions(conn):
    """Everything a client can read about constraints and indexes."""
    return [conn.execute(query).fetchall() for query in (
        "SELECT conname, contype, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid <> 0 ORDER BY conname",
        "SELECT c.relname, pg_get_indexdef(c.oid) FROM pg_class c WHERE c.relkind = 'i' AND c.oid >= 16384 ORDER BY c.relname",
    )]


def relational(exe, root):
    """Move every stored definition, then masked data with its policy."""
    local["configure"](root)
    port = local["free_port"]()
    store = root / "databases"
    store.mkdir(mode=0o700)
    os.environ["ZEROLITH_DATABASES_DIR"] = str(store)
    raw, safe = root / "raw", root / "safe"
    policy = root / "policy.json"

    def bring(name, image):
        return cli("branch", "import", name, "--input", image, "--admin", "postgres",
                   "--sha256", sha256(image.read_bytes()).hexdigest())

    with local["running"](exe, root / "db", port) as (proc, main):
        for statement in RELATIONAL:
            main.execute(statement)
        expected = definitions(main)
        cli("branch", "export", "main", "--at", str(catalog()["main"]["head"]), "--output", raw)
        oids = dict(main.execute("SELECT relname, oid FROM pg_class WHERE relname IN ('parent', 'child', 'item')").fetchall())
        rules = [dict(table_id=int(oids[table]), column_id=column, type=kind, action="keep") for table, kinds in [
            ("parent", ["integer", "character varying(4)", "text"]),
            ("child", ["bigint", "integer", "integer", "integer", "boolean", "numeric(6,2)", "bytea"]),
            ("item", ["bigint", "bigint", "text"])] for column, kind in enumerate(kinds, 1)]

        def rule(table, column, **change):
            for item in rules:
                if (item["table_id"], item["column_id"]) == (int(oids[table]), column):
                    item.update(change)

        rule("parent", 1, action="synthetic", group="parents")
        rule("parent", 3, action="constant", value="hidden")
        rule("child", 6, action="constant", value="1.25")
        # Masking only the parent key would leave dangling references.
        policy.write_text(json.dumps(dict(columns=rules)))
        mask = ("branch", "mask", "safe", "--from", "main", "--policy", policy)
        cli(*mask, error="invalid")
        rule("child", 2, action="synthetic", group="parents")
        # A masked value still obeys CHECK, UNIQUE and generated columns.
        for column, value in [(3, -1), (4, 7)]:
            saved = dict(next(r for r in rules if (r["table_id"], r["column_id"]) == (int(oids["child"]), column)))
            rule("child", column, action="constant", value=value)
            policy.write_text(json.dumps(dict(columns=rules)))
            cli(*mask, error="invalid")
            rules[:] = [saved if (r["table_id"], r["column_id"]) == (saved["table_id"], saved["column_id"]) else r for r in rules]
        rule("parent", 2, action="constant", value="same")
        policy.write_text(json.dumps(dict(columns=rules)))
        cli(*mask, error="invalid")
        rule("parent", 2, action="null", value=None)
        for item in rules:
            if item.get("value", 0) is None:
                del item["value"]
        policy.write_text(json.dumps(dict(columns=rules, revision="release")))
        masked = cli(*mask)
        cli("branch", "export", "safe", "--at", str(masked["version"]), "--output", safe)
        local["stop"](proc, main, signal.SIGKILL)
        copies = []
    with local["running"](exe, root / "db", port) as (proc, main):
        copies = [bring("raw", raw), bring("safe", safe)]
        check((copies[1]["policy_revision"], copies[1]["policy_label"]), (masked["policy_revision"], "release"))
        local["stop"](proc, main, signal.SIGTERM)
    for attempt in range(2):
        with local["running"](exe, Path(copies[0]["data_dir"]), port) as (proc, main):
            check(definitions(main), expected)
            for query, rows in CONTENTS:
                check(main.execute(query).fetchall(), rows)
            for statement, state in REJECTED:
                try:
                    main.execute(statement)
                except psycopg.Error as error:
                    check((statement, error.sqlstate), (statement, state))
                else:
                    raise AssertionError(statement)
            # Roles and privileges stay behind. Row policies do not.
            with main.transaction(force_rollback=True):
                for statement in ["CREATE ROLE limited", "GRANT SELECT ON parent TO limited", "SET LOCAL ROLE limited"]:
                    main.execute(statement)
                check(main.execute("SELECT id FROM parent").fetchall(), [(11,)])
            with main.transaction(force_rollback=True):
                main.execute("DELETE FROM parent WHERE id=11")
                check(main.execute("SELECT id FROM child").fetchall(), [(2,)])
            # The source issued 1. A rollback keeps the position consumed.
            with main.transaction(force_rollback=True):
                check(main.execute("INSERT INTO parent(code) VALUES ('n') RETURNING id").fetchall(), [(2 + attempt,)])
            local["stop"](proc, main, signal.SIGKILL)
        with local["running"](exe, Path(copies[1]["data_dir"]), port) as (proc, main):
            check(definitions(main), expected)
            check(main.execute("SELECT p.id, p.code, p.label, c.id, c.total FROM parent p JOIN child c ON c.parent = p.id"
                               " ORDER BY c.id").fetchall(), [(1, None, "hidden", 1, 20), (2, None, "hidden", 2, 30)])
            # The position follows the masked values, not the source's.
            with main.transaction(force_rollback=True):
                check(main.execute("INSERT INTO parent(code) VALUES ('n') RETURNING id").fetchall(), [(4 + attempt,)])
            check(main.execute("SELECT price::text FROM child WHERE id=1").fetchall(), [("1.25",)])
            local["stop"](proc, main, signal.SIGKILL)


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
        create(sys.argv[1], root, output, digest)
        full = root / "relational"
        full.mkdir(mode=0o700)
        relational(sys.argv[1], full)
    print("Operator catalog: empty databases, interrupted CLI recovery, shared names and restart checked.")
    print("Portable SQL: historical export, independent import, lost reply, restart and overwrite refusal checked.")
    print("Relational SQL: schemas, types, keys, references, checks, identity, views and masked policy checked.")
