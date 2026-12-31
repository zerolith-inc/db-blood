# Contributing to Zerolith DB

External contributions are welcome. Report security vulnerabilities privately using [SECURITY.md](SECURITY.md). For bug reports, include your revision, platform, a minimal reproduction and what you observed versus PostgreSQL 18.

## Which engine does the change concern?

The [Rust engine design](docs/next-engine.md) inherits only application compatibility with upstream PostgreSQL and the user needs behind Zerolith-specific features. Existing Zerolith interfaces, architecture, performance targets and acceptance checks stay with Blood. Repository contribution and review rules apply to both.

The current build and CI support the Blood product and independent Rust comparison fixtures. The Rust product build is still open for design. The fixture workspace is for comparisons only.

## When to open an issue first vs. a direct pull request

You can open a pull request directly for ordinary changes, while high-trust verification and infrastructure surfaces require prior agreement in an issue:

| Change type | Workflow |
| --- | --- |
| **Bug fixes, PostgreSQL 18 compatibility within scope, localized performance improvements, documentation and _adding_ new regression tests** | **Direct PR welcome.** You can add new `*_tests.blood` files or insert new top-level `test "..."` blocks into existing `*_tests.blood` files. For large multi-package features or ambiguous PostgreSQL compatibility tradeoffs, posting a short Design Brief issue first is recommended so we can align before you invest in full implementation. |
| **Formal specifications, reference models, verifiers and baselines** (`.ael/**`, `formal/**`, `verification/**`) | **Issue required first.** Open a Design Brief issue and wait for a maintainer to apply the `accepted` label before opening a PR. |
| **Modifying, renaming or deleting existing test declarations** (changing any existing `test`, helper or assertion in `*_tests.blood`) | **Issue required first (`accepted`).** Existing top-level items in `*_tests.blood` must remain byte-for-byte intact unless an `accepted` issue approves the change, so checks are never weakened or bypassed to make a change pass. |
| **CI, workflows, verification runners, Nix toolchain and repository governance** (`.github/**`, `tools/**`, `nix/**`, `flake.*`, `*.nix`, `.githooks/**`, `.agents/**`, `AGENTS.md`, `CONTRIBUTING.md`, `LICENSE.md`, `SECURITY.md`, `workspace.blood`, `package.blood`) and large refactors (>1,500 changed lines or >25 files) | **Issue required first (`accepted`).** |

Fork pull requests that modify `accepted`-issue-required surfaces without referencing an `accepted` issue in this repository are closed automatically by triage with instructions on how to propose the change first. To keep review responsive, external contributors may keep at most 3 pull requests open concurrently.

## Working with AI coding agents

AI tools and coding agents are welcome. You do not need to disclose whether you used AI. The following skills cover the Blood product.

- [`.agents/skills/blood/SKILL.md`](.agents/skills/blood/SKILL.md) — Official Blood `0.0.28` syntax, standard library signatures, ownership rules and common pitfalls.
- [`.agents/skills/db-design/SKILL.md`](.agents/skills/db-design/SKILL.md) and [`docs/architecture.md`](docs/architecture.md) — Package ownership across `pkg/*`, sibling execution paths, cumulative complexity bounds and Blood hot-path borrow rules.
- [`.agents/skills/db-verification/SKILL.md`](.agents/skills/db-verification/SKILL.md) — Verification-first workflow for database behavior, AEL contracts and negative controls.

Three rules govern every submission regardless of tooling:

1. **Human accountability**: Autonomous or unsupervised bot accounts may not open issues, open pull requests or post review replies. You must review, understand and take responsibility for every line, design choice and complexity claim you submit.
2. **Never fabricate verification output**: Run the checks you can locally and report exact commands and observed results. If you cannot run a check on your machine (for example, Linux `/proc/self/fd` process probes from macOS), explicitly list it under unexecuted checks—never guess or invent test logs.
3. **Focused, idiomatic changes**: Write documentation, comments, diagnostics, commit messages and pull requests in English while preserving multilingual test inputs. Submit each independently verifiable single concern (target `<= 1,500` changed lines and `<= 25` files) as its own small pull request targeting `main`; reserve multi-track integration branches strictly for tightly coupled changes that cannot build, pass verification or satisfy the specification alone. To minimize conflicts across parallel pull requests, place new Blood regression tests in dedicated `*_tests.blood` files rather than appending to crowded shared test files, and update from `main` once before merging instead of rebasing repeatedly mid-review.

## Prepare and verify a Blood change

Keep the Blood build and tests free of Rust dependencies. In the current build, Cargo dependencies belong to the comparison fixtures in `verification/rust`.

Use the [development guide](docs/development.md) for Nix setup and targeted verification commands, and check the [architecture map](docs/architecture.md) to keep each rule in a single owning package.

```sh
nix develop
blood check
blood lint
blood test
```

Before changing database behavior, an AEL contract or a verifier, follow [preflight](docs/preflight.md#before-implementation):

1. Run `nix develop -c tools/verify before` to list targets, or inspect one target such as `nix develop -c tools/verify before branches::fork` (and `nix develop -c ael contract <path>`) to locate its invariants and [AEL acceptance flows](.ael/phase1.k).
2. Establish a failing case or counterexample before editing engine code. Resolve SQL ambiguities against the pinned PostgreSQL 18 server and agree on material compatibility tradeoffs with maintainers before changing a contract.
3. Exercise the case through the real Blood entry point, run the affected checks, check cumulative cost across batched/resumed calls and keep a minimal regression test. Report reference model results separately from product observations.

## Open a pull request and automated triage

Fill out every section of [`.github/pull_request_template.md`](.github/pull_request_template.md), including the verification commands you ran, observed outputs, any unexecuted checks and the contributor agreement checkbox. For behavior or performance changes, include the relevant issue or AEL invariant, base revision and before/after observations (including seeds, schedules or measurements where relevant).

**Fork pull requests skip self-hosted verification and full internal AI review until a maintainer promotes the inspected commit.** Instead, automated fork triage (`triage/fork`) runs two read-only checks:

1. **Structural & protected-surface gate**: Checks the open-PR limit, contributor license agreement, verification report completion and `accepted` issue linkage when protected specs, verifiers, existing test assertions or CI/tooling are modified.
2. **Read-only quality check**: Screens out unvetted submissions ("AI slop"), fabricated test outputs, diff/description mismatches and hard repository rule violations.

If triage closes your PR automatically, read the posted note—legitimate contributors are welcome to open the requested design issue or update their branch and ask to reopen. Once a fork PR passes triage (`triage/ready`), a maintainer inspects the patch and promotes the exact commit SHA to a trusted branch (`tools/adopt-pr`) to run full Nix verification and [independent reviews](docs/review.md) (`review/defect`, `review/scope` and advisory `review/design`) while preserving your Git author attribution. Every pull request requires maintainer review, passing CI verification, and passing `review/defect` and `review/scope` checks on the exact head revision before merging.

## Contributor license agreement

Zerolith DB is distributed under the [Functional Source License 1.1 (`FSL-1.1-ALv2`)](LICENSE.md), converting automatically to the [Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0) two years after each version is made available.

By submitting a pull request and checking the contributor agreement box, you certify the [Developer Certificate of Origin Version 1.1 (DCO 1.1)](https://developercertificate.org/) and grant Zerolith Inc. and recipients of the software a perpetual, worldwide, non-exclusive, royalty-free, irrevocable license to your contribution under the **[Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0)**, acknowledging that Zerolith Inc. may distribute your contribution as part of Zerolith DB under `FSL-1.1-ALv2` (including in commercial managed services) and under `Apache-2.0`.
