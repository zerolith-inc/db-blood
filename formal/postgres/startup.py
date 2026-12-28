"""Exercise authenticated libpq and pgJDBC startup on a disposable loopback server."""
from contextlib import ExitStack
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


frames = runpy.run_path(str(Path(__file__).with_name("simple_frames.py")))
complete, string = frames["complete"], frames["string"]
IDLE = (b"Z", b"I")
ACTIVE = (b"Z", b"T")
UNSUPPORTED = (b"E", [b"C0A000"])

# Session, stage, SQL, expected ParameterStatus (None means no notification).
SETTINGS = [
    ("peer", "peer change", "SET application_name = 'second'", "second"),
    ("first", "unchanged", "SET application_name = 'first'", None),
    ("first", "driver name", "SET application_name = 'PostgreSQL JDBC Driver'", "PostgreSQL JDBC Driver"),
    ("first", "escaped", "SET application_name TO 'a''猫'", r"a'\xe7\x8c\xab"),
    ("first", "repeat escaped", "SET application_name TO 'a''猫'", None),
    ("first", "clear", "SET application_name = ''", ""),
    ("first", "restore", "SET application_name = DEFAULT", "first"),
    ("first", "change", "SET application_name = 'second'", "second"),
    ("first", "default", "SET application_name = DEFAULT", "first"),
    ("first", "repeat default", "SET application_name TO DEFAULT", None),
    ("first", "literal", "SET application_name = 'DEFAULT'", "DEFAULT"),
    ("first", "integer", "SET application_name = 123", "123"),
    ("first", "normalized", "SET application_name = 00123", None),
    ("first", "zero", "SET application_name = 0", "0"),
    ("first", "negative", "SET application_name = -1", "-1"),
    ("first", "decimal", "SET application_name = 3.40", "3.40"),
    ("first", "exponent", "SET application_name = 1E+2", "1E+2"),
    ("first", "identifier", "SET application_name = MiXeD", "mixed"),
    ("peer", "peer unchanged", "SET application_name = 'second'", None),
    ("peer", "peer default", "SET application_name = DEFAULT", "peer"),
]
BOUNDARIES = [
    ("begin", "BEGIN"),
    ("transaction", "SET application_name = 'tx'"),
    ("rollback", "ROLLBACK"),
    ("after rollback", "SET application_name = 'mixed'"),
    ("batch", "SET application_name = 'multi'; SET application_name = 'end'"),
    ("after batch", "SET application_name = 'mixed'"),
]


def status(name):
    return b"S", string("application_name") + string(name)


def verify_jdbc(actual, *, local):
    def expect(stage, expected):
        if actual[stage] != expected:
            raise AssertionError((stage, expected, actual[stage]))

    expect("peer", "peer")
    expect("first", "first")
    expect("pgJDBC", [
        "42.7.8", "server_version=18.7", "client_encoding=UTF8", "DateStyle=ISO, MDY",
        "TimeZone=UTC", "application_name=PostgreSQL JDBC Driver", "IDLE",
    ])
    done = complete("SET")
    for _, stage, _, changed in SETTINGS:
        expect(stage, [done, IDLE] if changed is None else [done, status(changed), IDLE])

    # Only the candidate may lack these forms. Validate recovery independently
    # for each missing form and keep the difference visible to the caller.
    gaps = []
    expect("begin", [complete("BEGIN"), ACTIVE])
    if local and actual["transaction"][0] == UNSUPPORTED:
        gaps.append("transaction")
        expect("transaction", [UNSUPPORTED, (b"Z", b"E")])
        expect("rollback", [complete("ROLLBACK"), IDLE])
    else:
        expect("transaction", [done, status("tx"), ACTIVE])
        expect("rollback", [complete("ROLLBACK"), status("mixed"), IDLE])
    expect("after rollback", [done, IDLE])
    if local and actual["batch"][0] == UNSUPPORTED:
        gaps.append("batch")
        expect("batch", [UNSUPPORTED, IDLE])
        expect("after batch", [done, IDLE])
    else:
        expect("batch", [done, done, status("end"), IDLE])
        expect("after batch", [done, status("mixed"), IDLE])
    return gaps


def jdbc_mutations(actual):
    yield "first", "peer"
    yield "peer", "first"
    for i, wrong in enumerate(["42.7.7", "server_version=18.6", "client_encoding=LATIN1",
                               "DateStyle=ISO, DMY", "TimeZone=Asia/Tokyo", "application_name=", "OPEN"]):
        reply = actual["pgJDBC"].copy()
        reply[i] = wrong
        yield "pgJDBC", reply

    # Corrupt every changed value or insert the exact redundant notification.
    current = {"first": "first", "peer": "peer"}
    for session, stage, _, changed in SETTINGS:
        wrong = current[session]
        if changed is not None:
            current[session] = changed
        yield stage, [actual[stage][0], status(wrong), IDLE]
    done, name, ready = actual["driver name"]
    yield "driver name", [name, done, ready]
    yield "driver name", [done, ready]
    yield "driver name", [done, name, name, ready]
    yield "driver name", [complete("RESET"), name, ready]
    yield "driver name", [done, name, ACTIVE]
    yield "peer default", [done, status("first"), ready]
    yield "begin", [complete("BEGIN"), IDLE]
    yield "transaction", [*actual["transaction"][:-1], IDLE]
    yield "rollback", [complete("ROLLBACK"), status("tx"), IDLE]
    yield "after rollback", [done, status("mixed"), IDLE]
    yield "batch", [*actual["batch"][:-1], status("multi"), IDLE]
    yield "after batch", [done, status("end"), IDLE]


def jdbc_startup(port, passfile, *, local=False):
    # Check status ordering and suppression independently of the driver's cache.
    params = dict(host="127.0.0.1", port=port, dbname="main", user="postgres",
                  sslmode="disable", gssencmode="disable", require_auth="scram-sha-256",
                  passfile=str(passfile), connect_timeout=5, max_protocol_version="3.0", autocommit=True)
    actual = {}
    with ExitStack() as stack:
        sessions = {}
        for name in ("first", "peer"):
            conn = stack.enter_context(psycopg.connect(**params, application_name=name))
            actual[name] = conn.info.parameter_status("application_name")
            sock = stack.enter_context(socket.socket(fileno=os.dup(conn.pgconn.socket)))
            sock.settimeout(5)
            sessions[name] = conn, sock, stack.enter_context(sock.makefile("rb"))
        reply = subprocess.check_output(["jdbc-startup", str(port)], text=True, timeout=20,
                                        env=dict(os.environ, PGPASSFILE=str(passfile)))
        actual["pgJDBC"] = reply.splitlines()

        def query(session, stage, sql):
            _, sock, reader = sessions[session]
            sock.sendall(frames["message"](b"Q", string(sql)))
            response = []
            while not response or response[-1][0] != b"Z":
                response.append(frames["receive"](reader))
            actual[stage] = response

        for session, stage, sql, _ in SETTINGS:
            query(session, stage, sql)
        for stage, sql in BOUNDARIES:
            query("first", stage, sql)
        for conn, _, reader in sessions.values():
            conn.close()
            if reader.read(1):
                raise AssertionError("trailing frame after SET")

    gaps = verify_jdbc(actual, local=local)
    count = 0
    for stage, changed in jdbc_mutations(actual):
        try:
            verify_jdbc({**actual, stage: changed}, local=local)
        except AssertionError as exc:
            if exc.args != ((stage, actual[stage], changed),):
                raise
            count += 1
        else:
            raise AssertionError(("missed startup mutation", stage, changed))
    server = "M6 local" if local else "PostgreSQL 18.7"
    if local:
        for stage in ("transaction", "batch"):
            outcome = "0A000, compatibility pending" if stage in gaps else "matched PostgreSQL"
            print(f"{server}: SET {stage} {outcome}.")
    print(f"{server}: SET transaction, rollback and batch checked, {count} startup mutations rejected.")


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
    print("PostgreSQL 18.7: pgJDBC startup and standalone application_name changes matched.")
