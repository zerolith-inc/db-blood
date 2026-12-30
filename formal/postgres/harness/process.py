"""Drive the pause gate shared by the release process probes."""
import select
import signal
import subprocess
import sys
from contextlib import contextmanager


def compare(action, actual, expected):
    if actual != expected:
        raise AssertionError((action, actual, expected))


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
