import ael
import ael.ref
import ael.impl

ael.Component("branches") {
    title = "Branch lifecycle"
    statement = "The branch catalog maps names to immutable identities, pinned ancestor versions and independent writable heads."
    uses = [ref.component("commit")]
    satisfies = [ref.requirement("fork_visibility")]
    preserves = [ref.invariant("branch_cut"), ref.invariant("reachable_history")]
}

ael.Invariant("branch_cut") {
    title = "Atomic fork boundary"
    statement = "A fork captures one committed parent version across rows, schema and indexes, including durable changes awaiting upload."
    scope = [ref.component("branches")]
    description = "Resolve inherited versions at each ancestor cut. Writes on any branch stay private to that branch and its subsequent descendants."
}

ael.Invariant("reachable_history") {
    title = "Retain live history"
    statement = "Every retained snapshot produces identical reads before and after compaction, reclamation or removal of an ancestor."
    scope = [ref.component("branches")]
    description = "Live heads, descendant cuts, active readers, retained time-travel snapshots and recovery checkpoints are roots. Traverse dependencies transitively, including WAL tails and deletion markers."
}

ael.State(ref.component("branches"), "catalog") {
    title = "Branch history roots"
    statement = "Each root identifies a database, branch, committed version and all dependencies required to reconstruct the snapshot."
    form = "store"
    persistence = "disk"
    concurrency = "mvcc"
}

ael.Operation(ref.component("branches"), "fork") {
    title = "Create writable branch"
    statement = "Fork publishes a fresh identity and pins its source snapshot together in the database commit order."
    pre = ["Authorize the source and target in the same tenant and database. Resolve a live source identity and a retained committed cut."]
    post = [
        "Default to the source head at the fork's position in commit order. Never include tentative changes.",
        "A child can fork again. A descendant inherits the complete lineage bounded at every fork.",
        "Do not copy the full database or wait for an object-store flush."
    ]
    errors = {
        unavailable_version = "Reject an expired or unreachable cut without creating a branch."
        name_conflict = "Reject a duplicate live name without replacing its identity."
    }
    reads = [ref.component("branches").state("catalog")]
    writes = [ref.component("branches").state("catalog")]
    calls = [ref.component("commit").operation("publish")]
    preserves = [ref.invariant("branch_cut"), ref.invariant("reachable_history")]
}

ael.Operation(ref.component("branches"), "drop") {
    title = "Retire branch identity"
    statement = "Drop removes the branch name and rejects further commits against the retired identity."
    post = ["Name reuse allocates a fresh identity. Keep data reachable through descendants and already pinned readers."]
    writes = [ref.component("branches").state("catalog")]
    calls = [ref.component("commit").operation("publish")]
    preserves = [ref.invariant("reachable_history")]
}

ael.Operation(ref.component("branches"), "checkpoint") {
    title = "Publish recovery checkpoint"
    statement = "The leader publishes the immutable manifest and its coverage boundary after every referenced object is durable."
    post = [
        "The ordered log selects the recovery root. A stray upload never advances the recovery boundary.",
        "Protect a restorable root before truncating its log prefix. Retain all uncovered records required by other roots."
    ]
    errors = { interrupted = "Recover from the previous published root and its committed suffix when publication never committed." }
    writes = [ref.component("branches").state("catalog")]
    calls = [ref.component("commit").operation("publish")]
    preserves = [ref.invariant("reachable_history")]
}

ael.Operation(ref.component("branches"), "reclaim") {
    title = "Collect unreachable data"
    statement = "Reclamation revalidates reachability against concurrent pins before discarding obsolete files, versions and deletion markers."
    reads = [ref.component("branches").state("catalog")]
    pre = ["Pin compaction inputs until replacement publication. Retain a deletion whenever an older value could otherwise reappear."]
    errors = { stale_roots = "Retry the reachability check if concurrent changes invalidate the planned deletion." }
    preserves = [ref.invariant("reachable_history")]
}

ael.Decision("immutable_runs") {
    title = "Share immutable sorted runs"
    statement = "Branches share immutable sorted files and initially compact only their private deltas."
    rationale = "This bounds the data a small child edit must rewrite and leaves the logical contract independent of page layout."
    governs = [ref.component("branches")]
    motivated_by = [ref.invariant("reachable_history")]
}

impl.Bind(ref.invariant("branch_cut")) {
    verified_by = [
        impl.file("formal/Visibility.tla", purpose = "Check the value at the fork step and isolation after a parent update."),
        impl.file("formal/Visibility.cfg", purpose = "Select ForkCapturesParent and ParentIsolation."),
        impl.file("fuzz/fuzz_targets/visibility.rs", purpose = "Compare nested snapshot values against independent eager copies.")
    ]
    unverified = [impl.Gap { reason = "The visibility example covers one key. A catalog, schema, indexes and concurrent fork publication still need integration tests." }]
}

impl.Bind(ref.invariant("reachable_history")) {
    verified_by = [
        impl.file("formal/Retention.tla", purpose = "Model a grandchild relying on a deletion during WAL trimming, checkpoint publication and recovery."),
        impl.file("formal/Retention.cfg", purpose = "Check NoResurrection across all reachable retention states.")
    ]
    unverified = [impl.Gap { reason = "Until compaction and GC exist, tests cannot rule out reclaiming a file or WAL tail needed by a grandchild." }]
}
