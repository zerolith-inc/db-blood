# Zerolith DB

[Implementation milestones](docs/milestones.md) · [Phase 1 specification](docs/phase-1.md) · [PostgreSQL compatibility and examples](docs/postgres-compatibility.md) · [Verification scope and edge cases](docs/verification-map.md)

Zerolith DB is a self-hosted, branchable PostgreSQL-compatible database project in **Blood**.
The [branchable KV engine](docs/branch-kv.md) supports atomic batches, historical reads,
named snapshots, two-sided diffs and local recovery from shared immutable runs and WAL.
The [transaction engine](pkg/transactions/engine.blood) adds statement snapshots, private changes, savepoints and lock waits.
The [SQL executor](pkg/executor/session.blood) runs the Phase 1 demo directly on local branches.
Run `nix develop -c blood test --engine native -k executor` for SQL and
`nix develop -c tools/verify branches` for process recovery.
Run `zerolith start` for a local PostgreSQL protocol server. With no arguments the
executable prints the twelve fork visibility witnesses.

## Start here

Use an unprivileged x86-64 Linux account with Git and Nix (flakes and nix-command).
Nix fetches Blood 0.0.25, Clang and the verification tools on first use.
The root package builds and runs without Cargo or Rustup.

```sh
nix build
nix run
nix develop
blood check
blood test
blood run
```

### Run the local server checks

On Linux, the following test creates a temporary database and credentials, connects
with psql and libpq, and verifies recovery after normal and forced shutdown.
The test checks the specific startup errors for a second writer and a damaged store.

```sh
nix build
nix develop -c python3 -I formal/local_process.py result/bin/zerolith
nix develop -c python3 -I formal/extended_process.py result/bin/zerolith
nix develop -c python3 -I formal/psql_dml.py result/bin/zerolith
nix develop -c python3 -I formal/psql_process.py result/bin/zerolith
nix develop -c python3 -I formal/bytea_process.py result/bin/zerolith
nix develop -c python3 -I formal/int4_process.py result/bin/zerolith
nix develop -c python3 -I formal/lower_bound_process.py result/bin/zerolith
nix develop -c python3 -I formal/jdbc_process.py result/bin/zerolith
nix develop -c python3 -I formal/sqlalchemy_process.py result/bin/zerolith
nix develop -c python3 -I formal/alembic_process.py result/bin/zerolith
nix develop -c python3 -I formal/active_record_process.py result/bin/zerolith
nix develop -c python3 -I formal/schema_process.py result/bin/zerolith
nix develop -c python3 -I formal/session_process.py result/bin/zerolith
nix develop -c python3 -I formal/field_metadata_process.py result/bin/zerolith
nix develop -c python3 -I formal/catalog_joins.py result/bin/zerolith
nix develop -c python3 -I formal/catalog_not_null.py result/bin/zerolith
```

For a persistent database, set `ZEROLITH_ADMIN_FILE` to a private file (mode
0600) outside the data directory containing one PostgreSQL SCRAM-SHA-256
verifier with at least 4096 iterations. Use the matching password in psql.
The server creates the data directory if absent. An existing directory must
be private (0700) and either empty or a valid local store.

```sh
ZEROLITH_ADMIN_FILE="$HOME/.config/zerolith/operator" result/bin/zerolith start --data-dir zerolith-data --port 5432
# In another shell with PostgreSQL 18
psql -X -W 'host=127.0.0.1 port=5432 user=postgres dbname=main sslmode=disable require_auth=scram-sha-256' \
  -c 'CREATE TABLE example(k bigint PRIMARY KEY); INSERT INTO example VALUES (1); SELECT * FROM example'
```

This step of M6 serves the local administrator on IPv4 loopback and supports
Simple Query for the demo SQL subset. The [extended query check](formal/extended_process.py)
also exercises libpq 18.7 `exec_params`, `prepare` and `exec_prepared`
with SELECT, DDL and DML statements. INSERT VALUES and column
equality accept bigint, text and bytea parameters in either format, including NULL.
SELECT also supports an inclusive lower bound on these columns. Bind selects
text or binary results. The [pgJDBC pool check](formal/jdbc_process.py) tests
prepared statements, temporary tables, binary results and physical connection
reuse after rollback on PostgreSQL 18.7 and Blood. The [SQLx pool check](verification/rust/README.md)
also forces a reconnect and verifies committed binary rows on `main`.
The raw protocol
checks interleave named and unnamed SELECT portals with different batch
sizes and per-column formats.
The first Execute scans the Bind snapshot once. Later requests reuse the
remaining rows and sort order after checking branch access again. An exact
limit yields PortalSuspended even on the last row. Execute(0) drains the
rest. The SELECT tag counts only the completing batch. A drained portal
still supports Describe and returns SELECT 0 on another Execute until
replacement, Close or transaction end.
Flush makes responses available. Inside BEGIN, a Simple Query after Flush
reports its own transaction status. Sync leaves the write private until COMMIT.
An empty Simple Query drops the unnamed statement but keeps the portal.
For an implicit transaction, send Sync to publish successful writes before
switching to Simple Query. Blood rejects the unsynchronized switch with
0A000. On PostgreSQL 18.7, INSERT, Flush, Simple Query SET and Sync reported
T then I without publishing the row. The next INSERT failed with XX000,
`StartTransactionCommand: unexpected state STARTED`.
Prepared statements survive transaction end. Closing or reusing a statement
name preserves each portal's values, snapshot, formats and next row.
`INSERT ... VALUES ... RETURNING` accepts column names and `*` in any order.
The first Execute stages all rows. Closing a suspended portal discards unread
results and leaves the writes in the transaction. The `INSERT 0 n` tag counts
only the rows sent by the completing Execute.

Simple and extended queries support SAVEPOINT, ROLLBACK TO and RELEASE in
an explicit transaction. The most recent matching name wins. ROLLBACK TO
restores private changes and the previous application_name, including
SET LOCAL overrides. RELEASE keeps changes private until the outer COMMIT.
See the [savepoint and portal checks](formal/savepoint_process.py).

A client can cancel a lock wait. Uninterrupted computation still runs to
completion on the event loop. TLS, branch credentials and the management
CLI remain separate acceptance targets.

Before changing behavior, [choose the counterexample and enable the local Git hook](docs/preflight.md#before-implementation).
The [db-verification skill](.agents/skills/db-verification/SKILL.md) walks through the same process for agents.

The [Blood workspace](workspace.blood) includes the root executable and `pkg/*`.
[types](pkg/types/identity.blood) defines scoped snapshot identities.
[runtime](pkg/runtime/runtime.blood) groups live and simulated providers.
Request individual services in engine code and select providers at the entry point.
The [runtime tests](runtime_tests.blood) exercise a local file and loopback TCP,
then use the same probe under the VM with deterministic tasks and injected faults.

Both `nix run` and `blood run` print the [12 visibility cases](formal/vectors/visibility.tsv).
The release build checks every field against the Lean output.

| Run inside `nix develop` | Coverage |
| --- | --- |
| `tools/verify blood` | Workspace lint, VM replay, native I/O, 256 byte cases and release output |
| `blood test --engine native -k transactions -k locks` | [Concurrent KV schedules](docs/transaction-schedules.md), lock matrix, branch isolation and restart |
| `tools/verify branches` | [Branch KV](docs/branch-kv.md) against eager copies, generated histories, process kills, compound faults, checkpoint reuse and damage. Also runs in `kv`. |
| `tools/verify kv` | [Local store](docs/verification-tools.md) — TLC-generated crash schedules, native trace validation, SimDisk replay, damaged logs and Lean revision lookup. Also runs in `blood`. |
| `tools/verify before [target]` | List AEL targets or inspect one operation (`branches::fork`) or invariant (`branch_cut`). Preserves the last execution report. |
| `tools/verify inventory` | [Prerequisites and verification inventory](docs/preflight.md) · Check all AEL assignments without running experiments |
| `tools/verify compat` | [PostgreSQL comparison](docs/compatibility-checks.md) on independent disposable clusters |
| `tools/verify quick` | Blood, AEL, lint, Lean, TLC, Alloy, Z3, generated histories, file recovery and PostgreSQL |
| `tools/verify simulation` | Kill a file writer at 13 boundaries and replay traces against TLA+ |
| `tools/verify stress` | Native guard and sanitizer runs plus 10,000 VM histories |
| `tools/verify independent` | Three local PostgreSQL replicas, SQLancer, Elle and Apalache |
| `tools/verify all` | CI runs quick, stress and independent on trusted revisions |
| `tools/verify soak 60` | One minute of pgbench followed by restart and reconciliation. Weekly CI uses 3,600 seconds. |

See [Choosing verification methods and understanding their limits](docs/verification-tools.md) and the separate
[comparison workspace](verification/rust/README.md). CI runs those Rust fixtures in their own job.

## Database contracts

| AEL source | Contract | Current evidence |
| --- | --- | --- |
| [Phase 1](.ael/phase1.k) | Release scope, library boundaries and end-to-end acceptance scenarios. | Planned product checks. |
| [Reviewed changes](.ael/agent_work.k) | Explicit approval, validation and shared limits. | [Three-way rules](formal/Changes.lean), [review](formal/Review.tla), [budgets](formal/Budget.tla) and [target SQL](formal/postgres/review.py). |
| [Workspace protection](.ael/workspaces.k) | Masked copies, attribution, checkpoints and retained bytes. | [Bounded Alloy lineage checks](formal/Masked.als). |
| [Failure replay](.ael/simulation.k) | Runtime boundaries, outcome lookup, failure schedules and independent checks. | [Tracked transaction model](formal/Outcome.tla). Product replay pending. |
| [Query semantics](.ael/semantics.k) | Results, types, errors and transaction status per frontend message. | [Simple Query transcripts](formal/postgres/queries.jsonl) from PostgreSQL 18.7. |
| [Type resolution and predicates](.ael/expressions.k) | Expression contexts, errors and three-valued logic. | [Lean laws](formal/Predicates.lean), [SQL consumers](formal/postgres/predicates.py) and [ordered type pairs](formal/postgres/resolution.py). |
| [SQL boundaries](.ael/boundaries.k) | Query composition, containers, migrations, privileges, catalog introspection and index visibility. | [Recorded responses](formal/postgres/boundaries.jsonl), [migrations](formal/postgres/migrations.jsonl), [roles and metadata](formal/postgres/catalog.jsonl) and [access path comparisons](formal/postgres/plans.py). |
| [Contention](.ael/contention.k) | Wait queues, savepoint rollback, foreign keys and serialization outcomes. | [Observed wait edges and committed rows](formal/postgres/contention.py). |
| [Portals](.ael/portals.k) | Batches, response order and lifetime across savepoints and Sync. | [Protocol frames](formal/postgres/portals.py) and [finite SELECT portal model](formal/Portals.tla). |
| [Sessions](.ael/sessions.k) | Savepoints, cursor lifetime, DDL visibility, prepared plans and extended protocol recovery. | [Session transcripts](formal/postgres/sessions.jsonl), [libpq cycles](formal/postgres/extended.py) and [a finite Sync model](formal/Extended.tla). |
| [Isolation and locks](.ael/isolation.k) | Four isolation names, lock conflicts, rechecks and timeout behavior. | [Reference schedules](formal/postgres/isolation.py) on independent connections. |
| [ORM workloads](.ael/orm_reference.k) | Native migrations, relations, rollback and reconnect. | [Five PostgreSQL clients](docs/orm-reference.md) with captured SQL and an independent check of generated constraints. |
| [Fork order](.ael/fork_order.k) | Distinguish fork request, publication and parent acknowledgement. | [Two-row interleavings](formal/ForkOrder.tla). |
| [Local replay](.ael/recovery_order.k) | Distinguish surviving log records, sync, publication and acknowledgement. | [Two local batches and repeated restart](formal/RecoveryOrder.tla), [Blood process tests](tools/kv-recovery). |
| [PostgreSQL](.ael/postgres.k) | Wire sessions, SQL, catalogs, privileges and nine client workflows. | [Direct SQL](pkg/executor/direct_tests.blood) on local branches and PostgreSQL reference checks. The [client matrix](docs/phase-1.md) covers psql, pgJDBC and SQLx workflows on `main`. The post-fork client runs remain pending. |
| [Agent workspaces](.ael/control.k) | Database and branch grants, CLI, API, TTL, request replay and activity. | [Dispatch and expiry](formal/Admission.tla) and [history window laws](formal/HistoryWindow.lean). Server checks pending. |
| [Key order](.ael/key_order.k) | Ordered composite keys and null placement. | [Lean framing laws](formal/KeyOrder.lean) and [PostgreSQL ordering and COPY checks](formal/postgres/transfer.py). |
| [Record validation](.ael/records.k) | Block boundaries, compaction and retention. | [Finite binary example](formal/records.py) with corrupted and truncated records. |
| [Branch oracle](.ael/branch_oracle.k) | Forks, pins, collection and two-sided diffs. | [Full-copy and delta models](formal/branch_oracle.py) and [native recovery](formal/branch_process.py). |
| [Quorum](.ael/quorum.k) | Majority durability, promotion and rejoining. | [Three members, one leadership change](formal/Quorum.tla). |
| [Query oracles](.ael/query_oracles.k) | Relational rewrites and serial witnesses. | [Bag comparisons and observed histories](formal/postgres/query_oracles.py). |
| [Storage](.ael/storage.k) | Versioned WAL, immutable sorted runs, range reads and cache eviction. | Local WAL and memory index tested. Local immutable runs checked. Object storage pending. |
| [Self-hosting](.ael/host.k) | Blood implementation, deployment profiles, archive restore and compute lifecycle. | Pending real process and storage tests. |
| [Transactions](.ael/transactions.k) | READ COMMITTED captures a view for each ordinary SELECT. Private writes override the view. Commit publishes the whole batch. | [Transaction.tla](formal/Transaction.tla) interleaves a two-row writer with a reader, commit, abort and a fresh statement. |
| [Branches](.ael/branches.k) | Fork pins the parent cut, including committed changes awaiting upload. Dropping an ancestor retains dependencies of live descendants. | [Retention.tla](formal/Retention.tla) checks that a grandchild still masks a deleted value when WAL, checkpoint and drop operations interleave. |
| [Commit and recovery](.ael/commit.k) | One database orders branch events and commits. Acknowledgement follows durability and publication. Local mode assumes disk survival. Three-node mode requires durable majority agreement. | [Commit fixture](verification/rust/crates/verification/tests/commit.rs) checks one simulated log and concurrent single-key histories. |
| [Visibility](.ael/visibility.k) | Each child inherits a snapshot and can override it with a value or tombstone. | Blood, Lean, TLC, PostgreSQL and independent reference tests exercise complementary parts of this example. |

Run `ael vet` for declared gaps. The finite models do not establish the behavior
of the running engine. Check the separate process tests for storage faults
and local SQL. Replica elections still need live integration tests.

## PostgreSQL reference

Run `nix develop -c tools/postgres` to check the oracle alone. This also runs
in `quick`. The main disposable cluster listens on a private Unix socket. A separate
loopback-only cluster verifies libpq startup over TLS with SCRAM-SHA-256. The
reference uses UTF-8, C locale and UTC. Each Simple Query transcript starts a new session. Each line contains
one simple Query message, its ordered responses and the resulting connection
state. Fields record name, built-in type OID and type modifier. A JSON null
represents SQL NULL. Keep statement boundaries and compare exact rows only
when the workload determines them. The separate session tests include all
ordered table and row lock pairs, concurrent writes and extended bindings.
Errors retain SQLSTATE, character position and available object diagnostics.
The extended checks use libpq pipelines to distinguish statement success from
commit at Sync. The Extended model covers a single Boolean row and one connection,
excluding savepoints and transaction boundaries inside a cycle. The separate
Portals model covers two named SELECT portals with one savepoint level.
The type matrix uses a header per operation, followed by rows keyed by the
left operand. Each cell stores a type OID, modifier and value, or an error
marker, SQLSTATE and position. The verifier reconstructs every input from
the ordered sample set and checks each matrix coordinate.

The ORM checks create five private databases in that cluster. Nix provides
the pinned client dependencies. Prisma generates its client and migration
under the temporary directory. The server logs the SQL it receives for these
fixtures. These statement traces are distinct from Simple Query responses.

Review reference changes against the pinned PostgreSQL server before repinning.
The fixture never replaces its expectations on a test run. Record candidate
results separately for each Blood server revision.

## One contract across tools

The [AEL specification](.ael/visibility.k) distinguishes an inherited value, a local
write and an explicit deletion. A child reads the captured value even after its
parent changes. A deletion masks the captured value.

1. [Lean](formal/Visibility.lean) proves deletion and override properties and emits
   a [TSV fixture](formal/vectors/visibility.tsv) with an absent base and both byte
   boundaries. The four columns are base, operation, argument and expected value.
   After an intentional spec change regenerate with
   `lean -DwarningAsError=true --run formal/Visibility.lean > formal/vectors/visibility.tsv`.
2. [TLC](formal/Visibility.tla) explores a finite fork, parent write and child write
   model independently of the implementation.
3. [Blood](visibility_tests.blood) checks generated edits against an eager copy.
   The [executable](main.blood) applies [the same function](visibility.blood) to the frozen cases.
4. [PostgreSQL](tools/postgres) replays the same cases as INSERT, UPSERT and DELETE
   in a temporary cluster on a private Unix socket. This exercises the reference
   server and checks row outcomes. The local server test replays its own
   connection and recovery scenarios on the Blood executable.

AEL pins the Blood package, compiler definition, tests and runners. Use
`tools/evidence <base-revision>` to check previous bindings and reference inputs.
When Blood changes, each revision runs its own test suite. The check compares executed
test declarations, labels and case counts across packages. It never links old tests
against current internal APIs. Keep the regression cases when refactoring. Review
changes to the checks themselves separately from the implementation. A test label
or declaration hash change (even a reordered call in a test) fails the baseline
check. Repinning alone cannot approve a replacement. Review its inputs and
negative controls before updating the verifier.

Target the latest stable PostgreSQL application behavior, currently pinned to
PostgreSQL 18 for this project. Review and update the reference before changing
major versions. Until the first stable Zerolith DB release, our own APIs and disk
formats can change without backward compatibility. Keep regression coverage
throughout development. From stable release onward, track compatibility of
published interfaces and persisted formats across upgrades.
