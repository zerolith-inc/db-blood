"""Run with nix develop .#review -c python3 -I .github/scripts/test_review.py from the repo root."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import runpy
from threading import Thread
import unittest
from unittest.mock import patch

review = runpy.run_path(".github/scripts/review.py")


class ReviewTest(unittest.TestCase):
    def test_app_server_preserves_review_input(self):
        # Capture the real App Server request before inference. The default tool
        # output budget silently elides the middle of large ExternalMessages.
        run_model = review["run_model"]
        assess = review["assess"]
        sent = []

        class Capture(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                sent.extend(i["output"] for i in body["input"] if i.get("name") == "review_input")
                self.send_error(400, "End of transport test")

        for patch_text in ("変更" * 160000, "x" * 990000):
            sent.clear()
            inputs = {"head": review["git"]("rev-parse", "HEAD"), "patch": patch_text}
            with HTTPServer(("127.0.0.1", 0), Capture) as server:
                url = f"http://127.0.0.1:{server.server_port}/v1"
                Thread(target=server.serve_forever, daemon=True).start()
                try:
                    with patch.dict(run_model.__globals__, GATEWAY=url), patch.dict(os.environ, REVIEW_KEY="local"):
                        with self.assertRaises(RuntimeError):
                            assess("Check transport", inputs)
                finally:
                    server.shutdown()
            self.assertEqual(sent, [json.dumps(inputs, ensure_ascii=False)])

    def test_verifier_contracts_are_included_by_binding(self):
        # A real change to tools/verify without any contract name in its path.
        contracts = review["context"]("f12c5d0^", "f12c5d0")
        for path in ("evidence", "recovery_order", "visibility"):
            self.assertIn(f".ael/{path}.k", contracts)

    def test_contract_compaction_keeps_modified_contracts_and_fits_limit(self):
        compact = review["compact_contracts"]
        inputs = {
            "head": "head",
            "patch": "x" * 100,
            "modified_contracts": [".ael/evidence.k"],
            "contracts": {
                "docs/milestones.md": "m",
                ".ael/phase1.k": "p",
                ".ael/evidence.k": "base_evidence",
                ".ael/control.k": "c" * 1000,
            },
        }
        compacted, payload = compact(inputs, 500)
        self.assertLessEqual(len(payload.encode()), 500)
        self.assertEqual(compacted["contracts"]["docs/milestones.md"], "m")
        self.assertEqual(compacted["contracts"][".ael/phase1.k"], "p")
        self.assertEqual(compacted["contracts"][".ael/evidence.k"], "base_evidence")
        self.assertIn("read_source", compacted["contracts"][".ael/control.k"])

    def test_safety_block_falls_back_through_configured_models_only_on_safety_errors(self):
        assess = review["assess"]
        attempts = []

        def fake_run(model, effort, instructions, head, payload, base=None):
            attempts.append(model)
            if model in ("gpt-6.3-astra", "codex-auto-review"):
                raise RuntimeError("This content was flagged for possible cybersecurity risk.")
            return "success", "    No findings"

        with patch.dict(assess.__globals__, run_model=fake_run):
            verdict, summary = assess("Check fallback", {"head": "abc", "patch": "diff"})
        self.assertEqual(verdict, "success")
        self.assertEqual(attempts, ["gpt-6.3-astra", "codex-auto-review", "gpt-6.2-sol"])

        other_attempts = []

        def non_safety_error(model, effort, instructions, head, payload, base=None):
            other_attempts.append(model)
            raise RuntimeError("Upstream 502 Bad Gateway")

        with patch.dict(assess.__globals__, run_model=non_safety_error):
            with self.assertRaisesRegex(RuntimeError, "502 Bad Gateway"):
                assess("Check non-safety failure", {"head": "abc", "patch": "diff"})
        self.assertEqual(other_attempts, ["gpt-6.3-astra"])

    def test_lookup_is_bound_to_commit_and_path(self):
        lookup = review["lookup"]
        sha = review["git"]("rev-parse", "f12c5d0")
        head = review["git"]("rev-parse", "HEAD")
        self.assertIn("blood_test", lookup(sha, "read_source", "tools/verify"))
        self.assertIn("tools/verify:", lookup(sha, "search_source", "blood_test"))
        self.assertNotIn("pr_review", lookup(head, "read_source", ".ael/evidence.k", base=sha, revision="base"))
        long_file = lookup(head, "read_source", ".ael/control.k", offset=0)
        self.assertIn("pass offset=16000", long_file)
        tail = lookup(head, "read_source", ".ael/control.k", offset=16000)
        self.assertGreater(len(tail), 1000)
        with self.assertRaises(ValueError):
            lookup(sha, "read_source", "../.git/config")

    def test_lookups_are_bounded_per_review(self):
        handle = review["source_tools"](review["git"]("rev-parse", "f12c5d0"))
        params = {"tool": "read_source", "arguments": {"query": "tools/verify"}}
        with self.assertRaises(ValueError):
            handle("item/commandExecution/requestApproval", {})
        for _ in range(review["MAX_LOOKUPS"]):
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

    def test_incremental_overflow_reviews_the_full_patch_with_previous_findings(self):
        evaluate = review["evaluate"]
        inputs = dict(head="head", patch="current patch", requests=[{"number": 1}],
                      contracts={"docs/milestones.md": "base"}, integration=True)
        old = {"conclusion": "failure", "output": {"summary": "Prior blocker"}}
        previous = dict(inputs, previous="Prior blocker")
        delta = "変更"
        incremental = dict(previous, incremental=delta)
        size = len(json.dumps(incremental, ensure_ascii=False).encode())
        for limit, expected, kind in [(size, incremental, "Incremental review"),
                                      (size - 1, previous, "Full review")]:
            with self.subTest(limit=limit), patch.dict(
                evaluate.__globals__, MAX_INPUT_BYTES=limit,
                assess=lambda instructions, data, prebuilt_payload=None: (instructions, data)
            ):
                instructions, payload, label = evaluate("defect", inputs, old, False, "", delta)
                self.assertEqual(label, kind)
                self.assertEqual(payload, expected)
                self.assertIn("combined milestone", instructions)
                self.assertEqual("incremental patch" in instructions, expected is incremental)
                self.assertIn("unresolved blockers", instructions)

    def test_oversized_required_evidence_still_stops_review(self):
        evaluate = review["evaluate"]
        old = {"conclusion": "failure", "output": {"summary": "Prior blocker"}}
        with patch.dict(evaluate.__globals__, MAX_INPUT_BYTES=128):
            for change, dispute in [("x" * 128, ""), ("patch", "x" * 128)]:
                with self.assertRaisesRegex(ValueError, "Review input too large"):
                    evaluate("scope", {"head": "h", "patch": change}, old, bool(dispute), dispute, "delta")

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
