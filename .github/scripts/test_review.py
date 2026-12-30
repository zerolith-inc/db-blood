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

    def test_base_advance_reuses_orthogonal_review_and_scopes_overlapping_delta(self):
        import hashlib
        import subprocess
        import tempfile
        from pathlib import Path

        carryover_plan = review["carryover_plan"]
        parse_prior_run = review["parse_prior_run"]

        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp, "origin")
            origin.mkdir()

            def g(*args, repo_dir=origin):
                return subprocess.check_output(["git", "-C", str(repo_dir), *args], text=True).strip()

            g("init", "-q", "-b", "main")
            g("config", "user.email", "test@example.com")
            g("config", "user.name", "Test")
            (origin / ".ael").mkdir()
            (origin / "docs").mkdir()
            (origin / "docs/milestones.md").write_text("# Milestones\n", encoding="utf-8")
            (origin / ".ael/phase1.k").write_text("import ael\n", encoding="utf-8")
            (origin / ".ael/ael.pins").write_text(json.dumps({
                "entities": {
                    "inv.a": {"verifier_files": {"pkg/alpha/a_tests.blood": {"content_hash": "111"}}},
                    "inv.b": {"verifier_files": {"pkg/beta/b_tests.blood": {"content_hash": "222"}}},
                }
            }, indent=2) + "\n", encoding="utf-8")
            (origin / "package.blood").write_text(
                'Package { name: "zerolith", deps: [Dep { name: "alpha" }, Dep { name: "beta" }, '
                'Dep { name: "gamma" }, Dep { name: "delta_pkg" }] }\n',
                encoding="utf-8",
            )
            # Multi-hop chain: delta_pkg -> gamma -> alpha; beta is independent.
            pkg_specs = [
                ("alpha", ""),
                ("beta", ""),
                ("gamma", 'deps: [Dep { name: "alpha" }]'),
                ("delta_pkg", 'deps: [Dep { name: "gamma" }]'),
            ]
            for pkg, deps in pkg_specs:
                (origin / "pkg" / pkg).mkdir(parents=True)
                (origin / "pkg" / pkg / "package.blood").write_text(
                    f'Package {{ name: "{pkg}"{", " + deps if deps else ""} }}\n', encoding="utf-8",
                )
                (origin / "pkg" / pkg / "lib.blood").write_text(f"pub fn {pkg}_fn() -> u64 {{ 1 }}\n", encoding="utf-8")
            g("add", ".")
            g("commit", "-q", "-m", "base")
            old_base = g("rev-parse", "HEAD")

            # PR branch modifies pkg/alpha and updates inv.a pin hash.
            g("checkout", "-q", "-b", "pr", old_base)
            (origin / "pkg/alpha/lib.blood").write_text("pub fn alpha_fn() -> u64 { 2 }\n", encoding="utf-8")
            (origin / ".ael/ael.pins").write_text(json.dumps({
                "entities": {
                    "inv.a": {"verifier_files": {"pkg/alpha/a_tests.blood": {"content_hash": "111_new"}}},
                    "inv.b": {"verifier_files": {"pkg/beta/b_tests.blood": {"content_hash": "222"}}},
                }
            }, indent=2) + "\n", encoding="utf-8")
            g("commit", "-q", "-am", "pr alpha")
            before = g("rev-parse", "HEAD")
            before_tree = g("rev-parse", "HEAD^{tree}")

            # 1) Orthogonal advance on main (pkg/beta + inv.b pin hash).
            g("checkout", "-q", "main")
            (origin / "pkg/beta/lib.blood").write_text("pub fn beta_fn() -> u64 { 9 }\n", encoding="utf-8")
            (origin / ".ael/ael.pins").write_text(json.dumps({
                "entities": {
                    "inv.a": {"verifier_files": {"pkg/alpha/a_tests.blood": {"content_hash": "111"}}},
                    "inv.b": {"verifier_files": {"pkg/beta/b_tests.blood": {"content_hash": "222_main"}}},
                }
            }, indent=2) + "\n", encoding="utf-8")
            g("commit", "-q", "-am", "main beta")
            base_orth = g("rev-parse", "HEAD")

            # Force-push / rewrite PR branch onto base_orth so `before` is unreachable from refs/heads/*!
            g("checkout", "-q", "-B", "pr", base_orth)
            (origin / "pkg/alpha/lib.blood").write_text("pub fn alpha_fn() -> u64 { 2 }\n", encoding="utf-8")
            (origin / ".ael/ael.pins").write_text(json.dumps({
                "entities": {
                    "inv.a": {"verifier_files": {"pkg/alpha/a_tests.blood": {"content_hash": "111_new"}}},
                    "inv.b": {"verifier_files": {"pkg/beta/b_tests.blood": {"content_hash": "222_main"}}},
                }
            }, indent=2) + "\n", encoding="utf-8")
            g("commit", "-q", "-am", "pr alpha rebased")
            head_orth = g("rev-parse", "HEAD")

            # Clone via file:// transport so pack transfer omits unreachable force-pushed `before`!
            clone = Path(tmp, "clone")
            g("config", "uploadpack.allowAnySHA1InWant", "true", repo_dir=origin)
            subprocess.run(["git", "clone", "-q", f"file://{origin}", str(clone)], check=True)
            g("fetch", "-q", "origin", "refs/heads/pr:refs/remotes/origin/pr", repo_dir=clone)
            g("checkout", "-q", "main", repo_dir=clone)
            self.assertNotEqual(
                subprocess.run(["git", "-C", str(clone), "cat-file", "-e", f"{before}^{{commit}}"], capture_output=True).returncode,
                0,
            )

            # Exercise full main() end-to-end in the fresh clone: must fetch `before`, compute plan once,
            # and reuse all 3 roles with 0 LLM calls.
            issues = [{"number": 188, "title": "Spec", "body": "Body"}]
            resolved_review_file = str(Path(review["__file__"]).resolve())
            script_bytes = Path(resolved_review_file).read_bytes() + review["DESIGN_SKILL"].read_bytes()
            rule_policy = hashlib.sha256(script_bytes + json.dumps([issues, "review"]).encode()).hexdigest()
            prior_runs = [
                {
                    "app": {"slug": "github-actions"},
                    "name": f"review/{role} · PR #42",
                    "conclusion": "neutral" if role == "design" else "success",
                    "external_id": f"42:{rule_policy}:{old_base}:{before_tree}",
                    "output": {"summary": f"    Prior {role} ok"},
                }
                for role in review["ROLES"]
            ]
            patched_Titles = []
            graph_calls = []
            orig_graph = review["blood_dependency_graph"]

            def counting_graph(revs):
                graph_calls.append(revs)
                return orig_graph(revs)

            def fake_request(url, data=None, method=None):
                if url.endswith("/pulls/42"):
                    return {
                        "state": "open",
                        "merged": False,
                        "head": {"sha": head_orth, "repo": {"full_name": review["REPO"]}},
                        "base": {"sha": base_orth},
                    }
                if "/commits/" in url and url.endswith("/check-runs?per_page=100"):
                    return {"check_runs": prior_runs}
                if url.endswith("/check-runs") and method is None:
                    return {"id": len(patched_Titles) + 1}
                if "/check-runs/" in url and method == "PATCH":
                    patched_Titles.append((data["conclusion"], data["output"]["title"], data["output"]["summary"]))
                    return {}
                raise AssertionError(f"unexpected API request: {url} {method}")

            def fail_assess(*args, **kwargs):
                raise AssertionError("assess() must not be called on orthogonal base advance")

            orig_cwd = os.getcwd()
            os.chdir(clone)
            try:
                with (
                    patch.dict(os.environ, {"PR": "42", "BEFORE": before, "EXPECTED_HEAD": head_orth,
                                            "GITHUB_RUN_ID": "1", "GH_TOKEN": ""}),
                    patch.dict(review["main"].__globals__, __file__=resolved_review_file, request=fake_request,
                               linked_requests=lambda _: issues, blood_dependency_graph=counting_graph),
                    patch.dict(review["evaluate"].__globals__, assess=fail_assess),
                ):
                    review["main"]()
            finally:
                os.chdir(orig_cwd)

            self.assertEqual(len(patched_Titles), 3)
            self.assertTrue(all("Reused identical review" in title for _, title, _ in patched_Titles))
            self.assertEqual(len(graph_calls), 1)

            # 2) Multi-hop transitive dependent advance on main: delta_pkg -> gamma -> alpha (2 hops!).
            g("checkout", "-q", "main")
            (origin / "pkg/delta_pkg/lib.blood").write_text("pub fn delta_fn() -> u64 { 42 }\n", encoding="utf-8")
            g("commit", "-q", "-am", "main delta_pkg")
            base_dep = g("rev-parse", "HEAD")

            g("checkout", "-q", "pr")
            g("merge", "-q", "--no-edit", "main")
            head_dep = g("rev-parse", "HEAD")

            os.chdir(origin)
            try:
                matched, parsed_base, parsed_tree = parse_prior_run(
                    prior_runs, "review/defect · PR #42", f"42:{rule_policy}:",
                )
                self.assertIsNotNone(matched)
                self.assertEqual((parsed_base, parsed_tree), (old_base, before_tree))

                dep_files = review["changed_paths"](base_dep, head_dep)
                dep_inputs = {
                    "contracts": review["context"](base_dep, head_dep, dep_files),
                    "patch": review["diff"](base_dep, head_dep),
                    "integration": False,
                }
                keep2, same2, delta2 = carryover_plan(
                    old_base, before_tree, before, base_dep, head_dep, dep_inputs, dep_files, "",
                )
                self.assertTrue(keep2)
                self.assertFalse(same2)
                self.assertIn("pkg/delta_pkg/lib.blood", delta2)
                self.assertNotIn("pkg/beta/lib.blood", delta2)

                # Non-ancestor old_base must fall back to full review (keep_old=False).
                keep3, same3, _ = carryover_plan(
                    head_orth, before_tree, before, base_dep, head_dep, dep_inputs, dep_files, "",
                )
                self.assertFalse(keep3)
                self.assertFalse(same3)
            finally:
                os.chdir(orig_cwd)

    def test_merge_ael_pins_driver_structural_and_fail_closed(self):
        import tempfile
        from pathlib import Path

        driver = runpy.run_path("tools/merge-ael-pins")
        merge_json_pins = driver["merge_json_pins"]

        base_doc = {
            "entities": {
                "inv.one": {
                    "verifier_files": {
                        "pkg/a_tests.blood": {"content_hash": "h1"},
                        "pkg/shared_tests.blood": {"content_hash": "hs0"},
                    }
                }
            }
        }
        ours_doc = {
            "entities": {
                "inv.one": {
                    "verifier_files": {
                        "pkg/a_tests.blood": {"content_hash": "h1_ours"},
                        "pkg/ours_new_tests.blood": {"content_hash": "ho"},
                        "pkg/shared_tests.blood": {"content_hash": "hs0"},
                    }
                }
            }
        }
        theirs_doc = {
            "entities": {
                "inv.one": {
                    "verifier_files": {
                        "pkg/a_tests.blood": {"content_hash": "h1"},
                        "pkg/shared_tests.blood": {"content_hash": "hs_theirs"},
                        "pkg/theirs_new_tests.blood": {"content_hash": "ht"},
                    }
                }
            }
        }
        merged, conflicts, has_entity_changes = merge_json_pins(base_doc, ours_doc, theirs_doc)
        self.assertEqual(conflicts, [])
        self.assertFalse(has_entity_changes)
        self.assertEqual(merged["entities"]["inv.one"]["verifier_files"], {
            "pkg/a_tests.blood": {"content_hash": "h1_ours"},
            "pkg/ours_new_tests.blood": {"content_hash": "ho"},
            "pkg/shared_tests.blood": {"content_hash": "hs_theirs"},
            "pkg/theirs_new_tests.blood": {"content_hash": "ht"},
        })

        # Conflicting edits to the same verifier file OR entity additions without matching git commits fail closed.
        theirs_collide = {
            "entities": {
                "inv.one": {
                    "verifier_files": {
                        "pkg/a_tests.blood": {"content_hash": "h1_theirs"},
                        "pkg/shared_tests.blood": {"content_hash": "hs0"},
                    }
                }
            }
        }
        ours_added_entity = {
            "entities": {
                **ours_doc["entities"],
                "inv.ours_only": {"verifier_files": {"pkg/extra_tests.blood": {"content_hash": "hx"}}},
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            bf, of, tf = Path(tmp, "base"), Path(tmp, "ours"), Path(tmp, "theirs")
            bf.write_text(json.dumps(base_doc), encoding="utf-8")
            of.write_text(json.dumps(ours_doc), encoding="utf-8")
            tf.write_text(json.dumps(theirs_doc), encoding="utf-8")
            self.assertEqual(driver["main"]([str(bf), str(of), str(tf), ".ael/ael.pins"]), 0)
            self.assertEqual(json.loads(of.read_text(encoding="utf-8")), merged)

            of.write_text(json.dumps(ours_doc), encoding="utf-8")
            tf.write_text(json.dumps(theirs_collide), encoding="utf-8")
            self.assertEqual(driver["main"]([str(bf), str(of), str(tf), ".ael/ael.pins"]), 1)

            of.write_text(json.dumps(ours_added_entity), encoding="utf-8")
            tf.write_text(json.dumps(theirs_doc), encoding="utf-8")
            self.assertEqual(driver["main"]([str(bf), str(of), str(tf), ".ael/ael.pins"]), 1)

    def test_merge_ael_pins_git_merge_and_rebase_recomputes_or_fails_closed(self):
        import hashlib
        import subprocess
        import tempfile
        from pathlib import Path

        driver_path = Path("tools/merge-ael-pins").resolve()
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "fakebin")
            bin_dir.mkdir()
            fake_ael = bin_dir / "ael"
            fake_ael.write_text(
                "#!/usr/bin/env python3\n"
                "import hashlib, json, sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "cmd = args[0]\n"
                "root = Path(args[args.index('--root') + 1]) if '--root' in args else Path('.')\n"
                "spec = (root / '.ael/spec.k').read_text(encoding='utf-8')\n"
                "if '<<<<<<<' in spec:\n"
                "    sys.exit(1)\n"
                "vpath = 'pkg/shared_tests.blood'\n"
                "vbytes = (root / vpath).read_bytes()\n"
                "h = hashlib.sha256(vbytes).hexdigest()\n"
                "pins_path = root / '.ael/ael.pins'\n"
                "doc = {'entities': {'inv.shared': {'verifier_files': {vpath: {'content_hash': h}}}}}\n"
                "if cmd == 'pin':\n"
                "    pins_path.write_text(json.dumps(doc, indent=2) + '\\n', encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "if cmd == 'check':\n"
                "    cur = json.loads(pins_path.read_text(encoding='utf-8'))\n"
                "    sys.exit(0 if cur == doc else 1)\n"
                "sys.exit(2)\n",
                encoding="utf-8",
            )
            fake_ael.chmod(0o755)

            repo = Path(tmp, "repo")
            repo.mkdir()
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")

            def g(*args, check=True):
                return subprocess.run(
                    ["git", "-C", str(repo), *args],
                    check=check,
                    capture_output=True,
                    text=True,
                    env=env,
                )

            g("init", "-q", "-b", "main")
            g("config", "user.email", "test@example.com")
            g("config", "user.name", "Test")
            g("config", "merge.ael-pins.driver", f"{driver_path} %O %A %B %P")
            (repo / ".gitattributes").write_text(".ael/ael.pins merge=ael-pins\n", encoding="utf-8")
            (repo / ".ael").mkdir()
            (repo / "pkg").mkdir()
            (repo / ".ael/spec.k").write_text('import ael\nstatement = "base"\n', encoding="utf-8")
            base_lines = [f"line {i}\n" for i in range(10)]
            (repo / "pkg/shared_tests.blood").write_text("".join(base_lines), encoding="utf-8")
            subprocess.run([str(fake_ael), "pin", "--root", str(repo)], check=True, env=env)
            g("add", ".")
            g("commit", "-q", "-m", "base")
            base_sha = g("rev-parse", "HEAD").stdout.strip()

            # Branch feat edits top of shared_tests.blood; main edits bottom (clean text auto-merge, colliding pin hash).
            g("checkout", "-q", "-b", "feat", base_sha)
            feat_lines = ["line 0 feat\n", *base_lines[1:]]
            (repo / "pkg/shared_tests.blood").write_text("".join(feat_lines), encoding="utf-8")
            subprocess.run([str(fake_ael), "pin", "--root", str(repo)], check=True, env=env)
            g("commit", "-q", "-am", "feat top edit")
            feat_sha = g("rev-parse", "HEAD").stdout.strip()

            g("checkout", "-q", "main")
            main_lines = [*base_lines[:-1], "line 9 main\n"]
            (repo / "pkg/shared_tests.blood").write_text("".join(main_lines), encoding="utf-8")
            subprocess.run([str(fake_ael), "pin", "--root", str(repo)], check=True, env=env)
            g("commit", "-q", "-am", "main bottom edit")
            main_sha = g("rev-parse", "HEAD").stdout.strip()

            expected_bytes = "".join(["line 0 feat\n", *base_lines[1:-1], "line 9 main\n"]).encode("utf-8")
            expected_hash = hashlib.sha256(expected_bytes).hexdigest()

            # 1) Clean git merge recomputes the combined file hash!
            g("checkout", "-q", "-b", "merge-clean", main_sha)
            mg_clean = g("merge", "--no-edit", feat_sha, check=False)
            self.assertEqual(mg_clean.returncode, 0, mg_clean.stderr)
            pins_merged = json.loads((repo / ".ael/ael.pins").read_text(encoding="utf-8"))
            self.assertEqual(
                pins_merged["entities"]["inv.shared"]["verifier_files"]["pkg/shared_tests.blood"]["content_hash"],
                expected_hash,
            )

            # 2) Clean git rebase recomputes the combined file hash!
            g("checkout", "-q", "feat")
            rb = g("rebase", "main", check=False)
            self.assertEqual(rb.returncode, 0, rb.stderr)
            pins_rebased = json.loads((repo / ".ael/ael.pins").read_text(encoding="utf-8"))
            self.assertEqual(
                pins_rebased["entities"]["inv.shared"]["verifier_files"]["pkg/shared_tests.blood"]["content_hash"],
                expected_hash,
            )

            # 3) Two-commit incoming branch where commit 1 edits .ael/spec.k without changing pins and
            # commit 2 changes pins MUST use true merge-base and fail closed on conflicting .ael/spec.k!
            g("checkout", "-q", "-b", "spec-ours", base_sha)
            (repo / ".ael/spec.k").write_text('import ael\nstatement = "ours"\n', encoding="utf-8")
            (repo / "pkg/shared_tests.blood").write_text("".join(main_lines), encoding="utf-8")
            subprocess.run([str(fake_ael), "pin", "--root", str(repo)], check=True, env=env)
            g("commit", "-q", "-am", "ours spec and pin")

            g("checkout", "-q", "-b", "spec-theirs", base_sha)
            (repo / ".ael/spec.k").write_text('import ael\nstatement = "theirs"\n', encoding="utf-8")
            g("commit", "-q", "-am", "theirs spec without pin change")
            (repo / "pkg/shared_tests.blood").write_text("".join(feat_lines), encoding="utf-8")
            subprocess.run([str(fake_ael), "pin", "--root", str(repo)], check=True, env=env)
            g("commit", "-q", "-am", "theirs pin change")

            g("checkout", "-q", "spec-ours")
            mg_spec = g("merge", "--no-edit", "spec-theirs", check=False)
            self.assertNotEqual(mg_spec.returncode, 0)
            unmerged_spec = g("diff", "--name-only", "--diff-filter=U").stdout.splitlines()
            self.assertIn(".ael/spec.k", unmerged_spec)
            self.assertIn(".ael/ael.pins", unmerged_spec)
            g("merge", "--abort")

            # 4) True line conflict inside pinned verifier file MUST fail closed (never pin conflict markers).
            g("checkout", "-q", "-b", "conflict-branch", base_sha)
            bad_lines = [*base_lines[:-1], "line 9 conflicting\n"]
            (repo / "pkg/shared_tests.blood").write_text("".join(bad_lines), encoding="utf-8")
            subprocess.run([str(fake_ael), "pin", "--root", str(repo)], check=True, env=env)
            g("commit", "-q", "-am", "conflicting bottom edit")

            mg = g("merge", "main", check=False)
            self.assertNotEqual(mg.returncode, 0)
            unmerged = g("diff", "--name-only", "--diff-filter=U").stdout.splitlines()
            self.assertIn("pkg/shared_tests.blood", unmerged)
            self.assertIn(".ael/ael.pins", unmerged)


if __name__ == "__main__":
    unittest.main()
