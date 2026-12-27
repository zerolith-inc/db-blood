"""Check native libpq extended cycles against the private PostgreSQL oracle."""
import os
import struct
import unittest

from psycopg import pq
from psycopg.pq import ExecStatus as Status, TransactionStatus as Tx


class Extended(unittest.TestCase):
    def setUp(self):
        self.c = pq.PGconn.connect(b"host=" + os.environb[b"ZDB_REFERENCE_SOCKET"])
        self.addCleanup(self.c.finish)
        self.assertEqual(self.c.status, pq.ConnStatus.OK)
        self.command(b"CREATE TEMP TABLE events(i int PRIMARY KEY)")

    def command(self, sql):
        result = self.c.exec_(sql)
        self.assertEqual(result.status, Status.COMMAND_OK, result.error_message)
        return result.command_status

    def check_error(self, result, code):
        self.assertEqual(result.status, Status.FATAL_ERROR)
        self.assertEqual(result.error_field(pq.DiagnosticField.SQLSTATE), code)

    def keys(self):
        result = self.c.exec_(b"SELECT i FROM events ORDER BY i")
        self.assertEqual(result.status, Status.TUPLES_OK)
        return [int(result.get_value(i, 0)) for i in range(result.ntuples)]

    def cycle(self, *statements):
        """One Sync for the whole list. libpq marks skipped requests PIPELINE_ABORTED."""
        c = self.c
        c.enter_pipeline_mode()
        for sql in statements:
            c.send_query_params(sql, None)
        c.pipeline_sync()
        results = []
        for sql in statements:
            result = c.get_result()
            self.assertIsNotNone(result, sql)
            self.assertNotEqual(result.status, Status.PIPELINE_SYNC, sql)
            results.append(result)
            self.assertIsNone(c.get_result(), sql)
        self.assertEqual(c.get_result().status, Status.PIPELINE_SYNC)
        c.exit_pipeline_mode()
        return results

    def test_implicit_abort_discards_suffix(self):
        success, duplicate, skipped = self.cycle(
            b"INSERT INTO events VALUES(1)", b"INSERT INTO events VALUES(1)",
            b"INSERT INTO events VALUES(2)")
        self.assertEqual(success.command_status, b"INSERT 0 1")
        self.check_error(duplicate, b"23505")
        self.assertEqual(skipped.status, Status.PIPELINE_ABORTED)
        self.assertEqual(self.c.transaction_status, Tx.IDLE)
        self.assertEqual(self.keys(), [])
        self.assertEqual(self.cycle(b"INSERT INTO events VALUES(3)")[0].status, Status.COMMAND_OK)
        self.assertEqual(self.keys(), [3])

    def test_explicit_error_requires_recovery_after_sync(self):
        self.command(b"BEGIN")
        self.command(b"INSERT INTO events VALUES(1)")
        self.command(b"SAVEPOINT p")
        inserted, error, skipped = self.cycle(
            b"INSERT INTO events VALUES(2)", b"SELECT 1/0", b"ROLLBACK TO p")
        self.assertEqual(inserted.command_status, b"INSERT 0 1")
        self.check_error(error, b"22012")
        self.assertEqual(skipped.status, Status.PIPELINE_ABORTED)
        self.assertEqual(self.c.transaction_status, Tx.INERROR)
        self.check_error(self.cycle(b"SELECT 1")[0], b"25P02")
        recovered, inserted = self.cycle(b"ROLLBACK TO p", b"INSERT INTO events VALUES(3)")
        self.assertEqual(recovered.command_status, b"ROLLBACK")
        self.assertEqual(inserted.command_status, b"INSERT 0 1")
        self.assertEqual(self.c.transaction_status, Tx.INTRANS)
        self.assertEqual(self.command(b"COMMIT"), b"COMMIT")
        self.assertEqual(self.keys(), [1, 3])

    def test_implicit_deferred_failure(self):
        self.command(b"CREATE TEMP TABLE takes(k int REFERENCES events DEFERRABLE INITIALLY DEFERRED)")
        # Failure is raised at Sync after successful Execute, not by the insert.
        self.c.enter_pipeline_mode()
        self.c.send_query_params(b"INSERT INTO takes VALUES(42)", None)
        self.c.pipeline_sync()
        self.assertEqual(self.c.get_result().command_status, b"INSERT 0 1")
        self.assertIsNone(self.c.get_result())
        self.check_error(self.c.get_result(), b"23503")
        self.assertIsNone(self.c.get_result())
        self.assertEqual(self.c.get_result().status, Status.PIPELINE_SYNC)
        self.c.exit_pipeline_mode()
        self.assertEqual(self.c.transaction_status, Tx.IDLE)
        self.assertEqual(self.c.exec_(b"SELECT count(*) FROM takes").get_value(0, 0), b"0")

    def test_describe_close_and_bind(self):
        c = self.c
        query = b"SELECT $1::integer AS key, $2::text AS txt, $3::bytea AS buf"
        self.assertEqual(c.prepare(b"q", query).status, Status.COMMAND_OK)
        self.check_error(c.prepare(b"q", query), b"42P05")
        meta = c.describe_prepared(b"q")
        self.assertEqual([meta.param_type(i) for i in range(meta.nparams)], [23, 25, 17])
        self.assertEqual([(meta.fname(i), meta.ftype(i)) for i in range(meta.nfields)],
                         [(b"key", 23), (b"txt", 25), (b"buf", 17)])
        for param in (None, b"", "日本語".encode()):
            values = [struct.pack("!i", -42), param, bytes([0, 255])]
            result = c.exec_prepared(b"q", values, [1, 0, 1], 1)
            self.assertEqual(result.status, Status.TUPLES_OK)
            self.assertEqual([result.fformat(i) for i in range(3)], [1, 1, 1])
            self.assertEqual([result.get_value(0, i) for i in range(3)], values)
        self.assertEqual(c.close_prepared(b"q").status, Status.COMMAND_OK)
        self.check_error(c.describe_prepared(b"q"), b"26000")

    def test_unnamed_replacement(self):
        c = self.c
        for name, query in [(b"stay", b"SELECT 1"), (b"", b"SELECT 2"), (b"", b"SELECT 3")]:
            self.assertEqual(c.prepare(name, query).status, Status.COMMAND_OK)
        self.assertEqual(c.exec_prepared(b"", []).get_value(0, 0), b"3")
        self.assertEqual(c.exec_(b"SELECT 4").status, Status.TUPLES_OK)
        self.check_error(c.exec_prepared(b"", []), b"26000")
        self.assertEqual(c.exec_prepared(b"stay", []).get_value(0, 0), b"1")


if __name__ == "__main__":
    unittest.main()
