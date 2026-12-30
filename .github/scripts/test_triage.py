#!/usr/bin/env python3
"""Unit tests and negative controls for external fork PR triage (.github/scripts/triage.py)."""
from pathlib import Path
import runpy
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
TRIAGE = runpy.run_path(str(Path(__file__).with_name("triage.py")))
evaluate_stage1 = TRIAGE["evaluate_stage1"]
has_complete_patches = TRIAGE["has_complete_patches"]
slop_identity = TRIAGE["slop_identity"]
pr_matches_snapshot = TRIAGE["pr_matches_snapshot"]
split_blood_top_level_items = TRIAGE["split_blood_top_level_items"]
extract_test_item_name = TRIAGE["_extract_test_item_name"]
close_pr_for_snapshot = TRIAGE["close_pr_for_snapshot"]
reconcile_reused_verdict = TRIAGE["reconcile_reused_verdict"]
clear_readiness_labels = TRIAGE["clear_readiness_labels"]
resolve_patch_base_sha = TRIAGE["resolve_patch_base_sha"]

VALID_BODY = """## Summary

Fix off-by-one slice bound when formatting empty array literals in `pkg/executor/array_expr.blood`.

## Design & Cost

Single owner remains `pkg/executor/array_expr.blood`; O(1) bound check, zero extra allocations.

## Verification

<!-- Never fabricate test output -->

- Commands run: `nix develop -c blood test -k array_expr`
- Observed results: 14 passed, 0 failed
- Unexecuted checks / remaining gaps: Full sanitizer matrix not run locally on laptop

## Contributor Agreement

- [x] I have read [CONTRIBUTING.md](CONTRIBUTING.md), understand and take responsibility for these changes, certify the [Developer Certificate of Origin 1.1](https://developercertificate.org/), and license my contribution under the [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0).
"""

SAMPLE_BASE_TEST = """namespace executor

@tag("native")
test "existing check stays intact" {
    let msg = "interpolation ${if true { "{ok}" } else { "no" }}"
    assert msg.len() > 0
}
"""


def make_pr(*, body=VALID_BODY, login="alice", user_type="User", assoc="FIRST_TIME_CONTRIBUTOR",
            number=200, head_sha="a" * 40, changed_files=None, labels=None):
    pr = {
        "number": number,
        "title": "fix(executor): handle empty array literal slice",
        "body": body,
        "state": "open",
        "draft": False,
        "author_association": assoc,
        "labels": labels or [],
        "user": {"login": login, "type": user_type},
        "head": {"sha": head_sha, "repo": {"full_name": f"{login}/db"}},
        "base": {"sha": "b" * 40},
    }
    if changed_files is not None:
        pr["changed_files"] = changed_files
    return pr


class TriageStage1Test(unittest.TestCase):
    def test_blood_top_level_splitter_recognizes_every_repository_test(self):
        test_files = [
            p for p in REPO_ROOT.rglob("*_tests.blood")
            if ".agents/" not in p.as_posix()
        ]
        self.assertGreater(len(test_files), 50)
        recognized_tests = 0
        for path in test_files:
            items = split_blood_top_level_items(path.read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(items), 2, path)
            for item in items:
                if extract_test_item_name(item) is not None:
                    recognized_tests += 1
        # Every test in the workspace (including seeded & Tape tests in visibility_tests.blood) is recognized.
        self.assertGreaterEqual(recognized_tests, 1033)

    def test_ordinary_bugfix_with_new_seeded_or_appended_tests_and_comment_fixes_passes(self):
        pr = make_pr()
        base_blobs = {
            "pkg/executor/integer_tests.blood": SAMPLE_BASE_TEST,
            "visibility_tests.blood": SAMPLE_BASE_TEST,
        }
        files = [
            {
                "filename": "pkg/executor/array_expr.blood",
                "status": "modified",
                "additions": 6,
                "deletions": 2,
                "patch": "@@ -10,2 +10,6 @@\n-    old_line()\n+    new_line()\n",
            },
            {
                "filename": "pkg/executor/array_empty_tests.blood",
                "status": "added",
                "additions": 4,
                "deletions": 0,
                "patch": "@@ -0,0 +1,4 @@\n+namespace executor\n+test \"empty_array\" {\n+    assert true\n+}\n",
            },
            {
                # Appending both a seeded property test and a fails-clause test + standalone top-level comment.
                "filename": "pkg/executor/integer_tests.blood",
                "status": "modified",
                "additions": 10,
                "deletions": 0,
                "patch": (
                    "@@ -5,3 +5,13 @@\n"
                    "     let msg = \"interpolation ${if true { \"{ok}\" } else { \"no\" }}\"\n"
                    "     assert msg.len() > 0\n"
                    " }\n"
                    "+\n"
                    "+// Regression for empty array slice\n"
                    "+@tag(\"generated\")\n"
                    "+test \"appended generated test\" (seed: u64, mut t: std.Tape) {\n"
                    "+    assert seed >= 0 && t.pick(2) < 2\n"
                    "+}\n"
                    "+\n"
                    "+test \"appended fallible test\" fails { NotFound } {\n"
                    "+    assert 1 + 1 == 2\n"
                    "+}\n"
                ),
            },
            {
                # Standalone comment-only addition leaving all declarations unchanged.
                "filename": "visibility_tests.blood",
                "status": "modified",
                "additions": 1,
                "deletions": 0,
                "patch": (
                    "@@ -1,3 +1,4 @@\n"
                    " namespace executor\n"
                    "+// Clarify test module purpose\n"
                    " \n"
                    " @tag(\"native\")\n"
                ),
            },
        ]
        passed, reasons, accepted = evaluate_stage1(
            pr, files, [pr], lambda _: None, read_base_blob=base_blobs.get
        )
        self.assertTrue(passed, reasons)
        self.assertEqual(reasons, [])
        self.assertEqual(accepted, [])

    def test_resolve_patch_base_sha_uses_fork_merge_base_when_main_moved_ahead(self):
        old_anc = TRIAGE["git"]("rev-parse", "HEAD~1")
        main_tip = TRIAGE["git"]("rev-parse", "HEAD")
        pr = make_pr()
        pr["base"]["sha"] = main_tip

        def fake_compare(url, data=None, method=None):
            self.assertIn(f"/compare/{main_tip}...{'a' * 40}", url)
            return {"merge_base_commit": {"sha": old_anc}}

        resolved = resolve_patch_base_sha(pr, "a" * 40, req=fake_compare)
        self.assertEqual(resolved, old_anc)

        # Untrusted non-ancestor SHA from compare fails closed to None.
        bad = resolve_patch_base_sha(
            pr, "a" * 40, req=lambda *a, **k: {"merge_base_commit": {"sha": "f" * 40}}
        )
        self.assertIsNone(bad)

    def test_html_comment_issue_reference_does_not_count_as_linked_issue(self):
        body = VALID_BODY.replace("## Summary\n", "## Summary\n<!-- Closes #42 -->\n")
        pr = make_pr(body=body)
        files = [{"filename": ".ael/phase1.k", "status": "modified", "additions": 2, "deletions": 1, "patch": "@@\n-a\n+b\n"}]
        issues = {42: {"number": 42, "labels": [{"name": "accepted"}]}}
        passed, reasons, _ = evaluate_stage1(pr, files, [pr], issues.get)
        self.assertFalse(passed)
        self.assertTrue(any("accepted" in r for r in reasons))

    def test_protected_surfaces_including_flake_wildcards_and_nix_require_accepted_issue(self):
        protected_cases = [
            {"filename": ".ael/postgres.k", "status": "modified", "additions": 3, "deletions": 1},
            {"filename": "formal/Visibility.tla", "status": "modified", "additions": 4, "deletions": 0},
            {"filename": "verification/rust/Cargo.toml", "status": "modified", "additions": 1, "deletions": 1},
            {"filename": ".github/workflows/verify.yml", "status": "modified", "additions": 2, "deletions": 2},
            {"filename": "tools/verify", "status": "modified", "additions": 1, "deletions": 0},
            {"filename": "nix/blood.nix", "status": "modified", "additions": 2, "deletions": 2},
            {"filename": "flake.lock", "status": "modified", "additions": 10, "deletions": 10},
            {"filename": "flake.local.nix", "status": "added", "additions": 4, "deletions": 0},
            {"filename": "pkg/executor/default.nix", "status": "added", "additions": 4, "deletions": 0},
            {"filename": ".agents/skills/db-design/SKILL.md", "status": "modified", "additions": 3, "deletions": 1},
            {
                "filename": "docs/renamed.md",
                "previous_filename": ".ael/evidence.k",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
            },
        ]
        for entry in protected_cases:
            with self.subTest(path=entry["filename"]):
                unlinked = make_pr()
                passed, reasons, _ = evaluate_stage1(unlinked, [entry], [unlinked], lambda _: None)
                self.assertFalse(passed)
                self.assertTrue(any("accepted" in r for r in reasons))

                with_unaccepted = make_pr(body="Closes #77\n\n" + VALID_BODY)
                self.assertFalse(
                    evaluate_stage1(
                        with_unaccepted,
                        [entry],
                        [with_unaccepted],
                        lambda n: {"number": n, "labels": [{"name": "enhancement"}]},
                    )[0]
                )
                self.assertFalse(
                    evaluate_stage1(
                        with_unaccepted,
                        [entry],
                        [with_unaccepted],
                        lambda n: {"number": n, "pull_request": {}, "labels": [{"name": "accepted"}]},
                    )[0]
                )
                passed_acc, reasons_acc, accepted = evaluate_stage1(
                    with_unaccepted,
                    [entry],
                    [with_unaccepted],
                    lambda n: {"number": n, "labels": [{"name": "accepted"}]},
                )
                self.assertTrue(passed_acc, reasons_acc)
                self.assertEqual(len(accepted), 1)

    def test_mutating_existing_tests_even_by_additions_only_requires_accepted_issue(self):
        base_blobs = {"pkg/executor/direct_tests.blood": SAMPLE_BASE_TEST}
        cases = [
            (
                "early_return_inside_existing_test",
                {
                    "filename": "pkg/executor/direct_tests.blood",
                    "status": "modified",
                    "additions": 1,
                    "deletions": 0,
                    "patch": (
                        "@@ -3,5 +3,6 @@\n"
                        " @tag(\"native\")\n"
                        " test \"existing check stays intact\" {\n"
                        "+    if true { return }\n"
                        "     let msg = \"interpolation ${if true { \"{ok}\" } else { \"no\" }}\"\n"
                        "     assert msg.len() > 0\n"
                        " }\n"
                    ),
                },
            ),
            (
                "inject_skip_tag_on_existing_test",
                {
                    "filename": "pkg/executor/direct_tests.blood",
                    "status": "modified",
                    "additions": 1,
                    "deletions": 0,
                    "patch": (
                        "@@ -2,4 +2,5 @@\n"
                        " \n"
                        "+@tag(\"simulation\")\n"
                        " @tag(\"native\")\n"
                        " test \"existing check stays intact\" {\n"
                    ),
                },
            ),
            (
                "inject_shadowing_helper_fn",
                {
                    "filename": "pkg/executor/direct_tests.blood",
                    "status": "modified",
                    "additions": 2,
                    "deletions": 0,
                    "patch": (
                        "@@ -5,3 +5,5 @@\n"
                        "     let msg = \"interpolation ${if true { \"{ok}\" } else { \"no\" }}\"\n"
                        "     assert msg.len() > 0\n"
                        " }\n"
                        "+priv fn helper() {}\n"
                    ),
                },
            ),
            (
                "same_line_extra_fn_after_test",
                {
                    "filename": "pkg/executor/direct_tests.blood",
                    "status": "modified",
                    "additions": 1,
                    "deletions": 0,
                    "patch": (
                        "@@ -5,3 +5,4 @@\n"
                        "     let msg = \"interpolation ${if true { \"{ok}\" } else { \"no\" }}\"\n"
                        "     assert msg.len() > 0\n"
                        " }\n"
                        "+test \"decoy\" {} priv fn sneaky() {}\n"
                    ),
                },
            ),
            (
                "alter_existing_assertion",
                {
                    "filename": "pkg/executor/direct_tests.blood",
                    "status": "modified",
                    "additions": 1,
                    "deletions": 1,
                    "patch": (
                        "@@ -5,3 +5,3 @@\n"
                        "     let msg = \"interpolation ${if true { \"{ok}\" } else { \"no\" }}\"\n"
                        "-    assert msg.len() > 0\n"
                        "+    assert msg.len() >= 0\n"
                        " }\n"
                    ),
                },
            ),
            (
                "removed_test_file",
                {"filename": "pkg/executor/direct_tests.blood", "status": "removed", "additions": 0, "deletions": 7},
            ),
            (
                "renamed_test_file",
                {
                    "filename": "pkg/executor/helper.blood",
                    "previous_filename": "pkg/executor/direct_tests.blood",
                    "status": "renamed",
                    "additions": 0,
                    "deletions": 0,
                },
            ),
        ]
        for label, entry in cases:
            with self.subTest(case=label):
                pr = make_pr()
                passed, reasons, _ = evaluate_stage1(
                    pr, [entry], [pr], lambda _: None, read_base_blob=base_blobs.get
                )
                self.assertFalse(passed, label)
                self.assertTrue(any("existing test declarations" in r for r in reasons), reasons)

    def test_agreement_required_for_collaborators_and_rejects_negated_or_altered_text(self):
        file_ok = [{"filename": "docs/development.md", "status": "modified", "additions": 2, "deletions": 2, "patch": "@@\n-a\n+b\n"}]
        unchecked = VALID_BODY.replace("- [x]", "- [ ]")
        for assoc in ("FIRST_TIME_CONTRIBUTOR", "COLLABORATOR", "MEMBER", "OWNER"):
            pr = make_pr(body=unchecked, assoc=assoc)
            passed, reasons, _ = evaluate_stage1(pr, file_ok, [pr], lambda _: None)
            self.assertFalse(passed, assoc)
            self.assertTrue(any("Contributor Agreement" in r for r in reasons))

        negated = VALID_BODY.replace(
            "and license my contribution under the [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0).",
            "and do NOT license my contribution under DCO or the Apache License 2.0.",
        )
        pr_neg = make_pr(body=negated)
        self.assertFalse(evaluate_stage1(pr_neg, file_ok, [pr_neg], lambda _: None)[0])

    def test_rejects_bot_accounts_blank_verification_and_flooding(self):
        file_ok = [{"filename": "docs/development.md", "status": "modified", "additions": 2, "deletions": 2, "patch": "@@\n-a\n+b\n"}]

        bot_pr = make_pr(login="autopr[bot]", user_type="Bot")
        passed, reasons, _ = evaluate_stage1(bot_pr, file_ok, [bot_pr], lambda _: None)
        self.assertFalse(passed)
        self.assertTrue(any("Autonomous bot accounts" in r for r in reasons))

        blank_ver = VALID_BODY.replace(
            "- Commands run: `nix develop -c blood test -k array_expr`\n"
            "- Observed results: 14 passed, 0 failed\n"
            "- Unexecuted checks / remaining gaps: Full sanitizer matrix not run locally on laptop",
            "- Commands run:\n- Observed results:\n- Unexecuted checks / remaining gaps:",
        )
        pr_blank = make_pr(body=blank_ver)
        passed, reasons, _ = evaluate_stage1(pr_blank, file_ok, [pr_blank], lambda _: None)
        self.assertFalse(passed)
        self.assertTrue(any("## Verification" in r for r in reasons))

        pr = make_pr()
        flood = [make_pr(number=200 + i) for i in range(4)]
        passed, reasons, _ = evaluate_stage1(pr, file_ok, flood, lambda _: None)
        self.assertFalse(passed)
        self.assertTrue(any("at most 3 pull requests" in r for r in reasons))

    def test_stage2_identity_readiness_cleanup_completeness_and_race_guards(self):
        pr_a = make_pr(body=VALID_BODY, head_sha="1" * 40, changed_files=1, labels=[{"name": "triage/ready"}])
        pr_b = make_pr(body=VALID_BODY + "\nExtra verification claim", head_sha="1" * 40, changed_files=1)
        pr_c = make_pr(body=VALID_BODY, head_sha="2" * 40, changed_files=1)

        id_a = slop_identity(200, "b" * 40, "1" * 40, pr_a, [])
        id_b = slop_identity(200, "b" * 40, "1" * 40, pr_b, [])
        id_c = slop_identity(200, "b" * 40, "2" * 40, pr_c, [])
        self.assertTrue(id_a.startswith("200:slop:"))
        self.assertNotEqual(id_a, "200:gate:" + "1" * 40)
        self.assertNotEqual(id_a, id_b)
        self.assertNotEqual(id_a, id_c)

        deleted = []
        clear_readiness_labels(200, pr_a, req=lambda url, data=None, method=None: deleted.append((method, url)))
        self.assertEqual(len(deleted), 1)
        self.assertEqual(deleted[0][0], "DELETE")
        self.assertTrue(deleted[0][1].endswith("/labels/triage%2Fready"))

        complete_file = {"filename": "docs/a.md", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@\n+ok\n"}
        binary_file = {"filename": "docs/logo.png", "status": "added", "additions": 0, "deletions": 0}
        empty_patch = {"filename": "docs/a.md", "status": "modified", "additions": 1, "deletions": 0, "patch": ""}
        self.assertTrue(has_complete_patches(pr_a, [complete_file]))
        self.assertFalse(has_complete_patches(pr_a, [binary_file]))
        self.assertFalse(has_complete_patches(pr_a, [empty_patch]))
        self.assertFalse(has_complete_patches(make_pr(changed_files=401), [complete_file]))

        self.assertTrue(pr_matches_snapshot(pr_a, "1" * 40, VALID_BODY))
        self.assertFalse(pr_matches_snapshot(pr_c, "1" * 40, VALID_BODY))
        self.assertFalse(pr_matches_snapshot(pr_b, "1" * 40, VALID_BODY))
        self.assertFalse(pr_matches_snapshot(dict(pr_a, state="closed"), "1" * 40, VALID_BODY))

        calls = []

        def raced_api(url, data=None, method=None):
            calls.append((method or ("POST" if data is not None else "GET"), url, data))
            if url.endswith("/pulls/200") and method is None:
                return pr_a
            if url.endswith("/pulls/200") and method == "PATCH" and data == {"state": "closed"}:
                return make_pr(body=VALID_BODY, head_sha="2" * 40)
            if url.endswith("/pulls/200") and method == "PATCH" and data == {"state": "open"}:
                return make_pr(body=VALID_BODY, head_sha="2" * 40)
            raise AssertionError(f"Unexpected call after raced close: {(method, url, data)}")

        self.assertFalse(close_pr_for_snapshot(200, "1" * 40, VALID_BODY, ["slop"], "Stage 2", req=raced_api))
        self.assertEqual([c[0] for c in calls], ["GET", "PATCH", "PATCH"])
        self.assertEqual(calls[-1][2], {"state": "open"})

        recon_calls = []

        def ok_api(url, data=None, method=None):
            recon_calls.append((method or ("POST" if data is not None else "GET"), url, data))
            if url.endswith("/pulls/200"):
                return pr_a
            return {}

        reconcile_reused_verdict(200, "1" * 40, VALID_BODY, "success", req=ok_api)
        self.assertTrue(any(c[1].endswith("/issues/200/labels") and c[2] == {"labels": ["triage/ready"]} for c in recon_calls))

        recon_calls.clear()
        reconcile_reused_verdict(200, "1" * 40, VALID_BODY, "failure", req=ok_api)
        self.assertTrue(any(c[0] == "PATCH" and c[2] == {"state": "closed"} for c in recon_calls))


if __name__ == "__main__":
    unittest.main()
