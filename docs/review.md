# Independent pull request reviews

When a PR in this repository is ready for review, two checks run alongside CI. Each role reports under Checks as soon as it finishes. You can push fixes together and continue other work while the reviews run.

- `review/defect` checks for failures, data loss, concurrency bugs and gaps in verification.
- `review/scope` checks acceptance criteria, unnecessary code and duplication.

The workflow on main uses the official Python SDK to start a separate `codex app-server` for each role. Each process runs one turn in a temporary thread with a ten-minute timeout.

The internal gateway receives the diff, the milestones and relevant AEL from the base revision, and up to five issues in this repository that the PR closes. It receives neither the PR description nor the implementer's conversation. If there are no linked issues, the reviewers use the specifications alone. The person merging the PR should also check the original request.

Each role can read files and search text at the reviewed commit up to 12 times in total. Each result includes the first 16,000 characters and flags any truncation. Shell commands and external searches are disabled. Reproduce findings using regular CI and a separate workspace.

## Before merging

For behavior or verifier changes, compare the [counterexample before implementation and the result afterward](preflight.md#before-implementation) with the PR record. Confirm that the same input detects the intended fault and that the expected result and verification scope stayed fixed. Distinguish reference model results from observations of the product.

Check both results for the latest commit and match the PR number in each check name. Branch protection does not enforce this step. Minor findings pass. Pause the merge for blocking findings and check them against actual inputs or the specification. The next push triggers another review. For a false positive, request an independent assessment with counterevidence. Only the failed role receives it.

```sh
gh workflow run review.yml --ref main -f pr=42 -f dispute_head="$(git rev-parse HEAD)" -f dispute='Describe the observations and supporting evidence here'
```

For missing results or execution errors, inspect AI review in Actions. To start a full review manually, including on a draft, run the following command.

```sh
gh workflow run review.yml --ref main -f pr=42
```

Before completing a milestone, supply the 40-character SHA of the ancestor from before work began. You can also rerun the review on a merged integration PR for a retrospective. Check `integration/defect` and `integration/scope` for changes that span components.

```sh
gh workflow run review.yml --ref main -f pr=42 -f since="$(git rev-parse "$MILESTONE_BASE")"
```

If the previous result is available and the base tree, request and review code match, an identical tree reuses that result. A push that adds commits focuses the review on previous findings and the effects of the fixes. If adding the incremental diff would exceed 500,000 bytes, the reviewer examines the full current patch and rechecks the previous findings. Other changes trigger a full review. If the required input still exceeds the limit, the review remains incomplete. No input is truncated. If the integration cannot be split, supplement it with independent review and record the scope covered.

## Operations

Assign the `nix` runner label to Linux x64 workers provisioned for the engine, models and extended verification groups. Leave it off shared builders where concurrent disk writes cause test timeouts. Reviews, evidence collection and the Rust reference job can use either pool. Keep workers with the pinned Nix environment in both pools.

Restrict the `db-review` environment to main. Store the internal gateway's `REVIEW_KEY` as a secret in that environment. Reviews do not run on PRs from forks. Regular builds and verification require no key. Run local tests with `nix develop .#review -c python3 -I .github/scripts/test_review.py`.
