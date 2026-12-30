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

Every branch has identical rows and diffs at 11 and 12, so the release result reveals whether the restore reverted to the older version. In ordinary local recovery, `head` is a guaranteed lower bound. With `head` at 12 and a complete WAL through 13, recovery reaches 13. For an external restore, [host.restore](../pkg/host/restore.blood) reads and installs only the selected WAL prefix. For later frames it checks the namespace and length fields with separate [range reads](../pkg/objectstore/README.md), skipping the values. Upload verification also requires the exact object extent.

Restore checks each run against its digest and manifest entry as it decodes the checkpoint. It retains the original directory and decoded catalog through WAL replay. Once the complete graph and position pass validation, it encodes each immutable node separately and checks its digest again before writing it. This bounds raw run buffers while the decoded state and selected WAL still scale with the published data.

For each position, the [ordering model](../formal/ArchiveRestore.tla) generates three cases. Recovery either runs uninterrupted, stops during replay of the first WAL record, or stops immediately after the post-replay sync. In the interrupted cases, the test verifies that a second process cannot open the database concurrently, then kills the recovery process. For each path, it reopens the database twice and checks the rows, diffs, and results in the table above. At position 12, if a required run or the WAL tail is missing or corrupt, recovery must refuse to proceed and leave the input unchanged.

The selected publication record supplies the generation, database-wide position, WAL end offset, and the keys and SHA-256 digests for the manifest, head, published WAL range, and each run. The Blood restore procedure locks a private empty directory and checks the database ID, generation, head, published WAL range, runs and replay position before staging. It reopens the staged store in `.restore-v2`, writes the identity, publishes `db.v2` by rename and syncs the directory. The test verifies that `db.v2` is absent both before and after the forced termination, then retries in a new empty directory.

Run `nix develop -c tools/verify branches` for these cases. The local restore fixture supplies the selected publication and objects.

## Conditional publication on S3

The same command runs an [anonymous loopback test](../formal/s3_restore.py). It first verifies that the pinned `rclone serve s3` rejects duplicate creation and replacement with a stale ETag with HTTP 412.

Both S3 profiles allow five seconds to connect and five seconds without
body progress during a transfer. A gateway may buffer an entire PUT before
forwarding it. Once the body is sent, the client allows five seconds plus
one second per 256 KiB uploaded for the response to start. The archive
worker retries after failure while SQL uses the durable local or replicated
WAL. Shutdown cancels active requests, including buffered uploads. Check
the verified external position after restart if a PUT reply was lost.

Dedicate `database-v2/<32 lowercase hex digits>/` to the database. Publication and selector-based restore require `s3:ListBucket` restricted by `s3:prefix` to that exact prefix, plus object reads and conditional writes for publishers. Direct restore from supplied references uses object reads alone. Only listing can find arbitrary pre-release run names and bare digests. ListObjectsV2 scans retain one ordered page at a time, with at most 64 keys, 256 KiB of XML and a 4 KiB continuation token. Each continuation page must contain a key beyond the previous page, including on the final response. An empty first page is valid only for an untruncated listing. An unselected upload cannot exhaust a page-count limit. An incomplete, malformed or non-advancing listing stops the operation.

Admission checks direct archive names and nested legacy filenames before upload or cold restore. Publication rechecks after upload, after replay and before a conditional selector write. A legacy key discovered late leaves uploaded immutable objects and any durable preparation receipt available for retry. Exclude external tools and older writers from the prefix during operation. S3 cannot atomically condition the selector write on a listing of other keys. Concurrent V2 publishers still compete using the selector ETag.

The publisher locks a quiescent database and stores its manifest, head, committed WAL prefix and runs under database-specific keys derived from SHA-256 digests. It never overwrites an existing immutable object. It reads every object back, verifies the bytes and replays the database in a private directory on the source. After recording preparation it reads the dependencies again under their expected digests. A missing or damaged object leaves the previous selector in place. It then creates `selected-v2` with `If-None-Match: *` or replaces it with `If-Match` using the ETag from the selector read. Retrying the same publication resolves an uncertain outcome after a lost reply.

Stopping just before the switch from 11 to 12 leaves 11 restorable. Losing the reply after the switch leaves 12 selected. A delayed writer with a divergent history through 13 cannot overwrite it even with the latest token. After deleting the sources, the test restores 12 into two empty directories and checks the installed bytes and reopened state. Removing the required WAL prevents restore.

## Running the single_s3 SQL server

Use a trusted, anonymous S3 service on 127.0.0.1 with an existing bucket.
This example assumes the [local SCRAM setup](../README.md#run-the-local-server-checks)
and a service on port 9000 that enforces conditional PUTs. The default profile
is still `local`. Each profile requires its own private data directory.

```sh
zerolith start --profile single_s3 --data-dir writer --s3-port 9000 --bucket zdb
```

Grant ListObjectsV2 on the bucket for the database prefix, GET on its
objects and conditional PUT with `If-None-Match` and `If-Match`. The endpoint
must support HEAD for empty WAL cuts and exact byte ranges with HTTP 206
and Content-Range. GET and HEAD must return strong ETags. On first start the writer checks that the generated
`database-v2/<id>/` prefix is empty, conditionally creates the immutable
empty WAL and reads it back before creating any local database files.
Other database prefixes can share the bucket. If initialization stops
after the PUT, that prefix can retain an unselected WAL. Retry with the
empty directory to generate a new ID. Only a verified publication creates
a restore point.

Save the 32-digit hexadecimal database ID printed to stderr outside the
writer disk. The server uses `database-v2/<id>/` in the bucket. Restart a
surviving writer with the same arguments, including during an S3 outage.
SQL commits wait for the local WAL sync. A worker uploads one pinned image
at a time and retries from the latest local cut on failure. Budget local
space for the live store, a pinned copy and verification replay.

The worker isolates its file descriptor table before SQL starts listening.
This keeps transfer, replay and cleanup descriptors separate from the WAL
and cancellation slots under the same open-file limit. Once the worker
has returned its transfer result, the SQL owner waits for local cleanup
before clearing the archive warning or pinning the next cut. The single_s3 server
requires Linux support for `close_range` with `CLOSE_RANGE_UNSHARE` and
`CLOSE_RANGE_CLOEXEC` and access to `/proc/thread-self/fd`.

### When the writer runs low on space

The resident single_s3 writer checks available blocks and inodes on the
locked journal directory before admitting a new WAL append, checkpoint
or archive pin. It uses the filesystem's unprivileged counts even while
the first upload is pending. An unknown or unusable sample stops new
admissions. The default local profile has no archive reserve.

The check rounds each file up to a filesystem fragment. It budgets for
the new WAL frame and replacement head, or a complete staged checkpoint
even when some runs can be shared. It also includes a 204-byte publication
receipt and two copies of the resulting image for the next pin and its
verification replay. Each copy includes the manifest, runs, head, WAL
and two directories. Until the previous pin is removed, its replay stays
in the budget even if compaction has made the live store smaller.

The writer budgets for each branch deadline when it accepts the deadline.
It allows 96 bytes per pending deadline in the WAL and both future copies,
rounding each extension up to a fragment. Crossings share one temporary
60-byte head and one inode because the writer processes them in order.
A crossing spends that allowance even if a later sample reports zero.
It syncs the clock in the ordinary WAL without consuming a database
version. Clock rollback cannot reopen the branch after a restart.

With an installed publication receipt or an active copy, rotation also
reserves one inode and 292 bytes rounded up to whole fragments for the
local switch record. Both use the same record. Neither copy includes it.

An additional 8 MiB and 16 inodes remain for recovery and filesystem
metadata. This operating margin allows 128 allocations of 64 KiB, well
above the 60-byte head replacement needed to promote a surviving frame.
It is a policy floor. Filesystem metadata costs vary, quotas can impose
tighter limits, and other writers can consume space after a sample.
This budget does not preallocate disk space. A physical write or sync
failure during expiry fences the handle until recovery. Recovery can
only preserve frames that survived the interruption. Use a dedicated
filesystem and monitor both free blocks and free inodes.

SQL reports `53100` (`disk_full`) at the refused durable operation.
This can occur at independent OID allocation during DDL, at COMMIT or
at Sync. Reads that require no durable changes and rollback can continue.
A read that advances the ordinary history boundary needs fresh admission.
Management changes return 503 `unavailable` with `same_request_id`. The
server keeps listing branches and closes expired ones, but retires them
only after space returns. A new execution time grant also needs space, so
a statement under a [time budget](agent-work.md) can fail with `53100`.
Its ROLLBACK still works.
Free space outside the database directory or expand the volume. Retry
the transaction after capacity returns. The archive worker retries
automatically. Never remove WAL, runs or archive scratch by hand.

### Check the durability of a surviving writer

Run as the operator with access to the private data directory. Match the
profile and endpoint of the writer. The server may be running or stopped.

```sh
zerolith status --data-dir local-data
zerolith status --profile single_s3 --data-dir writer --s3-port 9000 --bucket zdb
```

`zerolith status --retention` is a separate command. It asks the running
server through its administrator socket which history branches still need.

`committed` is the database position replayed through the local durable head.
`wal_bytes` counts the current WAL file, including any `unconfirmed_bytes`
beyond that head. Normal recovery may advance through a valid surviving tail.
`run_bytes` counts the runs referenced by the current manifest. The command
leaves the writer and archive unchanged. It replays both cuts in memory.
Killing a probe during a remote read leaves no replay files.

| Sample | Meaning |
| --- | --- |
| `selected=none external=none lag=none` | Local mode has no external coverage. |
| `committed=5` with `selected=3 external=3 lag=2` | The selected archive replayed through position 3 on this history. Two later positions depend on the writer disk. |
| `selected=3 external=unavailable lag=unknown` | Metadata was readable, but independent recovery or ancestry could not be verified. |
| `selected=unknown external=unavailable lag=unknown` | The selector was missing, invalid or unreachable. |

A running `single_s3` writer can add the following diagnostics to the same
line. They describe the writer for this data directory. The external cut
still comes from independent replay against the endpoint supplied to
`status`.

| Diagnostic | Operator action |
| --- | --- |
| `archive=degraded` | Check the archive endpoint, write access and local scratch space. The writer retries automatically. A readable older selection can still provide a verified restore point. |
| `limit=blocks` | Free blocks or expand the writer volume. Allow for the recovery margin and replay copies. |
| `limit=inodes` | Free inodes outside the data directory or increase the inode budget. |
| `limit=sample` | Check that the filesystem can report valid free space and inode counts. The writer refuses unsafe writes when sampling fails. |

The archive warning clears after successful publication and cleanup. The writer
tracks foreground and archive pin space checks independently. Each
refusal clears when that kind of check succeeds. A foreground refusal
takes precedence. Otherwise the limit reports any pin refusal, even if
the server has only served reads since restart. Live diagnostics use Linux
open file description locks on the data directory
and disappear when the writer exits. A pending transfer or lag alone
does not imply failure.

Exit 0 means a verified sample with no reported writer failure, including
positive lag. Exit 1 means degraded publication, a capacity refusal,
unavailable coverage or a failed local inspection. Retry if a concurrent
commit, checkpoint or publication changed the sample. Exit 2 indicates
invalid arguments. The check reads all selected dependencies and rechecks
the selector. Keep the database ID separately for disaster recovery.

### Restore after disk loss

After losing the writer disk, fence the old writer before restoring. Use
the saved database ID as `DB_ID`. The first command returns
`selected POSITION TOKEN` from the published selector. This metadata lookup
can succeed even if a required object has disappeared. Supply that exact
`TOKEN` to restore into a new empty directory.

```sh
zerolith archive-status --database-id "$DB_ID" --s3-port 9000 --bucket zdb
# Set TOKEN to the selected token before continuing.
mkdir -m 700 recovered &&
  zerolith restore --database-id "$DB_ID" --token "$TOKEN" --data-dir recovered --s3-port 9000 --bucket zdb &&
  zerolith start --profile single_s3 --data-dir recovered --s3-port 9000 --bucket zdb
```

Only start the recovered server after `restore` reports `restored POSITION`.
After fetching and replaying all dependencies, restore reads the selector
again before writing to the target. A missing or changed selector, a missing
dependency or a corrupt replay leaves the target empty. If publication
advanced, check the new token with `archive-status` and retry. Keep the old
writer fenced through startup. Use a fresh empty directory after an interrupted restore.
Later local commits can be lost. The selector reports the last publication.
Restore rechecks all referenced data. This loopback implementation does
not authenticate storage clients or provide distributed writer fencing.

Run `nix develop -c python3 -I formal/single_server.py result/bin/zerolith`
after `nix build` to exercise a disposable rclone service, the SQL server
and [bounded crash schedules](../formal/SingleServer.tla).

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
