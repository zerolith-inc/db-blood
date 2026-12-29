"""Compare named and unnamed domain checks, short circuiting and transactional DDL."""
import sys

from harness.probe import run, statements

exercise = statements([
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

restart = statements([
    ("SELECT pg_typeof(3::accounting.units)::text, pg_typeof(coalesce(2::accounting.units,4))::text", None),
    ("SELECT (-3)::accounting.units", "23514"),
    ("DROP DOMAIN accounting.units", None),
    ("CREATE DOMAIN magnitude AS bigint CHECK (VALUE <> 0)", None),
    ("SELECT 0::magnitude", "23514"),
    ("DROP DOMAIN magnitude", None),
])


if __name__ == "__main__":
    run(sys.argv[1], exercise, restart)
