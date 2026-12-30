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

from harness.local import postgres_reference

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
        sql(port, "A/staging", "CREATE SEQUENCE counter", "CREATE SEQUENCE\n")
        grant = cli("access", "grant", "--branch", "A/staging", "--principal", "dev", "--sql-role", "reader",
                    "--rights", "connect,read")
        credential = api("POST", f"/v1/databases/{db}/credentials", 201,
                         dict(request_id="old-login", grant_id=grant["id"], ttl_seconds=600))
        with closing(login(port, "A/staging", credential)) as reader:
            check(reader.execute("SELECT id FROM items").fetchall(), [(2,)])
            # A nested or sequence write needs the same rights as a plain one.
            for statement in ["WITH x AS (DELETE FROM items RETURNING id) SELECT id FROM x", "SELECT nextval('counter')",
                              "WITH x AS (INSERT INTO items VALUES (8,'x',NULL) RETURNING id) SELECT id FROM x",
                              "MERGE INTO items USING items s ON items.id=s.id WHEN MATCHED THEN DELETE", "DROP SEQUENCE counter"]:
                check(observed(reader, statement), "42501")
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


# Every Phase 1 column type, with the constraints, view, policy and
# standalone sequences that have to follow it. PostgreSQL supplies the
# expected rows, definitions and errors.
TYPED = [
    "CREATE ROLE reader",
    "CREATE SEQUENCE ticket START 100 INCREMENT 5",
    "CREATE SEQUENCE spare MINVALUE -3 MAXVALUE 3 START 2 INCREMENT -1 CYCLE",
    "CREATE TABLE kinds(id uuid PRIMARY KEY, flag boolean, small smallint CHECK (small < 1000), whole integer, big bigint,"
    " single real, wide double precision, price numeric(10,2) DEFAULT 1.50, label text, code varchar(8), fixed char(4) UNIQUE,"
    " raw bytea, day date DEFAULT '2024-01-01' NOT NULL, at time, moment timestamp, instant timestamptz, span interval,"
    " doc jsonb DEFAULT '{}', numbers int[], words text[], brief timestamp(3))",
    "CREATE UNIQUE INDEX kinds_price ON kinds(price)",
    "CREATE INDEX kinds_small ON kinds(small)",
    "CREATE INDEX kinds_instant ON kinds(instant)",
    "CREATE TABLE notes(id bigint PRIMARY KEY, kind uuid REFERENCES kinds(id) ON DELETE CASCADE, stamp date)",
    "CREATE TABLE all_arrays(id integer PRIMARY KEY, ab boolean[], ai2 smallint[], ai4 integer[], ai8 bigint[],"
    " af4 real[], af8 double precision[], anum numeric(6,2)[], atxt text[], avc varchar(4)[], ach char(3)[],"
    " aby bytea[], auu uuid[], adt date[], atm time[], ats timestamp[], atz timestamptz[], aiv interval[], ajb jsonb[])",
    "INSERT INTO all_arrays VALUES (1, '{true,NULL}', '{-7,30}', '{1,NULL,3}', '{9007199254740993}', '{1.25,-Infinity}',"
    " '{0.1,NaN}', '{1.5,12.345}', '{\"a b\",NULL}', '{abcd,x}', '{ab,c}', '{\"\\\\x00ff\"}',"
    " '{A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11}', '{2024-02-29,infinity}', '{12:34:56.7,24:00}',"
    " '{\"2024-02-29 01:02:03\"}', '{\"2024-02-29 01:02:03+09\"}', '{\"1 mon -2 days\"}', '{\"{\\\"b\\\":1,\\\"a\\\":2}\"}')",
    "INSERT INTO kinds VALUES ('A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11', true, -7, 7, 9007199254740993, 1.1, 1e300, 12.345, 'x', 'code',"
    " 'ab', '\\x00ff', '2024-02-29', '12:34:56.7', '2024-02-29 01:02:03', '2024-02-29 01:02:03+09', '1 mon -2 days 03:04:05',"
    " '{\"b\": 1, \"a\": [1, null]}', '{1,NULL,3}', '{\"a b\",NULL,c}', '2024-01-01 00:00:00.12345')",
    "INSERT INTO kinds(id, small, single, wide, price, fixed, day, at, moment, instant, span, numbers, words) VALUES"
    " ('00000000-0000-0000-0000-000000000002', 30, '-Infinity', 'NaN', 9.5, 'b', 'infinity', '24:00', '-infinity', '1999-12-31 23:59:59.5Z', '-3 days', '{}', '{}'),"
    " ('00000000-0000-0000-0000-000000000003', 4, 100000000, 0.1, 100, NULL, '0001-01-01', '00:00', '9999-12-31', NULL, '30 days', NULL, NULL)",
    "INSERT INTO kinds(id, price) VALUES ('00000000-0000-0000-0000-000000000004', -0.5)",
    "INSERT INTO notes VALUES (1, 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11', '2024-03-01'), (2, '00000000-0000-0000-0000-000000000002', NULL)",
    "CREATE VIEW priced AS SELECT id, price, day FROM kinds",
    "ALTER TABLE kinds ENABLE ROW LEVEL SECURITY",
    "CREATE POLICY recent ON kinds TO reader USING (day > '2024-01-15')",
    "GRANT SELECT ON kinds TO reader",
    "SELECT nextval('ticket')", "SELECT nextval('ticket')", "SELECT nextval('spare')", "SELECT setval('spare', -3)",
]
TYPED_READS = [
    "SELECT * FROM kinds ORDER BY id",
    *(f"SELECT id, {column} FROM kinds ORDER BY {column}, id" for column in
      "small single wide price fixed day at moment instant span".split()),
    "SELECT id FROM kinds WHERE price = 12.350",
    "SELECT id FROM kinds WHERE price >= 9.50 ORDER BY id",
    "SELECT id FROM kinds WHERE small = 30",
    "SELECT id FROM kinds WHERE instant = '2024-02-28 16:02:03+00'",
    "SELECT id FROM kinds WHERE fixed = 'ab'",
    "SELECT id FROM kinds WHERE doc = '{\"a\": [1, null], \"b\": 1}'",
    "SELECT * FROM priced ORDER BY price",
    "SELECT * FROM notes ORDER BY id",
    "SELECT * FROM all_arrays ORDER BY id",
]
TYPED_WRITES = [
    "INSERT INTO kinds(id) VALUES ('A0EEBC99-9C0B-4EF8-BB6D-6BB9BD380A11')",
    "INSERT INTO kinds(id, price) VALUES ('00000000-0000-0000-0000-000000000009', 9.500)",
    "INSERT INTO kinds(id, price, fixed) VALUES ('00000000-0000-0000-0000-000000000009', 2, 'ab  ')",
    "INSERT INTO kinds(id, price, small) VALUES ('00000000-0000-0000-0000-000000000009', 2, 1000)",
    "INSERT INTO kinds(id, price, small) VALUES ('00000000-0000-0000-0000-000000000009', 2, 40000)",
    "INSERT INTO kinds(id, price, day) VALUES ('00000000-0000-0000-0000-000000000009', 2, NULL)",
    "INSERT INTO kinds(id, price, day) VALUES ('00000000-0000-0000-0000-000000000009', 2, '2024-02-30')",
    "INSERT INTO kinds(id, price, doc) VALUES ('00000000-0000-0000-0000-000000000009', 2, '{')",
    "INSERT INTO kinds(id, price, fixed) VALUES ('00000000-0000-0000-0000-000000000009', 2, 'abcde')",
    "INSERT INTO notes VALUES (3, '00000000-0000-0000-0000-000000000009', NULL)",
    "CREATE SEQUENCE ticket",
]


def observed(conn, statement):
    """Text rows and column types, or the SQLSTATE."""
    try:
        result = conn.execute(statement.encode()).pgresult
    except psycopg.Error as error:
        return error.sqlstate
    names = range(result.nfields)
    return ([(result.fname(j), result.ftype(j), result.fmod(j)) for j in names],
            [[result.get_value(i, j) for j in names] for i in range(result.ntuples)])


def user_definitions(conn):
    """The candidate lists CHECK constraints without printing their expressions."""
    return [conn.execute(query).fetchall() for query in (
        "SELECT conname, contype, CASE WHEN contype <> 'c' THEN pg_get_constraintdef(oid) END FROM pg_constraint"
        " WHERE conrelid >= 16384 ORDER BY conname",
        "SELECT c.relname, pg_get_indexdef(c.oid) FROM pg_class c WHERE c.relkind = 'i' AND c.oid >= 16384"
        " AND c.relname NOT LIKE 'pg_toast%' ORDER BY c.relname",
        "SELECT a.attname, pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d JOIN pg_attribute a"
        " ON a.attrelid = d.adrelid AND a.attnum = d.adnum ORDER BY a.attname",
        "SELECT sequencename, last_value FROM pg_sequences ORDER BY sequencename",
    )]


def reader_view(conn, created):
    with conn.transaction(force_rollback=True):
        for statement in created:
            conn.execute(statement)
        conn.execute("SET LOCAL ROLE reader")
        return observed(conn, "SELECT id, day FROM kinds ORDER BY id")


def typed(exe, root):
    """Persist, restart, export and import a branch with every column type."""
    local["configure"](root)
    port, reference = local["free_port"](), local["free_port"]()
    store = root / "databases"
    store.mkdir(mode=0o700)
    os.environ["ZEROLITH_DATABASES_DIR"] = str(store)
    with postgres_reference(root, reference), \
            closing(psycopg.connect(host=local["HOST"], port=reference, user="postgres", dbname="main", autocommit=True)) as oracle:
        for statement in TYPED:
            oracle.execute(statement)
        expected = [observed(oracle, query) for query in TYPED_READS]
        errors = [observed(oracle, statement) for statement in TYPED_WRITES]
        shape = user_definitions(oracle)
        limited = reader_view(oracle, [])
        following = [observed(oracle, f"SELECT nextval('{name}')") for name in ("ticket", "spare") for _ in range(2)]
    check(all(isinstance(state, str) for state in errors), True)

    def verify(conn, rights):
        for query, rows in zip(TYPED_READS, expected):
            check((query, observed(conn, query)), (query, rows))
        for statement, state in zip(TYPED_WRITES, errors):
            check((statement, observed(conn, statement)), (statement, state))
        check(user_definitions(conn)[:3], shape[:3])
        check(reader_view(conn, rights), limited)

    raw, safe, policy = root / "raw", root / "safe", root / "policy.json"
    with local["running"](exe, root / "db", port) as (proc, main):
        cli("branch", "create", "typed", "--from", "main")
        with closing(psycopg.connect(workspace["dsn"](port, "typed"), autocommit=True)) as work:
            for statement in TYPED:
                work.execute(statement)
            verify(work, [])
        # The parent has none of the child's relations or sequences.
        check(observed(main, "SELECT nextval('ticket')"), "42P01")
        local["stop"](proc, main, signal.SIGKILL)
    with local["running"](exe, root / "db", port) as (proc, main):
        with closing(psycopg.connect(workspace["dsn"](port, "typed"), autocommit=True)) as work:
            verify(work, [])
            columns = work.execute("SELECT c.oid, a.attname, a.attnum, format_type(a.atttypid, a.atttypmod) FROM pg_class c"
                                   " JOIN pg_attribute a ON a.attrelid = c.oid WHERE c.relname IN ('kinds', 'notes', 'all_arrays')"
                                   " AND a.attnum > 0 ORDER BY c.relname, a.attnum").fetchall()
        head = catalog()["typed"]["head"]
        with closing(psycopg.connect(workspace["dsn"](port, "typed"), autocommit=True)) as work:
            check(user_definitions(work)[3], shape[3])
        cli("branch", "export", "typed", "--at", str(head), "--output", raw)
        # An unapproved position can hide a future collision with main.
        review = cli("review", "create", "typed", "--into", "main")
        check((review["status"], sorted(item["table"] for item in review["conflicts"] if item["reason"] == "unsupported_sequence")),
              ("blocked", ["spare", "ticket"]))
        constants = dict(label="hidden", price=None, day="2020-02-02", span="1 day", doc='{"masked": true}', words="{hidden}", moment=None)
        rules = []
        for oid, name, number, kind in columns:
            rule = dict(table_id=int(oid), table_branch=catalog()["typed"]["id"], column_id=int(number), type=kind, action="keep")
            if name in constants:
                rule.update(action="null") if constants[name] is None else rule.update(action="constant", value=constants[name])
            rules.append(rule)
        policy.write_text(json.dumps(dict(columns=rules, revision="typed-v1")))
        masked = cli("branch", "mask", "typed-safe", "--from", "typed", "--policy", policy)
        cli("branch", "export", "typed-safe", "--at", str(masked["version"]), "--output", safe)
        copies = [cli("branch", "import", image.name, "--input", image, "--admin", "postgres",
                      "--sha256", sha256(image.read_bytes()).hexdigest()) for image in (raw, safe)]
        check((copies[1]["policy_revision"], copies[1]["policy_label"]), (masked["policy_revision"], "typed-v1"))
        check("policy_revision" in copies[0], False)
        local["stop"](proc, main, signal.SIGKILL)
    for attempt in range(2):
        with local["running"](exe, Path(copies[0]["data_dir"]), port) as (proc, main):
            verify(main, ["CREATE ROLE reader", "GRANT SELECT ON kinds TO reader"])
            check([observed(main, f"SELECT nextval('{name}')") for name in ("ticket", "spare")], following[attempt::2])
            with main.transaction(force_rollback=True):
                main.execute("DELETE FROM kinds WHERE id = 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11'")
                check(main.execute("SELECT id FROM notes").fetchall(), [(2,)])
            local["stop"](proc, main, signal.SIGKILL)
    with local["running"](exe, Path(copies[1]["data_dir"]), port) as (proc, main):
        check(user_definitions(main)[:3], shape[:3])
        check(observed(main, "SELECT DISTINCT label, price, day, span, doc, words, moment FROM kinds")[1],
              [[b"hidden", None, b"2020-02-02", b"1 day", b'{"masked": true}', b"{hidden}", None]])
        check(observed(main, "SELECT id, small, instant FROM kinds ORDER BY id")[1],
              [[row[0], row[2], row[15]] for row in expected[0][1]])
        check(observed(main, "SELECT * FROM all_arrays ORDER BY id"), expected[-1])
        # A masked image must not disclose how many values were issued.
        check([observed(main, f"SELECT nextval('{name}')")[1] for name in ("ticket", "spare")], [[[b"100"]], [[b"2"]]])
        local["stop"](proc, main, signal.SIGTERM)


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
        every = root / "typed"
        every.mkdir(mode=0o700)
        typed(sys.argv[1], every)
    print("Operator catalog: empty databases, interrupted CLI recovery, shared names and restart checked.")
    print("Portable SQL: historical export, independent import, lost reply, restart and overwrite refusal checked.")
    print("Relational SQL: schemas, types, keys, references, checks, identity, views and masked policy checked.")
    print("Typed SQL: 20 column types, standalone sequences, constraints, policy and masking match PostgreSQL 18.7 after restart and import.")
