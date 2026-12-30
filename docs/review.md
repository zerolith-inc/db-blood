# Independent pull request reviews

**Fork PRs skip self-hosted verification and internal reviews until promoted.** External contributors should [report local results](../CONTRIBUTING.md#open-a-pull-request-and-automated-triage). Automated fork triage (`triage/fork`) screens incoming fork PRs on `main` without checking out fork commits: Stage 1 enforces the open-PR limit, DCO + Apache-2.0 agreement, verification report completion and `accepted` issue linkage on protected formal/test/CI surfaces without spending model quota, and Stage 2 runs a read-only quality check against fabricated test logs and unvetted submissions. Maintainers handle the workflows below.

When a PR from a branch in this repository targets `main` and is ready for review, three checks run alongside CI.

- `review/defect` checks for failures, data loss, concurrency bugs and gaps in verification.
- `review/scope` checks acceptance criteria, unnecessary code and duplication.
- `review/design` gives advisory (`neutral`) `[cost]` and `[design]` notes on cumulative complexity, Blood hot-path copies and split rule ownership using [`.agents/skills/db-design/SKILL.md`](../.agents/skills/db-design/SKILL.md).

The workflow on main uses the official Python SDK to start a separate `codex app-server` for each role. Each process runs one turn in a temporary thread with a ten-minute timeout.

The internal gateway receives the diff, the milestones and relevant AEL from the base revision, and up to five issues in this repository that the PR closes. It receives neither the PR description nor the implementer's conversation. If there are no linked issues, the reviewers use the specifications alone. The person merging the PR should also check the original request.

Each role can read files and search text at the reviewed head or base commit up to 24 times per model attempt. Each `read_source` call returns 16,000 characters from the requested `offset` and flags any remaining tail so long files can be paged in full. Shell commands and external searches are disabled. If a provider safety filter falsely interrupts the primary reviewer model on crash or fault-injection code, the runner retries with the configured fallback Codex review models. Reproduce findings using regular CI and a separate workspace.

## Maintainer checks before merging

Submit each independently verifiable single concern (target `<= 1,500` changed lines and `<= 25` files) as a small pull request to `main` and merge it once maintainer review, CI verification, and both `review/defect` and `review/scope` pass on the current head SHA. Reserve multi-track integration branches strictly for tightly coupled cross-component changes that cannot build, pass verification or satisfy the specification independently; never bundle unrelated tracks or multiple waves into one PR.

For a fork contribution that passed triage (`triage/ready`), inspect the patch at its exact head SHA before allowing it to run on self-hosted runners. Once trusted, promote that pinned SHA to a branch in this repository (`tools/adopt-pr <pr> <40-char-sha> --open-pr`), which preserves Git author attribution and opens a linked internal PR. Run verification and the independent reviews on that PR and merge only the checked revision. Manual review dispatch also rejects fork PRs.

For behavior or verifier changes, compare the [counterexample before implementation and the result afterward](preflight.md#before-implementation) with the PR record. Confirm that the same input detects the intended fault and that the expected result and verification scope stayed fixed. Distinguish reference model results from observations of the product.

Check both results for the latest commit and match the PR number in each check name. Branch protection does not enforce this step. Minor findings pass. Pause the merge for blocking findings and check them against actual inputs or the specification. The next push triggers another review. For a false positive, request an independent assessment with counterevidence. Only the failed role receives it.

```sh
gh workflow run review.yml --ref main -f pr=42 -f dispute_head="$(git rev-parse HEAD)" -f dispute='Describe the observations and supporting evidence here'
```

For missing results or execution errors, inspect AI review in Actions. To start a full review manually, including on a draft, run the following command.

```sh
gh workflow run review.yml --ref main -f pr=42
```

For tightly coupled cross-component work integrated on a shared branch before landing, supply the 40-character SHA of the ancestor from before work began. You can also rerun the review on a merged integration PR for a retrospective. Check `integration/defect` and `integration/scope` for changes that span components.

```sh
gh workflow run review.yml --ref main -f pr=42 -f since="$(git rev-parse "$MILESTONE_BASE")"
```

If the previous result is available and the request and review code match, an identical tree on the same base reuses that result, and a `main` advance whose changes are disjoint from the pull request's contracts and transitive package dependencies reuses the prior result when the pull request's effective diff is unchanged. A push that adds commits—or updates from `main` across overlapping packages or conflict resolutions—focuses the review on previous findings, the pull request patch changes and related base changes. To avoid unnecessary review churn, update a branch from `main` once when ready to merge rather than repeatedly mid-review. When needed to stay within the 1,000,000-byte payload limit, unmodified secondary AEL contracts are replaced with `read_source(revision='base', offset=...)` pointers while keeping `docs/milestones.md`, `.ael/phase1.k` and any modified AEL contracts inline, and diff hunk context tightens from `-U3` to `-U1` without truncating changed lines. If adding the incremental diff would exceed 1,000,000 bytes, the reviewer examines the full current patch and rechecks the previous findings. Other changes trigger a full review. If the required input still exceeds the limit, the review remains incomplete. No patch input is truncated. If the integration cannot be split, supplement it with independent review and record the scope covered.

## Maintainer operations

In public repositories, GitHub [blocks `pull_request_target` by default](https://github.blog/changelog/2026-12-02-github-actions-will-block-pull-request-target-by-default-in-affected-public-repo/). Scope an active Actions event policy to `.github/workflows/review.yml` alone and allow both `pull_request_target` and `workflow_dispatch`. If automatic reviews report `startup_failure` while manual reviews work, check the policy in Settings → Actions → Policies. Keep the checkout on trusted `main` and read PR objects only as data.

Assign the `nix` runner label to Linux x64 workers provisioned for the engine, base evidence comparison, models and extended verification groups. The base comparison runs all Blood tests without verdict caching when Blood files change. Leave it off shared builders where concurrent disk writes cause test timeouts. Assign `cloud-builder` to the shared Linux x64 Nix workers that run the short independent suite. Final evidence collection and the Rust reference job can use either Linux pool.

Assign `db-ci` to trusted self-hosted Linux x64 and Apple Silicon macOS runners that can run the pinned `review` shell. They share the review queue, so Linux runners can take new reviews while a Mac sleeps. The Blood build and database tests still require Linux x64.

Set the repository variable `CELESTO_MODELS=true` to run the models group on a fresh Celesto Memory runner. Clear the variable before the workspace runs out of credit to keep new jobs on the self-hosted Nix pool. The same model checks and evidence requirements apply on either runner.

Restrict the `db-review` environment to `main`. Store the internal gateway's `REVIEW_KEY` as a secret in that environment. Regular builds and verification require no key. Run local review tests with `nix develop .#review -c python3 -I .github/scripts/test_review.py`.
