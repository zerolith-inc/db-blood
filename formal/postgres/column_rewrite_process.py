"""Check rewrites, incoming references, view dependencies and durable attribute slots."""
import sys

from harness.probe import run, statements

exercise = statements([
    ("CREATE TABLE stock(id int PRIMARY KEY, retired int, cost numeric(6,2), total numeric(8,2) GENERATED ALWAYS AS (cost*2) STORED)", None),
    ("CREATE TABLE detail(id int REFERENCES stock ON UPDATE CASCADE)", None),
    ("INSERT INTO stock VALUES(1,5,7.355)", None),
    ("INSERT INTO detail VALUES(1)", None),
    ("CREATE VIEW prices AS SELECT id,cost FROM stock", None),
    ("ALTER TABLE stock ALTER id TYPE bigint", "0A000"),
    ("DROP VIEW prices", None),
    ("ALTER TABLE stock ALTER id TYPE bigint", None),
    ("ALTER TABLE stock DROP COLUMN retired", None),
    ("ALTER TABLE stock ADD COLUMN category int DEFAULT 8", None),
    ("UPDATE stock SET id=2", None),
])

restart = statements([
    ("SELECT * FROM stock", None),
    ("SELECT * FROM detail", None),
    ("INSERT INTO detail VALUES(2)", None),
    ("INSERT INTO detail VALUES(1)", "23503"),
    ("SELECT attnum,attisdropped FROM pg_attribute WHERE attrelid='stock'::regclass AND attnum>0 ORDER BY attnum", None),
])


if __name__ == "__main__":
    run(sys.argv[1], exercise, restart)
