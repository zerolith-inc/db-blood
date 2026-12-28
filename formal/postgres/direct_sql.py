"""M5 direct SQL reference. Fork before the marked Query message. For each
'index' case, both a full scan and that index must return the fixed result.
PostgreSQL copies the database to model the logical fork, not its cost.
"""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import tempfile

import psycopg
from psycopg.sql import Identifier, SQL

HERE = Path(__file__).resolve().parent
CORPUS = HERE / "direct_sql.jsonl"
compat = runpy.run_path(str(HERE / "compat.py"))
observe = compat["observe"]
checked_paths = runpy.run_path(str(HERE / "plans.py"))["checked_paths"]


def check_schedule(cases):
    # Pin only the reviewed inputs, including Query boundaries and fork points.
    # PostgreSQL independently checks every expected response below.
    inputs = [[c["branch"], c.get("fork"), c.get("index"), c["sql"]] for c in cases]
    if compat["digest"](inputs) != "ce8a6c5e939725d922b770649da6bebf003239f9225d183fe02a030309c2cbb5":
        raise ValueError("changed M5 direct SQL schedule")


def read(conn, case):
    sql = case["sql"]
    actual = observe(conn.pgconn, sql)
    if "index" not in case:
        return actual

    # SET LOCAL requires a transaction (a savepoint for private DDL).
    # Keep the session state observed before these extra probes.
    with conn.transaction():
        conn.execute("SET LOCAL enable_bitmapscan = off")
        conn.execute("SET LOCAL enable_indexonlyscan = off")
        for path, _, _ in checked_paths(conn, sql, "items", case["index"], case["branch"]):
            actual[path] = observe(conn.pgconn, sql)["results"]
    return actual


def check(case, actual, stage):
    expected = {key: case[key] for key in ("sql", "results", "state")}
    if "index" in case:
        expected["Seq Scan"] = expected["Index Scan"] = case["results"]
    if actual != expected:
        raise AssertionError((stage, expected, actual))


def controls(conns, cases):
    # Compare real PostgreSQL responses from two different views. Isolate
    # each stale path as well as the case where both return the wrong row.
    sql = "SELECT * FROM items ORDER BY id"
    trial = conns["trial"]
    parent = next(c for c in reversed(cases) if c["branch"] == "main" and c["sql"] == sql)
    final = next(c for c in reversed(cases) if c["branch"] == "trial" and c["sql"] == sql)
    deleted, = [c for c in cases if c["branch"] == "trial" and
                c["sql"] == "SELECT * FROM items WHERE label = 'base'"]

    detected = 0

    def reject(case, actual, stage):
        nonlocal detected
        try:
            check(case, actual, stage)
        except AssertionError as exc:
            if exc.args[0][0] != stage:
                raise
            detected += 1
        else:
            raise AssertionError(f"missed {stage}")

    # A matching number of statements and scans cannot prove that the
    # transaction was actually rolled back.
    changed = cases.copy()
    at = next(i for i, c in enumerate(cases) if c["sql"] == "ROLLBACK")
    changed[at] = dict(branch="trial", **observe(trial.pgconn, "SELECT 1"))
    try:
        check_schedule(changed)
    except ValueError:
        detected += 1
    else:
        raise AssertionError("missed replacement of ROLLBACK")

    reject(parent, read(trial, parent), "aliased branches")
    main = conns["main"]
    # A unique index can pass every lookup with at most one matching row.
    update, = [c for c in cases if c["sql"] == "UPDATE items SET label = 'keep' WHERE id = 1"]
    with main.transaction(force_rollback=True):
        main.execute("DROP INDEX items_label")
        main.execute("CREATE UNIQUE INDEX items_label ON items(label)")
        conflict = read(main, update)
        if conflict["results"][0].get("error") != "23505":
            raise AssertionError(conflict)
        reject(update, conflict, "unique secondary index")

    main.execute("UPDATE items SET label = 'draft' WHERE id = 2")
    reject(parent, read(main, parent), "child draft leaked to parent")

    # Keep the temporary column but omit the UPDATE. Both reads must
    # distinguish the old row from the private version before rollback.
    with trial.transaction(force_rollback=True):
        trial.execute("ALTER TABLE items ADD COLUMN pending text")
        for query in (sql, "SELECT * FROM items WHERE label = 'child'"):
            private, = [c for c in cases if c["state"] == "INTRANS" and c["sql"] == query]
            reject(private, read(trial, private), f"missing private update: {query}")

    # The same constraint diagnostics outside BEGIN leave the session idle.
    for code, wrong_code in (("23505", "23502"), ("23502", "23505")):
        failure, = [c for c in cases if c["state"] == "INERROR"
                    and c["results"][0].get("error") == code]
        idle = read(trial, failure)
        autocommit = dict(failure, state="IDLE")
        check(autocommit, idle, f"autocommit {code}")
        reject(failure, idle, f"lost failed transaction after {code}")
        wrong = dict(idle, results=[dict(idle["results"][0], error=wrong_code)])
        reject(autocommit, wrong, f"wrong SQLSTATE for {code}")
    aborted = next(c for c in cases if c["sql"] == sql and c["state"] == "INERROR")
    reject(aborted, read(trial, aborted), "read before rollback")

    # Split the failed child Query on an unchanged copy of the fork point.
    # The separately committed ALTER must be visible to the comparator.
    demo = conns["demo_main"]
    restored = next(c for c in cases if c["branch"] == "demo_trial" and c["sql"] == sql)
    check(restored, read(demo, restored), "before split Query")
    demo.execute("ALTER TABLE items ADD COLUMN child_only text")
    duplicate = observe(demo.pgconn, "INSERT INTO items VALUES (2, 'duplicate')")
    if duplicate["results"][0].get("error") != "23505":
        raise AssertionError(duplicate)
    reject(restored, read(demo, restored), "committed DDL before failed INSERT")

    good = read(trial, deleted)
    check(deleted, good, "before resurrection")
    trial.execute("INSERT INTO items VALUES (1, 'base')")
    stale = read(trial, deleted)
    if stale["results"][0]["rows"] != [["1", "base", None]]:
        raise AssertionError(stale)
    reject(deleted, stale, "resurrected row on both paths")
    for path in ("Seq Scan", "Index Scan"):
        if stale[path] != stale["results"]:
            raise AssertionError(stale)
        reject(deleted, good | {path: stale[path]}, f"stale {path}")

    trial.execute("DELETE FROM items WHERE id = 1")
    trial.execute("ALTER TABLE items ADD COLUMN pending text")
    leaked = read(trial, final)
    if leaked["results"][0]["fields"] != final["results"][0]["fields"] + [["pending", 25, -1]]:
        raise AssertionError(leaked)
    reject(final, leaked, "leaked DDL")

    # Identical values and row width can hide the other branch's column.
    trial.execute("ALTER TABLE items DROP COLUMN pending")
    trial.execute("ALTER TABLE items RENAME COLUMN child_only TO parent_only")
    wrong = read(trial, final)
    if wrong["results"] != [dict(final["results"][0], fields=parent["results"][0]["fields"])]:
        raise AssertionError(wrong)
    reject(final, wrong, "parent column on child")
    return detected


def replay(dsn):
    cases = [json.loads(line) for line in CORPUS.read_text().splitlines()]
    check_schedule(cases)
    with psycopg.connect(dsn, autocommit=True) as admin, ExitStack() as stack:
        if admin.info.server_version != 180007:
            raise RuntimeError("expected PostgreSQL 18.7")

        def connect(branch):
            return stack.enter_context(psycopg.connect(dsn, dbname="m5_" + branch, autocommit=True,
                                                       prepare_threshold=None))

        conns = {}
        scans = 0
        for line, case in enumerate(cases, 1):
            branch = case["branch"]
            if branch not in conns:
                name = Identifier("m5_" + branch)
                create = SQL("CREATE DATABASE {}").format(name)
                parent = case.get("fork")
                if parent:
                    conns[parent].close()
                    create += SQL(" TEMPLATE {}").format(Identifier("m5_" + parent))
                admin.execute(create)
                stack.callback(admin.execute, SQL("DROP DATABASE {}").format(name))
                if parent:
                    conns[parent] = connect(parent)
                conns[branch] = connect(branch)
            actual = read(conns[branch], case)
            check(case, actual, f"{CORPUS.name}:{line} {branch}")
            scans += sum(path in actual for path in ("Seq Scan", "Index Scan"))
        if scans != 58:
            raise AssertionError(f"expected 29 paired scans, observed {scans} scans")
        detected = controls(conns, cases)
    print(f"{CORPUS.name}: matched {len(cases)} simple Query messages, "
          f"{scans} scans and {detected} negative controls on PostgreSQL 18.7.")


if __name__ == "__main__":
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    if socket := os.environ.get("ZDB_REFERENCE_SOCKET"):
        replay(psycopg.conninfo.make_conninfo(host=socket, port=5432, user="postgres",
                                              dbname="postgres", connect_timeout=3))
    else:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, compat["endpoint"](Path(tmp) / "ref") as dsn:
            replay(dsn)
