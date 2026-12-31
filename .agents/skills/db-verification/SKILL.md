---
name: db-verification
description: Use before implementing or fixing Blood product behavior, changing its AEL contracts or modifying the checks that establish those contracts.
---

# Verify before changing the Blood engine

Follow `before_implementation` in [.ael/phase1.k](../../../.ael/phase1.k). Run commands from the repository root.

1. Find the affected operation or invariant in `.ael/*.k`. Substitute its name in one of these lookups.

   ```sh
   nix develop -c tools/verify before branches::fork
   nix develop -c tools/verify before branch_cut
   ```

   Follow the listed flows in `.ael/*.k` to their requirements and acceptance steps. The lookup runs no experiments. For a new target, define the contract and steps, update the applicable tables in `formal/vectors/{operations,preflight}.tsv` and rerun the lookup.

2. Specify the initial data, session state, input or schedule and allowed observations. Include error timing, rollback, retry and concurrent effects where relevant. Establish expectations independently with a Lean law, bounded TLA+ model, pinned PostgreSQL observations or seeded fault replay as appropriate. Record bounds and permitted variation.

3. Run a valid case first. Reproduce the bug on the base when possible. For a negative control, change one input or rule in a private copy and verify the intended assertion rejects it. A timeout, parse error or empty run proves nothing. Keep the minimal failure, seed and schedule. Have the expected outcome and verifier bindings reviewed independently, then pin any reviewed changes before editing the engine.

4. Exercise the same case through the real Blood entry point and run the affected [verification commands](../../../docs/development.md). Keep candidate output separate from frozen expectations. Record commands, revision, observations and remaining gaps per entry point using [preflight](../../../docs/preflight.md). Leave unexecuted product checks pending even when all reference checks pass.
