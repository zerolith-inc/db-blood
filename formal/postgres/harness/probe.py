"""Run the same assertions against a disposable reference and release server."""
import tempfile
from pathlib import Path

import psycopg

from . import local
from .sql import check, local_dsn, response


def statements(commands):
    """Return an ordered transcript, checking the expected SQLSTATE at each step."""
    def exercise(conn):
        results = []
        for sql, error in commands:
            result = response(conn.pgconn.exec_(sql.encode()))
            check(sql, error, result.get("error"))
            results.append((sql, result))
        return results
    return exercise


def run(executable, workload, recovered=None):
    """Compare each callback's return value. Assertion-only callbacks return None."""
    actions = [workload] if recovered is None else [workload, recovered]
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, local.configured(Path(tmp)):
        root = Path(tmp)
        port = local.free_port()
        expected = []
        with local.postgres_reference(root, port):
            dsn = local_dsn(local.HOST, port)
            for action in actions:
                with psycopg.connect(dsn, autocommit=True) as conn:
                    expected.append(action(conn))
        print("PostgreSQL 18.7 matched", flush=True)
        if executable is None:
            return
        for phase, (action, result) in enumerate(zip(actions, expected, strict=True)):
            with local.running(executable, root / "db", local.free_port()) as (_, conn):
                check("after restart" if phase else "initial workload", result, action(conn))
        print("Blood matched before and after restart" if recovered is not None else "Blood matched")
