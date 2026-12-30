"""Replay each JSON line as one simple Query message on a fresh connection."""
import json
import os
from pathlib import Path

from psycopg import pq

from harness.sql import observe


def replay(path):
    conn = pq.PGconn.connect(b"host=" + os.environb[b"ZDB_REFERENCE_SOCKET"])
    try:
        if conn.status != pq.ConnStatus.OK:
            raise RuntimeError(conn.error_message)
        cases = path.read_text().splitlines()
        if not cases:
            raise ValueError("Empty reference corpus")
        for line, case in enumerate(cases, 1):
            expected = json.loads(case)
            if path.name == "parser.jsonl":
                # A syntax error prevents even the leading SELECT from
                # running. SQLSTATE alone does not identify that phase.
                rejected = expected.pop("parse_error")
                probe = observe(conn, "SELECT 42; " + expected["sql"])
                first = probe["results"][0]
                if rejected:
                    if len(probe["results"]) != 1 or first.get("error") != expected["results"][-1]["error"]:
                        raise AssertionError((expected, probe))
                elif first.get("rows") != [["42"]]:
                    raise AssertionError((expected, probe))
            actual = observe(conn, expected["sql"])
            if actual != expected:
                raise AssertionError(f"{path}:{line}\nexpected {expected}\nobserved {actual}")
        print(f"{path.name}: matched {len(cases)} simple Query messages including metadata and transaction state.")
    finally:
        conn.finish()


if __name__ == "__main__":
    for name in ("queries.jsonl", "sessions.jsonl", "boundaries.jsonl", "migrations.jsonl", "catalog.jsonl", "parser.jsonl"):
        replay(Path(__file__).with_name(name))
