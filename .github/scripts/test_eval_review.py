"""Exercise the pinned Git history and score synthetic reviews without inference."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch

evaluator = runpy.run_path(str(Path(__file__).with_name("eval_review.py")))
main = evaluator["main"]
review = evaluator["review"]
cases = json.loads(evaluator["CORPUS"].read_text(encoding="utf-8"))
by_id = {case["id"]: case for case in cases}
REQUIRED_BASELINE = {
    "statement-copy": ("c861106f12de7757e5be7d8c8bf59373493d021d", "ab576d1036fc61a79a148200af2b789fb6298c08", True, ("pkg/executor/session.blood",), ("cost",), ("dispatch_statement", "resolved_statement", "located.statement", "deep cop", "statement cop", "statement clon", "ast cop", "ast clon")),
    "statement-borrow": ("f54a101dcad83de8b8af3973993f56e5e12a8352", "bbfab18549ff81ef8e81648d5efd66871d179ec9", False, ("pkg/executor/session.blood",), ("cost",), ("dispatch_statement", "resolved_statement", "located.statement", "deep cop", "statement cop", "statement clon", "ast cop", "ast clon")),
    "group-commit-rescan": ("6c6bef4529532875d5830553aa2af20ce87731ce", "c8a9017c8c2afddd37e3e0c96c39282c81f0d599", True, ("server.blood",), ("cost",), ("active", "contended", "contention", "rescan", "pending_startup")),
    "group-commit-deferred-scan": ("af45febcbd189e0d9e23e2f21ea36a0f8f63f1cd", "f54a101dcad83de8b8af3973993f56e5e12a8352", False, ("server.blood",), ("cost",), ("active", "contended", "contention", "rescan", "pending_startup")),
    "bounded-edit-rescan": ("0ddfd2213e505ba83e64dcc56589fd96e202ee55", "3818b739d8f4c9d1c25feac523b687de1570edcb", True, ("pkg/branches/views.blood",), ("cost",), ("sorted", "edits", "normaliz", "order check")),
    "bounded-edit-sorted": ("56b2cf64e0f2ba163a087b524d585e5d80a590f0", "0b3347470c29e80809c64a911edace0ce8326e0b", False, ("pkg/branches/views.blood",), ("cost",), ("sorted", "edits", "normaliz", "order check")),
    "portal-schema-owners": ("bbfab18549ff81ef8e81648d5efd66871d179ec9", "a83b1c0ff45cce58af3924f0e109566fd2150e52", True, ("pkg/executor/ddl.blood",), ("design", "defect"), ("cached_schema", "duplicat", "alias", "row_access", "rls")),
    "portal-schema-shared": ("a83b1c0ff45cce58af3924f0e109566fd2150e52", "d6f07cdd2d727c9ba72b6501db2ea87d25c8b6d3", False, ("pkg/executor/ddl.blood",), ("design", "defect"), ("cached_schema", "duplicat", "alias", "row_access", "rls")),
    "portal-oracle": ("1e98a3d3e818704856249eeba0e60094c6ee940f", "0cfbd5ecf72749bb1d3aa9e578be9ed9ab23150e", False, ("formal/Portals.tla",), ("design", "cost"), ("duplicat", "dedup", "share", "reuse", "single owner")),
}


def check_baseline_preserved(corpus):
    actual = {
        c["id"]: (c["base"], c["head"], c["expect_finding"], tuple(c["expected_paths"]),
                  tuple(c["tags"]), tuple(c["topics"]))
        for c in corpus
    }
    missing = set(REQUIRED_BASELINE) - set(actual)
    altered = [cid for cid, spec in REQUIRED_BASELINE.items() if cid in actual and actual[cid] != spec]
    if missing or altered:
        raise ValueError(f"corpus baseline removed or altered: missing={sorted(missing)} altered={altered}")


def response(*findings):
    verdict, summary = review["report"]({"findings": [
        dict(severity="note", location=location, impact=impact, evidence="Observed in the patch")
        for location, impact in findings
    ]}, advisory=True)
    return verdict, summary, "Full review"


class ValidationTest(unittest.TestCase):
    def test_real_corpus_offline(self):
        model = Mock(side_effect=AssertionError("validation must be offline"))
        with patch.dict(review, evaluate=model), redirect_stdout(io.StringIO()) as output:
            main(["--validate"])
        self.assertIn(f"Validated {len(cases)} historical review cases", output.getvalue())
        model.assert_not_called()
        check_baseline_preserved(cases)
        with self.assertRaisesRegex(ValueError, "removed or altered"):
            check_baseline_preserved([c for c in cases if c["id"] != "bounded-edit-rescan"])
        with self.assertRaisesRegex(ValueError, "removed or altered"):
            check_baseline_preserved([dict(c, expect_finding=not c["expect_finding"]) if c["id"] == "bounded-edit-rescan" else c for c in cases])
        with self.assertRaisesRegex(ValueError, "removed or altered"):
            check_baseline_preserved([dict(c, topics=["unrelated"]) if c["id"] == "bounded-edit-rescan" else c for c in cases])

    def test_schema(self):
        case = cases[0]
        for invalid in ([], {}, [case, case], [dict(case, expect_finding=1)],
                        [dict(case, expected_paths=[])], [dict(case, tags=["unknown"])],
                        [dict(case, topics="copy")], [dict(case, head="HEAD")]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                evaluator["check_schema"](invalid)

    def test_bad_history(self):
        case = by_id["portal-oracle"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cases.json"
            for change, message in (
                ({"base": "a" * 39}, "invalid base SHA"),
                ({"head": "0" * 40}, "not a local commit"),
                ({"head": review["git"]("rev-parse", "HEAD^{tree}")}, "not a local commit"),
                ({"base": case["head"]}, "empty diff"),
                ({"expected_paths": ["formal/Portals.tla", "missing.blood"]}, "missing expected paths"),
            ):
                path.write_text(json.dumps([case | change]), encoding="utf-8")
                with self.subTest(change=change), patch.dict(main.__globals__, CORPUS=path):
                    with self.assertRaisesRegex(ValueError, message):
                        main(["--validate"])

    def test_default_validation_rejects_oversize_after_compaction(self):
        model = Mock()
        with patch.dict(review, MAX_INPUT_BYTES=100, evaluate=model):
            with self.assertRaisesRegex(ValueError, "payload exceeds"):
                main(["--case", "portal-oracle"])
        model.assert_not_called()


class ScoringTest(unittest.TestCase):
    def test_location_and_topic_must_appear_in_same_finding(self):
        case = by_id["statement-copy"]
        _, summary, _ = response(
            ("pkg/executor/session.blood:1", "[cost] repeated schema lookup"),
            ("pkg/executor/ddl.blood:2", "[cost] Statement copies"),
            ("pkg/executor/session.blood:3", "[design] duplicated copy policy"),
            ("pkg/executor/session.blood:4", "[cost] Retaining portal rows across Sync"),
            ("pkg/executor/session.blood:4", "[cost] Rebinding portal parameters on Execute"),
        )
        self.assertFalse(evaluator["detected"](case, summary))
        _, rebind_summary, _ = response(("pkg/executor/session.blood:4", "[cost] Execute rebinds the portal parameters"))
        self.assertFalse(evaluator["detected"](case, rebind_summary))
        _, oracle_summary, _ = response(("formal/Portals.tla:22", "[cost] Check a larger state bound"))
        self.assertFalse(evaluator["detected"](by_id["portal-oracle"], oracle_summary))
        _, summary, _ = response(("pkg/executor/session.blood:5", "Deep copy of Statement on Bind"))
        self.assertTrue(evaluator["detected"](case, summary))

    def test_mocked_run_reports_advisories_and_oracle_false_positive(self):
        answers = {
            by_id["statement-copy"]["head"]: response(
                ("pkg/executor/session.blood:10", "[cost] Conditional AST copies on SELECT")),
            by_id["portal-oracle"]["head"]: response(
                ("formal/Portals.tla:22", "[design] Deduplicate portal rules with the engine")),
        }

        def evaluate(role, inputs, old, same, dispute, delta, *, guide):
            self.assertEqual((role, old, same, dispute, delta), ("design", None, False, "", None))
            self.assertEqual(guide, review["DESIGN_SKILL"].read_text(encoding="utf-8"))
            self.assertIn("diff --git", inputs["patch"])
            self.assertTrue(inputs["advisory"])
            self.assertNotIn("topics", inputs)
            self.assertNotIn("expect_finding", inputs)
            print("Source lookup 1 read_source 100")
            return answers.get(inputs["head"], response())

        with tempfile.TemporaryDirectory() as directory, patch.dict(review, evaluate=evaluate):
            path = Path(directory) / "evidence" / "review.json"
            main(["--run", "--output", str(path)])
            report = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(report["role"], "design")
        self.assertEqual(len(report["results"]), len(cases))
        self.assertEqual(report["hits"], 1)
        self.assertEqual(report["false_positives"], 1)
        self.assertEqual(report["recall"], 1 / sum(c["expect_finding"] for c in cases))
        self.assertEqual(report["false_positive_rate"], 1 / sum(not c["expect_finding"] for c in cases))
        self.assertGreaterEqual(report["elapsed_seconds"], 0)
        result = next(r for r in report["results"] if r["id"] == "portal-oracle")
        self.assertTrue(result["detected"])
        self.assertIn("Deduplicate", result["summary"])
        self.assertEqual(result["successful_lookups"], 1)
        self.assertGreaterEqual(result["elapsed_seconds"], 0)

    def test_single_case_and_unknown_id(self):
        model = Mock(return_value=("success", "    No findings", "Full review"))
        with tempfile.TemporaryDirectory() as directory, patch.dict(review, evaluate=model):
            path = Path(directory) / "result.json"
            main(["--run", "--role", "scope", "--case", "portal-oracle", "--output", str(path)])
            report = json.loads(path.read_text(encoding="utf-8"))
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(["--run", "--case", "typo"])
        model.assert_called_once()
        self.assertEqual(model.call_args.args[0], "scope")
        self.assertNotIn("advisory", model.call_args.args[1])
        self.assertEqual(report["false_positive_rate"], 0)
        self.assertIsNone(report["recall"])

    def test_blocking_defect_without_category(self):
        verdict, summary = review["report"]({"findings": [
            dict(severity="block", location="pkg/executor/ddl.blood:735",
                 impact="Column aliases change Execute-time behavior", evidence="BoundSelect cache")
        ]})
        model = Mock(return_value=(verdict, summary, "Full review"))
        with tempfile.TemporaryDirectory() as directory, patch.dict(review, evaluate=model):
            path = Path(directory) / "result.json"
            main(["--run", "--role", "defect", "--case", "portal-schema-owners", "--output", str(path)])
            report = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(report["recall"], 1)
        self.assertIsNone(report["false_positive_rate"])
        self.assertEqual(report["results"][0]["conclusion"], "failure")


if __name__ == "__main__":
    unittest.main()
