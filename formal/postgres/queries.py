"""Replay each JSON line as one simple Query message on a fresh connection."""
import json
import os
from pathlib import Path

from psycopg import pq


def response(result):
    if result.status == pq.ExecStatus.FATAL_ERROR:
        return {"error": result.error_field(pq.DiagnosticField.SQLSTATE).decode()}
    if result.status not in (pq.ExecStatus.COMMAND_OK, pq.ExecStatus.TUPLES_OK):
        raise RuntimeError(result.error_message)
    out = {"tag": result.command_status.decode()}
    if result.nfields:
        out["fields"] = [
            [result.fname(i).decode(), result.ftype(i), result.fmod(i)]
            for i in range(result.nfields)
        ]
        out["rows"] = [
            [None if (v := result.get_value(row, col)) is None else v.decode()
             for col in range(result.nfields)]
            for row in range(result.ntuples)
        ]
    return out


def observe(conn, sql):
    conn.send_query(sql.encode())
    results = []
    while (result := conn.get_result()) is not None:
        results.append(response(result))
    return {"sql": sql, "results": results, "state": pq.TransactionStatus(conn.transaction_status).name}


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
            actual = observe(conn, expected["sql"])
            if actual != expected:
                raise AssertionError(f"{path}:{line}\nexpected {expected}\nobserved {actual}")
        print(f"Matched {len(cases)} simple Query messages including metadata and transaction state.")
    finally:
        conn.finish()


if __name__ == "__main__":
    replay(Path(__file__).with_name("queries.jsonl"))
