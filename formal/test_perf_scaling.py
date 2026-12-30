"""Positive witnesses and deliberate regressions for tools/perf-check."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from perf_scaling import abba, check_baseline, check_parity, check_scaling


class ScalingTests(unittest.TestCase):
    def test_healthy_and_quadratic(self):
        self.assertEqual(check_scaling(5, 20, 9), 4)
        self.assertEqual(check_scaling(5, 5, 3), 1)
        with self.assertRaisesRegex(AssertionError, "scaling"):
            check_scaling(5, 80, 9)
        with self.assertRaisesRegex(AssertionError, "scaling"):
            check_scaling(5, 20, 3)

    def test_noise_floor(self):
        self.assertEqual(check_scaling(0.1, 2, 9), 1)
        self.assertEqual(check_scaling(0.1, 18, 9), 9)
        with self.assertRaisesRegex(AssertionError, "scaling"):
            check_scaling(0.1, 19, 9)

    def test_order_and_outlier(self):
        calls = []
        def run(name):
            calls.append(name)
            return 1000 if len(calls) == 5 else 3 if name == "A" else 12

        self.assertEqual(abba(lambda: run("A"), lambda: run("B")), (3, 12))
        self.assertEqual("".join(calls), "AB" + "ABBA" * 4)

    def test_parity(self):
        rows = [(b"1000",)]
        self.assertEqual(check_parity(rows, rows, 4, 6), 1.5)
        with self.assertRaisesRegex(AssertionError, "rows"):
            check_parity(rows, [(b"999",)], 4, 4)
        for pair in [(4, 64), (64, 4)]:
            with self.assertRaisesRegex(AssertionError, "cliff"):
                check_parity(rows, rows, *pair)

    def test_latency_and_memory_regression(self):
        baseline = {"point_ms": 4, "VmRSS_KiB": 100}
        check_baseline({"point_ms": 6, "VmRSS_KiB": 99}, baseline, 1.5)
        for metric in baseline:
            slower = baseline | {metric: 2 * baseline[metric]}
            with self.assertRaisesRegex(AssertionError, metric):
                check_baseline(slower, baseline, 1.5)
            check_baseline(slower, baseline, 2)

    def test_incomplete_or_invalid_baseline(self):
        for invalid in [{}, {"ms": 0}, {"ms": float("nan")}]:
            with self.assertRaises(ValueError):
                check_baseline({"ms": 4}, invalid, 1.5)


if __name__ == "__main__":
    unittest.main()
