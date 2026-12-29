import ael
import ael.ref
import ael.impl

ael.Operation(ref.component("storage"), "read_record") {
    title = "Validate a range before interpreting its payload"
    statement = "Use bounded records with explicit identity, lengths and integrity checks. Validate a replacement completely before any reader or restore operation selects it."
    post = [
        "Require the expected database, immutable file, record kind and version. A checksum-valid block from a different object, offset or generation does not satisfy this request.",
        "Check offsets and encoded and decoded lengths against configured bounds, the parent index and the actual bytes returned before allocating a decoded buffer. Reject unknown mandatory flags and codecs. Consume exactly the advertised range.",
        "Validate the integrity of both routing metadata and payload. A checksum is for accidental corruption. Keep confidential access and authorization independent of it.",
        "On a corrupt cache hit evict and retry against the expected immutable object. Never fall through to an older visible value, an empty range or a different generation on a required read failure."
    ]
    preserves = [ref.invariant("layout_independence")]
}

ael.Operation(ref.component("storage"), "seal_run") {
    title = "Seal one branch-private run"
    statement = "Freeze one contiguous input set against an expected generation. Publish an immutable run with a range directory and an independently readable trailing locator."
    post = [
        "Track branch, relation or index, key encoding, schema encoding, collation version, row count, logical key bounds and minimum and maximum commit positions. Never compare incompatible encodings as if their bytes had the same order.",
        "Order keys ascending in the encoded comparison space. Within a logical key store versions newest first. Include all versions of a key needed at a range boundary even if split across adjacent blocks. Disallow duplicate logical key and version pairs in the resulting run.",
        "Use inclusive block extrema and half-open caller ranges. Preserve explicit distinction between deletion, SQL NULL, empty bytes and absence. Do not use a partial filter to suppress an inherited value without proof.",
        "A directory maps each block to its object-relative offset, encoded and decoded lengths, record count and key bounds. The footer locates the directory and the expected file extent. Validate coverage, order and counts at sealing and restore. Check a fetched block against its directory entry.",
        "Publish with a generation precondition after verifying the replacement and its dependencies. An obsolete writer cannot overwrite a newer manifest. Keep the previous input generation reachable until no retained root, active lease or in-flight rewrite needs it."
    ]
    preserves = [ref.invariant("layout_independence")]
}

ael.Operation(ref.component("storage"), "compact_versions") {
    title = "Retain the necessary versions for every protected cut"
    statement = "Choose private inputs using byte and read costs. A compaction is admissible only when every protected cut keeps its point, range and index results."
    post = [
        "Freeze the input set and lineage cuts. Keep versions inside the history window plus its visible predecessor and each older version selected by a root. Treat private transaction state separately from committed inputs.",
        "An older value might live in an unselected run or a shared ancestor. Keep the visible tombstone unless no such value could resurface in any protected view. Revalidate newly admitted pins and the surviving dependencies before retiring inputs.",
        "Do not reclaim from reference counts on branch names. Mark immutable dependencies through descendants, active statements, live cursors, snapshots, common diff bases, restore points and replay suffixes. Abort deletion on incomplete reachability information.",
        "Measure input and output bytes, temporary space, obsolete but pinned bytes, remote ranges fetched, generation retries and read amplification. Never start a replacement that consumes reserved recovery capacity. Recheck after interruption without publishing partial work."
    ]
    preserves = [ref.invariant("layout_independence"), ref.invariant("reachable_history")]
}

ael.Flow("record_cases") {
    title = "Reference bytes and retained-version scans"
    statement = "Check a bounded binary reference profile with verified directory offsets, split keys, exact ranges and tombstones. Keep the example independent of the eventual product codec."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("storage").operation("journal_replay")) { action = "Compare a run checkpoint with the remaining journal. Reject a missing required frame even when all run blocks and checksums are valid. Never fill the gap with an older version." },
        ael.Step(ref.component("storage").operation("read_record")) { action = "Alter a required block or supply a valid block from the wrong offset. Reject both before decoding values." },
        ael.Step(ref.component("storage").operation("seal_run")) { action = "Split versions of a single key across adjacent blocks. Compare every retained range with the unsplit input." },
        "Freeze a small run as bytes. Reconstruct all visible keys at each retained cut using independent snapshots and compare every interval, including empty ranges, across legal block splits and after pruning.",
        "In the finite fixture allow up to 4096 decoded bytes per frame, check both adjacent seven-byte entry counts, and reject 4097 raw bytes. Reject every truncated prefix and single-bit corruption of the required run. Recompute integrity fields for malformed lengths, directory offsets, unsupported versions, wrong identities, unknown kinds and invalid ordering to exercise structural validation independently.",
        "Require product codecs and recovery to preserve these observations on real immutable objects and local files. Include short reads, unavailable objects and cache races independently of this finite example."
    ]
    satisfies = [ref.requirement("shared_storage")]
    preserves = [ref.invariant("layout_independence")]
}

impl.Bind(ref.flow("record_cases")) {
    verified_by = [
        impl.file("formal/records.py", purpose = "Check the reference record decoder, required two-effect journal suffix after a valid checkpoint, pruned and unpruned range scans, split keys, structural faults and integrity failures."),
        impl.file("formal/vectors/run.hex", purpose = "Freeze the reference byte representation of the three-block example.")
    ]
}

ael.Component("storage_reference") {
    title = "Independent storage examples"
    statement = "Exercise finite run bytes and full-copy branch histories outside the product process."
    runtime = "python"
    preserves = [ref.invariant("evidence_integrity")]
}

impl.Bind(ref.component("storage_reference")) {
    owns = [impl.glob("formal/records.py"), impl.glob("formal/branch_oracle.py"), impl.glob("formal/branch_process.py"), impl.glob("formal/branch_stateful.py"), impl.glob("formal/histories.py"), impl.glob("formal/replay.py"),
        impl.glob("formal/restore_status.py"), impl.glob("formal/single_server.py"), impl.glob("formal/ha_server.py"), impl.glob("formal/client_history.py"), impl.glob("formal/durable_space.c"), impl.glob("formal/SingleServer.tla"),
        impl.glob("formal/archive_gc.py"), impl.glob("formal/archive_restore.py"), impl.glob("formal/publication_guard.py"), impl.glob("formal/s3_restore.py"), impl.glob("formal/retained_index.py")]
}

ael.Operation(ref.component("storage"), "journal_replay") {
    title = "Distinguish a tentative tail from missing durable history"
    statement = "Validate segment identity, ordering and complete transaction framing against independently established durable obligations before replay."
    post = [
        "Bind a segment to its store, database, authority epoch, start position and previous segment boundary. Include record kind, format, byte length, position, transaction identity, branch and integrity metadata. Check length arithmetic without wraparound before reading a frame.",
        "An ordered commit record identifies its complete effect set and predecessor. Account for every effect exactly once and reject missing, repeated or conflicting parts. No partial transaction or orphaned fragment may become visible. Replay catalog and index dependencies at the same version as their rows.",
        "A checkpoint covers complete transactions through its published position. Skip already covered effects by stable identity and position. Refuse incompatible history, conflicting contents at an occupied position or gaps. Reprocessing an identical operation during retry cannot duplicate it.",
        "A valid local commit record surviving beyond the last confirmed sync is eligible for validation and resynchronization. In replicated mode apply the agreed prefix established by current authority. Bytes present on a single replica cannot decide commitment.",
        "Stop on damage inside required history or when the required boundary cannot be established. Preserve evidence. Truncate a damaged suffix only with proof that every removed effect is outside the required history. Do not scan ahead for another apparent frame header."
    ]
    preserves = [ref.invariant("layout_independence"), ref.invariant("local_replay_prefix"), ref.invariant("replicated_prefix")]
}

ael.Flow("archive_interruption_cases") {
    title = "Interrupt durable replacement, upload and collection"
    statement = "Inspect the selected restore position and every retained dependency while publishing a second generation over an existing complete generation."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("host").operation("archive")) { action = "Interrupt publication after object upload. Keep the prior external position until verified publication." },
        ael.Step(ref.component("host").operation("restore")) { action = "Remove one referenced block. Refuse the requested restore without selecting an earlier root." },
        ael.Step(ref.component("host").operation("status")) { action = "Pause uploads while committing locally. Show separate committed and externally recoverable positions and no external point in local mode." },
        "Create a published generation G with a retained reader and child. Change one key and delete another. Stage G+1 with a new directory, run, catalog and WAL suffix. Delay a required block, repeat a successful upload after response loss and inject a stale completion from G.",
        "Before each upload, after each upload, during manifest write and on both sides of publication, restart without cache. The old generation remains usable while its roots exist. A complete but unselected upload does not advance the advertised restore point.",
        "Rename a new local selector over the old one under the publication lock. Before directory sync require a competing read to report contention. Stop the publisher. Require the reader to lock and sync the parent before reading, propagating sync failure. Retry successfully with the new token and usable object paths. Keep the selector bytes unchanged throughout.",
        "Race two compactions from the same G. Only a publication based on the actual input generation may advance it. Never delete the winner's shared dependencies when cleaning up a losing rewrite. Admit a pin between marking and deletion and revalidate that pin.",
        "Publish position 3 with value 30 over position 2. Restore 2, write 99 at positions 3 and 4 and checkpoint at 5. Even with the latest selector token reject this divergent successor before and after rotation. Preserve the winner and restore 30. A verified descendant may advance across multiple checkpoints after old logs are collected. Interrupt between preparing lineage and replacing the selector, then retry across a checkpoint from either durable outcome.",
        "Publish 2 and interrupt preparation of 3 before the selector switch. Copy the source, checkpoint and collect on A. After A prepares 4 against 2 let B publish 3. Refuse the stale conditional write by A, then allow A to advance to 4 with the token for 3. Repeat across successive interrupted preparations and checkpoints, including another concurrent advance to an intermediate candidate. Preserve all verified unresolved candidates with bounded local evidence. Reject missing or corrupt required proof and unverified histories without changing the selector.",
        "Fork from 2. Publish 30 at 3 on A and write 99 at 3 on B. Write 40 at 4 on both, then checkpoint at 5 with identical times outside the history window. Collect both WALs. After A publishes 5, B cannot confirm 5 or publish 6 with the current token, with or without an attempted retry at 5. Keep the selection unchanged. Allow A to reconfirm 5 without its local publication receipt and to advance across another rotation.",
        "Bind the checkpoint to the preceding sealed manifest, the committed WAL prefix including an empty prefix, and the ordered, separately delimited new blocks. Preserve this identity across restart, recovery and further collection, independently of optional publication receipts.",
        "On replay and after synchronization validate the receipt against the decoded WAL before truncating or advancing its head. Bind a retired receipt to the preceding generation before collection. Refuse a cut retained across closing and recreating the writer at the same path.",
        "Replace an installed receipt at replay or sync with an independently sealed prefix one byte short of a transaction. Reject before advancing the head. Refuse any temporary receipt left in a retired generation, since retirement synchronizes their removal before switching.",
        "Keep unrelated files under a numbered verification directory untouched. Refuse a nested journal there before repair, including legacy or foreign WAL.",
        "On one open writer, close a cloned pin and record a newer publication after append, with and without checkpoint rotation. Reject the closed completion and its retry before changing any receipt bytes, including when an identical cut has been pinned again. Accept an outstanding worker across the same advances and preserve its pending candidates on exact retry.",
        "After closing the old pin, interrupt a replacement copy and refuse the old completion before receipt installation. A duplicate close must leave a new worker intact even if its private directory reuses the previous inode.",
        "Pause a cloned close after its identity check and before cleanup. Try another close and immediate repin, then resume. Serialize the operations or refuse a contender while busy. Preserve the replacement copy and its ability to authorize a receipt. A closed writer cannot remove the next writer's copy.",
        "Stop a replica journal with its metadata run pinned. Admit the matching member, preserve its state and remove the stopped copy. Reject foreign member metadata before cleanup and allow recovery once the authentic bytes return.",
        "Recognize interrupted lineage receipts only under canonical temporary names with a matching ZAL3 or ZAL4 prefix and, in the selected log, the matching manifest digest. Refuse legacy or foreign evidence before replay, scratch cleanup or collection. Verify the carried receipt at both boundaries of a checkpoint switch before reclaiming the prior log.",
        "Stop after a checkpoint switch. Republish after removal of the retired WAL and reopen the source twice. Require a complete temporary receipt in the retired log to belong to that predecessor before collection.",
        "Before quiescent publication retires a predecessor receipt, sync the directory containing current.v3. On sync failure keep both receipts and the archive selection unchanged. Retry publication and reopen the checkpoint.",
        "Recheck the installed local selector or its absence after replay and before replacement. Preserve an intervening legacy record and refuse publication. Leave the previous receipt unchanged on detection during replay and retain an already synchronized preparation on late refusal.",
        "Stop after sealing a checkpoint with a carried receipt. Republish from the selected generation and reopen at the published position. Require agreement with the previous tokens and the complete staged selector when present. During replay introduce incompatible scratch or local selector bytes and refuse publication without changing either the receipt or the selection.",
        "In the active log, verify every complete staged receipt (172 bytes for ZAL3, 204 for ZAL4) against its checksum, the selected manifest and the digest of a WAL prefix ending at a decoded frame boundary or zero. Reject mismatches on open, during replay and after sync before further repair or collection. Accept genuine interrupted writes including 172 bytes of ZAL4 and zero-filled staging. Never promote a staged receipt.",
        "Restore the selected version to a fresh isolated directory. Compare rows, scans, index entries, catalog, retention roots and management outcomes. With a required range missing or corrupt, refuse restoration without substituting an older generation. A corrupt cache alone permits a verified refetch.",
        "In single_s3 lose the writer disk after checkpoint 10, edit 11, pin release 12 and another edit 13. Supply complete WAL through 13 but publish only through 11 or 12. Interrupt isolated restore during replay and after synchronization. Admit no partial target. Retry and reopen twice. Compare all branch views, diffs, pin release and the next version. A normal local restart with the same surplus frames must instead recover through 13.",
        "Restore the entire database in isolation. Never select an individual customer through archive restore. Only a portable branch export can move one customer view.",
        "Pass the selected publication and unsliced WAL to the host. Require the reported database position and installed bytes to match the selection. Refuse a legacy tenant-bearing record or a different database, generation, position, head extent or dependency identity, even when the object's own checksum is valid. Keep the archive and existing targets unchanged. During replay and after WAL sync, require the destination to remain unpublished and exclude another restore.",
        "On a loopback S3-compatible server fetch all selected dependencies twice into independent empty destinations. With WAL through 13 require exactly position 12, selected bytes, two restarts, the released pin and the next version. Observe each GET. Refuse a missing run (404), a successful response one byte short of the required WAL extent or an offline endpoint without publishing db, even with valid local files under the same keys.",
        "At the database prefix on loopback S3, reject legacy storage names without a selector and alongside a valid publication. Check every page before upload or selected restore. Preserve the source and all objects. Permit interrupted V2 objects, an exact retry and unrelated databases.",
        "Refuse a nested legacy WAL at the database prefix. Restore the selected position through 65,536 ordered one-key pages and again after adding an unselected object. Reject empty continuation pages and non-advancing keys.",
        "Place db/log-0/wal in a local archive before first upload and beside a selected publication. Reject publication and selected restore without changing any files. Rename the destination after preparation and substitute an empty directory. Refuse the switch and keep the previous selector in the original directory.",
        "On loopback S3 remove the selected WAL after authorizing an exact live retry. Refuse completion. Repair and restore the original position. Authorize a successor, close its writer and pin the same bytes from a reopened writer. Refuse the obsolete completion and restore the previous position.",
        "After preparation, remove or damage a replacement WAL locally and on S3. Refuse selector replacement, restore 11 and retry to 13 after repair. During the last remote listing before a quiescent receipt, substitute an equal-length valid source history. Refuse without replacing that receipt or the selector.",
        "Insert an obsolete S3 WAL key after upload, during replay or after receipt sync. On resumption refuse the selector switch and keep all existing objects. Preserve the original source or the already durable receipt. Remove the key and retry.",
        "On anonymous loopback S3 check conditional create and replacement against a stale ETag. Use separate quiescent sources. Delay an initial publication and a replacement after lineage sync. Refuse both stale completions. Reject a different body under an immutable key without overwriting it. Kill before switching and after switching but before reply. Retry the exact publication, reject a divergent successor even with a fresh token, delete the sources and restore the selected position 12 twice. A missing WAL must prevent installation.",
        "With 11 selected locally and on loopback S3, kill the quiescent publisher twice during verification of 12. Bound scratch to one replay under .archive-v2/replay-<database hex>, exclude competing source owners and preserve unrelated .verify-* files. Flip the first WAL byte or remove the manifest and require refusal without changing scratch, the source or the destination. Restore 11 before retry, then publish and restore 12 with no scratch left.",
        "Repeat both interrupted quiescent publications with the last WAL checksum byte flipped beyond the receipt for 11. Reject the retry before changing any source, replay or destination file.",
        "Refuse a zero database ID before uploading. Reject a checksummed batch containing a journal put and another key, preserving the previous selection and receipt. While replaying a quiescent upload, replace the source WAL and head with a different valid history of equal length. Refuse the receipt and publication, then retry from the replacement.",
        "Prepare a live upload to an empty S3 bucket. Refuse to finish against a different bucket or endpoint without creating a selector there. Finish the same preparation at the original destination and restore it after deleting the source.",
        "With 11 selected, pin 12 from the open engine. Withhold a real S3 PUT reply while the same owner commits and syncs 13, checkpoints 14 and collects the old log. Restore 11 during the stall. Deliver the reply and restore exactly 12, or drop it and retain 11. In both cases publish 14 from the reopened engine and restore after source loss.",
        "Restore position 12 with an intact selected prefix even when the unselected header or footer checksum at 13 is damaged. Reject legacy records anywhere in the supplied WAL. Sync the parent of a new data root before starting restore.",
        "Require valid frame boundaries past the selected cut so an invalid length cannot hide a legacy record. Reject impossible lengths before staging and leave the supplied archive unchanged.",
        "In the resident single_s3 server, hold a WAL PUT while committing through SQL. Keep the selected cut unchanged. Kill and reopen offline, retry, commit through a second held PUT, then lose the source with a newer unarchived row. Require the exact selected token and original database identity for explicit restore. Refuse missing dependencies and incompatible profiles. Read only committed archived rows and retain a new write across restart.",
        "On explicit single_s3 restore, recheck the requested token after fetching and replaying all dependencies and before staging. Advance the selector while returning the selected WAL or remove it while returning the last checkpoint run. Refuse both restores, leave the destination empty and allow retry with the current token.",
        "With two, three and four free descriptors in single_s3, hold a retried selector GET and then a dependency GET during replay. At both stops commit locally and cancel a suspended SQL update without waiting for S3. Keep the selector unpublished until verification, then require publication of the latest committed WAL and recover the acknowledged rows after restart.",
        "Fail the initial selector GET while the SQL owner has no free descriptors. Restore capacity after the owner observes failure. Require a fresh publication without restart, even if removing the previous pinned copy initially failed.",
        "For a private single-writer directory report the committed database position through the observed durable head, local WAL size, unconfirmed tail bytes and selected run bytes without recovering the source. In single_s3 report selector metadata separately. Require independent replay of the selected dependencies and a matching local history before reporting external coverage and position lag. Refuse inconsistent samples and distinguish unavailable coverage from zero lag.",
        "Inspect local and single_s3 during SQL updates and an interrupted WAL PUT. Retain the old external position while the writer advances and verify catch-up after restart. Distinguish a checkpoint and two frames at position 12 from an unconfirmed local tail. Require unavailable coverage for an offline endpoint, a missing or changed selector, a foreign or divergent history, a false replay position and absent or corrupted dependencies. Preserve the source and all objects.",
        "Check the exact block and inode threshold before rotation, without publication evidence, with an installed receipt and with a live archive copy. Preserve room for the cutover record and any pending replay before starting the switch.",
        "During repeated single_s3 failures, admit an offline commit with room for recovery, a new pin and verification replay. Reduce available blocks or inodes or fail the sample. Require SQLSTATE 53100 before WAL or head mutation, including implicit commit, Sync and independent OID allocation. Refuse unsafe checkpoints and clock frames. Keep reads, rollback, the prior selector and offline restart available. Account for outstanding replay across rotation. Restore space and require commit and archive catch-up without a further restart.",
        "In single_s3 reserve mandatory deadline frames when admitting deadlines and preserve that space through edits, optional clock records, checkpoints and pins. Budget for the future WAL, both archive copies and replacement head above the recovery margin. Spend only this allowance at a crossing, even if a later sample rejects ordinary work. Never admit a new unreserved history frame under pressure. A real persistence failure fences the writer until recovery.",
        "Track external coverage and WAL bytes independently. On archive unavailability or capacity exhaustion protect recovery and active views, stop unsafe new work and expose the limiting resource. Releasing the last root permits removal only after dependency revalidation.",
        "Replay local and selected status samples without staging files. Report a refused archive pin even without foreground writes. Keep foreground and pin capacity failures independent and show the foreground reason first.",
        "At checkpoint position 12 hold the selector recheck after local and external replay. Require zero replay writes by the status process, kill it and verify unchanged stores and a successful repeat sample.",
        "Restart with committed position 4 and selected position 3. Issue only reads and refuse archive pins for lack of blocks, lack of inodes and a failed sample. Require exit 1, verified external 3, lag 1, degraded publication and the matching limit. Clear the pin limit on successful pin admission even while S3 fails. A smaller admitted pin must not clear a foreground refusal.",
        "With a readable single_s3 selection, reject new PUTs. Require status to retain the verified cut and lag, report degraded publication and exit 1 until retry succeeds. Distinguish refused blocks, inodes and invalid capacity samples during an outage. Keep writer exclusion intact and discard live diagnostics on writer exit. A delayed transfer or a stopped writer with lag alone is not a failure."
    ]
    satisfies = [ref.requirement("recover_committed_prefix"), ref.requirement("shared_storage")]
    preserves = [ref.invariant("restorable_root"), ref.invariant("reachable_history"), ref.invariant("layout_independence")]
}

impl.Bind(ref.flow("archive_interruption_cases")) {
    verified_by = [
        impl.file("formal/durable_space.c", purpose = "Supply bounded writer filesystem samples to the release server during an outage."),
        impl.file("pkg/commit/cutover_space_tests.blood", purpose = "Require one additional file at rotation for an existing receipt or a held archive copy, independently of replay reservations."),
        impl.file("pkg/host/space_tests.blood", purpose = "Check capacity before checkpoint, clock frames and appends across rotation with a pinned replay."),
        impl.file("formal/restore_status.py", purpose = "Compare live SQL and checkpoint cuts with verified S3 replay, missing objects, selector loss and interrupted uploads. Kill status at the selector recheck and verify no replay writes or store changes."),
        impl.file("formal/SingleServer.tla", purpose = "Bound one SQL commit during a pinned transfer, crash or finish, retry and restore from the selected prefix."),
        impl.file("formal/single_server.py", purpose = "Hold a WAL PUT during SQL commits, recover offline, retry and restore only the explicit selected cut after source loss. Check read-only pin pressure and independent foreground admission failures."),
        impl.file("formal/LiveArchive.tla", purpose = "Interleave one pinned upload, one commit and one rotation. Check selector safety and retry after GC with and without a PUT reply."),
        impl.file("formal/publication_guard.py", purpose = "Preserve a recoverable selection across loss of a prepared dependency and changes to a quiescent writer during publication."),
        impl.file("formal/s3_restore.py", purpose = "Check the selected dependency GETs and isolated installation against a disposable loopback S3 endpoint, including missing, short and offline reads."),
        impl.file("formal/ArchiveLineage.tla", purpose = "Check both outcomes of an interrupted selector switch followed by checkpoint and GC, including a competing restore of the previous point."),
        impl.file("formal/ArchiveRestore.tla", purpose = "Generate isolated recovery schedules on either side of external publication and reject admission before complete replay and sync."),
        impl.file("formal/archive_restore.py", purpose = "After removing the source, stage archived Blood files, interrupt recovery and distinguish a stale pin from a valid but unpublished WAL tail."),
        impl.file("formal/ArchiveClose.tla", purpose = "Bound two closes, one replacement and a writer restart. Check that delayed cleanup cannot remove the new copy."),
        impl.file("formal/ArchiveClose.cfg", purpose = "Require the replacement to survive every serialized schedule."),
        impl.file("pkg/commit/archive_lifecycle_tests.blood", purpose = "Interleave real filesystem cleanup and repinning, including a later writer at the same path."),
        impl.file("pkg/replication/archive_member_tests.blood", purpose = "Recover a member with its own pinned metadata, retaining a foreign copy on refusal."),
        impl.file("pkg/commit/archive_close_tests.blood", purpose = "Retry cleanup on a reused host directory and interrupt the next copy under SimDisk."),
        impl.file("pkg/commit/archive_cut_tests.blood", purpose = "Check receipt bytes after closed, superseded and retried completions on one open writer, including rotation during transfer."),
        impl.file("pkg/commit/staged_receipt_tests.blood", purpose = "Check active temporary receipts against divergent journals, invalid seals and invalid cuts, preserving genuine prefixes without promotion."),
        impl.file("pkg/commit/receipt_replay_tests.blood", purpose = "Exercise receipt replacement during replay, collection after a switch and reuse of a closed writer's path."),
        impl.file("pkg/host/lineage_tests.blood", purpose = "Reject a valid receipt from a divergent WAL at pin authorization, before append and before collecting an unpublished generation."),
        impl.file("pkg/host/selector_tests.blood", purpose = "Exercise local selector reads across an interrupted rename, lock contention, directory sync failure and retry."),
        impl.file("pkg/host/archive_tests.blood", purpose = "Publish a bounded Blood journal into independent local objects. Reject stale, divergent and incomplete replacements, retry after response loss and restore the selected prefix cold after disk loss."),
        impl.file("formal/branch_process.py", purpose = "Provide eager-copy views and check exclusive open during each process interruption."),
        impl.file("branchcheck.blood", purpose = "Drive real checkpoint, replay, release and further writes through the branch database."),
        impl.file("tools/verify", purpose = "Run the archive fixture in the native branch suite.")
    ]
}
