#!/usr/bin/env python3
"""Unit tests and negative controls for external fork PR triage (.github/scripts/triage.py)."""
from pathlib import Path
import runpy
import unittest

TRIAGE = runpy.run_path(str(Path(__file__).with_name("triage.py")))
evaluate_stage1 = TRIAGE["evaluate_stage1"]
has_complete_patches = TRIAGE["has_complete_patches"]
slop_identity = TRIAGE["slop_identity"]
pr_matches_snapshot = TRIAGE["pr_matches_snapshot"]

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


def make_pr(*, body=VALID_BODY, login="alice", user_type="User", assoc="FIRST_TIME_CONTRIBUTOR",
            number=200, head_sha="a" * 40, changed_files=None):
    pr = {
        "number": number,
        "title": "fix(executor): handle empty array literal slice",
        "body": body,
        "state": "open",
        "draft": False,
        "author_association": assoc,
        "user": {"login": login, "type": user_type},
        "head": {"sha": head_sha, "repo": {"full_name": f"{login}/db"}},
        "base": {"sha": "b" * 40},
    }
    if changed_files is not None:
        pr["changed_files"] = changed_files
    return pr


class TriageStage1Test(unittest.TestCase):
    def test_ordinary_bugfix_with_new_test_file_passes_without_prior_issue(self):
        pr = make_pr()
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
                "additions": 18,
                "deletions": 0,
                "patch": "@@ -0,0 +1,18 @@\n+test \"empty_array\" {}\n",
            },
        ]
        passed, reasons, accepted = evaluate_stage1(pr, files, [pr], lambda _: None)
        self.assertTrue(passed, reasons)
        self.assertEqual(reasons, [])
        self.assertEqual(accepted, [])

    def test_html_comment_issue_reference_does_not_count_as_linked_issue(self):
        body = VALID_BODY.replace(
            "## Summary\n",
            "## Summary\n<!-- Closes #42 -->\n",
        )
        pr = make_pr(body=body)
        files = [{"filename": ".ael/phase1.k", "status": "modified", "additions": 2, "deletions": 1, "patch": ""}]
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
                passed_unacc, _, _ = evaluate_stage1(
                    with_unaccepted,
                    [entry],
                    [with_unaccepted],
                    lambda n: {"number": n, "labels": [{"name": "enhancement"}]},
                )
                self.assertFalse(passed_unacc)

                passed_pr_ref, _, _ = evaluate_stage1(
                    with_unaccepted,
                    [entry],
                    [with_unaccepted],
                    lambda n: {"number": n, "pull_request": {}, "labels": [{"name": "accepted"}]},
                )
                self.assertFalse(passed_pr_ref)

                passed_acc, reasons_acc, accepted = evaluate_stage1(
                    with_unaccepted,
                    [entry],
                    [with_unaccepted],
                    lambda n: {"number": n, "labels": [{"name": "accepted"}]},
                )
                self.assertTrue(passed_acc, reasons_acc)
                self.assertEqual(len(accepted), 1)

    def test_any_edit_to_existing_test_file_including_additions_only_requires_accepted_issue(self):
        cases = [
            {
                # Additions-only guard wrapping an existing assertion (`if false {` / early `return`).
                "filename": "pkg/executor/direct_tests.blood",
                "status": "modified",
                "additions": 1,
                "deletions": 0,
                "patch": "@@ -12,2 +12,3 @@\n+    if false {\n     assert got == 42\n",
            },
            {
                "filename": "pkg/executor/direct_tests.blood",
                "status": "modified",
                "additions": 1,
                "deletions": 1,
                "patch": "@@ -12,3 +12,3 @@\n-    assert got == 42\n+    assert got == 0\n",
            },
            {
                "filename": "pkg/executor/direct_tests.blood",
                "status": "removed",
                "additions": 0,
                "deletions": 50,
            },
            {
                "filename": "pkg/executor/helper.blood",
                "previous_filename": "pkg/executor/direct_tests.blood",
                "status": "renamed",
                "additions": 0,
                "deletions": 0,
            },
        ]
        for entry in cases:
            with self.subTest(status=entry["status"], additions=entry["additions"]):
                pr = make_pr()
                passed, reasons, _ = evaluate_stage1(pr, [entry], [pr], lambda _: None)
                self.assertFalse(passed)
                self.assertTrue(any("existing test files" in r for r in reasons), reasons)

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
        passed_neg, reasons_neg, _ = evaluate_stage1(pr_neg, file_ok, [pr_neg], lambda _: None)
        self.assertFalse(passed_neg)
        self.assertTrue(any("Contributor Agreement" in r for r in reasons_neg))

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

    def test_stage2_identity_completeness_and_snapshot_race_guards(self):
        pr_a = make_pr(body=VALID_BODY, head_sha="1" * 40, changed_files=1)
        pr_b = make_pr(body=VALID_BODY + "\nExtra verification claim", head_sha="1" * 40, changed_files=1)
        pr_c = make_pr(body=VALID_BODY, head_sha="2" * 40, changed_files=1)

        id_a = slop_identity(200, "b" * 40, "1" * 40, pr_a, [])
        id_b = slop_identity(200, "b" * 40, "1" * 40, pr_b, [])
        id_c = slop_identity(200, "b" * 40, "2" * 40, pr_c, [])
        self.assertTrue(id_a.startswith("200:slop:"))
        self.assertNotEqual(id_a, "200:gate:" + "1" * 40)
        self.assertNotEqual(id_a, id_b)
        self.assertNotEqual(id_a, id_c)

        complete_file = {"filename": "docs/a.md", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@\n+ok\n"}
        missing_patch = {"filename": "docs/a.md", "status": "modified", "additions": 1, "deletions": 0}
        self.assertTrue(has_complete_patches(pr_a, [complete_file]))
        self.assertFalse(has_complete_patches(pr_a, [missing_patch]))
        self.assertFalse(has_complete_patches(make_pr(changed_files=401), [complete_file]))

        self.assertTrue(pr_matches_snapshot(pr_a, "1" * 40, VALID_BODY))
        self.assertFalse(pr_matches_snapshot(pr_c, "1" * 40, VALID_BODY))
        self.assertFalse(pr_matches_snapshot(pr_b, "1" * 40, VALID_BODY))
        closed = dict(pr_a, state="closed")
        self.assertFalse(pr_matches_snapshot(closed, "1" * 40, VALID_BODY))


if __name__ == "__main__":
    unittest.main()
