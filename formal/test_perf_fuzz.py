"""Fast deterministic checks for the performance fuzzer and its failure gates."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import perf_fuzz as fuzz


class PerfFuzzTest(unittest.TestCase):
    def test_reproducible_and_varied(self):
        first = [fuzz.generate(7, i) for i in range(20)]
        self.assertEqual(first, [fuzz.generate(7, i) for i in range(20)])
        self.assertNotEqual(first, [fuzz.generate(8, i) for i in range(20)])
        self.assertEqual({case.shape for case in first}, set(fuzz.SHAPES))
        for case in first:
            self.assertLessEqual(case.size + 1, 200)
            for stmt in case.queries:
                if stmt.sql.startswith("SELECT"):
                    self.assertTrue(stmt.equivalent)

    def test_replay_isolated_even_outside_default_range(self):
        args = fuzz.arguments(["--bin", "db path", "--seed", "7", "--cases", "2",
                               "--replay-case", "72", "--compare-pg"])
        self.assertEqual(list(fuzz.cases(args)), [(72, fuzz.generate(7, 72))])
        self.assertIn("--replay-case 72", fuzz.replay(args, 72))
        self.assertIn("--compare-pg", fuzz.replay(args, 72))

    def test_absolute_and_relative_cliffs(self):
        fuzz.check_time(1500, 1500)
        with self.assertRaisesRegex(AssertionError, "cliff"):
            fuzz.check_time(1500.01, 1500)
        fuzz.check_time(2, 1500, 0.02)
        with self.assertRaisesRegex(AssertionError, "cliff"):
            fuzz.check_time(1000, 1500, 1)

    def test_equivalent_select_preserves_duplicates_and_explicit_order(self):
        rows = [(1,), (2,), (2,)]
        fuzz.check_rows(rows, rows[::-1], ordered=False)
        for wrong in [rows[:-1], [(1,), (2,), (3,)]]:
            with self.assertRaisesRegex(AssertionError, "mismatch"):
                fuzz.check_rows(rows, wrong, ordered=False)
        with self.assertRaisesRegex(AssertionError, "mismatch"):
            fuzz.check_rows(rows, rows[::-1], ordered=True)

    def test_runner_rejects_bad_equivalent_query_and_slow_candidate(self):
        args = fuzz.arguments(["--bin", "db"])
        case = fuzz.Case("point", 1, (), (fuzz.Query("SELECT 1", "SELECT 1 + 0"),))
        good = ([(1,)], 1)
        with patch.object(fuzz, "execute", side_effect=[good, good]):
            fuzz.exercise(args, case, None, None, [])
        for results, reason in [([good, ([(2,)], 1)], "row mismatch"),
                                ([([(1,)], 1501)], "latency cliff"),
                                ([good, ([(1,)], 1000)], "latency cliff")]:
            with patch.object(fuzz, "execute", side_effect=results), self.assertRaisesRegex(AssertionError, reason):
                fuzz.exercise(args, case, None, None, [])

    def test_branch_fork_is_timed_against_max_query_ms(self):
        args = fuzz.arguments(["--bin", "db", "--max-query-ms", "1500"])
        timings = []
        with (patch.object(fuzz.subprocess, "run"),
              patch.object(fuzz.time, "perf_counter_ns", side_effect=[0, 5_000_000])):
            fuzz.measure_fork(args, {}, timings)
        self.assertEqual(timings, [{"sql": "zerolith branch create trial --from main --json", "elapsed_ms": 5.0}])
        with (patch.object(fuzz.subprocess, "run"),
              patch.object(fuzz.time, "perf_counter_ns", side_effect=[0, 2_000_000_000]),
              self.assertRaisesRegex(AssertionError, "latency cliff")):
            fuzz.measure_fork(args, {}, [])


if __name__ == "__main__":
    unittest.main()
