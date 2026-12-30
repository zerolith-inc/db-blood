import ael
import ael.ref
import ael.impl

ael.Requirement("shared_storage") {
    title = "Copy-on-write branch storage"
    statement = "Creating a branch shares the captured files and committed WAL tail while subsequent writes append branch-private versions."
    description = "Fork work depends on metadata and lineage, never on copying every inherited row or flushing the parent. A small child edit must not rewrite shared parent runs."
}

ael.Component("storage") {
    title = "Versioned physical storage"
    statement = "Encode committed batches, merge sorted runs with memory deltas and publish immutable replacement files for branch-local changes."
    implements = [ref.interface("store_format")]
    satisfies = [ref.requirement("shared_storage"), ref.requirement("ordered_storage_keys")]
    preserves = [ref.invariant("layout_independence"), ref.invariant("key_boundaries")]
}

ael.Interface("store_format") {
    title = "Durable storage format"
    statement = "Version WAL frames, immutable runs and manifests independently of the compiler's memory representation."
    mechanism = "format"
    compatibility = "Record format version, object kind, length, identity and checksum. Reject unsupported versions and malformed lengths before using their contents. Preserve source files on rejection."
    description = "The manifest identifies the database, protection scopes, authority parents, protection flags, generation, covered commit version, branch lineage and pins, catalog roots, run identities and required log intervals. Use stable IDs across renames."
}

ael.Invariant("layout_independence") {
    title = "Physical and logical equivalence"
    statement = "Reads at a retained cut match the logical view across memory, WAL replay, shared runs, compaction and cache eviction."
    scope = [ref.component("storage")]
}

ael.State(ref.component("storage"), "versions") {
    title = "Sorted version runs"
    statement = "Within a database order entries by branch, stable relation or index identity, logical key and descending commit version."
    form = "store"
    persistence = "disk"
    concurrency = "mvcc"
    description = "Separate catalog, row and index key spaces. Represent a row by primary key or stable hidden row ID. Secondary entries include the row locator. Tag values and tombstones distinctly. Record the encoding schema version."
}

ael.State(ref.component("storage"), "blocks") {
    title = "Disposable read cache"
    statement = "Cache verified immutable blocks by database identity, immutable object identity and range, independently of mutable branch names."
    form = "cache"
    derived_from = ref.component("storage").state("versions")
    invalidation = "Discard corrupt data and entries for obsolete generations. Eviction cannot discard the only durable copy. Never reuse authorization or a mutable head from a block cache."
}

ael.Operation(ref.component("storage"), "append") {
    title = "Frame a durable batch"
    statement = "Frame WAL entries with database identity, authority epoch, ordered position, transaction identity, target branch, payload and explicit transaction boundaries."
    post = [
        "Recover the complete batch of row, schema, index and management effects exactly once, even if a crash interrupts replay. Track durable and committed positions separately.",
        "Check lengths, ordering, integrity and continuity against the authoritative committed boundary. Only discard a damaged suffix proven outside that boundary.",
        "Group sync may cover several batches. A short write, disk full or failed synchronization cannot count as durable. Report uncertainty if the outcome cannot be determined."
    ]
    errors = { damaged = "Stop recovery on missing or corrupt committed bytes. Obtain a verified replacement before publishing the affected state." }
    preserves = [ref.invariant("local_replay_prefix")]
}

ael.Operation(ref.component("storage"), "lookup") {
    title = "Resolve a visible range"
    statement = "Merge private writes, committed memory tables, pinned WAL tails and immutable runs within each lineage cut."
    post = [
        "Point and range scans select one visible entry per logical key. A visible deletion suppresses older entries at all lower layers. Scan bounds, collation and NULL order agree with the SQL plan.",
        "Validate index candidates against the same row view. A missing required block fails the read. Never turn corruption or a failed fetch into absence.",
        "Read immutable ranges from local storage or by object range request. Verify block integrity before caching. Optional filters may skip only provably absent keys."
    ]
    reads = [ref.component("storage").state("versions")]
    preserves = [ref.invariant("layout_independence")]
}

ael.Operation(ref.component("storage"), "rewrite") {
    title = "Flush and compact private runs"
    statement = "Freeze a committed memory delta and write immutable sorted blocks with key bounds, block offsets, lengths, codec identifiers and integrity checks."
    post = [
        "Write a fresh object identity for every replacement. Index blocks by key range for partial reads. Complete and verify all files before publishing a new manifest.",
        "Compact only the selected branch's private runs. Keep the old generation readable while any reader, fork, retained cut or restore point references it.",
        "Revalidate the expected generation before publication. An interrupted or stale rewrite leaves unpublished outputs eligible for later collection and the previous root intact."
    ]
    writes = [ref.component("storage").state("versions")]
    preserves = [ref.invariant("layout_independence")]
}

impl.Bind(ref.component("storage")) {
    owns = [impl.glob("pkg/storage/**"), impl.glob("pkg/keys/**"), impl.glob("pkg/memkey/**"), impl.glob("pkg/wal/**"), impl.glob("pkg/types/kv.blood"), impl.glob("pkg/types/durable.blood")]
}

impl.Bind(ref.invariant("layout_independence")) {
    verified_by = [
        impl.file("formal/IndexLookup.lean", purpose = "Prove the translated binary search selects the last eligible revision of a sorted history."),
        impl.file("tools/index-lookup", purpose = "Detect drift of translated definitions and run the lookup checks."),
        impl.file("pkg/storage/lookup_tests.blood", purpose = "Compare point and range reads with a linear scan at revision boundaries."),
        impl.file("formal/retained_index.py", purpose = "Preserve results at every protected cut across compaction and GC."),
        impl.file("pkg/storage/index_tests.blood", purpose = "Compare the ordered memory index to independent snapshots across binary ranges, duplicates, empty values and deletions.")
    ]
    unverified = [impl.Gap { reason = "Compare real point, range and index reads with eager snapshots. Measure copied bytes at fork and inject short writes, corrupt blocks, cold cache and GC races." }]
}
