"""Check TLS for SQL and remote management against the release process."""
from base64 import b64decode, b64encode
from contextlib import ExitStack, closing, contextmanager
from hashlib import pbkdf2_hmac, sha256
from hmac import digest
import http.client
import json
import os
from pathlib import Path
import runpy
import secrets
import signal
import socket
import ssl
from struct import pack, unpack_from
import subprocess
import sys
import tempfile
import time

import psycopg

HERE = Path(__file__).resolve().parent
workspace = runpy.run_path(str(HERE / "local_workspace.py"))
local, check, api, cli = (workspace[name] for name in ("local", "check", "api", "cli"))
startup, frames, HOST = local["startup"], local["frames"], local["HOST"]
SSL_SELECT = "SELECT ssl, SYSTEM_USER FROM pg_stat_ssl WHERE pid = pg_backend_pid()"


def refusals(executable, root, tls, other):
    """Reject unsafe configurations before creating the data directory."""
    cert, key = tls
    needs = b"a non-loopback --host, --require-tls and --management-listen need --tls-cert and --tls-key"
    pair = b"--tls-cert and --tls-key must be used together"
    open_key = b"the TLS private key file must not be accessible to group or others"
    invalid = b"invalid TLS certificate or private key"
    identity = ("--tls-cert", cert, "--tls-key")
    cases = [(("--host", "0.0.0.0"), 2, needs), (("--host", "::"), 2, needs), (("--require-tls",), 2, needs),
             (("--management-listen", f"{HOST}:1"), 2, needs), (("--tls-cert", cert), 2, pair),
             (("--tls-key", key), 2, pair), ((*identity, other[1]), 1, invalid),
             ((*identity, cert), 1, open_key), (("--tls-cert", key, "--tls-key", key), 1, invalid),
             ((*identity, root / "absent.key"), 1, invalid)]
    for mode in (0o644, 0o640, 0o604):
        public = root / f"{mode:o}.key"
        public.write_bytes(key.read_bytes())
        public.chmod(mode)
        cases.append(((*identity, public), 1, open_key))
    for options, status, reason in cases:
        data = root / "refused"
        result = subprocess.run([*local["command"](executable, data, local["free_port"]()), *options],
                                env=local["server_env"](), capture_output=True, timeout=10)
        check((options, result.returncode, result.stderr), (options, status, b"zerolith: " + reason + b"\n"))
        check(data.exists(), False)


@contextmanager
def serving(executable, data, log, *options, leader=()):
    port = local["free_port"]()
    command = local["command"](executable, data, port)
    if leader:
        command = [executable, "leader", "create", data, *leader, "--port", str(port)]
    with log.open("ab") as output, subprocess.Popen(
            [*command, *map(str, options)],
            env=local["server_env"](), stdin=subprocess.DEVNULL, stdout=output, stderr=output) as proc:
        try:
            deadline = time.monotonic() + 15
            while True:
                try:
                    socket.create_connection((HOST, port), timeout=1).close()
                    break
                except OSError:
                    if proc.poll() is not None or time.monotonic() > deadline:
                        raise AssertionError(("server did not start", log.read_text()))
                    time.sleep(0.02)
            yield proc, port
            check(proc.poll(), None)
            proc.send_signal(signal.SIGTERM)
            check(proc.wait(timeout=10), 0)
        finally:
            if proc.poll() is None:
                proc.kill()


def connect(port, cert=None, **options):
    params = dict(host=HOST, port=port, user="postgres", dbname="main", connect_timeout=5, gssencmode="disable",
                  autocommit=True, sslmode="disable" if cert is None else "verify-full")
    if cert is not None:
        params.update(sslrootcert=str(cert))
    return psycopg.connect(**params | options)


def refused(reason, *args, **options):
    try:
        conn = connect(*args, **options)
    except psycopg.OperationalError as error:
        check((reason, reason in str(error)), (reason, True))
    else:
        conn.close()
        raise AssertionError(("unexpected connection", options))


def client_checks(port, cert, other):
    # The reasons distinguish verification failures from an ordinary refusal.
    refused("certificate verify failed", port, other[0])
    refused('does not match host name "wrong.test"', port, cert, host="wrong.test", hostaddr=HOST)
    with closing(connect(port, cert)) as conn:
        check(conn.execute(SSL_SELECT).fetchall(), [(True, "scram-sha-256:postgres")])


def large_messages(port, cert):
    """Cross TLS record, read and socket buffer boundaries in both directions."""
    with closing(connect(port, cert)) as conn:
        conn.execute("CREATE TABLE big(k bigint PRIMARY KEY, v text)")
        rows = [(i, chr(97 + i) * size) for i, size in enumerate((1, 16383, 16384, 16385, 65536, 262145, 3000000))]
        for key, value in rows:
            conn.execute(f"INSERT INTO big VALUES ({key}, '{value}')")
        check(conn.execute("SELECT * FROM big ORDER BY k").fetchall() == rows, True)
        # Let the reply fill the socket before the client reads any of it.
        conn.pgconn.send_query(b"SELECT * FROM big ORDER BY k")
        with closing(connect(port, cert)) as peer:
            check(peer.execute("SELECT 7::int4").fetchone(), (7,))
        result = local["next_result"](conn, time.monotonic() + 10, "large TLS reply")
        check(len(result.get_value(6, 1)), 3000000)
        conn.pgconn.get_result()


def cancellation(port, cert):
    with closing(connect(port, cert)) as holder, closing(connect(port, cert)) as waiter:
        holder.execute("CREATE TABLE held(k bigint PRIMARY KEY)")
        holder.execute("INSERT INTO held VALUES (1)")
        # libpq has an encrypted and a legacy plaintext cancellation path.
        for cancel in (lambda: waiter.cancel_safe(timeout=5), waiter.cancel):
            holder.execute("BEGIN")
            holder.execute("DELETE FROM held")
            waiter.pgconn.send_query(b"DELETE FROM held")
            time.sleep(0.1)
            cancel()
            result = local["next_result"](waiter, time.monotonic() + 5, "cancellation")
            check(result.error_field(psycopg.pq.DiagnosticField.SQLSTATE), b"57014")
            waiter.pgconn.get_result()
            holder.execute("ROLLBACK")


class Tunnel:
    """A TLS client that controls how its ciphertext reaches the socket."""
    def __init__(self, sock, cert):
        self.sock, self.incoming, self.outgoing = sock, ssl.MemoryBIO(), ssl.MemoryBIO()
        context = ssl.create_default_context(cafile=str(cert))
        self.tls = context.wrap_bio(self.incoming, self.outgoing, server_hostname=HOST)

    def run(self, operation, send):
        while True:
            try:
                result = operation()
            except ssl.SSLWantReadError:
                result = None
            if data := self.outgoing.read():
                send(data)
            if result is not None:
                return result
            data = self.sock.recv(65536)
            if not data:
                raise AssertionError("connection closed during TLS")
            self.incoming.write(data)


def authenticate(tunnel, send, password):
    """Complete SCRAM-SHA-256 without libpq and stop after ReadyForQuery."""
    message, buffered = frames["message"], bytearray()

    def receive():
        while len(buffered) < 5 or len(buffered) <= unpack_from("!I", buffered, 1)[0]:
            buffered.extend(tunnel.run(lambda: tunnel.tls.read(65536), send))
        size = 1 + unpack_from("!I", buffered, 1)[0]
        tag, body = bytes(buffered[:1]), bytes(buffered[5:size])
        del buffered[:size]
        return tag, body

    tunnel.tls.write(startup["packet"]("postgres", "main"))
    check(receive(), (b"R", pack("!I", 10) + b"SCRAM-SHA-256\0\0"))
    bare = b"n=,r=" + secrets.token_hex(16).encode()
    tunnel.tls.write(message(b"p", b"SCRAM-SHA-256\0" + pack("!I", len(bare) + 3) + b"n,," + bare))
    _, first = receive()
    fields = dict(item.split(b"=", 1) for item in first[4:].split(b","))
    salted = pbkdf2_hmac("sha256", password.encode(), b64decode(fields[b"s"]), int(fields[b"i"]))
    final = b"c=biws,r=" + fields[b"r"]
    key = digest(salted, b"Client Key", "sha256")
    signature = digest(sha256(key).digest(), b",".join((bare, first[4:], final)), "sha256")
    proof = b64encode(bytes(x ^ y for x, y in zip(key, signature, strict=True)))
    tunnel.tls.write(message(b"p", final + b",p=" + proof))
    while receive() != (b"Z", b"I"):
        pass


def close_after_query(port, cert, password):
    """Commit a complete Query that shares one write with Terminate and close_notify."""
    with closing(connect(port, cert)) as conn:
        conn.execute("CREATE TABLE closing(k bigint PRIMARY KEY)")
    with socket.create_connection((HOST, port), timeout=5) as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.sendall(startup["SSL_REQUEST"])
        check(sock.recv(1), b"S")
        tunnel = Tunnel(sock, cert)

        def slowly(data):
            for i in range(len(data)):
                sock.sendall(data[i:i + 1])

        # Split every handshake and login record at each byte.
        tunnel.run(lambda: tunnel.tls.do_handshake() or True, slowly)
        authenticate(tunnel, slowly, password)
        message = frames["message"]
        tunnel.tls.write(message(b"Q", b"INSERT INTO closing VALUES (1)\0") + message(b"X"))
        try:
            tunnel.tls.unwrap()
        except ssl.SSLWantReadError:
            pass
        sock.sendall(tunnel.outgoing.read())
        while sock.recv(65536):
            pass
    with closing(connect(port, cert)) as conn:
        check(conn.execute("SELECT * FROM closing").fetchall(), [(1,)])


def client_hello(cert):
    outgoing = ssl.MemoryBIO()
    tls = ssl.create_default_context(cafile=str(cert)).wrap_bio(ssl.MemoryBIO(), outgoing, server_hostname=HOST)
    try:
        tls.do_handshake()
    except ssl.SSLWantReadError:
        pass
    return outgoing.read()


def stalled(proc, port, management, cert, token):
    """Hold handshakes open at several points while other clients make progress."""
    descriptors = lambda: len(os.listdir(f"/proc/{proc.pid}/fd"))
    before = descriptors()
    hello = client_hello(cert)
    with ExitStack() as stack:
        def stall(address, *parts):
            sock = stack.enter_context(socket.create_connection((HOST, address), timeout=5))
            if address == port:
                sock.sendall(startup["SSL_REQUEST"])
                check(sock.recv(1), b"S")
            for part in parts:
                sock.sendall(part)
        for part in ((), (hello[:1],), (hello[:-1],), (hello,)):
            for _ in range(8):
                stall(port, *part)
            stall(management, *part)
        deadline = time.monotonic() + 5
        for _ in range(5):
            with closing(connect(port, cert)) as conn:
                check(conn.execute(SSL_SELECT).fetchall(), [(True, "scram-sha-256:postgres")])
            check(remote(management, cert, "GET", "/v1/context", 200, token=token)["principal"], "agent")
        # Remote peers have their own limit, so the local operator still connects.
        for _ in range(40):
            stall(management, hello[:-1])
        check(api("GET", "/v1/context", 200)["principal"], "postgres")
        check(time.monotonic() < deadline, True)
    deadline = time.monotonic() + 5
    while descriptors() > before:
        check(time.monotonic() < deadline, True)
        time.sleep(0.02)


def remote(port, cert, method, path, status, body=None, token=None):
    context = ssl.create_default_context(cafile=str(cert))
    with closing(http.client.HTTPSConnection(HOST, port, timeout=5, context=context)) as conn:
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        conn.request(method, path, None if body is None else json.dumps(body).encode(), headers)
        response = conn.getresponse()
        reply = response.read()
        check((method, path, response.status, reply), (method, path, status, reply))
        return json.loads(reply)


def remote_cli(executable, url, cert, *args, token=None, status=0):
    env = {name: value for name, value in os.environ.items() if name not in ("ZEROLITH_ADMIN_SOCKET", "ZEROLITH_TOKEN")}
    if token is not None:
        env["ZEROLITH_TOKEN"] = token
    result = subprocess.run([executable, *args, "--api-url", url, "--ca-cert", str(cert), "--json"],
                            env=env, capture_output=True, timeout=20)
    check((args, result.returncode, result.stdout, result.stderr), (args, status, result.stdout, result.stderr))
    if token:
        check(token.split(".")[1].encode() in result.stdout + result.stderr, False)
    return json.loads(result.stdout), result.stderr


def remote_management(executable, port, tls, other, user, base):
    cert, token = tls[0], user["token"]
    url = f"https://{HOST}:{port}"
    # The local socket trusts its peer. This listener never does.
    denied = dict(code="unauthorized", retry="fix_request")
    for bad in (None, "", "x", token[:-1], token + "0", "postgres.x", "zdb_999." + token.split(".")[1]):
        check(remote(port, cert, "GET", "/v1/context", 401, token=bad), denied)
    for method, path in (("POST", "/v1/databases"), ("POST", base + "/grants"), ("DELETE", base + "/branches/1")):
        check(remote(port, cert, method, path, 401, dict(request_id="anonymous", name="x")),
              dict(denied, request_id="anonymous"))
    with socket.create_connection((HOST, port), timeout=5) as sock:
        sock.sendall(b"GET /v1/context HTTP/1.1\r\nHost: localhost\r\n\r\n")
        check(b"HTTP/" in sock.recv(4096), False)
    context = remote(port, cert, "GET", "/v1/context", 200, token=token)
    check(context, dict(database=base.split("/")[-1], principal="agent"))

    def run(*args, **options):
        return remote_cli(executable, url, options.pop("ca", cert), *args, **options)

    check(run("branch", "list", token=token)[0], cli("branch", "list", token=token))
    check([b["id"] for b in run("branch", "list", token=token)[0]["branches"]], [user["branch"]])
    ttl = ("branch", "ttl", f"id:{user['branch']}", "--seconds", "600", "--request-id", "remote-ttl")
    receipt, _ = run(*ttl, token=token)
    check((receipt["id"], receipt["operation"]), (user["branch"], "lifetime"))
    check(run(*ttl, token=token)[0], receipt)
    check(run("request", "show", "remote-ttl", token=token)[0], receipt)
    check(run("history", token=token)[0], cli("history", token=token))
    check(run("branch", "create", "other", "--from", f"id:{user['branch']}", "--request-id", "remote-fork",
              token=token, status=1)[0]["code"], "forbidden")
    check(run("database", "create", "mine", token=token, status=1)[0]["code"], "forbidden")
    check(run("branch", "drop", "id:0", token=token, status=1)[0]["code"], "not_found")

    lost = dict(code="unavailable", retry="retry")
    check(run("branch", "list", ca=other[0], token=token, status=1)[0], lost)
    check(run("branch", "list", ca=cert.parent / "absent", token=token, status=1)[0], lost)
    # The name resolves to the server, but the certificate covers only its address.
    check(remote_cli(executable, f"https://localhost:{port}", cert, "branch", "list", token=token, status=1)[0], lost)
    check(b"ZEROLITH_TOKEN" in run("branch", "list", status=2)[1], True)
    check(run("branch", "list", token="", status=2)[0]["code"], "invalid")
    for bad in (url.replace("https", "http"), url + "/", url + "/v1", f"https://{HOST}", f"https://{token}@{HOST}:{port}", ""):
        check(remote_cli(executable, bad, cert, "branch", "list", token=token, status=2)[0]["code"], "invalid")


def replicated_leader(executable, root, tls, log):
    """Apply the same listener rules to the leader of a WAL majority."""
    directory, database = root / "member", "02" * 16
    directory.mkdir()
    (root / "leader").mkdir()
    member = [executable, "member", "create", directory, database, "3", f"{HOST}:0"]
    with subprocess.Popen(member, stdout=subprocess.PIPE) as voter:
        try:
            address = f"{HOST}:{voter.stdout.readline().split()[2].decode()}"
            leader = (database, "1", "1", "3", address)
            exposed = subprocess.run([executable, "leader", "create", root / "refused", *leader, "--host", "0.0.0.0"],
                                     env=local["server_env"](), capture_output=True, timeout=10)
            check((exposed.returncode, b"need --tls-cert and --tls-key" in exposed.stderr), (2, True))
            check((root / "refused").exists(), False)
            management = local["free_port"]()
            with serving(executable, root / "leader", log, "--tls-cert", tls[0], "--tls-key", tls[1], "--host", "0.0.0.0",
                         "--management-listen", f"{HOST}:{management}", leader=leader) as (_, port):
                refused("requires a TLS connection", port)
                with closing(connect(port, tls[0])) as conn:
                    check(conn.execute(SSL_SELECT).fetchall(), [(True, "scram-sha-256:postgres")])
                    conn.execute("CREATE TABLE replicated(k bigint PRIMARY KEY)")
                user = scoped_user(root, "replica", "replica")
                remote(management, tls[0], "GET", "/v1/context", 401)
                check(remote(management, tls[0], "GET", "/v1/context", 200, token=user["token"]),
                      dict(database=database, principal="replica"))
        finally:
            voter.kill()


def scoped_user(root, name, principal):
    branch = cli("branch", "create", name, "--from", "main")["id"]
    grant = cli("access", "grant", "--branch", f"id:{branch}", "--principal", principal, "--sql-role", "writer",
                "--rights", "connect,read,write,history,manage")["id"]
    output = root / principal
    receipt = cli("access", "issue", "--grant", str(grant), "--ttl", "600", "--output", str(output))
    password = output.read_text().strip()
    return dict(branch=branch, user=receipt["username"], password=password, token=f"{receipt['username']}.{password}")


def main(executable):
    for name in list(os.environ):
        if name.startswith("PG") or name.startswith("ZEROLITH_"):
            del os.environ[name]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        local["configure"](root)
        os.environ.update(ZEROLITH_ADMIN_SOCKET=str(root / "operator.sock"), ZEROLITH_STATE_DIR=str(root / "state"))
        (root / "state").mkdir(mode=0o700)
        tls, other = startup["certificate"](root), startup["certificate"](root, "other")
        identity = ("--tls-cert", tls[0], "--tls-key", tls[1])
        log, data = root / "log", root / "data"
        refusals(executable, root, tls, other)
        print("TLS configuration: 13 unsafe starts refused before creating state.")

        with serving(executable, data, log, *identity) as (_, port):
            # Loopback offers TLS without requiring it.
            with closing(connect(port)) as conn:
                check(conn.execute(SSL_SELECT).fetchall(), [(False, "scram-sha-256:postgres")])
            client_checks(port, tls[0], other)
        with serving(executable, data, log, *identity, "--require-tls") as (_, port):
            refused("requires a TLS connection", port)
            startup["rejected_startups"](port, tls[0], "postgres", "main")

        management = local["free_port"]()
        with serving(executable, data, log, *identity, "--host", "0.0.0.0",
                     "--management-listen", f"{HOST}:{management}") as (proc, port):
            startup["rejected_startups"](port, tls[0], "postgres", "main")
            client_checks(port, tls[0], other)
            contract = scoped_user(root, "postgres", "contract")
            startup["verified_session"](port, tls[0], contract["user"], contract["password"],
                                        role="writer", database="postgres")
            print("Blood startup: TLS, SCRAM-SHA-256, SELECT and session state matched.")
            large_messages(port, tls[0])
            cancellation(port, tls[0])
            password = Path(os.environ["PGPASSFILE"]).read_text().strip().rsplit(":", 1)[1]
            close_after_query(port, tls[0], password)
            agent = scoped_user(root, "agent", "agent")
            base = "/v1/databases/" + api("GET", "/v1/context", 200)["database"]
            remote_management(executable, management, tls, other, agent, base)
            stalled(proc, port, management, tls[0], agent["token"])
            # SIGTERM ends the server even with an encrypted session open.
            idle = connect(port, tls[0])
        idle.close()
        private = [agent["password"].encode(), contract["password"].encode(), tls[1].read_bytes().splitlines()[1]]
        for path in [log, *(root / "state").rglob("*"), *data.rglob("*")]:
            if path.is_file():
                check((path, any(secret in path.read_bytes() for secret in private)), (path, False))
        replicated_leader(executable, root, tls, log)
    print("TLS leader: encrypted SQL, bearer-only management and refusal of an exposed plaintext listener checked.")
    print("TLS SQL: verification, plaintext and injection refusals, cancellation, large replies and stalled handshakes checked.")
    print("TLS management: bearer-only access, CA and host verification, retries and secret redaction checked.")


if __name__ == "__main__":
    executable, = sys.argv[1:]
    main(executable)
