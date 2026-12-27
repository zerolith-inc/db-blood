"""Challenge the actual PostgreSQL lock and Simple Query checks on private inputs."""

from copy import deepcopy
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

HERE = Path(__file__).resolve().parent


class MatrixResults(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.pairs = []
        self.differences = []

    def addSubTest(self, test, subtest, err):
        pair = (subtest.params["holder"], subtest.params["requester"])
        self.pairs.append(pair)
        if err and err[0] is AssertionError:
            self.differences.append((pair, str(err[1]).splitlines()[0]))
        super().addSubTest(test, subtest, err)


def matrix(fault=None):
    # Each run has private module globals and a fresh schema. Isolation.setUp
    # uses the method name as the namespace for the two actual lock holders.
    module = runpy.run_path(str(HERE / "isolation.py"))
    pairs = [(h, r) for table in (module["TABLE"], module["ROW"])
             for h in table for r in table]
    expected = []
    if fault:
        scope, holder, requester, original, mismatch = fault
        table = module[scope]
        pos = list(table).index(requester)
        row = table[holder]
        if row[pos] != original:
            raise AssertionError(f"Changed reference cell: {scope} {holder} / {requester}")
        table[holder] = row[:pos] + ("." if original == "X" else "X") + row[pos + 1:]
        expected.append(((holder, requester), mismatch))

    case = module["Isolation"]
    name = "negative_matrix_" + uuid4().hex
    setattr(case, name, case.test_matrix)
    result = MatrixResults()
    case(name).run(result)
    if (result.testsRun != 1 or result.errors or result.skipped or len(pairs) != 80
            or result.pairs != pairs or len(result.failures) != len(expected)
            or result.differences != expected):
        raise AssertionError((result.errors, result.failures, result.differences, expected))


def transcripts():
    replay = runpy.run_path(str(HERE / "queries.py"))["replay"]
    cases = [json.loads(line) for line in (HERE / "queries.jsonl").read_text().splitlines()]
    scalar, = [c for c in cases if c["sql"] == "SELECT (SELECT 5 WHERE false) AS scalar"]
    division, = [c for c in cases if c["sql"] == "SELECT 1 / 0"]
    with TemporaryDirectory() as tmp:
        path = Path(tmp, "controls.jsonl")
        path.write_text(json.dumps(scalar) + "\n" + json.dumps(division) + "\n")
        replay(path)
        for original, location, old, new in [
            (scalar, ("fields", 0, 1), 23, 25),
            (scalar, ("rows", 0, 0), None, "NULL"),
            (division, ("error",), "22012", "22003"),
        ]:
            changed = deepcopy(original)
            target = changed["results"][0]
            for key in location[:-1]:
                target = target[key]
            if target[location[-1]] != old:
                raise AssertionError(f"Changed reference value: {location}")
            target[location[-1]] = new
            path.write_text(json.dumps(changed) + "\n")
            try:
                replay(path)
            except AssertionError as exc:
                if str(exc) != f"{path}:1\nexpected {changed}\nobserved {original}":
                    raise
            else:
                raise AssertionError(f"Missed Simple Query mutation: {location}")


if __name__ == "__main__":
    matrix()
    matrix(("TABLE", "ACCESS SHARE", "ACCESS EXCLUSIVE", "X", "'55P03' != 'LOCK TABLE'"))
    matrix(("ROW", "KEY SHARE", "NO KEY UPDATE", ".", "[(1,)] != '55P03'"))
    transcripts()
    print("PostgreSQL negative controls: 80 lock pairs, 2 transcripts, "
          "5 mutations detected (table lock, row lock, type OID, NULL, SQLSTATE)")
