# Publishing archives and reclaiming old generations

**The restore point advances only when the system verifies the required files and a contiguous sequence of committed WAL records, then switches the publication record.** After the switch, the system retains the old generation, including its WAL, as long as a child branch or an active reader still references it.

The [acceptance criteria](../.ael/archive_gc.k) and [checker](../formal/archive_gc.py) combine the [interrupted publication tests](../.ael/records.k) with the [storage accounting example](../.ael/workspaces.k). Run `nix develop -c python3 -I formal/archive_gc.py` from the repository root.

## What a restore returns immediately after a failure

| Publication record at failure | Checkpoint | WAL to replay | Restored position and rows |
| --- | --- | --- | --- |
| Old generation G | `(1, old)` at position 1 | Insert `(2, keep)` at 2 | `(1, old), (2, keep)` at 2 |
| New generation A or B | Both rows at position 2 | Update key 1 to `new` at 3 and delete key 2 at 4 | `(1, new)` at 4 |
| Required data for the published generation is missing or corrupt | — | — | Refuse to restore. Never fall back automatically to an older generation, even if it is still available. |

An insert at position 5 has also committed locally. A restore from the external archive excludes position 5. While G is published, the archive leaves WAL positions 3–5 unprotected. After the switch, only position 5 remains unprotected. See [local recovery](recovery-order.md) for ordinary restarts.

- The shared run already exists. The checker covers all 64 possible subsets of six uploads for A, comprising its manifest, directory, catalog, private run, and two WAL records. It compares restores with an empty cache before and after publication, including retries that upload identical content.
- Both A and B are complete and built from G. The checker tries each publication order. The first generation published stays in place even if a lost response triggers a retry or the other operation completes late.
- The checker removes or corrupts each of G's five dependencies and A's seven dependencies in turn. Corruption includes a partially written manifest. WAL cases include a missing first or last record, duplicates, reversed order, records beyond the published position, and uncommitted records. If the system cannot determine what the references point to, GC also stops deleting data.
- The checker compares the uploads against an independent record of the checkpoint position, its dependencies, and each commit. If a checkpoint covering position 2 claims to cover position 3 and the restore applies only WAL record 4, key 1 incorrectly retains the value `old`. The system halts publication, restore, and GC if it detects this false claim or a replacement directory, catalog, run, or WAL under the same generation name, even if the final rows happen to match.

## Publishing across checkpoints

A copy restored at position 2 writes 99 at positions 3 and 4 and checkpoints at 5. If the original database has already published 30 at position 3, even the latest publication token cannot authorize the copy to replace it. A restore still returns 30. The [disk tests](../pkg/host/archive_tests.blood) and [publication model](../formal/ArchiveLineage.tla) cover this case.

Local publication requires a writable source and a dedicated destination. Before replacing `selected-v2`, the publisher syncs a 172-byte `ZAL3` receipt in `log2-<generation>/lineage.v3` on the source. It records both verified tokens, the manifest digest and the published WAL extent and digest. If the process stops on either side of the switch, a retry can compare both tokens with the actual selector. A checkpoint verifies the receipt and writes it into the next log before switching `current.v3`. Collection verifies installed and complete staged receipts against the predecessor and syncs their removal before unlinking its WAL. If an earlier collection already removed the WAL, the selected carry must still match the retired receipt. A quiescent publisher syncs the directory containing `current.v3` before retiring these verified copies and replacing the selected carry.

While holding the destination lock, a local publisher checks the original selector digest or absence after replay and again before replacement. A change during replay leaves the old receipt intact. A later change leaves the prepared receipt for retry. Keep other writers out of the directory. The lock coordinates cooperating publishers, and an external write can still race the final rename.

The live worker returns the manifest digest, WAL extent and WAL digest with the verified tokens. The writer compares all three with the pinned cut before recording the receipt, including after a generation switch. Append validates a changed receipt against the durable WAL prefix before writing and checks that the receipt stays unchanged through publication. An interrupted carry into an unpublished log must match the prior tokens and the empty WAL of the new generation. These checks use the existing receipt layout.

Suppose publication stops after preparing 3 against 2. Copy the source to A and B. A checkpoints and prepares 4, then B publishes 3 first. The store rejects A's stale ETag. A can retry with the latest token once it verifies that its history includes 3. The [S3 test](../formal/s3_restore.py) repeats interrupted preparations through 6 with competing publications at 3 and 4.

When a new preparation displaces an unresolved one, the publisher writes and reads back an immutable `ZLP2` object containing the old base and candidate tokens and the SHA-256 digest of any previous link. A 204-byte `ZAL4` receipt stores the newest link digest. A retry in a later generation follows these links from newest to oldest only if neither local token proves ancestry. Missing or damaged evidence required for the update stops publication. Confirming the latest candidate releases the local reference. Other copies may still need the remote objects, so the publisher leaves them in place. Restore needs only the selected dependencies.

Two histories can diverge at position 3, writing 30 and 99, then both write 40 at 4 and checkpoint at 5 after the retention window. Even with identical remaining rows and timestamps, the second writer cannot reconfirm 5 or advance to 6 after the first publishes 3 and 5.

Every `ZJM3` manifest includes 32 bytes of history, initially all zero. Each checkpoint hashes the previous sealed manifest, the committed WAL prefix (including an empty prefix) and each ordered new block separately with SHA-256. It hashes the concatenated digests again. The publication token covers the entire manifest, preserving the distinction after WAL collection. This digest cannot recover discarded updates or authenticate a writer with unrestricted access to the files.

An exact retry can reconstruct a missing local receipt. Restore writes one for the selected position. If collection has removed the old logs and ancestry cannot be proven, publication fails. Recovery refuses older manifest formats.

## Checking that a restore stops at the published position after disk loss

The [Blood restore test](../formal/archive_restore.py) saves a real checkpoint and WAL, then deletes the original directory. It takes a checkpoint at position 10, updates branch 9 at 11, releases snapshot 5 at 12, and writes the same value again at 13. Even with a complete external copy of the WAL through 13, the test requires the following results for each published position.

| Published position | Attempt to release snapshot 5 | Position of the next write |
| --- | --- | --- |
| 11 | Succeeds and advances to 12 | 13 |
| 12 | Fails because the snapshot has already been released. The position stays at 12. | 13 |

Every branch has identical rows and diffs at 11 and 12, so the release result reveals whether the restore reverted to the older version. In ordinary local recovery, `head` is a guaranteed lower bound. With `head` at 12 and a complete WAL through 13, recovery reaches 13. For an external restore, [host.restore](../pkg/host/restore.blood) receives the WAL through 13 and writes only the bytes through the selected position to an isolated destination.

For each position, the [ordering model](../formal/ArchiveRestore.tla) generates three cases. Recovery either runs uninterrupted, stops during replay of the first WAL record, or stops immediately after the post-replay sync. In the interrupted cases, the test verifies that a second process cannot open the database concurrently, then kills the recovery process. For each path, it reopens the database twice and checks the rows, diffs, and results in the table above. At position 12, if a required run or the WAL tail is missing or corrupt, recovery must refuse to proceed and leave the input unchanged.

The selected publication record supplies the generation, database-wide position, WAL end offset, and the keys and SHA-256 digests for the manifest, head, published WAL range, and each run. The Blood restore procedure locks a private empty directory and checks the database ID, generation, head, published WAL range, runs and replay position before staging. It reopens the staged store in `.restore-v2`, writes the identity, publishes `db.v2` by rename and syncs the directory. The test verifies that `db.v2` is absent both before and after the forced termination, then retries in a new empty directory.

Run `nix develop -c tools/verify branches` for these cases. The local restore fixture supplies the selected publication and objects.

## Conditional publication on S3

The same command runs an [anonymous loopback test](../formal/s3_restore.py). It first verifies that the pinned `rclone serve s3` rejects duplicate creation and replacement with a stale ETag with HTTP 412.

Dedicate `database-v2/<32 lowercase hex digits>/` to the database. Publication and selector-based restore require `s3:ListBucket` restricted by `s3:prefix` to that exact prefix, plus object reads and conditional writes for publishers. Direct restore from supplied references uses object reads alone. Only listing can find arbitrary pre-release run names and bare digests. ListObjectsV2 scans retain one ordered page at a time, with at most 64 keys, 256 KiB of XML and a 4 KiB continuation token. Each continuation page must contain a key beyond the previous page, including on the final response. An empty first page is valid only for an untruncated listing. An unselected upload cannot exhaust a page-count limit. An incomplete, malformed or non-advancing listing stops the operation.

Admission checks direct archive names and nested legacy filenames before upload or cold restore. Publication rechecks after upload, after replay and before a conditional selector write. A legacy key discovered late leaves uploaded immutable objects and any durable preparation receipt available for retry. Exclude external tools and older writers from the prefix during operation. S3 cannot atomically condition the selector write on a listing of other keys. Concurrent V2 publishers still compete using the selector ETag.

The publisher locks a quiescent database and stores its manifest, head, committed WAL prefix and runs under database-specific keys derived from SHA-256 digests. It never overwrites an existing immutable object. It reads every object back, verifies the bytes and replays the database in a private directory on the source. After recording preparation it reads the dependencies again under their expected digests. A missing or damaged object leaves the previous selector in place. It then creates `selected-v2` with `If-None-Match: *` or replaces it with `If-Match` using the ETag from the selector read. Retrying the same publication resolves an uncertain outcome after a lost reply.

Stopping just before the switch from 11 to 12 leaves 11 restorable. Losing the reply after the switch leaves 12 selected. A delayed writer with a divergent history through 13 cannot overwrite it even with the latest token. After deleting the sources, the test restores 12 into two empty directories and checks the installed bytes and reopened state. Removing the required WAL prevents restore.

## Which references must be released before GC can reclaim space?

The checker follows references from the child's fork point to G and from G through the directory to the shared run. Whether the child or the active reader releases its reference first, the system retains G and WAL record 2 while the other reference remains. Once both are released, GC reclaims data unique to G and retains the winning generation's shared run and WAL records 3 and 4. If G is pinned after GC selects deletion candidates, GC rechecks references immediately before deletion.

A separate small example counts only runs. Owner 1 references 10 shared bytes and 3 private bytes. Owner 2 references the same 10 shared bytes. Total physical storage is 13 bytes.

| State | Reclaimable by removing only owner 1 | Reclaimable by removing only owner 2 |
| --- | ---: | ---: |
| No active readers | 3 bytes | 0 bytes |
| A reader is using the private run | 0 bytes | 0 bytes |
| After the read finishes | 3 bytes | 0 bytes |

If owner 1 is removed during the read, storage usage is still 13 bytes when the read finishes. It drops to 10 bytes once GC completes the deletion.

## How the checks detect faults

The test injects one fault at a time into the same checks and verifies that the expected operation exposes the discrepancy.

| Injected fault | First operation to expose it |
| --- | --- |
| Allow publication with just the manifest | Uploading only A's manifest switches G to A |
| Check only the WAL tail | Publication succeeds even when 4 immediately follows position 2 |
| Trust the position claimed by the manifest | Publication succeeds despite skipping the update at position 3 |
| Skip checks on the identifiers of referenced objects | Publication succeeds even after replacing A's directory with G's |
| Skip the second check of the source generation | B overwrites A after A is published |
| Ignore references immediately before GC deletes data | GC deletes G even though it was pinned after candidate selection |

The model assumes an atomic switch of the publication record, corruption detection, and commit information for each WAL record. For the catalog, it checks only whether a reference exists. Tests outside this model cover loopback S3 communication, commit evidence, byte-level validation and lock contention. Storage limits and Blood restores involving indexes and administrative operations still require separate checks.
