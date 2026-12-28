"""Run pinned upstream programs, including their own assertions, on each endpoint."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

import psycopg

REGRESS = "boolean int2 int4 int8 char varchar text bit case uuid name oid enum money pg_lsn".split()
ISOLATION = "simple-write-skew lock-nowait lock-committed-update insert-conflict-do-update".split()


def pg_suite(dsn, kind):
    src = Path(os.environ["ZDB_PG_REGRESS"]).parent / kind
    tool = "pg_regress" if kind == "regress" else "pg_isolation_regress"
    binary = Path(os.environ["ZDB_PG_TEST_BIN"]) / kind / tool
    names = REGRESS if kind == "regress" else ISOLATION
    socket = Path(psycopg.conninfo.conninfo_to_dict(dsn)["host"])
    out = socket / kind
    out.mkdir()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(f"CREATE DATABASE {kind}")
    env = dict(os.environ, PGHOST=str(socket), PGDATABASE=kind)
    if kind == "regress":
        setup = (src / "sql/test_setup.sql").read_text()
        start = setup.index("CREATE TABLE CHAR_TBL(")
        stop = setup.index("VACUUM VARCHAR_TBL;") + len("VACUUM VARCHAR_TBL;")
        subprocess.run(["psql", "-Xq", "-v", "ON_ERROR_STOP=1"], input=setup[start:stop],
                       text=True, check=True, env=env, timeout=30)
    result = subprocess.run([binary, "--use-existing", f"--host={socket}", f"--dbname={kind}",
                             f"--bindir={Path(shutil.which('psql')).parent}",
                             f"--inputdir={src}", f"--outputdir={out}", *names],
                            env=env, cwd=out, capture_output=True, text=True, timeout=90)
    if result.returncode not in (0, 1):
        raise RuntimeError((tool, result.stdout, result.stderr))
    outputs = {name: (out / "results" / f"{name}.out").read_text() for name in names}
    if not all(outputs.values()) or (result.returncode and not (out / "regression.diffs").stat().st_size):
        raise RuntimeError((tool, result.stdout, result.stderr))
    return outputs, result.returncode


def regressions(left, right, record):
    for kind in ("regress", "isolation"):
        expected, status = pg_suite(left, kind)
        if status:
            path = Path(psycopg.conninfo.conninfo_to_dict(left)["host"]) / kind / "regression.diffs"
            raise AssertionError((kind, "reference drift", path.read_text()[:4000]))
        actual, status = pg_suite(right, kind)
        if status and expected == actual:
            raise AssertionError((kind, "runner failed with identical transcripts"))
        for name, value in expected.items():
            record(f"{kind}/{name}", value, actual[name])


def clients(dsn):
    host = psycopg.conninfo.conninfo_to_dict(dsn)["host"]
    env = dict(os.environ, PGHOST=host, ZDB_REFERENCE_SOCKET=host, PSYCOPG_TEST_DSN=dsn,
               PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    counts = {}

    def run(*args, cwd=host):
        cmd = [sys.executable, *args]
        result = subprocess.run(cmd, env=env, cwd=cwd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, timeout=120)
        if result.returncode:
            raise AssertionError((args, result.stdout[-3500:]))
        return result.stdout

    for suite in ("extended", "transfer", "portals"):
        output = run("-I", Path(__file__).with_name(suite + ".py").resolve())
        matched = re.search(r"Ran (\d+) tests? in .*\s+OK\s*\Z", output)
        if not matched:
            raise AssertionError((suite, output))
        counts[suite] = int(matched[1])
    xml = Path(host) / "driver.xml"
    run("-m", "pytest", f"--junit-xml={xml}", "-q", "-o", f"cache_dir={host}/cache", "tests/test_transaction.py",
        cwd=os.environ["ZDB_PSYCOPG_TESTS"])
    tests = ET.parse(xml).findall(".//testcase")
    skipped = [(t.get("name"), t.find("skipped").get("message")) for t in tests
               if t.find("skipped") is not None]
    counts["psycopg"] = len(tests) - len(skipped)
    counts["psycopg_skipped"] = skipped
    orm = run("-I", Path(__file__).with_name("orm.py").resolve(), "--workloads")
    counts["orm"] = json.loads(orm.splitlines()[-1])
    env["PYTHONPATH"] = str(Path(__file__).parent.resolve())
    for label in ("transactions.tests.AtomicTests", "flatpages_tests.test_views"):
        output = run("runtests.py", "--parallel=1", "--noinput", "--settings=django_settings", label,
                     cwd=os.environ["ZDB_DJANGO_TESTS"])
        matched = re.search(r"Ran (\d+) tests? in .*\s+OK\s*$", output, re.M)
        if not matched:
            raise AssertionError((label, output[-2000:]))
        counts[label] = int(matched[1])
    if counts != {"extended": 5, "transfer": 7, "portals": 18, "psycopg": 84,
                  "psycopg_skipped": [("test_context_inerror_rollback_no_clobber[asyncio-pipeline=on]",
                                        "not applicable")],
                  "orm": ["active_record", "django", "drizzle", "prisma", "sqlalchemy"],
                  "transactions.tests.AtomicTests": 21, "flatpages_tests.test_views": 11}:
        raise AssertionError(("upstream client population changed", counts))
    return counts
