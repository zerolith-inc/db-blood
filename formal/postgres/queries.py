"""Replay each JSON line as one simple Query message on a fresh connection."""
import json
import os
from pathlib import Path

from psycopg import pq


def response(result):
    if result.status == pq.ExecStatus.EMPTY_QUERY:
        return {"empty": True}
    if result.status == pq.ExecStatus.FATAL_ERROR:
        fields = pq.DiagnosticField
        error = {"error": result.error_field(fields.SQLSTATE).decode()}
        for field in (fields.STATEMENT_POSITION, fields.SCHEMA_NAME, fields.TABLE_NAME,
                      fields.COLUMN_NAME, fields.DATATYPE_NAME, fields.CONSTRAINT_NAME):
            value = result.error_field(field)
            if value is not None:
                error[field.name.lower()] = value.decode()
        return error
    if result.status not in (pq.ExecStatus.COMMAND_OK, pq.ExecStatus.TUPLES_OK):
        raise RuntimeError(result.error_message)
    out = {"tag": result.command_status.decode()}
    if result.status == pq.ExecStatus.TUPLES_OK:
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


def observe(conn, sql, *, origins=False):
    conn.send_query(sql.encode())
    results = []
    while (result := conn.get_result()) is not None:
        item = response(result)
        if origins and "fields" in item:
            item["origins"] = [[result.ftable(i), result.ftablecol(i)] for i in range(result.nfields)]
        results.append(item)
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
