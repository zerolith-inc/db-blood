"""PostgreSQL schedules. Control order by observing wait edges, never by sleeping."""
import os
import select
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from itertools import product

import psycopg
from psycopg.pq import TransactionStatus

# Rows are holders, columns are requesters. X means conflict between sessions.
TABLE = {
    "ACCESS SHARE":           ".......X",
    "ROW SHARE":              "......XX",
    "ROW EXCLUSIVE":          "....XXXX",
    "SHARE UPDATE EXCLUSIVE": "...XXXXX",
    "SHARE":                  "..XX.XXX",
    "SHARE ROW EXCLUSIVE":    "..XXXXXX",
    "EXCLUSIVE":              ".XXXXXXX",
    "ACCESS EXCLUSIVE":       "XXXXXXXX",
}
ROW = {
    "KEY SHARE":     "...X",
    "SHARE":         "..XX",
    "NO KEY UPDATE": ".XXX",
    "UPDATE":        "XXXX",
}


def outcome(conn, sql):
    try:
        cur = conn.execute(sql)
        return cur.fetchall() if cur.description else cur.statusmessage
    except psycopg.Error as exc:
        if not exc.sqlstate:
            raise
        return exc.sqlstate


class Isolation(unittest.TestCase):
    def connect(self):
        return psycopg.connect(host=os.environ["ZDB_REFERENCE_SOCKET"], autocommit=True, prepare_threshold=None)

    def setUp(self):
        self.a = a = self.connect()
        self.addCleanup(a.close)
        self.b = self.connect()
        self.addCleanup(self.b.close)
        self.monitor = self.connect()
        self.addCleanup(self.monitor.close)
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.pool.shutdown)
        # Use a new namespace per schedule. Never drop pre-existing relations.
        schema = psycopg.sql.Identifier(self._testMethodName)
        a.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(schema))
        for conn in (a, self.b):
            conn.execute(psycopg.sql.SQL("SET search_path TO {}").format(schema))
        a.execute("CREATE TABLE accounts (id int PRIMARY KEY, v int NOT NULL)")
        a.execute("INSERT INTO accounts VALUES (1,10), (2,20)")

    def blocked(self, sql):
        """Hand back control only when B is actually waiting on A."""
        future = self.pool.submit(outcome, self.b, sql)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if future.done():
                self.fail(f"{sql} finished before release: {future.result()}")
            if self.monitor.execute(
                "SELECT %s::int = ANY(pg_blocking_pids(%s::int))",
                (self.a.info.backend_pid, self.b.info.backend_pid),
            ).fetchone()[0]:
                return future
            time.sleep(0.005)
        self.fail(f"No wait edge for {sql}")

    def test_matrix(self):
        a, b = self.a, self.b
        for matrix, template in [
            (TABLE, "LOCK TABLE accounts IN {} MODE"),
            (ROW, "SELECT id FROM accounts WHERE id=1 FOR {}"),
        ]:
            for holder, (i, requester) in product(matrix, enumerate(matrix)):
                with self.subTest(holder=holder, requester=requester):
                    a.execute("BEGIN")
                    b.execute("BEGIN")
                    try:
                        a.execute(template.format(holder))
                        expected = "55P03" if matrix[holder][i] == "X" else (
                            [(1,)] if matrix is ROW else "LOCK TABLE"
                        )
                        self.assertEqual(outcome(b, template.format(requester) + " NOWAIT"), expected)
                    finally:
                        a.execute("ROLLBACK")
                        b.execute("ROLLBACK")

    def test_isolation_levels(self):
        a, b = self.a, self.b
        for level in ("read uncommitted", "read committed", "repeatable read", "serializable"):
            with self.subTest(level=level):
                fixed = level in ("repeatable read", "serializable")
                a.execute("UPDATE accounts SET v=0 WHERE id=1")
                b.execute("BEGIN ISOLATION LEVEL " + level)
                a.execute("UPDATE accounts SET v=10 WHERE id=1")
                a.execute("BEGIN")
                a.execute("UPDATE accounts SET v=30 WHERE id=1")
                a.execute("INSERT INTO accounts VALUES (3,40)")
                read = "SELECT v FROM accounts WHERE v>=10 ORDER BY v"
                self.assertEqual(outcome(b, read), [(10,), (20,)])
                self.assertEqual(outcome(b, "SHOW transaction_isolation"), [(level,)])
                a.execute("COMMIT")
                expected = [(10,), (20,)] if fixed else [(20,), (30,), (40,)]
                self.assertEqual(outcome(b, read), expected)
                self.assertEqual(outcome(b, "SELECT v FROM accounts WHERE id=1 FOR UPDATE"),
                                 "40001" if fixed else [(30,)])
                b.execute("ROLLBACK")
                self.assertEqual(outcome(b, read), [(20,), (30,), (40,)])
                a.execute("DELETE FROM accounts WHERE id=3")

    def test_write_skew(self):
        a, b = self.a, self.b
        for level in ("REPEATABLE READ", "SERIALIZABLE"):
            a.execute("UPDATE accounts SET v=1")
            for c in (a, b):
                c.execute("BEGIN ISOLATION LEVEL " + level)
                self.assertEqual(outcome(c, "SELECT count(*) FROM accounts WHERE v=1"), [(2,)])
            a.execute("UPDATE accounts SET v=0 WHERE id=1")
            b.execute("UPDATE accounts SET v=0 WHERE id=2")
            results = sorted(outcome(c, "COMMIT") for c in (a, b))
            serial = level == "SERIALIZABLE"
            self.assertEqual(results, ["40001", "COMMIT"] if serial else ["COMMIT", "COMMIT"])
            self.assertEqual(outcome(a, "SELECT sum(v) FROM accounts"), [(1 if serial else 0,)])

    def test_wait_recheck(self):
        a, b = self.a, self.b
        for finish, expected in [("COMMIT", "DELETE 0"), ("ROLLBACK", "DELETE 1")]:
            a.execute("BEGIN")
            a.execute("UPDATE accounts SET v=v+10")
            waiting = self.blocked("DELETE FROM accounts WHERE v=20")
            a.execute(finish)
            self.assertEqual(waiting.result(), expected)
            self.assertEqual(outcome(b, "SELECT id,v FROM accounts ORDER BY id"),
                             [(1,20), (2,30)] if finish == "COMMIT" else [(2,30)])

    def test_order_before_lock_wait(self):
        a = self.a
        a.execute("BEGIN")
        a.execute("UPDATE accounts SET v=30 WHERE id=1")
        waiting = self.blocked("SELECT v FROM accounts ORDER BY v FOR UPDATE")
        a.execute("COMMIT")
        self.assertEqual(waiting.result(), [(30,), (20,)])

    def test_skip_and_savepoint(self):
        a, b = self.a, self.b
        a.execute("BEGIN")
        a.execute("SELECT * FROM accounts WHERE id=1 FOR UPDATE")
        a.execute("SAVEPOINT s")
        a.execute("SELECT * FROM accounts WHERE id=2 FOR UPDATE")
        scan = "SELECT id FROM accounts ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED"
        self.assertEqual(outcome(b, scan), [])
        a.execute("ROLLBACK TO s")
        self.assertEqual(outcome(b, scan), [(2,)])
        a.execute("ROLLBACK")
        self.assertEqual(outcome(b, scan), [(1,)])

    def test_upsert_wait(self):
        for action, finish, expected in [
            ("NOTHING", "COMMIT", []),
            ("UPDATE SET v=accounts.v+excluded.v", "COMMIT", [(12,)]),
            ("NOTHING", "ROLLBACK", [(5,)]),
        ]:
            self.a.execute("DELETE FROM accounts WHERE id=3")
            self.a.execute("BEGIN")
            self.a.execute("INSERT INTO accounts VALUES (3,7)")
            waiting = self.blocked(
                f"INSERT INTO accounts VALUES (3,5) ON CONFLICT (id) DO {action} RETURNING v"
            )
            self.a.execute(finish)
            self.assertEqual(waiting.result(), expected)
            self.assertEqual(outcome(self.b, "SELECT v FROM accounts WHERE id=3"), expected or [(7,)])

    def test_foreign_key(self):
        self.a.execute("CREATE TABLE dependents (pid int REFERENCES accounts)")
        self.a.execute("BEGIN")
        self.a.execute("DELETE FROM accounts WHERE id=1")
        waiting = self.blocked("INSERT INTO dependents VALUES (1)")
        self.a.execute("COMMIT")
        self.assertEqual(waiting.result(), "23503")
        self.assertEqual(outcome(self.b, "SELECT * FROM dependents"), [])

    def test_snapshot_after_table_wait(self):
        self.a.execute("BEGIN")
        self.a.execute("LOCK TABLE accounts IN ACCESS EXCLUSIVE MODE")
        self.a.execute("UPDATE accounts SET v=v+10")
        waiting = self.blocked("SELECT v FROM accounts ORDER BY id")
        self.a.execute("COMMIT")
        self.assertEqual(waiting.result(), [(20,), (30,)])

    def test_rewrite_before_first_access(self):
        a, b = self.a, self.b
        for level in ("READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"):
            for finish in ("COMMIT", "ROLLBACK"):
                with self.subTest(level=level, finish=finish):
                    a.execute(f"BEGIN ISOLATION LEVEL {level}")
                    a.execute("SELECT 42")
                    b.execute("BEGIN")
                    b.execute("ALTER TABLE accounts ALTER COLUMN v TYPE text USING v::text")
                    b.execute(finish)
                    query = "SELECT v FROM accounts ORDER BY id"
                    cur = a.execute(query)
                    self.assertEqual(cur.description[0].type_code, 25 if finish == "COMMIT" else 23)
                    expected = [(10,), (20,)]
                    if finish == "COMMIT":
                        expected = [("10",), ("20",)] if level == "READ COMMITTED" else []
                    self.assertEqual(cur.fetchall(), expected)
                    a.execute("COMMIT")
                    if finish == "COMMIT":
                        self.assertEqual(outcome(a, query), [("10",), ("20",)])
                        b.execute("ALTER TABLE accounts ALTER COLUMN v TYPE int USING v::int")

    def test_reader_delays_rewrite(self):
        self.a.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        query = "SELECT v FROM accounts ORDER BY id"
        self.assertEqual(outcome(self.a, query), [(10,), (20,)])
        waiting = self.blocked("ALTER TABLE accounts ALTER COLUMN v TYPE text USING v::text")
        self.assertEqual(outcome(self.a, query), [(10,), (20,)])
        self.a.execute("COMMIT")
        self.assertEqual(waiting.result(), "ALTER TABLE")
        self.assertEqual(outcome(self.a, query), [("10",), ("20",)])

    def test_metadata_and_catalog_snapshots(self):
        a, b = self.a, self.b
        a.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        a.execute("SELECT 42")
        b.execute("ALTER TABLE accounts ADD COLUMN extra int DEFAULT 99")
        catalog = ("SELECT attname FROM pg_catalog.pg_attribute "
                   "WHERE attrelid='accounts'::regclass AND attnum>0 ORDER BY attnum")
        self.assertEqual(outcome(a, "SELECT * FROM accounts WHERE id=1"), [(1, 10, 99)])
        self.assertEqual(outcome(a, catalog), [("id",), ("v",)])
        a.execute("COMMIT")
        self.assertEqual(outcome(a, catalog), [("id",), ("v",), ("extra",)])

    def test_truncate_visibility(self):
        for level in ("REPEATABLE READ", "SERIALIZABLE"):
            with self.subTest(level=level):
                self.a.execute(f"BEGIN ISOLATION LEVEL {level}")
                self.a.execute("SELECT 42")
                self.b.execute(f"BEGIN ISOLATION LEVEL {level}")
                self.b.execute("TRUNCATE accounts")
                self.b.execute("INSERT INTO accounts VALUES (3,30)")
                self.b.execute("COMMIT")
                self.assertEqual(outcome(self.a, "SELECT * FROM accounts"), [])
                self.a.execute("COMMIT")
                self.assertEqual(outcome(self.a, "SELECT * FROM accounts"), [(3, 30)])
                self.a.execute("UPDATE accounts SET v=40")

    def test_cursor_keeps_its_view(self):
        self.a.execute("BEGIN")
        self.a.execute("DECLARE existing CURSOR FOR SELECT v FROM accounts ORDER BY id")
        self.b.execute("UPDATE accounts SET v=v+1")
        self.assertEqual(outcome(self.a, "FETCH ALL FROM existing"), [(10,), (20,)])
        self.assertEqual(outcome(self.a, "SELECT v FROM accounts ORDER BY id"), [(11,), (21,)])
        self.a.execute("COMMIT")

    def test_chain_starts_new_snapshot(self):
        self.a.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        query = "SELECT v FROM accounts WHERE id=1"
        self.assertEqual(outcome(self.a, query), [(10,)])
        for end, new in [("COMMIT", 11), ("ROLLBACK", 12)]:
            self.b.execute("UPDATE accounts SET v=v+1 WHERE id=1")
            self.assertEqual(outcome(self.a, query), [(new-1,)])
            self.a.execute(end + " AND CHAIN")
            self.assertEqual(outcome(self.a, query), [(new,)])
        self.a.execute("ROLLBACK")

    def test_upsert_filter_still_locks(self):
        self.a.execute("BEGIN")
        self.assertEqual(outcome(self.a, "INSERT INTO accounts VALUES(1,50) ON CONFLICT(id) "
                                 "DO UPDATE SET v=excluded.v WHERE false RETURNING v"), [])
        lock = "SELECT v FROM accounts WHERE id=1 FOR UPDATE NOWAIT"
        self.assertEqual(outcome(self.b, lock), "55P03")
        self.a.execute("COMMIT")
        self.assertEqual(outcome(self.b, lock), [(10,)])

    def test_merge_rechecks_condition(self):
        a = self.a
        a.execute("BEGIN")
        a.execute("UPDATE accounts SET v=11 WHERE id=1")
        waiting = self.blocked(
            "MERGE INTO accounts t USING (VALUES(1)) s(id) ON t.id=s.id "
            "WHEN MATCHED AND t.v=10 THEN DELETE "
            "WHEN MATCHED THEN UPDATE SET v=t.v+1 RETURNING merge_action(),old.v,new.v")
        a.execute("COMMIT")
        self.assertEqual(waiting.result(), [("UPDATE", 11, 12)])
        self.assertEqual(outcome(a, "SELECT * FROM accounts WHERE id=1"), [(1, 12)])

    def test_merge_concurrent_insert(self):
        self.a.execute("BEGIN")
        self.a.execute("INSERT INTO accounts VALUES(3,30)")
        waiting = self.blocked(
            "MERGE INTO accounts t USING (VALUES(3)) s(id) ON t.id=s.id "
            "WHEN MATCHED THEN UPDATE SET v=31 WHEN NOT MATCHED THEN INSERT VALUES (s.id,32)")
        self.a.execute("COMMIT")
        self.assertEqual(waiting.result(), "23505")
        self.assertEqual(outcome(self.b, "SELECT v FROM accounts WHERE id=3"), [(30,)])

    def test_ddl_wait(self):
        for finish in ("ROLLBACK", "COMMIT"):
            self.a.execute("BEGIN")
            self.a.execute("ALTER TABLE accounts ADD COLUMN extra int DEFAULT 42")
            waiting = self.blocked("SELECT * FROM accounts WHERE id=1")
            self.a.execute(finish)
            self.assertEqual(waiting.result(), [(1,10,42)] if finish == "COMMIT" else [(1,10)])

    def test_timeouts(self):
        self.a.execute("BEGIN")
        self.a.execute("LOCK TABLE accounts IN ACCESS EXCLUSIVE MODE")
        for option, code in [("lock_timeout", "55P03"), ("statement_timeout", "57014")]:
            self.b.execute("BEGIN")
            self.b.execute(f"SET LOCAL {option}='100ms'")
            self.assertEqual(outcome(self.b, "SELECT * FROM accounts FOR UPDATE SKIP LOCKED"), code)
            self.assertEqual(self.b.info.transaction_status, TransactionStatus.INERROR)
            self.assertEqual(outcome(self.b, "SELECT 1"), "25P02")
            self.assertEqual(outcome(self.b, "COMMIT"), "ROLLBACK")

    def test_session_deadlines(self):
        for setting, code in [
            ("idle_session_timeout", "57P05"),
            ("idle_in_transaction_session_timeout", "25P03"),
            ("transaction_timeout", "25P04"),
        ]:
            with self.subTest(setting=setting), self.connect() as c:
                if setting != "idle_session_timeout":
                    c.execute("BEGIN")
                    c.execute(psycopg.sql.SQL("UPDATE {}.accounts SET v=99").format(
                        psycopg.sql.Identifier(self._testMethodName)))
                c.execute(f"SET {setting}='150ms'")
                self.assertTrue(select.select([c], [], [], 5)[0], "No timeout response")
                self.assertEqual(outcome(c, "SELECT 1"), code)
                self.assertTrue(c.closed)
                self.assertEqual(outcome(self.a, "SELECT v FROM accounts ORDER BY id"), [(10,), (20,)])

    def test_cancel_wait(self):
        self.a.execute("BEGIN")
        self.a.execute("SELECT * FROM accounts WHERE id=1 FOR UPDATE")
        self.b.execute("BEGIN")
        self.b.execute("SAVEPOINT s")
        waiting = self.blocked("UPDATE accounts SET v=111 WHERE id=1")
        self.b.cancel_safe(timeout=3)
        self.assertEqual(waiting.result(), "57014")
        self.b.execute("ROLLBACK TO s")
        self.assertEqual(outcome(self.b, "SELECT v FROM accounts WHERE id=1"), [(10,)])
        self.b.execute("COMMIT")

    def test_sequence_restart(self):
        a = self.a
        a.execute("CREATE SEQUENCE seq")
        a.execute("BEGIN")
        self.assertEqual(outcome(a, "SELECT nextval('seq')"), [(1,)])
        self.assertEqual(outcome(self.b, "SELECT nextval('seq')"), [(2,)])
        a.execute("ROLLBACK")
        for finish, value in [("ROLLBACK", 3), ("COMMIT", 42)]:
            a.execute("BEGIN")
            a.execute("ALTER SEQUENCE seq RESTART WITH 42")
            waiting = self.blocked("SELECT nextval('seq')")
            a.execute(finish)
            self.assertEqual(waiting.result(), [(value,)])

    def test_row_lock_strength(self):
        for change, expected in [
            ("SET v=0", [(1,)]),
            ("SET id=3", "55P03"),
        ]:
            self.a.execute("BEGIN")
            self.a.execute("UPDATE accounts " + change + " WHERE id=1")
            self.assertEqual(outcome(self.b, "SELECT id FROM accounts WHERE id=1 FOR KEY SHARE NOWAIT"),
                             expected)
            self.a.execute("ROLLBACK")

    def test_index_build(self):
        self.a.execute("BEGIN")
        self.a.execute("CREATE INDEX accounts_v ON accounts(v)")
        self.assertEqual(outcome(self.b, "SELECT count(*) FROM accounts"), [(2,)])
        waiting = self.blocked("INSERT INTO accounts VALUES (3,42)")
        self.a.execute("COMMIT")
        self.assertEqual(waiting.result(), "INSERT 0 1")

    def test_extended_bind(self):
        self.b.prepare_threshold = 5
        sql = "SELECT %s::integer, %s::text, %s::bytea, %s::integer[]"
        for binary in (False, True):
            for value in (None, -2147483648, 2147483647):
                args = (value, "文字列", bytes([0, 255]), [1, None, 3])
                cursor = self.b.execute(sql, args, prepare=True, binary=binary)
                self.assertEqual(cursor.fetchone(), args)
                self.assertEqual([d.type_code for d in cursor.description], [23, 25, 17, 1007])
        with self.assertRaises(psycopg.errors.SyntaxError):
            self.b.execute("SELECT %s::int; SELECT 2", (1,), prepare=True)
        self.assertEqual(outcome(self.b, "SELECT 1"), [(1,)])

    def test_deadlock(self):
        a, b = self.a, self.b
        for c, key in [(a, 1), (b, 2)]:
            c.execute("BEGIN")
            c.execute(f"UPDATE accounts SET v=v+1 WHERE id={key}")
        waiting = self.blocked("UPDATE accounts SET v=v+1 WHERE id=1")
        results = [outcome(a, "UPDATE accounts SET v=v+1 WHERE id=2"), waiting.result()]
        self.assertCountEqual(results, ["40P01", "UPDATE 1"])
        for c, result in zip((a, b), results):
            self.assertEqual(outcome(c, "COMMIT"), "ROLLBACK" if result == "40P01" else "COMMIT")
        self.assertEqual(outcome(a, "SELECT v FROM accounts ORDER BY id"), [(11,), (21,)])


if __name__ == "__main__":
    unittest.main()
