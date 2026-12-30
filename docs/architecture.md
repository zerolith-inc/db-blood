# Engine architecture and package ownership

This map describes the running Blood implementation. The [next engine design](next-engine.md)
separates product guarantees from candidate designs and defines the evidence required to switch.

For improvement investigations, start with the [design assessment](design-assessment.md).
In a design brief, cite the affected questions and [work bounds](../.ael/performance.k)
where applicable. Revisit the evidence when the owning path changes.

Use this map to locate the single owner of a rule before editing `.blood` code. To inspect contracts and live signatures in `nix develop`:

```sh
ael contract pkg/executor/session.blood
tools/verify before postgres::fetch_portal
blood map --sig 'pkg/executor/*'
blood show --callers zerolith.executor.run_statements
```

## Request lifecycle

```mermaid
flowchart TD
    client["SQL client (psql / libpq / ORM)"] --> wire["server.blood + pkg/pgwire + pkg/pgcodec"]
    admin["CLI / HTTPS management (pkg/cli)"] --> ctrl["management.blood + pkg/control + pkg/host"]
    wire --> parse["pkg/parser + pkg/pgquery"]
    parse --> exec["pkg/executor (fast_select / prepared / relational / write)"]
    exec --> cat["pkg/catalog (schemas, types, roles, row_diff)"]
    exec --> tx["pkg/transactions + pkg/locks (MVCC, SSI, savepoints, budgets)"]
    ctrl --> br["pkg/branches (CoW forks, snapshots, retention, grants)"]
    tx --> br
    br --> commit["pkg/commit + pkg/wal + pkg/replication"]
    commit --> store["pkg/storage + pkg/keys + pkg/memkey + pkg/objectstore"]
```

## Package responsibilities

| Layer | Packages / files | Owns |
| --- | --- | --- |
| **Shared identities & KV records** | `pkg/types` | Scoped `DatabaseId`, `BranchId`, `Version` and `Snapshot` identities, plus durable key-value `Change` / mutation records shared across layers. |
| **Process entry & event loop** | `main.blood`, `server.blood`, `single.blood`, `member.blood`, `transport.blood`, `pkg/tls` | Listener lifecycle, TLS enforcement, non-blocking socket polling, group-commit batching across active sessions, process profiles (`local`, `single_s3`, `ha_s3`). |
| **PostgreSQL wire protocol** | `pkg/pgwire`, `pkg/pgcodec` | SCRAM-SHA-256 startup, frontend/backend framing, Simple vs Extended Query state machine (`Parse`, `Bind`, `Describe`, `Execute`, `Flush`, `Sync`), text/binary value codecs. |
| **SQL parsing** | `pkg/parser`, `pkg/pgquery` | libpg_query FFI bindings, statement/expression AST construction and byte offsets for PostgreSQL error positions. |
| **SQL planning & execution** | `pkg/executor`, `pkg/bigdecimal` | Type resolution, casts, built-in operators/functions, `fast_select.blood` point/range fast paths, `prepared.blood` bound plans/portals, `relational.blood` joins/aggregates/windows/CTEs, `locking_read.blood` (`FOR UPDATE`/`SHARE`), DML/DDL/COPY, row-level security, logical change review. |
| **Catalog & key encoding** | `pkg/catalog`, `pkg/keys`, `pkg/memkey` | Relation/column/index/constraint/namespace metadata, `pg_catalog` / `information_schema` storage encoding, order-preserving composite index keys and NULL placement. |
| **Transactions & concurrency** | `pkg/transactions`, `pkg/locks` | Per-statement and transaction snapshots, Read Committed / Repeatable Read / Serializable (SSI) conflict tracking, 80-pair table/row lock manager, wait queues and deadlock detection, `SAVEPOINT` / `ROLLBACK TO`, `LISTEN`/`NOTIFY`, temporary table shadows, portal retention, row/byte/time budgets. |
| **Branches & workspaces** | `pkg/branches` | Copy-on-write fork cuts, ancestor chain lookup, named snapshots, two-sided logical diffs, 24h history retention and compaction GC, branch-scoped credentials and revocation. |
| **Durability & replication** | `pkg/commit`, `pkg/wal`, `pkg/replication` | CRC-checked WAL frames, atomic batch publication, `head.v2` generation manifests, crash recovery, 3-node majority quorum, leader election and fencing. |
| **Physical runs & archives** | `pkg/storage`, `pkg/objectstore`, `pkg/runtime` | Immutable sorted runs, in-memory/block indexes, S3 archive upload/restore, and deterministic `runtime` abstraction (`SimDisk`/simulated clocks vs live OS I/O). |
| **Control plane & CLI** | `pkg/control`, `pkg/host`, `pkg/cli`, `pkg/http`, `management.blood`, `operator.blood`, `agent_management.blood`, `review_management.blood` | Unix-socket and HTTPS management API, idempotent request journal, database/branch lifecycle, masked copies, staged agent change reviews and approvals. |

## Sibling paths to check together

When changing SQL semantics or performance, check whether the behavior crosses multiple paths:

1. **Simple Query vs Extended Query**: `session.blood` Simple Query execution vs `prepared.blood` + `pkg/pgwire/extended.blood` (`Bind` parameter coercion, binary result format codes, `PortalSuspended` batch resumption, `Sync` error recovery).
2. **Fast path vs general executor**: `fast_select.blood` handles eligible single-table point/range queries directly; `relational.blood` and `locking_read.blood` handle joins, subqueries, complex predicates and row locks. Both must return identical types, ordering and SQLSTATEs.
3. **Durable branch tables vs temporary tables**: `pkg/transactions/temporary.blood` overlays session-local schemas (`pg_temp_*`) and rows without writing to shared branch visibility.
4. **Live table reads vs historical/diff reads**: `pkg/branches` ancestor resolution serves live transactions, `AS OF` / historical snapshots, two-sided branch diffs (`pkg/executor/diff.blood`) and change reviews (`pkg/executor/review*.blood`).

## Reuse vs intentional independence

- **Share within the engine**: Never duplicate ordered key encoding, PostgreSQL type coercion rules, SQLSTATE diagnostics, lock mode matrices or GUC parsing across `pkg/*`. Extract or call the owning module.
- **Keep oracles independent**: Never share product execution helpers with `formal/*`, `verification/rust/*`, `pkg/branches/model.blood` (the eager full-copy branch oracle) or test oracle calculations. Independent re-computation is what lets those checks catch engine bugs.
