# Assessing PostgreSQL compatibility before implementation

**For the same SQL, define what becomes visible, when it becomes visible, and what remains after a failure.** The PostgreSQL 18.7 reference results and formal models are reproducible today. The [Phase 1 acceptance run](#phase-1-acceptance) checks the Blood release server over real connections. [Direct execution in M5](#m5-branching-and-ddl) checks the engine below them. Rows about a model state only what that model covers.

[Phase 1 overview](phase-1.md) / [Isolation levels and basic SQL](postgres-compatibility.md) / [44 cases of contention across connections](transaction-schedules.md) / [Portals and message ordering](pgwire-portals.md)

## When to start implementation

Follow the [AEL pre-implementation workflow](../.ael/phase1.k) for each feature.

1. Specify the initial data, each connection's permissions and settings, the order of operations, and the allowed outcomes. Pair each success case with a failure case. Document when the failure occurs, how retries work, and the state after rollback.
2. Check value semantics in Lean, operation ordering in small TLA+ models, and SQL semantics and protocol behavior on a real PostgreSQL server. Where two methods apply, check that they agree on the same inputs.
3. Confirm that the checks detect the anticipated errors. Have someone else review the expected results, then pin the counterexamples and verification files. Before accepting a material compatibility tradeoff, discuss the concrete impact and alternatives.
4. During implementation, keep the expected results fixed and save product results separately. When several outcomes are valid, check each allowed outcome together with its corresponding final state. Leave untested conditions marked as unverified.

## Current verification coverage

| Area | Checks available today | Limits |
| --- | --- | --- |
| [Applying changes to production](agent-work.md) | [Lean](../formal/Changes.lean) checks a three-way comparison by primary key. [TLA+](../formal/Review.tla) covers two approvals, version changes, expiration, and lost responses. [PostgreSQL](../formal/postgres/review.py) covers cascading deletes, constraints, identity collisions, and seven validation outcomes. | Check permissions and persistence in Blood, along with applying changes that involve column definitions or multiple tables. |
| [Change budgets](../formal/Budget.tla) | Check reservations, releases, expiration, and commits for two transactions across every combination of row limits from 0 to 2 and byte limits from 0 to 3. Lean proves that transfers preserve the total. | Real time, counting record bytes, and partial rollback remain unverified. |
| [Masking](../formal/Masked.als) | Alloy checks read targets and approval eligibility for up to seven views. It must also produce examples of branching again after restore and the error of checking only the immediate parent. | Transforming original values, physical files, and enforcement of permissions need separate checks. |
| [Transaction outcome lookup](../formal/Outcome.tla) | For one tracked transaction, check lost responses, expired evidence, and an old restore point. Detect the error of reporting an abort when evidence is missing. | SQL functions and lookups on a real server after recovery remain unverified. |
| [Per-customer permissions](../formal/BranchScope.lean) and [reference model](../formal/branch_scope.py) | Prove that adding entries outside the scope leaves name resolution unchanged, and that stale connections and cross-scope approvals are rejected. Check all 512 permission sets over nine targets, identical IDs in separate databases, mixed legacy formats, children and snapshots with identical names, revocation, export, and import. | The reference model uses one trusted table with one row. CRC covers accidental corruption. |
| [Portable SQL views](../formal/local_portable.py) | Export a retained cut via the release CLI. Remove the source. Force interruption before publication and lose the successful reply. Reopen the imported database with psql, test constraints and reject old credentials. Move [every column type](phase-1.md#column-types), standalone sequences, constraints, a view, a row policy and masked provenance, and compare them with PostgreSQL 18.7. Native cases check [file corruption and rebuilt index ranges](../pkg/executor/portable_tests.blood) and [noncanonical values and altered sequences](../pkg/executor/stored_types_tests.blood). | Same-UID administrator, trusted full-file digest and an image of up to 500,000 bytes. [Protection checks](../formal/workspace_protection_process.py) cover the policy revision and label of masked images. |
| [Scheduling protected branches](../formal/ProtectedAdmission.tla) | With one foreground slot, A has two connections and B has one. Check that protected branches take turns, work can use a spare slot, and recovery and cancellation proceed under load. | Assumes service makes progress. Multiple slots, arbitrary branch counts, wait times, and physical resource isolation are outside scope. |
| [Concurrent requests and expiration](../formal/Admission.tla) | Explore all interleavings of one request on main, two single-row fetches from the same portal, expiration, and recovery with one foreground slot. Check that an active fetch finishes, a valid next fetch is accepted, resumption after expiration is denied, spare capacity is used, priority holds under contention, and recovery remains possible. | Assumes weak fairness, so continuously enabled service eventually runs. Real resource capacity, wait times, multiple customers, cancellation, authentication, and protocol behavior need separate checks. |
| [History retention boundaries](../formal/HistoryWindow.lean) | Prove the 24-hour lower bound and the rules for future times and disabled retention for arbitrary timestamps in seconds. Prove that keeping the last committed state at the lower bound preserves state selection at every point in the window, including version order for equal timestamps. | Assumes one existing branch with complete history. Clock precision, physical reclamation and its dependencies, and changes to the retention period need tests on a real system. |
| [Three-valued logic](../formal/Predicates.lean) | Prove double negation, De Morgan's laws, the distinction between filters and constraints, and negation and quantification over finite lists of arbitrary length. | Inputs are truth values from completed comparisons. Evaluation order and exceptions need separate checks. |
| [Truth values in SQL](../formal/postgres/predicates.py) | Compare Lean's nine pairs with a real server. Check 363 combinations of three left operands and every array of length 0–4 over 0, 1, and NULL. Check three more cases where the array itself is NULL. | Comparisons cover integer equality and inequality. |
| [Types and assignment](../formal/postgres/resolution.py) | Check values, types, type modifiers, errors, and error positions in 4,860 cases. Read assigned values back as well. | Covers selected samples for each type. Exhaustive value sets and custom operators are outside scope. |
| [Simple Query](../formal/postgres/queries.py) | Check 761 messages covering basics (194), sessions (263), expression and query boundaries (92), migrations (106), and catalogs and permissions (106). | A message can contain several statements. Message counts do not measure SQL syntax coverage. |
| [Concurrency](transaction-schedules.md) | The suite adds 47 schedules to the existing 27. Observe blockers, execution order, SQLSTATE, and committed rows. Cases cover lock release and name resolution when the indexed table changes while DROP INDEX waits, XID order among multiple holders, and lock reacquisition after RELEASE. | Reproduces specified conflicts. Serializability over arbitrary histories needs separate verification. |
| [Extended query protocol](pgwire-portals.md) | Run five libpq cases and 20 frame-level cases. TLA+ checks error recovery and portals separately. | Raw protocol tests use version 3.0 locally. Network disconnects and the full range of clients remain unverified. |
| [Indexes and visibility](../formal/postgres/plans.py) | Check expected rows and column metadata for two queries, each using two access paths at seven points in time. | Uses the same PostgreSQL table throughout. Product indexes after branching, compaction, and restart need separate checks. |
| [ORMs](orm-reference.md) | Run five ORM families in separate databases. Record 171 SQL statements and errors in total and check the foreign keys the ORMs actually create. | The [native comparison](../formal/orm_process.py) runs the same workflows on PostgreSQL 18.7 and the Blood release server on main. The [acceptance run](#phase-1-acceptance) repeats them on a work branch. |
| [Parent updates and branching](fork-order.md) | Explore 64 TLA+ states, including a parent commit between accepting and finalizing a fork, and edits and deletions in the child. | Limited to a two-row parent update, one fork, and one child edit. |
| [Local recovery](recovery-order.md) | Explore 111 TLA+ states, including survival of an unsynced tail, publication after sync, lost responses, and a second stop during replay. | Covers two batches and a contiguous log. Physical disk failures and quorum recovery need separate checks. |

## Additional checks for storage, branching, and distributed commits

| Contract | Coverage |
| --- | --- |
| [Composite keys](key-order.md) | Lean proves reversibility and ordering for int2 and finite bytea values. PostgreSQL also checks all 16 combinations of sort direction and NULL placement across two columns, both over the full range and with the first column fixed. |
| [File formats and reclamation](storage-records.md) | Check corruption of pinned reference bytes, block boundaries, and 7,200 range reads at retained points in time. |
| [Independent branch reference model](branch-oracle.md) | Run 840 operations spanning 100 generations using both full copies and deltas. Compare the common ancestor, changes on both sides, and results after GC. |
| [Leader change on three nodes](quorum.md) | A finite model with one leader change checks agreement, publication, reads of the latest state, and catch-up by a returning peer. |
| [SQL rewrites, serializability, and COPY](postgres-compatibility.md) | Check 1,600 input pairs, 18 histories across three connections, and CSV and binary transfers, aborts, and connection reuse on a real server. |

## Implementation pitfalls

### 1. When types are resolved

The [AEL type requirements](../.ael/expressions.k) correspond to [pinned results](../formal/postgres/resolution.jsonl). The inputs include 20 typed values, an untyped string, and an untyped NULL. Swapping left and right operands gives a separate test case.

| Operation | Combinations | Cases |
| --- | --- | --- |
| Equality, ordering, addition, subtraction, CASE, COALESCE, GREATEST, ARRAY | 8 × 22 × 22 | 3,872 |
| Multiplication, division, remainder | 3 × 6 numeric types × 6 numeric types | 108 |
| Explicit casts and assignments to actual columns | 2 × 22 × 20 | 880 |

Of these cases, 1,372 return a value or SQL NULL and 3,488 return an error. For example, an explicit cast can successfully truncate an overlong string even when inserting the same string directly into a column fails with `22001`. The checks compare the type OID, the type modifier specifying length or precision, and the value separately.

- `$1 IS NULL` alone leaves the type unresolved and returns `42P18`. Using `$1 IS NULL` first and `$1::int` later in the expression returns `42P08`. Putting the integer cast first lets the statement prepare successfully.
- Combining `NULL UNION NULL` with an integer afterward returns `42804` because the first two terms have already resolved to text. Putting all three values in one VALUES clause resolves to integer.
- COALESCE preserves the domain when both operands have the same domain. Mixing in an integer yields the underlying integer type. Evaluating a negative number that violates a positive-number domain constraint returns `23514`.
- In comparisons involving `NULL`, `NOT IN` can be unknown while `NOT EXISTS` is true. WHERE, JOIN ON, HAVING, FILTER, and CASE WHEN accept only true. CHECK rejects only false.

See the PostgreSQL 18 documentation on [operator selection](https://www.postgresql.org/docs/18/typeconv-oper.html), [common type resolution](https://www.postgresql.org/docs/18/typeconv-union-case.html), and [array and subquery comparisons](https://www.postgresql.org/docs/18/functions-comparisons.html).

### 2. Dates and times, strings, arrays, and JSONB

[AEL boundary conditions](../.ael/boundaries.k) / [SQL and all recorded responses](../formal/postgres/boundaries.jsonl)

| Input or operation | Observed behavior in PostgreSQL 18.7 |
| --- | --- |
| Add one day and 24 hours to midnight on March 10, 2024, in New York | The intervals compare equal, yet the results are midnight and 1 a.m. the next day, respectively. On November 3, the results are midnight the next day and 11 p.m. the same day. |
| Upper limit for time | PostgreSQL can store `24:00:00`. Adding zero seconds wraps it to midnight. Exceeding the limit by one microsecond returns `22008`. Rounding to seconds can cross a year boundary. |
| Strings with different collations | Explicitly specifying both C and POSIX returns `42P21` even for concatenation. With implicit collations inherited from columns, concatenation succeeds, ordering comparisons return `42P22`, and sorting the concatenated result returns `42P21`. |
| NULLs in arrays | Concatenating a NULL array to an integer array leaves it unchanged. Concatenating a NULL integer adds an element. NULL elements match each other for array equality but fail to match for containment and overlap. |
| Array dimensions | With a single subscript on a two-dimensional array, a read returns NULL of the element type and a write returns `2202E`. Extending a one-dimensional array to a negative subscript changes the lower bound and fills the gap with NULLs. |
| JSONB containment | In a JSONB array, one object can satisfy several partial matches. SQL `jsonb[]` requires element equality. |
| JSONB updates | Assignment at subscript 5 fills missing positions with JSON null. `jsonb_set` appends one element. Given an SQL NULL as the new value, the regular function returns SQL NULL and the default `jsonb_set_lax` behavior stores JSON null. |

### 3. Combining queries

- A recursive CTE with a smallint seed and an integer recursive term returns `42804`. Using smallint for the recursive term as well returns 1, 2, 3. An ordinary UNION ALL promotes the result to integer.
- An unreferenced read-only CTE skips evaluation of a division by zero even with MATERIALIZED. When an unreferenced CTE contains an INSERT, a subsequent SELECT sees the two inserted rows.
- If `sum(v)` in an inner SELECT references only an outer column, it aggregates the outer values 10 and 20 into one row containing 30. With two inner input rows, a scalar subquery can return `21000`.
- Even constants and COALESCE expressions computed on the right side of a LEFT JOIN become NULL for unmatched rows. In FULL JOIN USING, distinguish the merged key from the qualified key on each side.
- For empty input, `GROUP BY ()` produces one row with a count of 0. Grouping by a regular key produces no rows. GROUP BY can reference a bare alias, but an input column with the same name takes precedence.
- Sort NULL, NULL, 1, 5 with NULLS FIRST. For each of the first two rows, a RANGE frame extending 10 in either direction counts two rows. A GROUPS frame extending one group in either direction counts three. A negative ROWS offset returns `22013`.

### 4. Migrations, permissions, and catalogs

[Foreign key and migration records](../formal/postgres/migrations.jsonl) / [Catalog and permission records](../formal/postgres/catalog.jsonl)

| Operation | When the check runs and what it returns |
| --- | --- |
| Delete a referenced parent row | Deferred NO ACTION succeeds if the child is also deleted before commit. Even when declared deferrable, RESTRICT immediately returns `23001` on a parent DELETE or key UPDATE. |
| SET NULL and SET DEFAULT on child rows | A NOT NULL violation returns `23502` at deletion. If the default at deletion is a non-NULL key absent from the parent, the operation returns `23503`. With one nullable column and no default, the parent alone can be deleted. If only part of a composite key is NULL, MATCH SIMPLE accepts it and MATCH FULL rejects it. |
| Identity generation | Manually inserting 1 with SYSTEM VALUE leaves the sequence untouched. The next generated value is 1, causing a duplicate and `23505`. The following value is 2. USER VALUE ignores the supplied 999 and generates a value. |
| NOT NULL NOT VALID | The constraint can be added despite existing NULLs. It rejects new NULLs, and VALIDATE before repair also returns `23502`. After repair, validation marks the constraint as valid. |
| Change a type with dependencies | A dependent view or generated column causes `0A000`. Even after dropping the view, changing to text with an integer foreign key returns `42804`. Changing to bigint succeeds. |
| Metadata read by ORMs | Dropping a column preserves the numbers of later columns. Check the order of column mappings in composite foreign keys, index expressions, predicates and INCLUDE columns, and column names and index definitions before and after rollback. |
| Re-execute a prepared statement after changing roles | The role at execution determines which rows are visible. Privilege inheritance is independent of permission to SET ROLE. Even with SELECT on the table, missing USAGE on its schema can prevent resolution of an unqualified name and cause `42P01`. |
| Row-level security | Updating an invisible row affects zero rows. If the updated row violates WITH CHECK, the operation returns `42501`. On a unique key conflict with a hidden row, DO NOTHING affects zero rows and DO UPDATE returns `42501`. |

In addition to checking [PostgreSQL row policies](https://www.postgresql.org/docs/18/ddl-rowsecurity.html), verify access to databases and branches and restrictions on reading history and diffs separately in the product.

### 5. Comparing index scans at the same snapshot

Under REPEATABLE READ, sort using a partial index and search using an expression index. Before rebuilding the indexes, compare the results at five points — at transaction start, after the transaction's own updates, deletions, and reinsertion, after rollback to a savepoint, immediately after another connection commits, and in a new transaction.

At each point, use `EXPLAIN ANALYZE` to verify that the full table scan and the specified index scan both ran. Check both paths against predefined rows and column metadata to catch cases where both return the same wrong answer. Product acceptance depends on results and visibility. The execution plan may differ from PostgreSQL's.

## Replaying faults in the same order

The [AEL fault test contract](../.ael/simulation.k) requires replaceable sources of time and randomness, scheduling, disk and object I/O, and communication in Blood. Record the initial state, seed, tie-breaking order for simultaneous events, and faults. Replay the same run twice. A run fails if a fault never triggers, events are extra or missing, or processing cannot resume after recovery.

- Moving the clock backward must leave expired permissions invalid. An unconfirmed 48-hour jump forward must preserve history.
- Check that recovery and cancellation make progress when normal disk space is exhausted and when a client stops receiving data.
- Recreate a short-lived branch and distinguish request records that must be retained from private data that can be discarded. Check that recreating a column under the same name preserves historical types and values, and that stopping during a file format migration leaves no mixture of old and new files.

Alongside the [Blood visibility tests and independent checks](verification-tools.md), current tests stop a process writing to a test file at 13 points and compare the recorded behavior with TLA+. Apalache checks four models, Elle checks saved histories, and SQLancer checks PostgreSQL 18.7. Fault replay on the Blood server, power loss, history checks on real replicas, and comparison with PostgreSQL are acceptance criteria once the corresponding features are implemented.

## Reproducing the results

```sh
nix develop -c tools/postgres
nix develop -c tools/verify quick
```

The first command runs against a disposable local cluster. The second also checks that Lean output matches the pinned tables, explores states with TLC, and verifies that AEL points to the expected checks. Runs leave reference results unchanged. Tests on a real server also check for errors in the verdict logic itself, such as accepting integer 1 as true, ignoring an extra second row, or accepting a stored value that differs from the INSERT response.

## M5 branching and DDL

Run `nix develop -c python3 -I formal/postgres/direct_sql.py` to reproduce [73 Query messages and their expected results](../formal/postgres/direct_sql.jsonl) on PostgreSQL 18.7 for the parent and child in the [demo](phase-1.md). For each `fork` entry, the test clones the parent immediately before the statement. For the 29 statements specifying an `index`, it checks execution plans for a full scan and the specified index, then compares both sets of results and column metadata with the same expectations. It verifies that two rows with the same label can be read separately and that deleting one and rolling back the deletion change which rows are visible. It also sends the three demo statements as one Query and checks DDL rollback on failure partway through. It checks SQLSTATE and transaction status for duplicate primary keys, NOT NULL violations, and statements after a failure.

The [comparator](../formal/postgres/direct_sql.py) detects 17 errors, including swapping parent and child, resurrecting a deleted row, leaving a stale row on only one access path, retaining a rolled-back column, confusing parent and child column names, substituting another command for ROLLBACK, and making a nonunique index unique. The test uses PostgreSQL's TEMPLATE to clone the parent. Use Blood to measure the amount of data transferred at fork time and verify the product's recovery guarantees.

`nix develop -c blood test --engine native -k executor` runs [the same 73 cases in Blood](../pkg/executor/direct_tests.blood). It forks from a committed version of the parent and compares result order, command tags, column names, types, values, error positions, diagnostic names, and transaction status. For the 29 pairs of lookups, it records the key ranges scanned by the transaction engine and verifies that the specified range was scanned exactly once. A [test that removes one index entry](../pkg/executor/boundary_tests.blood) confirms that only the full scan returns the affected row.

The [planning tests](../pkg/executor/planning_tests.blood) check that a statement selects a visible secondary index on a column with an equality condition. They compare rows read and ranges actually scanned across rollback of index creation and commits by other transactions. Tests can specify the scan method to compare the two paths. Unsupported clauses are rejected at execution. The [row contention tests](../pkg/executor/contention_tests.blood) verify that after waiting for an update, the engine preserves the original statement's targets and rechecks the predicate against the committed row. After restart, they verify that row numbers do not collide even when transactions inserting distinct rows commit in reverse order. Execution resumes after both table and row lock waits without repeating results from earlier statements.

The [index limit tests](../pkg/executor/index_size_tests.blood) cover a single text column with standard 8 KiB pages and PGLZ compression. The [name resolution tests](../pkg/executor/namespace_tests.blood) reject accidental updates to a user table that shares a name with a relation in the implicit `pg_catalog` schema. Actual catalog queries, multicolumn indexes, and SQL compatibility over the wire need separate checks.

`nix develop -c tools/verify branches` [forcibly stops](../formal/sql_process.py) the [SQL process](../sqlcheck.blood) seven times. The stops cover checkpoint publication and reclamation, partial WAL writes and sync, responses, and replay. After recovery, it checks rows, columns, actual key ranges scanned, and every primary and secondary index entry. If a change present only in the WAL after the checkpoint is lost, the SQL comparison fails even if the database opens.

Writing the same row twice can leave the expected final value. To detect duplicate publication, the test also compares committed versions on the parent and child, the WAL commit count and length, and the header after a second restart. Queries with predicates on system columns and permission diagnostics for DDL on system indexes still need comparison with PostgreSQL.

## M6 local connections

Follow the [local server checks](development.md#run-the-local-server-checks) to start the [actual Blood process](../formal/local_process.py). The test uses a dedicated temporary directory and a temporary SCRAM verifier. It connects to `main` over IPv4 loopback as the `postgres` administrator and checks [expected psql and Simple Query results](../formal/postgres/local_server.py) and [responses to fragmented and back-to-back messages](../formal/postgres/simple_frames.py).

The test verifies that one connection cannot read another's uncommitted updates and that a waiter on a row sees the effects of a commit or disconnect. A second process using the same storage directory must fail to start even on a different port. After either a normal shutdown or forced termination, uncommitted rows disappear and acknowledged rows survive restart. If the storage directory is corrupted after shutdown, the server refuses to reinitialize it.

This check covers `main` alone. The checks below cover branch credentials, management and TLS. The [acceptance run](#phase-1-acceptance) covers psql table descriptions and all nine clients. Calibration between two PostgreSQL servers and product acceptance have separate verdicts.

The [workspace process check](../formal/local_workspace.py) uses the local
administrator CLI and HTTP API to issue credentials for independent branches
and a snapshot. Two PostgreSQL clients use identical branch names under
different customer roots. The test checks statement permissions, the startup
reply for hidden and absent branches, protection changes, revocation before
commit, time-based refusal, durable outcomes and access after name reuse.
[Native grant tests](../pkg/branches/grant_tests.blood) cover checkpoint
recovery and clock rollback.

The same check drives the management API and CLI as two restricted principals.
It compares replies for hidden and absent identities, revokes access to a diff
base between pages and rejects revoked, expired and retired credentials before
and after a forced restart. All clients share the server's Unix account and
socket. Credential issuance by a grantee and branch creation by a
restricted principal remain outside these local checks.

The [TLS process check](../formal/tls_process.py) runs the
[startup contract](../formal/postgres/startup.py) with libpq `verify-full` on
PostgreSQL 18.7 and Blood. It refuses unsafe key files and unencrypted remote
listeners before the server creates state. Stalled handshakes must not delay
other clients. An independent HTTPS client and the CLI manage a branch as a
restricted principal and never gain operator access without a token.
Certificate reload, revocation and client certificates are not covered.

## Phase 1 acceptance

`nix develop -c tools/verify acceptance full` builds the release executables and
runs [40 workflows](../formal/phase1_acceptance.py) in separate processes and
private networks. A missing, skipped or failed workflow fails the run, and so
do uncommitted changes.

| Workflows | Count |
| --- | --- |
| Durability, branching and management in `local`, `single_s3` and `ha_s3` | 15 |
| Customer isolation, portable SQL, agent work and masking | 4 |
| TLS with `verify-full` and SCRAM | 1 |
| [COPY, connection reset and key order](../formal/transfer_process.py) on PostgreSQL and Blood across SIGKILL | 1 |
| SQL report with 761 messages and 12 row policy cases | 1 |
| psql, SQLAlchemy, Django, Active Record, Drizzle, Prisma, pgJDBC, SQLx and DBeaver on `main` and a work branch | 18 |

The run does not establish the following.

- Behavior on separate hosts, authenticated remote S3 or automatic failover. All
  processes share one Linux host, S3 is a loopback server and an operator
  directs promotion.
- SQL beyond the fixed transcripts and client workloads. The server refuses
  unsupported SQL with `0A000`.
- Foreign key actions that continue into a second level of referencing tables.
  The server refuses such a cascade with `0A000`.
- SCRAM channel binding, certificate reload and client certificates.
- Automatic compute suspension, which is unavailable.
