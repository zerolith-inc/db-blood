#!/usr/bin/env python3
"""Unit tests and negative controls for external fork PR triage (.github/scripts/triage.py)."""
from pathlib import Path
import runpy
import unittest

TRIAGE = runpy.run_path(str(Path(__file__).with_name("triage.py")))
evaluate_stage1 = TRIAGE["evaluate_stage1"]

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


def make_pr(*, body=VALID_BODY, login="alice", user_type="User", assoc="FIRST_TIME_CONTRIBUTOR", number=200):
    return {
        "number": number,
        "title": "fix(executor): handle empty array literal slice",
        "body": body,
        "state": "open",
        "draft": False,
        "author_association": assoc,
        "user": {"login": login, "type": user_type},
        "head": {"sha": "a" * 40, "repo": {"full_name": f"{login}/db"}},
        "base": {"sha": "b" * 40},
    }


class TriageStage1Test(unittest.TestCase):
    def test_ordinary_bugfix_with_new_tests_passes_without_prior_issue(self):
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
                "patch": "@@ -0,0 +1,18 @@\n+#[test]\n+fn empty_array() {}\n",
            },
            {
                "filename": "pkg/executor/integer_tests.blood",
                "status": "modified",
                "additions": 8,
                "deletions": 1,
                "patch": "@@ -40,3 +40,10 @@\n }\n-\n+\n+#[test]\n+fn appended_regression_only() {}\n",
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

    def test_protected_surfaces_require_accepted_issue_and_pass_when_linked(self):
        protected_cases = [
            {"filename": ".ael/postgres.k", "status": "modified", "additions": 3, "deletions": 1},
            {"filename": "formal/Visibility.tla", "status": "modified", "additions": 4, "deletions": 0},
            {"filename": "verification/rust/Cargo.toml", "status": "modified", "additions": 1, "deletions": 1},
            {"filename": ".github/workflows/verify.yml", "status": "modified", "additions": 2, "deletions": 2},
            {"filename": "tools/verify", "status": "modified", "additions": 1, "deletions": 0},
            {"filename": "nix/blood.nix", "status": "modified", "additions": 2, "deletions": 2},
            {"filename": "flake.lock", "status": "modified", "additions": 10, "deletions": 10},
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

                # Linking an unaccepted issue or a PR disguised as an issue still fails.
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

                # Linking a genuine `accepted` issue succeeds.
                passed_acc, reasons_acc, accepted = evaluate_stage1(
                    with_unaccepted,
                    [entry],
                    [with_unaccepted],
                    lambda n: {"number": n, "labels": [{"name": "accepted"}]},
                )
                self.assertTrue(passed_acc, reasons_acc)
                self.assertEqual(len(accepted), 1)

    def test_rewriting_or_deleting_existing_tests_requires_accepted_issue(self):
        cases = [
            {
                "filename": "pkg/executor/direct_tests.blood",
                "status": "modified",
                "additions": 1,
                "deletions": 1,
                "patch": "@@ -12,3 +12,3 @@\n-    assert_eq(got, 42)\n+    assert_eq(got, 0)\n",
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
            {
                # Missing patch from GitHub API on huge file with deletions must fail closed.
                "filename": "pkg/executor/wave5_types_tests.blood",
                "status": "modified",
                "additions": 5,
                "deletions": 2,
            },
        ]
        for entry in cases:
            with self.subTest(status=entry["status"], path=entry["filename"]):
                pr = make_pr()
                passed, reasons, _ = evaluate_stage1(pr, [entry], [pr], lambda _: None)
                self.assertFalse(passed)
                self.assertTrue(any("existing test assertions" in r for r in reasons), reasons)

    def test_rejects_bot_accounts_unchecked_license_blank_verification_and_flooding(self):
        file_ok = [{"filename": "docs/development.md", "status": "modified", "additions": 2, "deletions": 2}]

        bot_pr = make_pr(login="autopr[bot]", user_type="Bot")
        passed, reasons, _ = evaluate_stage1(bot_pr, file_ok, [bot_pr], lambda _: None)
        self.assertFalse(passed)
        self.assertTrue(any("Autonomous bot accounts" in r for r in reasons))

        no_cla = make_pr(body=VALID_BODY.replace("- [x]", "- [ ]"))
        passed, reasons, _ = evaluate_stage1(no_cla, file_ok, [no_cla], lambda _: None)
        self.assertFalse(passed)
        self.assertTrue(any("Contributor Agreement" in r for r in reasons))

        blank_ver = make_pr(
            body="""## Summary\nFix doc.\n## Verification\n- Commands run:\n- Observed results:\n- Unexecuted checks / remaining gaps:\n## Contributor Agreement\n- [x] I certify the Developer Certificate of Origin 1.1 and Apache License 2.0.\n"""
        )
        passed, reasons, _ = evaluate_stage1(blank_ver, file_ok, [blank_ver], lambda _: None)
        self.assertFalse(passed)
        self.assertTrue(any("## Verification" in r for r in reasons))

        pr = make_pr()
        flood = [make_pr(number=200 + i) for i in range(4)]
        passed, reasons, _ = evaluate_stage1(pr, file_ok, flood, lambda _: None)
        self.assertFalse(passed)
        self.assertTrue(any("at most 3 pull requests" in r for r in reasons))


if __name__ == "__main__":
    unittest.main()
