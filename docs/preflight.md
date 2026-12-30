# Prerequisites for Phase 1 implementation

**Start with the specification, find the relevant checks and establish which deliberate faults they detect.** Current checks cover reference programs, formal models and PostgreSQL 18.7. Fix acceptance criteria for checks that require a running Blood server and leave them pending until they pass on that server.

## Before implementation

Follow the [verification-first workflow](../.ael/phase1.k). First identify a fault and the observation that distinguishes it from correct behavior. The [agent instructions](../.agents/skills/db-verification/SKILL.md) use the same criteria.

```sh
nix develop
tools/verify before                     # List operations and invariants
tools/verify before branches::fork      # Show preconditions, expected results, errors and related checks
tools/verify before branch_cut          # Find the counterexample and checks for an invariant
```

`before` checks the current AEL against the mappings and prints a JSON plan. It preserves the previous run's results. Follow `flows` to the requirements and verification files. Check `operation.actions` for the operation in scope. The `fault` and `witness` fields under `invariants` give a representative example for each invariant. Also choose a failure specific to the operation. If behavior is undefined, add it to AEL and the mappings first.

For example, fork a child while the parent contains A, then update only the parent to B. The child should read A. An implementation that follows the latest parent version would read B.

1. Before implementation, run `python3 -I formal/branch_oracle.py` to check agreement between full copies and the delta model. Confirm that it detects [the mutation that follows the latest parent](../formal/branch_oracle.py). For a fix, keep a minimal input that fails on the old revision. Independently review and freeze the expected result and decision procedure.
2. After implementation, exercise the product entry point under the same conditions. Run `tools/verify branches` to check branching and restart in real processes. Add a regression case for any new counterexample. Agreement between the reference models alone cannot establish the outcome of concurrent SQL.
3. Record the requirement and invariant, base revision, reproduction commands, initial counterexample, reason for detection, observations after implementation and remaining gaps in the PR. Include the seed and schedule if randomness or fault order matters. The [person merging the PR](review.md) compares results under the same conditions.

### Pre-commit checks

In a new clone, inspect existing settings and hooks with `git config --get core.hooksPath` and `git rev-parse --git-path hooks`. If there are no existing hooks, run the following commands once to enable the staged contract hook and the deterministic `.ael/ael.pins` merge driver ([`tools/merge-ael-pins`](../tools/merge-ael-pins)). Worktrees of the same clone share these settings. If a hook already exists, have it invoke [pre-commit](../.githooks/pre-commit).

```sh
git config --local core.hooksPath .githooks
git config --local merge.ael-pins.name "Recompute AEL verifier hashes across branch merges"
git config --local merge.ael-pins.driver "tools/merge-ael-pins %O %A %B %P %S %X %Y"
```

To avoid recurring conflicts across parallel pull requests, ship each independently verifiable single concern (target `<= 1,500` changed lines and `<= 25` files) directly to `main`, place new regression tests in dedicated `*_tests.blood` files rather than appending to crowded shared test files, and update a branch from `main` once when ready to merge instead of rebasing repeatedly mid-review.

For product or verification changes, the hook exports the staged files to a temporary directory and runs `ael check --strict` and `tools/verify before`. A verifier that differs from its pin or an incomplete operation or invariant mapping blocks the commit. On failure, inspect the staged changes with `git diff --cached`. Review intentional changes before recording them with `ael pin`. The hook cannot assess the order of experiments or the validity of expected results. The required `evidence` job compares the checkout with the base revision in parallel with the other checks. A failed or skipped comparison blocks verification, including on documentation-only changes. On pull requests, CI runs the verification groups affected by the changed paths (skipping unchanged independent groups and heavy suites on documentation-only changes, while failing closed to the full suite on CI, Nix, AEL, or unrecognized paths). The Verification workflow runs all groups for pushes to `main`, manual dispatches and scheduled runs.

## Evidence requirements

| Decision | Required evidence |
| --- | --- |
| Verification coverage is complete | Every evaluated AEL requirement leads to a test flow. Each operation has flows that explicitly target it and together cover all its invariants. Every flow is reachable from Phase 1. |
| All checks available before implementation have run | The reference source for each invariant matches the observed result. Run the combined cases below alongside the primary experiments. |
| The checks can detect errors | A changed rule or input fails on the expected invariant, proof or observation. The valid case is reachable too. |
| Product checks are identified separately | Record why the real product is required, the input, allowed outcomes and the path through the checks. Draw conclusions about the product only from product runs. |
| Independent review found no outstanding material gaps | A second reviewer compares the specification with the checks and reproduces missed faults. After a fix, verify detection of the same fault and repeat the review. |

Use a [representative counterexample for each invariant](../formal/vectors/preflight.tsv). The [primary test flow for each operation](../formal/vectors/operations.tsv) includes the component name to distinguish operations such as restoring a branch and restoring a host. The first assignment is primary. Check all additional assignments too. Reject blank prose steps even when they have no operation binding. `tools/evidence <base-revision>` evaluates AEL on both revisions to verify that each flow retains its steps in order (allowing insertions), preserves verifier bindings, metadata mappings and frozen oracle transcripts, and verifies that all Blood tests execute to completion with their declared case floors.

The check fails if an `ael.Step` points to a different operation or the flows collectively omit a required invariant. WAL replay, for example, requires file checks, local recovery and replication consensus. Substituting an index check fails even if some invariants overlap.

CI queues `engine-blood` alongside the planner. It classifies the same changes before starting work, while the other groups wait for the plan. Blood unit checks (`blood-units`, `fault-units`, `branch-units`) run in parallel with the release builds and process probes; `build-probes` must succeed before `probe-runtime` starts, and both lanes must pass. Blood validates its own compiler cache in the runner home across checkouts. The base comparison lists the archived tests while executing the changed package with verdict caching disabled. On failure, inspect the `blood-baseline` artifact for the complete report.

The Blood suite runs up to three registered Python probes concurrently after their binaries are ready. All ten engine probe groups share one worker pool so short SQL comparisons overlap the longest builds and recovery schedules. Long builds, failover, quorum and recovery schedules start first in priority order. Give each probe private working data, ports and distinct evidence paths. To replay a group, run `nix develop -c python3 -I -m harness.cases focused` with the binaries listed in [the case registry](../formal/vectors/python_cases.tsv). Logs retain each group's registry order. Only successful processes produce a pass record.

For authenticated PostgreSQL comparisons in the local and focused groups, the harness runs `initdb` once per invocation. Each reference server starts from a private copy of that never-started cluster and creates its own database and credentials. Running an individual script still initializes a fresh cluster. The handoff failure probe overlaps five independent timeout cases, each with its own processes, evidence directory and original ten-second deadline.

The `operations` section of the generated report at `target/evidence/readiness.json` lists each operation's `actions`, preconditions, postconditions and errors. Checking the mappings cannot establish that prose is correct or that all execution paths ran. Each product operation remains `pending`.

## Faults across features

| Combination | Minimal failure and distinguishing check |
| --- | --- |
| [Forks, DDL and recovery](fork-recovery.md) | A child forked before the parent commits a new column and a row update must see neither the new column nor its index value. Committed forks survive a second interruption during replay. |
| [Index rebuilds, historical reads and GC](../formal/retained_index.py) | After parent deletion, preserve tombstones, SQL NULLs, column IDs and provenance needed by readers and grandchildren. Recreating a column under the same name must keep its index separate from historical indexes. [Lean](../formal/RetainedIndex.lean) proves selection at any protected cut. [PostgreSQL](../formal/postgres/plans.py) checks old and new plans and rows across REINDEX. |
| [Retries, revocation and leader changes](authority-retry.md) | A create request whose response was lost returns the original ID on retry. Restoring administrative rights does not restore revoked SQL access. |
| [Suspension and wake-up](../formal/wake.py) | Two simultaneous requests share one recovery worker. Reject execution with an old generation, incomplete replay or expired authority. |
| [Publication, archival and reclamation](archive-gc.md) | Trusting the manifest position alone can skip required updates. Compare recoverable rows with independently saved checkpoint information. |
| [Replication and recovery](quorum.md) | Concatenating logs from two replicas with the same update applies it twice. Check the provenance of the log selected at election. [Local recovery](recovery-order.md) also rejects frames never written before the stop. |
| [Checkpoints and WAL](../formal/records.py) | For a valid file followed by two required updates, reject 186 cases including omissions, ordering violations and corruption. Also detect returning only the old file. |
| [Startup and initialization](../formal/store_open.py) | Open a temporary Linux directory through separate descriptors. Reject double acquisition, reinitialization from corrupt identity data, a one-bit error in the database ID, a different valid ID paired with the WAL and switching from HA to local. Check actual process startup and durability under faults on the product. |
| [Connection startup](../formal/postgres/startup.py) | Connect to a dedicated PostgreSQL 18.7 instance over loopback. Verify the certificate, SCRAM-SHA-256, connection target and transaction state. Disable channel binding for this test to select the basic authentication mechanism. |
| [Review, budgets and recovery](../formal/approval.py) | Group deletion of two rows (parent and child) with a sequence change. During reservation and after persistence but before publication, only the original rows, sequence, charges and audit records are visible. A crash leaves no outstanding reservation. A lost reply after commit still produces one charge, one provenance record and one application. Distinguish insufficient permissions from a business rejection retrievable with the same request ID. |
| [Logical write volume](logical-meter.md) | Check values just below, at and above the limit, previously reserved rows, consumed bytes and SAVEPOINT. Never refund independently committed sequence advances. The encoding is a reference example. |
| [Single-key histories](../formal/register.py) | Even when a write with a lost reply may have succeeded or failed, reject stale values after an acknowledged write. Cross-check real-time order and allowed results for two writes and two reads with two independent methods. |

## Running locally

```sh
nix develop -c tools/verify inventory
nix develop -c tools/verify quick
nix develop -c jq '.suites, .invariants.safe_wake' target/evidence/readiness.json
```

`inventory` checks mappings only. `quick` runs experiments. Both use the [readiness checker](../tools/readiness) to write a fresh report. CI's `all` also runs Blood load tests and independent checks. The weekly soak and separate Rust job fall outside this report.

An `observed` result under `reference` means this run detected the fault in the reference check. `candidate` awaits the Blood product, `gaps` lists limitations recorded in AEL and `flows` defines acceptance criteria. Changes to the verification infrastructure require independent review. CI alone cannot assess the integrity of changes that falsify test output or CI itself.
