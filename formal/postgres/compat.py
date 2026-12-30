"""Run identical workloads in two disposable clusters. Never connect to a user's DSN."""
import argparse
import json
import os
import runpy
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path

import psycopg

from harness.jdbc import jdbc_comparison
from harness.reference import clear_pg_env, compare, digest, endpoint
from harness.sql import observe

HERE = Path(__file__).resolve().parent
REPORT = Path("target/evidence/compat.json")
CORPORA = ("queries", "sessions", "boundaries", "migrations", "catalog")


def controls():
    good = {"rows": [["x"], ["x"], [None]], "state": "IDLE"}
    bad = dict(good, rows=[["x"], [None]])
    known = {"a": digest([good, bad])}
    if [compare("a", good, bad, {}), compare("a", good, bad, known),
        compare("a", good, good, known), compare("b", good, bad, known),
        compare("a", good, dict(bad, state="INERROR"), known)] != [
            "mismatch", "known", "improved", "mismatch", "mismatch"]:
        raise AssertionError("known difference control failed")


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
    clear_pg_env()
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
