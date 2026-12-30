"""Private PostgreSQL 18.7 clusters for reference and calibration runs."""
import json
import os
import subprocess
import tempfile
import time
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

import psycopg
from psycopg import pq

PG_ARGS = ["-h", "", "-p", "5432", "-c", "TimeZone=UTC", "-c", "DateStyle=ISO,YMD",
           "-c", "IntervalStyle=postgres", "-c", "statement_timeout=30s"]


def socket_dsn(directory):
    return psycopg.conninfo.make_conninfo(host=str(directory), port=5432, user="postgres",
                                          dbname="postgres", connect_timeout=3)


@contextmanager
def endpoint(directory, launcher=None):
    directory.mkdir()
    if launcher:
        cmd = [launcher, directory]
    else:
        subprocess.run(["initdb", "-D", directory, "--no-locale", "-E", "UTF8", "-U", "postgres",
                        "--auth-local=trust", "--auth-host=reject"], check=True, stdout=subprocess.DEVNULL)
        cmd = ["postgres", "-D", directory, "-k", directory, *PG_ARGS]
    dsn = socket_dsn(directory)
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


def clear_pg_env():
    for key in list(os.environ):
        if key.startswith("PG"):
            del os.environ[key]


@contextmanager
def reference_dsn():
    """Use the suite's private socket or start a standalone cluster."""
    clear_pg_env()
    if socket := os.environ.get("ZDB_REFERENCE_SOCKET"):
        yield socket_dsn(socket)
    else:
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, endpoint(Path(tmp) / "ref") as dsn:
            yield dsn
