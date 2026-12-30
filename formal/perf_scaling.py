"""Counterbalanced release-process scaling checks. Run via tools/perf-check."""
import argparse
import hashlib
import json
import math
import os
import platform
import runpy
import socket
import tempfile
import time
from contextlib import ExitStack
from functools import partial
from itertools import count
from pathlib import Path
from statistics import median

import psycopg

from harness import local, wire
from harness.sql import local_dsn

EVIDENCE = Path("target/evidence/perf-scaling.json")
FLOOR_MS = 2.0
DIMENSIONS = {"small_rows": 250, "small_portal_rows": 200, "large_rows": 1000, "large_portal_rows": 800}
REPEATS = {"portal": 16, "sql": 160, "branch_diff": 32, "branch_fork": 4}


def check_scaling(small_ms, large_ms, ceiling):
    ratio = large_ms / max(small_ms, FLOOR_MS)
    if ratio > ceiling:
        raise AssertionError(f"scaling {ratio:.2f}x exceeds {ceiling}x")
    return ratio


def check_parity(left, right, left_ms, right_ms):
    if left != right:
        raise AssertionError(f"equivalent SQL rows differ: {left!r} vs {right!r}")
    ratio = max(left_ms, right_ms) / max(min(left_ms, right_ms), FLOOR_MS)
    if ratio > 6:
        raise AssertionError(f"equivalent SQL latency cliff: {ratio:.2f}x")
    return ratio


def check_baseline(current, baseline, ceiling):
    if not current or current.keys() != baseline.keys():
        raise ValueError("baseline metric set differs from the current workload")
    for key, value in current.items():
        old = baseline[key]
        if not all(type(n) in (float, int) and math.isfinite(n) and n > 0 for n in (old, value)):
            raise ValueError(f"invalid measurement for {key}")
        if value / old > ceiling:
            raise AssertionError(f"{key} regression: {value / old:.2f}x exceeds {ceiling}x")


def abba(a, b):
    a()
    b()
    left, right = [], []
    for _ in range(4):
        left.append(a())
        right.append(b())
        right.append(b())
        left.append(a())
    return median(left), median(right)


def trial(run, expected, repeats):
    def measure():
        start = time.perf_counter_ns()
        for _ in range(repeats):
            actual = run()
            if actual != expected:
                raise AssertionError(("unexpected workload result", actual, expected))
        return (time.perf_counter_ns() - start) / 1e6
    return measure


def memory(pid):
    status = Path(f"/proc/{pid}/status")
    values = {}
    for line in status.read_text().splitlines():
        if line.startswith(("VmHWM:", "VmRSS:")):
            name, value, unit = line.split()
            if unit != "kB" or int(value) <= 0:
                raise ValueError(line)
            values[name.rstrip(":") + "_KiB"] = int(value)
    if len(values) != 2:
        raise ValueError(f"missing memory counters in {status}")
    return values


def portal_trial(stack, conn, size):
    # Pipeline Execute frames (including the final empty batch) to measure the
    # server's total resume work without one network round trip per page.
    sock = stack.enter_context(socket.socket(fileno=os.dup(conn.pgconn.socket)))
    sock.settimeout(5)
    reader = stack.enter_context(sock.makefile("rb"))
    batch = 4
    request = (wire.parse("", f"SELECT k FROM t WHERE k <= {size} ORDER BY k") + wire.bind("", "")
               + wire.execute("", batch) * (size // batch + 1) + wire.message(b"S"))
    frames = [wire.PARSED, wire.BOUND]
    for key in range(1, size + 1):
        frames.append(wire.row(str(key).encode()))
        if key % batch == 0:
            frames.append(wire.SUSPENDED)
    frames.extend([wire.complete("SELECT 0"), wire.IDLE])

    def drain():
        sock.sendall(request)
        for index, expected in enumerate(frames):
            actual = wire.receive(reader)
            if actual != expected:
                raise AssertionError(("portal", size, index, actual, expected))

    return trial(drain, None, REPEATS["portal"])


def sql_trial(conn, sql, expected, *, prepared=False):
    # libpq's explicit operations keep the Simple variant from auto-preparing.
    pg = conn.pgconn
    if prepared:
        result = pg.prepare(b"point", sql)
        if result.status != psycopg.pq.ExecStatus.COMMAND_OK:
            raise AssertionError(result.error_message)

    def rows():
        result = pg.exec_prepared(b"point", []) if prepared else pg.exec_(sql)
        if result.status != psycopg.pq.ExecStatus.TUPLES_OK or result.nfields != 1:
            raise AssertionError((sql, result.error_message))
        return [result.get_value(i, 0) for i in range(result.ntuples)]

    return trial(rows, expected, REPEATS["sql"]), rows


def workloads(stack, workspace, executable, admin_sock, state_dir, port, size, portal_rows):
    def with_env(fn, *args, **kwargs):
        old_sock = os.environ.get("ZEROLITH_ADMIN_SOCKET")
        old_state = os.environ.get("ZEROLITH_STATE_DIR")
        os.environ["ZEROLITH_ADMIN_SOCKET"] = str(admin_sock)
        os.environ["ZEROLITH_STATE_DIR"] = str(state_dir)
        try:
            return fn(*args, **kwargs)
        finally:
            if old_sock is None:
                os.environ.pop("ZEROLITH_ADMIN_SOCKET", None)
            else:
                os.environ["ZEROLITH_ADMIN_SOCKET"] = old_sock
            if old_state is None:
                os.environ.pop("ZEROLITH_STATE_DIR", None)
            else:
                os.environ["ZEROLITH_STATE_DIR"] = old_state

    branch = partial(with_env, workspace["cli"], "branch", executable=executable)
    api = partial(with_env, workspace["api"])

    def connect(name):
        dsn = local_dsn(local.HOST, port, dbname=name)
        return psycopg.connect(dsn, autocommit=True)

    parent, child = f"parent{size}", f"child{size}"
    left = branch("create", parent, "--from", "main")["id"]
    conn = stack.enter_context(connect(parent))
    conn.execute("CREATE TABLE t(k bigint PRIMARY KEY, v bigint)")
    conn.execute("INSERT INTO t VALUES " + ",".join(f"({i},{2*i})" for i in range(size, 0, -1)))

    # Fork before the timed reads. Both sides diverge, with four edits in total.
    right = branch("create", child, "--from", parent)["id"]
    conn.execute("UPDATE t SET v=1 WHERE k=20")
    other = stack.enter_context(connect(child))
    other.execute("UPDATE t SET v=2 WHERE k=21 OR k=22")
    other.execute("DELETE FROM t WHERE k=23")
    changes = {"left": [["update", "t", [20, 40], [20, 1]]],
               "right": [["update", "t", [21, 42], [21, 2]],
                         ["update", "t", [22, 44], [22, 2]], ["delete", "t", [23, 46]]]}
    # Validate the release CLI too, but exclude process startup and CLI state
    # file syncs from the measurements of the same management operations.
    if branch("diff", parent, child)["changes"] != changes:
        raise AssertionError("wrong CLI diff")
    base = "/v1/databases/" + api("GET", "/v1/context", 200)["database"]
    forks = count()

    def diff():
        return api("GET", f"{base}/diff?left={left}&right={right}", 200)["changes"]

    def fork():
        name = f"fork{size}_{next(forks)}"
        body = dict(request_id=name, name=name, source_branch_id=left)
        if api("POST", base + "/branches", 201, body)["name"] != name:
            raise AssertionError(f"wrong fork name for {name}")

    return conn, {
        "portal": portal_trial(stack, conn, portal_rows),
        "indexed_limit": sql_trial(conn, b"SELECT v FROM t ORDER BY k ASC LIMIT 5",
                                   [b"2", b"4", b"6", b"8", b"10"])[0],
        "branch_lookup": sql_trial(other, b"SELECT v FROM t WHERE k >= 19 AND k <= 23 ORDER BY k",
                                   [b"38", b"40", b"2", b"2"])[0],
        "branch_diff": trial(diff, changes, REPEATS["branch_diff"]),
        "branch_fork": trial(fork, None, REPEATS["branch_fork"]),
    }


def measure(executable, root, report):
    small_state, large_state = root / "state_small", root / "state_large"
    small_state.mkdir(mode=0o700)
    large_state.mkdir(mode=0o700)
    workspace = runpy.run_path(str(Path(__file__).with_name("local_workspace.py")))
    small_port, large_port = local.free_port(), local.free_port()
    metrics = report["metrics"]
    ratios = report["ratios"]
    with (tempfile.TemporaryDirectory(dir="/tmp", prefix="zdb-sock.") as sock_dir,
          local.configured(root)):
        small_sock = Path(sock_dir) / "small.sock"
        large_sock = Path(sock_dir) / "large.sock"
        with (local.running(executable, root / "data_small", small_port,
                            ZEROLITH_ADMIN_SOCKET=str(small_sock), ZEROLITH_STATE_DIR=str(small_state)),
              local.running(executable, root / "data_large", large_port,
                            ZEROLITH_ADMIN_SOCKET=str(large_sock), ZEROLITH_STATE_DIR=str(large_state)) as (proc, _),
              ExitStack() as stack):
            _, small = workloads(stack, workspace, executable, small_sock, small_state, small_port,
                                 DIMENSIONS["small_rows"], DIMENSIONS["small_portal_rows"])
            conn, large = workloads(stack, workspace, executable, large_sock, large_state, large_port,
                                    DIMENSIONS["large_rows"], DIMENSIONS["large_portal_rows"])
            for name, ceiling in [("portal", 9), ("indexed_limit", 3), ("branch_lookup", 3),
                                  ("branch_diff", 3), ("branch_fork", 3)]:
                a, b = abba(small[name], large[name])
                metrics[f"{name}_small_ms"] = a
                metrics[f"{name}_large_ms"] = b
                ratios[name] = check_scaling(a, b, ceiling)

            point = b"SELECT v FROM t WHERE k = 500"
            expected = [b"1000"]
            simple, rows = sql_trial(conn, point, expected)
            for name, sql in [("range", b"SELECT v FROM t WHERE k >= 500 AND k <= 500"), ("prepared", point)]:
                variant, other_rows = sql_trial(conn, sql, expected, prepared=name == "prepared")
                a, b = abba(simple, variant)
                metrics[f"simple_vs_{name}_ms"] = a
                metrics[f"{name}_ms"] = b
                ratios[name] = check_parity(rows(), other_rows(), a, b)
            metrics.update(memory(proc.pid))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", type=Path, required=True)
    parser.add_argument("--save-baseline", type=Path)
    parser.add_argument("--compare-baseline", type=Path)
    parser.add_argument("--max-regression-ratio", type=float, default=1.5)
    args = parser.parse_args()
    if not math.isfinite(args.max_regression_ratio) or args.max_regression_ratio <= 0:
        parser.error("--max-regression-ratio must be finite and positive")
    baseline = None
    if args.compare_baseline:
        if (args.compare_baseline.resolve() == EVIDENCE.resolve()
                and (args.save_baseline is None or args.save_baseline.resolve() != EVIDENCE.resolve())):
            parser.error(f"--compare-baseline must be separate from {EVIDENCE} so failed runs preserve the reference")
        baseline = json.loads(args.compare_baseline.read_text())
        if (baseline.get("passed") is not True or baseline.get("repeats_per_trial") != REPEATS
                or baseline.get("dimensions", DIMENSIONS) != DIMENSIONS
                or not isinstance(baseline.get("metrics"), dict)):
            raise ValueError("expected a passing baseline with the same trial sizes and dimensions")
    executable = args.bin.resolve()
    report = {
        "dimensions": DIMENSIONS,
        "repeats_per_trial": REPEATS,
        "environment": {
            "platform": platform.platform(),
            "executable_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
        },
        "metrics": {},
        "ratios": {},
        "passed": False,
    }
    EVIDENCE.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory() as directory:
            measure(executable, Path(directory), report)
        if baseline is not None:
            check_baseline(report["metrics"], baseline["metrics"], args.max_regression_ratio)
        report["passed"] = True
    except Exception as exc:
        report["error"] = str(exc)
        raise
    finally:
        output = json.dumps(report, indent=2, allow_nan=False) + "\n"
        EVIDENCE.write_text(output)
    if args.save_baseline:
        args.save_baseline.parent.mkdir(parents=True, exist_ok=True)
        args.save_baseline.write_text(output)
    print(output, end="")


if __name__ == "__main__":
    main()
