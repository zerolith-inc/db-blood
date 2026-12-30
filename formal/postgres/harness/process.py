"""Drive the pause gate and shared process, CLI, Unix admin HTTP, TCP relay and S3 helpers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import http.client
import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
from threading import Thread
import time


def compare(action, actual, expected):
    if actual != expected:
        raise AssertionError((action, actual, expected))


def wait_until(predicate, *, timeout=5.0, interval=0.01, failure="timed out", exc_type=AssertionError):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            msg = failure() if callable(failure) else failure
            raise exc_type(msg)
        time.sleep(interval)


def admin_api(method, path, status, body=None, token=None, *, socket_path=None, timeout=5, observe=None):
    target = socket_path or os.environ["ZEROLITH_ADMIN_SOCKET"]
    with closing(http.client.HTTPConnection("localhost", timeout=timeout)) as conn:
        conn.sock = socket.socket(socket.AF_UNIX)
        conn.sock.settimeout(timeout)
        conn.sock.connect(str(target))
        payload = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        conn.request(method, path, payload, headers)
        with conn.sock.makefile("rb") as stream:
            status_parts = stream.readline().split()[:2]
            parsed = http.client.parse_headers(stream)
            raw = stream.read()
        actual_status = int(status_parts[1]) if len(status_parts) == 2 and status_parts[1].isdigit() else -1
        if observe is not None:
            observe(actual_status, raw)
        if status_parts != [b"HTTP/1.1", str(status).encode()]:
            raise AssertionError((method, path, "unexpected HTTP status", status_parts, status))
        if (parsed.get_all("Content-Type") != ["application/json"]
                or parsed.get_all("Connection") != ["close"]):
            raise AssertionError((method, path, "unexpected headers", dict(parsed)))
        if parsed.get_all("Content-Length") != [str(len(raw))]:
            raise AssertionError((method, path, "content-length mismatch", len(raw)))
        return json.loads(raw)


def zerolith_cli(*args, error=None, token=None, executable=None, env=None, timeout=10, observe=None):
    run_env = os.environ if env is None else env
    if token is not None:
        run_env = run_env | {"ZEROLITH_TOKEN": token}
    result = subprocess.run([executable or sys.argv[1], *args, "--json"],
                            env=run_env, capture_output=True, timeout=timeout)
    if observe is not None:
        observe(result.returncode, result.stdout)
    if (result.returncode == 0) != (error is None) or result.returncode < 0:
        raise AssertionError((args, result))
    body = json.loads(result.stdout)
    if error is not None and body.get("code") != error:
        raise AssertionError((args, body.get("code"), error))
    return body


@contextmanager
def rclone_s3(root, *, writable=False, store="store", timeout=10):
    log = root / "server.log"
    with log.open("wb") as out, subprocess.Popen(
        ["rclone", "serve", "s3", root / store, "--config", "/dev/null",
         "--addr", "127.0.0.1:0", *(() if writable else ("--read-only",)), "-vv"],
        env={"PATH": os.environ["PATH"], "HOME": str(root)},
        stdout=out, stderr=subprocess.STDOUT,
    ) as child:
        try:
            def ready():
                if child.poll() is not None:
                    raise AssertionError(log.read_text())
                m = re.search(r"Starting s3 server on \[http://127\.0\.0\.1:(\d+)/\]", log.read_text())
                return int(m[1]) if m else None

            port = wait_until(ready, timeout=timeout, interval=0.02, failure=log.read_text)
            yield port, log
        finally:
            child.terminate()
            child.wait(timeout=10)


@contextmanager
def paused(command, resume=False):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            if not select.select([child.stdout], [], [], 10)[0] or child.stdout.read1() != b"paused\n":
                raise AssertionError(("pause", command))
            yield
            if resume:
                output, _ = child.communicate(b"go\n", timeout=10)
                compare("stale completion", (child.returncode, output), (1, b"refused\n"))
                return
        finally:
            child.kill()
            child.wait(timeout=10)
        compare(command, child.returncode, -signal.SIGKILL)


def invoke(db, action, expected=None):
    p = subprocess.run([sys.argv[1], db, action, "-"], capture_output=True, text=True, timeout=10)
    compare(action, (p.returncode, p.stdout.splitlines()),
            (1, ["refused"]) if expected is None else (0, expected))


def interrupt(db, action, stop):
    with paused([sys.argv[1], db, action, stop]):
        invoke(db, "inspect")  # Exclusive even across a generation change.


class TcpRelay:
    """Loopback TCP relay supporting live traffic drops (cut/heal) and synchronous interception."""

    def __init__(self, stack, target, *, host="127.0.0.1"):
        self.host, self.target, self.up, self.epoch = host, target, True, 0
        self.listener = stack.enter_context(socket.create_server((host, 0)))
        self.port = self.listener.getsockname()[1]
        stack.callback(self.listener.shutdown, socket.SHUT_RDWR)
        Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                peer, _ = self.listener.accept()
            except OSError:
                return
            epoch = self.epoch if self.up else None
            try:
                upstream = socket.create_connection((self.host, self.target), timeout=5)
            except OSError:
                peer.close()
                continue
            upstream.settimeout(None)
            for source, sink in ((peer, upstream), (upstream, peer)):
                Thread(target=self._pump, args=(source, sink, epoch), daemon=True).start()

    def _pump(self, source, sink, epoch):
        try:
            while data := source.recv(65536):
                if epoch == self.epoch:
                    sink.sendall(data)
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def cut(self):
        self.up, self.epoch = False, self.epoch + 1

    def heal(self):
        self.up = True

    @staticmethod
    @contextmanager
    def intercept(host="127.0.0.1", port=0, *, timeout=10):
        with socket.create_server((host, port)) as proxy, ThreadPoolExecutor(1) as pool:
            proxy.settimeout(timeout)
            yield proxy, pool
