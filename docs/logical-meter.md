# Logical write volume and reservations

**The database reserves the row count and write volume together before applying a change.** If either limit would be exceeded, the statement stops with `53400`. A later rollback does not erase the bytes charged for a sequence advance that committed independently.

The [change budget contract](../.ael/agent_work.k) defines the requirements for these [checks](../.ael/logical_meter.k). Run the [reference implementation](../formal/logical_meter.py) from the repository root with `nix develop -c python3 -I formal/logical_meter.py`.

## What counts

For each change applied, count the logical record before compression or splitting into physical records. Exclude derived index entries, WAL headers, replication, and compaction. An update that changes a key records both the old and new keys and counts as one row. Applying an update twice counts as two rows even if the value stays the same.

Each line of the [fixed test vectors](../formal/vectors/logical_meter.tsv) contains the example name, row count, byte count, and full byte sequence in hexadecimal, separated by tabs. The checks never rewrite the expected values at runtime. For each example, they compare the byte sequence and its length and test limits one below, equal to, and one above the required amount. Row changes also get a test with a row limit of zero.

| Example | Operation | Rows | Bytes |
| --- | --- | ---: | ---: |
| `insert_null` | Insert `('a', -1, NULL)` | 1 | 25 |
| `insert_empty` | Insert with an empty string in the third column | 1 | 27 |
| `insert_utf8` | Insert with “雪” in the third column | 1 | 30 |
| `other_object` | Insert the same row as above into another table | 1 | 30 |
| `update_equal` | Update `('a', -1, '雪')` to the same values | 1 | 31 |
| `move_key` | Update the row at key `a` to `('雪', -1, '')` | 1 | 35 |
| `delete` | Delete key `a` | 1 | 9 |
| `catalog` | Set the `name` attribute to `items` | 0 | 22 |
| `sequence` | Set the sequence position `last` to 42 | 0 | 25 |

The next two examples verify that the first operation succeeds, only the second is rejected with `53400`, and the rejection leaves both counters unchanged.

| Limits | First operation | Second operation | Reserved immediately after rejection (rows/bytes) | Used (rows/bytes) |
| --- | --- | --- | ---: | ---: |
| 1 row, 100 bytes | Insert with NULL | Change key | 1/25 | 0/0 |
| 1 row, 25 bytes | Independent sequence advance | Insert with NULL | 0/0 | 0/25 |

## Reference encoding v1

These examples store numbers in big-endian order and strings in UTF-8. All lengths are in bytes.

1. Write version 1 as one byte, the operation as one ASCII byte (I for insert, U for update, D for delete, C for catalog, S for sequence), and a fixed object ID as an unsigned four-byte integer. The IDs are `0x01020304` for the table, `0x01020305` for the other table, 2 for the catalog, and 3 for the sequence.
2. Write the key length as an unsigned two-byte integer, followed by the key. A delete ends here. For updates only, write a one-byte flag (0 or 1) indicating whether the key changed. If it changed, append the new key in the same format.
3. Write the resulting column count as one byte, then record every column in order. Each column starts with a one-byte type tag and a one-byte presence flag. The ASCII type tags are `t` for a string, `i` for a signed four-byte integer, and `b` for a signed eight-byte integer. A NULL ends with the presence flag set to 0. A flag of 1 is followed by an unsigned two-byte length and the value. Even an empty string has a two-byte length field set to 0.

## SAVEPOINT and independent sequence advances

Set the limits to 2 rows and 85 bytes. Reserve `insert_null` in the parent transaction, then reserve `move_key` after a SAVEPOINT. The reservations now total 2 rows and 60 bytes. The 25 bytes for an independent sequence advance fit exactly. With an 84-byte limit, the sequence advance fails with `53400` and leaves the earlier reservations intact.

| With an 85-byte limit | Reserved (rows/bytes) | Used (rows/bytes) |
| --- | ---: | ---: |
| Independent sequence advance commits | 2/60 | 0/25 |
| ROLLBACK TO undoes the key change | 1/25 | 0/25 |
| Reserve a delete at the same SAVEPOINT and transfer the reservation to the parent with RELEASE | 2/34 | 0/25 |
| If the parent issues COMMIT | 0/0 | 2/59 |
| If the parent issues ROLLBACK | 0/0 | 0/25 |

The same checks detect each of the following errors individually. They catch conflating NULL with an empty string, omitting the new key, rejecting a reservation that exactly meets the limit, advancing a sequence without accounting for existing reservations, overlooking reserved rows or used bytes, refunding the sequence charge on ROLLBACK TO, and losing a reservation on RELEASE.

The field widths and type tags above apply only to these reference examples. The examples cover only sequence advances that persist independently. The [budget model](../formal/Budget.tla) covers contention between transactions. These reference examples omit recovery and execution time measurement.

## SQL DML encoding v2

The Blood executor measures each supported INSERT, UPDATE and DELETE before staging its heap change. The [v2 vectors](../pkg/executor/logical_cost_tests.blood) cover bigint and text. The [record contract](../.ael/logical_meter.k) identifies a table by its creating branch and OID. It frames the primary key or heap locator, any changed key and the complete resulting tuple in network byte order. Deletion ends after the original key. The executor counts bytes while traversing the logical record. Only the byte-vector tests materialize that record.

Boolean fields use the ASCII tag `o` and a single `t` or `f` byte. Varchar uses the ASCII tag `v` and UTF-8 values. Its catalog definition includes a four-byte character limit after the tag, with zero for unlimited length.

For a table with a text primary key, bigint and text, inserting `('a', -1, NULL)` costs 44 bytes. Empty text costs 48 bytes and `'雪'` costs 51 bytes. An update restoring NULL after a transient change still counts both changes.

`Session.pending_cost` reports the current transaction's DML and, for sessions bound to a budget, catalog changes. Parse, Describe and Bind add nothing. Execute stages the cost until successful implicit Sync or explicit commit. A failed implicit cycle discards it. `Session.committed_cost` reports publications observed by that session, saturating each counter at the unsigned 64-bit maximum.

### Point UPDATE work per affected row

[Issue #201](https://github.com/zerolith-inc/db/issues/201#issuecomment-8235218253) compares `f0082055` with the isolated meter change in `82b83aa2` on Blood 0.0.28, a shared i5-12400 (CPUs 0–11) and local NVMe/ext4. Each native release run used one Simple Query executor session and a fresh durable local store. Each table had one row `(k int PRIMARY KEY, v int, payload text)` with `k=1`, `v=0` and seed-35 alphanumeric text. After one warmup `UPDATE t SET v=v+1 WHERE k=1`, measure 64 updates inside a transaction followed by rollback, then 32 autocommits. Check every command tag, the final value and the full payload after each window. The logical charge remains 51 bytes plus the payload per UPDATE.

Medians below use seven alternating pairs after one warmup pair. Values run from base to candidate. Allocation counts use Blood heap counters. Copied bytes cover out-of-line `memcpy` and `memmove` calls and exclude inlined copies. Allocation counts and rollback copy totals were identical across repeats of each build. The largest within-build spread for autocommit copies was under five bytes per row.

| Payload | Window | Allocations | Allocated bytes | Copied bytes |
|---|---|---:|---:|---:|
| Empty | Rollback | 283.55 → 277.55 | 146,176 → 145,568 | 31,928 → 31,809 |
| Empty | Autocommit | 379.91 → 373.91 | 155,340 → 154,732 | 53,987 → 53,868 |
| 4 KiB | Rollback | 291.55 → 283.55 | 195,369 → 186,502 | 81,334 → 72,972 |
| 4 KiB | Autocommit | 388.53 → 380.53 | 238,302 → 229,435 | 123,633 → 115,271 |
| 64 KiB | Rollback | 292.55 → 284.55 | 932,713 → 800,966 | 818,692 → 687,450 |
| 64 KiB | Autocommit | 391.28 → 383.28 | 1,334,437 → 1,202,690 | 1,102,793 → 971,551 |

A separate dev trace counted **four composite key encodes, two heap key encodes and three lock reads per row** on both revisions at all widths in both windows. Timing and WAL growth require uninstrumented builds.

Run the checked-in work bounds with `nix develop -c blood test --engine native pkg/executor/logical_size_tests.blood`. Restoring `logical_record(...).len()` at the UPDATE call site raised the wide run to 55,485,000 allocated bytes, exceeding the narrow-adjusted 53,381,640-byte bound. Separate regressions reject copying a changed composite key and reversing the component order.

To reproduce the table, use the scratch instrumentation and alternating run script linked above. Run these commands in separate instrumented release and key-trace archives inside `nix develop`.

```sh
BLOOD_NO_VERDICT_CACHE=1 blood test --engine native --release -k 'profile point updates' --show-output
BLOOD_NO_VERDICT_CACHE=1 blood test --engine native --dev -k 'profile point updates' --show-output
```

## Catalog and sequence encoding v2

A session bound by `Session.for_work` reserves the complete logical table or index definition before staging it. Catalog and sequence changes use bytes and zero rows. An index definition counts once even if creating or dropping it rewrites many postings. A generated primary key index also has its own definition. Private heap locators add no separate charge.

The [catalog vectors](../pkg/executor/catalog_budget_tests.blood) use the v2 relation identity and a framed UTF-8 name. A drop ends after the name. A table definition contains all columns in order, including the type, primary and required flags and name. An index definition identifies the owner by creating branch and OID, the column by ordinal and the primary status by one byte.

The [shared sequence vectors](../pkg/transactions/sequence_budget_tests.blood) identify each counter by branch and framed key. One publication records the unsigned high-water mark once, even if the range holds several OIDs. A retry reuses the range. Independent spending appears in `Engine.work_usage` as soon as allocation commits, outside the transaction totals in `Session.pending_cost` and `Session.committed_cost`.

For example, `CREATE TABLE t(k bigint)` spends 32 bytes for its OID and reserves 30 for the definition. At a limit of 61 bytes, allocation succeeds and the definition fails with `53400`. The table stays absent and 32 bytes remain spent. At 62 bytes, COMMIT spends all 62 and ROLLBACK leaves only the 32. At zero, even the OID stays available.

## SQL reservations and recovery

The local server persists policies with management decisions and binds the authenticated principal on SQL dispatch. It restores the limits on first use after restart. The server durably reserves time before execution and charges outstanding grants after a crash. Statements of one principal share a grant of up to 50 milliseconds and extend it when less than 25 remain. The server returns an idle grant within about a second, before reporting or changing the budget and on a clean stop.

At the engine interface a trusted caller sets optional row and byte limits with `Engine.set_work_budget` and passes the returned identity to `Session.for_work`. At first use the session resolves its work handle in that engine. Committed SQL activity records the account principal. Independent sequence allocation consumes capacity without recording a SQL commit. The database shares spent counters across connections and branches for each principal. Limits and work handles belong to the open engine. On reopen the caller supplies the limits again and receives a new handle. The first assignment must cover all recovered spend. A limit of zero blocks positive use of that dimension. An omitted limit allows use up to the counter's range. Edits preserve both counters and fail below their combined value.

`Engine.work_usage` includes every unfinished reservation, even while a session waits for a row lock. On retry the engine restores the statement prefix. A successful publication transfers its reservation to spent work. An unknown outcome fences the engine and keeps the reservation even after disconnect. Recovery resolves it from the same WAL frame as the write. A surviving commit spends the reserved amount once. An absent commit leaves both the rows and the counters unchanged.

A charged write uses ZBE1 tag 7. After the branch ID it stores the length-prefixed UTF-8 principal, row and byte increments as little-endian u64 values, then the optional SQL actor and the ordinary sorted changes. This preserves the cost of intermediate edits even when only the final value remains. ZBC3 checkpoints store the ZBC2 receipt count and receipts, then a u64 count and one total in the same principal and counter format per charged account. ZBC4 also records the retained SQL activity before the receipt section. ZBC5 adds the execution totals before that activity, as a u64 count of length-prefixed principals and u64 milliseconds. Branch collection cannot erase the spent totals. Unpublished work stays out of checkpoints. ZBC1 and ZBC2 carry no charges. All five layouts require the [complete branch directory log](branch-kv.md), even when no raw edits were recorded.

A ZBX1 WAL frame records one principal's execution total. It holds the current database version, the u64 total and the length-prefixed principal. It advances neither the version nor the recorded clock, and the latest frame wins. A metered read therefore creates no version or receipt. The [grant tests](../pkg/transactions/time_budget_tests.blood) and [recovery tests](../pkg/branches/work_time_tests.blood) check sharing, live limits and damaged frames.

The [catalog recovery test](../pkg/executor/catalog_recovery_tests.blood) checkpoints the 62-byte table creation above. With a 94-byte limit, creating an index spends the last 32 bytes on its OID and fails with `53400` on the definition. Two successive reopens recover 94 spent bytes and no index.

An implicit Execute holds capacity until Sync. A failed implicit cycle releases all its reservations immediately. For example, a waiting session inserts one row (49 bytes) and updates the first matching row (52 bytes). The lock owner holds 50 bytes on the second row. If the owner commits the predicate change, the waiter skips that row and the two sessions spend 151 bytes together. If the owner rolls back, the waiter must update both rows. It needs 153 bytes. At 152 bytes the entire implicit cycle fails with `53400`.

Run `nix develop -c blood test --engine native -k 'logical cost' -k 'work budget'` to check the [v2 vectors](../pkg/executor/logical_cost_tests.blood), [SQL schedules](../pkg/executor/work_budget_tests.blood) and [disk and crash recovery](../pkg/executor/work_recovery_tests.blood). The [budget model](../formal/Budget.tla) covers contention and expiry. The [reservation model](../formal/WorkReservation.tla) checks a retried suffix and uncertain publication for two sessions. Its simultaneous reservation witness must disappear when only session 1 can reserve.
