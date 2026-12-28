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

## Checking that a restore stops at the published position after disk loss

The [Blood restore test](../formal/archive_restore.py) saves a real checkpoint and WAL, then deletes the original directory. It takes a checkpoint at position 10, updates branch 9 at 11, releases snapshot 5 at 12, and writes the same value again at 13. Even with a complete external copy of the WAL through 13, the test requires the following results for each published position.

| Published position | Attempt to release snapshot 5 | Position of the next write |
| --- | --- | --- |
| 11 | Succeeds and advances to 12 | 13 |
| 12 | Fails because the snapshot has already been released. The position stays at 12. | 13 |

Every branch has identical rows and diffs at 11 and 12, so the release result reveals whether the restore reverted to the older version. In ordinary local recovery, `head` is a guaranteed lower bound. With `head` at 12 and a complete WAL through 13, recovery reaches 13. For an external restore, [host.restore](../pkg/host/restore.blood) receives the WAL through 13 and writes only the bytes through the selected position to an isolated destination.

For each position, the [ordering model](../formal/ArchiveRestore.tla) generates three cases. Recovery either runs uninterrupted, stops during replay of the first WAL record, or stops immediately after the post-replay sync. In the interrupted cases, the test verifies that a second process cannot open the database concurrently, then kills the recovery process. For each path, it reopens the database twice and checks the rows, diffs, and results in the table above. At position 12, if a required run or the WAL tail is missing or corrupt, recovery must refuse to proceed and leave the input unchanged.

The selected publication record supplies the generation, database-wide position, WAL end offset, and the keys and SHA-256 digests for the manifest, head, published WAL range, and each run. The pre-migration Blood restore procedure checks the tenant and database IDs, generation, dependencies, and end offset recorded in head. It takes an exclusive lock on a dedicated empty directory and replays the WAL in `.restore`. Once the database-wide position matches, it renames the directory to `db`, syncs the parent directory, and returns the position. The test verifies that `db` is absent both before and after the forced termination, then retries in a new empty directory.

Run `nix develop -c tools/verify branches`. The test selects the publication record and supplies the objects. Separate tests cover actual S3 communication.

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

The model assumes an atomic switch of the publication record, corruption detection, and commit information for each WAL record. For the catalog, it checks only whether a reference exists. Separate tests still need to cover actual S3 communication, obtaining commit information, byte-level validation, storage limits, mutual exclusion under concurrency, and Blood restores involving indexes and administrative operations.
