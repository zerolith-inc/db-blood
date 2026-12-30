"""Replayable bounded SQL, branch and portal probes over real loopback connections."""
import argparse
import json
import math
import os
import random
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, closing
from dataclasses import asdict, dataclass
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent / "postgres"))
from harness import local, wire
from harness.sql import local_dsn

SHAPES = ("point", "range", "composite", "top", "prepared", "in", "portal", "rollback", "branch")
SCAN = "SELECT k, v FROM items WHERE "
PARENT_ROWS = "SELECT k, v FROM items ORDER BY k"
FORK = ["branch", "create", "trial", "--from", "main", "--json"]


@dataclass(frozen=True)
class Query:
    sql: str
    equivalent: str | None = None
    params: tuple = ()
    batch: int = 0
    expected: tuple | None = None


@dataclass(frozen=True)
class Case:
    shape: str
    size: int
    setup: tuple
    queries: tuple


def generate(seed, index):
    # Shuffle each block independently so replay is O(1) and covers every family.
    block, offset = divmod(index, len(SHAPES))
    shapes = list(SHAPES)
    random.Random(f"{seed}:block:{block}").shuffle(shapes)
    shape = shapes[offset]
    rng = random.Random(f"{seed}:case:{index}")
    n = rng.randint(32, 192)
    k = rng.randrange(n)
    end = rng.randint(k + 1, n)
    limit = rng.randint(1, 12)
    order = rng.choice(("ASC", "DESC"))
    values = [f"({i},{i % 7},{3 * i})" for i in range(n)]
    rng.shuffle(values)
    setup = ("CREATE TABLE items(k int PRIMARY KEY, g int, v int)",
             "CREATE INDEX grouped ON items(g, k)",
             "INSERT INTO items VALUES " + ",".join(values))

    def read(predicate, suffix="", expected=None):
        return Query(SCAN + predicate + suffix,
                     SCAN + re.sub(r"\bk\b", "(k + 0)", predicate) + suffix, expected=expected)

    if shape == "point":
        queries = [read(f"k = {k}"), read(f"k = {n}")]
    elif shape == "range":
        queries = [read(f"k >= {k} AND k < {end}")]
    elif shape == "composite":
        queries = [read(f"g = {k % 7} AND k = {k}"),
                   read(f"g = {k % 7} AND k >= {k}", f" ORDER BY k {order} LIMIT {limit}")]
    elif shape == "top":
        queries = [read(f"k >= {k}", f" ORDER BY k {order} LIMIT {limit}")]
    elif shape == "prepared":
        queries = [Query(SCAN + "k = %s", SCAN + f"k = {key}", (key,)) for key in (k, end)]
    elif shape == "in":
        keys = rng.choices(range(n + 1), k=rng.randint(2, 18))
        queries = [read("k IN (" + ",".join(map(str, keys)) + ")")]
    elif shape == "portal":
        queries = [Query(f"SELECT k FROM items ORDER BY k {order}",
                         f"SELECT k FROM items ORDER BY k + 0 {order}", batch=limit)]
    else:
        def changed(*rows):
            return read(f"k IN ({k},{n})", " ORDER BY k", rows)

        original, inserted = (k, 3 * k), (n, n)
        updated = changed((k, -1), inserted)
        queries = [
            Query("BEGIN"), Query(f"INSERT INTO items VALUES ({n},0,{n}) RETURNING k, v", expected=(inserted,)),
            Query("SAVEPOINT keep"), Query(f"DELETE FROM items WHERE k = {k}"),
            changed(inserted), Query("ROLLBACK TO keep"), changed(original, inserted),
            Query(f"UPDATE items SET v = -1 WHERE k = {k}"), updated,
            Query("COMMIT" if shape == "branch" else "ROLLBACK"),
            updated if shape == "branch" else changed(original),
        ]
    return Case(shape, n, setup, tuple(queries))


def portal_rows(conn, sql, count, batch):
    """Fetch one non-null integer column, checking every portal suspension."""
    full, tail = divmod(count, batch)
    request = (wire.parse("", sql) + wire.bind("", "") + wire.execute("", batch) * full
               + wire.execute("") + wire.message(b"S"))
    rows = []
    with socket.socket(fileno=os.dup(conn.pgconn.socket)) as sock, sock.makefile("rb") as stream:
        sock.settimeout(5)
        sock.sendall(request)

        def expect(frame):
            actual = wire.receive(stream)
            if actual != frame:
                raise AssertionError(("portal mismatch", frame, actual))

        expect(wire.PARSED)
        expect(wire.BOUND)
        for i in range(full + 1):
            for _ in range(batch if i < full else tail):
                tag, body = wire.receive(stream)
                if tag != b"D" or wire.row(body[6:]) != (tag, body):
                    raise AssertionError(("portal row mismatch", tag, body))
                rows.append((int(body[6:]),))
            expect(wire.SUSPENDED if i < full else wire.complete(f"SELECT {tail}"))
        expect(wire.IDLE)
    return rows


def check_time(elapsed, maximum, reference=None):
    # Ignore ratios dominated by sub-millisecond timing noise and scheduler jitter.
    bound = maximum if reference is None else min(maximum, max(50.0, 50 * reference))
    if elapsed > bound:
        raise AssertionError(f"latency cliff {elapsed:g} ms > {bound:g} ms (reference {reference})")


def check_rows(actual, expected, *, ordered):
    if not ordered:
        actual, expected = sorted(actual), sorted(expected)
    if actual != expected:
        raise AssertionError(("row mismatch", actual, expected))


def execute(conn, query, size):
    start = time.perf_counter_ns()
    if query.batch:
        rows = portal_rows(conn, query.sql, size, query.batch)
    else:
        cursor = conn.execute(query.sql, query.params or None, prepare=bool(query.params))
        rows = cursor.fetchall() if cursor.description else [(cursor.statusmessage,)]
    return rows, (time.perf_counter_ns() - start) / 1e6


def exercise(args, case, conn, pg, timings):
    def measured(query):
        entry = {"sql": query.sql}
        timings.append(entry)
        rows, elapsed = execute(conn, query, case.size)
        entry["elapsed_ms"] = elapsed
        check_time(elapsed, args.max_query_ms)
        if pg is not None:
            expected, ref = execute(pg, query, case.size)
            entry["pg_ms"] = ref
            check_rows(rows, expected, ordered="ORDER BY" in query.sql)
            check_time(elapsed, args.max_query_ms, ref)
        return rows, elapsed

    for query in case.queries:
        rows, elapsed = measured(query)
        if query.expected is not None:
            check_rows(rows, list(query.expected), ordered=True)
        if query.equivalent:
            other, alt = measured(Query(query.equivalent))
            check_rows(rows, other, ordered="ORDER BY" in query.sql)
            check_time(max(elapsed, alt), args.max_query_ms, min(elapsed, alt))


def measure_fork(args, env, timings):
    entry = {"sql": "zerolith " + " ".join(FORK)}
    timings.append(entry)
    start = time.perf_counter_ns()
    subprocess.run([args.bin, *FORK],
                   env=local.server_env() | env, check=True, timeout=10, stdout=subprocess.DEVNULL)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    entry["elapsed_ms"] = elapsed
    check_time(elapsed, args.max_query_ms)


def run_case(args, root, case, pg_dsn, timings):
    # A fresh store makes committed cases independent of all prior choices.
    port = local.free_port()
    (root / "state").mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="zdb-sock.") as sock_dir:
        env = {"ZEROLITH_ADMIN_SOCKET": str(Path(sock_dir) / "admin.sock"),
               "ZEROLITH_STATE_DIR": str(root / "state")}
        with local.running(args.bin, root / "db", port, **env) as (proc, main), ExitStack() as stack:
            pg = stack.enter_context(closing(psycopg.connect(pg_dsn, autocommit=True))) if pg_dsn else None
            for sql in case.setup:
                main.execute(sql)
                if pg is not None:
                    pg.execute(sql)
            conn = main
            if case.shape == "branch":
                original = main.execute(PARENT_ROWS).fetchall()
                measure_fork(args, env, timings)
                dsn = local_dsn(local.HOST, port, dbname="trial")
                conn = stack.enter_context(closing(psycopg.connect(dsn, autocommit=True)))
            exercise(args, case, conn, pg, timings)
            if conn is not main:
                conn.close()
                check_rows(main.execute(PARENT_ROWS).fetchall(), original, ordered=True)
            if pg is not None:
                pg.execute("DROP TABLE items")
            local.stop(proc, main, signal.SIGTERM)


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin", required=True)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--cases", type=int, default=40)
    parser.add_argument("--max-query-ms", type=float, default=1500.0)
    parser.add_argument("--compare-pg", action="store_true")
    parser.add_argument("--replay-case", type=int, help="Run only this zero-based case index")
    parser.add_argument("--output", type=Path, default=Path("target/evidence/perf-fuzz.json"))
    args = parser.parse_args(argv)
    if args.cases < 1 or (args.replay_case is not None and args.replay_case < 0):
        parser.error("expected positive --cases and nonnegative --replay-case")
    if not math.isfinite(args.max_query_ms) or args.max_query_ms <= 0:
        parser.error("expected finite positive --max-query-ms")
    return args


def cases(args):
    for index in range(args.cases) if args.replay_case is None else [args.replay_case]:
        yield index, generate(args.seed, index)


def replay(args, index):
    cmd = ["python3", "-I", "formal/perf_fuzz.py", "--bin", args.bin, "--seed", str(args.seed),
           "--replay-case", str(index), "--max-query-ms", str(args.max_query_ms)]
    return shlex.join(cmd + (["--compare-pg"] if args.compare_pg else []))


def main(argv):
    args = arguments(argv)
    report = dict(seed=args.seed, compare_pg=args.compare_pg, max_query_ms=args.max_query_ms, cases=[])
    with tempfile.TemporaryDirectory() as tmp, local.configured(Path(tmp)), ExitStack() as stack:
        root = Path(tmp)
        pg_dsn = None
        if args.compare_pg:
            port = local.free_port()
            stack.enter_context(local.postgres_reference(root, port))
            pg_dsn = local_dsn(local.HOST, port)
        for index, case in cases(args):
            record = dict(index=index, shape=case.shape, size=case.size, timings=[])
            report["cases"].append(record)
            try:
                with tempfile.TemporaryDirectory(dir=root) as directory:
                    run_case(args, Path(directory), case, pg_dsn, record["timings"])
            except Exception as exc:
                report["failure"] = dict(index=index, error=str(exc), replay=replay(args, index), **asdict(case))
                if case.shape == "branch":
                    report["failure"].update(fork=FORK, parent_before_and_after=PARENT_ROWS)
                print(json.dumps(report["failure"], indent=2), file=sys.stderr)
                print(replay(args, index), file=sys.stderr)
                break
    report["passed"] = "failure" not in report
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    if "failure" in report:
        return 1
    print(f"Passed {len(report['cases'])} cases (seed {args.seed}, compare_pg={args.compare_pg}) -> {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
