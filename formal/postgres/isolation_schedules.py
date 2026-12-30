"""Run the original non-monitor schedules with only the connection endpoint changed."""
import runpy
import sys
import unittest
from pathlib import Path

import psycopg

from harness.probe import run

oracle = runpy.run_path(str(Path(__file__).with_name("isolation.py")))
SCHEDULES = ("test_isolation_levels", "test_write_skew", "test_skip_and_savepoint", "test_upsert_filter_still_locks")


def exercise(conn):
    class EndpointIsolation(oracle["Isolation"]):
        def connect(self):
            return psycopg.connect(conn.info.dsn, autocommit=True, prepare_threshold=None)

    suite = unittest.TestSuite(EndpointIsolation(name) for name in SCHEDULES)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.testsRun != len(SCHEDULES) or result.skipped or not result.wasSuccessful():
        raise AssertionError("isolation schedules")


if __name__ == "__main__":
    run(sys.argv[1], exercise)
