"""Check partial uniqueness, expression keys and INCLUDE across restart."""
import sys

from harness.probe import run, statements

exercise = statements([
    ("CREATE TABLE members(id int PRIMARY KEY, label text, active boolean)", None),
    ("INSERT INTO members VALUES(1,'A',true),(2,'a',false)", None),
    ("CREATE UNIQUE INDEX live_label ON members(lower(label)) INCLUDE(id) WHERE active", None),
    ("UPDATE members SET active=true WHERE id=2", "23505"),
    ("UPDATE members SET active=false WHERE id=1", None),
    ("UPDATE members SET active=true WHERE id=2", None),
])

restart = statements([
    ("SELECT * FROM members ORDER BY id", None),
    ("SELECT relname,relpages,reltuples FROM pg_class "
     "WHERE relname IN ('members','live_label','members_pkey') ORDER BY relname", None),
    ("INSERT INTO members VALUES (3,'A',true)", "23505"),
    ("SELECT pg_get_indexdef('live_label'::regclass)", None),
])


if __name__ == "__main__":
    run(sys.argv[1], exercise, restart)
