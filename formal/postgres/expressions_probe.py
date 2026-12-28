"""Differential scalar evaluation and generated SQL oracles on disposable databases."""
from collections import Counter
from contextlib import contextmanager
import json
import operator
from pathlib import Path
import sys

from hypothesis import given, seed, settings, strategies as st
import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
from queries import observe, response
from resolution import grids, statement

SEED = 1807
CASES = 64
FAILURE = Path("target/evidence/expressions-failure.json")


def scalar_queries():
    # Keep both operand orders, unknown literals, NULLs, and failing resolutions.
    for op, lefts, rights in grids():
        if op != "assign":
            for left in lefts:
                for right in rights:
                    yield statement(op, left, right)
    for expr in ("1 / 0", "2147483647 + 1", "NULL NOT IN (1, NULL)", "false AND NULL"):
        yield f"SELECT {expr} AS v"


def compare_components(reference, candidate):
    """Each callable takes one SELECT and returns the queries.observe transcript."""
    counts = Counter()
    for sql in scalar_queries():
        expected = reference(sql)
        actual = candidate(sql)
        result, = expected["results"]
        if expected["state"] != "IDLE" or actual != expected:
            raise AssertionError((sql, expected, actual))
        if "error" in result:
            if not result["error"].startswith(("22", "42", "0A")):
                raise AssertionError((sql, result))
            counts["scalar_errors"] += 1
        else:
            if result["tag"] != "SELECT 1" or len(result["rows"]) != 1 or len(result["fields"]) != 1:
                raise AssertionError((sql, result))
            counts["scalar_values"] += 1
    return dict(counts)


# Total integer predicates. The independent interpreter orders FALSE < UNKNOWN
# < TRUE, so conjunction and disjunction are min and max, negation reverses sign.
VALUES = (None, -1, 0, 1, 1, None, 3)
OPS = {"=": operator.eq, "<": operator.lt, ">=": operator.ge}
PREDICATES = st.recursive(
    st.tuples(st.sampled_from(tuple(OPS)), st.integers(-3, 3)),
    lambda child: st.one_of(st.tuples(st.just("NOT"), child),
                            st.tuples(st.sampled_from(("AND", "OR")), child, child)),
    max_leaves=8,
)


def interpret(tree):
    op, *args = tree
    if op in OPS:
        n, = args
        if type(n) is not int or not -3 <= n <= 3:
            raise ValueError(tree)
        return f"(x {op} {n})", [0 if x is None else 1 if OPS[op](x, n) else -1 for x in VALUES]
    if op == "NOT":
        child, = args
        sql, values = interpret(child)
        return f"(NOT {sql})", [-v for v in values]
    combine = {"AND": min, "OR": max}[op]
    (left, xs), (right, ys) = map(interpret, args)
    return f"({left} {op} {right})", list(map(combine, xs, ys))


def expect(conn, sql, fields, rows, tag="SELECT"):
    cursor = conn.execute(sql)
    actual = response(cursor.pgresult)
    # RETURNING and UNION ALL without ORDER BY produce bags.
    if "ORDER BY" not in sql:
        actual["rows"].sort(key=repr)
        rows = sorted(rows, key=repr)
    expected = {"fields": [[name, oid, -1] for name, oid in fields],
                "rows": rows, "tag": f"{tag} {len(rows)}"}
    if actual != expected or conn.info.transaction_status != psycopg.pq.TransactionStatus.INTRANS:
        raise AssertionError((sql, expected, actual, conn.info.transaction_status))


def scan_nodes(node):
    if node.get("Relation Name") == "probe":
        yield node["Node Type"], node.get("Index Name"), node["Actual Loops"]
    for child in node.get("Plans", []):
        yield from scan_nodes(child)


def compare_plans(conn, sql, fields, rows):
    conn.execute("SET LOCAL enable_bitmapscan = off")
    for sequential in (True, False):
        conn.execute("SET LOCAL enable_seqscan = " + ("on" if sequential else "off"))
        conn.execute("SET LOCAL enable_indexscan = " + ("off" if sequential else "on"))
        plan = conn.execute("EXPLAIN (ANALYZE, COSTS OFF, FORMAT JSON) " + sql).fetchone()[0][0]
        wanted = ("Seq Scan", None, 1) if sequential else ("Index Scan", "probe_pkey", 1)
        if list(scan_nodes(plan["Plan"])) != [wanted]:
            raise AssertionError((sql, wanted, plan))
        expect(conn, sql, fields, rows)


def check(conn, tree, pivot):
    predicate, truth = interpret(tree)
    rows = [[str(i), None if x is None else str(x)] for i, x in enumerate(VALUES)]
    selected = [row for row, value in zip(rows, truth) if value == 1]
    fields = [("id", 23), ("x", 23)]
    query = "SELECT id,x FROM probe WHERE " + predicate
    expect(conn, query + " ORDER BY id", fields, selected)

    # TLP. Drop the key deliberately to make duplicate loss observable.
    bag = [[x] for _, x in rows]
    expect(conn, "SELECT x FROM probe", [("x", 23)], bag)
    parts = (predicate, f"NOT {predicate}", f"{predicate} IS UNKNOWN")
    union = " UNION ALL ".join("SELECT x FROM probe WHERE " + part for part in parts)
    expect(conn, union, [("x", 23)], bag)

    # PQS. Rectify the predicate using the independently evaluated pivot.
    test = {-1: "FALSE", 0: "UNKNOWN", 1: "TRUE"}[truth[pivot]]
    match = [row for row, value in zip(rows, truth) if value == truth[pivot]]
    expect(conn, f"{query} IS {test} ORDER BY id", fields, match)

    # NoREC. Project the truth indicator for every row without a WHERE clause.
    for sql in (f"SELECT count(*) AS n FROM probe WHERE {predicate}",
                f"SELECT sum(CASE WHEN {predicate} THEN 1 ELSE 0 END) AS n FROM probe"):
        expect(conn, sql, [("n", 20)], [[str(len(selected))]])

    # CODDTest. Evaluate an uncorrelated subquery before substituting its typed
    # constant. Include a null scalar and preserve the full Boolean projection.
    subquery = f"SELECT x FROM probe WHERE id={pivot}"
    expect(conn, subquery, [("x", 23)], [[rows[pivot][1]]])
    constant = rows[pivot][1] or "NULL"
    projection = []
    for row, value, x in zip(rows, truth, VALUES):
        rhs = 0 if x is None or VALUES[pivot] is None else 1 if x == VALUES[pivot] else -1
        projection.append([row[0], {-1: "f", 0: None, 1: "t"}[max(value, rhs)]])
    for expr in (f"({subquery})", f"({constant})::int"):
        sql = f"SELECT id, {predicate} OR x={expr} AS b FROM probe ORDER BY id"
        expect(conn, sql, [("id", 23), ("b", 16)], projection)

    # DQE. Each DML starts with the original rows and is rolled back separately.
    for op in ("UPDATE", "DELETE"):
        with conn.transaction(force_rollback=True):
            action = "UPDATE probe SET seen=true" if op == "UPDATE" else "DELETE FROM probe"
            expect(conn, f"{action} WHERE {predicate} RETURNING id,x", fields, selected, op)
            final = [row + ["t" if value == 1 else "f"] for row, value in zip(rows, truth)
                     if op == "UPDATE" or value != 1]
            expect(conn, "SELECT id,x,seen FROM probe ORDER BY id", fields + [("seen", 16)], final)

    # DQP. Verify actual executed scans, including loops, on the same snapshot.
    compare_plans(conn, query + " ORDER BY id", fields, selected)


@contextmanager
def fixture(conn):
    with conn.transaction(force_rollback=True):
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        # Two invalid rewrites: dropping UNKNOWN from TLP and counting every
        # non-null Boolean in NoREC. Both give 2, instead of 3 and 0.
        expect(conn, """SELECT count(*) AS total,
                    count(*) FILTER (WHERE x=1) + count(*) FILTER (WHERE NOT (x=1)) AS split,
                    count(*) FILTER (WHERE x=2) AS matched, count(x=2) AS defined
                  FROM (VALUES (1),(1),(NULL::int)) t(x)""",
               [(name, 20) for name in ("total", "split", "matched", "defined")],
               [["3", "2", "0", "2"]])
        conn.execute("CREATE TABLE probe(id int PRIMARY KEY,x int,seen bool DEFAULT false)")
        for i, x in enumerate(VALUES):
            conn.execute("INSERT INTO probe(id,x) VALUES (%s,%s)", (i, x))
        yield


def check_pair(connections, tree, pivot):
    for side, conn in zip(("reference", "candidate"), connections, strict=True):
        try:
            with conn.transaction(force_rollback=True):
                check(conn, tree, pivot)
        except Exception as exc:
            exc.add_note(f"{side} expression probe, pivot={pivot}, predicate={interpret(tree)[0]}")
            raise


def generate(connections):
    count = 0
    failure = {}

    @seed(SEED)
    @settings(max_examples=CASES, database=None, deadline=None, report_multiple_bugs=False)
    @given(PREDICATES, st.integers(0, len(VALUES) - 1))
    def example(tree, pivot):
        nonlocal count
        try:
            check_pair(connections, tree, pivot)
        except Exception as exc:
            # Hypothesis replays the reduced failing example before re-raising.
            failure.update(seed=SEED, tree=tree, pivot=pivot, predicate=interpret(tree)[0],
                           error=str(exc), notes=list(getattr(exc, "__notes__", [])))
            raise
        count += 1

    try:
        example()
    except Exception:
        if failure:
            FAILURE.parent.mkdir(parents=True, exist_ok=True)
            FAILURE.write_text(json.dumps(failure, indent=2) + "\n")
        raise
    if count != CASES:
        raise AssertionError(("generated cases", count, CASES))
    return {name: count for name in ("tlp", "pqs", "norec", "dqe", "coddtest", "dqp")}


def connect(dsn):
    return psycopg.connect(dsn, autocommit=True, prepare_threshold=None)


def replay_case(connections, case):
    if type(case["pivot"]) is not int or not 0 <= case["pivot"] < len(VALUES):
        raise ValueError("invalid pivot")
    check_pair(connections, case["tree"], case["pivot"])


def replay(reference_dsn, candidate_dsn, path=FAILURE):
    with connect(reference_dsn) as ref, connect(candidate_dsn) as other, fixture(ref), fixture(other):
        replay_case((ref, other), json.loads(Path(path).read_text()))


def run(reference_dsn, candidate_dsn):
    with connect(reference_dsn) as ref, connect(candidate_dsn) as other:
        counts = compare_components(lambda sql: observe(ref.pgconn, sql),
                                    lambda sql: observe(other.pgconn, sql))
        with fixture(ref), fixture(other):
            regressions = (Path(__file__).resolve().parents[1] / "vectors/rewrite_regressions.jsonl").read_text().splitlines()
            for line in regressions:
                replay_case((ref, other), json.loads(line))
            counts["replayed"] = len(regressions)
            return counts | generate((ref, other))
