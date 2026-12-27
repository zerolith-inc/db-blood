"""Compare SQL consumers and quantifiers with Lean's three-valued operators."""
from functools import reduce
from itertools import product
import os
from pathlib import Path

import psycopg


def boolean_row(cursor):
    result = cursor.pgresult
    types = [(result.ftype(i), result.fmod(i)) for i in range(result.nfields)]
    if (cursor.statusmessage != "SELECT 1" or result.ntuples != 1
            or not types or any(t != (16, -1) for t in types)):
        raise AssertionError(("expected one Boolean row", cursor.statusmessage, types))
    return cursor.fetchone()


def check_rejections(conn):
    # Python equality alone would accept 1 for True. fetchone() hides extra rows.
    for sql in ("SELECT true::integer", "SELECT true UNION ALL SELECT true"):
        cursor = conn.execute(sql)
        try:
            boolean_row(cursor)
        except AssertionError:
            continue
        raise AssertionError(("accepted invalid Boolean result", sql))


def check(conn):
    path = Path(__file__).parents[1] / "vectors" / "predicates.tsv"
    values = {"t": True, "f": False, "u": None}
    cases = [line.split("\t") for line in path.read_text().splitlines()]
    neg, conj, disj = {}, {}, {}
    conn.execute("CREATE TEMP TABLE accepted(p boolean CHECK (p))")
    for a, b, n, c, d, passes, accepts in cases:
        left, right = values[a], values[b]
        neg[left] = values[n]
        conj[left, right] = values[c]
        disj[left, right] = values[d]
        observed = boolean_row(conn.execute("""
            WITH args(a,b) AS (VALUES (%s::bool,%s::bool))
            SELECT NOT a, a AND b, a OR b, a IS TRUE, a IS FALSE, a IS UNKNOWN,
                   EXISTS (SELECT FROM args WHERE a),
                   EXISTS (SELECT FROM args x JOIN (VALUES (1)) y(i) ON x.a),
                   EXISTS (SELECT count(*) FROM args HAVING bool_and(a)),
                   (SELECT count(*) FILTER (WHERE a) = 1 FROM args),
                   CASE WHEN a THEN true ELSE false END
            FROM args
        """, (left, right)))
        expected = (values[n], values[c], values[d], left is True, left is False,
                    left is None) + (passes == "true",) * 5
        if observed != expected:
            raise AssertionError((a, b, expected, observed))
        try:
            cur = conn.execute("INSERT INTO accepted VALUES (%s) RETURNING p", (left,))
            if (cur.statusmessage != "INSERT 0 1" or cur.pgresult.ftype(0) != 16
                    or cur.fetchall() != [(left,)]):
                raise AssertionError((a, "CHECK RETURNING", cur.statusmessage))
            stored = True
        except psycopg.errors.CheckViolation:
            stored = False
        if stored != (accepts == "true"):
            raise AssertionError((a, "CHECK", accepts, stored))
    if len(cases) != 9 or set(conj) != set(product(values.values(), repeat=2)):
        raise AssertionError("Incomplete truth table")

    arrays = [list(xs) for size in range(5) for xs in product((0, 1, None), repeat=size)]
    for needle, items in product((0, 1, None), arrays):
        comparisons = [None if needle is None or x is None else needle == x for x in items]
        any_eq = reduce(lambda x, y: disj[x, y], comparisons, False)
        all_eq = reduce(lambda x, y: conj[x, y], comparisons, True)
        expected = (any_eq, all_eq, neg[any_eq], neg[all_eq], any_eq, neg[any_eq], any_eq is not True)
        observed = boolean_row(conn.execute("""
            WITH args(n,xs) AS (VALUES (%s::integer,%s::integer[]))
            SELECT n = ANY(xs), n = ALL(xs), n <> ALL(xs), n <> ANY(xs),
                   n IN (SELECT unnest(xs)), n NOT IN (SELECT unnest(xs)),
                   NOT EXISTS (SELECT FROM unnest(xs) v WHERE v=n)
            FROM args
        """, (needle, items)))
        if observed != expected:
            raise AssertionError((needle, items, expected, observed))
    for needle in (0, 1, None):
        row = boolean_row(conn.execute(
            "SELECT %s::int = ANY(NULL::int[]), %s::int = ALL(NULL::int[])", (needle, needle)))
        if row != (None, None):
            raise AssertionError((needle, "NULL array", row))
    print(f"Matched 9 Lean truth pairs, {3 * len(arrays)} membership inputs and 3 NULL arrays.")


if __name__ == "__main__":
    with psycopg.connect(host=os.environ["ZDB_REFERENCE_SOCKET"], autocommit=True) as connection:
        check_rejections(connection)
        check(connection)
