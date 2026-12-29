"""Verify ordinal preservation and validation against PostgreSQL 18.7."""
from pathlib import Path
import runpy
import sys

probe = runpy.run_path(str(Path(__file__).parents[1] / "bytea_process.py"))
check, command, values = probe["check"], probe["command"], probe["values"]


def readback(conn):
    result = command(conn, "SELECT * FROM docs ORDER BY id", "SELECT 2")
    check("stored rows", [[b"1", b"a"], [b"2", None]], values(result, [(b"id", 23, 4, 0), (b"title", 25, -1, 0)]))
    check("ordinal", 2, result.ftablecol(1))


def exercise(conn):
    conn.execute("CREATE TABLE docs(id int PRIMARY KEY,v text)")
    conn.execute("CREATE INDEX by_value ON docs(v)")
    conn.execute("INSERT INTO docs VALUES(1,NULL)")
    alter = "ALTER TABLE docs "
    command(conn, alter + "ALTER COLUMN id DROP NOT NULL", "42P16")
    command(conn, alter + "ALTER COLUMN v SET NOT NULL", "23502")
    command(conn, alter + "RENAME COLUMN v TO id", "42701")
    command(conn, "UPDATE docs SET v='a'", "UPDATE 1")
    command(conn, "BEGIN", "BEGIN", state="INTRANS")
    command(conn, alter + "RENAME COLUMN v TO tentative", "ALTER TABLE", state="INTRANS")
    command(conn, "ROLLBACK", "ROLLBACK")
    command(conn, alter + "RENAME COLUMN v TO title", "ALTER TABLE")
    for _ in range(2):
        command(conn, alter + "ALTER COLUMN title SET NOT NULL", "ALTER TABLE")
    command(conn, "INSERT INTO docs VALUES(2,NULL)", "23502")
    command(conn, "SELECT * FROM docs WHERE title='a'", "SELECT 1")
    command(conn, alter + "ALTER COLUMN title DROP NOT NULL", "ALTER TABLE")
    command(conn, "INSERT INTO docs VALUES(2,NULL)", "INSERT 0 1")
    readback(conn)


if __name__ == "__main__":
    probe["run"](sys.argv[1], exercise, readback)
