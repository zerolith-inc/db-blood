"""Reference client traffic for streamed rows, session cleanup and composite keys."""
from itertools import product
import os
from struct import pack
import unittest

import psycopg


CSV = '1,\n2,""\n3,"O\'Brien, ""日本""\n行"\n'.encode()
ROWS = [(1, None), (2, ""), (3, 'O\'Brien, "日本"\n行')]
BINARY = (b"PGCOPY\n\xff\r\n\x00" + pack("!II", 0, 0)
          + b"".join(pack("!hiii", 2, 4, key, -1 if v is None else len(v)) + (v or b"")
                     for key, v in [(1, None), (2, b""), (3, b"\x00\xff")])
          + pack("!h", -1))


def component(value, desc, first):
    if value is None:
        return bytes([0 if first else 2])
    if isinstance(value, int):
        body = pack("!H", value + 32768)
    else:
        body = b"".join(bytes([1, b]) for b in value) + b"\0"
    return b"\1" + (bytes(255 - b for b in body) if desc else body)


class Reference(unittest.TestCase):
    def connection(self):
        conn = psycopg.connect(host=os.environ["ZDB_REFERENCE_SOCKET"], autocommit=True,
                               prepare_threshold=None)
        self.addCleanup(conn.close)
        return conn

    def setUp(self):
        self.db = self.connection()

    def send(self, data, fmt="csv"):
        with self.db.cursor().copy(f"COPY incoming FROM STDIN (FORMAT {fmt})") as stream:
            for b in data:
                stream.write(bytes([b]))

    def export(self, fmt):
        with self.db.cursor().copy(
                f"COPY (SELECT * FROM incoming ORDER BY k) TO STDOUT (FORMAT {fmt})") as stream:
            return b"".join(stream)

    def test_csv(self):
        self.db.execute("CREATE TEMP TABLE incoming(k int PRIMARY KEY,v text)")
        self.send(CSV)
        self.assertEqual(self.db.execute("SELECT * FROM incoming ORDER BY k").fetchall(), ROWS)
        self.assertEqual(self.export("csv"), CSV)

    def test_binary(self):
        self.db.execute("CREATE TEMP TABLE incoming(k int PRIMARY KEY,v bytea)")
        self.send(BINARY, "binary")
        self.assertEqual(self.db.execute("SELECT * FROM incoming ORDER BY k").fetchall(),
                         [(1, None), (2, b""), (3, b"\x00\xff")])
        self.assertEqual(self.export("binary"), BINARY)
        self.db.execute("TRUNCATE incoming")
        for bad in (b"!" + BINARY[1:], BINARY[:-4], BINARY[:19] + b"\0\3" + BINARY[21:],
                    BINARY + b"x", BINARY[:-1] + b"\0"):
            with self.assertRaises(psycopg.errors.BadCopyFileFormat):
                self.send(bad, "binary")
            self.assertEqual(self.db.execute("SELECT * FROM incoming").fetchall(), [])

    def test_binary_copydone(self):
        # Client sends CopyDone. A disconnected client has not done that.
        self.db.execute("CREATE TEMP TABLE incoming(k int PRIMARY KEY,v bytea)")
        rows = [(1, None), (2, b""), (3, b"\x00\xff")]
        for end, count in ((19, 0), (20, 0), (47, 2), (48, 2), (63, 3), (64, 3)):
            self.db.execute("TRUNCATE incoming")
            self.send(BINARY[:end], "binary")
            self.assertEqual(self.db.execute("SELECT * FROM incoming ORDER BY k").fetchall(),
                             rows[:count])

    def test_savepoint(self):
        self.db.execute("CREATE TEMP TABLE incoming(k int PRIMARY KEY,v text)")
        self.db.execute("BEGIN")
        self.db.execute("INSERT INTO incoming VALUES (9,'keep')")
        self.db.execute("SAVEPOINT s")
        for data, code in [(b"1,ok\n9,duplicate\n", "23505"),
                           (b"1,ok\nnot_an_int,bad\n", "22P02"),
                           (b'1,ok\n2,"unterminated', "22P04")]:
            with self.assertRaises(psycopg.Error) as caught:
                self.send(data)
            self.assertEqual(caught.exception.sqlstate, code)
            with self.assertRaises(psycopg.errors.InFailedSqlTransaction):
                self.db.execute("SELECT 1")
            self.db.execute("ROLLBACK TO s")
            self.assertEqual(self.db.execute("SELECT * FROM incoming").fetchall(), [(9, "keep")])
        self.assertEqual(self.db.execute("COMMIT").statusmessage, "COMMIT")

    def test_abandoned(self):
        self.db.execute("CREATE TEMP TABLE incoming(k int PRIMARY KEY,v text)")
        with self.assertRaisesRegex(RuntimeError, "cancel fixture"):
            with self.db.cursor().copy("COPY incoming FROM STDIN (FORMAT csv)") as stream:
                stream.write(b"1,ok\n")
                raise RuntimeError("cancel fixture")
        self.assertEqual(self.db.execute("SELECT * FROM incoming").fetchall(), [])

    def test_pool(self):
        other = self.connection()
        sql = self.db.execute
        before = sql("SHOW search_path").fetchone()
        sql("CREATE TEMP TABLE private_pool(k int)")
        sql("PREPARE pooled AS SELECT 1")
        sql("SET search_path=pg_catalog")
        sql("BEGIN")
        sql("SAVEPOINT s")
        sql("SELECT pg_advisory_xact_lock(17),pg_advisory_lock(19)")
        sql("SELECT pg_advisory_lock(19)")

        def probe():
            return other.execute("SELECT pg_try_advisory_xact_lock(17),"
                                 "pg_try_advisory_xact_lock(19)").fetchone()

        self.assertEqual(probe(), (False, False))
        sql("ROLLBACK TO s")
        self.assertEqual(probe(), (True, False))
        with self.assertRaises(psycopg.errors.ActiveSqlTransaction):
            sql("DISCARD ALL")
        sql("ROLLBACK")
        self.assertEqual(sql("SELECT pg_advisory_unlock(19)").fetchone(), (True,))
        self.assertEqual(probe(), (True, False))
        sql("DISCARD ALL")
        self.assertEqual(probe(), (True, True))
        self.assertEqual(sql("SHOW search_path").fetchone(), before)
        self.assertEqual(sql("SELECT to_regclass('pg_temp.private_pool')").fetchone(), (None,))
        with self.assertRaises(psycopg.errors.InvalidSqlStatementName):
            sql("EXECUTE pooled")

    def test_keys(self):
        self.db.execute("CREATE TEMP TABLE keys(id int PRIMARY KEY,n int2,b bytea)")
        entries = list(product((None, -32768, -1, 0, 32767),
                               (None, b"", b"\0", b"\0\0", b"\0\xff", b"\xff")))
        entries += [(0, b"\0"), (None, None)]
        with self.db.cursor() as cur:
            cur.executemany("INSERT INTO keys VALUES (%s,%s,%s)",
                            ((i, n, b) for i, (n, b) in enumerate(entries)))
        for d1, f1, d2, f2 in product((False, True), repeat=4):
            order = ", ".join(f"{column} {'DESC' if d else 'ASC'} NULLS {'FIRST' if f else 'LAST'}"
                              for column, d, f in (("n", d1, f1), ("b", d2, f2)))
            keys = [component(n, d1, f1) + component(b, d2, f2) + pack("!I", i)
                    for i, (n, b) in enumerate(entries)]
            self.assertEqual(len(set(keys)), len(entries))
            expected = sorted(range(len(entries)), key=keys.__getitem__)
            for clause in ("", "WHERE n=0"):
                rows = self.db.execute(f"SELECT id FROM keys {clause} ORDER BY {order},id").fetchall()
                self.assertEqual(rows, [(i,) for i in expected if not clause or entries[i][0] == 0])
        for distinct, count in (("", 4), ("NULLS NOT DISTINCT", 3)):
            self.db.execute(f"CREATE TEMP TABLE u(n int2,b bytea,UNIQUE {distinct}(n,b))")
            self.db.execute("INSERT INTO u VALUES (0,NULL),(0,NULL),(1,NULL),(0,''),(0,'')"
                            " ON CONFLICT DO NOTHING")
            self.assertEqual(self.db.execute("SELECT count(*) FROM u").fetchone(), (count,))
            self.db.execute("DROP TABLE u")


if __name__ == "__main__":
    unittest.main()
