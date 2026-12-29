"""Exercise authenticated libpq and pgJDBC startup on a disposable loopback server."""
from contextlib import ExitStack
import os
from pathlib import Path
import runpy
import secrets
import socket
import ssl
from struct import pack
import subprocess
import tempfile
import warnings

import psycopg
from psycopg.pq import TransactionStatus


def check(label, actual, expected):
    if actual != expected:
        raise AssertionError(f"{label}: expected {expected!r}, got {actual!r}")


frames = runpy.run_path(str(Path(__file__).with_name("simple_frames.py")))
complete, string = frames["complete"], frames["string"]
IDLE = (b"Z", b"I")
ACTIVE = (b"Z", b"T")
FAILED = (b"Z", b"E")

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


def status(name):
    return b"S", string("application_name") + string(name)


SET = complete("SET")
BEGIN = complete("BEGIN")
ROLLBACK = complete("ROLLBACK")
COMMIT = complete("COMMIT")
NO_TX = (b"N", [b"SWARNING", b"VWARNING", b"C25P01", b"Mthere is no transaction in progress"])
NESTED = (b"N", [b"SWARNING", b"VWARNING", b"C25001", b"Mthere is already a transaction in progress"])
# One row per Query, including all frames through ReadyForQuery.
BOUNDARIES = [
    ("first", "begin", "BEGIN", [BEGIN, ACTIVE]),
    ("first", "transaction", "SET application_name = 'tx'", [SET, status("tx"), ACTIVE]),
    ("peer", "peer during tx", "SET application_name = DEFAULT", [SET, IDLE]),
    ("first", "rollback", "ROLLBACK", [ROLLBACK, status("mixed"), IDLE]),
    ("first", "after rollback", "SET application_name = 'mixed'", [SET, IDLE]),
    ("first", "batch", "SET application_name = 'multi'; SET application_name = 'end'",
     [SET, SET, status("end"), IDLE]),
    ("first", "after batch", "SET application_name = 'mixed'", [SET, status("mixed"), IDLE]),
    ("first", "net zero", "SET application_name = DEFAULT; SET application_name = 'mixed'", [SET, SET, IDLE]),
    ("first", "default in tx", "BEGIN; SET application_name = DEFAULT", [BEGIN, SET, status("first"), ACTIVE]),
    ("first", "repeat in tx", "SET application_name = DEFAULT", [SET, ACTIVE]),
    ("first", "error", "SELECT * FROM absent", [(b"E", [b"C42P01", b"P15"]), status("mixed"), FAILED]),
    ("first", "blocked", "SET application_name = 'bad'", [(b"E", [b"C25P02"]), FAILED]),
    ("first", "abort", "ROLLBACK", [ROLLBACK, IDLE]),
    ("first", "implicit failure", "SET application_name = 'tmp'; SELECT * FROM absent; SET application_name = 'bad'",
     [SET, (b"E", [b"C42P01", b"P45"]), IDLE]),
    ("first", "commit prefix", "BEGIN; SET application_name = 'a'; COMMIT; SET application_name = 'b'; SELECT * FROM absent",
     [BEGIN, SET, COMMIT, SET, (b"E", [b"C42P01", b"P86"]), status("a"), IDLE]),
    ("first", "clear in tx", "BEGIN; SET application_name = ''", [BEGIN, SET, status(""), ACTIVE]),
    ("first", "commit", "COMMIT", [COMMIT, IDLE]),
    ("first", "from empty", "BEGIN; SET application_name = 'x'", [BEGIN, SET, status("x"), ACTIVE]),
    ("first", "syntax error", "SELCT 1", [(b"E", [b"C42601", b"P1"]), status(""), FAILED]),
    ("first", "failed commit", "COMMIT", [ROLLBACK, IDLE]),
    ("first", "restore startup", "SET application_name = DEFAULT", [SET, status("first"), IDLE]),
    ("first", "idle commit", "COMMIT", [NO_TX, COMMIT, IDLE]),
    ("first", "idle rollback", "ROLLBACK", [NO_TX, ROLLBACK, IDLE]),
    ("first", "implicit commit", "SET application_name = 'foo'; COMMIT", [SET, NO_TX, COMMIT, status("foo"), IDLE]),
    ("first", "implicit rollback", "SET application_name = 'a'; ROLLBACK", [SET, NO_TX, ROLLBACK, IDLE]),
    ("first", "promote", "SET application_name = 'a'; BEGIN; ROLLBACK", [SET, BEGIN, ROLLBACK, IDLE]),
    ("first", "nested batch", "BEGIN; SET application_name = 'tx'; BEGIN",
     [BEGIN, SET, NESTED, BEGIN, status("tx"), ACTIVE]),
    ("first", "repeat begin", "BEGIN", [NESTED, BEGIN, ACTIVE]),
    ("first", "nested rollback", "ROLLBACK", [ROLLBACK, status("foo"), IDLE]),
    ("first", "nested change", "BEGIN; BEGIN; SET application_name = 'tx'",
     [BEGIN, NESTED, BEGIN, SET, status("tx"), ACTIVE]),
    ("first", "nested failure", "BEGIN; SELECT * FROM absent",
     [NESTED, BEGIN, (b"E", [b"C42P01", b"P22"]), status("foo"), FAILED]),
    ("first", "failed begin", "BEGIN", [(b"E", [b"C25P02"]), FAILED]),
    ("first", "commit after warning", "COMMIT", [ROLLBACK, IDLE]),
    ("first", "implicit prefix", "SET application_name = 'next'; COMMIT; SELECT * FROM absent",
     [SET, NO_TX, COMMIT, (b"E", [b"C42P01", b"P54"]), status("next"), IDLE]),
    ("first", "multiple warnings", "ROLLBACK; COMMIT; BEGIN; BEGIN; ROLLBACK",
     [NO_TX, ROLLBACK, NO_TX, COMMIT, BEGIN, NESTED, BEGIN, ROLLBACK, IDLE]),
    ("first", "notice parse error", "COMMIT; SELCT 1", [(b"E", [b"C42601", b"P9"]), IDLE]),
    ("first", "retained value", "SET application_name = 'next'", [SET, IDLE]),
]


def verify_jdbc(actual):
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

    for _, stage, _, expected in BOUNDARIES:
        expect(stage, expected)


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
    yield "transaction", [(b"E", [b"C0A000"]), FAILED]
    yield "batch", [(b"E", [b"C0A000"]), IDLE]
    yield "peer during tx", [done, status("tx"), IDLE]
    yield "net zero", [done, done, status("mixed"), IDLE]
    yield "default in tx", [BEGIN, done, status("mixed"), ACTIVE]
    yield "repeat in tx", [done, status("first"), ACTIVE]
    yield "error", [actual["error"][0], FAILED]
    yield "blocked", [done, status("bad"), ACTIVE]
    yield "abort", [ROLLBACK, status("mixed"), IDLE]
    yield "implicit failure", [done, actual["implicit failure"][1], status("tmp"), IDLE]
    yield "commit prefix", [*actual["commit prefix"][:-2], status("b"), IDLE]
    yield "clear in tx", [BEGIN, done, ACTIVE]
    yield "commit", [COMMIT, status(""), IDLE]
    yield "from empty", [BEGIN, done, IDLE]
    yield "syntax error", [status(""), actual["syntax error"][0], FAILED]
    yield "failed commit", [COMMIT, IDLE]
    yield "restore startup", [done, status("peer"), IDLE]
    yield "idle commit", [COMMIT, IDLE]
    yield "implicit commit", [SET, COMMIT, NO_TX, status("foo"), IDLE]
    yield "implicit rollback", [SET, NO_TX, ROLLBACK, status("a"), IDLE]
    yield "nested batch", [BEGIN, SET, NESTED, NESTED, BEGIN, status("tx"), ACTIVE]
    yield "repeat begin", [NO_TX, BEGIN, ACTIVE]
    yield "nested failure", [*actual["nested failure"][:-2], FAILED]
    yield "failed begin", [NESTED, *actual["failed begin"]]
    yield "commit after warning", [NO_TX, ROLLBACK, IDLE]


def transaction_clients(params):
    client = runpy.run_path(str(Path(__file__).with_name("local_server.py")))
    dsn = psycopg.conninfo.make_conninfo(**params)
    check("psql warnings", client["psql"](dsn, "SET application_name = 'foo'; COMMIT; BEGIN; BEGIN; ROLLBACK"),
          (0, b"SET\nCOMMIT\nBEGIN\nBEGIN\nROLLBACK\n", b"WARNING:  25P01\nWARNING:  25001\n"))

    with psycopg.connect(dsn, application_name="first", autocommit=True) as db:
        notices = []
        db.add_notice_handler(lambda diag: notices.append((diag.severity_nonlocalized, diag.sqlstate)))

        def query(sql, tags, warnings, name, state):
            notices.clear()
            observed = client["observe"](db.pgconn, sql)
            check(sql, observed, dict(sql=sql, results=tags, state=state))
            check(sql, notices, [("WARNING", code) for code in warnings])
            check(sql, db.info.parameter_status("application_name"), name)

        query("ROLLBACK", [{"tag": "ROLLBACK"}], ["25P01"], "first", "IDLE")
        query("SET application_name = 'foo'; COMMIT", [{"tag": "SET"}, {"tag": "COMMIT"}], ["25P01"], "foo", "IDLE")
        query("BEGIN; SET application_name = 'tx'; BEGIN", [{"tag": "BEGIN"}, {"tag": "SET"}, {"tag": "BEGIN"}],
              ["25001"], "tx", "INTRANS")
        query("SELECT * FROM absent", [{"error": "42P01", "statement_position": "15"}], [], "foo", "INERROR")
        query("BEGIN", [{"error": "25P02"}], [], "foo", "INERROR")
        query("COMMIT", [{"tag": "ROLLBACK"}], [], "foo", "IDLE")


def jdbc_startup(port, passfile, *, local=False):
    # Check status ordering and suppression independently of the driver's cache.
    params = dict(host="127.0.0.1", port=port, dbname="main", user="postgres",
                  sslmode="disable", gssencmode="disable", require_auth="scram-sha-256",
                  passfile=str(passfile), connect_timeout=5, max_protocol_version="3.0")
    actual = {}
    with ExitStack() as stack:
        sessions = {}
        for name in ("first", "peer"):
            conn = stack.enter_context(psycopg.connect(**params, application_name=name, autocommit=True))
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

        for session, stage, sql, _ in SETTINGS + BOUNDARIES:
            query(session, stage, sql)
        for conn, _, reader in sessions.values():
            conn.close()
            if reader.read(1):
                raise AssertionError("trailing frame after SET")

    # Diagnose the former compatibility gaps, including their recovery
    # frames, independently of the strict comparison on both servers.
    unsupported = (b"E", [b"C0A000"])
    gaps = []
    if actual["transaction"][0] == unsupported:
        gaps.append("transaction")
        check("rejected SET", actual["transaction"], [unsupported, FAILED])
        check("rejected rollback", actual["rollback"], [ROLLBACK, IDLE])
        check("after rejected rollback", actual["after rollback"], [SET, IDLE])
    if actual["batch"][0] == unsupported:
        gaps.append("batch")
        check("rejected batch", actual["batch"], [unsupported, IDLE])
        check("after rejected batch", actual["after batch"], [SET, IDLE])
    if gaps:
        raise AssertionError(("0A000 compatibility gap", gaps))

    verify_jdbc(actual)
    count = 0
    for stage, changed in jdbc_mutations(actual):
        try:
            verify_jdbc({**actual, stage: changed})
        except AssertionError as exc:
            if exc.args != ((stage, actual[stage], changed),):
                raise
            count += 1
        else:
            raise AssertionError(("missed startup mutation", stage, changed))
    transaction_clients(params)
    server = "M6 local" if local else "PostgreSQL 18.7"
    if local:
        for stage in ("transaction", "batch"):
            print(f"{server}: SET {stage} matched PostgreSQL.")
    print(f"{server}: transaction warnings matched via psql, libpq and Simple Query frames.")
    print(f"{server}: SET transaction, rollback and batch checked, {count} startup mutations rejected.")


def certificate(directory, name="server"):
    """Create a self-signed P-256 certificate that is valid for 127.0.0.1 only."""
    cert, key = directory / f"{name}.crt", directory / f"{name}.key"
    subprocess.run(["openssl", "req", "-quiet", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-noenc", "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", key, "-out", cert], check=True)
    return cert, key


def verified_session(port, cert, user, password, *, role=None, database="postgres"):
    """Run the startup contract. Blood logs in as a credential for the SQL role."""
    role = role or user
    with psycopg.connect(
        host="127.0.0.1", port=port, dbname=database, user=user, password=password,
        sslmode="verify-full", sslrootcert=str(cert), sslcertmode="disable",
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

        def query(sql, fields, rows, binary):
            result = db.execute(sql)
            described = [(result.pgresult.fname(i), result.pgresult.ftype(i), result.pgresult.fsize(i),
                          result.pgresult.fmod(i), result.pgresult.ftable(i), result.pgresult.ftablecol(i))
                         for i in range(result.pgresult.nfields)]
            check(sql, (result.fetchall(), result.statusmessage, described), (rows, "SELECT 1", fields))
            # The extended protocol describes the same row in binary format.
            result = db.execute(sql, binary=True).pgresult
            check(sql, [result.get_value(0, i) for i in range(result.nfields)], binary)

        query("SELECT ssl, SYSTEM_USER FROM pg_stat_ssl WHERE pid = pg_backend_pid()",
              [(b"ssl", 16, 1, -1, 12253, 2), (b"system_user", 25, -1, -1, 0, 0)],
              [(True, f"scram-sha-256:{user}")], [b"\1", f"scram-sha-256:{user}".encode()])
        db.execute("BEGIN")
        check("BEGIN", info.transaction_status, TransactionStatus.INTRANS)
        query("SELECT 42::int4, current_user, current_database(), pg_backend_pid()",
              [(b"int4", 23, 4, -1, 0, 0), (b"current_user", 19, 64, -1, 0, 0),
               (b"current_database", 19, 64, -1, 0, 0), (b"pg_backend_pid", 23, 4, -1, 0, 0)],
              [(42, role, database, pid)], [pack("!i", 42), role.encode(), database.encode(), pack("!i", pid)])
        check("after SELECT", info.transaction_status, TransactionStatus.INTRANS)
        db.execute("COMMIT")
        check("COMMIT", info.transaction_status, TransactionStatus.IDLE)


SSL_REQUEST, GSS_REQUEST = (pack("!II", 8, code) for code in (80877103, 80877104))


def packet(user, database):
    body = pack("!I", 196608) + b"".join(map(string, ("user", user, "database", database))) + b"\0"
    return pack("!I", len(body) + 4) + body


def encrypted(port, cert, **options):
    """Negotiate TLS without libpq. The caller closes the socket."""
    context = ssl.create_default_context(cafile=str(cert))
    for name, value in options.items():
        setattr(context, name, value)
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        sock.sendall(SSL_REQUEST)
        check("SSLRequest", sock.recv(1), b"S")
        return context.wrap_socket(sock, server_hostname="127.0.0.1")
    except BaseException:
        sock.close()
        raise


def rejected_startups(port, cert, user, database):
    """Check refusals on a server that requires TLS for this login."""
    def fatal(sock, code):
        with sock, sock.makefile("rb") as reader:
            check(code, frames["receive"](reader, fatal=True), (b"E", [b"C" + code.encode()]))
            check("closed", reader.read(1), b"")

    # An unknown database gives the same reply, before any challenge.
    for name in (database, "absent"):
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        sock.sendall(packet(user, name))
        fatal(sock, "28000")
    for request in (SSL_REQUEST, GSS_REQUEST):
        sock = encrypted(port, cert)
        sock.sendall(request)
        fatal(sock, "0A000")
    # Never process bytes received before the handshake as part of it.
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(SSL_REQUEST + packet(user, database))
        received = b""
        try:
            while part := sock.recv(4096):
                received += part
        except ConnectionResetError:
            pass
        check("injected startup", received.removeprefix(b"S")[:1] in (b"", b"E"), True)
    for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
        with encrypted(port, cert, minimum_version=version, maximum_version=version) as sock:
            check("TLS version", sock.version(), version.name.replace("_", "."))
    # Let the client offer TLS 1.1, so that only the server can refuse it.
    context = ssl.create_default_context(cafile=str(cert))
    context.set_ciphers("DEFAULT@SECLEVEL=0")
    with warnings.catch_warnings(), socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        warnings.simplefilter("ignore", DeprecationWarning)
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_1
        sock.sendall(SSL_REQUEST)
        check("SSLRequest", sock.recv(1), b"S")
        try:
            context.wrap_socket(sock, server_hostname="127.0.0.1")
        except ssl.SSLError as error:
            check("TLS 1.1 alert", error.reason, "TLSV1_ALERT_PROTOCOL_VERSION")
        else:
            raise AssertionError("accepted TLS 1.1")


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

    verified_session(port, work / "server.crt", "startup", password)
    rejected_startups(port, work / "server.crt", "startup", "postgres")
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
    _, key = certificate(work)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    options = (f"-k {work} -h 127.0.0.1 -p {port} -c TimeZone=UTC -c statement_timeout=10s "
               f"-c ssl=on -c ssl_cert_file={work}/server.crt -c ssl_key_file={key}")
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
