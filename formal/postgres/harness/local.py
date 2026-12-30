"""Authenticated loopback fixtures for the Blood and PostgreSQL clients."""
import os
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from base64 import b64encode
from contextlib import closing, contextmanager
from hashlib import pbkdf2_hmac, sha256
from hmac import digest
from threading import Timer

import psycopg

from .reference import clear_pg_env
from .sql import local_dsn

HOST = "127.0.0.1"


def free_port():
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def configure(root):
    # Never pass the client password to the server. Use the standard
    # PostgreSQL verifier format and require SCRAM on every client.
    password, salt = secrets.token_hex(24), secrets.token_bytes(16)
    salted = pbkdf2_hmac("sha256", password.encode(), salt, 4096)
    stored = sha256(digest(salted, b"Client Key", "sha256")).digest()
    server = digest(salted, b"Server Key", "sha256")
    verifier = root / "operator"
    passfile = root / "pgpass"
    for path in [verifier, passfile]:
        path.touch(mode=0o600)
    verifier.write_bytes(b"SCRAM-SHA-256$4096:" + b64encode(salt) + b"$" + b64encode(stored) + b":" + b64encode(server) + b"\n")
    passfile.write_text(f"{HOST}:*:*:postgres:{password}\n")
    os.environ.update(PGPASSFILE=str(passfile), PGREQUIREAUTH="scram-sha-256",
                      ZEROLITH_ADMIN_FILE=str(verifier))


@contextmanager
def configured(root):
    """Restore the caller's libpq environment after a disposable probe."""
    previous = {key: value for key, value in os.environ.items()
                if key.startswith("PG") or key == "ZEROLITH_ADMIN_FILE"}
    try:
        clear_pg_env()
        configure(root)
        yield
    finally:
        clear_pg_env()
        os.environ.pop("ZEROLITH_ADMIN_FILE", None)
        os.environ.update(previous)


def init_cluster(data):
    subprocess.run(["initdb", "-D", data, "-U", "postgres", "--no-locale", "-E", "UTF8",
                    "--auth-local=trust", "--auth-host=reject"], check=True, stdout=subprocess.DEVNULL)


@contextmanager
def postgres_reference(root, port):
    """Use the configured verifier on TCP. Only bootstrap uses the private Unix socket."""
    data = root / "pg"
    if template := os.environ.get("ZDB_PROBE_TEMPLATE"):
        # Copy before starting PostgreSQL. Never link writable database files.
        shutil.copytree(template, data)
    else:
        init_cluster(data)
    (data / "pg_hba.conf").write_text(
        "local postgres postgres trust\nhostnossl main postgres 127.0.0.1/32 scram-sha-256\n"
    )
    ctl = ["pg_ctl", "-D", data, "-w", "-s"]
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="zdb-pg.") as sock:
        try:
            options = f"-k {sock} -h {HOST} -p {port}"
            subprocess.run([*ctl, "-o", options, "-l", root / "log", "start"], check=True)
            with psycopg.connect(host=sock, port=port, user="postgres", dbname="postgres",
                                 require_auth="none", autocommit=True) as admin:
                if admin.info.server_version != 180007:
                    raise AssertionError("expected PostgreSQL 18.7")
                admin.execute("CREATE DATABASE main")
                verifier = (root / "operator").read_text().strip()
                admin.execute(psycopg.sql.SQL("ALTER ROLE postgres PASSWORD {}").format(verifier))
            yield
        finally:
            if (data / "postmaster.pid").exists():
                subprocess.run([*ctl, "-m", "immediate", "stop"], check=True)


def server_env():
    return {name: value for name, value in os.environ.items() if not name.startswith("PG")}


def command(executable, data, port):
    return [executable, "start", "--data-dir", data, "--port", str(port)]


def wait_postgres(proc, dsn, *, timeout=15.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while proc.poll() is None:
        try:
            return psycopg.connect(dsn, autocommit=True)
        except psycopg.OperationalError as exc:
            if time.monotonic() >= deadline:
                raise TimeoutError("PostgreSQL startup") from exc
            time.sleep(interval)
    return None


def terminate_process(proc, *, timeout=5.0):
    if proc is None:
        return None
    pre_exit = proc.poll()
    if pre_exit is not None:
        return pre_exit
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    return None


@contextmanager
def running(executable, data, port, **extra_env):
    dsn = local_dsn(HOST, port)
    with subprocess.Popen(command(executable, data, port), env=server_env() | extra_env, stdin=subprocess.DEVNULL) as proc:
        # libpq's connect_timeout does not bound a blocked Simple Query.
        watchdog = Timer(60, proc.kill)
        watchdog.start()
        try:
            conn = wait_postgres(proc, dsn, timeout=15.0, interval=0.05)
            if conn is None:
                raise AssertionError(("exited before PostgreSQL readiness", proc.returncode))
            # Never retry a SQL mismatch after a successful handshake.
            with closing(conn):
                yield proc, conn
        finally:
            watchdog.cancel()
            if proc.poll() is None:
                proc.kill()


def stop(proc, conn, sig):
    if proc.poll() is not None:
        raise AssertionError(("exited before signal", sig, proc.returncode))
    proc.send_signal(sig)
    if sig == signal.SIGTERM:
        # Permit both abort and drain. Disconnect without COMMIT or ROLLBACK.
        conn.close()
    expected = 0 if sig == signal.SIGTERM else -signal.SIGKILL
    if proc.wait(timeout=10) != expected:
        raise AssertionError(("shutdown", sig, expected, proc.returncode))


def reference_wait(holder, deadline):
    # PostgreSQL buffers the prefix. Observe the wait in this private cluster.
    while not holder.execute("SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                             "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))").fetchone()[0]:
        if time.monotonic() >= deadline:
            raise AssertionError("missing PostgreSQL lock wait")
        time.sleep(0.005)
