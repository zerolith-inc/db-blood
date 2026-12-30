"""Check local SQL attribution across shutdown using the public Blood API."""
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from harness import local
from harness.reference import clear_pg_env
from harness.sql import local_dsn, psql

clear_pg_env()

server, probe = sys.argv[1:]
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    local.configure(root)
    data = root / "data"
    port = local.free_port()
    with local.running(server, data, port) as (proc, conn):
        result = psql(local_dsn(local.HOST, port),
                                "CREATE TABLE t(k bigint); INSERT INTO t VALUES(1); "
                                "BEGIN; INSERT INTO t VALUES(2); ROLLBACK; SELECT * FROM t;", script=True)
        if result != (0, b"CREATE TABLE\nINSERT 0 1\nBEGIN\nINSERT 0 1\nROLLBACK\n1\n", b""):
            raise AssertionError(("psql commit and rollback", result))
        local.stop(proc, conn, signal.SIGTERM)
    subprocess.run([probe, data], check=True, timeout=10)
