# Comparing results with PostgreSQL

`nix develop -c tools/verify compat` starts two independent PostgreSQL 18.7 servers in a temporary directory. The regular CI run includes this check. Neither server listens on an external network. Each has its own cluster because some cases create roles. This run calibrates the comparator. Product SQL compatibility remains to be assessed.

## What M3 verifies

A [14-step sequence on the local KV process and PostgreSQL](../formal/postgres/branch_rows.py) reopens every branch after each step and compares keys and values byte for byte. At each fork or snapshot, PostgreSQL copies all rows into a separate table. This establishes agreement on logical rows. M6 tests SQL semantics and the wire protocol separately against the server. Run `tools/verify branches` for [repeated fault tests](native-probe.md).

## What the checks compare

- Replay the [five existing files](../formal/postgres/queries.py) in order, with one connection per file. For each of the 767 messages, first verify that the reference server matches the saved response. Compare the other server's response, including column types, type modifiers, SQL NULLs, command tags, SQLSTATE, diagnostics, and transaction status. Introduce a duplicate row on just one side to confirm the comparator detects it.
- Run [15 upstream regression tests and four isolation tests](../formal/postgres/upstream.py) with pg_regress and pg_isolation_regress. Check the reference server against upstream expectations, then check the other server against the observed reference output for the same inputs. The selection avoids dependencies on test extensions and uses the relevant sections of upstream test_setup.sql for standard seed data.
- On both servers, run five extended query cases, 18 portal cases, and seven cases covering COPY and related operations. Check migrations, integrity, and reconnection for [five ORMs](orm-reference.md). `tools/postgres` continues to compare SQL logs on the reference server alone.
- Run 84 cases from test_transaction.py in the Nix-pinned version of Psycopg. Record the name and reason separately for one pipeline case that upstream marks as inapplicable. Also run 21 upstream Django AtomicTests and 11 view tests from the Flatpages app. Any additional skips, failures, or changes in case counts require review.

## Reading the results

The [comparator](../formal/postgres/compat.py) writes the revision, run mode, individual verdicts, differences, and suite results to `target/evidence/compat.json`. If a failure interrupts the run, later checks remain unexecuted. To reproduce an input, run the file from the start through the relevant line on one connection. Each calibration or candidate run replaces the previous results. CI saves the results of each run separately.

To test a candidate, run `nix develop -c tools/verify compat /absolute/path/to/launcher`. The launcher receives an empty temporary directory as its only argument. It must create a fresh database and a Unix socket named `.s.PGSQL.5432` there, run in the foreground, and exit on SIGTERM. Use the postgres user and a database of the same name, UTF-8, the C locale, UTC, ISO YMD, IntervalStyle postgres, and local trust authentication. The tests create roles and databases, so never forward connections to an existing database. The run records the launcher's hash. Because the launcher can be any program, this test alone cannot establish Phase 1 product acceptance.

The [allowlist](../formal/postgres/known.json) records approved differences. The comparator reports `known` only for an approved case ID whose ordered pair of responses (reference first, candidate second) matches the recorded `digest`. A new difference, a change to an existing difference, or a missing case fails the run. A resolved difference is marked `improved` and the exception must be removed before the run can pass. The run never updates the reference or the allowlist.

## Comparing formal specifications with execution results

The [expression probe](../formal/postgres/expressions_probe.py) compares responses for 4,420 type combinations excluding assignments, plus four boundary cases. The `compare_components` function takes two functions that each accept SQL and return a response in the same format as [observe](../formal/postgres/queries.py). In M5, one of these functions can call the engine directly.

The probe also generates 64 predicates with seed 1807. On seven rows containing NULLs and duplicates, it checks partitioning into TRUE, FALSE, and UNKNOWN (TLP), predicates that include a chosen row (PQS), counts of true results (NoREC), affected rows and final state for SELECT, UPDATE, and DELETE (DQE), replacement of subexpressions with constants (CODDTest), and actual full scans and index scans (DQP). Observing DQP requires PostgreSQL settings and JSON execution plans. The [Lean proof](../formal/Rewrite.lean) covers partitioning and counting for total predicates over finite lists. Evaluation order, side effects, and correctness of the implementation are outside its scope.

[TxProbe](../formal/TxProbe.tla) generates 160 schedules across four isolation levels, one key, and two transactions. The [runner](../formal/postgres/tx_probe.py) releases and rolls back to savepoints, commits and aborts transactions, updates rows, and performs locking reads. In 64 schedules, an observer connection confirms which transaction is actually blocking progress before the next step runs. The runner independently reconstructs the values visible to each statement and checks them against the TLC history and both servers' responses. It rejects eight histories covering dirty reads, incorrect rechecks or rollbacks, and reversed wait dependencies. [Separate tests](transaction-schedules.md) cover multi-key contention and deadlocks.

Use these commands to reproduce individual failures. To include a candidate, insert its launcher immediately after `compat`. Run the regular calibration separately even if replay succeeds.

```sh
nix develop -c tools/verify compat --replay expressions target/evidence/expressions-failure.json
nix develop -c tools/verify compat --replay tx target/evidence/tx-probe.json
```

Hypothesis shrinks the generated expressions. Once a failure reproduces, add its `tree` and `pivot` to the [fixed regression suite](../formal/vectors/rewrite_regressions.jsonl). Future runs check these cases before generating new ones. For transaction histories, the runner uses the saved isolation level and steps to regenerate expected results from TLC.

## Tracking all official PostgreSQL suites

`nix develop -c tools/pg-official` measures Zerolith DB against the entire PostgreSQL 18.7 upstream schedule — 235 `pg_regress` suites from `parallel_schedule` and 130 `pg_isolation_regress` specs from `isolation_schedule` (365 suites total).

- The [suite manifest](../formal/vectors/pg_official_suites.tsv) classifies every upstream suite in schedule order into `application` (target: full compatibility for standard PostgreSQL applications), `staged` (procedural languages, triggers, rules and user-defined routines), and `out_of_scope` (VACUUM, physical storage and WAL internals, C extension ABI, planner `EXPLAIN` formatting and logical replication). The runner rejects missing, extra or reordered entries against the pinned PostgreSQL 18.7 schedules.
- Each run checks both unmodified upstream harnesses (`pg_regress` and `pg_isolation_regress`, validating TAP plans and per-suite verdicts and separating startup/preamble blockers from unexecuted suites) and direct execution across all 365 files (`psql -X -a -q` for regression suites and upstream `isolationtester` for isolation specs, both compared byte-for-byte against frozen upstream `expected/<name>.out` and numbered `expected/<name>_<digit>.out` transcripts). Wire-level result metadata (OIDs, type modifiers, command tags and transaction status frames) continues to be verified separately by `tools/postgres` and `tools/verify compat`.
- Results are written to `target/evidence/pg-official.json` and `target/evidence/pg-official.md`, with complete raw observed transcripts and unified diffs for non-passing suites saved under `target/evidence/pg-official_diffs/`. Passing `--check-floor` enforces the non-regressing baseline in [`official_floor.json`](../formal/postgres/official_floor.json) and rejects any floor reduction relative to `--base-ref` (or `origin/main`), rejecting any server crash, incomplete harness schedule, dropped suite pass or reduced result count. Run `nix develop -c tools/pg-official --calibrate` to verify the runner against disposable PostgreSQL 18.7 clusters using the upstream `regression` and `isolation_regression` database names.

On a two-parent merge to `main`, the official suite workflow can link to a successful PR run from this repository. Its PR head must match the second parent, its comparison base must match both the previous tip and the first parent, and the artifact must identify the same checked-out Git tree and run attempt. Missing or expired evidence, a changed tree, or an unavailable API triggers a fresh run. Manual and scheduled runs always execute the suites. The separate Verification workflow still collects evidence for the current run and revision.
