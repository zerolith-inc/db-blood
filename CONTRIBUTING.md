# Contributing to the Zerolith DB Developer Preview

For a bug report, include your revision, platform, a minimal reproduction and what you expected and observed. Report security issues privately using [SECURITY.md](SECURITY.md).

## Prepare a change

Use the [development guide](docs/development.md) for Nix setup and focused checks. The product uses Blood. Rust comparison fixtures run separately. Write documentation, comments, diagnostics, commits and pull requests in English. Preserve multilingual test cases.

Before changing database behavior, a contract or a verifier, follow [preflight](docs/preflight.md#before-implementation).

1. Run `nix develop -c tools/verify before` to list targets. Append a target such as `branches::fork` to find its invariants and [AEL acceptance flows](.ael/phase1.k).
2. Demonstrate a failing case or counterexample. Get an independent review of the expected result and freeze the checks before implementation. Resolve SQL ambiguities on the pinned PostgreSQL 18 server and agree on material compatibility tradeoffs with maintainers before changing the contract.
3. Repeat the case through the product entry point, run the affected checks and keep a minimal regression. Report model results separately from product observations.

## Open a pull request

Keep the change focused. Link the relevant issue, describe the change and list the commands you ran, results and remaining gaps. For behavior or verification changes, include the requirement, invariant, base revision, what the counterexample detects and the before and after results. Include seeds and schedules when relevant.

**Fork PRs skip verification and automated review.** Include your local results even if GitHub shows no failures. [Maintainers handle CI and review](docs/review.md) on a trusted branch. You need no review credentials.
