# Phase 1 implementation milestones

M5 supports direct SQL. M6 adds local `psql` and CLI access. M8 passes [all acceptance flows](../.ael/phase1.k) for Phase 1.

Complete the milestones in order. Independent implementation and verification for M6, M7 and M8 may proceed in parallel. Prioritize dependencies that block other changes and acceptance procedures that have yet to run against the product.

Check off a milestone only after reproducing its acceptance criteria with the Blood implementation. Link to the procedure and results. A passing check for one component does not establish acceptance of an integrated workflow. The package names indicate where most of the implementation belongs.

## Persistence and branching

- [x] **M1 Blood workspace and runtime**

  Group the root executable package and `pkg/*` in one workspace. Put shared IDs and versions in `types`. Define [an interface for switching between real and simulated environments](../.ael/simulation.k) for clocks, randomness, scheduling and I/O.

  **Acceptance criteria** — Use Nix to check and test the entire workspace. Release output must match the [12 existing cases](../formal/vectors/visibility.tsv). Splitting packages must preserve what the tests verify and how many tests run. The same input and fault order must reproduce the same result.

  **Results** — `nix develop -c tools/verify blood` verified 5 VM tests, 4 native tests, all 256 byte values and the release output. The [runtime tests](../runtime_tests.blood) transferred one byte using a real file and loopback TCP. On the VM, they recorded a read error, a connection timeout and a successful transfer after recovery, then replayed the trace twice. They also detected unused entries in the randomness trace. Database recovery testing starts in M2.

  The [verification tool](../tools/evidence) checks execution floors, frozen oracle baselines and full Blood test completion on the candidate workspace without freezing internal test declaration hashes across internal API changes. We aim for application compatibility with the latest stable PostgreSQL release and currently use version 18 as the baseline. Until the first stable release, Zerolith DB generally makes no backward compatibility guarantees for its own APIs or storage formats.

- [x] **M2 Locally persistent versioned KV store**

  Implement versioned point and range reads in `storage`, log writes and synchronization in `wal`, and per-database ordering, atomic batch publication and recovery in `commit`.

  **Acceptance criteria** — Interrupt a multi-key update [before and after sync, publication and acknowledgment](recovery-order.md). Acknowledged updates must survive, and partial updates must never become visible. Repeated recovery must produce the same result and detect corruption in the committed range.

  **Results** — `nix develop -c tools/verify kv` covered 14 forced process terminations, 185 ways to truncate the uncommitted tail and 555 cases of missing data after persisting the commit position. See [operations and recovery guarantees](local-kv.md) for read examples and fault conditions.

- [x] **M3 Branchable KV store**

  Manage fork points, named snapshots, diffs and history retention in `branches`. Share the parent's immutable files and committed WAL and store only the child's changes separately.

  **Acceptance criteria** — Create a branch without waiting for a full copy or an external transfer. Reads and diffs in the example below must match the [full-copy reference model](branch-oracle.md), including after a restart.

  **Results** — `nix develop -c tools/verify branches` compared [14 steps](branch-kv.md) against full copies. The checks covered four forced terminations, reuse of parent files, reclamation of obsolete updates and startup refusal when a required file is corrupt.

### M3 walkthrough

1. Commit `1=base` and `2=keep` on `main` and fork `trial` before flushing to an immutable file.
2. Update `main` to `1=parent`. On `trial`, delete key 1 and update key 2 to `2=child`.
3. Save a snapshot of `trial` and create a grandchild, `leaf`. Delete `trial` and restore the snapshot to a different branch.
4. Once the history retention period has elapsed, compact files, reclaim space and kill the process. After restarting, verify the following results with both point reads and range scans.

| Branch | Key 1 | Key 2 |
|---|---|---|
| `main` | `parent` | `keep` |
| `leaf` and the restored branch | absent | `child` |

## SQL and application connections

- [x] **M4 Transactional KV store**

  Implement per-statement snapshots, uncommitted changes, locks and SAVEPOINT in `transactions`.

  **Acceptance criteria** — In [concurrent schedules](transaction-schedules.md), each transaction must see its own changes while other transactions' uncommitted changes remain invisible. Under READ COMMITTED, the next statement must be able to observe another transaction's commit. Rolling back to a SAVEPOINT must have a distinct effect from aborting the entire transaction.

  **Results** — `nix develop -c blood test --engine native -k transactions -k locks` verified 53 cases covering [transaction visibility](../pkg/transactions/transactions_tests.blood), [restart with real files and waiter wakeup](../pkg/transactions/recovery_tests.blood), [80 pairs of row and table lock modes](../pkg/locks/modes_tests.blood), [wait order, cancellation and cycles](../pkg/transactions/conflict_tests.blood), and [interrupted commits and two rounds of recovery](../pkg/transactions/commit_tests.blood). We assess [coverage at the KV layer](transaction-schedules.md#coverage-in-bloods-key-value-layer) and acceptance over SQL connections separately.

- [x] **M5 Direct SQL execution in the engine**

  Connect `parser`, `catalog`, the [planner](../pkg/executor/planner.blood) and `executor` to create tables and indexes, read and write rows and add columns.

  **Acceptance criteria** — Run the SQL from the [first demo](phase-1.md) and change rows and columns independently on parent and child branches. Full scans and index scans must agree. Compare results, including DDL rollback, with [observations from PostgreSQL 18](postgres-compatibility.md).

  **Results** — `nix develop -c blood test --engine native -k executor` verified 53 cases. The [direct execution tests with real files](../pkg/executor/direct_tests.blood) sent the same 73 Query messages to the engine and PostgreSQL 18.7 and compared both full scans and index scans for 29 of them. The [restore tests](../pkg/executor/retention_tests.blood) reopened the store twice after ancestor deletion and history reclamation and checked columns, rows and indexes. See [verification coverage and remaining limitations](verification-map.md#m5-branching-and-ddl).

- [x] **M6 Local SQL server and management CLI**

  Connect `session`, `pgwire`, `control`, `cli` and `host`.

  **Acceptance criteria** — Start the server with `zerolith start` on a clean Linux system and load initial data with `psql`. Create branches and inspect diffs through the CLI and management API. Credentials restricted to a work branch must fail to connect to `main`. Both parent and child must retain the correct rows, columns and indexes after restart. Verify [customer isolation](../.ael/branch_scope.k) with identically named work branches, connections after access is revoked, changes to branch protection, exports and imports.

  **Results** — `nix develop -c tools/verify blood` ran the [release server](../formal/local_process.py) on fresh Linux data directories. [Workspace checks](../formal/local_workspace.py) loaded rows with `psql`, compared CLI and HTTP diffs, and verified parent and child rows, columns and indexes across two forced restarts. SQL credentials for `A/staging` could not open `main` or `B/staging`. Protection changes and revocation on live connections passed. Two restricted management principals saw only their own branches, snapshots, history and diffs, and lost access on revocation, expiry and branch retirement. [Operator checks](../formal/local_portable.py) created empty databases, moved a historical view after source removal and recovered both operations after a killed CLI or a lost reply. They also moved a work branch with 20 column types, standalone sequences, constraints, a view and a row policy through restart, export and import. Rows, types, ordering, errors and the next sequence values matched PostgreSQL 18.7. A masked copy kept its policy revision and label and restarted its sequences. The [TLS check](../formal/tls_process.py) used `sslmode=verify-full` with SCRAM and HTTPS management. [Agent work](../formal/agent_work_process.py) and [workspace protection](../formal/workspace_protection_process.py) checks covered staged reviews, approvals, masked roots, shared budgets, provenance, retention and tracked SQL outcomes across SIGKILL.

  SCRAM has no channel binding. All local clients share one Unix account. A review blocks any change to a standalone sequence. A session with a row or byte budget cannot use sequences and supports only the DDL listed in [catalog charges](logical-meter.md#catalog-and-sequence-encoding-v2).

## Failure handling and Phase 1 acceptance

- [x] **M7 S3, replication and operations**

  Implement asynchronous archiving and restore in `host` and `storage`, and three-node consensus and leader changes in `replication` and `commit`.

  **Acceptance criteria** — Run [failure tests for all three configurations](../.ael/phase1.k) with real processes. Branching must work during S3 transfers. After disk loss, restore to the [reported external recovery point](archive-gc.md). Losing [quorum](quorum.md) must stop writes and reads of the latest state. Acknowledged updates must survive recovery. After a restart, leader change or resume from optional suspension, hold requests until recovery and authorization checks finish.

  **Results** — `nix develop -c tools/verify acceptance three-profiles` runs release processes in `local`, `single_s3` and `ha_s3` and audits the saved client histories against acknowledged commits. The [local server](../formal/local_process.py) reopened after SIGKILL. The [single writer](../formal/single_server.py) completed a slow WAL upload and shut down during a stalled request. Both [single](../formal/s3_restore.py) and [replicated](../formal/ha_server.py) writers recovered a branch created during upload. The HA checks fenced reads and writes without a majority, raced stale and current operator logins across promotion and restart, and caught up a lagging member with 4 MiB of new row data. After loss of all three disks, an isolated writer restored exactly position 6. An occupied or unreachable archive was refused before any file reached the member directory. Nine management outcomes, branch grants, a revocation, an approval, a masked root, a tracked commit, spent work and index lookups matched the committed trace after promotion and restore.

  All processes shared one Linux host with a loopback S3 server. An operator directs promotion. Automatic suspension is unavailable, so resume from suspension is untested. Separate hosts, authenticated remote storage and replicated checkpoints remain outside these results.

- [x] **M8 PostgreSQL compatibility and Phase 1 acceptance**

  Verify the [required operations for nine clients](phase-1.md), SQL, isolation levels and wire protocol compatibility, [agent permissions, budgets and change reviews](agent-work.md), failures and recovery together.

  **Acceptance criteria** — Pass every procedure referenced by [`phase_one_acceptance`](../.ael/phase1.k). Record the revision, inputs, environment, results and limitations. Do not count a case as passing if only the reference model succeeds, the product lacks the implementation or the test has yet to run.

  **Results** — `nix develop -c tools/verify acceptance full` passed 40 of 40 workflows with no gaps. They cover the three profiles, customer isolation, portable SQL, agent work, masking, TLS, [COPY and connection reset](../formal/transfer_process.py) and all nine clients on both `main` and a work branch. The [SQL report](../formal/postgres/surface_report.py) matched 761 of 761 Simple Query messages and 12 of 12 row policy cases on PostgreSQL 18.7. The run writes the revision, executable digests, inputs, environment, client versions and limitations to `target/evidence/phase1-acceptance.json` and refuses uncommitted changes. Repeat it on the revision you intend to use.

  **These counts describe fixed inputs and client workloads, not general SQL coverage.** The server refuses other SQL with `0A000`. Examples are `BETWEEN`, `now()`, `lower()`, `CREATE TABLE AS` and stored functions. [COPY and TRUNCATE](phase-1.md#copy-truncate-and-changes-to-relation-names) and `sum`, `avg`, `min` and `max` over `numeric` match PostgreSQL. See [column types](phase-1.md#column-types) and the [verification map](verification-map.md#phase-1-acceptance) for the remaining limits.

At each milestone, review the [verification scope and counterexamples](preflight.md) before changing behavior. See the [development guide](development.md) for commands.
