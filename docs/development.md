# Development and verification

Run the commands below from the repository root. For a first look, [try the branch demo](../README.md#try-a-branch).

## Start here

Use an unprivileged Linux (`x86_64`, `arm64`) account with Git and Nix (flakes and
nix-command) to build and run the local server. Apple Silicon macOS (`arm64`) can
build the Nix package and open `nix develop`, though persistent local storage still
relies on Linux `/proc/self/fd` path pinning. The full verification shell
(`devShells.x86_64-linux.default`) targets x86-64 Linux.
The root package builds and runs without Cargo or Rustup.

```sh
nix build --no-link
nix run
nix develop
blood check
blood test
blood run
```

To build the OCI container image locally on Linux (`x86_64` or `arm64`):

```sh
img=$(nix build .#container --no-link --print-out-paths)
docker load < "$img"
```

Multi-architecture container images (`linux/amd64`, `linux/arm64`) are published
to `ghcr.io/zerolith-inc/db` (the current M6 local server binds IPv4 loopback
only, so use `--network host` on Linux or connect from inside the container), and
portable Linux release archives (`linux-x86_64`, `linux-arm64`) are attached to
tagged GitHub Releases.

Use `--no-link` when building with Nix. A plain `nix build` creates a
`result` symlink in the package root. Blood 0.0.28 refuses to load a package
containing that link. If a previous build left one, inspect it with
`ls -ld result` and remove the Nix output link with `unlink result`.

## Run the local server checks

On Linux, the following test creates a temporary database and credentials, connects
with psql and libpq, and verifies recovery after normal and forced shutdown.
The test checks the specific startup errors for a second writer and a damaged store.

```sh
out=$(nix build --no-link --print-out-paths)
nix develop -c python3 -I formal/local_process.py "$out/bin/zerolith"
nix develop -c python3 -I formal/extended_process.py "$out/bin/zerolith"
nix develop -c python3 -I formal/savepoint_process.py "$out/bin/zerolith"
nix develop -c python3 -I formal/local_workspace.py "$out/bin/zerolith"
nix develop -c python3 -I formal/tls_process.py "$out/bin/zerolith"
nix develop -c python3 -I formal/local_portable.py "$out/bin/zerolith"
```

## Start a persistent local server

For local experiments, generate a random password and matching SCRAM verifier
with the [server test helper](../formal/local_process.py). Run this once. It
creates a private directory and refuses to reuse an existing one. The client
password stays in `pgpass`. The server reads only `operator`.

```sh
nix develop -c python3 -I -B - <<'PYTHON'
from pathlib import Path
import sys
sys.path.insert(0, "formal/postgres")
from harness.local import configure

directory = Path.home() / ".zerolith-local"
directory.mkdir(mode=0o700)
configure(directory)
PYTHON
```

Start the server in the foreground. Keep the credentials outside the data
directory. The server creates the data directory if absent. An existing one
must be private (0700) and either empty or a valid local store.

```sh
out=$(nix build --no-link --print-out-paths)
ZEROLITH_ADMIN_FILE="$HOME/.zerolith-local/operator" "$out/bin/zerolith" start --data-dir "$HOME/.zerolith-local/data" --port 5432
```

In another shell at the repository root, connect with PostgreSQL 18's
`psql`. The first command creates a table. To read it again after restarting
the server, run just the `SELECT` statement.

```sh
nix develop -c env PGPASSFILE="$HOME/.zerolith-local/pgpass" psql -X -w \
  'host=127.0.0.1 port=5432 user=postgres dbname=main sslmode=disable require_auth=scram-sha-256' \
  -c 'CREATE TABLE example(k bigint PRIMARY KEY); INSERT INTO example VALUES (1); SELECT * FROM example'
```

## Accept remote clients over TLS

The server listens on `127.0.0.1` by default. `--host ADDR` takes one numeric
IPv4 or IPv6 address. Every address outside loopback requires `--tls-cert` and
`--tls-key`, and the server then refuses SQL sessions without TLS 1.2 or later
with SQLSTATE 28000. On loopback the same options offer TLS, and
`--require-tls` makes it mandatory. `zerolith leader` accepts the same listener options.
The certificate file can contain a chain.
The private key must be unencrypted PEM in a file without group or other access.

```sh
ZEROLITH_ADMIN_FILE="$HOME/.zerolith-local/operator" "$out/bin/zerolith" start \
  --data-dir "$HOME/.zerolith-local/data" --port 5432 --host 0.0.0.0 \
  --tls-cert server.crt --tls-key server.key --management-listen 0.0.0.0:8443
```

Connect with `sslmode=verify-full` and `sslrootcert`. `sslmode=require` alone
encrypts the session but does not verify the server.

`--management-listen HOST:PORT` serves the management API over HTTPS with the
same certificate. Each request needs an issued credential. Without one the
reply is 401, because only the private Unix socket identifies the local
operator. Point the CLI at that listener with an origin and the CA file.

```sh
ZEROLITH_TOKEN="$USERNAME.$PASSWORD" ZEROLITH_STATE_DIR="$HOME/.zerolith-agent" \
  zerolith branch list --api-url https://db.example.com:8443 --ca-cert ca.crt --json
```

The CLI trusts only that CA file, checks the host name or address and connects
directly without a proxy. If the reply is lost, retry with the same request ID.
A connection that does not finish its login within 60 seconds is closed. The
management listener allows 30 seconds per request and 32 connections at a time,
separate from the local socket. The server reads its certificate only at
startup and does not offer SCRAM channel binding. See the
[TLS checks](../formal/tls_process.py).

## SQL and protocol coverage

The local server accepts administrator and scoped SQL connections and supports
Simple Query for the demo SQL subset. The [extended query check](../formal/extended_process.py)
also exercises libpq 18.7 `exec_params`, `prepare` and `exec_prepared`
with SELECT, DDL and DML statements. INSERT VALUES and column
equality accept bigint and text parameters in either format, including NULL. Bind
selects text or binary results for bigint, text and oid. The raw protocol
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
See the [savepoint and portal checks](../formal/savepoint_process.py).

A client can cancel a lock wait. Uninterrupted computation still runs to
completion on the event loop. See [scoped credentials](phase-1.md#permissions-and-access)
and the [local management CLI](../README.md#branch-a-local-database).

## Working in the Blood workspace

Before changing behavior, [choose the counterexample and enable the local Git hook](preflight.md#before-implementation).
The [db-verification skill](../.agents/skills/db-verification/SKILL.md) walks through the same process for agents.

The [Blood workspace](../workspace.blood) includes the root executable and `pkg/*`.
[types](../pkg/types/identity.blood) defines scoped snapshot identities.
[runtime](../pkg/runtime/runtime.blood) groups live and simulated providers.
Request individual services in engine code and select providers at the entry point.
The [runtime tests](../runtime_tests.blood) exercise a local file and loopback TCP,
then use the same probe under the VM with deterministic tasks and injected faults.

Both `nix run` and `blood run` print the [12 visibility cases](../formal/vectors/visibility.tsv).
The release build checks every field against the Lean output.

| Run inside `nix develop` | Coverage |
| --- | --- |
| `tools/verify blood` | Workspace lint, VM replay, native I/O, 256 byte cases and release output |
| `blood test --engine native -k transactions -k locks` | [Concurrent KV schedules](transaction-schedules.md), lock matrix, branch isolation and restart |
| `tools/verify branches` | [Branch KV](branch-kv.md) against eager copies, generated histories, process kills, compound faults, checkpoint reuse and damage. Also runs in `kv`. |
| `tools/verify kv` | [Local store](verification-tools.md) — TLC-generated crash schedules, native trace validation, SimDisk replay, damaged logs and Lean revision lookup. Also runs in `blood`. |
| `tools/verify quorum` | [Three WAL processes](quorum.md), TCP SQL failover, stale vote rejection, concurrent fork and HA disaster restore. Also runs in `blood`. |
| `tools/verify acceptance` | Every [Phase 1 workflow](../.ael/phase1.k) on release processes. Fails while any workflow is absent, skipped or failing and lists each one in `target/evidence/phase1-acceptance.json`. Add `three-profiles` to require only durability, branching and management in `local`, `single_s3` and `ha_s3`. |
| `tools/verify before [target]` | List AEL targets or inspect one operation (`branches::fork`) or invariant (`branch_cut`). Preserves the last execution report. |
| `tools/verify inventory` | [Prerequisites and verification inventory](preflight.md) · Check all AEL assignments without running experiments |
| `tools/verify compat` | [PostgreSQL comparison](compatibility-checks.md) on independent disposable clusters |
| `tools/verify quick` | Blood, AEL, lint, Lean, TLC, Alloy, Z3, generated histories, file recovery and PostgreSQL |
| `tools/verify simulation` | Kill a file writer at 13 boundaries and replay traces against TLA+ |
| `tools/verify stress` | Native guard and sanitizer runs plus 10,000 VM histories |
| `tools/verify independent` | Three local PostgreSQL replicas, SQLancer, Elle and Apalache |
| `tools/verify all` | CI runs quick, stress and independent on trusted revisions |
| `tools/verify soak 60` | One minute of pgbench followed by restart and reconciliation. Weekly CI uses 3,600 seconds. |
| `tools/perf-check` | Counterbalanced `ABBA` scaling ratios, equivalent-SQL parity and optional `--save-baseline` / `--compare-baseline` regression checks on a release server |
| `tools/perf-profile` | Repeatable workload latency, `/proc` memory/I/O counters and optional `--strace` syscall summary in `target/evidence/perf-profile.json` |
| `python3 -I formal/perf_fuzz.py --bin target/zerolith --compare-pg` | Seeded replayable SQL, portal, savepoint and branch equivalence and tail-latency cliff checks against PostgreSQL 18 |
| `tools/eval-review --validate` | Validate the pinned historical review benchmark corpus offline (`--run` in `.#review` scores live reviewer recall and false positives) |

See [Choosing verification methods and understanding their limits](verification-tools.md) and the separate
[comparison workspace](../verification/rust/README.md). CI runs those Rust fixtures in their own job.

## Database contracts

| AEL source | Contract | Current evidence |
| --- | --- | --- |
| [Phase 1](../.ael/phase1.k) | Release scope, library boundaries and end-to-end acceptance scenarios. | [40 workflows](verification-map.md#phase-1-acceptance) on release processes. |
| [Reviewed changes](../.ael/agent_work.k) | Explicit approval, validation and shared limits. | [Three-way rules](../formal/Changes.lean), [review](../formal/Review.tla), [budgets](../formal/Budget.tla) and [target SQL](../formal/postgres/review.py). |
| [Workspace protection](../.ael/workspaces.k) | Masked copies, attribution, checkpoints and retained bytes. | [Bounded Alloy lineage checks](../formal/Masked.als). |
| [Failure replay](../.ael/simulation.k) | Runtime boundaries, outcome lookup, failure schedules and independent checks. | [Tracked transaction model](../formal/Outcome.tla). Product replay pending. |
| [Query semantics](../.ael/semantics.k) | Results, types, errors and transaction status per frontend message. | [Simple Query transcripts](../formal/postgres/queries.jsonl) from PostgreSQL 18.7. |
| [Type resolution and predicates](../.ael/expressions.k) | Expression contexts, errors and three-valued logic. | [Lean laws](../formal/Predicates.lean), [SQL consumers](../formal/postgres/predicates.py) and [ordered type pairs](../formal/postgres/resolution.py). |
| [SQL boundaries](../.ael/boundaries.k) | Query composition, containers, migrations, privileges, catalog introspection and index visibility. | [Recorded responses](../formal/postgres/boundaries.jsonl), [migrations](../formal/postgres/migrations.jsonl), [roles and metadata](../formal/postgres/catalog.jsonl) and [access path comparisons](../formal/postgres/plans.py). |
| [Contention](../.ael/contention.k) | Wait queues, savepoint rollback, foreign keys and serialization outcomes. | [Observed wait edges and committed rows](../formal/postgres/contention.py). |
| [Portals](../.ael/portals.k) | Batches, response order and lifetime across savepoints and Sync. | [Protocol frames](../formal/postgres/portals.py) and [finite SELECT portal model](../formal/Portals.tla). |
| [Sessions](../.ael/sessions.k) | Savepoints, cursor lifetime, DDL visibility, prepared plans and extended protocol recovery. | [Session transcripts](../formal/postgres/sessions.jsonl), [libpq cycles](../formal/postgres/extended.py) and [a finite Sync model](../formal/Extended.tla). |
| [Isolation and locks](../.ael/isolation.k) | Four isolation names, lock conflicts, rechecks and timeout behavior. | [Reference schedules](../formal/postgres/isolation.py) on independent connections. |
| [ORM workloads](../.ael/orm_reference.k) | Native migrations, relations, rollback and reconnect. | [Five PostgreSQL clients](orm-reference.md) with captured SQL and an independent check of generated constraints. |
| [Fork order](../.ael/fork_order.k) | Distinguish fork request, publication and parent acknowledgement. | [Two-row interleavings](../formal/ForkOrder.tla). |
| [Local replay](../.ael/recovery_order.k) | Distinguish surviving log records, sync, publication and acknowledgement. | [Two local batches and repeated restart](../formal/RecoveryOrder.tla), [Blood process tests](../tools/kv-recovery). |
| [PostgreSQL](../.ael/postgres.k) | Wire sessions, SQL, catalogs, privileges and nine client workflows. | [Direct SQL](../pkg/executor/direct_tests.blood) on local branches and PostgreSQL reference checks. [Local connections](verification-map.md#m6-local-connections) and [all nine clients](verification-map.md#phase-1-acceptance) on `main` and a work branch. |
| [Agent workspaces](../.ael/control.k) | Database and branch grants, CLI, API, TTL, request replay and activity. | [Dispatch and expiry](../formal/Admission.tla) and [history window laws](../formal/HistoryWindow.lean). [Local CLI and API checks](../formal/local_workspace.py) use the administrator socket. |
| [Key order](../.ael/key_order.k) | Ordered composite keys and null placement. | [Lean framing laws](../formal/KeyOrder.lean) and [PostgreSQL ordering and COPY checks](../formal/postgres/transfer.py). |
| [Record validation](../.ael/records.k) | Block boundaries, compaction and retention. | [Finite binary example](../formal/records.py) with corrupted and truncated records. |
| [Branch oracle](../.ael/branch_oracle.k) | Forks, pins, collection and two-sided diffs. | [Full-copy and delta models](../formal/branch_oracle.py) and [native recovery](../formal/branch_process.py). |
| [Quorum](../.ael/quorum.k) | Majority durability, promotion and rejoining. | [Three members, one leadership change](../formal/Quorum.tla) and [TCP elections and SQL](../formal/quorum_tcp.py). |
| [Query oracles](../.ael/query_oracles.k) | Relational rewrites and serial witnesses. | [Bag comparisons and observed histories](../formal/postgres/query_oracles.py). |
| [Storage](../.ael/storage.k) | Versioned WAL, immutable sorted runs, range reads and cache eviction. | Local WAL and memory index tested. Local immutable runs and [restore from a loopback S3 endpoint](../formal/s3_restore.py) checked. The [live HA test](../formal/ha_server.py) verifies external replay after losing three member disks. |
| [Self-hosting](../.ael/host.k) | Blood implementation, deployment profiles, archive restore and compute lifecycle. | [Local](../formal/local_process.py), [single_s3](../formal/single_server.py) and [ha_s3](../formal/ha_server.py) process tests. Automatic suspension is unavailable. |
| [Transactions](../.ael/transactions.k) | READ COMMITTED captures a view for each ordinary SELECT. Private writes override the view. Commit publishes the whole batch. | [Transaction.tla](../formal/Transaction.tla) interleaves a two-row writer with a reader, commit, abort and a fresh statement. |
| [Branches](../.ael/branches.k) | Fork pins the parent cut, including committed changes awaiting upload. Dropping an ancestor retains dependencies of live descendants. | [Retention.tla](../formal/Retention.tla) checks that a grandchild still masks a deleted value when WAL, checkpoint and drop operations interleave. |
| [Commit and recovery](../.ael/commit.k) | One database orders branch events and commits. Acknowledgement follows durability and publication. Local mode assumes disk survival. Three-node mode requires durable majority agreement. | [Commit fixture](../verification/rust/crates/verification/tests/commit.rs) checks one simulated log and concurrent single-key histories. |
| [Visibility](../.ael/visibility.k) | Each child inherits a snapshot and can override it with a value or tombstone. | Blood, Lean, TLC, PostgreSQL and independent reference tests exercise complementary parts of this example. |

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

The [AEL specification](../.ael/visibility.k) distinguishes an inherited value, a local
write and an explicit deletion. A child reads the captured value even after its
parent changes. A deletion masks the captured value.

1. [Lean](../formal/Visibility.lean) proves deletion and override properties and emits
   a [TSV fixture](../formal/vectors/visibility.tsv) with an absent base and both byte
   boundaries. The four columns are base, operation, argument and expected value.
   After an intentional spec change regenerate with
   `lean -DwarningAsError=true --run formal/Visibility.lean > formal/vectors/visibility.tsv`.
2. [TLC](../formal/Visibility.tla) explores a finite fork, parent write and child write
   model independently of the implementation.
3. [Blood](../visibility_tests.blood) checks generated edits against an eager copy.
   The [executable](../main.blood) applies [the same function](../visibility.blood) to the frozen cases.
4. [PostgreSQL](../tools/postgres) replays the same cases as INSERT, UPSERT and DELETE
   in a temporary cluster on a private Unix socket. This exercises the reference
   server and checks row outcomes. The local server test replays its own
   connection and recovery scenarios on the Blood executable.

AEL pins the Blood package, compiler definition, tests and runners. Use
`tools/evidence <base-revision>` to check previous bindings, execution floors and
frozen reference inputs. When Blood changes, the candidate test suite must execute
to completion with zero skipped, refused or omitted tests. Keep regression cases
when refactoring internal APIs. Repinning alone cannot approve weakening a check:
review its inputs and negative controls before updating a verifier.

Target the latest stable PostgreSQL application behavior, currently pinned to
PostgreSQL 18 for this project. Review and update the reference before changing
major versions. Until the first stable Zerolith DB release, our own APIs and disk
formats can change without backward compatibility. Keep regression coverage
throughout development. From stable release onward, track compatibility of
published interfaces and persisted formats across upgrades.
