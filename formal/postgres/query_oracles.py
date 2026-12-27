"""Independent bag and bounded serial replay oracles for the disposable PG cluster."""
from contextlib import ExitStack
from dataclasses import dataclass
from itertools import permutations, product
import os

import psycopg


def compare_bags(conn):
    bags = [list(bag) for n in range(4) for bag in product((None, 0, 1), repeat=n)]
    pairs = list(product(bags, repeat=2))
    conn.execute("CREATE TEMP TABLE pairs(id int PRIMARY KEY, lhs int[], rhs int[])")
    with conn.cursor().copy("COPY pairs FROM STDIN") as stream:
        for i, (left, right) in enumerate(pairs):
            stream.write_row((i, left, right))
    conn.execute("ANALYZE pairs")
    # Preserve outer multiplicity and NULL positions. The RHS deduplication is essential.
    forms = {
        "exists": "WHERE EXISTS (SELECT FROM unnest(p.rhs) r(y) WHERE r.y=l.x)",
        "join": "JOIN LATERAL (SELECT DISTINCT y FROM unnest(p.rhs) r(y)) u ON u.y=l.x",
        "not_exists": "WHERE NOT EXISTS (SELECT FROM unnest(p.rhs) r(y) WHERE r.y=l.x)",
        "anti": "LEFT JOIN LATERAL unnest(p.rhs) r(y) ON r.y=l.x WHERE r.y IS NULL",
    }
    for name, condition in forms.items():
        query = f"""SELECT p.id,l.x FROM pairs p CROSS JOIN LATERAL
                    unnest(p.lhs) WITH ORDINALITY l(x,ord) {condition} ORDER BY p.id,l.ord"""
        cursor = conn.execute(query)
        positive = name in ("exists", "join")
        expected = [(i, x) for i, (left, right) in enumerate(pairs) for x in left
                    if (x is not None and x in right) == positive]
        if [d.type_code for d in cursor.description] != [23, 23] or cursor.fetchall() != expected:
            raise AssertionError((name, "semi/anti join mismatch"))
    counts = conn.execute("""
        SELECT id, (SELECT count(*) FILTER (WHERE x=1) FROM unnest(lhs) l(x)),
                   (SELECT count(CASE WHEN x=1 THEN 1 END) FROM unnest(lhs) l(x))
        FROM pairs ORDER BY id
    """)
    if ([d.type_code for d in counts.description] != [23, 20, 20]
            or counts.fetchall() != [(i, left.count(1), left.count(1))
                                     for i, (left, _) in enumerate(pairs)]):
        raise AssertionError("conditional counts")
    # Counterexamples to two neighboring but invalid rewrites.
    bad = conn.execute("""
        SELECT 1 NOT IN (SELECT NULL::int), NOT EXISTS (SELECT WHERE 1=NULL::int),
               (SELECT count(*) FROM (VALUES(1)) l(x) JOIN (VALUES(1),(1)) r(x) USING(x)),
               (SELECT count(*) FROM (VALUES(1)) l(x)
                WHERE EXISTS (SELECT FROM (VALUES(1),(1)) r(x) WHERE r.x=l.x))
    """).fetchall()
    if bad != [(None, True, 2, 1)]:
        raise AssertionError(("missing counterexample", bad))
    print(f"Matched EXISTS and anti-join rewrites on {len(pairs)} ordered input pairs "
          f"and conditional counts on {len(bags)} distinct inputs.")


@dataclass(frozen=True)
class Transaction:
    # Each transaction observes a key range and then inserts its own fresh key.
    key: int
    seen: tuple[int, ...]


def serial_witness(committed, final):
    for order in permutations(committed):
        state = set()
        for tx in order:
            if tx.seen != tuple(sorted(state)) or tx.key in state:
                break
            state.add(tx.key)
        else:
            if tuple(sorted(state)) == final:
                return tuple(tx.key for tx in order)
    return None


def run_history(admin, clients, level, order, overlap):
    admin.execute("TRUNCATE serial_probe")
    sql = "SELECT k FROM serial_probe WHERE k BETWEEN 1 AND 3 ORDER BY k"
    committed, rejected, observations = [], [], {}

    def write(k):
        conn = clients[k]
        conn.execute("BEGIN ISOLATION LEVEL " + level)
        seen = tuple(row[0] for row in conn.execute(sql))
        observations[k] = Transaction(k, seen)
        conn.execute("INSERT INTO serial_probe VALUES (%s)", (k,))

    def attempt(k, action):
        conn = clients[k]
        try:
            action(k)
        except psycopg.errors.SerializationFailure:
            if level != "SERIALIZABLE":
                raise
            if conn.info.transaction_status == psycopg.pq.TransactionStatus.INERROR:
                conn.execute("ROLLBACK")
            if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                raise AssertionError(("failed transaction not cleared", k))
            rejected.append(k)

    def commit(k):
        if clients[k].execute("COMMIT").statusmessage != "COMMIT":
            raise AssertionError(("unexpected transaction outcome", k))
        committed.append(observations[k])

    if overlap:
        for k in clients:
            attempt(k, write)
    for k in order:
        if not overlap:
            attempt(k, write)
        if k not in rejected:
            attempt(k, commit)

    final = tuple(row[0] for row in admin.execute("SELECT k FROM serial_probe ORDER BY k"))
    if final != tuple(sorted(tx.key for tx in committed)):
        raise AssertionError(("wrong final state", committed, rejected, final))
    witness = serial_witness(committed, final)
    if overlap:
        if len(observations) != len(clients) or any(tx.seen for tx in observations.values()):
            raise AssertionError(("unexpected snapshot", observations))
        if level == "SERIALIZABLE":
            valid = len(committed) == 1 and len(rejected) == 2 and witness is not None
        else:
            valid = len(committed) == 3 and not rejected and witness is None
    else:
        valid = not rejected and witness == order
    if not valid:
        raise AssertionError((level, order, overlap, observations, rejected, final, witness))


def check_histories(admin, stack):
    admin.execute("CREATE TABLE serial_probe(k integer PRIMARY KEY CHECK(k BETWEEN 1 AND 3))")
    clients = {k: stack.enter_context(connect()) for k in (1, 2, 3)}
    for order in permutations(clients):
        run_history(admin, clients, "REPEATABLE READ", order, True)
        run_history(admin, clients, "SERIALIZABLE", order, True)
        run_history(admin, clients, "SERIALIZABLE", order, False)
    print("Checked 18 three-writer histories including 6 nonserializable controls.")


def connect():
    return psycopg.connect(host=os.environ["ZDB_REFERENCE_SOCKET"], autocommit=True,
                           prepare_threshold=None)


if __name__ == "__main__":
    with ExitStack() as stack:
        observer = stack.enter_context(connect())
        compare_bags(observer)
        check_histories(observer, stack)
