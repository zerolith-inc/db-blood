# Local WAL and crash recovery

**A transaction may have committed even if its success response never arrived.** An application that assumes a timeout means failure and resends the SQL risks executing the same operation twice. Here, ACK means a success response for the transaction as a whole. Individual statements within the transaction can succeed separately.

The [`local_recovery_cases` acceptance criteria](../.ael/recovery_order.k) cover `local` and `single_s3` when the local disk survives. S3 upload progress has no bearing on the commit decision. In `ha_s3`, a commit also requires [majority agreement](../.ael/commit.k).

## Expected results by crash point

Two separate connections attempt to commit batches to an empty table in order. A inserts (1, 'a'), (2, 'a') and B inserts (3, 'b'), (4, 'b'). Each batch ends with a commit record. Recovery may return an empty table, both rows of A, or all four rows of A and B. It must never return B alone, a partial batch, or a duplicate batch. The test requests rows in primary key order and cross-checks them against results from the index on the label.

| State at the crash | Result when the database resumes serving requests after recovery |
| --- | --- |
| One or both rows of A have been written, but the commit record has not | Empty |
| A's commit record has been written, but sync completion is unconfirmed. B has not started. | Empty if the record was lost. If a complete, valid record survives, sync it again and recover A. |
| A has synced but has not been published. B has not started. | A, even if other connections could not read A before the crash |
| A was published and the response was lost or the ACK was received. B's tail is incomplete. | A |
| A has synced. B's commit record has been written, but sync completion is unconfirmed. | If B's complete record survives, sync it again and recover A and B. Otherwise recover A. |
| Both commit records have been written, but the group sync has not started | Empty, A, or A and B, depending on the complete prefix that survives |
| Both batches have synced. Only A's response was lost and B's ACK was received. | A and B. Even if another crash occurs immediately after replaying A, the next recovery must yield exactly four rows. |

Recovery always restores synced commits. Beyond that point, it syncs again and accepts the contiguous sequence of complete commit records whose order and integrity it can verify. During normal operation, the system first syncs the batch, then publishes the entire batch, then sends the success response. New reads after publication include the batch. Existing snapshots remain unchanged.

After a short write, an out-of-space error, or a sync error, the system never uses the failed operation as evidence to advance the confirmed sync position. If the transaction may have committed, its outcome remains unknown until recovery determines it. The system may discard only a tail known to be uncommitted. If a committed record is missing or corrupt, or the system cannot determine the required history range, it preserves the original data and stops accepting requests. The table above assumes no such corruption.

## What TLC checks

[RecoveryOrder.tla](../formal/RecoveryOrder.tla) represents each batch as three frames, one for each of two rows and one for the commit record. Until the first crash, the model interleaves single-frame writes, syncs, publication, and responses. `sent` tracks responses sent and `received` tracks those delivered. Responses on separate connections can arrive in either order. The model decides at send time whether each response arrives or is lost.

At a crash, the log can end anywhere between the end of the last synced batch and the end of the data written. The model records completed syncs in `synced` for verification. Recovery ignores this variable and uses the surviving frame count to determine how many complete records remain. Replay results remain private until replay finishes. A second crash during replay causes recovery to rebuild from scratch. The model adds no new writes after the first crash.

In the [check configuration](../formal/RecoveryOrder.cfg), `WholePrefix` checks row order, missing or extra rows, and acknowledged history. `Order` checks the lower bound set by completed syncs, inclusion of surviving complete records, and the order of publication and responses. `Progress` checks that the system eventually resumes serving requests if no further crash occurs after replay starts and enabled recovery steps are never postponed indefinitely. It sets no upper bound on recovery time.

`CrashPrefix` compares WAL lengths before and after every crash, including a second crash during replay. The surviving WAL must extend at least to the synced end and at most to the end immediately before the crash. A crash alone also leaves the confirmed sync position unchanged.

### Reproducing a counterexample

Run the following from the repository root. It first checks the original model, then introduces a fault in a temporary copy that allows a success response after sync but before publication. The second TLC run detects the violation and exits.

```sh
nix develop -c bash <<'SH'
set -eu
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp formal/RecoveryOrder.tla formal/RecoveryOrder.cfg "$work"
cd "$work"
tlc -workers 1 RecoveryOrder.tla
sed -i 's/(1\.\.Applied)/(1..synced)/' RecoveryOrder.tla
tlc -workers 1 RecoveryOrder.tla
SH
```

The shortest counterexample takes five operations. Write A's two rows and commit record, sync, then send the response immediately, skipping publication. At this point, zero rows have been published. A separate temporary copy can also expose the error of truncating the log at the last confirmed sync position even though A's commit record survived. This takes five operations as well, consisting of three frame writes, a crash, and a resync.

The [`CrashPrefix` regression test](../formal/negative/rules.py) changes the maximum surviving WAL length to a fixed six frames. A violation occurs as soon as one frame appears after a crash with an empty WAL. Without the upper-bound check, even a history in which three unwritten frames appear and restore both rows of A would pass the whole-batch check.

The [existing Rust tests](../verification/rust/crates/verification/tests/commit.rs) cover the response history for a single key and the case where the unsynced tail is discarded. TLC checks cases in which the surviving frames form a contiguous prefix. Tests of the [M2 Blood implementation](local-kv.md) cover the single-writer WAL format, syncing, corruption detection in the committed range, I/O failures, and actual process termination.

## Why the local group still has three barriers

An independent lower bound on acknowledged history is necessary even when
every surviving record validates. Consider two histories in the same
generation and preallocated segment.

1. Append and acknowledge A. Crash before writing B.
2. Append and acknowledge A and B. Lose the part containing B, including
   its in-band commit marker.

Both can present the exact A-only image, including the same segment length,
generation, checksums and unused space. Recovery must accept the first and
refuse the second. With the existing KV fixture, truncating an acknowledged
185-byte WAL to its valid 88-byte predecessor fails to open with the current
head. Restoring the old head as well recreates the earlier valid store. This
also illustrates the limit of the current guarantee if **both** independent
files roll back together. Generation numbers detect reuse of an older segment
only if the expected generation survives independently.

Keep the current protocol. Sync the complete WAL group, sync its replacement
head, then persist the rename by syncing the parent directory. Writing the
head before flushing the WAL could leave a required record missing after an
ordinary interrupted append. Preallocation can amortize allocation but does
not solve either ordering or detection. A future two-slot head would still
need independent ordering and evidence that a damaged newer slot was never
acknowledged. No change to checkpoint selection, archive ownership, or
replicated majority admission follows from this local evaluation.

[Group recovery tests](../pkg/commit/group_recovery_tests.blood) rotate a
checkpoint, pin an archive, and append two more transactions. The archive
must restore the old cut while the live generation must reject that same
short suffix, a required torn frame, corruption and a stale generation. A
second test cuts before and after each sync for seeds 0–31, fences uncertain
writers, interrupts replay or its resync, then opens twice more. An
unsynchronized extension with a zero-filled suffix cannot be inferred to be
a sequence of complete frames from its length alone.

### Measurement on f0082055

Blood 0.0.28 release, shared i5-12400, default CPU affinity (0–11), NVMe/ext4,
loopback TCP and SCRAM. Eight persistent libpq clients issued Simple Query
`UPDATE items SET v=v+1 WHERE k=<client_id>` in autocommit on
`items(k int PRIMARY KEY, v int)` with 128 rows initially set to `v=3*k`.
Each round submitted eight queries before collecting their replies. All
command tags and 128 counters were checked. After four warmup rounds, a
separate strace of 16 rounds counted 16 groups for 128 commits.

| Work per group | Calls | Bytes transferred | Median traced time per call (µs) |
| --- | ---: | ---: | ---: |
| WAL pwrite64 | 1 | 1,448 | 13.5 |
| WAL fdatasync | 1 | — | 995 |
| Temporary head write | 1 | 60 | 17.5 |
| Temporary head fsync | 1 | — | 947.5 |
| renameat | 1 | — | 73 |
| Directory fsync | 1 | — | 617.5 |
| pread64 | 23 | 3,547 | 6 |
| getdents64 | 18 | 1,008 | 6 |

The same trace counted 20 opens, 20 closes, 12 newfstatat and 13 fstat
calls per group. The three selection checks in `commit.persist` cover entry,
post-WAL validation and post-publication validation. Namespace work and
repeated archive/run verification remain separate costs tracked in #166.
Traced syscall durations include scheduling and tracing overhead.

Seven untraced pairs alternated engine order, 64 rounds (512 updates) per
trial with local durability and PostgreSQL 18.7 fsync and synchronous_commit
enabled. The figures below are medians across trials with ranges in parentheses.

| Engine | Seconds | TPS | p95 ms | p99 ms |
| --- | ---: | ---: | ---: | ---: |
| Zerolith | 0.869 (0.352–1.026) | 589 (499–1,454) | 27.8 (10.2–31.5) | 47.2 (17.7–64.2) |
| PostgreSQL | 0.161 (0.061–0.319) | 3,180 (1,604–8,335) | 4.83 (1.27–13.28) | 6.02 (3.50–21.24) |

The large spread limits these numbers to a baseline. The storage format
and number of barriers are unchanged.
