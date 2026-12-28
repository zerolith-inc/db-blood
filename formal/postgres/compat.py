"""Run identical workloads in two disposable clusters. Never connect to a user's DSN."""
from contextlib import contextmanager
from hashlib import sha256
import argparse
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

import psycopg
from psycopg import pq

HERE = Path(__file__).resolve().parent
observe = runpy.run_path(str(HERE / "queries.py"))["observe"]
REPORT = Path("target/evidence/compat.json")
CORPORA = ("queries", "sessions", "boundaries", "migrations", "catalog")
PG_ARGS = ["-h", "", "-p", "5432", "-c", "TimeZone=UTC", "-c", "DateStyle=ISO,YMD",
           "-c", "IntervalStyle=postgres", "-c", "statement_timeout=30s"]


@contextmanager
def endpoint(directory, launcher=None):
    directory.mkdir()
    if launcher:
        cmd = [launcher, directory]
    else:
        subprocess.run(["initdb", "-D", directory, "--no-locale", "-E", "UTF8", "-U", "postgres",
                        "--auth-local=trust", "--auth-host=reject"], check=True, stdout=subprocess.DEVNULL)
        cmd = ["postgres", "-D", directory, "-k", directory, *PG_ARGS]
    dsn = psycopg.conninfo.make_conninfo(host=str(directory), port=5432, user="postgres",
                                        dbname="postgres", connect_timeout=3)
    log = directory.with_suffix(".log")
    with log.open("w") as stream:
        proc = subprocess.Popen(cmd, stdout=stream, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 30
            while proc.poll() is None and time.monotonic() < deadline:
                if pq.PGconn.ping(dsn.encode()) == pq.Ping.OK:
                    break
                time.sleep(0.05)
            else:
                raise RuntimeError(f"{directory.name} startup failed: {log.read_text()[-2000:]}")
            with psycopg.connect(dsn) as conn:
                if not launcher and conn.info.server_version != 180007:
                    raise RuntimeError("expected PostgreSQL 18.7")
            yield dsn
            if proc.poll() is not None:
                raise RuntimeError(f"{directory.name} exited during verification")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def compare(key, expected, actual, known):
    if expected == actual:
        return "improved" if key in known else "matched"
    return ("known" if known.get(key) == digest([expected, actual]) else "mismatch")


def controls():
    good = {"rows": [["x"], ["x"], [None]], "state": "IDLE"}
    bad = dict(good, rows=[["x"], [None]])
    known = {"a": digest([good, bad])}
    if [compare("a", good, bad, {}), compare("a", good, bad, known),
        compare("a", good, good, known), compare("b", good, bad, known),
        compare("a", good, dict(bad, state="INERROR"), known)] != [
            "mismatch", "known", "improved", "mismatch", "mismatch"]:
        raise AssertionError("known difference control failed")


def jdbc_pool(dsn):
    target = psycopg.conninfo.conninfo_to_dict(dsn)
    result = subprocess.run(["jdbc-pool", target["host"], target["port"], target["dbname"]],
                            text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise AssertionError(("pgJDBC pool", result.returncode, result.stdout, result.stderr))
    return result.stdout.splitlines()


def jdbc_comparison(left, right, record):
    key = "client/pgjdbc-pool"
    expected = [
        "pgJDBC 42.7.8",
        "insert 1 count 1 IDLE",
        "insert 2 count 1 IDLE",
        "insert 3 count 1 IDLE",
        "insert 4 count 1 OPEN",
        "pending 4 0x2a",
        "insert 1 error 23505 FAILED",
        "insert 5 error 25P02 FAILED",
        "rollback IDLE",
        "reused true autocommit true",
        "id int8 format 1",
        "payload bytea format 1",
        "row 1 0x00ff",
        "row 2 NULL",
        "row 3 0x",
        "read IDLE",
    ]
    reference = jdbc_pool(left)
    if reference != expected:
        raise AssertionError(("reference drift", key, expected, reference))
    faults = {
        "insert 1 error 23505 FAILED": "insert 1 error 23503 FAILED",
        "insert 5 error 25P02 FAILED": "insert 5 count 1 OPEN",
        "rollback IDLE": "rollback FAILED",
        "pending 4 0x2a": "",
        "reused true autocommit true": "reused false autocommit true",
        "payload bytea format 1": "payload bytea format 0",
        "row 1 0x00ff": "row 1 0xff",
        "row 2 NULL": "row 2 0x",
        "read IDLE": "row 4 0x2a\nread IDLE",
    }
    cases = [*faults.items(), ("pending 4 0x2a", "pending 4 0x2b")]
    for line, replacement in cases:
        changed = reference.copy()
        index = changed.index(line)
        changed[index:index + 1] = replacement.splitlines()
        if compare(key, reference, changed, {}) != "mismatch":
            raise AssertionError(("missed JDBC mutation", replacement))
    print(f"pgJDBC 42.7.8 on PostgreSQL 18.7: pooled rollback, {len(cases)} mutations rejected.")
    record(key, reference, jdbc_pool(right))


def transcripts(left, right, record):
    for name in CORPORA:
        with psycopg.connect(left, autocommit=True) as source, psycopg.connect(right, autocommit=True) as peer:
            lines = (HERE / f"{name}.jsonl").read_text().splitlines()
            if not lines:
                raise ValueError(f"empty corpus: {name}")
            for line, raw in enumerate(lines, 1):
                case = json.loads(raw)
                key = f"{name}/{line}"
                expected = observe(source.pgconn, case["sql"])
                if expected != case:
                    raise AssertionError(("reference drift", key, case, expected))
                actual = observe(peer.pgconn, case["sql"])
                record(key, expected, actual)
    # Challenge the live comparison path with a real, incorrect peer state.
    with psycopg.connect(left, autocommit=True) as source, psycopg.connect(right, autocommit=True) as peer:
        for conn in (source, peer):
            conn.execute("CREATE TEMP TABLE control(i int)")
            conn.execute("INSERT INTO control VALUES (1)")
        peer.execute("INSERT INTO control VALUES (1)")
        sql = "SELECT i FROM control ORDER BY i"
        a, b = (observe(c.pgconn, sql) for c in (source, peer))
        if (a["results"][0]["rows"], b["results"][0]["rows"], compare("control", a, b, {})) != (
                [["1"]], [["1"], ["1"]], "mismatch"):
            raise AssertionError("missing duplicate not detected")


def model_probes(left, right, report):
    expressions = runpy.run_path(str(HERE / "expressions_probe.py"))
    tx = runpy.run_path(str(HERE / "tx_probe.py"))
    counts = expressions["run"](left, right)
    counts.update(tx["run"](left, right))
    report["suites"]["models"] = counts
    if (counts["scalar_values"] != 1252 or counts["scalar_errors"] != 3172 or counts["replayed"] < 1
            or any(counts[key] != 64 for key in ("tlp", "pqs", "norec", "dqe", "coddtest", "dqp"))
            or (counts["tx_schedules"], counts["tx_waits"], counts["tx_statements"],
                counts["tx_negative_controls"]) != (160, 64, 2400, 8)):
        raise AssertionError(("model population changed", counts))
    print("SQL models: 4424 typed expressions, 64 predicates, 160 schedules, 64 waits.")


def check(left, right, report):
    approved = json.loads((HERE / "known.json").read_text())
    known = approved if report["mode"] == "candidate" else {}
    cases = report["cases"]

    def record(key, expected, actual):
        if key in cases:
            raise ValueError(f"duplicate case {key}")
        status = compare(key, expected, actual, known)
        cases[key] = status
        if status == "mismatch":
            report["differences"][key] = {"expected": expected, "observed": actual}

    controls()
    jdbc_comparison(left, right, record)
    report["suites"]["blood_branch_rows"] = runpy.run_path(str(HERE / "branch_rows.py"))["run"](left)
    transcripts(left, right, record)
    upstream = runpy.run_path(str(HERE / "upstream.py"))
    upstream["regressions"](left, right, record)
    if missing := approved.keys() - cases.keys():
        raise AssertionError(("unexecuted known cases", sorted(missing)))
    if report["differences"]:
        raise AssertionError(f"unexpected differences, see {REPORT}")
    if "improved" in cases.values():
        raise AssertionError("remove resolved exceptions to protect the newly matching cases")
    model_probes(left, right, report)
    for side, dsn in (("reference", left), ("peer", right)):
        report["suites"][side] = upstream["clients"](dsn)
    if report["suites"]["reference"] != report["suites"]["peer"]:
        raise AssertionError("inconsistent client case counts")


def main(launcher=None, replay=None):
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    os.environ.update(PGUSER="postgres", PGPORT="5432", PGDATABASE="postgres", LC_ALL="C", TZ="UTC")
    mode = "replay" if replay else ("candidate" if launcher else "calibration")
    report = dict(mode=mode, product="pending", revision=subprocess.check_output(
        ["git", "rev-parse", "HEAD"], text=True).strip(), reference="18.7", cases={},
        differences={}, suites={}, status="running")
    if launcher:
        launcher = Path(launcher).resolve(strict=True)
        report["launcher_sha256"] = sha256(Path(launcher).read_bytes()).hexdigest()
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report))
    try:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="zdb-compare.") as tmp:
            with endpoint(Path(tmp) / "left") as left, endpoint(Path(tmp) / "right", launcher) as right:
                if replay:
                    probe, path = replay
                    if probe not in ("expressions", "tx"):
                        raise ValueError("expected expressions or tx")
                    report["replay"] = [probe, path]
                    runpy.run_path(str(HERE / f"{probe}_probe.py"))["replay"](left, right, path)
                else:
                    check(left, right, report)
        report["status"] = "completed"
    except Exception as exc:
        report.update(status="failed", error=str(exc))
        raise
    finally:
        REPORT.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    if replay:
        print(f"Replayed one {replay[0]} case. Product acceptance pending.")
    else:
        print(f"Compatibility {mode}: {len(report['cases'])} comparisons. Product acceptance pending.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("launcher", nargs="?")
    parser.add_argument("--replay", nargs=2, metavar=("PROBE", "FILE"))
    main(**vars(parser.parse_args()))
