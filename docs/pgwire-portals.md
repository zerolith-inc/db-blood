# Extended queries and portals in PostgreSQL 18.7

**A query can still be suspended after the client receives the last row.** When the server returns exactly the number of rows the client requested, it sends `PortalSuspended` even if there are no more rows. Check separately whether the client has read the entire result and whether the changes have committed.

[AEL acceptance criteria](../.ael/portals.k) · [Message sequences checked against PostgreSQL](../formal/postgres/portals.py) · [Existing session specification](../.ael/sessions.k)

## 1. Reading three rows in batches

Use `Parse` to name the following statement `q`. `Bind` creates portal `p`, which holds the values for execution, the result formats, and the position of the next row to read.

```sql
SELECT n FROM (VALUES (1),(2),(3)) AS t(n) ORDER BY n
```

Start without an explicit transaction. For each row of the table, read all the responses before sending the next group of messages. The last number in each Execute request is the maximum row count.

| Messages sent in order | Responses received in order |
| --- | --- |
| Parse(q) → Bind(p, q) → Execute(p, 2) → Flush | ParseComplete → BindComplete → DataRow(1) → DataRow(2) → PortalSuspended |
| Execute(p, 1) → Flush | DataRow(3) → PortalSuspended |
| Execute(p, 1) → Execute(p, 0) → Sync | CommandComplete(SELECT 0) → CommandComplete(SELECT 0) → ReadyForQuery(I) |

- When a batch reaches the limit, it has no completion tag, even if it contains the last row. Further Execute requests on an exhausted portal do not rewind it.
- If the second request uses a limit of 2 or 0 (unlimited), the server returns `SELECT 1` immediately after the third row. With a limit of 0 from the start, it returns three rows and `SELECT 3`. The tag counts only the rows sent by the Execute that completed the query.
- Execute itself sends no column metadata. Flush has no response of its own and lets the client read all responses so far before sending Sync.

### INSERT RETURNING completion tags and stored rows

On PostgreSQL, run `INSERT INTO events VALUES (1),(2),(3) RETURNING 1` on a temporary table. Returning a constant avoids assuming that insertion order determines result order.

| First Execute | Next action and response | Rows added after a successful Sync |
| --- | --- | --- |
| Limit 1, one row, suspended | Unlimited, two rows, `INSERT 0 2` | 1, 2, 3 |
| Limit 3, three rows, suspended | Unlimited, zero rows, `INSERT 0 0` | 1, 2, 3 |
| Limit 1, one row, suspended | Count rows through another portal, then send Close and receive CloseComplete | 1, 2, 3 |

Commit the first insert, execute the same statement again, and receive just one row. The same connection can already see **six rows before Close**. Discard the remaining results and commit. Reading the values again yields 1, 1, 2, 2, 3, 3.

The [shared transcript](../formal/extended_process.py) uses a regular table and
returns stored columns, including `RETURNING v,*,k`. It checks the full private
batch before draining, committed rows after early Close and rollback after a
late duplicate. The [bounded model](../formal/Returning.tla) runs one implicit
three-row insert with limits of 0–4, repeated Execute, Close, failure and Sync.
Five negative controls check partial staging, undo at Close, cumulative counts,
publication during Execute and publication after failure.

### Repeated columns and row size

For an unindexed `t(v text)`, consider a Simple Query inserting one 1,310,720-byte
ASCII literal and returning `v` 1,664 times. The declared Query length is
1,314,087 bytes, below the 1,073,741,822-byte input limit. One heap column
passes the width check. The encoded row takes 1,310,738 bytes, and the edit
with its counter fits a 1,310,909-byte attributed WAL frame (limit 1 GiB). Each field
fits a signed 32-bit length. Together they require a DataRow length of
2,181,044,742 bytes, above 2,147,483,647. [Lean](../formal/DataRow.lean)
checks the arithmetic without allocating the row.

The pinned PostgreSQL 18.7 source under `$ZDB_PG_REGRESS/../..` gives two
different checkpoints for INSERT VALUES with ordinary text and bigint.

* `FillPortalStore` copies every result to a minimal tuple before the first
  fetch. `heap_compute_data_size_ext` rejects data over MaxAllocSize
  (1,073,741,823) with `54000`. When only the aligned header pushes the
  allocation over that limit, `palloc0` raises `XX000`.
* `printtup` builds a StringInfo body for each fetched row. Its two-byte
  count, four-byte lengths (including NULLs) and formatted values must
  leave room for the trailing NUL. An overflow at this stage gives `54000`
  only if the row is fetched. The four-byte message length is separate.

These oversized outcomes are derived from source. The [scaled regression](../formal/negative/returning_size.blood.in)
runs the Blood executor in a private copy with MaxAllocSize set to 255.
On PostgreSQL 18.7, `pg_column_size(row(v,v))` for 118, 119 and 127 bytes
of text returns 262, 264 and 287 bytes. Subtracting the eight-byte
minimal-tuple offset gives 254, 256 and 279. No giant result is generated.

## 2. Rolling back a change that succeeded before Flush

Prepare `INSERT INTO events VALUES($1)` against an empty temporary table with a primary key. Use the same connection throughout.

1. Send Bind → Execute → Flush with the value 1. The server returns BindComplete and `INSERT 0 1` without ReadyForQuery.
2. Send Bind → Execute → Flush with 1 again. The server returns BindComplete followed by ErrorResponse (SQLSTATE `23505`).
3. Send Bind with 2 → Execute → Close the prepared statement → Sync. The server skips everything before Sync and returns only ReadyForQuery(I).
4. Execute the still-open prepared statement with 3 and read all rows in the same batch. Only 3 comes back. The server rolled back 1 and skipped the insert of 2. Sync returns ReadyForQuery(I).

In an explicit transaction, Sync returns `T` on success and `E` after an error. Sending Sync again in state `E` leaves the connection in `E`. The SAVEPOINT example below uses `ROLLBACK TO` to return to `T`.

## 3. Prepared statement and portal lifetimes

| Operation | Prepared statements | Portals |
| --- | --- | --- |
| Unnamed Parse | Replaces the unnamed statement | Both unnamed and named portals bound to the original statement can resume |
| Unnamed Bind | Unchanged | Replaces only the unnamed portal and preserves the positions of named portals |
| Empty Simple Query string in an explicit transaction block | Removes the unnamed statement | The unnamed portal can resume after EmptyQueryResponse → ReadyForQuery(T) |
| Simple Query containing `SAVEPOINT s` in the same block | Removes the unnamed statement and keeps named statements | Removes the unnamed portal and keeps named portals |
| Sync in an explicit transaction block with no errors | Preserved | Returns `T` and preserves suspended positions |
| Implicit commit, or COMMIT or ROLLBACK via the extended protocol | Both unnamed and named statements can be bound again | Closes both kinds of portals, even when suspended |

The transaction-end tests execute COMMIT or ROLLBACK through a separately named statement and portal. This isolates the effect of ending the transaction from the replacement of unnamed objects by Simple Query.

- A statement and a portal can share the name `q`. Suspend the portal after the first row, Close only the statement, and Parse `SELECT 9` under the same name. The original portal still returns 2 and 3. Close the portal as well and Bind the new statement to get 9. Repeated Close requests for either object return CloseComplete each time.
- Binding over an existing named portal before Close returns `42P03` even if execution has completed. Describe or Execute on a missing portal returns `34000`. Describe or Bind on a missing statement returns `26000`.
- Create a portal named outer before a SAVEPOINT and another named inner after it. Read one row from each. After `ROLLBACK TO`, outer returns 2 next and inner returns `34000`. Recover with Sync → `ROLLBACK TO`, recreate inner, suspend it after its first row, and issue RELEASE. Now inner returns 2 and 3, and outer returns 3.

## 4. Column metadata and formats in Describe

For `SELECT $1::int AS k, $2::text AS v, $3::bytea AS b`, check the following sequence.

1. Parse → Describe(statement) → Flush yields ParseComplete → ParameterDescription(23, 25, 17) → RowDescription. The column names are k, v, b and the type lengths are 4, −1, −1.
2. Bind → Describe(portal) yields BindComplete → RowDescription without parameter type information. Each portal reports its own formats. Describing the same statement again still reports text for every column.
3. Format code 0 means text and 1 means binary. Omitting the codes selects 0 for all columns. One code applies to all columns, and one code per column sets each individually. Switch input and output formats independently. For example, the text values `-42` and `\x00ff` become `ff ff ff d6` and `00 ff` in binary. Check the reverse direction as well.
4. Read −42, “日本語”, and `00 ff` through a portal with formats (1, 0, 1). While it is suspended, read 7, an empty string, and NULL through another portal. Describing the original portal again preserves its formats and position. A length of −1 denotes NULL and a length of 0 denotes an empty value.

Given the temporary table `items(id int, label varchar(5))`, run `SELECT label AS renamed, id + 1 AS computed, id FROM items`. The server returns the following metadata even when the table has no rows. Check the table OID against `'items'::regclass::oid` on the same connection.

| Column | Table OID | Table column number | Type OID | Type length | Type modifier | Format |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| renamed | OID of items | 2 | 1043 | −1 | 9 | 0 |
| computed | 0 | 0 | 23 | 4 | −1 | 0 |
| id | OID of items | 1 | 23 | 4 | −1 | 0 |

### Empty queries, zero columns, and zero rows

| SQL | Describe(portal) | Execute |
| --- | --- | --- |
| Empty string | NoData | EmptyQueryResponse |
| `CREATE TEMP TABLE empty(i int)` | NoData | CommandComplete(CREATE TABLE) |
| `SELECT` | RowDescription(0 columns) | DataRow(0 columns) → CommandComplete(SELECT 1) |
| `SELECT 1 AS n WHERE false` | RowDescription(1 integer column) | CommandComplete(SELECT 0) |

Describing a statement without parameters still returns ParameterDescription with a count of zero first.

## Verification scope

The [test client](../formal/postgres/portals.py) connects only to the temporary PostgreSQL 18.7 instance through the Unix socket specified by `ZDB_REFERENCE_SOCKET`. Each test opens a fresh protocol 3.0 connection, checks the types, order, and contents of responses after startup, and checks for extra responses at the end. For errors, it compares SQLSTATEs. Run these checks alongside the existing [libpq tests](../formal/postgres/extended.py).

The [TLA+ model](../formal/Portals.tla) covers two named SELECT portals with three rows each in an explicit transaction, fetch limits of 0–4, and one level of SAVEPOINT. It combines successful Bind, Execute, Close, Sync, SAVEPOINT, ROLLBACK TO, RELEASE, and transaction-end operations to check fetch positions, suspension, and which portals get discarded. For example, a rule that treats fetching exactly three remaining rows with a limit of three as completion produces a counterexample on the first Execute after Bind. A failing fetch on an earlier portal followed by ROLLBACK TO keeps the name occupied but releases the scan. Retry and DDL probes distinguish it from a successfully drained portal. A [separate model](../formal/Extended.tla) covers skipped messages and error recovery.

These tests establish reference behavior. Comparison with the Blood server, authentication negotiation, asynchronous notifications, and network failures are outside their scope.

Separately, [the two-server test](../formal/extended_process.py) interleaves named and unnamed SELECT batches while another connection updates and deletes rows. Two portals bound on opposite sides of an update return different versions of the same key, even after the source statement is closed and replaced. It checks the original Bind snapshot, per-column formats, repeated Describe, Flush, Sync, Close and reuse after errors. [The Blood executor tests](../pkg/executor/fetch_tests.blood) check that resuming never rescans the table and that branch expiry prevents the next batch or completion tag. The first Execute loads the matching rows into memory and retains their order for ORDER BY. The limit controls how many rows each response returns.

## Batched reads and loss of authorization

The following additional requirements apply to Zerolith branches and credentials. They are separate from the message sequences observed on PostgreSQL.

1. Run `Execute(p, 2)` on a three-row result. If authorization expires after the first row is sent, return the second row as well and suspend with `PortalSuspended`.
2. Reject the next `Execute(p, 1)` before returning the third row. This also applies to a pipelined request received before expiry if execution starts at or after expiry. Recheck authorization even when zero rows remain and the client only needs the completion tag.
3. If `Execute(p, 0)` is already running, it can return all remaining rows in that request. A new `Execute(p, 0)` cannot start after expiry.

Recheck authorization for each SQL `FETCH` request as well. Sending buffered responses with `Flush` or synchronizing the protocol with `Sync` grants no permission to fetch additional rows. For writes, recheck authorization at commit even if the client has already received the results.

## Reference checks before implementing local connections

`nix develop -c python3 -I formal/postgres/local_server.py` starts with an empty `main` and checks the demo's batch insert and rollback on duplicate keys against PostgreSQL 18.7. It sends 16 Simple Query messages over the same connection and compares empty strings, NULLs, Japanese text, syntax errors, a mid-batch COMMIT, failed transactions, and recovery. It reads an uncommitted insert and disconnects. On reconnect, it verifies that only the two committed rows are visible and that it can insert the same primary key used before disconnection and roll back. The comparator rejects 12 negative cases, including swapped column values and incorrect transaction states.

Next, the test uses `\bind` in psql 18.7 to insert, query, update, and delete rows. It recovers from a duplicate key error (`23505`) using a SAVEPOINT, checks that earlier changes committed, and verifies the columns, constraints, and indexes displayed by `\d`. It also checks that the second row, which the operations leave untouched, stays unchanged throughout. A pass here covers only the reference server's recorded behavior. Blood startup, authentication, restarts, and other clients require separate verification.

The same command also checks the [wire traces](../formal/postgres/simple_frames.py). On a separate connection, the test splits writes within a length field and within a Japanese character, then sends subsequent Query messages together. It checks the response sequence for 14 cases, each table's OID against the catalog, column numbers, and exactly one ReadyForQuery at the end of each Query. It rejects 12 incorrect responses.
