# PostgreSQL compatibility specification

**By default, we aim to match PostgreSQL 18 behavior for SQL and transactions in existing applications.** When interpretations differ, first reproduce the behavior on PostgreSQL with the same data and steps. If compatibility conflicts materially with durability, branch isolation, operating costs, or similar concerns, present a concrete example, the options, and their impact for a decision. Implementation convenience alone is no reason to reduce the compatibility target.

The examples below establish **the reference behavior on PostgreSQL 18.7**. For the subset tested on Zerolith DB, see [direct SQL execution](verification-map.md#m5-branching-and-ddl) and [local connections](verification-map.md#m6-local-connections).

[Pre-implementation verification scope and boundary cases](verification-map.md) · [Concurrent transaction schedules](transaction-schedules.md) · [Portal response sequences](pgwire-portals.md)

## 1. What do two reads in the same transaction see?

Connection A starts a transaction and reads a balance of 10. Connection B changes the balance to 30 and commits. A then reads the same row again.

| Isolation level on A | Second ordinary SELECT | Subsequent FOR UPDATE on the same row |
| --- | --- | --- |
| READ UNCOMMITTED | 30 | Reads 30 and locks the row |
| READ COMMITTED (default) | 30 | Reads 30 and locks the row |
| REPEATABLE READ | 10 | Serialization failure `40001` |
| SERIALIZABLE | 10 | Serialization failure `40001` |

- None of these settings exposes B's uncommitted changes. READ UNCOMMITTED reports the requested isolation level by name and reads just like READ COMMITTED.
- An ordinary READ COMMITTED read uses the snapshot taken for execution. If it must first wait for a table lock, it can see updates committed during the wait.
- READ ONLY rejects updates and row locks on permanent tables. Both are allowed on existing temporary tables.
- REPEATABLE READ and SERIALIZABLE establish the read snapshot at the first operation that needs one. Changes committed between `BEGIN` and the first read are visible. A transaction also sees its own preceding writes.
- We also test **the difference between REPEATABLE READ and SERIALIZABLE**. Two people on duty each confirm that both are present and then take themselves off duty. Under REPEATABLE READ, both can leave. Under SERIALIZABLE, one transaction fails and one person remains on duty.
- On `40001`, the application must reconsider its decisions from the start of the transaction. The application manages retries involving external effects such as sending messages.

A historical connection opened at a specified point in time is read-only and continues to read the selected state. The table above applies to ordinary live connections.

[PostgreSQL isolation levels](https://www.postgresql.org/docs/18/transaction-iso.html) · [AEL for starting and ending transactions](../.ael/transactions.k)

## 2. Concurrent writes to the same row

**After a wait, PostgreSQL rechecks the candidate row without rerunning the entire original search.** Try the following sequence under READ COMMITTED.

1. Two rows hold 10 and 20. A adds 10 to both and pauses before committing.
2. B runs `DELETE FROM accounts WHERE v = 20`. B sees the second row, whose value was 20 before the update, as a candidate and waits for A.
3. A commits. The second row now holds 30 and no longer qualifies for deletion. The first row now holds 20 but was outside the original candidate set.
4. B gets **DELETE 0**. Both rows remain, with values 20 and 30.

With `ORDER BY v FOR UPDATE`, a lock wait after sorting can also cause the query to return updated values in the order 30, 20. Treat this case separately from an ordinary ordered query.

### Row lock combinations

The table shows what happens when different transactions target the same row. “Wait” means the requester must wait until the holder releases the lock.

| Held / Requested | KEY SHARE | SHARE | NO KEY UPDATE | UPDATE |
| --- | --- | --- | --- | --- |
| KEY SHARE | Granted | Granted | Granted | Wait |
| SHARE | Granted | Granted | Wait | Wait |
| NO KEY UPDATE | Granted | Wait | Wait | Wait |
| UPDATE | Wait | Wait | Wait | Wait |

- `NOWAIT` fails immediately on a conflict. `SKIP LOCKED` skips the row and moves to the next candidate. Both can still wait for a table lock.
- We check all 64 combinations of the eight table lock modes. For example, reads can proceed during ordinary index creation while writes wait. Even ordinary reads wait during a column addition. Their results reflect the column layout after commit or rollback.
- We do not prescribe which transaction loses a deadlock. We verify that none of the losing transaction's writes survive and that the survivor can proceed.

[PostgreSQL locking](https://www.postgresql.org/docs/18/explicit-locking.html) · [AEL conflict rules](../.ael/isolation.k) · [All tested combinations and concurrent operations](../formal/postgres/isolation.py)

## 3. What survives an error?

| Operation or condition | SQLSTATE | Application-visible result |
| --- | --- | --- |
| Row or table NOWAIT conflict, lock timeout | `55P03` | The statement fails |
| Statement timeout, cancellation of a running statement | `57014` | The statement fails |
| Serialization failure, deadlock | `40001`, `40P01` | The affected client decides whether to retry the entire transaction |
| Ordinary SQL sent before recovering from a failed transaction | `25P02` | The SQL does not run |
| Idle timeout inside a transaction, idle timeout outside a transaction, transaction timeout | `25P03`, `57P05`, `25P04` | The connection closes and uncommitted changes are discarded |
| RESTRICT blocks deletion or modification of a referenced parent key | `23001` | The statement fails even if the foreign key is deferrable |
| NOT NULL violation, missing foreign key target or NO ACTION violation, unique constraint violation, CHECK violation | `23502`, `23503`, `23505`, `23514` | No partial changes survive, even for a multirow statement |

**Message boundaries** matter too. Send the following as a single Simple Query message. Division by zero stops processing and the final ROLLBACK never runs.

```sql
BEGIN; SELECT 1 / 0; ROLLBACK;
```

The error is `22012` and the connection is in a failed transaction. Send ROLLBACK in a separate message to recover. Sending COMMIT in this state returns the ROLLBACK tag. In a batch without an explicit BEGIN, an error rolls back changes within the same implicit transaction and returns the connection to idle.

- When several savepoints have the same name, PostgreSQL uses the most recent one. ROLLBACK TO restores rows, DDL, locks, and local settings to their state at that savepoint. RELEASE alone does not make changes visible to other connections.
- Ordinary `nextval` and `setval` calls survive rollback. Changes to sequences created or restarted in the transaction roll back, however. For example, after issuing 1, restart the sequence, set it to 80, and roll back. On the same connection, `currval` is 80 while the next value issued from shared state is 2.
- Swapping the unique values 1 and 2 with `UPDATE t SET i = 3 - i` fails with `23505` under an ordinary UNIQUE constraint because row-by-row checks encounter a transient duplicate. `UNIQUE DEFERRABLE INITIALLY IMMEDIATE` checks the state at the end of the statement and allows the swap.
- With a deferrable foreign key, a statement can succeed and a later `SET CONSTRAINTS … IMMEDIATE` or COMMIT can fail. A violation detected at COMMIT rolls back all changes.

[Protocol flow](https://www.postgresql.org/docs/18/protocol-flow.html) · [Timeout settings](https://www.postgresql.org/docs/18/runtime-config-client.html) · [Sequence behavior](https://www.postgresql.org/docs/18/sql-altersequence.html)

## 4. Sample query checks

| SQL fragment | PostgreSQL 18.7 result |
| --- | --- |
| `1 / 2`, `-5 / 2` | Integers 0, −2 |
| `'10' + 1` | Integer 11 |
| `'10'::text + 1` | No matching operator, `42883` |
| `NULL = NULL`, `1 NOT IN (2, NULL)` | Both NULL |
| `NULL IS DISTINCT FROM NULL` | false |
| `1 = ANY('{}'::int[])`, `1 = ALL('{}'::int[])` | false, true |
| `0.1::numeric + 0.2::numeric` | NUMERIC 0.3 |
| `count(*)`, `sum(x)` on empty input | 0, NULL |
| `'{"x":null}'::jsonb -> 'x'` and `->> 'x'` | JSON null, SQL NULL |
| `LIMIT -1`, `OFFSET -1` | `2201W`, `2201X` |

We compare column names and types even when the result contains no rows. For unordered queries, we compare rows including duplicates. When the ordering for LIMIT leaves ties, we accept any valid choice of rows. Tests that compare against fixed results use a deterministic ordering with no ties.

[AEL for expressions, types, JOINs, aggregates, window functions, and CTEs](../.ael/semantics.k) · [Basic SQL and observed results](../formal/postgres/queries.jsonl)

## 5. When a table definition changes mid-transaction

**Ordinary connections follow PostgreSQL behavior. Saved history and separate branches retain the table definitions and rows from the time of capture or branching.** The distinction matters when an operation such as a column type change rewrites the entire table.

Start with a table containing the integer 10. Run the following steps across two connections in the order shown.

```sql
-- Setup
CREATE TABLE t (v integer);
INSERT INTO t VALUES (10);

-- Connection A establishes a snapshot without reading t yet
BEGIN ISOLATION LEVEL REPEATABLE READ;
SELECT 42;

-- Connection B, autocommit
ALTER TABLE t ALTER COLUMN v TYPE text USING v::text;

-- Connection A
SELECT v FROM t;  -- type text, zero rows
COMMIT;
SELECT v FROM t;  -- type text, one row containing '10'
```

| Variation | What connection A sees |
| --- | --- |
| A has already read the table | A's lock makes B's type change wait. A continues to read the integer 10. |
| B commits a full table rewrite before A reads the table | REPEATABLE READ and SERIALIZABLE return zero rows with the new column type. The next READ COMMITTED statement reads the string 10. |
| B rolls back the type change | The original integer 10 remains. |
| B only adds a column with a constant default | Existing rows show the default for the new column. An explicit query of `pg_attribute` can still return the old column list. |
| B runs TRUNCATE, inserts a different row, and commits | A's old snapshot returns zero rows if A had never read the table. The next transaction sees the inserted row. |

**The data is still there even when the query returns zero rows.** A can access the table with its new column type, but the rewritten rows were created after A established its snapshot. Applications that make decisions based on row counts need to account for migrations overlapping with long transactions.

**Zerolith's additional acceptance criteria** require three contexts to return the integer 10 — a historical connection to a point before the change, a child branch created before the change, and a branch restored from a saved snapshot. Repeat the checks after GC and restart. These checks require the product implementation.

[PostgreSQL MVCC caveats](https://www.postgresql.org/docs/18/mvcc-caveats.html) · [AEL decisions and test procedure](../.ael/sessions.k)

## 6. What survives rollback?

| Operation | Effect of a subsequent ROLLBACK TO |
| --- | --- |
| Row changes, DDL, and local settings after the SAVEPOINT | Restores the state at the SAVEPOINT. The target SAVEPOINT remains available for reuse. |
| Cursor opened after the SAVEPOINT | Closes the cursor. Another FETCH returns `34000`. |
| FETCH or MOVE on a preexisting cursor | The position stays advanced. After reading one row and rolling back, the next FETCH returns the second row. |
| CLOSE on a preexisting cursor | The cursor stays closed. |
| The cursor's query itself fails, for example with division by zero | The transaction can recover, but reusing the cursor returns `55000`. |
| Successful SQL PREPARE or DEALLOCATE | The prepared statement remains created or deallocated in the session, even after a full transaction rollback. |

- **Cursors** can return different results from a new SELECT even under READ COMMITTED. Sending DECLARE without WITH HOLD on its own outside a transaction returns `25P01`. Sending DECLARE and FETCH in one Simple Query allows the fetch within that message. An ordinary cursor closes at transaction end. WITH HOLD lets the client fetch results as of commit after the creating transaction commits successfully.
- **Prepared statements** keep their original target when a table with the same name appears earlier in the schema search path. Changing the search path or running DDL on the referenced object can trigger a reparse and change the target. After a column rename, `SELECT id` explicitly referencing the old name fails on reparse with `42703`. A `SELECT *` that reparses successfully but changes an output column name fails with `0A000`.
- **Chained transactions** normally inherit the isolation level, read-only setting, and DEFERRABLE setting through COMMIT AND CHAIN or ROLLBACK AND CHAIN. The snapshot, savepoints, and SET LOCAL settings do not carry over.

[PostgreSQL ROLLBACK TO](https://www.postgresql.org/docs/18/sql-rollback-to.html) · [When PREPARE triggers a reparse](https://www.postgresql.org/docs/18/sql-prepare.html)

The inheritance rules change when **chaining immediately after an error**. We set SERIALIZABLE, READ ONLY, and DEFERRABLE, triggered division by zero, and ran either COMMIT AND CHAIN or ROLLBACK AND CHAIN.

| Error location | Completion tag | Settings for the next transaction |
| --- | --- | --- |
| Outside a SAVEPOINT | ROLLBACK | Session defaults, here READ COMMITTED, READ WRITE, NOT DEFERRABLE |
| Inside a SAVEPOINT | ROLLBACK | The outer transaction's SERIALIZABLE, READ ONLY, DEFERRABLE settings |

## 7. Batching requests through a driver

**When a driver sends a single SQL string**, PostgreSQL checks the syntax of the entire string first. Each example starts with an idle connection.

| Contents of one request | Results | Final connection state |
| --- | --- | --- |
| `BEGIN; SELECT '猫'; SELCT 2; COMMIT` | Only a syntax error `42601` at character 20 | Idle. Even BEGIN was skipped. |
| `BEGIN; SELECT '猫'; SELECT nonexistent; COMMIT` | BEGIN and the result “猫”, then undefined column `42703` at character 27 | Failed transaction. ROLLBACK required. |

Error positions count characters from 1 at the start of the relevant SQL, including Japanese characters. When a prepared statement is reparsed, the reported position can point into the original PREPARE instead of the shorter EXECUTE string. For constraint violations, we compare the error code and check which schema, table, column, data type, and constraint names the server returns. We also distinguish three rows with zero columns from a result with no rows.

**When a driver batches operations using the extended protocol**, the outcome depends on where it sends `Sync`. Each `Sync` marks a boundary at which the server reports its readiness for the next request.

1. Send three INSERTs without BEGIN. If the second hits a duplicate key, the first returns a success response but its change rolls back. The third never runs.
2. After a failure inside BEGIN, the server also ignores a ROLLBACK TO sent in advance within the same batch. Sending ROLLBACK TO again after Sync allows work to continue.
3. With a deferred foreign key, the server can return success for INSERT and report `23503` only at Sync. The connection returns to idle and the inserted row is gone.

[PostgreSQL extended protocol](https://www.postgresql.org/docs/18/protocol-flow.html) · [libpq tests against PostgreSQL](../formal/postgres/extended.py) · [TLA+ model of commit conditions](../formal/Extended.tla)

## 8. Write results and migrations

| Operation | Acceptance criteria |
| --- | --- |
| `RETURNING old.v, new.v` on INSERT, UPDATE, and DELETE | Returns the actual values before and after the change. The old value is NULL for an ordinary insert and the new value is NULL for a delete. |
| `ON CONFLICT DO UPDATE … WHERE false` | Locks the conflicting row even though it returns zero rows. Verify that NOWAIT fails on another connection. |
| Partial unique index | Returns `42P10` when the conflict target lacks a matching predicate. Other unique constraints still apply. |
| MERGE | Applies the first matching condition. Rechecks conditions after waiting for another writer. Updating the same target twice fails the entire statement with `21000`. |
| Another connection commits an insert at the intended MERGE key first | Some cases return unique violation `23505`. MERGE must not automatically update the existing row. |
| CHECK … NOT VALID | Allows existing violations when adding the constraint. Rejects new violations. VALIDATE fails until the existing rows are fixed. |
| MATCH FULL on a foreign key | Rejects a composite key with only some fields NULL. Also check that parent updates and deletes propagate as specified by CASCADE or SET NULL. |

[MERGE in PostgreSQL 18](https://www.postgresql.org/docs/18/sql-merge.html) · [Changing columns and constraints](https://www.postgresql.org/docs/18/sql-altertable.html) · [Additional SQL and full responses](../formal/postgres/sessions.jsonl)

## 9. Reproducing the checks and remaining work

```sh
nix develop -c tools/postgres
```

This command creates a temporary local cluster and removes it on exit. Alongside the existing 12 examples derived from Lean, it runs 761 Simple Query messages, 48 transaction and connection tests, and 23 extended protocol tests. The 48 tests include 80 lock combinations. The suite also checks 4,860 type and assignment combinations, three-valued logic, and arrays, and compares index scans with full table scans. See the [verification scope and assumptions](verification-map.md). These counts do not measure compatibility coverage.

For fixed examples, we record SQL, values, column names, built-in type identifiers, type modifiers, command tags, error codes, and transaction states. In tests with multiple connections, we confirm which operation is blocking each request that should wait before proceeding. The extended protocol checks also cover selected prepared statement parameters and results in text and binary formats.

A TLA+ model with one connection and one row checks skipped messages after errors, explicit and implicit commits, and deferred errors at Sync. We verify wire data interpretation against PostgreSQL. A separate [portal model](../formal/Portals.tla) checks fetch positions and lifetimes with one level of SAVEPOINT.

[Tests with five ORMs against PostgreSQL](orm-reference.md) also check the constraints each migration actually creates, the SQL it issues, duplicate key violations, and results after reconnection.

The next step is to run the same operations against the Blood server and compare the product results separately. Current verification leaves gaps in SQL syntax, data types and collations, arbitrary concurrent schedules, and the full set of operations across all nine clients.

## 10. Comparing query rewrites and execution histories

[Acceptance criteria](../.ael/query_oracles.k) · [Checks against PostgreSQL](../formal/postgres/query_oracles.py)

The 40 sequences of length 0–3 over 0, 1, and NULL give 1,600 pairs of left and right inputs. Preserving the order and duplicates of the left rows, we compare EXISTS with a JOIN on a deduplicated right input and NOT EXISTS with exclusion via an outer join. For each, we also compare the rows and column types against independently computed expectations. We check FILTER against a conditional count as well.

- With 1 on the left and two copies of 1 on the right, substituting an ordinary JOIN doubles the row count.
- With 1 on the left and NULL on the right, NOT EXISTS is true and NOT IN is unknown.

In a separate test, three connections read the range of keys 1–3 and then each inserts one distinct key. No serial order can produce a history where all three see an empty range and all three commit. Under REPEATABLE READ, we produce that history and verify that the checker classifies it as nonserializable. Under SERIALIZABLE, the same operations yield one commit and two `40001` errors. In a control run that executes the transactions serially from the start, all three commit. We check 18 histories across six orderings. This test covers a fixed range read and new inserts.

## 11. COPY and connection reuse

[AEL for COPY and locks](../.ael/transfer.k) · [Client tests against PostgreSQL](../formal/postgres/transfer.py)

- In CSV, distinguish an unquoted empty field from a quoted empty string and check commas, newlines, and Japanese text. In binary data, distinguish NULL from an empty byte string. Feed the input to the client one byte at a time and compare every output byte in a fixed order.
- In a 65-byte binary example, all three rows load even if one or both bytes of the two-byte trailer are missing, provided the client signals successful completion. Ending after the first 47 bytes loads the two complete rows. Cutting off the input within the final column or appending data after a complete trailer yields `22P04`. Distinguish successful completion from client cancellation and connection loss.
- Introducing a duplicate key, an invalid integer, or an unclosed quote partway through the input yields `23505`, `22P02`, or `22P04`, respectively. Rolling back to the SAVEPOINT leaves only the rows present before COPY.
- Rolling back releases transaction-level advisory locks acquired after the SAVEPOINT. A session-level lock acquired twice remains held after one release. DISCARD ALL returns `25001` inside a transaction. Outside a transaction, it resets locks, prepared statements, temporary tables, and the search path.

### Parsing in Blood

The [parser](../pkg/parser/parser.blood) parses an entire Query at once using the Nix-pinned libpg_query, derived from PostgreSQL 18.4. It copies the AST and diagnostics into Blood strings before freeing the C result. Error positions count characters starting at 1, while AST locations use byte offsets. The library's diagnostics lack SQLSTATEs. SQL execution and connection tests compare SQLSTATEs, including those for runtime errors.

`nix develop -c blood test --engine native -k parser` reads the same 761 messages from five files as the PostgreSQL 18.7 reference tests, plus [five cases](../formal/postgres/parser.jsonl) whose failure stage was determined on PostgreSQL. It checks statement counts on success, empty input, and syntax error positions in later statements, among other cases. When a runtime error causes later statements to be skipped, the number of statements that received responses sets a lower bound. This check alone cannot establish whether rows or types match.

[Translation into executable instructions](../pkg/parser/statements.blood) covers the demo's bigint and text column definitions, primary keys, NOT NULL, single-column nonunique indexes, column additions, row operations, equality predicates, ascending sorts, and transaction start, commit, and rollback. Statements containing unsupported clauses pass through as `Unsupported` in their original order. The [translation tests](../pkg/parser/statements_tests.blood) catch cases where translation drops multiple assignments, partial indexes, or LIMIT inside INSERT, among other errors. Catalog name resolution and SQL execution results are checked separately.

### Open projection gap observed in the archive test

On the local Simple Query server at `fbdee60`, the last statement returns
`0A000`. The pinned PostgreSQL 18.7 server returns 1, 2, 3, 4 and 6.
The [single_s3 restart check](../formal/single_server.py) checks both columns
using `SELECT * FROM items ORDER BY id`. Keep this narrower projection as a
separate compatibility case.

```sql
CREATE TABLE items(id bigint PRIMARY KEY, label text);
INSERT INTO items VALUES (1,'saved'), (2,'saved'), (3,'saved'), (4,'saved'), (6,'saved');
SELECT id FROM items ORDER BY id;
```
