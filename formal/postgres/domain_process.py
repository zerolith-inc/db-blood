"""Compare named and unnamed domain checks, short circuiting and transactional DDL."""
from pathlib import Path
import runpy
import sys

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
response = runpy.run_path(str(Path(__file__).with_name("queries.py")))["response"]
reference = {}


def compare(conn, commands):
    for sql, error in commands:
        result = response(conn.pgconn.exec_(sql.encode()))
        assert result.get("error") == error, (sql, result)
        probe["check"](sql, reference.setdefault(sql, result), result)


def exercise(conn):
    compare(conn, [
        ("CREATE SCHEMA accounting", None),
        ("CREATE DOMAIN accounting.units AS integer DEFAULT 3 CONSTRAINT nonnegative CHECK (VALUE >= 0)", None),
        ("SELECT typname,typtype,typbasetype,typdefault FROM pg_type WHERE typname='units'", None),
        ("SELECT conname,contype,pg_get_constraintdef(oid,true) FROM pg_constraint "
         "WHERE conname='nonnegative'", None),
        ("SELECT (-1)::accounting.units", "23514"),
        ("SELECT NULL::accounting.units, 2::accounting.units", None),
        ("SELECT coalesce(0::accounting.units, (-5)::accounting.units)", None),
        ("BEGIN", None),
        ("DROP DOMAIN accounting.units", None),
        ("ROLLBACK", None),
        ("SELECT (-2)::accounting.units", "23514"),
    ])


def restart(conn):
    compare(conn, [
        ("SELECT pg_typeof(3::accounting.units)::text, pg_typeof(coalesce(2::accounting.units,4))::text", None),
        ("SELECT (-3)::accounting.units", "23514"),
        ("DROP DOMAIN accounting.units", None),
        ("CREATE DOMAIN magnitude AS bigint CHECK (VALUE <> 0)", None),
        ("SELECT 0::magnitude", "23514"),
        ("DROP DOMAIN magnitude", None),
    ])


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, restart)
