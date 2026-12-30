#!/usr/bin/env python3
"""Exercise complete and interrupted pipe exchanges during a real handoff."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


BINARY = b"una\xffvailable\n"
WRONG = "ok [[65],[66]]"
LONG = "B" * 16384
WRITE_FAULTS = ("blocked", "resumed")


def relay(binary):
    if sys.argv[2] != "1":
        os.execv(binary, [binary, *sys.argv[1:]])
    fault = os.environ["QUORUM_FAULT"]
    with subprocess.Popen([binary, *sys.argv[1:]], text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as leader:
        try:
            for request in sys.stdin:
                long_vote = fault in WRITE_FAULTS and request == "propose 1 B\n"
                if long_vote:
                    # The resulting duplicate vote must exceed the pipe capacity.
                    fcntl.fcntl(sys.stdin, fcntl.F_SETPIPE_SZ, 4096)
                    request = f"propose 1 {LONG}\n"
                leader.stdin.write(request)
                leader.stdin.flush()
                response = leader.stdout.readline()
                if long_vote:
                    break
                if request.startswith("publish ") and json.loads(request[8:])["id"] == 1:
                    assert response == "unavailable\n"
                    break
                if fault == "split" and request == "propose 1 B\n":
                    print(response[:3], end="", flush=True)
                    time.sleep(0.05)
                    response = response[3:]
                print(response, end="", flush=True)
            else:
                return
        finally:
            leader.kill()
    if fault in WRITE_FAULTS:
        print(response, end="", flush=True)
        prefix = sys.stdin.read(8)
        assert prefix == "publish "
        if fault == "blocked":
            time.sleep(13)
            return
        time.sleep(5)
        vote = sys.stdin.readline()
        assert vote == response
        print("unavail", end="", flush=True)
        time.sleep(8)
        print("able", flush=True)
    elif fault in ("wrong", "split"):
        print(WRONG, flush=True)
    elif fault == "binary":
        sys.stdout.buffer.write(BINARY)
        sys.stdout.buffer.flush()
    elif fault == "partial":
        # Finish after the original deadline but before a renewed one.
        print(response[:2], end="", flush=True)
        time.sleep(5)
        print(response[2:7], end="", flush=True)
        time.sleep(8)
        print(response[7:], end="", flush=True)
    elif fault == "newline":
        print(response.rstrip("\n"), end="", flush=True)
        time.sleep(13)
        print(flush=True)
    elif fault == "silent":
        time.sleep(13)
    else:
        assert fault == "eof"


def challenge(root, fault):
    try:
        exercise(root, fault)
    finally:
        # Keep each driver's original report even when the control itself
        # fails. Never publish a control as a successful handoff history.
        source = root / "target/evidence"
        if source.is_dir():
            destination = Path("target/evidence/quorum-controls") / fault
            shutil.copytree(source, destination, dirs_exist_ok=True)


def exercise(root, fault):
    root.mkdir()
    proxy = Path(__file__).resolve()
    driver = proxy.parents[1] / "quorum_process.py"
    start = time.monotonic()
    result = subprocess.run(
        [sys.executable, "-I", driver, proxy], cwd=root, text=True, capture_output=True,
        env=dict(os.environ, QUORUM_BINARY=str(Path(sys.argv[1]).resolve()), QUORUM_FAULT=fault),
        timeout=30,
    )
    assert result.returncode == 1, result
    evidence = root / "target/evidence"
    assert not (evidence / "quorum-process.json").exists()
    failure = json.loads((evidence / "quorum-process-failure.json").read_text())
    assert (failure["schedule"], failure["sync"], failure["reply"]) == ("one-drop", "one", "drop")
    event = LONG if fault in WRITE_FAULTS else "B"
    assert failure["histories"] == {"one-drop": [["send1", ["A"]], ["sync1", ["A", event]]]}, (
        fault, failure["histories"], failure["error"])
    proposal, duplicate = failure["traffic"]["one-drop"][-2:]
    assert proposal["request"] == "propose 1 B" and proposal["member"] == 1
    assert duplicate["request"] == "publish " + proposal["response"]
    assert duplicate["member"] == 1
    if fault in ("wrong", "split"):
        error = AssertionError((WRONG, "unavailable"))
        assert duplicate["response"] == WRONG
    elif fault == "binary":
        assert duplicate["response"] == {"hex": BINARY.hex()}, duplicate
        assert failure["error"].startswith("UnicodeDecodeError("), failure
        assert "UnicodeDecodeError:" in result.stderr
        return
    elif fault in ("partial", "silent", "newline", *WRITE_FAULTS):
        error = TimeoutError(duplicate["request"])
        expected = {"partial": "unavail", "resumed": "unavail", "newline": "unavailable"}
        assert duplicate["response"] == expected.get(fault)
    else:
        error = AssertionError(("missing reply", duplicate["request"], ""))
        assert duplicate["response"] is None
    assert failure["error"] == repr(error), failure
    assert f"{type(error).__name__}: {error}" in result.stderr, result
    if isinstance(error, TimeoutError):
        # Exclude process startup and teardown from the upper bound.
        assert 10 <= duplicate["elapsed"] < 13, duplicate["elapsed"]
        assert duplicate["elapsed"] <= time.monotonic() - start


if __name__ == "__main__":
    if len(sys.argv) == 4:
        relay(os.environ["QUORUM_BINARY"])
    else:
        # Let the five independent timeout cases wait on their original deadlines together.
        with tempfile.TemporaryDirectory() as root, ThreadPoolExecutor(max_workers=5) as pool:
            cases = [pool.submit(challenge, Path(root) / fault, fault)
                     for fault in ("wrong", "split", "eof", "binary", "silent", "partial", "newline", *WRITE_FAULTS)]
            for case in cases:
                case.result()
        print("Handoff: rejected duplicate vote success and retained the failing exchange.")
        print("Handoff: split reply, unanswered EOF, silent and partial reply timeouts checked.")
        print("Handoff: stalled and resumed long votes shared one deadline with the reply.")
