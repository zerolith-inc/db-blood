import ael
import ael.ref

ael.Requirement("indexed_read_work") {
    title = "Seek and stop in index order"
    statement = "On a live fixed-width table of N unique keys, a primary point hit or miss takes O(log(N+2)) work. A matching ordered index scan uses O(log(N+2) + K) index work to return the first K rows, plus at most K row lookups. Count the cost of those lookups separately."
    description = "Hold schema, branch depth, run count and versions per key fixed. Use matching index order, no residual filter, locks, OFFSET or obsolete entries. Count key comparisons, inspected entries, row lookups and decoded bytes, including planning and fallback. A full scan for a single point or a full sort before a fixed small ordered page as N grows violates the bound. For broader workloads report skipped versions, filtered rows and each additional seek."
}

ael.Requirement("selective_page_work") {
    title = "Bound the cost of a small matching set even at the end of the table"
    statement = "With one nonunique equality index on g, a primary key k and M matching rows, SELECT k FROM f WHERE g = 1 ORDER BY k LIMIT K must avoid linear growth in N at fixed positive M and K, regardless of match position. Allow O((M+1) log(N+2)) total key and row work on the clean indexed fixture."
    description = "Use the same fixed dimensions as indexed_read_work and count abandoned probes too. Put 32 then 33 matches at the end of 16000 rows without changing the first five results. Repeat with LIMIT 9 and with matches near the start. Vary N independently. A fallback that inspects the whole unrelated prefix fails even with correct output. Treat these numbers as witnesses, never as dispatch rules."
}

ael.Requirement("portal_work") {
    title = "Charge a portal for first delivery and the complete drain"
    statement = "For a streamable primary-key ordered read with one visible fixed-width row per key, no filters or blocking operators, Bind through the first Execute(K) for K positive costs O(log(N+2) + K). Total work through B Execute requests draining N rows is O(log(N+2) + N + B)."
    description = "Hold storage dimensions fixed as for indexed_read_work. Include schema decoding, inspected entries and copied row bytes. Charge an empty terminal fetch and close to the complete drain. Bound peak buffered result rows by O(K) for fixed batches of K. An eager full buffer fails first delivery. Recopying the unread suffix at each fetch fails the drain. Check snapshot, authority and exact-boundary suspension independently."
}

ael.Requirement("top_k_work") {
    title = "Bound a blocking ordered page"
    statement = "Given N already produced fixed-width rows with a deterministic total order, no matching index, no WITH TIES, no OFFSET and no locks, select the first K with O(N log(K+1)) comparisons and O(K) extra live row equivalents for 1 <= K <= N."
    description = "Measure from the first input row through ordered output. Include materialization for sorting even if moved into a producer. Count upstream join or aggregation work separately. Hold K fixed as N grows. Retaining all N candidates fails even when only K rows are sent."
}

ael.Requirement("projection_work") {
    title = "Avoid decoding unused payloads"
    statement = "For a visibility-only COUNT(*) over N live rows with no policy or expression reading the payload, widening an unused text column must add zero payload bytes decoded into SQL values or copied into projected tuples."
    description = "Vary the unused width independently and compare an expression that must read its contents. Record physical reads, integrity checks, decompression and record traversal separately. Preserve visibility and corruption checks. This target does not promise constant I/O for wider records."
}

ael.Requirement("notification_work") {
    title = "Bound duplicate checks while staging notifications"
    statement = "In one transaction with fixed-width channels and payloads within the queue budget, duplicate detection over Q sends costs expected O(Q) key probes and O(U) live identities for U distinct pairs."
    description = "Count comparisons and index construction across all sends. Exercise distinct pairs and interleaved repetitions, retaining first occurrence order. A scan of every preceding pair per distinct send fails. Report delivery fan-out and queue accounting separately. Check rollback and repeated sends after a savepoint independently."
}

ael.Requirement("unchanged_value_work") {
    title = "Bound WAL growth for an unchanged large payload"
    statement = "For steady-state single-row integer increments beside an unchanged large text value eligible for sharing, added WAL bytes per commit must be O(1) in payload width. Hold the table name, key, row layout, integer width, transaction size and durability fixed."
    description = "Start after the initial durable payload write. Compare unchanged values at 4 KiB and 64 KiB with full replacements. Count all log records and references. Logging the full unchanged value on every increment violates the bound. Check replay and retained readers. Report checkpoint writes, reads and logical budget charges separately."
}

ael.Requirement("branch_diff_work") {
    title = "Compare changed ranges without scanning shared history"
    statement = "For a warmed two-sided comparison of fixed cuts over N shared keys, let D count changed key-version entries since divergence on both sides, including reversions and tombstones. With fixed lineage, run count, key and value widths, use O((D+1) log(N+D+2)) key work and O(D+1) additional row equivalents."
    description = "Include discovery and base lookups. Vary N with D fixed, then D with N fixed. Count cold catalog setup separately. Across P pages also allow O(P log(N+D+2)) seek work, never a full delta rescan per page. An empty net diff can have nonzero D."
}

ael.Flow("performance_evidence") {
    title = "Review performance targets independently of correctness"
    statement = "Record scope and evidence for each applicable target before optimizing. Completing this review never certifies an unmeasured bound. Existing product acceptance and regression floors remain independent."
    mode = "pipeline"
    steps = [
        "Freeze revision, operation, expected observations, inputs, varying and fixed dimensions, seed, hardware, concurrency, caching and durability. For shared_storage vary inherited rows at fixed metadata and lineage. Require zero inherited row copies and zero parent flushes forced by an ordinary fork. For fixed access and metadata, counting a full parent scan also fails. Exclude masked copies and measure their transformation separately.",
        "First check rows, order where required, diagnostics, visibility and durability against the applicable independent oracle. Reject an incorrect execution regardless of timing. Compare supported equivalent query forms across simple and prepared paths under the same bindings and snapshot.",
        "For each target record cumulative counters, peak live memory and the input sizes. Include setup charged to the request, retries and cleanup. Contrast a valid case with the stated failure mode. For a fork contrast a full copy, and for a diff contrast traversal of the shared base. Reject a verifier that accepts both. Preserve the reproducer and check a held-out input.",
        "Separate the analytical bound from observed cases. Require a cost argument over all applicable paths for an asymptotic claim. Record a measured case as passing only within its frozen limits. Mark violations failed and missing counters, inconclusive controls or untested paths pending. State why any excluded operation falls outside the preconditions.",
        "Report latency distributions, throughput, bytes and variability separately under fixed load against the parent and PostgreSQL where comparable. Apply only predeclared budgets and existing floors. Include concurrent writer progress and tail latency for mixed workloads. An elapsed-time ratio cannot establish a work bound."
    ]
    satisfies = [
        ref.requirement("indexed_read_work"), ref.requirement("selective_page_work"),
        ref.requirement("portal_work"), ref.requirement("top_k_work"),
        ref.requirement("projection_work"), ref.requirement("notification_work"),
        ref.requirement("unchanged_value_work"), ref.requirement("shared_storage"),
        ref.requirement("branch_diff_work")
    ]
    preserves = [ref.invariant("evidence_integrity")]
}
