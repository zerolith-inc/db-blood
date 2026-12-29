"""Check partial uniqueness, expression keys and INCLUDE across restart."""
from pathlib import Path
import runpy
import sys

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
response = runpy.run_path(str(Path(__file__).with_name("queries.py")))["response"]
reference = {}


def run(conn, commands):
    for sql, error in commands:
        result = response(conn.pgconn.exec_(sql.encode()))
        assert result.get("error") == error, (sql, result)
        probe["check"](sql, reference.setdefault((sql,error), result), result)


def exercise(conn):
    run(conn, [
        ("CREATE TABLE members(id int PRIMARY KEY, label text, active boolean)", None),
        ("INSERT INTO members VALUES(1,'A',true),(2,'a',false)", None),
        ("CREATE UNIQUE INDEX live_label ON members(lower(label)) INCLUDE(id) WHERE active", None),
        ("UPDATE members SET active=true WHERE id=2", "23505"),
        ("UPDATE members SET active=false WHERE id=1", None),
        ("UPDATE members SET active=true WHERE id=2", None),
    ])


def restart(conn):
    run(conn, [
        ("SELECT * FROM members ORDER BY id", None),
        ("SELECT relname,relpages,reltuples FROM pg_class "
         "WHERE relname IN ('members','live_label','members_pkey') ORDER BY relname", None),
        ("INSERT INTO members VALUES (3,'A',true)", "23505"),
        ("SELECT pg_get_indexdef('live_label'::regclass)", None),
    ])


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, restart)
