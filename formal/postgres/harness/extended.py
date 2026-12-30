"""libpq extended query execution and cycle-table readback."""
from psycopg import pq

from .sql import response

SELECT = "SELECT * FROM cycles ORDER BY k"
FIELDS = [["k", 20, -1], ["v", 25, -1]]


def check(stage, actual, expected):
    if actual != expected:
        raise AssertionError((stage, expected, actual))


def execute(conn, sql, expected, state="IDLE", *, values=None, types=None, formats=None):
    result = conn.exec_params(sql.encode(), values, types, formats)
    if conn.status != pq.ConnStatus.OK:
        raise AssertionError((sql, "lost extended session", result.error_message))
    check(sql, response(result), expected)
    check(sql, pq.TransactionStatus(conn.transaction_status).name, state)
    return result


def readback(conn, rows):
    result = execute(conn, SELECT, dict(tag=f"SELECT {len(rows)}", fields=FIELDS, rows=rows))
    oid = result.ftable(0)
    if not oid:
        raise AssertionError("missing table origin")
    check("field origins", [(result.ftable(i), result.ftablecol(i), result.fformat(i))
                            for i in range(2)], [(oid, 1, 0), (oid, 2, 0)])
    return oid
