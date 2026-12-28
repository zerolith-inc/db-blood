# Cross-checking state invariants with Apalache

Run `nix develop -c tools/apalache` to check four models.
The [Nix definition](../nix/apalache.nix) for x86-64 Linux pins the Apalache 0.63.0
distribution by SHA-256. Starting from `Init`, Apalache uses the bundled Z3 solver
to unroll `Next`. The bound counts transitions, with the initial state at depth 0.

| Model | INVARIANT shared with TLC | Bound | Required counterexample (minimum transitions) |
| --- | --- | ---: | --- |
| [Visibility](../formal/Visibility.tla) | DeleteHidesBase, PutShadowsBase | 4 | A delete after a fork makes the parent's value reappear (2) |
| [Retention](../formal/Retention.tla) | NoResurrection | 6 | An unpublished upload alone triggers WAL truncation (2) |
| [Outcome](../formal/Outcome.tla) | Evidence | 6 | A commit record is published without applying the row change (1) |
| [Extended](../formal/Extended.tla) | IdleIsClean | 6 | A failed Sync after a write leaves an uncommitted value behind (2) |

The [check script](../formal/apalache/check.py) adds only type annotations to a temporary copy of each model.
It assigns types by name in `VARIABLES`, using `Str` for strings, `Bool` for booleans, and `Int` for the row in Outcome.
It treats `vars` as a tuple in declaration order. Review these mappings whenever the variables or the invariants in a `.cfg` file change.

For each model, the script first checks a copy with a single injected fault. It proceeds to the original model
only if the exit code is 12 and the violation depth, length of the ITF state sequence, and final state all match expectations.
It prints the counterexample state sequence to stdout. For the original model, it also verifies that Apalache generates
verification conditions for each invariant and checks all depths from the initial state through the bound.
Startup failures, type errors, runs exceeding 120 seconds, and unexpected counterexamples all fail the check.

This check covers state invariants up to the depths in the table. [TLC](../formal/check.sh) continues to check
other models, `PROPERTY` clauses, and temporal properties including fairness.
The behavior of the Blood implementation requires separate verification.
