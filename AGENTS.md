# Zerolith DB

- Use English for documentation, specifications, code comments, diagnostics, commit messages, pull requests and automated reviews. Preserve multilingual test inputs and expected results.
- Build the Phase 1 product in the root Blood package. Keep Cargo and Rust-only comparison fixtures under `verification/rust` in their own Nix shell and CI job. Do not add a Rust dependency to the default build or tests. Follow the AEL acceptance flows in [.ael/phase1.k](.ael/phase1.k) and keep the [Phase 1 guide](docs/phase-1.md) aligned with the contracts.
- Preserve PostgreSQL 18 application behavior by default. Resolve ambiguity on the pinned server, keep a minimal regression and obtain maintainer agreement on material compatibility tradeoffs before changing the contract.
- Use the Nix environment and verification commands in the [development guide](docs/development.md). Keep the repository runnable without a managed service.
- The initial storage direction is shared immutable sorted runs with branch-local deltas. Keep the visibility contract independent of physical layout.
- Read [`.agents/skills/blood/SKILL.md`](.agents/skills/blood/SKILL.md) before writing or reviewing `.blood` code (keep it synced with [`nix/blood.nix`](nix/blood.nix) via `nix develop -c tools/blood-skill check`). Follow [`.agents/skills/db-design/SKILL.md`](.agents/skills/db-design/SKILL.md) and the [architecture map](docs/architecture.md) to keep rule ownership single-sourced, bound cumulative complexity across batched protocols and avoid implicit Blood struct/AST copies on hot paths. Use [`.agents/skills/db-performance/SKILL.md`](.agents/skills/db-performance/SKILL.md) (`tools/perf-profile`, `tools/perf-check`, `formal/perf_fuzz.py`) when measuring or optimizing execution paths.

## Verification before implementation

- Before changing database behavior, its AEL contract or its verifiers, follow [db-verification](.agents/skills/db-verification/SKILL.md) and the `before_implementation` flow in [.ael/phase1.k](.ael/phase1.k). See [preflight](docs/preflight.md) for local setup and how to interpret results. For non-trivial features, data structures, storage/transaction paths or parallel multi-agent waves, record a concise Design Brief on the linked GitHub Issue before writing engine code.
- Start a behavior change with its AEL requirement and invariant. Use Lean for pure laws, TLA+ for ordering, and PostgreSQL as the oracle for supported SQL behavior. Keep each model small and state what it covers.
- Review the expected outcome before implementing it. Demonstrate a failing example or counterexample first, then run the affected checks against the implementation. Preserve minimal regressions.
- Run `ael contract <source-path>` for affected Rust code. Keep approved specs and verifiers fixed during implementation. For an intentional contract change, review the AEL diff and regenerate pins with `ael pin`. Never weaken the oracle or narrow the verification domain to pass a check.

## Independent PR review

- Follow [CONTRIBUTING.md](CONTRIBUTING.md) for local evidence and fork PRs. Reproduce findings before editing using [db-review](.agents/skills/db-review/SKILL.md), and validate reviewer or guide changes against historical patches with `tools/eval-review`. Never treat model output as a test result.
- Maintainers must check `review/defect` and `review/scope` (and inspect advisory `review/design` notes) on the current PR head before merging. Follow [the review procedure](docs/review.md) for fork contributions, missing checks, counterevidence and milestone integration.
