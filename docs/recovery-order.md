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

The [existing Rust tests](../verification/rust/crates/verification/tests/commit.rs) cover the response history for a single key and the case where the unsynced tail is discarded. TLC checks cases in which the surviving frames form a contiguous prefix. Tests of the [M2 Blood implementation](local-kv.md) cover the single-writer WAL format, syncing, corruption detection in the committed range, I/O failures, and actual process termination. Group sync across multiple batches, consistency between SQL indexes and rows, and client observations remain for later tests.
