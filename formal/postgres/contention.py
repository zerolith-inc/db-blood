"""Fixed PostgreSQL 18.7 schedules. Only the observer decides when a wait exists."""
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import product

import psycopg
from psycopg.pq import TransactionStatus as Tx


READ = "SELECT id,v FROM accounts ORDER BY id"
EXCLUSIVE = "LOCK TABLE accounts IN ACCESS EXCLUSIVE MODE"
ROW_LOCK = "SELECT v FROM accounts WHERE id=1 FOR "
ROW_MODES = ("KEY SHARE", "SHARE", "NO KEY UPDATE", "UPDATE")
ROW_CONFLICTS = ("...X", "..XX", ".XXX", "XXXX")
INITIAL = [(1, 10), (2, 20)]
UPDATE = "UPDATE accounts SET v=v+1 WHERE id=1 RETURNING old.v,new.v"


def result(conn, sql):
    try:
        cur = conn.execute(sql)
        return cur.fetchall() if cur.description else cur.statusmessage
    except psycopg.Error as exc:
        if exc.sqlstate is None:
            raise
        return exc.sqlstate


class Contention(unittest.TestCase):
    def setUp(self):
        def connect():
            conn = psycopg.connect(host=os.environ["ZDB_REFERENCE_SOCKET"], autocommit=True,
                                   prepare_threshold=None)
            self.addCleanup(conn.close)
            return conn

        self.a, self.b, self.c, self.observer = (connect() for _ in range(4))
        self.pool = self.enterContext(ThreadPoolExecutor(max_workers=6))
        self.assertEqual(self.observer.info.server_version, 180007)
        schema = psycopg.sql.Identifier(f"{self._testMethodName}_{self.observer.info.backend_pid}")
        self.observer.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(schema))

        def configure(conn):
            conn.execute(psycopg.sql.SQL("SET search_path TO {}").format(schema))
            conn.execute("SET statement_timeout='10s'")
            return conn

        self.session = lambda: configure(connect())
        for conn in (self.a, self.b, self.c, self.observer):
            configure(conn)
        self.observer.execute("CREATE TABLE accounts (id int PRIMARY KEY, v int NOT NULL)")
        self.observer.execute("INSERT INTO accounts VALUES (1,10), (2,20)")

    def waiting(self, conn, sql, blocker, *, snapshot=False):
        future = self.pool.submit(result, conn, sql)
        self.edge(conn, blocker, future, snapshot=snapshot)
        return future

    def edge(self, conn, blocker, future, *, snapshot=False):
        query = ("SELECT pg_safe_snapshot_blocking_pids(%s::int)" if snapshot
                 else "SELECT pg_blocking_pids(%s::int)")
        pid, expected = conn.info.backend_pid, blocker.info.backend_pid
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if future.done():
                self.fail(f"{pid} finished before release by {expected}: {future.result()}")
            blockers = self.observer.execute(query, (pid,)).fetchone()[0]
            if expected in blockers:
                return
            time.sleep(0.005)
        self.fail(f"Expected {pid} to wait on {expected}, last blockers {blockers}")

    def finish(self, conn, command="COMMIT", expected=None):
        self.assertEqual(result(conn, command), expected or command)
        self.assertEqual(conn.info.transaction_status, Tx.IDLE)

    def failed(self, conn):
        self.assertEqual(conn.info.transaction_status, Tx.INERROR)
        self.assertEqual(result(conn, "SELECT 1"), "25P02")
        self.finish(conn, expected="ROLLBACK")

    def final(self, rows):
        for conn in (self.a, self.b, self.c):
            self.assertEqual(conn.info.transaction_status, Tx.IDLE)
        self.assertEqual(result(self.observer, READ), rows)

    def reader_queue(self):
        a, b, c = self.a, self.b, self.c
        a.execute("BEGIN")
        self.assertEqual(result(a, READ), INITIAL)
        b.execute("BEGIN")
        lock = self.waiting(b, EXCLUSIVE, a)
        reader = self.waiting(c, READ, b)
        return lock, reader

    def test_primary_name_after_drop(self):
        a, b, c = self.a, self.b, self.c
        a.execute("CREATE TABLE u(v bigint); CREATE INDEX t_pkey ON u(v)")
        a.execute("BEGIN; CREATE TABLE t(x bigint)")
        creator = self.waiting(b, "CREATE TABLE t(k bigint PRIMARY KEY)", a)
        self.assertEqual(result(c, "DROP INDEX t_pkey"), "DROP INDEX")
        self.edge(b, a, creator)
        self.finish(a, "ROLLBACK")
        self.assertEqual(creator.result(), "CREATE TABLE")
        self.assertEqual(result(self.observer, "SELECT conname FROM pg_constraint "
                                "WHERE conrelid='t'::regclass AND contype='p'"), [("t_pkey",)])
        b.execute("INSERT INTO t VALUES(1)")
        with self.assertRaises(psycopg.errors.UniqueViolation) as duplicate:
            b.execute("INSERT INTO t VALUES(1)")
        self.assertEqual(duplicate.exception.diag.constraint_name, "t_pkey")
        self.assertEqual(result(self.observer, "SELECT * FROM t"), [(1,)])
        self.final(INITIAL)

    def test_select_during_drop_index(self):
        a, b = self.a, self.b
        a.execute("CREATE TABLE t(v bigint); CREATE TABLE u(v bigint)")
        table = "CREATE TABLE ix(v bigint); INSERT INTO ix VALUES(1)"
        for change, end, code, owner in [
            (table, "COMMIT", None, None),
            (table, "ROLLBACK", "42809", "t"),
            ("", "COMMIT", "42P01", None),
            ("CREATE INDEX ix ON u(v)", "COMMIT", "42809", "u"),
        ]:
            a.execute("CREATE INDEX ix ON t(v)")
            a.execute("BEGIN; DROP INDEX ix;" + change)
            # Keep the cursor and diagnostic position as well as SQLSTATE.
            reader = self.pool.submit(b.execute, "SELECT * FROM ix")
            self.edge(b, a, reader)
            self.finish(a, end)
            if code is None:
                cursor = reader.result()
                self.assertEqual(cursor.statusmessage, "SELECT 1")
                self.assertEqual(cursor.fetchall(), [(1,)])
                self.assertEqual(result(self.observer, "SELECT * FROM ix"), [(1,)])
                a.execute("DROP TABLE ix")
            else:
                with self.assertRaises(psycopg.Error) as error:
                    reader.result()
                self.assertEqual(error.exception.sqlstate, code)
                self.assertEqual(error.exception.diag.statement_position, "15")
                self.assertEqual(result(self.observer, "SELECT indrelid::regclass::text FROM pg_index "
                                        "WHERE indexrelid=to_regclass('ix')"), [(owner,)] if owner else [])
                if owner:
                    a.execute("DROP INDEX ix")
            self.final(INITIAL)

    def test_drop_index_rechecks_owner(self):
        a, b, c = self.a, self.b, self.c

        def waiting_on(table):
            # Include both tables so a stale grant on t also fails the check.
            locks = self.observer.execute(
                "SELECT relation::regclass::text, mode, granted FROM pg_locks "
                "WHERE pid=%s AND relation IN ('t'::regclass, 'u'::regclass)",
                (b.info.backend_pid,),
            )
            self.assertEqual(locks.fetchall(), [(table, "AccessExclusiveLock", False)])

        a.execute("CREATE TABLE t(v text); CREATE TABLE u(k bigint); CREATE INDEX ix ON t(v)")
        a.execute("BEGIN; DROP INDEX ix; CREATE INDEX ix ON u(k)")
        b.execute("BEGIN")
        drop = self.waiting(b, "DROP INDEX ix", a)
        waiting_on("t")
        c.execute("BEGIN")
        self.assertEqual(result(c, "SELECT * FROM u"), [])
        self.finish(a)
        self.edge(b, c, drop)
        waiting_on("u")
        self.assertEqual(result(c, "SELECT * FROM t"), [])
        self.finish(c)
        self.assertEqual(drop.result(), "DROP INDEX")
        reader = self.waiting(c, "SELECT * FROM u", b)
        self.finish(b)
        self.assertEqual(reader.result(), [])
        self.assertEqual(result(self.observer, "SELECT to_regclass('ix')"), [(None,)])
        self.final(INITIAL)

    def test_queued_exclusive(self):
        lock, reader = self.reader_queue()
        self.finish(self.a)
        self.assertEqual(lock.result(), "LOCK TABLE")
        self.assertEqual(result(self.b, UPDATE), [(10, 11)])
        self.edge(self.c, self.b, reader)
        self.finish(self.b)
        self.assertEqual(reader.result(), [(1, 11), (2, 20)])
        self.final([(1, 11), (2, 20)])

    def test_disjoint_table_queue(self):
        self.table_queues(linked=False)

    def test_linked_table_queues(self):
        self.table_queues(linked=True)

    def table_queues(self, linked):
        self.observer.execute("CREATE TABLE shared_table (v int)")
        self.observer.execute("CREATE TABLE other_table (v int)")
        a, b, c = self.a, self.b, self.c
        d, e = self.session(), self.session()
        # With A on both paths the detector matters. Let D, the request
        # closing the cycle, run detection before any earlier waiter.
        bypassing = a if linked else self.session()
        for conn in (a, b, c, d, e) if linked else (a, b, c, d, e, bypassing):
            if linked:
                conn.execute("SET deadlock_timeout='500ms'" if conn is d
                             else "SET deadlock_timeout='6s'")
            conn.execute("BEGIN")
        for conn in (c, bypassing):
            conn.execute("LOCK shared_table IN ACCESS SHARE MODE")
        a.execute("LOCK accounts IN ACCESS SHARE MODE")
        d.execute("LOCK other_table IN ACCESS SHARE MODE")

        write = self.waiting(b, EXCLUSIVE, a)
        read = self.waiting(c, READ, b)
        other = self.waiting(e, "LOCK other_table IN ACCESS EXCLUSIVE MODE", d)
        bypass = self.waiting(bypassing, "LOCK other_table IN ACCESS SHARE MODE", e)
        cycle = self.waiting(d, "LOCK shared_table IN ACCESS EXCLUSIVE MODE", bypassing)
        self.assertEqual(bypass.result(timeout=5), "LOCK TABLE")
        if not linked:
            self.finish(bypassing)
        self.edge(d, c, cycle)
        self.edge(c, b, read)
        self.finish(a)
        self.assertEqual(write.result(timeout=5), "LOCK TABLE")
        self.assertEqual(result(b, UPDATE), [(10, 11)])
        self.finish(b)
        self.assertEqual(read.result(timeout=5), [(1, 11), (2, 20)])
        self.finish(c)
        self.assertEqual(cycle.result(timeout=5), "LOCK TABLE")
        self.finish(d)
        self.assertEqual(other.result(timeout=5), "LOCK TABLE")
        self.finish(e)
        self.final([(1, 11), (2, 20)])

    def test_queued_cancel(self):
        lock, reader = self.reader_queue()
        self.b.cancel_safe(timeout=3)
        self.assertEqual(lock.result(), "57014")
        self.assertEqual(reader.result(), INITIAL)
        self.failed(self.b)
        self.finish(self.a)
        self.final(INITIAL)

    def test_upgrade_rollback(self):
        a, b, c = self.a, self.b, self.c
        a.execute("BEGIN")
        a.execute("LOCK TABLE accounts IN ACCESS SHARE MODE")
        a.execute("SAVEPOINT s")
        a.execute(EXCLUSIVE)
        reader = self.waiting(b, READ, a)
        a.execute("ROLLBACK TO s")
        self.assertEqual(reader.result(), INITIAL)
        c.execute("BEGIN")
        self.assertEqual(result(c, EXCLUSIVE + " NOWAIT"), "55P03")
        self.failed(c)
        self.finish(a)
        self.final(INITIAL)

    def test_row_upgrade_rollback(self):
        a, b, c = self.a, self.b, self.c
        a.execute("BEGIN")
        a.execute("SELECT id FROM accounts WHERE id=1 FOR KEY SHARE")
        a.execute("SAVEPOINT s")
        a.execute("SELECT id FROM accounts WHERE id=1 FOR UPDATE")
        writer = self.waiting(b, UPDATE, a)
        a.execute("ROLLBACK TO s")
        self.assertEqual(writer.result(), [(10, 11)])
        probe = "SELECT v FROM accounts WHERE id=1 FOR UPDATE NOWAIT"
        self.assertEqual(result(c, probe), "55P03")
        self.finish(a)
        self.assertEqual(result(c, probe), [(11,)])
        self.final([(1, 11), (2, 20)])

    def test_prior_row_lock(self):
        a, b = self.a, self.b
        a.execute("BEGIN")
        a.execute("SELECT * FROM accounts WHERE id=1 FOR UPDATE")
        a.execute("SAVEPOINT s")
        self.assertEqual(result(a, UPDATE), [(10, 11)])
        a.execute("ROLLBACK TO s")
        self.assertEqual(result(a, READ), INITIAL)
        writer = self.waiting(b, UPDATE, a)
        self.finish(a)
        self.assertEqual(writer.result(), [(10, 11)])
        self.final([(1, 11), (2, 20)])

    def test_nested_release(self):
        a, b = self.a, self.b
        a.execute("BEGIN")
        xid = a.execute("SELECT pg_current_xact_id()::text").fetchone()[0]
        a.execute("SAVEPOINT s")
        a.execute("SAVEPOINT t")
        self.assertEqual(result(a, UPDATE), [(10, 11)])
        a.execute("RELEASE t")
        self.assertEqual(result(a, READ), [(1, 11), (2, 20)])
        self.assertEqual(result(self.c, READ), INITIAL)
        writer = self.waiting(b, UPDATE, a)
        # RELEASE has already removed the inner XID lock. B waits on A's top XID.
        lock = self.observer.execute(
            "SELECT transactionid::text FROM pg_locks WHERE pid=%s AND NOT granted",
            (b.info.backend_pid,),
        )
        self.assertEqual(lock.fetchall(), [(xid,)])
        a.execute("ROLLBACK TO s")
        self.assertEqual(result(self.c, "SELECT v FROM accounts WHERE id=1 FOR UPDATE NOWAIT"),
                         [(10,)])
        self.edge(b, a, writer)
        self.finish(a)
        self.assertEqual(writer.result(), [(10, 11)])
        self.final([(1, 11), (2, 20)])

    def test_released_write_queue(self):
        self.increments("COMMIT", 13, released=True)

    def test_rolled_back_release_queue(self):
        self.increments("COMMIT", 12, released=True, rewind=True)

    def released_writer(self):
        self.a.execute("BEGIN")
        self.a.execute("SAVEPOINT outer_scope")
        self.a.execute("SAVEPOINT s")
        self.assertEqual(result(self.a, UPDATE), [(10, 11)])
        self.a.execute("RELEASE s")
        self.b.execute("BEGIN")

    def cancel_first(self, early):
        a, b, c = self.a, self.b, self.c
        self.released_writer()
        second = self.waiting(b, UPDATE, a)
        third = self.waiting(c, "UPDATE accounts SET v=v+4 WHERE id=1 RETURNING old.v,new.v", b)
        if not early:
            a.execute("ROLLBACK TO outer_scope")
        b.cancel_safe(timeout=3)
        self.assertEqual(second.result(), "57014")
        self.failed(b)
        if early:
            self.edge(c, a, third)
            a.execute("ROLLBACK TO outer_scope")
            self.edge(c, a, third)
            self.finish(a)
        self.assertEqual(third.result(), [(10, 14)])
        if not early:
            self.finish(a)
        self.final([(1, 14), (2, 20)])

    def test_cancel_before_rewind(self):
        self.cancel_first(True)

    def test_cancel_after_rewind(self):
        self.cancel_first(False)

    def test_wait_across_release(self):
        a, b = self.a, self.b
        for sql in (UPDATE, "SELECT v FROM accounts WHERE id=1 FOR UPDATE"):
            a.execute("BEGIN")
            xid = a.execute("SELECT pg_current_xact_id()::text").fetchone()[0]
            a.execute("SAVEPOINT s")
            a.execute("SAVEPOINT t")
            a.execute(sql)
            b.execute("BEGIN")
            waiter = self.waiting(b, UPDATE, a)
            query = "SELECT transactionid::text FROM pg_locks WHERE pid=%s AND NOT granted"
            pid = (b.info.backend_pid,)
            self.assertNotEqual(self.observer.execute(query, pid).fetchall(), [(xid,)])
            a.execute("RELEASE t")
            deadline = time.monotonic() + 5
            while self.observer.execute(query, pid).fetchall() != [(xid,)]:
                if waiter.done() or time.monotonic() > deadline:
                    self.fail("wait did not transfer to the top-level XID")
                time.sleep(0.005)
            a.execute("ROLLBACK TO s")
            self.edge(b, a, waiter)
            self.finish(a)
            self.assertEqual(waiter.result(timeout=5), [(10, 11)])
            self.finish(b, "ROLLBACK")
            self.final(INITIAL)

    def test_release_ownership(self):
        # Before inner SAVEPOINT, inside it, after RELEASE. Check the
        # complete 3 x 2 x 3 matrix against the observed top-level waits.
        a, b = self.a, self.b
        ops = {"L": "SELECT v FROM accounts WHERE id=1 FOR UPDATE", "U": UPDATE}
        top = {"-L-", "-LL", "-U-", "-UL", "-UU"}
        for before in "-LU":
            for inner in "LU":
                for after in "-LU":
                    case = before + inner + after
                    with self.subTest(case=case):
                        a.execute("BEGIN")
                        xid = a.execute("SELECT pg_current_xact_id()::text").fetchone()[0]
                        a.execute("SAVEPOINT s")
                        if before != "-":
                            a.execute(ops[before])
                        a.execute("SAVEPOINT t")
                        a.execute(ops[inner])
                        a.execute("RELEASE t")
                        if after != "-":
                            a.execute(ops[after])
                        b.execute("BEGIN")
                        waiter = self.waiting(b, UPDATE, a)
                        waits = self.observer.execute(
                            "SELECT transactionid::text FROM pg_locks WHERE pid=%s AND NOT granted "
                            "AND locktype='transactionid'", (b.info.backend_pid,)).fetchall()
                        self.assertEqual(len(waits), 1)
                        self.assertEqual(waits[0][0] == xid, case in top)
                        a.execute("ROLLBACK TO s")
                        if case in top:
                            self.edge(b, a, waiter)
                            self.finish(a)
                        self.assertEqual(waiter.result(timeout=5), [(10, 11)])
                        if case not in top:
                            self.finish(a)
                        self.finish(b, "ROLLBACK")
                        self.final(INITIAL)

    def test_compatible_row_reader(self):
        a, b, c = self.a, self.b, self.c
        read = "SELECT v FROM accounts WHERE id=1 FOR "
        a.execute("BEGIN")
        self.assertEqual(result(a, read + "KEY SHARE"), [(10,)])
        b.execute("BEGIN")
        writer = self.waiting(b, read + "UPDATE", a)
        for suffix in (" NOWAIT", " SKIP LOCKED", ""):
            c.execute("BEGIN")
            self.assertEqual(result(c, read + "SHARE" + suffix), [(10,)])
            self.edge(b, a, writer)
            self.finish(c)
        # Even with a table upgrade ahead of a queued exclusive request,
        # the row remains compatible with the only current holder.
        d = self.session()
        c.execute("BEGIN")
        c.execute("LOCK accounts IN ACCESS SHARE MODE")
        d.execute("BEGIN")
        exclusive = self.waiting(d, EXCLUSIVE, c)
        self.assertEqual(result(c, read + "SHARE"), [(10,)])
        self.finish(c)
        self.finish(a)
        self.assertEqual(writer.result(), [(10,)])
        self.finish(b)
        self.assertEqual(exclusive.result(), "LOCK TABLE")
        self.finish(d)
        self.final(INITIAL)

    def test_first_conflicting_xid(self):
        a, b, c = self.a, self.b, self.c
        share = "SELECT v FROM accounts WHERE id=1 FOR SHARE"
        first = "SELECT v FROM accounts WHERE id=1 FOR UPDATE"
        for cancel in (True, False):
            for conn in (a, b, c):
                conn.execute("BEGIN")
            for holder in (a, b):
                self.assertEqual(result(holder, share), [(10,)])
            other = "SELECT v FROM accounts WHERE id=2 FOR UPDATE"
            self.assertEqual(result(c, other), [(20,)])
            second = self.waiting(b, other, c)
            third = self.waiting(c, first, a)
            self.assertEqual(self.observer.execute(
                "SELECT pg_blocking_pids(%s)", (c.info.backend_pid,)).fetchone()[0],
                [a.info.backend_pid])
            if cancel:
                b.cancel_safe(timeout=3)
                self.assertEqual(second.result(), "57014")
                self.failed(b)
                self.edge(c, a, third)
                self.finish(a)
                self.assertEqual(third.result(), [(10,)])
                self.finish(c)
            else:
                self.finish(a)
                self.edge(c, b, third)
                outcomes = [future.result(timeout=8) for future in (second, third)]
                self.assertEqual(outcomes.count("40P01"), 1)
                for conn, outcome, value in zip((b, c), outcomes, (20, 10)):
                    if outcome == "40P01":
                        self.failed(conn)
                    else:
                        self.assertEqual(outcome, [(value,)])
                        self.finish(conn)
            self.final(INITIAL)

    def wait_xid(self, conn, xid):
        waits = self.observer.execute(
            "SELECT transactionid::text FROM pg_locks WHERE pid=%s AND NOT granted",
            (conn.info.backend_pid,)).fetchall()
        self.assertEqual(waits, [(xid,)])

    def test_row_xid_survives_rollback(self):
        a, b, c = self.a, self.b, self.c
        for statement, first in (("SELECT v FROM accounts WHERE id=2 FOR UPDATE", b),
                                 ("LOCK TABLE accounts IN ROW SHARE MODE", a)):
            b.execute("BEGIN")
            b.execute("SAVEPOINT s")
            b.execute(statement)
            b.execute("ROLLBACK TO s")
            b.execute("RELEASE s")
            assigned = b.execute("SELECT pg_current_xact_id_if_assigned()::text").fetchone()[0]
            self.assertEqual(assigned is not None, first is b)
            a.execute("BEGIN")
            for holder in (a, b):
                holder.execute(ROW_LOCK + "SHARE")
            waiter = self.waiting(c, ROW_LOCK + "UPDATE", first)
            self.finish(first)
            second = a if first is b else b
            self.edge(c, second, waiter)
            self.finish(second)
            self.assertEqual(waiter.result(timeout=5), [(10,)])
            self.final(INITIAL)

    def test_row_xid_order(self):
        # A locks row 1 first. B can already have an XID from another row.
        a, b, c = self.a, self.b, self.c
        cases = 0
        for i, j, k in product(range(4), repeat=3):
            if ROW_CONFLICTS[i][j] == "X":
                continue
            for reverse in (False, True):
                order = ((b, j), (a, i)) if reverse else ((a, i), (b, j))
                blockers = [conn for conn, mode in order if ROW_CONFLICTS[mode][k] == "X"]
                if not blockers:
                    continue
                with self.subTest(first=ROW_MODES[i], second=ROW_MODES[j],
                                  waiter=ROW_MODES[k], reverse=reverse):
                    for conn in (a, b, c):
                        conn.execute("BEGIN")
                    if reverse:
                        b.execute("SELECT v FROM accounts WHERE id=2 FOR UPDATE")
                    a.execute(ROW_LOCK + ROW_MODES[i])
                    b.execute(ROW_LOCK + ROW_MODES[j])
                    xids = {conn: conn.execute("SELECT pg_current_xact_id()::text").fetchone()[0]
                            for conn in (a, b)}
                    self.assertEqual(int(xids[b]) < int(xids[a]), reverse)
                    waiter = self.pool.submit(result, c, ROW_LOCK + ROW_MODES[k])
                    for blocker in blockers:
                        self.edge(c, blocker, waiter)
                        self.wait_xid(c, xids[blocker])
                        self.finish(blocker)
                    self.assertEqual(waiter.result(timeout=5), [(10,)])
                    self.finish(c)
                    for conn in (a, b):
                        if conn not in blockers:
                            self.finish(conn)
                    self.final(INITIAL)
                    cases += 1
        self.assertEqual(cases, 26)

    def test_reversed_share_cycle(self):
        a, b, c = self.a, self.b, self.c
        self.observer.execute("INSERT INTO accounts VALUES (3,30)")
        for conn in (a, b, c):
            conn.execute("BEGIN")
        b.execute("SELECT v FROM accounts WHERE id=3 FOR UPDATE")
        for holder in (a, b):
            holder.execute(ROW_LOCK + "SHARE")
        c.execute("UPDATE accounts SET v=21 WHERE id=2")
        second = self.waiting(b, "UPDATE accounts SET v=22 WHERE id=2", c)
        third = self.waiting(c, UPDATE, b)
        # The cycle must be detected while A still holds SHARE. If B loses,
        # C must then wait for A before it can update the row.
        if second.result(timeout=8) == "UPDATE 1":
            self.assertEqual(third.result(timeout=5), "40P01")
            self.failed(c)
            self.finish(b)
            self.finish(a)
            self.final([(1, 10), (2, 22), (3, 30)])
        else:
            self.assertEqual(second.result(), "40P01")
            self.failed(b)
            self.edge(c, a, third)
            self.finish(a)
            self.assertEqual(third.result(timeout=5), [(10, 11)])
            self.finish(c)
            self.final([(1, 11), (2, 21), (3, 30)])

    def test_released_row_relock(self):
        a, b, c = self.a, self.b, self.c
        cases = 0
        requests = [(k, ROW_LOCK + mode) for k, mode in enumerate(ROW_MODES)]
        requests.append((ROW_MODES.index("NO KEY UPDATE"), UPDATE))
        for i, j, (k, sql) in product(range(4), range(4), requests):
            if ROW_CONFLICTS[max(i, j)][k] != "X":
                continue
            with self.subTest(inner=ROW_MODES[i], outer=ROW_MODES[j], waiter=sql):
                a.execute("BEGIN")
                top = a.execute("SELECT pg_current_xact_id()::text").fetchone()[0]
                a.execute("SAVEPOINT s")
                a.execute("SAVEPOINT t")
                a.execute(ROW_LOCK + ROW_MODES[i])
                a.execute("RELEASE t")
                # Only the parent subtransaction and top-level XID remain.
                [(outer,)] = self.observer.execute(
                    "SELECT transactionid::text FROM pg_locks WHERE pid=%s AND granted "
                    "AND locktype='transactionid' AND transactionid::text<>%s",
                    (a.info.backend_pid, top)).fetchall()
                a.execute(ROW_LOCK + ROW_MODES[j])
                b.execute("BEGIN")
                waiter = self.waiting(b, sql, a)
                self.wait_xid(b, top if j <= i else outer)
                a.execute("ROLLBACK TO s")
                if j <= i:
                    self.assertEqual(result(c, ROW_LOCK + "UPDATE NOWAIT"), [(10,)])
                    self.edge(b, a, waiter)
                    self.wait_xid(b, top)
                    self.finish(a)
                self.assertEqual(waiter.result(timeout=5), [(10, 11)] if sql == UPDATE else [(10,)])
                if j > i:
                    self.finish(a)
                self.finish(b, "ROLLBACK")
                self.final(INITIAL)
                cases += 1
        self.assertEqual(cases, 50 + 15)

    def test_released_row_modes(self):
        a, b = self.a, self.b
        lock = "SELECT v FROM accounts WHERE id=1 FOR "
        for holder, conflicts in zip(ROW_MODES, ROW_CONFLICTS):
            for mode, conflict in zip(ROW_MODES, conflicts):
                if conflict != "X":
                    continue
                with self.subTest(holder=holder, waiter=mode):
                    a.execute("BEGIN")
                    xid = a.execute("SELECT pg_current_xact_id()::text").fetchone()[0]
                    a.execute("SAVEPOINT s")
                    a.execute("SAVEPOINT t")
                    a.execute(lock + holder)
                    a.execute("RELEASE t")
                    b.execute("BEGIN")
                    waiter = self.waiting(b, lock + mode, a)
                    query = "SELECT transactionid::text FROM pg_locks WHERE pid=%s AND NOT granted"
                    pid = (b.info.backend_pid,)
                    self.assertEqual(self.observer.execute(query, pid).fetchall(), [(xid,)])
                    a.execute("ROLLBACK TO s")
                    self.edge(b, a, waiter)
                    self.assertEqual(self.observer.execute(query, pid).fetchall(), [(xid,)])
                    self.finish(a)
                    self.assertEqual(waiter.result(timeout=5), [(10,)])
                    self.finish(b)
                    self.final(INITIAL)

    def test_row_holder_recheck(self):
        a, b, c = self.a, self.b, self.c
        for conn in (a, b, c):
            conn.execute("BEGIN")
        share = "SELECT v FROM accounts WHERE id=1 FOR SHARE"
        self.assertEqual(result(a, share), [(10,)])
        b.execute("UPDATE accounts SET v=22 WHERE id=2")
        second = self.waiting(b, "SELECT v FROM accounts WHERE id=1 FOR UPDATE", a)
        self.assertEqual(result(c, share), [(10,)])
        third = self.waiting(c, "UPDATE accounts SET v=24 WHERE id=2", b)
        self.edge(b, a, second)
        self.finish(a)
        self.edge(b, c, second)
        outcomes = [future.result(timeout=8) for future in (second, third)]
        self.assertEqual(outcomes.count("40P01"), 1)
        if outcomes[0] == "40P01":
            self.failed(b)
            self.assertEqual(third.result(), "UPDATE 1")
            self.finish(c)
            self.final([(1, 10), (2, 24)])
        else:
            self.failed(c)
            self.assertEqual(second.result(), [(10,)])
            self.finish(b)
            self.final([(1, 10), (2, 22)])

    def test_tuple_wait_chain(self):
        a, b, c, d = self.a, self.b, self.c, self.session()
        lock = "SELECT v FROM accounts WHERE id=1 FOR UPDATE"
        for conn in (a, b, c, d):
            conn.execute("BEGIN")
        a.execute("SAVEPOINT outer_scope")
        a.execute("SAVEPOINT s")
        self.assertEqual(result(a, lock), [(10,)])
        a.execute("RELEASE s")
        c.execute("UPDATE accounts SET v=22 WHERE id=2")
        second = self.waiting(b, lock, a)
        third = self.waiting(c, lock, b)
        a.execute("ROLLBACK TO outer_scope")
        self.assertEqual(result(d, lock + " NOWAIT"), [(10,)])
        fourth = self.waiting(d, "UPDATE accounts SET v=24 WHERE id=2 RETURNING old.v,new.v", c)
        for waiter, blocker in ((d, c), (c, b), (b, a)):
            blockers = self.observer.execute("SELECT pg_blocking_pids(%s)",
                                             (waiter.info.backend_pid,)).fetchone()[0]
            self.assertEqual(blockers, [blocker.info.backend_pid])
        c.cancel_safe(timeout=3)
        self.assertEqual(third.result(), "57014")
        self.failed(c)
        self.assertEqual(fourth.result(), [(20, 24)])
        self.finish(d)
        self.edge(b, a, second)
        self.finish(a)
        self.assertEqual(second.result(), [(10,)])
        self.finish(b)
        self.final([(1, 10), (2, 24)])

    def test_table_cycle_preserves_tuple_order(self):
        self.observer.execute("CREATE TABLE other_table (v int)")
        a, b, c, d, e = self.a, self.b, self.c, self.session(), self.session()
        for conn in (a, b, c, d, e):
            conn.execute("BEGIN")
        self.assertEqual(result(a, UPDATE), [(10, 11)])
        c.execute("UPDATE accounts SET v=22 WHERE id=2")
        second = self.waiting(b, UPDATE, a)
        third = self.waiting(c, UPDATE, b)
        read = "LOCK other_table IN ACCESS SHARE MODE"
        d.execute(read)
        writer = self.waiting(e, "LOCK other_table IN ACCESS EXCLUSIVE MODE", d)
        reader = self.waiting(a, read, e)
        fourth = self.waiting(d, "UPDATE accounts SET v=24 WHERE id=2", c)
        self.assertEqual(reader.result(timeout=5), "LOCK TABLE")
        self.edge(c, b, third)
        self.finish(a)
        self.assertEqual(second.result(timeout=5), [(11, 12)])
        self.edge(c, b, third)
        self.finish(b)
        self.assertEqual(third.result(), [(12, 13)])
        self.finish(c)
        self.assertEqual(fourth.result(), "UPDATE 1")
        self.finish(d)
        self.assertEqual(writer.result(), "LOCK TABLE")
        self.finish(e)
        self.final([(1, 13), (2, 24)])

    def test_long_tuple_queue(self):
        self.observer.execute("CREATE TABLE other_table (v int)")
        a, b, c = self.a, self.b, self.c
        d, e, f = (self.session() for _ in range(3))
        for conn in (a, b, c, d, e, f):
            conn.execute("BEGIN")
        lock = "SELECT v FROM accounts WHERE id=1 FOR UPDATE"
        other = "SELECT v FROM accounts WHERE id=2 FOR UPDATE"
        a.execute(lock)
        c.execute(other)
        second = self.waiting(b, lock, a)
        middle = self.waiting(f, lock, b)
        last = self.waiting(c, lock, f)
        read = "LOCK other_table IN ACCESS SHARE MODE"
        d.execute(read)
        writer = self.waiting(e, "LOCK other_table IN ACCESS EXCLUSIVE MODE", d)
        reader = self.waiting(a, read, e)
        fourth = self.waiting(d, other, c)
        self.assertEqual(reader.result(timeout=5), "LOCK TABLE")
        self.finish(a)
        self.assertEqual(second.result(timeout=5), [(10,)])
        self.finish(b)
        self.assertEqual(middle.result(timeout=5), [(10,)])
        self.edge(c, f, last)
        self.finish(f)
        self.assertEqual(last.result(timeout=5), [(10,)])
        self.finish(c)
        self.assertEqual(fourth.result(timeout=5), [(20,)])
        self.finish(d)
        self.assertEqual(writer.result(timeout=5), "LOCK TABLE")
        self.finish(e)
        self.final(INITIAL)

    def test_tuple_lock_cycle(self):
        a, b, c = self.a, self.b, self.c
        self.released_writer()
        c.execute("BEGIN")
        c.execute("UPDATE accounts SET v=22 WHERE id=2")
        second = self.waiting(b, UPDATE, a)
        third = self.waiting(c, UPDATE, b)
        a.execute("ROLLBACK TO outer_scope")
        self.edge(b, a, second)
        self.edge(c, b, third)
        first = self.waiting(a, "UPDATE accounts SET v=21 WHERE id=2", c)
        pending = {first: a, second: b, third: c}
        victims = []
        for future in as_completed(pending, timeout=12):
            conn = pending[future]
            if future.result() == "40P01":
                victims.append(conn)
                self.failed(conn)
            else:
                if conn is a:
                    self.assertEqual(future.result(), "UPDATE 1")
                else:
                    old = 11 if conn is c and second.result() == [(10, 11)] else 10
                    self.assertEqual(future.result(), [(old, old + 1)])
                self.finish(conn)
        self.assertEqual(len(victims), 1)
        self.final([(1, 12), (2, 22)] if victims[0] is a else [(1, 11), (2, 21)])

    def test_replacement_cycle(self):
        a, b, c = self.a, self.b, self.c
        self.released_writer()
        b.execute("UPDATE accounts SET v=21 WHERE id=2")
        second = self.waiting(b, "UPDATE accounts SET v=v+2 WHERE id=1 RETURNING old.v,new.v", a)
        a.execute("ROLLBACK TO outer_scope")
        c.execute("BEGIN")
        self.assertEqual(result(c, "SELECT v FROM accounts WHERE id=1 FOR UPDATE NOWAIT"), [(10,)])
        third = self.waiting(c, "UPDATE accounts SET v=25 WHERE id=2 RETURNING old.v,new.v", b)
        self.finish(a)
        self.edge(b, c, second)
        # Both replies can arrive in either order after the victim aborts.
        outcomes = [future.result(timeout=8) for future in (second, third)]
        self.assertEqual(outcomes.count("40P01"), 1)
        if outcomes[0] == "40P01":
            self.failed(b)
            self.assertEqual(third.result(), [(20, 25)])
            self.finish(c)
            self.final([(1, 10), (2, 25)])
        else:
            self.failed(c)
            self.assertEqual(second.result(), [(10, 12)])
            self.finish(b)
            self.final([(1, 12), (2, 21)])

    def test_rolled_back_lock_read(self):
        for conn, key in ((self.a, 1), (self.b, 2)):
            conn.execute("BEGIN ISOLATION LEVEL SERIALIZABLE")
            conn.execute("SAVEPOINT s")
            self.assertEqual(result(conn, f"SELECT v FROM accounts WHERE id={key} FOR UPDATE"), [(key * 10,)])
            conn.execute("ROLLBACK TO s")
        self.assertEqual(result(self.a, "UPDATE accounts SET v=21 WHERE id=2"), "UPDATE 1")
        self.assertEqual(result(self.b, "UPDATE accounts SET v=11 WHERE id=1"), "UPDATE 1")
        self.finish(self.a)
        self.finish(self.b, expected="40001")
        self.final([(1, 10), (2, 21)])

    def test_replaced_candidate(self):
        self.a.execute("BEGIN")
        self.assertEqual(result(self.a, "DELETE FROM accounts WHERE id=1"), "DELETE 1")
        writer = self.waiting(self.b, UPDATE, self.a)
        self.assertEqual(result(self.a, "INSERT INTO accounts VALUES (1,10)"), "INSERT 0 1")
        self.finish(self.a)
        self.assertEqual(writer.result(), [])
        self.final(INITIAL)

    def increments(self, middle, before, *, released=False, rewind=False):
        a, b, c = self.a, self.b, self.c
        a.execute("BEGIN")
        b.execute("BEGIN")
        if rewind:
            a.execute("SAVEPOINT outer_scope")
        if released:
            a.execute("SAVEPOINT s")
        self.assertEqual(result(a, UPDATE), [(10, 11)])
        if released:
            a.execute("RELEASE s")
        second = self.waiting(b, "UPDATE accounts SET v=v+2 WHERE id=1 RETURNING old.v,new.v", a)
        third = self.waiting(c, "UPDATE accounts SET v=v+4 WHERE id=1 RETURNING old.v,new.v", b)
        if rewind:
            a.execute("ROLLBACK TO outer_scope")
            self.edge(b, a, second)
            self.edge(c, b, third)
            self.assertEqual(result(self.observer, "SELECT v FROM accounts WHERE id=1 FOR UPDATE NOWAIT"), [(10,)])
        self.finish(a)
        self.assertEqual(second.result(), [(10, 12)] if rewind else [(11, 13)])
        self.edge(c, b, third)
        self.finish(b, middle)
        self.assertEqual(third.result(), [(before, before + 4)])
        self.final([(1, before + 4), (2, 20)])

    def test_committed_middle(self):
        self.increments("COMMIT", 13)

    def test_aborted_middle(self):
        self.increments("ROLLBACK", 11)

    def test_locking_predicate(self):
        self.a.execute("BEGIN")
        self.assertEqual(result(self.a, UPDATE), [(10, 11)])
        reader = self.waiting(self.b, "SELECT id FROM accounts WHERE v=10 FOR UPDATE", self.a)
        self.finish(self.a)
        self.assertEqual(reader.result(), [])
        self.final([(1, 11), (2, 20)])

    def test_conditional_upsert(self):
        a, b, c = self.a, self.b, self.c
        a.execute("BEGIN")
        self.assertEqual(result(a, UPDATE), [(10, 11)])
        b.execute("BEGIN")
        upsert = self.waiting(b, "INSERT INTO accounts VALUES (1,90) ON CONFLICT (id) "
                             "DO UPDATE SET v=excluded.v WHERE accounts.v=10 RETURNING v", a)
        self.finish(a)
        self.assertEqual(upsert.result(), [])
        self.assertEqual(result(c, "SELECT v FROM accounts WHERE id=1 FOR UPDATE NOWAIT"), "55P03")
        writer = self.waiting(c, UPDATE, b)
        self.finish(b)
        self.assertEqual(writer.result(), [(11, 12)])
        self.final([(1, 12), (2, 20)])

    def fixed_snapshot(self, resolution):
        a, b = self.a, self.b
        b.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        self.assertEqual(result(b, READ), INITIAL)
        a.execute("BEGIN")
        self.assertEqual(result(a, UPDATE), [(10, 11)])
        writer = self.waiting(b, "UPDATE accounts SET v=v+2 WHERE id=1 RETURNING old.v,new.v", a)
        self.finish(a, resolution)
        if resolution == "COMMIT":
            self.assertEqual(writer.result(), "40001")
            self.failed(b)
            self.final([(1, 11), (2, 20)])
        else:
            self.assertEqual(writer.result(), [(10, 12)])
            self.finish(b)
            self.final([(1, 12), (2, 20)])

    def test_fixed_snapshot_commit(self):
        self.fixed_snapshot("COMMIT")

    def test_fixed_snapshot_abort(self):
        self.fixed_snapshot("ROLLBACK")

    def immediate_reference(self, resolution):
        a, b = self.a, self.b
        a.execute("CREATE TABLE child (pid int REFERENCES accounts)")
        a.execute("BEGIN")
        self.assertEqual(result(a, "INSERT INTO child VALUES (1)"), "INSERT 0 1")
        self.assertEqual(result(self.c, UPDATE), [(10, 11)])
        b.execute("BEGIN")
        delete = self.waiting(b, "DELETE FROM accounts WHERE id=1 RETURNING id", a)
        self.finish(a, resolution)
        if resolution == "COMMIT":
            self.assertEqual(delete.result(), "23503")
            self.failed(b)
            self.final([(1, 11), (2, 20)])
            self.assertEqual(result(self.observer, "SELECT pid FROM child"), [(1,)])
        else:
            self.assertEqual(delete.result(), [(1,)])
            self.finish(b)
            self.final([(2, 20)])
            self.assertEqual(result(self.observer, "SELECT pid FROM child"), [])

    def test_child_commit(self):
        self.immediate_reference("COMMIT")

    def test_child_abort(self):
        self.immediate_reference("ROLLBACK")

    def deferred_reference(self, resolution):
        a, b = self.a, self.b
        a.execute("CREATE TABLE child (pid int REFERENCES accounts DEFERRABLE INITIALLY DEFERRED)")
        a.execute("BEGIN")
        self.assertEqual(result(a, "DELETE FROM accounts WHERE id=1"), "DELETE 1")
        b.execute("BEGIN")
        self.assertEqual(result(b, "UPDATE accounts SET v=99 WHERE id=2"), "UPDATE 1")
        self.assertEqual(result(b, "INSERT INTO child VALUES (1)"), "INSERT 0 1")
        commit = self.waiting(b, "COMMIT", a)
        self.assertEqual(result(self.observer, READ), INITIAL)
        self.assertEqual(result(self.observer, "SELECT pid FROM child"), [])
        self.finish(a, resolution)
        if resolution == "COMMIT":
            self.assertEqual(commit.result(), "23503")
            self.final([(2, 20)])
            self.assertEqual(result(self.observer, "SELECT pid FROM child"), [])
        else:
            self.assertEqual(commit.result(), "COMMIT")
            self.final([(1, 10), (2, 99)])
            self.assertEqual(result(self.observer, "SELECT pid FROM child"), [(1,)])

    def test_deferred_parent_commit(self):
        self.deferred_reference("COMMIT")

    def test_deferred_parent_abort(self):
        self.deferred_reference("ROLLBACK")

    def empty_range(self, level):
        begin = "BEGIN ISOLATION LEVEL " + level
        read = "SELECT id FROM accounts WHERE id BETWEEN 3 AND 9 ORDER BY id"
        sessions = [self.a, self.b]
        for conn in sessions:
            conn.execute(begin)
            self.assertEqual(result(conn, read), [])
        for key, conn in enumerate(sessions, 3):
            self.assertEqual(result(conn, f"INSERT INTO accounts VALUES ({key},1)"), "INSERT 0 1")
        outcomes = [result(conn, "COMMIT") for conn in sessions]
        if level == "REPEATABLE READ":
            self.assertEqual(outcomes, ["COMMIT", "COMMIT"])
            self.final(INITIAL + [(3, 1), (4, 1)])
        else:
            self.assertCountEqual(outcomes, ["COMMIT", "40001"])
            winner = 3 + outcomes.index("COMMIT")
            retry = sessions[outcomes.index("40001")]
            self.assertEqual(retry.info.transaction_status, Tx.IDLE)
            retry.execute(begin)
            self.assertEqual(result(retry, read), [(winner,)])
            self.finish(retry)
            self.final(INITIAL + [(winner, 1)])

    def test_range_repeatable_read(self):
        self.empty_range("REPEATABLE READ")

    def test_range_serializable(self):
        self.empty_range("SERIALIZABLE")

    def test_safe_snapshot(self):
        a, b = self.a, self.b
        a.execute("BEGIN ISOLATION LEVEL SERIALIZABLE")
        self.assertEqual(result(a, UPDATE), [(10, 11)])
        b.execute("BEGIN ISOLATION LEVEL SERIALIZABLE READ ONLY DEFERRABLE")
        reader = self.waiting(b, READ, a, snapshot=True)
        self.finish(a)
        self.assertEqual(reader.result(), INITIAL)
        self.assertEqual(result(b, READ), INITIAL)
        self.finish(b)
        self.final([(1, 11), (2, 20)])

    def test_cancel_releases_earlier_writes(self):
        a, b, c = self.a, self.b, self.c
        a.execute("BEGIN")
        self.assertEqual(result(a, UPDATE), [(10, 11)])
        b.execute("BEGIN")
        self.assertEqual(result(b, "UPDATE accounts SET v=99 WHERE id=2"), "UPDATE 1")
        middle = self.waiting(b, UPDATE, a)
        last = self.waiting(c, "UPDATE accounts SET v=v+2 WHERE id=2 RETURNING old.v,new.v", b)
        b.cancel_safe(timeout=3)
        self.assertEqual(middle.result(), "57014")
        self.assertEqual(last.result(), [(20, 22)])
        self.failed(b)
        self.finish(a)
        self.final([(1, 11), (2, 22)])

    def test_three_way_deadlock(self):
        sessions = [self.a, self.b, self.c]
        self.observer.execute("INSERT INTO accounts VALUES (3,30)")
        for key, conn in enumerate(sessions, 1):
            conn.execute("BEGIN")
            self.assertEqual(result(conn, f"UPDATE accounts SET v=v+1 WHERE id={key}"), "UPDATE 1")
        pending = {
            self.waiting(self.a, "UPDATE accounts SET v=v+2 WHERE id=2", self.b): 0,
            self.waiting(self.b, "UPDATE accounts SET v=v+2 WHERE id=3", self.c): 1,
            self.waiting(self.c, "UPDATE accounts SET v=v+2 WHERE id=1", self.a): 2,
        }
        # Each survivor must end its transaction to let the next waiter finish.
        values = [10, 20, 30]
        victims = []
        for future in as_completed(pending, timeout=12):
            i = pending[future]
            if future.result() == "40P01":
                victims.append(i)
                self.failed(sessions[i])
            else:
                self.assertEqual(future.result(), "UPDATE 1")
                self.finish(sessions[i])
                values[i] += 1
                values[(i + 1) % 3] += 2
        self.assertEqual(len(victims), 1)
        self.final(list(enumerate(values, 1)))


if __name__ == "__main__":
    unittest.main()
