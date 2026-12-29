"""Check local SQL attribution across shutdown using the public Blood API."""
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile

local = runpy.run_path(str(Path(__file__).with_name("local_process.py")))
client = local["client"]
for key in list(os.environ):
    if key.startswith("PG"):
        del os.environ[key]

server, probe = sys.argv[1:]
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    local["configure"](root)
    data = root / "data"
    port = local["free_port"]()
    with local["running"](server, data, port) as (proc, conn):
        result = client["psql"](client["local_dsn"](local["HOST"], port),
                                "CREATE TABLE t(k bigint); INSERT INTO t VALUES(1); "
                                "BEGIN; INSERT INTO t VALUES(2); ROLLBACK; SELECT * FROM t;", script=True)
        if result != (0, b"CREATE TABLE\nINSERT 0 1\nBEGIN\nINSERT 0 1\nROLLBACK\n1\n", b""):
            raise AssertionError(("psql commit and rollback", result))
        local["stop"](proc, conn, signal.SIGTERM)
    subprocess.run([probe, data], check=True, timeout=10)
