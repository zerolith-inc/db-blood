#!/usr/bin/env python3
"""Stall a member startup line and check replay evidence from the TCP runner."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time


if sys.argv[1] == "member":
    # Progress cannot reset the ten-second deadline.
    print("member ", end="", flush=True)
    time.sleep(5)
    print("2", end="", flush=True)
    time.sleep(12)
else:
    proxy = Path(__file__).resolve()
    driver = proxy.parents[1] / "quorum_tcp.py"
    with tempfile.TemporaryDirectory() as root:
        result = subprocess.run([sys.executable, "-I", driver, Path(sys.argv[1]).resolve(), proxy],
                                cwd=root, text=True, capture_output=True, timeout=25)
        assert result.returncode == 1 and "TimeoutError:" in result.stderr, result
        evidence = Path(root) / "target/evidence"
        assert not (evidence / "quorum-tcp.json").exists()
        failure = json.loads((evidence / "quorum-tcp-failure.json").read_text())
        assert failure["schedule"] == "handoff" and failure["error"].startswith("TimeoutError(")
        events = failure["traffic"]["handoff"]
        assert events[1]["request"] == "inspect" and json.loads(events[1]["response"])["id"] == 1
        assert any(path.is_file() for path in (evidence / "quorum-tcp-wal").rglob("*"))
        partial = events[-1]
        assert partial["source"] == "member 2 startup" and partial["line"] is None
        assert bytes.fromhex(partial["prefix_hex"]) == b"member 2", partial
        assert 10 <= partial["elapsed"] < 13, partial
    print("TCP WAL: stalled member startup rejected with partial line, prior exchanges and WAL retained.")
