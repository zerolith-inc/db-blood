"""Run with nix develop .#review -c python3 -I .github/scripts/test_review.py from the repo root."""
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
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
        with self.assertRaisesRegex(ValueError, "Review input too large"):
            assess("Check char bound", {"head": "abc", "patch": "x" * 1_100_000})

    def test_app_server_preserves_patch_across_lookup_and_rejects_compaction(self):
        run_model = review["run_model"]
        head = review["git"]("rev-parse", "HEAD")
        model, effort = review["REVIEW_MODELS"][0]
        payload = "x" * 900_000

        def run_with_reported_tokens(input_tokens):
            kept_per_request = []

            class MockGateway(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_POST(self):
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    items = body.get("input", [])
                    turn_no = len(kept_per_request)
                    kept_per_request.append([
                        len(i["output"]) for i in items
                        if i.get("name") == "review_input" and isinstance(i.get("output"), str)
                    ])
                    if turn_no == 0:
                        item = {"type": "function_call", "id": "fc1", "call_id": "c1",
                                "name": "read_source", "arguments": json.dumps({"query": "README.md"})}
                    else:
                        item = {"type": "message", "id": f"m{turn_no}", "role": "assistant",
                                "content": [{"type": "output_text", "text": json.dumps({"findings": []})}]}
                    usage = {"input_tokens": input_tokens, "input_tokens_details": {"cached_tokens": 0},
                             "output_tokens": 10, "output_tokens_details": {"reasoning_tokens": 0},
                             "total_tokens": input_tokens + 10}
                    events = [
                        {"type": "response.created", "response": {"id": f"r{turn_no}"}},
                        {"type": "response.output_item.done", "output_index": 0, "item": item},
                        {"type": "response.completed", "response": {"id": f"r{turn_no}", "usage": usage}},
                    ]
                    stream = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(stream)))
                    self.end_headers()
                    self.wfile.write(stream)

            with ThreadingHTTPServer(("127.0.0.1", 0), MockGateway) as server:
                url = f"http://127.0.0.1:{server.server_port}/v1"
                Thread(target=server.serve_forever, daemon=True).start()
                try:
                    with patch.dict(run_model.__globals__, GATEWAY=url), patch.dict(os.environ, REVIEW_KEY="local"):
                        result = run_model(model, effort, "Check lookup retention", head, payload, head)
                finally:
                    server.shutdown()
            return result, kept_per_request

        verdict, kept = run_with_reported_tokens(270_000)
        self.assertEqual(verdict[0], "success")
        self.assertEqual(kept, [[len(payload)], [len(payload)]])
        with self.assertRaisesRegex(ValueError, "Review context compacted"):
            run_with_reported_tokens(860_000)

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
            raise RuntimeError("Upstream 502 Bad Gateway: cybersecurity proxy unavailable")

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

        base_only = review["source_tools"](
            review["git"]("rev-parse", "HEAD"),
            review["git"]("rev-parse", "f12c5d0"),
            max_lookups=2,
            allow_head=False,
        )
        self.assertFalse(
            base_only("item/tool/call", {"tool": "read_source", "arguments": {"query": "tools/verify", "revision": "head"}})["success"]
        )
        self.assertTrue(base_only("item/tool/call", params)["success"])
        self.assertFalse(base_only("item/tool/call", params)["success"])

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
                self.assertEqual("Only raise a new block" in instructions, expected is incremental)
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

    def test_design_role_is_advisory_neutral_and_reusable(self):
        finding = dict(location="pkg/executor/session.blood:10",
                       impact="[cost] 64-const Bind+Execute copies Statement 4x",
                       evidence="conditional let rebinds owned AST")
        verdict, summary = review["report"]({"findings": [dict(finding, severity="block")]}, advisory=True)
        self.assertEqual(verdict, "neutral")
        self.assertIn("[note] pkg/executor/session.blood:10", summary)
        self.assertNotIn("[block]", summary)

        run = {"app": {"slug": "github-actions"}, "name": "review/design",
               "conclusion": "neutral", "external_id": "12:policy:tree",
               "output": {"summary": summary}}
        self.assertIsNotNone(review["prior"]([run], "review/design", "12:policy:"))
        reused = review["evaluate"]("design", {}, run, True, "", None)
        self.assertEqual(reused, ("neutral", summary, "Reused identical review"))

        captured = {}

        def fake_assess(instructions, data, prebuilt_payload=None):
            captured["instructions"] = instructions
            captured["advisory"] = data.get("advisory")
            return "neutral", summary

        with patch.dict(review["evaluate"].__globals__, assess=fake_assess):
            out = review["evaluate"]("design", {"head": "h", "patch": "p"}, None, False, "", None)
        self.assertEqual(out, ("neutral", summary, "Full review"))
        self.assertTrue(captured["advisory"])
        self.assertIn("Bound cumulative complexity", captured["instructions"])

    def test_tooling_only_calibration_and_engine_fail_closed(self):
        is_tooling_only = review["is_tooling_only"]
        self.assertTrue(is_tooling_only([".github/scripts/review.py", ".ael/ael.pins"]))
        self.assertTrue(is_tooling_only(["tools/evidence", "formal/postgres/harness/sql.py", "docs/preflight.md"]))
        self.assertTrue(is_tooling_only(["formal/perf_fuzz.py", "formal/test_perf_scaling.py"]))
        self.assertTrue(is_tooling_only([".agents/skills/db-design/SKILL.md", "README.md"]))
        for engine_files in (
            [],
            [""],
            ["pkg/executor/sql.blood"],
            ["pkg/executor/sql.blood", ".github/scripts/review.py"],
            ["main.blood"],
            [".ael/phase1.k"],
            ["tools/build.nix"],
            ["tools/probe.c"],
            [".github/scripts/helper.c"],
            ["formal/wake.py"],
            ["formal/postgres/tx_probe.py"],
            ["formal/Replay.tla"],
            ["formal/BranchScope.lean"],
            ["formal/admission_send.c"],
            ["flake.nix"],
            ["nix/blood.nix"],
            ["docs/blood-transition.patch"],
            ["verification/rust/crates/verification/src/lib.rs"],
        ):
            self.assertFalse(is_tooling_only(engine_files), engine_files)

        captured = {}

        def fake_assess(instructions, data, prebuilt_payload=None):
            captured["instructions"] = instructions
            return "success", "    No findings"

        with patch.dict(review["evaluate"].__globals__, assess=fake_assess):
            review["evaluate"]("defect", {"head": "h", "patch": "p", "tooling_only": True}, None, False, "", None)
            self.assertIn("internal tooling, CI, verification harnesses or docs only", captured["instructions"])
            review["evaluate"]("scope", {"head": "h", "patch": "p", "tooling_only": True}, None, False, "", None)
            self.assertIn("missing required deliverables or clear scope creep", captured["instructions"])
            review["evaluate"]("defect", {"head": "h", "patch": "p"}, None, False, "", None)
            self.assertNotIn("internal tooling, CI, verification harnesses or docs only", captured["instructions"])


if __name__ == "__main__":
    unittest.main()
