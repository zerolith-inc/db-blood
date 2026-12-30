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
        import urllib.error
        from pathlib import Path

        def pdoc(ents):
            return {"entities": {e: {"verifier_files": {p: {"content_hash": h} for p, h in vf.items()}} for e, vf in ents.items()}}

        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp, "origin")
            origin.mkdir()

            def g(*args, repo_dir=origin):
                return subprocess.check_output(["git", "-C", str(repo_dir), *args], text=True).strip()

            def write_pins(ha, hb):
                (origin / ".ael/ael.pins").write_text(
                    json.dumps(pdoc({"inv.a": {"pkg/alpha/a_tests.blood": ha}, "inv.b": {"pkg/beta/b_tests.blood": hb}}), indent=2) + "\n",
                    encoding="utf-8",
                )

            g("init", "-q", "-b", "main")
            g("config", "user.email", "test@example.com")
            g("config", "user.name", "Test")
            for sub in (".ael", "docs", "formal/postgres/harness", "verification/rust/sqlx", "tools"):
                (origin / sub).mkdir(parents=True)
            for rel, body in (
                ("docs/milestones.md", "# Milestones\n"),
                (".ael/phase1.k", "import ael\n"),
                ("formal/local_process.py", "CLIENT = 1\n"),
                ("formal/local_workspace.py", "WS = 1\n"),
                ("formal/postgres/harness/local.py", "HARNESS = 1\n"),
                ("verification/rust/sqlx/compare.py", "SQLX = 1\n"),
                ("tools/verify", "#!/usr/bin/env bash\n"),
                ("package.blood", 'Package { name: "zerolith", deps: [Dep { name: "alpha" }, Dep { name: "beta" }, '
                                  'Dep { name: "gamma" }, Dep { name: "delta_pkg" }] }\n'),
            ):
                (origin / rel).write_text(body, encoding="utf-8")
            write_pins("111", "222")
            for pkg, deps in (
                ("alpha", ""), ("beta", ""), ("gamma", 'deps: [Dep { name: "alpha" }]'),
                ("delta_pkg", 'deps: [Dep { name: "gamma" }]'), ("isolated", ""),
            ):
                (origin / "pkg" / pkg).mkdir(parents=True)
                (origin / "pkg" / pkg / "package.blood").write_text(
                    f'Package {{ name: "{pkg}"{", " + deps if deps else ""} }}\n', encoding="utf-8")
                (origin / "pkg" / pkg / "lib.blood").write_text(f"pub fn {pkg}_fn() -> u64 {{ 1 }}\n", encoding="utf-8")
            g("add", ".")
            g("commit", "-q", "-m", "base")
            old_base = g("rev-parse", "HEAD")

            g("checkout", "-q", "-b", "pr", old_base)
            (origin / "pkg/alpha/lib.blood").write_text("pub fn alpha_fn() -> u64 { 2 }\n", encoding="utf-8")
            write_pins("111_new", "222")
            g("commit", "-q", "-am", "pr alpha")
            before, before_tree = g("rev-parse", "HEAD"), g("rev-parse", "HEAD^{tree}")

            # 1) Orthogonal advance on main (pkg/beta + inv.b pin hash) + force-pushed rebase onto base_orth.
            g("checkout", "-q", "main")
            (origin / "pkg/beta/lib.blood").write_text("pub fn beta_fn() -> u64 { 9 }\n", encoding="utf-8")
            write_pins("111", "222_main")
            g("commit", "-q", "-am", "main beta")
            base_orth = g("rev-parse", "HEAD")

            g("checkout", "-q", "-B", "pr", base_orth)
            (origin / "pkg/alpha/lib.blood").write_text("pub fn alpha_fn() -> u64 { 2 }\n", encoding="utf-8")
            write_pins("111_new", "222_main")
            g("commit", "-q", "-am", "pr alpha rebased")
            head_orth = g("rev-parse", "HEAD")

            clone = Path(tmp, "clone")
            g("config", "uploadpack.allowAnySHA1InWant", "true", repo_dir=origin)
            subprocess.run(["git", "clone", "-q", f"file://{origin}", str(clone)], check=True)
            g("fetch", "-q", "origin", "refs/heads/pr:refs/remotes/origin/pr", repo_dir=clone)
            g("checkout", "-q", "main", repo_dir=clone)
            self.assertNotEqual(
                subprocess.run(["git", "-C", str(clone), "cat-file", "-e", f"{before}^{{commit}}"], capture_output=True).returncode, 0)

            issues = [{"number": 188, "title": "Spec", "body": "Body"}]
            resolved_review_file = str(Path(review["__file__"]).resolve())
            script_bytes = Path(resolved_review_file).read_bytes() + review["DESIGN_SKILL"].read_bytes()
            rule_policy = hashlib.sha256(script_bytes + json.dumps([issues, "review"]).encode()).hexdigest()

            def runs_at(b_sha, t_sha):
                return [
                    {"app": {"slug": "github-actions"}, "name": f"review/{role} · PR #42",
                     "conclusion": "neutral" if role == "design" else "success",
                     "external_id": f"42:{rule_policy}:{b_sha}:{t_sha}",
                     "output": {"summary": f"    Prior {role} ok"}}
                    for role in review["ROLES"]
                ]

            def run_main_case(cwd_path, base_sha, head_sha, before_sha, check_runs, assess_fn, *, check_runs_exc=None):
                patched, graph_calls = [], []
                orig_graph = review["blood_dependency_graph"]

                def fake_request(url, data=None, method=None):
                    if url.endswith("/pulls/42"):
                        return {"state": "open", "merged": False, "base": {"sha": base_sha},
                                "head": {"sha": head_sha, "repo": {"full_name": review["REPO"]}}}
                    if "/commits/" in url and url.endswith("/check-runs?per_page=100"):
                        if check_runs_exc is not None:
                            raise check_runs_exc(url)
                        return {"check_runs": check_runs}
                    if url.endswith("/check-runs") and method is None:
                        return {"id": len(patched) + 1}
                    if "/check-runs/" in url and method == "PATCH":
                        patched.append((data["conclusion"], data["output"]["title"], data["output"]["summary"]))
                        return {}
                    raise AssertionError(f"unexpected API request: {url} {method}")

                orig_cwd = os.getcwd()
                os.chdir(cwd_path)
                try:
                    with (
                        patch.dict(os.environ, {"PR": "42", "BEFORE": before_sha, "EXPECTED_HEAD": head_sha,
                                                "GITHUB_RUN_ID": "1", "GH_TOKEN": ""}),
                        patch.dict(review["main"].__globals__, __file__=resolved_review_file, request=fake_request,
                                   linked_requests=lambda _: issues,
                                   blood_dependency_graph=lambda revs: (graph_calls.append(revs) or orig_graph(revs))),
                        patch.dict(review["evaluate"].__globals__, assess=assess_fn),
                    ):
                        review["main"]()
                finally:
                    os.chdir(orig_cwd)
                return patched, graph_calls

            # 1a) Force-push with NO eligible prior verdict must NOT fetch missing `before`.
            patched_empty, _ = run_main_case(clone, base_orth, head_orth, before, [], lambda *a, **k: ("success", "    No findings"))
            self.assertEqual(len(patched_empty), 3)
            self.assertTrue(all("Full review" in title for _, title, _ in patched_empty))
            self.assertNotEqual(
                subprocess.run(["git", "-C", str(clone), "cat-file", "-e", f"{before}^{{commit}}"], capture_output=True).returncode, 0)

            # 1b) Force-pushed rebase with matching prior verdict fetches `before`, computes plan once, and reuses all 3 roles!
            prior_runs = runs_at(old_base, before_tree)
            patched_orth, graph_calls = run_main_case(
                clone, base_orth, head_orth, before, prior_runs,
                lambda *a, **k: (_ for _ in ()).throw(AssertionError("assess() must not run on orthogonal advance")),
            )
            self.assertEqual(len(patched_orth), 3)
            self.assertTrue(all("Reused identical review" in title for _, title, _ in patched_orth))
            self.assertEqual(len(graph_calls), 1)

            # 2) Multi-hop transitive dependent advance: delta_pkg -> gamma -> alpha (2 hops).
            g("checkout", "-q", "main")
            (origin / "pkg/delta_pkg/lib.blood").write_text("pub fn delta_fn() -> u64 { 42 }\n", encoding="utf-8")
            g("commit", "-q", "-am", "main delta_pkg")
            base_dep = g("rev-parse", "HEAD")
            g("checkout", "-q", "pr")
            g("merge", "-q", "--no-edit", "main")
            head_dep = g("rev-parse", "HEAD")

            dep_payloads = []
            patched_dep, dep_graphs = run_main_case(
                origin, base_dep, head_dep, before, prior_runs,
                lambda inst, data, prebuilt_payload=None: (dep_payloads.append(dict(data)) or ("success", "    No findings")),
            )
            self.assertTrue(all("Incremental review" in title for _, title, _ in patched_dep))
            self.assertEqual(len(dep_graphs), 1)
            for payload in dep_payloads:
                self.assertIn("Prior ", payload["previous"])
                self.assertIn("pkg/delta_pkg/lib.blood", payload["incremental"])
                self.assertNotIn("pkg/beta/lib.blood", payload["incremental"])

            # 3) Missing AND non-ancestor old_base fallback -> Full review without crashing.
            for bad_old_base in ("e" * 40, head_orth):
                fb_payloads = []
                patched_fb, _ = run_main_case(
                    origin, base_dep, head_dep, before, runs_at(bad_old_base, before_tree),
                    lambda inst, data, prebuilt_payload=None: (fb_payloads.append(dict(data)) or ("success", "    No findings")),
                )
                self.assertTrue(all("Full review" in title for _, title, _ in patched_fb))
                self.assertTrue(all("previous" not in p for p in fb_payloads))

            # 4) Sibling formal/ advance AND same-tree empty base advance on GLOBAL tools/verify MUST run Incremental review.
            g("checkout", "-q", "-b", "formal-pr", base_dep)
            (origin / "formal/local_workspace.py").write_text("WS = 2\n", encoding="utf-8")
            g("commit", "-q", "-am", "formal ws")
            formal_before, formal_before_tree = g("rev-parse", "HEAD"), g("rev-parse", "HEAD^{tree}")
            g("checkout", "-q", "main")
            (origin / "formal/local_process.py").write_text("CLIENT = 2\n", encoding="utf-8")
            g("commit", "-q", "-am", "formal client")
            base_formal = g("rev-parse", "HEAD")
            g("checkout", "-q", "formal-pr")
            g("merge", "-q", "--no-edit", "main")
            head_formal = g("rev-parse", "HEAD")
            formal_payloads = []
            patched_formal, _ = run_main_case(
                origin, base_formal, head_formal, formal_before, runs_at(base_dep, formal_before_tree),
                lambda inst, data, prebuilt_payload=None: (formal_payloads.append(dict(data)) or ("success", "    No findings")),
            )
            self.assertTrue(all("Incremental review" in title for _, title, _ in patched_formal))
            self.assertTrue(all("formal/local_process.py" in p["incremental"] for p in formal_payloads))

            g("checkout", "-q", "main")
            g("commit", "-q", "--allow-empty", "-m", "empty base advance")
            base_same_tree = g("rev-parse", "HEAD")
            g("checkout", "-q", "-b", "tools-pr", base_formal)
            (origin / "tools/verify").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
            g("commit", "-q", "-am", "edit tools/verify")
            tools_before, tools_before_tree = g("rev-parse", "HEAD"), g("rev-parse", "HEAD^{tree}")
            g("checkout", "-q", "-b", "tools-pr-rebased", base_same_tree)
            (origin / "tools/verify").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
            g("commit", "-q", "-am", "edit tools/verify rebased")
            tools_head = g("rev-parse", "HEAD")
            patched_tools, _ = run_main_case(
                origin, base_same_tree, tools_head, tools_before, runs_at(base_formal, tools_before_tree),
                lambda *a, **k: ("success", "    No findings"),
            )
            self.assertTrue(all("Incremental review" in title for _, title, _ in patched_tools))

            # 5) verification/rust PR vs transitive Blood pkg/alpha (verification:rust -> formal -> pkg:zerolith -> pkg:alpha)
            # + multi-file formal/ advance includes pkg/alpha & formal/*, excludes pkg/isolated, and runs <= 2 graph traversals!
            g("checkout", "-q", "-b", "rust-pr", base_same_tree)
            (origin / "verification/rust/sqlx/compare.py").write_text("SQLX = 2\n", encoding="utf-8")
            g("commit", "-q", "-am", "edit sqlx compare")
            rust_before, rust_before_tree = g("rev-parse", "HEAD"), g("rev-parse", "HEAD^{tree}")
            g("checkout", "-q", "main")
            (origin / "formal/postgres/harness/local.py").write_text("HARNESS = 2\n", encoding="utf-8")
            (origin / "formal/local_process.py").write_text("CLIENT = 3\n", encoding="utf-8")
            (origin / "formal/local_workspace.py").write_text("WS = 3\n", encoding="utf-8")
            (origin / "pkg/alpha/lib.blood").write_text("pub fn alpha_fn() -> u64 { 77 }\n", encoding="utf-8")
            (origin / "pkg/isolated/lib.blood").write_text("pub fn isolated_fn() -> u64 { 88 }\n", encoding="utf-8")
            g("commit", "-q", "-am", "edit formal, alpha, and orthogonal isolated")
            base_harness = g("rev-parse", "HEAD")
            g("checkout", "-q", "rust-pr")
            g("merge", "-q", "--no-edit", "main")
            rust_head = g("rev-parse", "HEAD")
            rust_runs = runs_at(base_same_tree, rust_before_tree)
            rust_payloads, reach_calls = [], []
            orig_reach = review["reachable_units"]
            with patch.dict(
                review["carryover_plan"].__globals__,
                reachable_units=lambda seeds, edges_map: (reach_calls.append(set(seeds)) or orig_reach(seeds, edges_map)),
            ):
                patched_rust, _ = run_main_case(
                    origin, base_harness, rust_head, rust_before, rust_runs,
                    lambda inst, data, prebuilt_payload=None: (rust_payloads.append(dict(data)) or ("success", "    No findings")),
                )
            self.assertEqual(len(reach_calls), 2)
            self.assertTrue(all("Incremental review" in title for _, title, _ in patched_rust))
            for p in rust_payloads:
                self.assertIn("formal/postgres/harness/local.py", p["incremental"])
                self.assertIn("pkg/alpha/lib.blood", p["incremental"])
                self.assertNotIn("pkg/isolated/lib.blood", p["incremental"])

            # 6) HTTP 404 on BEFORE check-runs AND malformed .ael/ael.pins on BEFORE fall back cleanly to Full review.
            patched_404, _ = run_main_case(
                origin, base_harness, rust_head, rust_before, rust_runs,
                lambda *a, **k: ("success", "    No findings"),
                check_runs_exc=lambda u: urllib.error.HTTPError(u, 404, "Not Found", {}, None),
            )
            self.assertTrue(all("Full review" in title for _, title, _ in patched_404))

            g("checkout", "-q", "-b", "bad-pins-pr", base_same_tree)
            (origin / "pkg/alpha/lib.blood").write_text("pub fn alpha_fn() -> u64 { 123 }\n", encoding="utf-8")
            (origin / ".ael/ael.pins").write_text("{malformed json\n", encoding="utf-8")
            g("commit", "-q", "-am", "broken pins before")
            bad_before, bad_before_tree = g("rev-parse", "HEAD"), g("rev-parse", "HEAD^{tree}")
            g("checkout", "-q", "main")
            (origin / "pkg/beta/lib.blood").write_text("pub fn beta_fn() -> u64 { 99 }\n", encoding="utf-8")
            g("commit", "-q", "-am", "orthogonal beta after bad pins")
            base_after_bad = g("rev-parse", "HEAD")
            g("checkout", "-q", "-b", "repaired-pins-pr", base_after_bad)
            (origin / "pkg/alpha/lib.blood").write_text("pub fn alpha_fn() -> u64 { 123 }\n", encoding="utf-8")
            g("commit", "-q", "-am", "repaired pins with unchanged non-pin code")
            repaired_head = g("rev-parse", "HEAD")
            repaired_payloads = []
            patched_repaired, _ = run_main_case(
                origin, base_after_bad, repaired_head, bad_before, runs_at(base_same_tree, bad_before_tree),
                lambda inst, data, prebuilt_payload=None: (repaired_payloads.append(dict(data)) or ("success", "    No findings")),
            )
            self.assertTrue(all("Full review" in title for _, title, _ in patched_repaired))
            self.assertTrue(all("previous" not in p for p in repaired_payloads))

            # 7) Bounded code_diff overflow skips patch_delta_text temp writes AND skips incremental compact_contracts (-U1).
            compact_inc_calls, overflow_payloads = [], []
            orig_compact = review["compact_contracts"]
            with (
                patch.dict(
                    review["carryover_plan"].__globals__,
                    MAX_INPUT_BYTES=32,
                    patch_delta_text=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no temp write on overflow")),
                    bounded_code_diff=lambda b, h, limit=32, unified=3: review["bounded_git_output"](
                        ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", f"-U{unified}",
                         b, h, "--", ".", ":(exclude).ael/ael.pins"], 32),
                ),
                patch.dict(
                    review["evaluate"].__globals__,
                    compact_contracts=lambda inp, lim: ((compact_inc_calls.append(True) if "incremental" in inp else None)
                                                        or orig_compact(inp, lim)),
                ),
            ):
                patched_over, _ = run_main_case(
                    origin, base_harness, rust_head, rust_before, rust_runs,
                    lambda inst, data, prebuilt_payload=None: (overflow_payloads.append(dict(data)) or ("success", "    No findings")),
                )
            self.assertEqual(compact_inc_calls, [])
            self.assertTrue(all("Full review" in title for _, title, _ in patched_over))
            self.assertTrue(all("previous" in p and "incremental" not in p for p in overflow_payloads))

    def test_merge_ael_pins_driver_structural_and_fail_closed(self):
        import tempfile
        from pathlib import Path

        def pdoc(ents):
            return {"entities": {e: {"verifier_files": {p: {"content_hash": h} for p, h in vf.items()}} for e, vf in ents.items()}}

        driver = runpy.run_path("tools/merge-ael-pins")
        base_doc = pdoc({"inv.one": {"pkg/a_tests.blood": "h1", "pkg/shared_tests.blood": "hs0"}})
        ours_doc = pdoc({"inv.one": {"pkg/a_tests.blood": "h1_ours", "pkg/ours_new_tests.blood": "ho", "pkg/shared_tests.blood": "hs0"}})
        theirs_doc = pdoc({"inv.one": {"pkg/a_tests.blood": "h1", "pkg/shared_tests.blood": "hs_theirs", "pkg/theirs_new_tests.blood": "ht"}})

        merged, conflicts, has_entity_changes = driver["merge_json_pins"](base_doc, ours_doc, theirs_doc)
        self.assertEqual((conflicts, has_entity_changes), ([], False))
        self.assertEqual(merged["entities"]["inv.one"]["verifier_files"], {
            "pkg/a_tests.blood": {"content_hash": "h1_ours"}, "pkg/ours_new_tests.blood": {"content_hash": "ho"},
            "pkg/shared_tests.blood": {"content_hash": "hs_theirs"}, "pkg/theirs_new_tests.blood": {"content_hash": "ht"},
        })

        theirs_collide = pdoc({"inv.one": {"pkg/a_tests.blood": "h1_theirs", "pkg/shared_tests.blood": "hs0"}})
        ours_added = pdoc({"inv.one": {"pkg/a_tests.blood": "h1_ours", "pkg/ours_new_tests.blood": "ho", "pkg/shared_tests.blood": "hs0"},
                           "inv.ours_only": {"pkg/extra_tests.blood": "hx"}})
        theirs_added = pdoc({"inv.one": {"pkg/a_tests.blood": "h1", "pkg/shared_tests.blood": "hs_theirs", "pkg/theirs_new_tests.blood": "ht"},
                             "inv.theirs_only": {"pkg/extra2_tests.blood": "hy"}})
        two_ent_base = pdoc({"inv.one": {"pkg/a_tests.blood": "h1", "pkg/shared_tests.blood": "hs0"}, "inv.two": {"pkg/two.blood": "h2"}})
        ours_delete_a = pdoc({"inv.one": {"pkg/shared_tests.blood": "hs0"}})
        theirs_delete_shared = pdoc({"inv.one": {"pkg/a_tests.blood": "h1"}})

        with tempfile.TemporaryDirectory() as tmp:
            bf, of, tf = Path(tmp, "base"), Path(tmp, "ours"), Path(tmp, "theirs")

            def run_standalone(b_obj, o_obj, t_obj, *extra):
                bf.write_text(json.dumps(b_obj), encoding="utf-8")
                of.write_text(json.dumps(o_obj), encoding="utf-8")
                tf.write_text(json.dumps(t_obj), encoding="utf-8")
                return driver["main"]([str(bf), str(of), str(tf), *extra])

            # 3-arg and 4-arg standalone modes both merge disjoint edits cleanly.
            self.assertEqual(run_standalone(base_doc, ours_doc, theirs_doc), 0)
            self.assertEqual(json.loads(of.read_text(encoding="utf-8")), merged)
            self.assertEqual(run_standalone(base_doc, ours_doc, theirs_doc, ".ael/ael.pins"), 0)
            self.assertEqual(json.loads(of.read_text(encoding="utf-8")), merged)

            # Disjoint deletions emptying a shared entity/section preserve the entity & empty section and exit 0.
            self.assertEqual(run_standalone(base_doc, ours_delete_a, theirs_delete_shared), 0)
            self.assertEqual(json.loads(of.read_text(encoding="utf-8")), {"entities": {"inv.one": {"verifier_files": {}}}})

            # Leaf collisions, entity additions, and entity removals on either side fail closed in 3-arg and 4-arg modes.
            self.assertEqual(run_standalone(base_doc, ours_doc, theirs_collide), 1)
            self.assertEqual(run_standalone(base_doc, ours_added, theirs_doc), 1)
            self.assertEqual(run_standalone(base_doc, ours_doc, theirs_added, ".ael/ael.pins"), 1)
            self.assertEqual(run_standalone(two_ent_base, base_doc, two_ent_base), 1)
            self.assertEqual(run_standalone(two_ent_base, two_ent_base, base_doc, ".ael/ael.pins"), 1)

    def test_merge_ael_pins_git_merge_and_rebase_recomputes_or_fails_closed(self):
        import hashlib
        import shutil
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
                "import hashlib, json, sys\nfrom pathlib import Path\n"
                "args = sys.argv[1:]\ncmd = args[0]\n"
                "if '--no-daemon' not in args: sys.exit(3)\n"
                "if cmd == 'check' and '--strict' not in args: sys.exit(4)\n"
                "root = Path(args[args.index('--root') + 1]) if '--root' in args else Path('.')\n"
                "if '<<<<<<<' in (root / '.ael/spec.k').read_text(encoding='utf-8'): sys.exit(1)\n"
                "vpath = 'pkg/shared_tests.blood'\n"
                "h = hashlib.sha256((root / vpath).read_bytes()).hexdigest()\n"
                "pins_path = root / '.ael/ael.pins'\n"
                "doc = {'entities': {'inv.shared': {'verifier_files': {vpath: {'content_hash': h}}}}}\n"
                "if cmd == 'pin':\n"
                "    pins_path.write_text(json.dumps(doc, indent=2) + '\\n', encoding='utf-8'); sys.exit(0)\n"
                "if cmd == 'check':\n"
                "    sys.exit(0 if json.loads(pins_path.read_text(encoding='utf-8')) == doc else 1)\n"
                "sys.exit(2)\n",
                encoding="utf-8",
            )
            fake_ael.chmod(0o755)

            repo = Path(tmp, "repo")
            repo.mkdir()
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")

            def g(*args, check=True):
                return subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True, text=True, env=env)

            def repin():
                subprocess.run([str(fake_ael), "pin", "--no-daemon", "--root", str(repo)], check=True, env=env)

            def cur_hash():
                doc = json.loads((repo / ".ael/ael.pins").read_text(encoding="utf-8"))
                return doc["entities"]["inv.shared"]["verifier_files"]["pkg/shared_tests.blood"]["content_hash"]

            g("init", "-q", "-b", "main")
            g("config", "user.email", "test@example.com")
            g("config", "user.name", "Test")
            g("config", "merge.ael-pins.driver", f"{driver_path} %O %A %B %P %S %X %Y")
            (repo / ".gitattributes").write_text(".ael/ael.pins merge=ael-pins\n", encoding="utf-8")
            (repo / ".ael").mkdir()
            (repo / "pkg").mkdir()
            (repo / ".ael/spec.k").write_text('import ael\nstatement = "base"\n', encoding="utf-8")
            base_lines = [f"line {i}\n" for i in range(10)]
            (repo / "pkg/shared_tests.blood").write_text("".join(base_lines), encoding="utf-8")
            repin()
            g("add", ".")
            g("commit", "-q", "-m", "base")
            base_sha = g("rev-parse", "HEAD").stdout.strip()

            g("checkout", "-q", "-b", "feat", base_sha)
            feat_lines = ["line 0 feat\n", *base_lines[1:]]
            (repo / "pkg/shared_tests.blood").write_text("".join(feat_lines), encoding="utf-8")
            repin()
            g("commit", "-q", "-am", "feat top edit")
            feat_sha = g("rev-parse", "HEAD").stdout.strip()
            (repo / "pkg/later.txt").write_text("later\n", encoding="utf-8")
            g("add", "pkg/later.txt")
            g("commit", "-q", "-m", "later commit on feat")

            g("checkout", "-q", "main")
            main_lines = [*base_lines[:-1], "line 9 main\n"]
            (repo / "pkg/shared_tests.blood").write_text("".join(main_lines), encoding="utf-8")
            repin()
            g("commit", "-q", "-am", "main bottom edit")
            main_sha = g("rev-parse", "HEAD").stdout.strip()

            expected_hash = hashlib.sha256("".join(["line 0 feat\n", *base_lines[1:-1], "line 9 main\n"]).encode("utf-8")).hexdigest()

            # 1) Clean git merge, rebase, cherry-pick -s, and cherry-pick during paused interactive rebase recompute via %S %X %Y.
            g("checkout", "-q", "-b", "merge-clean", main_sha)
            self.assertEqual(g("merge", "--no-edit", feat_sha, check=False).returncode, 0)
            self.assertEqual(cur_hash(), expected_hash)

            g("checkout", "-q", "-b", "rebase-clean", feat_sha)
            self.assertEqual(g("rebase", "main", check=False).returncode, 0)
            self.assertEqual(cur_hash(), expected_hash)

            g("checkout", "-q", "-b", "cherry-signoff", main_sha)
            self.assertEqual(g("cherry-pick", "-s", feat_sha, check=False).returncode, 0)
            self.assertEqual(cur_hash(), expected_hash)

            g("checkout", "-q", "-b", "paused-rb", base_sha)
            (repo / "pkg/unrelated.txt").write_text("paused\n", encoding="utf-8")
            g("add", "pkg/unrelated.txt")
            g("commit", "-q", "-m", "edit A")
            subprocess.run(["git", "-C", str(repo), "rebase", "-i", main_sha], check=True, capture_output=True, text=True,
                           env=dict(env, GIT_SEQUENCE_EDITOR="sed -i s/^pick/edit/"))
            self.assertEqual(g("cherry-pick", feat_sha, check=False).returncode, 0)
            self.assertEqual(cur_hash(), expected_hash)
            g("rebase", "--abort")

            # 2) Raw `git merge-tree --name-only` with stale `.git/MERGE_HEAD` ignores stale state and leaves pins conflicted.
            g("checkout", "-q", "-b", "stale-merge-host", base_sha)
            (repo / ".ael/spec.k").write_text('import ael\nstatement = "host"\n', encoding="utf-8")
            (repo / "pkg/shared_tests.blood").write_text("".join(main_lines), encoding="utf-8")
            repin()
            g("commit", "-q", "-am", "host spec and pin")
            host_sha = g("rev-parse", "HEAD").stdout.strip()

            g("checkout", "-q", "-b", "branch-a", base_sha)
            (repo / "pkg/shared_tests.blood").write_text("".join(feat_lines), encoding="utf-8")
            repin()
            g("commit", "-q", "-am", "branch a pin")
            branch_a_sha = g("rev-parse", "HEAD").stdout.strip()
            (repo / ".ael/spec.k").write_text('import ael\nstatement = "branch-b-conflict"\n', encoding="utf-8")
            g("commit", "-q", "-am", "branch b conflicting spec")
            branch_b_sha = g("rev-parse", "HEAD").stdout.strip()

            g("checkout", "-q", host_sha)
            (repo / ".git/MERGE_HEAD").write_text(branch_a_sha + "\n", encoding="utf-8")
            try:
                mt_stale = g("merge-tree", "--write-tree", "--name-only", "HEAD", branch_b_sha, check=False)
                self.assertNotEqual(mt_stale.returncode, 0)
                stale_conflicts = [line.strip() for line in mt_stale.stdout.splitlines()[1:] if line.strip()]
                self.assertIn(".ael/spec.k", stale_conflicts)
                self.assertIn(".ael/ael.pins", stale_conflicts)
            finally:
                (repo / ".git/MERGE_HEAD").unlink(missing_ok=True)

            # 3) Multi-parent `git cherry-pick -m 1 -m 2` fails closed leaving `.ael/ael.pins` unmerged.
            for br, st in (("mp1", "mp1"), ("mp2", "mp2")):
                g("checkout", "-q", "-b", br, base_sha)
                (repo / ".ael/spec.k").write_text(f'import ael\nstatement = "{st}"\n', encoding="utf-8")
                g("commit", "-q", "-am", br)
            g("checkout", "-q", "mp1")
            g("merge", "-q", "-s", "ours", "--no-commit", "mp2")
            (repo / ".ael/spec.k").write_text('import ael\nstatement = "merged-spec"\n', encoding="utf-8")
            (repo / "pkg/shared_tests.blood").write_text("".join(feat_lines), encoding="utf-8")
            repin()
            g("add", ".ael/spec.k", "pkg/shared_tests.blood", ".ael/ael.pins")
            g("commit", "-q", "-m", "merge mp2 into mp1")
            merge_commit_sha = g("rev-parse", "HEAD").stdout.strip()

            g("checkout", "-q", "-b", "cp-m2-target", base_sha)
            (repo / ".ael/spec.k").write_text('import ael\nstatement = "mp1"\n', encoding="utf-8")
            (repo / "pkg/shared_tests.blood").write_text("".join(main_lines), encoding="utf-8")
            repin()
            g("commit", "-q", "-am", "target matching mp1 spec")
            self.assertNotEqual(g("cherry-pick", "-m", "1", "-m", "2", merge_commit_sha, check=False).returncode, 0)
            self.assertIn(".ael/ael.pins", g("diff", "--name-only", "--diff-filter=U").stdout.splitlines())
            g("cherry-pick", "--abort")

            # 4) Two-commit incoming branch (commit 1 edits .ael/spec.k, commit 2 edits pins) uses true merge-base and fails closed.
            g("checkout", "-q", "-b", "spec-ours", base_sha)
            (repo / ".ael/spec.k").write_text('import ael\nstatement = "ours"\n', encoding="utf-8")
            (repo / "pkg/shared_tests.blood").write_text("".join(main_lines), encoding="utf-8")
            repin()
            g("commit", "-q", "-am", "ours spec and pin")

            g("checkout", "-q", "-b", "spec-theirs", base_sha)
            (repo / ".ael/spec.k").write_text('import ael\nstatement = "theirs"\n', encoding="utf-8")
            g("commit", "-q", "-am", "theirs spec without pin change")
            (repo / "pkg/shared_tests.blood").write_text("".join(feat_lines), encoding="utf-8")
            repin()
            g("commit", "-q", "-am", "theirs pin change")

            g("checkout", "-q", "spec-ours")
            self.assertNotEqual(g("merge", "--no-edit", "spec-theirs", check=False).returncode, 0)
            unmerged_spec = g("diff", "--name-only", "--diff-filter=U").stdout.splitlines()
            self.assertIn(".ael/spec.k", unmerged_spec)
            self.assertIn(".ael/ael.pins", unmerged_spec)
            g("merge", "--abort")

            # 5) Line conflicts inside base OR branch pinned verifier files fail closed (including when both branches unbind base file).
            g("checkout", "-q", "-b", "legacy-base", base_sha)
            (repo / "pkg/legacy_tests.blood").write_text("legacy base\n", encoding="utf-8")
            legacy_pins = json.loads((repo / ".ael/ael.pins").read_text(encoding="utf-8"))
            legacy_pins["entities"]["inv.shared"]["verifier_files"]["pkg/legacy_tests.blood"] = {"content_hash": "hlegacy"}
            (repo / ".ael/ael.pins").write_text(json.dumps(legacy_pins, indent=2) + "\n", encoding="utf-8")
            g("add", "pkg/legacy_tests.blood", ".ael/ael.pins")
            g("commit", "-q", "-m", "base with legacy pinned verifier")
            legacy_base_sha = g("rev-parse", "HEAD").stdout.strip()

            for br, leg_txt, sh_lines in (("drop-ours", "ours\n", feat_lines), ("drop-theirs", "theirs\n", main_lines)):
                g("checkout", "-q", "-b", br, legacy_base_sha)
                (repo / "pkg/legacy_tests.blood").write_text(leg_txt, encoding="utf-8")
                (repo / "pkg/shared_tests.blood").write_text("".join(sh_lines), encoding="utf-8")
                repin()
                g("commit", "-q", "-am", br)
            self.assertNotEqual(g("merge", "--no-edit", "drop-ours", check=False).returncode, 0)
            unmerged_legacy = g("diff", "--name-only", "--diff-filter=U").stdout.splitlines()
            self.assertIn("pkg/legacy_tests.blood", unmerged_legacy)
            self.assertIn(".ael/ael.pins", unmerged_legacy)
            g("merge", "--abort")

            g("checkout", "-q", "-b", "conflict-branch", base_sha)
            (repo / "pkg/shared_tests.blood").write_text("".join([*base_lines[:-1], "line 9 conflicting\n"]), encoding="utf-8")
            repin()
            g("commit", "-q", "-am", "conflicting bottom edit")
            self.assertNotEqual(g("merge", "main", check=False).returncode, 0)
            unmerged = g("diff", "--name-only", "--diff-filter=U").stdout.splitlines()
            self.assertIn("pkg/shared_tests.blood", unmerged)
            self.assertIn(".ael/ael.pins", unmerged)

        # 6) Real BLAKE3 `ael pin --no-daemon` + `ael check --no-daemon --strict` across clean `git merge` and `git rebase`.
        real_ael_cmd = runpy.run_path(str(driver_path))["find_ael_command"]()
        self.assertIsNotNone(real_ael_cmd)
        with tempfile.TemporaryDirectory() as real_tmp:
            rrepo = Path(real_tmp, "real_ael_repo")
            rrepo.mkdir()

            def rg(*args, check=True):
                return subprocess.run(["git", "-C", str(rrepo), *args], check=check, capture_output=True, text=True)

            rg("init", "-q", "-b", "main")
            rg("config", "user.email", "test@example.com")
            rg("config", "user.name", "Test")
            rg("config", "merge.ael-pins.driver", f"{driver_path} %O %A %B %P %S %X %Y")
            (rrepo / ".gitattributes").write_text(".ael/ael.pins merge=ael-pins\n", encoding="utf-8")
            (rrepo / ".ael").mkdir()
            shutil.copyfile(".ael/kcl.mod", rrepo / ".ael/kcl.mod")
            (rrepo / ".ael/spec.k").write_text(
                'import ael\nimport ael.ref\nimport ael.impl\n'
                'ael.Requirement("req") { title = "Req", statement = "Req." }\n'
                'ael.Component("comp") { title = "Comp", statement = "Comp.", satisfies = [ref.requirement("req")], '
                'preserves = [ref.invariant("inv")] }\n'
                'ael.Invariant("inv") { title = "Inv", statement = "Inv.", scope = [ref.component("comp")] }\n'
                'impl.Bind(ref.component("comp")) { owns = [impl.glob("check.sh")] }\n'
                'impl.Bind(ref.invariant("inv")) { verified_by = [impl.file("check.sh", purpose = "Check.")] }\n',
                encoding="utf-8",
            )
            lines0 = [f"# line {i}\n" for i in range(10)]
            (rrepo / "check.sh").write_text("".join(lines0), encoding="utf-8")
            subprocess.run([*real_ael_cmd, "pin", "--no-daemon", "--root", str(rrepo)], check=True, capture_output=True)
            rg("add", ".")
            rg("commit", "-q", "-m", "base")
            rbase = rg("rev-parse", "HEAD").stdout.strip()

            rg("checkout", "-q", "-b", "rfeat", rbase)
            (rrepo / "check.sh").write_text("".join(["# feat 0\n", *lines0[1:]]), encoding="utf-8")
            subprocess.run([*real_ael_cmd, "pin", "--no-daemon", "--root", str(rrepo)], check=True, capture_output=True)
            rg("commit", "-q", "-am", "rfeat")
            rfeat_sha = rg("rev-parse", "HEAD").stdout.strip()

            rg("checkout", "-q", "main")
            (rrepo / "check.sh").write_text("".join([*lines0[:-1], "# main 9\n"]), encoding="utf-8")
            subprocess.run([*real_ael_cmd, "pin", "--no-daemon", "--root", str(rrepo)], check=True, capture_output=True)
            rg("commit", "-q", "-am", "rmain")
            rmain_sha = rg("rev-parse", "HEAD").stdout.strip()

            rg("checkout", "-q", "-b", "rmerge", rmain_sha)
            self.assertEqual(rg("merge", "--no-edit", rfeat_sha, check=False).returncode, 0)
            self.assertEqual(
                subprocess.run([*real_ael_cmd, "check", "--no-daemon", "--strict", "--root", str(rrepo)], capture_output=True).returncode, 0)

            rg("checkout", "-q", "rfeat")
            self.assertEqual(rg("rebase", "main", check=False).returncode, 0)
            self.assertEqual(
                subprocess.run([*real_ael_cmd, "check", "--no-daemon", "--strict", "--root", str(rrepo)], capture_output=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()
