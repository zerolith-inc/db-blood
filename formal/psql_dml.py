"""Frozen PostgreSQL 18.7 observations for the DML used by the psql workflow."""
from pathlib import Path
import os
import runpy
import sys
import tempfile

from psycopg import pq

ext = runpy.run_path(str(Path(__file__).with_name("extended_process.py")))
local = ext["local"]
client = local["client"]
check = ext["check"]
FIELDS = [["v", 25, -1], ["k", 20, -1]]


def count(value):
    return dict(tag="SELECT 1", fields=[["count", 20, -1]], rows=[[str(value)]])


def exercise(dsn):
    conn = pq.PGconn.connect(dsn.encode())
    try:
        def simple(sql, result, state="IDLE"):
            check(sql, client["observe"](conn, sql), dict(sql=sql, results=[result], state=state))

        def bound(sql, args, result, state="IDLE"):
            return ext["execute"](conn, sql, result, state, values=args)

        simple("CREATE TABLE edited(k bigint PRIMARY KEY, v text NOT NULL)", {"tag": "CREATE TABLE"})
        simple("CREATE INDEX edited_value ON edited(v)", {"tag": "CREATE INDEX"})
        simple("SELECT count(*) FROM edited", count(0))
        simple("INSERT INTO edited VALUES (3,'seed'),(7,'left')", {"tag": "INSERT 0 2"})
        simple("BEGIN", {"tag": "BEGIN"}, "INTRANS")
        simple("UPDATE edited SET v='tmp' WHERE k=3", {"tag": "UPDATE 1"}, "INTRANS")
        simple("DELETE FROM edited WHERE k=3 RETURNING v,k",
               dict(tag="DELETE 1", fields=FIELDS, rows=[["tmp", "3"]]), "INTRANS")
        simple("ROLLBACK", {"tag": "ROLLBACK"})

        update = "UPDATE edited SET v=$1 WHERE k=$2"
        check("prepare", conn.prepare(b"u", update.encode()).status, pq.ExecStatus.COMMAND_OK)
        desc = conn.describe_prepared(b"u")
        check("update bind types", [desc.param_type(i) for i in range(desc.nparams)], [25, 20])
        bound(update, [b"new", b"3"], {"tag": "UPDATE 1"})
        bound(update, [b"never", b"4"], {"tag": "UPDATE 0"})
        bound("SELECT count(*) FROM edited WHERE v=$1", [b"new"], count(1))
        bound("SELECT count(*) FROM edited WHERE v=$1", [None], count(0))
        simple("BEGIN", {"tag": "BEGIN"}, "INTRANS")
        bound(update, [None, b"3"], dict(error="23502", schema_name="public",
                                         table_name="edited", column_name="v"), "INERROR")
        simple("SELECT count(*) FROM edited", {"error": "25P02"}, "INERROR")
        simple("ROLLBACK", {"tag": "ROLLBACK"})
        delete = "DELETE FROM edited WHERE k=$1 RETURNING v,k"
        for key in (None, b"4"):
            bound(delete, [key], dict(tag="DELETE 0", fields=FIELDS, rows=[]))
        result = bound(delete, [b"3"], dict(tag="DELETE 1", fields=FIELDS, rows=[["new", "3"]]))
        if not result.ftable(0) or result.ftable(0) != result.ftable(1):
            raise AssertionError("missing DELETE origin")
        check("DELETE source positions", [result.ftablecol(i) for i in range(2)], [2, 1])
        simple("SELECT count(*) FROM edited", count(1))
        simple("SELECT v,k FROM edited", dict(tag="SELECT 1", fields=FIELDS, rows=[["left", "7"]]))
    finally:
        conn.finish()
    print("Simple and extended UPDATE, filtered DELETE RETURNING and count(*) matched.")


def run(workload):
    for name in list(os.environ):
        if name.startswith("PG"):
            del os.environ[name]
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        if len(sys.argv) == 1:
            with client["compat"]["endpoint"](root / "ref") as dsn:
                workload(dsn)
        else:
            executable, = sys.argv[1:]
            local["configure"](root)
            data = root / "data"
            data.mkdir(mode=0o700)
            port = local["free_port"]()
            with local["running"](executable, data, port):
                workload(client["local_dsn"](local["HOST"], port))


if __name__ == "__main__":
    run(exercise)
