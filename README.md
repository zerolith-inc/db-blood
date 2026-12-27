# Zerolith DB

[Phase 1 確認用仕様（日本語）](docs/phase-1.md) · [PostgreSQL互換性の詳細と実測例](docs/postgres-compatibility.md) · [実装前の検証範囲と境界例](docs/verification-map.md)

Zerolith DB targets a self-hosted, branchable PostgreSQL-compatible database
written in Blood. The repository currently contains specifications, formal models
and verification fixtures. The Blood server and CLI are still to be built.
Rust is used for independent checks. The commands below run those checks.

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
| [Local replay](.ael/recovery_order.k) | Distinguish surviving log records, sync, publication and acknowledgement. | [Two local batches and repeated restart](formal/RecoveryOrder.tla). |
| [PostgreSQL](.ael/postgres.k) | Wire sessions, SQL, catalogs, privileges and nine client workflows. | Reference server only. |
| [Agent workspaces](.ael/control.k) | Tenant isolation, CLI, API, branch grants, TTL, request replay and activity. | [Dispatch and expiry](formal/Admission.tla) and [history window laws](formal/HistoryWindow.lean). Server checks pending. |
| [Key order](.ael/key_order.k) | Ordered composite keys and null placement. | [Lean framing laws](formal/KeyOrder.lean) and [PostgreSQL ordering and COPY checks](formal/postgres/transfer.py). |
| [Record validation](.ael/records.k) | Block boundaries, compaction and retention. | [Finite binary example](formal/records.py) with corrupted and truncated records. |
| [Branch oracle](.ael/branch_oracle.k) | Forks, pins, collection and two-sided diffs. | [Independent full-copy and delta models](formal/branch_oracle.py). |
| [Quorum](.ael/quorum.k) | Majority durability, promotion and rejoining. | [Three members, one leadership change](formal/Quorum.tla). |
| [Query oracles](.ael/query_oracles.k) | Relational rewrites and serial witnesses. | [Bag comparisons and observed histories](formal/postgres/query_oracles.py). |
| [Storage](.ael/storage.k) | Versioned WAL, immutable sorted runs, range reads and cache eviction. | Pending physical storage tests. |
| [Self-hosting](.ael/host.k) | Blood implementation, deployment profiles, archive restore and compute lifecycle. | Pending real process and storage tests. |
| [Transactions](.ael/transactions.k) | READ COMMITTED captures a view for each ordinary SELECT. Private writes override the view. Commit publishes the whole batch. | [Transaction.tla](formal/Transaction.tla) interleaves a two-row writer with a reader, commit, abort and a fresh statement. |
| [Branches](.ael/branches.k) | Fork pins the parent cut, including committed changes awaiting upload. Dropping an ancestor retains dependencies of live descendants. | [Retention.tla](formal/Retention.tla) checks that a grandchild still masks a deleted value when WAL, checkpoint and drop operations interleave. |
| [Commit and recovery](.ael/commit.k) | One database orders branch events and commits. Acknowledgement follows durability and publication. Local mode assumes disk survival. Three-node mode requires durable majority agreement. | [Commit fixture](crates/verification/tests/commit.rs) checks one simulated log and concurrent single-key histories. |
| [Visibility](.ael/visibility.k) | Each child inherits a snapshot and can override it with a value or tombstone. | Lean, TLC, Rust, Verus, Kani, Miri, Loom, proptest, cargo-fuzz and PostgreSQL exercise complementary parts of this example. |

Run `ael vet` for declared gaps. The finite models do not establish the behavior
of a future engine. Storage faults, replica elections and a live SQL server
need separate integration tests.

## Start here

Use an unprivileged account on x86-64 Linux with Git and Nix (flakes and nix-command enabled).
The first setup needs network access. The flake provides AEL, Lean, TLC, Alloy 6, PostgreSQL, Python with Psycopg, Alembic, SQLAlchemy and Django,
Ruby with Active Record, Node.js with Drizzle and Prisma,
Rustup, Verus, cargo-fuzz, cargo-mutants and lint tools. Rustup installs the toolchains under your account.
Kani downloads its own compiler and CBMC bundle on first use.

```sh
nix develop
tools/verify setup
tools/verify all
```

For subsequent runs use `nix develop -c tools/verify all`. The GitHub Actions workflow
uses the same commands on a Nix-enabled self-hosted runner for trusted branches.
The checks can also run independently.

| Command | Evidence |
| --- | --- |
| `tools/verify quick` | AEL bindings and pins, shell and workflow lint, Rust formatting and Clippy, Lean proofs and generated cases, TLC, Alloy, Rust tests, PostgreSQL |
| `tools/verify proofs` | Verus proves the postcondition directly on Rust’s `visible` function. Kani checks it for all optional byte values. Miri runs the vector test and its parser. |
| `tools/verify mutations` | cargo-mutants replaces the return value of `visible` in temporary copies and runs the tests. See `mutants.out/` for results. |

## PostgreSQL reference

Run `nix develop -c tools/postgres` to check the oracle alone. This also runs
in `quick`. The disposable cluster listens on a private Unix socket. The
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
results separately once the Blood server exists.

## Faults and replay

`tools/verify simulation` runs the commit integration tests also included in
`quick`. Each of 64 seeds schedules overlapping reads, a pre-sync disk failure,
a lost response after durability and crashes after acknowledgement. Recovery
rebuilds volatile state from the synchronized log prefix. Porcupine checks
whether the client history admits a legal single-key order. An unknown outcome
can mean success or failure until a read rules one out. Negative tests reject
stale reads after success and missing or reordered records. This is a bounded
Jepsen-style history check without a live Jepsen cluster.

```sh
ZEROLITH_SEED=42 tools/verify simulation
tools/verify fuzz
```

The fuzz gate runs 10,000 inputs against four reusable branch slots with a
fixed seed. It compares each operation to an eager-copy oracle. Replay any
failure with `cargo +nightly-2026-12-20 fuzz run visibility <artifact-path>`
using the path reported under `fuzz/artifacts/visibility/`. Preserve a minimized
counterexample as a regression before fixing it.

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
   model. It checks the abstract transitions independently of Rust.
3. [Rust](crates/verification/src/tests.rs) replays the cases. proptest compares
   random operation sequences with an eager copy. Loom explores a small concurrent
   publication example. Keep minimized regressions under version control.
4. [PostgreSQL](tools/postgres) replays the same cases as INSERT, UPSERT and DELETE
   in a temporary cluster on a private Unix socket. This exercises the reference
   server and checks row outcomes. PostgreSQL compatibility tests need a second
   server once the database exists.

The visibility fixture carries its Verus postcondition inline. AEL pins that
small file in full so a weakened annotation also triggers review.

AEL checks references and detects changed pins. It does not execute proofs.
Review changes to specifications and verifier pins together with the corresponding
evidence. The workflow validates the checked-out revision. Protecting changes to
the specification against a different Git revision requires repository review rules.
