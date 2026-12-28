#!/usr/bin/env python3
"""Change only the reply to leader 1's duplicate vote on a real handoff."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


WRONG = "ok [[65],[66]]"


def relay(binary):
    if sys.argv[2] != "1":
        os.execv(binary, [binary, *sys.argv[1:]])
    with subprocess.Popen([binary, *sys.argv[1:]], text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as leader:
        try:
            for request in sys.stdin:
                leader.stdin.write(request)
                leader.stdin.flush()
                response = leader.stdout.readline()
                if request.startswith("publish ") and json.loads(request[8:])["id"] == 1:
                    assert response == "unavailable\n"
                    break
                print(response, end="", flush=True)
            else:
                return
        finally:
            leader.kill()
    print(WRONG, flush=True)


def challenge(root):
    proxy = Path(__file__).resolve()
    driver = proxy.parents[1] / "quorum_process.py"
    result = subprocess.run(
        [sys.executable, "-I", driver, proxy], cwd=root, text=True, capture_output=True,
        env=dict(os.environ, QUORUM_BINARY=str(Path(sys.argv[1]).resolve())), timeout=30,
    )
    error = (WRONG, "unavailable")
    assert result.returncode == 1 and f"AssertionError: {error!r}" in result.stderr, result
    evidence = root / "target/evidence"
    assert not (evidence / "quorum-process.json").exists()
    failure = json.loads((evidence / "quorum-process-failure.json").read_text())
    assert failure["error"] == repr(AssertionError(error))
    assert (failure["schedule"], failure["sync"], failure["reply"]) == ("one-drop", "one", "drop")
    assert failure["histories"] == {"one-drop": [["send1", ["A"]], ["sync1", ["A", "B"]]]}
    proposal, duplicate = failure["traffic"]["one-drop"][-2:]
    assert proposal["request"] == "propose 1 B" and proposal["member"] == 1
    assert duplicate["request"] == "publish " + proposal["response"]
    assert duplicate["member"] == 1 and duplicate["response"] == WRONG
    print("Handoff: rejected duplicate vote success and retained the failing exchange.")


if __name__ == "__main__":
    if len(sys.argv) == 4:
        relay(os.environ["QUORUM_BINARY"])
    else:
        with tempfile.TemporaryDirectory() as root:
            challenge(Path(root))
