"""Exercise authenticated libpq and pgJDBC startup on a disposable loopback server."""
import os
from pathlib import Path
import runpy
import secrets
import socket
import subprocess
import tempfile

import psycopg
from psycopg.pq import TransactionStatus


def check(label, actual, expected):
    if actual != expected:
        raise AssertionError(f"{label}: expected {expected!r}, got {actual!r}")


def jdbc_startup(port, passfile):
    # Check status ordering and suppression independently of the driver's cache.
    frames = runpy.run_path(str(Path(__file__).with_name("simple_frames.py")))
    params = dict(host="127.0.0.1", port=port, dbname="main", user="postgres",
                  sslmode="disable", gssencmode="disable", require_auth="scram-sha-256",
                  passfile=str(passfile), connect_timeout=5, max_protocol_version="3.0", autocommit=True)
    with (psycopg.connect(**params, application_name="first") as db,
          psycopg.connect(**params, application_name="peer") as peer):
        check("peer application_name", peer.info.parameter_status("application_name"), "peer")
        check("fresh application_name", db.info.parameter_status("application_name"), "first")
        reply = subprocess.check_output(["jdbc-startup", str(port)], text=True, timeout=20,
                                        env=dict(os.environ, PGPASSFILE=str(passfile)))
        check("pgJDBC startup", reply.splitlines(), [
            "42.7.8", "server_version=18.7", "client_encoding=UTF8", "DateStyle=ISO, MDY",
            "TimeZone=UTC", "application_name=PostgreSQL JDBC Driver", "IDLE",
        ])

        def settings(conn, cases):
            with socket.socket(fileno=os.dup(conn.pgconn.socket)) as sock, sock.makefile("rb") as reader:
                sock.settimeout(5)
                for sql, changed in cases:
                    sock.sendall(frames["message"](b"Q", frames["string"](sql)))
                    check(sql, frames["receive"](reader), frames["complete"]("SET"))
                    if changed is not None:
                        status = frames["string"]("application_name") + frames["string"](changed)
                        check(sql, frames["receive"](reader), (b"S", status))
                    check(sql, frames["receive"](reader), (b"Z", b"I"))

        settings(peer, [("SET application_name = 'second'", "second")])
        settings(db, [
            ("SET application_name = 'first'", None),
            ("SET application_name = 'PostgreSQL JDBC Driver'", "PostgreSQL JDBC Driver"),
            ("SET application_name TO 'a''猫'", r"a'\xe7\x8c\xab"),
            ("SET application_name TO 'a''猫'", None),
            ("SET application_name = ''", ""),
            ("SET application_name = DEFAULT", "first"),
            ("SET application_name = 'second'", "second"),
            ("SET application_name = DEFAULT", "first"),
            ("SET application_name TO DEFAULT", None),
            ("SET application_name = 'DEFAULT'", "DEFAULT"),
            ("SET application_name = 123", "123"),
            ("SET application_name = 00123", None),
            ("SET application_name = 0", "0"),
            ("SET application_name = -1", "-1"),
            ("SET application_name = 3.40", "3.40"),
            ("SET application_name = 1E+2", "1E+2"),
            ("SET application_name = MiXeD", "mixed"),
        ])
        settings(peer, [("SET application_name = DEFAULT", "peer")])


def session(work, port):
    password = secrets.token_hex(32)
    with psycopg.connect(host=str(work), port=port, dbname="postgres", user="postgres",
                         autocommit=True) as admin:
        admin.execute("CREATE ROLE startup LOGIN")
        admin.pgconn.change_password(b"startup", password.encode())
        admin.execute("CREATE DATABASE main")
        jdbc_password = secrets.token_hex(32)
        admin.pgconn.change_password(b"postgres", jdbc_password.encode())
        passfile = work / "pgpass"
        passfile.touch(mode=0o600)
        passfile.write_text(f"127.0.0.1:{port}:main:postgres:{jdbc_password}\n")

    with psycopg.connect(
        host="127.0.0.1", port=port, dbname="postgres", user="startup", password=password,
        sslmode="verify-full", sslrootcert=str(work / "server.crt"), sslcertmode="disable",
        gssencmode="disable", require_auth="scram-sha-256", max_protocol_version="3.0",
        channel_binding="disable", connect_timeout=5, autocommit=True,
    ) as db:
        info = db.info
        check("server", info.server_version, 180007)
        check("protocol", db.pgconn.full_protocol_version, 30000)
        check("TLS", db.pgconn.ssl_in_use, True)
        check("password", db.pgconn.used_password, True)
        check("startup", info.transaction_status, TransactionStatus.IDLE)
        check("client_encoding", info.parameter_status("client_encoding"), "UTF8")
        check("TimeZone", info.parameter_status("TimeZone"), "UTC")
        pid = info.backend_pid
        if pid <= 0:
            raise AssertionError("missing backend PID")
        check("authenticated backend", db.execute(
            "SELECT ssl, SYSTEM_USER FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
        ).fetchall(), [(True, "scram-sha-256:startup")])
        db.execute("BEGIN")
        check("BEGIN", info.transaction_status, TransactionStatus.INTRANS)
        check("SELECT", db.execute(
            "SELECT 42::int4, current_user, current_database(), pg_backend_pid()"
        ).fetchall(), [(42, "startup", "postgres", pid)])
        check("after SELECT", info.transaction_status, TransactionStatus.INTRANS)
        db.execute("COMMIT")
        check("COMMIT", info.transaction_status, TransactionStatus.IDLE)

    jdbc_startup(port, passfile)


def run(work):
    # Keep inherited libpq connection settings away from both local connections.
    for name in list(os.environ):
        if name.startswith("PG"):
            del os.environ[name]
    data = work / "data"
    subprocess.run(["initdb", "-D", data, "-U", "postgres", "--no-locale", "-E", "UTF8",
                    "--auth-local=trust", "--auth-host=reject"], check=True, stdout=subprocess.DEVNULL)
    (data / "pg_hba.conf").write_text(
        "local postgres postgres trust\n"
        "hostnossl main postgres 127.0.0.1/32 scram-sha-256\n"
        "hostssl postgres startup 127.0.0.1/32 scram-sha-256\n"
    )
    subprocess.run(["openssl", "req", "-quiet", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-noenc", "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", data / "server.key", "-out", work / "server.crt"], check=True)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    options = (f"-k {work} -h 127.0.0.1 -p {port} -c TimeZone=UTC -c statement_timeout=10s "
               f"-c ssl=on -c ssl_cert_file={work}/server.crt")
    ctl = ["pg_ctl", "-D", data, "-w", "-s"]
    try:
        subprocess.run([*ctl, "-o", options, "-l", work / "log", "start"], check=True)
        session(work, port)
    finally:
        if (data / "postmaster.pid").exists():
            subprocess.run([*ctl, "-m", "immediate", "stop"], check=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="zdb-startup.", dir="/tmp") as directory:
        run(Path(directory))
    print("PostgreSQL startup: TLS, SCRAM-SHA-256, SELECT and session state matched.")
    print("PostgreSQL 18.7: pgJDBC startup and application_name changes matched.")
