"""Calibrate the register checker on PostgreSQL replicas. No Blood HA evidence."""
from contextlib import ExitStack
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import time

observations = runpy.run_path(str(Path(__file__).with_name("register.py")))["observations"]


def run(*args):
    # No inherited libpq settings, services or implicit password prompts.
    env = {"PATH": os.environ["PATH"], "LC_ALL": "C", "PGCONNECT_TIMEOUT": "5"}
    return subprocess.run(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          check=True, text=True, timeout=30).stdout.strip()


def ctl(node, *args):
    run("pg_ctl", "-D", node / "data", "-w", "-t", "20", "-s", *args)


def start(node, primary=False):
    options = f"-h '' -k {node} -c TimeZone=UTC"
    if primary:
        options += " -c synchronous_standby_names='ANY 1 (b,c)' -c synchronous_commit=remote_apply"
    ctl(node, "-o", options, "-l", node / "log", "start")


def cleanup(node):
    if (node / "data/postmaster.pid").exists():
        ctl(node, "-m", "immediate", "stop")


def sql(node, command):
    return run("psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-h", node, "-U", "postgres",
               "-d", "postgres", "-c", command)


def wait(node, condition):
    deadline = time.monotonic() + 15
    while sql(node, condition) != "t":
        if time.monotonic() >= deadline:
            raise TimeoutError((node, condition))
        time.sleep(0.05)


def sample(node, command="SELECT v FROM reg"):
    # Each successful psql invocation includes the implicit transaction's completion.
    start_ns = time.monotonic_ns()
    value = int(sql(node, command))
    return (start_ns, time.monotonic_ns()), value


def check(writes, reads, allowed):
    intervals, values = zip(*(writes + reads))
    if values[:2] != (1, 2):
        raise AssertionError(values)
    legal = set(observations(intervals, ("ack", "ack")))
    if (values[2:] in legal) != allowed:
        raise AssertionError((intervals, values, legal, allowed))


def exercise(root, stack):
    a, b, c = (root / name for name in "abc")
    for node in (a, b, c):
        node.mkdir()
        stack.callback(cleanup, node)
    run("initdb", "-D", a / "data", "-U", "postgres", "--no-locale", "-E", "UTF8",
        "--auth-local=trust", "--auth-host=reject")
    start(a, primary=True)
    if sql(a, "SHOW server_version_num") != "180007":
        raise AssertionError("Expected PostgreSQL 18.7")
    for node in (b, c):
        run("pg_basebackup", "-D", node / "data", "-R", "-c", "fast", "-w",
            "-d", f"host={a} user=postgres application_name={node.name}")
        start(node)
    both = ("SELECT count(DISTINCT application_name) = 2 FROM pg_stat_replication "
            "WHERE state = 'streaming' AND sync_state = 'quorum' AND application_name IN ('b','c')")
    wait(a, both)
    sql(a, "CREATE TABLE reg(v int NOT NULL)")
    ctl(b, "-m", "immediate", "stop")
    first = sample(a, "INSERT INTO reg VALUES (1) RETURNING v")
    boundary = sql(a, "SELECT pg_current_wal_flush_lsn()")
    start(b)
    wait(a, both)
    wait(b, f"SELECT pg_last_wal_replay_lsn() >= '{boundary}'::pg_lsn")
    recovered = sample(b)

    # Hold B at the old value. Only C can now satisfy remote_apply.
    sql(b, "SELECT pg_wal_replay_pause()")
    wait(b, "SELECT pg_get_wal_replay_pause_state() = 'paused'")
    second = sample(a, "UPDATE reg SET v = 2 RETURNING v")
    synced = sample(c)
    stale = sample(b)
    ctl(a, "-m", "immediate", "stop")
    ctl(c, "promote")
    wait(c, "SELECT NOT pg_is_in_recovery()")
    promoted = sample(c)

    check([first, second], [recovered, synced, promoted], True)
    if stale[1] != recovered[1]:
        raise AssertionError(("paused standby did not retain the old value", stale))
    check([first, second], [recovered, synced, stale, promoted], False)
    print(f"PostgreSQL replicas: 3 nodes, 2 acknowledged writes, reads {recovered[1]}, "
          f"{synced[1]}, {promoted[1]} after promotion, stale read {stale[1]} rejected.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="zdb-replicas.", dir="/tmp") as tmp, ExitStack() as stack:
        exercise(Path(tmp), stack)
