"""M5 direct SQL reference. Fork before the marked statement. For each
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

HERE = Path(__file__).resolve().parent
CORPUS = HERE / "direct_sql.jsonl"
compat = runpy.run_path(str(HERE / "compat.py"))
observe = compat["observe"]
checked_paths = runpy.run_path(str(HERE / "plans.py"))["checked_paths"]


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


def controls(trial, cases):
    # Compare real PostgreSQL responses from two different views. Isolate
    # each stale path as well as the case where both return the wrong row.
    sql = "SELECT * FROM items ORDER BY id"
    parent = next(c for c in reversed(cases) if c["branch"] == "main" and c["sql"] == sql)
    final = next(c for c in reversed(cases) if c["branch"] == "trial" and c["sql"] == sql)
    deleted, = [c for c in cases if c["branch"] == "trial" and
                c["sql"] == "SELECT * FROM items WHERE label = 'base'"]

    def reject(case, actual, stage):
        try:
            check(case, actual, stage)
        except AssertionError as exc:
            if exc.args[0][0] != stage:
                raise
        else:
            raise AssertionError(f"missed {stage}")

    reject(parent, read(trial, parent), "aliased branches")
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


def replay(dsn):
    cases = [json.loads(line) for line in CORPUS.read_text().splitlines()]
    with psycopg.connect(dsn, autocommit=True) as admin, ExitStack() as stack:
        def connect(branch):
            return stack.enter_context(psycopg.connect(dsn, dbname=branch, autocommit=True,
                                                       prepare_threshold=None))

        admin.execute("CREATE DATABASE main")
        conns = {"main": connect("main")}
        scans = 0
        for line, case in enumerate(cases, 1):
            branch = case["branch"]
            if "fork" in case:
                if (case["fork"], branch) != ("main", "trial"):
                    raise ValueError(case)
                conns["main"].close()
                admin.execute("CREATE DATABASE trial TEMPLATE main")
                conns = {name: connect(name) for name in ("main", "trial")}
            actual = read(conns[branch], case)
            check(case, actual, f"{CORPUS.name}:{line} {branch}")
            scans += sum(path in actual for path in ("Seq Scan", "Index Scan"))
        if scans != 26:
            raise AssertionError(f"expected 13 paired scans, observed {scans} scans")
        controls(conns["trial"], cases)
    print(f"{CORPUS.name}: matched {len(cases)} simple Query messages, "
          f"{scans} scans and 6 negative controls on PostgreSQL 18.7.")


if __name__ == "__main__":
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, compat["endpoint"](Path(tmp) / "ref") as dsn:
        replay(dsn)
