---
name: db-review
description: Reproduce and adjudicate Zerolith DB review findings, measure reviewer changes against historical patches and prevent escaped defects or performance regressions.
---

# Review and improve Zerolith DB changes

Follow [the review procedure](../../../docs/review.md) for trusted checkouts, fork promotion, missing checks and integration reviews.

## Establish the evidence before editing

1. Pin the PR number, reviewed base and head. Read the linked request and base AEL. Trace the changed path from a reachable SQL, wire, storage or management input. Check sibling paths. For Blood, use [db-design](../db-design/SKILL.md).
2. Reduce the finding to a specific input, state, schedule, expected observation and actual consequence. Replay on the head and, where feasible, the base. Use pinned PostgreSQL 18 for ambiguous SQL behavior. Keep a control that distinguishes the suspected fault from setup errors.
3. For cost claims, count work across the whole operation, including every fetch, retry and client. Vary the suspected scaling factor with other inputs fixed. Verify result equivalence. Confirm implicit copies with allocation counts or a profile.
4. Record commands, revisions and observations. A generated review, unavailable dependency, timeout or empty run cannot establish a pass. Reproduce before editing. For confirmed defects, preserve the minimal regression and rerun the same case. For Blood, follow [db-verification](../db-verification/SKILL.md).

## Decide, dispute and recheck

- Hold the merge for missing, incomplete or failed current-head defect or scope reviews. Check the PR number and SHA. A demonstrated severe failure or material contract violation warrants a veto. Design findings are advisory, including `[cost]` and `[design]` notes.
- For a duplication claim, identify two production owners of the same rule and a path where they can drift. Keep independent expectations in `formal/*`, `verification/rust/*` and the eager-copy oracle in `pkg/branches/model.blood`. Reject demands to share the implementation under test or impose production hot-path limits on reference code. Verify actual callers before classifying a helper.
- To dispute a blocker, cite the exact claim, contrary contract or code, reachable reproducer and observed results. Explain which premise fails. Reply on the PR thread before resolving it. Submit only against the unchanged failed head, replacing the placeholders below.

```sh
gh workflow run review.yml --ref main -f pr=<N> -f dispute_head=<SHA> -f dispute='...'
```

Wait for independent reassessment of the blocked role. A changed head requires fresh checks. Never bypass a veto by retrying until green.

## Route the next prevention step

After an escaped bug, slowdown or false alarm, identify the first missed signal. Keep a minimal regression for an isolated incident. For recurring failures, choose the earliest effective intervention.

1. Encode a deterministic check first. Prefer a semantic regression, negative control, work bound or lint with a demonstrated failing input and a valid passing counterpart.
2. For a gap requiring reviewer judgment, pin a real pre-fix patch and a fixed or independent-oracle control in [the corpus](../../../.github/scripts/review_corpus.json). Compare a focused guide change on the same cases and role. The design reviewer reads `db-design`. Keep only changes with evidence of improved detection and acceptable false positives.
3. If the API repeatedly invites the same error, move the invariant into its owner or change the interface so callers cannot violate it. Recheck sibling paths and retain the regression.

Keep incident-specific warnings out of `AGENTS.md`.

## Replay historical reviews

Use a full Git checkout. Validate locally without credentials or inference.

```sh
tools/eval-review --validate
python3 -I .github/scripts/test_eval_review.py
```

For an authorized model run, use the review shell with `REVIEW_KEY` and separate output files for the baseline and candidate.

```sh
nix develop .#review -c tools/eval-review --run --role design --output target/evidence/baseline.json
nix develop .#review -c tools/eval-review --run --role design --output target/evidence/candidate.json
```

Use `--case portal-oracle` to investigate one case. Review inputs omit issue text and expected labels. A match requires a target location and a topic substring within one finding. An explicit category must match a case tag. Inspect the summaries for unrelated or missed findings before interpreting recall and false-positive rate. A missing denominator yields JSON null. Compare wall time and successful source lookups alongside the rates. Replay scores measure reviewer behavior only.
