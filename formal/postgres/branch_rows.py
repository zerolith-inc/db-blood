"""Cross-check the actual M3 branch probe against independent PostgreSQL table copies."""
from pathlib import Path
import subprocess
import tempfile

import psycopg

# One PostgreSQL transaction per action. A pin is an immutable table outside
# the set of live branch heads. Compaction must preserve every logical row.
ACTIONS = {
    "init": "CREATE TEMP TABLE b0(k bytea PRIMARY KEY, v bytea NOT NULL)",
    "seed": "INSERT INTO b0 VALUES ('1','base'), ('2','keep')",
    "fork": "CREATE TEMP TABLE b2 AS TABLE b0",
    "parent": "UPDATE b0 SET v='parent' WHERE k='1'",
    "child": "DELETE FROM b2 WHERE k='1'; UPDATE b2 SET v='child' WHERE k='2'",
    "pin": "CREATE TEMP TABLE saved AS TABLE b2",
    "leaf": "CREATE TEMP TABLE b6 AS TABLE b2",
    "advance": "INSERT INTO b2 VALUES ('1','obsolete')",
    "drop": "DROP TABLE b2",
    "restore": "CREATE TEMP TABLE b9 AS TABLE saved",
    "collect": None,
    "edit": r"UPDATE b9 SET v='' WHERE k='2'; INSERT INTO b9 VALUES ('\xff','\x00')",
    "release": "DROP TABLE saved",
    "collect-again": None,
}


def run(dsn):
    with tempfile.TemporaryDirectory() as tmp, psycopg.connect(dsn, autocommit=True) as conn:
        heads = set()
        for action, sql in ACTIONS.items():
            if sql:
                conn.execute(sql)
            if action in ("init", "fork", "leaf", "restore"):
                heads.add({"init": 0, "fork": 2, "leaf": 6, "restore": 9}[action])
            if action == "drop":
                heads.remove(2)
            expected = []
            for branch in sorted(heads):
                rows = conn.execute(f"SELECT k,v FROM b{branch} ORDER BY k")
                expected.append([str(branch), *(k.hex() + "=" + v.hex() for k, v in rows)])
            output = subprocess.check_output(["target/branchcheck", Path(tmp), action, "-"],
                                             text=True, timeout=10)
            views = (line.split() for line in output.splitlines() if line.startswith("view "))
            actual = [[branch, *rows] for _, branch, cut, *rows in views]
            if actual != expected:
                raise AssertionError((action, expected, actual))
    print(f"M3 PostgreSQL: {len(ACTIONS)} native stages matched materialized branch rows.")
    return len(ACTIONS)
