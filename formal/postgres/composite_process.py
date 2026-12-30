"""Compare ordered composite keys and cascades across a server restart."""
import sys

from harness.probe import run, statements

exercise = statements([
    ("CREATE TABLE pair(a int,b int, PRIMARY KEY(b,a))", None),
    ("CREATE TABLE edge(x int,y int, UNIQUE(y,x), FOREIGN KEY(x,y) REFERENCES pair MATCH FULL ON UPDATE CASCADE)", None),
    ("INSERT INTO pair VALUES (7,2),(7,3),(8,2)", None),
    ("INSERT INTO edge VALUES (2,7),(3,7),(2,8)", None),
    ("INSERT INTO pair VALUES (7,3)", "23505"),
    ("UPDATE pair SET a=9,b=10 WHERE b=3", None),
    ("CREATE TABLE slots(n integer UNIQUE DEFERRABLE INITIALLY DEFERRED)", None),
    ("INSERT INTO slots VALUES (1),(2)", None),
    ("BEGIN", None),
    ("INSERT INTO slots VALUES (2)", None),
    ("SET CONSTRAINTS ALL IMMEDIATE", "23505"),
    ("ROLLBACK", None),
    ("UPDATE slots SET n=3-n", None),
])

restart = statements([
    ("SELECT * FROM edge ORDER BY x,y", None),
    ("SELECT conname,conkey,confkey,confmatchtype,pg_get_constraintdef(oid) FROM pg_constraint "
     "WHERE conrelid='edge'::regclass ORDER BY conname", None),
    ("SELECT indkey,indnatts,indnkeyatts,pg_get_indexdef(indexrelid) FROM pg_index WHERE indrelid='pair'::regclass", None),
    ("INSERT INTO pair VALUES (7,2)", "23505"),
])


if __name__ == "__main__":
    run(sys.argv[1], exercise, restart)
