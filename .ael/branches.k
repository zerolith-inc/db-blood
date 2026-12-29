import ael
import ael.ref
import ael.impl

ael.Requirement("branch_history") {
    title = "Time travel and comparison"
    statement = "Read or fork authorized retained committed cuts, pin snapshots for later restoration and compare authorized branch changes from their common ancestor within one protection scope."
}

ael.Component("branches") {
    title = "Branch lifecycle"
    statement = "The branch catalog maps hierarchical names to immutable database-local identities, pinned ancestor versions and independent writable heads. Store the authority tree independently of fork history."
    uses = [ref.component("commit")]
    satisfies = [ref.requirement("fork_visibility"), ref.requirement("branch_history")]
    preserves = [ref.invariant("branch_cut"), ref.invariant("reachable_history"), ref.invariant("historical_views")]
}

ael.Invariant("historical_views") {
    title = "Consistent historical views"
    statement = "Historical reads and restored branches reproduce the selected committed view. Applying each side's net diff to the common base reproduces that side's logical rows and schema."
    scope = [ref.component("branches")]
}

ael.Invariant("branch_cut") {
    title = "Atomic fork boundary"
    statement = "A fork captures one committed parent version across rows, schema and indexes, including durable changes awaiting upload."
    scope = [ref.component("branches")]
    description = "Resolve inherited versions at each immutable ancestor cut. Writes stay private to that branch and its subsequent descendants. Storage ancestry conveys no authority over another view, including a shared template."
}

ael.Invariant("reachable_history") {
    title = "Retain live history"
    statement = "Every retained snapshot produces identical reads before and after compaction, reclamation or removal of an ancestor."
    scope = [ref.component("branches")]
    description = "Live heads, descendant cuts, active readers, retained time-travel windows, named snapshots, common bases for live diffs and recovery checkpoints are roots. Traverse dependencies transitively, including WAL tails and deletion markers."
}

ael.State(ref.component("branches"), "catalog") {
    title = "Branch history roots"
    statement = "Each root identifies a DatabaseId, BranchId, committed version, protection scope and all dependencies required to reconstruct the snapshot. A named pin has its own SnapshotId."
    form = "store"
    persistence = "disk"
    concurrency = "mvcc"
}

ael.Operation(ref.component("branches"), "snapshot") {
    title = "Read a historical cut"
    statement = "Resolve a retained version or the last commit at or before a requested time in the branch timeline. Pin the complete read-only view for the reader."
    reads = [ref.component("branches").state("catalog")]
    post = ["Return the resolved version. Use this cut for rows, schema and indexes even as the live head advances."]
    errors = { unavailable_version = "Reject a cut outside the retained timeline. Never substitute the oldest retained version or the current head." }
    preserves = [ref.invariant("reachable_history")]
}

ael.Operation(ref.component("branches"), "pin") {
    title = "Manage named snapshots"
    statement = "Create or release a durable named pin on a resolved cut in commit order. Restore by forking the pin into a fresh writable branch."
    writes = [ref.component("branches").state("catalog")]
    calls = [ref.component("commit").operation("publish")]
    post = [
        "Allocate a fresh immutable SnapshotId in the source database. Keep the source protection scope and a separate grant. Require a free snapshot name within that scope. Source drop or name reuse never redirects or invalidates the pin.",
        "Release rejects new statements against that ID. Already running statements, other roots and restored branches keep their pins."
    ]
    preserves = [ref.invariant("protected_scope"), ref.invariant("reachable_history")]
}

ael.Operation(ref.component("branches"), "restore") {
    title = "Restore a named snapshot"
    statement = "Atomically branch from a durable snapshot into a new identity without moving any existing head or requiring the original source to remain live."
    pre = ["Authorize the live named pin and destination namespace in the same database and protection scope. Reject a different scope even with rights to both."]
    post = ["Publish the new name and pin its lineage together in commit order without copying the underlying database. Preserve scope and masked origin, never grants or credentials."]
    errors = { conflict = "Reject a missing pin or occupied name without changing the catalog." }
    writes = [ref.component("branches").state("catalog")]
    calls = [ref.component("commit").operation("publish")]
    preserves = [ref.invariant("protected_scope"), ref.invariant("branch_cut"), ref.invariant("reachable_history"), ref.invariant("historical_views")]
}

ael.Operation(ref.component("branches"), "diff") {
    title = "Compare branch histories"
    statement = "Pin both endpoints and their latest shared lineage cut. Return each side's net schema and row changes relative to that base."
    pre = ["Authorize both endpoints and the base in one database and protection scope. A physical common template does not permit a cross-customer comparison."]
    post = ["Identify all three versions. Omit reverted changes. Report both sides of divergent edits without applying either side."]
    calls = [ref.component("branches").operation("snapshot")]
    errors = { no_base = "Reject unrelated histories or an unavailable base without producing a partial comparison." }
    preserves = [ref.invariant("protected_scope"), ref.invariant("reachable_history")]
}

ael.Operation(ref.component("branches"), "fork") {
    title = "Create writable branch"
    statement = "Fork publishes a fresh identity and pins its source snapshot together in the database commit order."
    pre = [
        "Authorize the live source ID, retained committed cut and destination namespace in one database. Ordinary forks must stay within the source protection scope.",
        "Only explicit creation from an approved customer-free template cut may start a new customer scope. Never fork customer data into another scope even with rights on both sides."
    ]
    post = [
        "Default to the source head at the fork's position in commit order. Never include tentative changes.",
        "A child can fork again. A descendant inherits the complete lineage bounded at every fork.",
        "Persist source ID and cut independently of the authority parent. Publish a new BranchId with its scope and no inherited grants. For a template fork the new scope's visible history starts at creation.",
        "Do not copy the full database or wait for an object-store flush."
    ]
    errors = {
        unavailable_version = "Reject an expired or unreachable cut without creating a branch."
        name_conflict = "Reject a duplicate live sibling name without replacing its identity or exposing hidden names."
    }
    reads = [ref.component("branches").state("catalog")]
    writes = [ref.component("branches").state("catalog")]
    calls = [ref.component("commit").operation("publish")]
    preserves = [ref.invariant("protected_scope"), ref.invariant("branch_cut"), ref.invariant("reachable_history")]
}

ael.Operation(ref.component("branches"), "drop") {
    title = "Retire branch identity"
    statement = "Drop removes the branch name and rejects further commits against the retired identity."
    pre = ["At retirement require a live unprotected identity. Reject main and all other protected branches without changing names, heads, deadlines or pins."]
    post = ["Name reuse allocates a fresh identity. Keep data reachable through descendants, snapshots and already pinned readers. Retain their scope and authority parent identities even after parent retirement. Never attach them to a replacement by name."]
    writes = [ref.component("branches").state("catalog")]
    calls = [ref.component("commit").operation("publish")]
    preserves = [ref.invariant("protected_scope"), ref.invariant("reachable_history")]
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

impl.Bind(ref.component("branches")) {
    owns = [impl.glob("pkg/branches/**")]
}

impl.Bind(ref.invariant("historical_views")) {
    verified_by = [
        impl.file("pkg/executor/select_attributes_tests.blood", purpose = "Resolve system attributes and a quoted column at the retained cut after live ALTER TABLE. Check the original rows against the relation OID."),
        impl.file("pkg/executor/history_error_tests.blood", purpose = "Resolve DML and locking SELECT against the acquired schema after live DDL. Reject before any scan or publication even while the live relation is locked."),
        impl.file("pkg/executor/history_tests.blood", purpose = "Read the original SQL schema, rows and index after live DDL, rollback, collection and restart. Deny writes and row locks and release the reader only at disconnect."),
        impl.file("formal/local_workspace.py", purpose = "Replay the pinned demo and divergent SQL vectors over psql and the release CLI. Compare both sides and all three cuts after parent retirement and two process kills."),
        impl.file("formal/HistoryClock.tla", purpose = "Order explicit history selection, clock correction, restart and a new branch deadline installed after admission."),
        impl.file("formal/HistoryClock.cfg", purpose = "Check inclusive retention, durable expiry and stale dispatch against the new deadline."),
        impl.file("pkg/branches/comparison_clock_tests.blood", purpose = "After rejection on a missing comparison endpoint, keep expiry of an explicit cut across clock rollback and restart in both orders. Head and pin lookups alone leave the history bound unchanged."),
        impl.file("pkg/branches/managed_tests.blood", purpose = "After clock rollback, bound ordinary history by the durable time floor while rejecting future selectors."),
        impl.file("formal/RowDiff.lean", purpose = "Prove reversible edits per stable key and per full-row count under append-only NULL extension."),
        impl.file("pkg/catalog/row_diff_tests.blood", purpose = "Replay ordered changes on both sides of the same base, including changed keys, duplicates and NULLs across added columns."),
        impl.file("pkg/executor/diff_tests.blood", purpose = "Replay both ordered SQL change lists through live forks, including same-name index replacement and independent equal OIDs after collection, generated constraint names and name reuse across tables."),
        impl.file("pkg/executor/comparison_instance_tests.blood", purpose = "Reject reads and releases through another open database with matching reader IDs. Keep the original comparisons usable."),
        impl.file("pkg/branches/catalog_tests.blood", purpose = "Check database positions, stable identities and inclusive time bounds across collection."),
        impl.file("pkg/branches/views_tests.blood", purpose = "Check ordered scans, tombstones, shared cuts and two-sided changes."),
        impl.file("pkg/branches/comparison_tests.blood", purpose = "Pin the latest common base and both selected views across retirement and collection. Check independent readers and cleanup on failure."),
        impl.file("formal/postgres/logical_diff.py", purpose = "Reconstruct the schema and row images on both sides of a PostgreSQL fork, including replaced indexes, new tables, NULL multiplicities and duplicate key diagnostics."),
        impl.file("formal/vectors/logical_diff.tsv", purpose = "Fix both SQL histories and expected changes, including duplicate NULL and empty rows in a newly created table, primary names on CREATE and ALTER, equal leading values in different insertion orders, and cross-table index moves."),
        impl.file("formal/branch_oracle.py", purpose = "Reconstruct rows and definitions at both endpoints from deltas even after ancestor deletion.")
    ]
    unverified = [impl.Gap { reason = "Compare restored views and reconstructed diff endpoints with independently saved row and schema snapshots across source removal." }]
}

impl.Bind(ref.invariant("branch_cut")) {
    verified_by = [
        impl.file("pkg/branches/retained_graph_tests.blood", purpose = "Bind shared forks to shared data and recover the last source cut through each selector, including tombstones and tied times."),
        impl.file("pkg/branches/creation_tests.blood", purpose = "Reject redirected fork and template predecessors and mismatched retained source branches while permitting collection after retirement."),
        impl.file("pkg/branches/managed_tests.blood", purpose = "Check committed decisions and conflicts across a lost WAL response, checkpoint, TTL changes, pinned reads and name reuse."),
        impl.file("pkg/executor/retention_tests.blood", purpose = "Fork during private parent DDL and keep the child schema, rows and index separate through restore."),
        impl.file("formal/ForkOrder.tla", purpose = "Inherit the version immediately preceding the fork in commit order."),
        impl.file("formal/Visibility.tla", purpose = "Check the value at the fork step and isolation after a parent update."),
        impl.file("formal/Visibility.cfg", purpose = "Select ForkCapturesParent and ParentIsolation."),
        impl.file("verification/rust/fuzz/fuzz_targets/visibility.rs", purpose = "Compare nested snapshot values against independent eager copies.")
    ]
    unverified = [impl.Gap { reason = "The native KV checks cover a serialized branch catalog. SQL schema, indexes and concurrent fork publication still need integration tests." }]
}

impl.Bind(ref.invariant("reachable_history")) {
    verified_by = [
        impl.file("pkg/branches/retained_graph_tests.blood", purpose = "Reject a missing live head or a skipped historical cut witnessed by SQL attribution or a receipt. Allow pruning before the window predecessor."),
        impl.file("pkg/branches/managed_tests.blood", purpose = "Check committed decisions and conflicts across a lost WAL response, checkpoint, TTL changes, pinned reads and name reuse."),
        impl.file("pkg/branches/comparison_tests.blood", purpose = "Pin the latest common base and both selected views across retirement and collection. Check independent readers and cleanup on failure."),
        impl.file("formal/ExpiryFloor.tla", purpose = "Remember crossed deadlines across crashes and backwards clock adjustments without publishing an edit."),
        impl.file("formal/ExpiryFloor.cfg", purpose = "Require durable admission before reply, version preservation and untimed refusal."),
        impl.file("formal/BranchExpiry.tla", purpose = "Order TTL changes, retries, pending work and retirement with a pinned reader and descendant."),
        impl.file("formal/BranchExpiry.cfg", purpose = "Check deadline boundaries, single retirement and progress under fair cleanup."),
        impl.file("pkg/executor/retention_tests.blood", purpose = "Reopen a local nested SQL branch twice after deleting its ancestor, releasing the pin and checkpointing beyond retention."),
        impl.file("formal/retained_index.py", purpose = "Compare indexed historical reads through release and compaction."),
        impl.file("formal/archive_gc.py", purpose = "Recheck dependencies immediately before deletion."),
        impl.file("formal/Retention.tla", purpose = "Model a grandchild relying on a deletion during WAL trimming, checkpoint publication and recovery."),
        impl.file("pkg/branches/codec_tests.blood", purpose = "Validate retained links and strictly ordered immutable runs before publication."),
        impl.file("pkg/branches/snapshot_scope_tests.blood", purpose = "Require the retained pin and restore decisions to agree with the recorded snapshot cut, including after release."),
        impl.file("formal/Compaction.lean", purpose = "Prove lookup and two-sided net change preservation between protected cuts."),
        impl.file("pkg/branches/recovery_tests.blood", purpose = "Combine checkpoint failure, interrupted recovery and a lost write reply on the same simulated disk."),
        impl.file("pkg/branches/compact_tests.blood", purpose = "Check live roots, independent readers and physical pruning of obsolete edits."),
        impl.file("pkg/commit/generation_tests.blood", purpose = "Check immutable run reuse, selector validation and repeated recovery across 38 simulated disk interruptions."),
        impl.file("pkg/commit/checkpoint_history_tests.blood", purpose = "Bind an immutable generation to its predecessor, committed WAL and ordered blocks even for equivalent layouts."),
        impl.file("pkg/commit/checkpoint_selection_tests.blood", purpose = "Replace selectors, heads, runs and WAL contents on disk before staging, at publication and before collection. Require refusal without deleting the previous WAL, including after replay."),
        impl.file("pkg/commit/checkpoint_receipt_tests.blood", purpose = "Reject a substituted or missing receipt during checkpoint publication and a foreign manifest receipt before append."),
        impl.file("pkg/commit/checkpoint_wal_tests.blood", purpose = "Refuse checkpoint publication and collection when the open journal, durable head and validated WAL disagree."),
        impl.file("formal/Retention.cfg", purpose = "Check NoResurrection across all reachable retention states.")
    ]
    unverified = [impl.Gap { reason = "Local serialized KV retention is checked. Exercise concurrent statements, cursors, remote objects and replica recovery before release." }]
}

ael.Config(ref.component("branches"), "retention") {
    title = "History retention period"
    statement = "Configure a nonnegative database history window in seconds for point-in-time reads, branching and committed activity."
    set_at = "dynamic"
    default = "86400"
    description = "Use elapsed seconds on the authoritative UTC timeline. Include both now and now minus the window. For a version selector test its commit time, for a time selector test the requested instant. Keep the predecessor needed to reconstruct the inclusive lower bound even when its own version has expired. Physical retention never extends ordinary access. Zero disables ordinary history without disabling live heads or independent pins. Expose the effective oldest accessible cut. Shrinking cannot revoke an acquired pin. Expanding cannot re-create reclaimed history."
}

ael.Operation(ref.component("branches"), "resolve") {
    title = "Resolve a history selector"
    statement = "Resolve one branch ID with either a database-local version, a UTC instant, or no selector for its current head."
    post = [
        "Assign nondecreasing commit times in publication order across restart and failover. Break timestamp ties by highest committed version. Include the boundary itself.",
        "Return the latest visible branch state through the selected position. A branch starts at creation with the captured parent cut. Later parent changes are never included.",
        "Keep historical connections read-only across statements and transactions for the lifetime of their authorized target. Source drop retires branch-based views but leaves independent named pins usable. Reject attempts to advance to live or acquire write locks. Use current admission permissions."
    ]
    errors = { outside = "Reject future positions, pre-creation times and expired cuts. A named pin remains separately usable until released." }
    preserves = [ref.invariant("historical_views")]
}

ael.Operation(ref.component("branches"), "changes") {
    title = "Encode logical differences"
    statement = "Compare pinned schemas by stable object identity and rows by primary key, retaining old and new values for each side."
    post = [
        "Report created, altered, renamed and dropped tables, columns, indexes, policies and constraints with ordered definitions. Reused names with new identities are drop plus create.",
        "For a stable primary key report insert, update and delete. Key changes are delete plus insert. Without a comparable key report differences in full-row multiplicities, preserving NULLs and duplicates.",
        "Include all rows on the present side of a created or dropped table. Decode each side with its own schema. Keep output order stable by side, object and key or canonical row.",
        "Return base, left and right identities and cuts, and a cursor on truncation. Equal endpoints have empty changes. No implicit merge or conflict resolution."
    ]
    preserves = [ref.invariant("historical_views")]
}
