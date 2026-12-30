"""Measure full transcript differences on a disposable local Blood server.

Run with python3 -I formal/postgres/surface_report.py target/zerolith.
The five pinned corpora share one store and retain all cascading failures.
The separate policy schedule is a diagnostic, not part of the frozen totals.
"""
import json
import os
import runpy
import subprocess
import sys
import tempfile
from collections import Counter
from hashlib import sha256
from pathlib import Path

import psycopg

from harness import local
from harness.reference import clear_pg_env, endpoint
from harness.sql import observe

HERE = Path(__file__).resolve().parent
compat = runpy.run_path(str(HERE / "compat.py"))
POLICY = [
    "CREATE TABLE guarded(id int PRIMARY KEY, tenant int)",
    "INSERT INTO guarded VALUES(1,1),(2,2)",
    "CREATE ROLE surface_reader",
    "GRANT SELECT, INSERT, UPDATE ON guarded TO surface_reader",
    "ALTER TABLE guarded ENABLE ROW LEVEL SECURITY",
    "CREATE POLICY tenants ON guarded USING (tenant=1) WITH CHECK(tenant=1)",
    "SET ROLE surface_reader",
    "SELECT id FROM guarded ORDER BY id",
    "INSERT INTO guarded VALUES(3,2)",
    "UPDATE guarded SET tenant=2 WHERE id=1",
    "RESET ROLE",
    "SELECT id FROM guarded ORDER BY id",
]


def measure(executable):
    summary = {}
    cases = {}
    report = dict(revision=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
                  executable_sha256=sha256(Path(executable).read_bytes()).hexdigest(),
                  reference="18.7", summary=summary, cases=cases)

    def record(key, expected, actual):
        group = key.split("/")[0]
        counts = summary.setdefault(group, Counter())
        if expected == actual:
            status = "matched"
        elif any(item.get("error") == "0A000" for item in actual["results"]):
            status = "unsupported"
        else:
            status = "different"
        counts[status] += 1
        cases[key] = dict(expected=expected, actual=actual, status=status)

    clear_pg_env()
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="zdb-surface.") as tmp:
        root = Path(tmp)
        with endpoint(root / "pg") as reference:
            local.configure(root)
            # The reference uses its private socket. Blood still authenticates
            # through the verifier installed by the local process harness.
            os.environ.pop("PGREQUIREAUTH")
            with local.running(executable, root / "db", local.free_port()) as (_, conn):
                compat["transcripts"](reference, conn.info.dsn, record)
                with psycopg.connect(reference, autocommit=True) as pg:
                    for i, sql in enumerate(POLICY, 1):
                        expected = observe(pg.pgconn, sql)
                        error = expected["results"][0].get("error")
                        if error != ("42501" if i in (9, 10) else None):
                            raise AssertionError(("policy reference", expected))
                        record(f"policy/{i}", expected, observe(conn.pgconn, sql))
    path = Path("target/evidence/sql-surface.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    for name, counts in summary.items():
        print(f"{name}: {counts['matched']}/{sum(counts.values())} exact, "
              f"{counts['unsupported']} unsupported, {counts['different']} other differences")
    print(f"Full observations in {path}. Phase 1 acceptance remains pending.")


if __name__ == "__main__":
    measure(sys.argv[1])
