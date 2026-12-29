"""Compare DBeaver 26.2.0's catalog queries, pgJDBC metadata and row edits with PostgreSQL 18.7.

formal/postgres/dbeaver.sql holds the statements that DBeaver 26.2.0 sent to
PostgreSQL 18.7 while connecting and browsing public.child. That trace has no
index or foreign key query, so pgJDBC's DatabaseMetaData covers those. The
row edits use the same driver. This does not run the DBeaver GUI.

Without an executable, only calibrate the verifier on two PostgreSQL servers.
"""
from contextlib import ExitStack
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile

import psycopg

HERE = Path(__file__).resolve().parent
local = runpy.run_path(str(HERE / "local_process.py"))
SCHEMA = [
    "CREATE TABLE parent(id integer PRIMARY KEY, label text NOT NULL)",
    "CREATE TABLE child(id integer PRIMARY KEY, pid integer NOT NULL REFERENCES parent(id), note text DEFAULT 'draft')",
    "CREATE INDEX child_pid_idx ON child(pid)",
]
EDITS = ["1", "1", "1", "1", "1", "1", "1", "1", "23503", "23503"]
STAGES = [
    "search path", "session", "namespaces", "metadata search path", "metadata session", "database", "setting",
    "keywords", "version", "enum probe", "class probe", "types", "enums", "relations", "attributes",
    "getSchemas", "getTables", "getColumns", "getPrimaryKeys parent", "getIndexInfo parent", "getPrimaryKeys child",
    "getIndexInfo child", "getImportedKeys", "getExportedKeys", "inserted default", "inserted text",
    "parent rows", "child rows",
]
# These captured queries have no ORDER BY.
UNORDERED = {"types", "enums", "relations"}
CATALOGS = {"datname", "TABLE_CAT", "TABLE_CATALOG", "PKTABLE_CAT", "FKTABLE_CAT"}
# PostgreSQL pins lower OIDs. initdb and user DDL generate the others.
GENERATED = 12000


def connect(port, database):
    return psycopg.connect(host=local["HOST"], port=port, user="postgres", dbname=database,
                           sslmode="disable", autocommit=True, connect_timeout=5)


def observe(port, database):
    """Run the same Java client on one server."""
    # Use the JDK and driver class path pinned by the repository's Nix shell.
    launcher = shlex.split(Path(shutil.which("jdbc-pool")).read_text().split("exec ", 1)[1])
    source = HERE / "postgres"
    run = subprocess.run([*launcher[:launcher.index("JdbcPool")], source / "DBeaver.java", str(port), database,
                          source / "dbeaver.sql"], capture_output=True, text=True, timeout=45)
    if run.returncode:
        raise AssertionError(("DBeaver client", database, run.returncode, run.stdout[-2000:], run.stderr))
    seen = dict(driver=None, database=database, edits=[], stages={})
    for line in run.stdout.splitlines():
        kind, *values = json.loads(line)
        if kind == "driver":
            seen["driver"], = values
        elif kind == "edit":
            seen["edits"].append(values)
        elif kind == "types":
            seen["stages"][values[0]]["types"] = values[1]
        elif kind == "error":
            stage, *error = values
            seen["stages"].setdefault(stage.removesuffix(" types"), {})["error"] = error
        else:
            stage, columns, rows = values
            seen["stages"][stage] = dict(columns=columns, rows=rows)
    return seen


def generated(value):
    return value is not None and int(value) >= GENERATED


def normalize(seen):
    """Replace only values that another PostgreSQL server also generates differently. differences() pairs the OIDs."""
    stages = deepcopy(seen["stages"])
    for name, stage in stages.items():
        if "error" in stage:
            continue
        columns, types = stage["columns"], stage["types"]
        for row in stage["rows"]:
            for i, value in enumerate(row):
                if columns[i] in CATALOGS and value == seen["database"]:
                    row[i] = "<database>"
                elif types[i] == "xid" and value != "0":
                    row[i] = "<xid>"
                elif name == "version":
                    # The compiler and host platform follow the version.
                    row[i] = re.sub(r"^(PostgreSQL 18\.7)(?= |$).*", r"\1", value or "")
        if name in UNORDERED:
            stage["rows"].sort(key=lambda row: [
                (value is None, "" if types[i] == "oid" and generated(value) else value or "")
                for i, value in enumerate(row)])
    return stages


def differences(reference, target):
    """Name each differing stage with its first difference. Generated identifiers map one to one across all stages."""
    found = {}
    if reference["driver"] != target["driver"]:
        found["driver"] = reference["driver"], target["driver"]
    if reference["edits"] != target["edits"]:
        found["edits"] = reference["edits"], target["edits"]
    left, right = normalize(reference), normalize(target)
    if [*left] != [*right]:
        found["stages"] = [*left], [*right]
    forward, backward = {}, {}

    def paired(space, a, b):
        return forward.setdefault((space, a), b) == b and backward.setdefault((space, b), a) == a

    def same(column, kind, a, b):
        if kind == "oid" and generated(a) and generated(b):
            # A relation's file number has its own number space.
            return paired(column if column == "relfilenode" else "oid", a, b)
        if column == "attoptions" and a and b:
            # PostgreSQL 18.7 records a generated row type version here. See attoptions in its pg_attribute documentation.
            left, right = (re.split(r"(?<=pg_attver=)(\d+)", text) for text in (a, b))
            return left[::2] == right[::2] and all(paired("pg_attver", *pair) for pair in zip(left[1::2], right[1::2]))
        return a == b

    for name in left.keys() & right.keys():
        for part in ("error", "columns", "types"):
            if left[name].get(part) != right[name].get(part):
                found[name] = part, left[name].get(part), right[name].get(part)
                break
    for name, stage in left.items():
        if name in found or name not in right or "error" in stage:
            continue
        rows, others = stage["rows"], right[name]["rows"]
        if len(rows) != len(others):
            missing = [row for row in rows if row not in others][:1], [row for row in others if row not in rows][:1]
            found[name] = "row count", len(rows), len(others), *missing
            continue
        for number, (row, other) in enumerate(zip(rows, others)):
            wrong = [(stage["columns"][i], a, b) for i, (a, b) in enumerate(zip(row, other, strict=True))
                     if not same(stage["columns"][i], stage["types"][i], a, b)]
            if wrong:
                found[name] = f"row {number}", wrong
                break
    return found


def records(seen, stage, *fields):
    columns = seen["stages"][stage]["columns"]
    return [[row[columns.index(field)] for field in fields] for row in seen["stages"][stage]["rows"]]


def check_reference(seen):
    """Reject an empty or drifted reference before it judges the target."""
    def require(name, expected, actual):
        if expected != actual:
            raise AssertionError(("reference drift", name, expected, actual))

    require("errors", {}, {name: stage["error"] for name, stage in seen["stages"].items() if "error" in stage})
    require("stages", STAGES, [*seen["stages"]])
    require("driver", "42.7.8", seen["driver"])
    require("edits", EDITS, [result for _, result in seen["edits"]])
    require("version", [["PostgreSQL 18.7"]], normalize(seen)["version"]["rows"])
    require("schemas", [["information_schema"], ["pg_catalog"], ["pg_toast"], ["public"]],
            records(seen, "namespaces", "nspname"))
    require("tables", [["child"], ["parent"]], sorted(records(seen, "relations", "relname")))
    require("columns", [["id", "t", None], ["pid", "t", None], ["note", "f", "'draft'::text"]],
            [row for row in records(seen, "attributes", "attname", "attnotnull", "def_value")
             if row[0] in ("id", "pid", "note")])
    require("indexes", [["child_pkey", "id", "f"], ["child_pid_idx", "pid", "t"]],
            records(seen, "getIndexInfo child", "INDEX_NAME", "COLUMN_NAME", "NON_UNIQUE"))
    for stage in ("getImportedKeys", "getExportedKeys"):
        require(stage, [["parent", "id", "child", "pid", "child_pid_fkey"]],
                records(seen, stage, "PKTABLE_NAME", "PKCOLUMN_NAME", "FKTABLE_NAME", "FKCOLUMN_NAME", "FK_NAME"))
    require("inserted default", [["10", "1", "draft"]], seen["stages"]["inserted default"]["rows"])
    require("inserted text", [["11", "2", "猫"]], seen["stages"]["inserted text"]["rows"])
    require("parent rows", [["1", "first"], ["2", "second"]], seen["stages"]["parent rows"]["rows"])
    require("child rows", [["10", "1", "edited"], ["11", "2", None]], seen["stages"]["child rows"]["rows"])


def controls(reference):
    """Damage one observation at a time and require its own stage to be rejected."""
    if differences(reference, reference):
        raise AssertionError("rejected an identical transcript")

    def cell(stage, column, change, key=None):
        def damage(seen):
            data = seen["stages"][stage]
            row = next(row for row in data["rows"] if key is None or key in row)
            i = data["columns"].index(column)
            row[i] = change(row[i]) if callable(change) else change
        return stage, damage

    def drop(stage, key):
        return stage, lambda seen: seen["stages"][stage]["rows"].remove(
            next(row for row in seen["stages"][stage]["rows"] if key in row))

    # Generated identifiers may differ, but every reference must follow the same object.
    parent, = [oid for oid, name in records(reference, "relations", "oid", "relname") if name == "parent"]
    faults = [
        cell("namespaces", "nspname", "renamed", "public"),
        drop("getSchemas", "public"),
        cell("version", "version", lambda text: text.replace("18.7", "18.70")),
        cell("types", "typelem", "25", "_int4"),
        cell("relations", "relkind", "v", "child"),
        cell("relations", "relfilenode", "0", "child"),
        drop("relations", "parent"),
        cell("attributes", "attnotnull", "f", "pid"),
        cell("attributes", "def_value", None, "note"),
        cell("attributes", "attrelid", parent, "pid"),
        cell("attributes", "attoptions", None, "pid"),
        cell("attributes", "attoptions", "{pg_attver=1}", "pid"),
        ("attributes", lambda seen: seen["stages"]["attributes"]["rows"].reverse()),
        ("attributes", lambda seen: seen["stages"]["attributes"]["types"].__setitem__(0, "text")),
        cell("getColumns", "TYPE_NAME", "int8", "pid"),
        drop("getColumns", "note"),
        cell("getPrimaryKeys child", "PK_NAME", "renamed"),
        cell("getIndexInfo child", "COLUMN_NAME", "note", "child_pid_idx"),
        drop("getIndexInfo child", "child_pid_idx"),
        cell("getImportedKeys", "DELETE_RULE", "0"),
        cell("getExportedKeys", "FKCOLUMN_NAME", "id"),
        ("getExportedKeys", lambda seen: seen["stages"]["getExportedKeys"]["rows"].clear()),
        ("getImportedKeys", lambda seen: seen["stages"].update(getImportedKeys=dict(error=["0A000", "unsupported"]))),
        ("stages", lambda seen: seen["stages"].pop("getIndexInfo child")),
        ("edits", lambda seen: seen["edits"].pop()),
        ("edits", lambda seen: seen["edits"][5].__setitem__(1, "0")),
        cell("inserted default", "note", None),
        cell("child rows", "note", "draft", "edited"),
        drop("child rows", "11"),
    ]
    for stage, damage in faults:
        changed = deepcopy(reference)
        damage(changed)
        if stage not in differences(reference, changed):
            raise AssertionError(("missed DBeaver mutation", stage, differences(reference, changed)))
    return len(faults)


def exercise(port, database, schema=SCHEMA):
    with connect(port, database) as conn:
        for sql in schema:
            conn.execute(sql)
    return observe(port, database)


def compare(name, reference_port, target_port, database="main"):
    """Use a clean reference main and a fresh main or branch without parent and child tables."""
    if name != "dbeaver":
        raise ValueError(name)
    reference = exercise(reference_port, "main")
    check_reference(reference)
    rejected = controls(reference)
    print(f"dbeaver: PostgreSQL 18.7 passed, {rejected} mutations rejected", flush=True)
    target = exercise(target_port, database)
    if database != "main":
        with connect(target_port, "main") as parent:
            for table in ("parent", "child"):
                try:
                    parent.execute(f"SELECT * FROM {table}")
                except psycopg.errors.UndefinedTable:
                    continue
                raise AssertionError((name, "branch table leaked to main", table))
    if found := differences(reference, target):
        raise AssertionError((name, "differs from PostgreSQL 18.7", found))
    print(f"dbeaver: {len(STAGES)} results and {len(EDITS)} row edits matched on {database}", flush=True)
    return reference


def altered(old, new):
    changed = [sql.replace(old, new) for sql in SCHEMA]
    if changed == SCHEMA:
        raise AssertionError(("unchanged schema", old))
    return changed


def calibrate(reference_port, peer_port):
    """Accept a second PostgreSQL with other generated OIDs and reject real schema changes there."""
    with connect(peer_port, "main") as conn:
        conn.execute("CREATE TABLE shifted(id integer PRIMARY KEY, body text)")
        conn.execute("DROP TABLE shifted")
    reference = compare("dbeaver", reference_port, peer_port)
    variants = [
        ("schema", [*SCHEMA, "CREATE SCHEMA extra"], {"namespaces", "getSchemas"}),
        ("nullable column", altered("pid integer NOT NULL", "pid integer"), {"attributes", "getColumns"}),
        ("column default", altered(" DEFAULT 'draft'", ""), {"attributes", "getColumns", "inserted default"}),
        ("indexed column", altered("child(pid)", "child(note)"), {"getIndexInfo child"}),
        ("cascade", altered("parent(id)", "parent(id) ON DELETE CASCADE"),
         {"getImportedKeys", "getExportedKeys", "edits", "child rows"}),
    ]
    for name, schema, expected in variants:
        with connect(peer_port, "main") as conn:
            conn.execute("DROP TABLE child, parent")
        found = differences(reference, exercise(peer_port, "main", schema))
        if not expected <= found.keys():
            raise AssertionError(("missed schema change", name, expected, found))
    print(f"dbeaver calibration: two PostgreSQL 18.7 servers matched, {len(variants)} schema changes rejected", flush=True)


def reference_server(stack, root, name):
    path = root / name
    path.mkdir()
    shutil.copy(root / "operator", path / "operator")
    port = local["free_port"]()
    stack.enter_context(local["postgres_reference"](path, port))
    return port


def main(executable=None):
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, ExitStack() as stack:
        root = Path(tmp)
        local["configure"](root)
        calibrate(reference_server(stack, root, "first"), reference_server(stack, root, "peer"))
        if executable:
            reference = reference_server(stack, root, "reference")
            port = local["free_port"]()
            with local["running"](executable, root / "db", port):
                compare("dbeaver", reference, port)


if __name__ == "__main__":
    main(*sys.argv[1:])
