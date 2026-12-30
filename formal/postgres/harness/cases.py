"""Run registered probes in fresh interpreters and report successful exits."""
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


# These probes include cold builds, failover, quorum schedules or real-time
# expiry waits. Submit the longest probes first so short SQL comparisons fill
# the remaining worker slots without leaving a long tail.
LONG_PROBES = (
    "formal/negative/blood_rules.py",
    "formal/ha_server.py",
    "formal/single_server.py",
    "formal/s3_restore.py",
    "formal/quorum_process.py",
    "formal/quorum_sql.py",
    "formal/local_process.py",
    "formal/orm_process.py",
    "formal/negative/quorum_failure.py",
    "formal/negative/quorum_tcp_failure.py",
    "formal/psql_process.py",
)
PROBE_PRIORITY = {path: rank for rank, path in enumerate(LONG_PROBES)}
REFERENCE_GROUPS = {"local", "focused"}


def run_case(line, template):
    group, command = line.split("\t")
    env = os.environ.copy()
    env.pop("ZDB_PROBE_TEMPLATE", None)
    if group in REFERENCE_GROUPS:
        env["ZDB_PROBE_TEMPLATE"] = template
    return subprocess.run([sys.executable, "-I", "-B", *command.split()],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)


def main(*groups):
    if not groups or len(set(groups)) != len(groups):
        raise ValueError("expected distinct Python case groups")
    selected = {group: [] for group in groups}
    for line in Path("formal/vectors/python_cases.tsv").read_text().splitlines():
        lane, command = line.split("\t")
        if lane not in selected:
            continue
        if line in selected[lane] or not command.strip():
            raise ValueError(f"duplicate or empty Python case: {line}")
        selected[lane].append(line)
    for group, cases in selected.items():
        if not cases:
            raise ValueError(f"no Python cases in {group}")

    # Each probe owns its database and evidence files. Keep the combined log
    # in registry order within each group so child diagnostics never interleave.
    lines = [line for cases in selected.values() for line in cases]
    failed = []
    with tempfile.TemporaryDirectory() as tmp, ThreadPoolExecutor(max_workers=3) as pool:
        if REFERENCE_GROUPS.intersection(selected):
            from harness.local import init_cluster
            # A pristine, never-started cluster belongs to this invocation only.
            init_cluster(tmp)
        order = sorted(lines, key=lambda line: PROBE_PRIORITY.get(line.split()[1], len(LONG_PROBES)))
        pending = {line: pool.submit(run_case, line, tmp) for line in order}
        for line in lines:
            result = pending.pop(line).result()
            print(f"Python running: {line}", flush=True)
            sys.stdout.buffer.write(result.stdout)
            if result.stdout and not result.stdout.endswith(b"\n"):
                sys.stdout.buffer.write(b"\n")
            if result.returncode:
                failed.append((line, result.returncode))
                print(f"Python failed: {line} (exit {result.returncode})", flush=True)
            else:
                print(f"Python passed: {line}", flush=True)
    if failed:
        raise SystemExit(f"Failed Python cases: {failed}")


if __name__ == "__main__":
    main(*sys.argv[1:])
