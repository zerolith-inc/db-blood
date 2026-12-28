"""Run with nix develop .#review -c python3 -I .github/scripts/test_review.py from the repo root."""
import runpy
import unittest

review = runpy.run_path(".github/scripts/review.py")


class ReviewTest(unittest.TestCase):
    def test_verifier_contracts_are_included_by_binding(self):
        # A real change to tools/verify without any contract name in its path.
        contracts = review["context"]("f12c5d0^", "f12c5d0")
        for path in ("evidence", "recovery_order", "visibility"):
            self.assertIn(f".ael/{path}.k", contracts)

    def test_lookup_is_bound_to_commit_and_path(self):
        lookup = review["lookup"]
        sha = review["git"]("rev-parse", "f12c5d0")
        self.assertIn("blood_test", lookup(sha, "read_source", "tools/verify"))
        self.assertIn("tools/verify:", lookup(sha, "search_source", "blood_test"))
        self.assertNotIn("pr_review", lookup(sha, "read_source", ".ael/evidence.k"))
        with self.assertRaises(ValueError):
            lookup(sha, "read_source", "../.git/config")

    def test_lookups_are_bounded_per_review(self):
        handle = review["source_tools"](review["git"]("rev-parse", "f12c5d0"))
        params = {"tool": "read_source", "arguments": {"query": "tools/verify"}}
        with self.assertRaises(ValueError):
            handle("item/commandExecution/requestApproval", {})
        for _ in range(12):
            self.assertTrue(handle("item/tool/call", params)["success"])
        self.assertFalse(handle("item/tool/call", params)["success"])

    def test_result_requires_evidence(self):
        result = review["report"]
        for incomplete in ({}, {"findings": [{}]}, {"findings": [{"severity": "block"}]}):
            with self.assertRaises(ValueError):
                result(incomplete)
        self.assertEqual(result({"findings": []})[0], "success")

    def test_severity_and_reuse(self):
        finding = dict(location="db:1", impact="lost update", evidence="read after commit")
        for severity, verdict in (("block", "failure"), ("note", "success")):
            result, summary = review["report"]({"findings": [dict(finding, severity=severity)]})
            self.assertEqual(result, verdict)
            old = {"conclusion": result, "output": {"summary": summary}}
            reused = review["evaluate"]("defect", {}, old, True, "", None)
            self.assertEqual(reused[:2], (result, summary))

    def test_no_carry_over_between_prs_or_different_inputs(self):
        prior = review["prior"]
        run = {"app": {"slug": "github-actions"}, "name": "review/defect",
               "conclusion": "success", "external_id": "12:policy:tree",
               "output": {"summary": "OK"}}
        self.assertIsNotNone(prior([run], "review/defect", "12:policy:"))
        for change in ({"name": "review/scope"}, {"external_id": "13:policy:tree"},
                       {"external_id": "12:other:tree"}, {"conclusion": "cancelled"},
                       {"app": {"slug": "other"}}):
            self.assertIsNone(prior([run | change], "review/defect", "12:policy:"))


if __name__ == "__main__":
    unittest.main()
