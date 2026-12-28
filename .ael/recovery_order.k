import ael
import ael.ref
import ael.impl

ael.Invariant("local_replay_prefix") {
    title = "Whole local batches across restarts"
    statement = "Every fresh local head reflects an ordered prefix of complete synchronized commits. Recovery includes every synchronized commit exactly once, including those never published or acknowledged before the crash."
    description = "The surviving WAL is a prefix of the WAL written before each crash. A valid surviving local commit record beyond the last confirmed sync must itself be synchronized before recovery exposes it. A partial batch never advances the commit boundary. A client timeout alone cannot establish the outcome."
    scope = [ref.component("commit")]
}

ael.Flow("local_recovery_cases") {
    title = "Recover local WAL at every commit boundary"
    statement = "With surviving media in local or single_s3, distinguish written bytes, complete local commit records, confirmed synchronization, live publication, reply transmission and client receipt. ACK here is transaction success, not statement completion inside an open transaction."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("commit").operation("recover")) { action = "Interrupt after sync before publication. Require both rows and both index entries exactly once after two restarts." },
        ael.Step(ref.component("storage").operation("append")) { action = "Stop after one row without a commit record. Ensure no visible transaction after recovery." },
        ael.Step(ref.component("storage").operation("journal_replay")) { action = "Restore a checkpoint at A, remove one required frame of B and then supply a valid later frame. Refuse readiness and leave the source intact. An intact B must replay exactly once across restarts." },
        "Commit a single branch write larger than 16 MiB on local disk. Require its exact version and contents after WAL replay and again after checkpoint rotation. For an uncommitted header with valid CRC, trim a torn frame at the Blood single-write limit on Linux and reject a larger declaration without modifying the WAL.",
        "Bind the local WAL, head replacement and directory sync to the directory locked at open. Redirect its parent path between WAL sync and head replacement. Only the original directory may change. Reject a hard-linked writable WAL before replay or append.",
        "Fail WAL sync with a complete batch still visible. Reopen, then lose all unsynchronized writes. Reopen again and require the same history including that batch.",
        "On one branch start with an empty table indexed on label. A inserts (1, a), (2, a) and B inserts (3, b), (4, b) in that commit order. Check ordered effects by transaction identity, row scan and index scan. Exercise independent syncs and a group sync. Interleave reads and allow the replies to different sessions in either order.",
        "Interrupt after either row, after each commit record, after sync, after publication, at a lost reply and after client success. Until publication readers may still see the previous prefix. Send success only after atomic publication of a synchronized batch.",
        "Before sync returns, exercise both loss and survival of each possible contiguous tail. At every restart compare the surviving frame count with the observed pre-crash length. It must never increase, including when the first crash precedes all writes. Validate the longest complete prefix of local commit records and synchronize it before exposure. Drop only a suffix proved tentative. For A followed by B allow neither, A, or A and B as permitted by the surviving records and the last successful sync, never B alone.",
        "Inject short writes, disk full and failed sync. Do not advance confirmed durability on failure. If commitment is still possible, stop publication of the affected batch and resolve its fate by recovery. A definite abort must stay absent. Never automatically retry SQL on an unknown outcome.",
        "Lose the reply to A and acknowledge B. Crash after replaying A but before replaying B, restart to completion and restart again. Withhold service until replay is complete. Require both batches exactly once, even after repeated restarts without new writes.",
        "Remove or corrupt a required record, introduce a gap or make the authoritative boundary unverifiable. Refuse readiness and preserve the source for repair. Do not infer a safe truncation point from the last readable frame alone."
    ]
    satisfies = [ref.requirement("recover_committed_prefix")]
    preserves = [ref.invariant("durable_before_ack"), ref.invariant("local_replay_prefix")]
}

impl.Bind(ref.flow("local_recovery_cases")) {
    verified_by = [
        impl.file("formal/RecoveryOrder.tla", purpose = "Explore two local batches, interrupted writes, surviving tails, separate or grouped synchronization, publication, lost replies and repeated replay of intact prefixes."),
        impl.file("formal/RecoveryOrder.cfg", purpose = "Check the synchronization floor and pre-crash write ceiling, ordered whole effects, reply ordering and recovery completion under fair recovery steps between failures."),
        impl.file("kvcheck.blood", purpose = "Use the local store from a separate process and stop inside append, sync, publication and replay."),
        impl.file("tools/kv-recovery", purpose = "Check real process kills, earlier reads, exclusive access, torn tails and refusal on missing or damaged required records."),
        impl.file("tools/verify", purpose = "Build the release KV probe and require its process checks in the Blood suite.")
    ]
}

impl.Bind(ref.invariant("local_replay_prefix")) {
    verified_by = [
        impl.file("formal/KVTrace.tla", purpose = "Enumerate process interruptions and complete replay sequences for two Blood batches."),
        impl.file("formal/kv_trace.py", purpose = "Check all generated traces, deletion and empty-value visibility across repeated restarts."),
        impl.file("pkg/commit/simulation_tests.blood", purpose = "Replay paired disk faults and require witnesses for recovered outcomes."),
        impl.file("formal/replay.py", purpose = "Require every replay step to be legal and preserve the acknowledged prefix."),
        impl.file("pkg/host/local_tests.blood", purpose = "Reopen the local host twice across WAL replay and checkpoint rotation. Refuse missing or foreign durable state without reinitializing it. Fail before initializing state if the directory containing the new data root cannot be synced."),
        impl.file("pkg/branches/large_batch_tests.blood", purpose = "Recover one large branch write on disk from the WAL and again from an immutable checkpoint run."),
        impl.file("pkg/commit/store_tests.blood", purpose = "Check uncertain outcomes and recovery after write, sync and head replacement faults in SimDisk."),
        impl.file("pkg/wal/frame_tests.blood", purpose = "Check byte truncation, damaged frames, invalid routing, bad lengths and predecessor mismatch.")
    ]
    unverified = [impl.Gap { reason = "Exercise group sync, checkpoint replay, row and index equivalence, physical media faults and concurrent SQL client observations. Replicated authority needs separate evidence." }]
}
