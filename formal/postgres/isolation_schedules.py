"""Run the original non-monitor schedules with only the connection endpoint changed."""
from pathlib import Path
import runpy
import sys
import unittest

import psycopg

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
oracle = runpy.run_path(str(Path(__file__).with_name("isolation.py")))
SCHEDULES = ("test_isolation_levels", "test_write_skew", "test_skip_and_savepoint", "test_upsert_filter_still_locks")


def exercise(conn):
    oracle["Isolation"].setUp.__globals__["connect"] = lambda: psycopg.connect(conn.info.dsn, autocommit=True, prepare_threshold=None)
    suite = unittest.TestSuite(oracle["Isolation"](name) for name in SCHEDULES)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.testsRun != len(SCHEDULES) or not result.wasSuccessful():
        raise AssertionError("isolation schedules")


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, lambda _: None)
