import ael
import ael.ref
import ael.impl

ael.Requirement("ordered_storage_keys") {
    title = "Typed keys for sorted runs"
    statement = "For a fixed index definition, preserve PostgreSQL B-tree comparison and key equivalence across encoding, seeks and merges."
    description = "Separate comparison fields from the locator and descending commit version. Retain the original value separately when a comparison key loses information."
}

ael.Invariant("key_boundaries") {
    title = "Complete components decide order before any suffix"
    statement = "For equal namespace and comparison schema, the first unequal component determines order for every pair of suffixes. Equal components delegate comparison to the next field. A decoded reversible component consumes exactly its own bytes."
    scope = [ref.component("storage")]
}

ael.Operation(ref.component("storage"), "order_key") {
    title = "Construct and compare an index entry"
    statement = "Bind the ordered types, operator classes, collations and versions, per-column direction, NULL placement and encoding version to the stable index identity at its catalog cut."
    post = [
        "Compare only within the same namespace and compatible definition. Never merge incompatible raw keys or use their bounds for pruning. Rebuild or compare from original values under the required definition. Reject malformed required entries as corruption.",
        "Compare columns left to right. ASC defaults to NULLS LAST and DESC to NULLS FIRST. An explicit placement is independent of direction. Two NULLs tie for order. Reverse traversal reverses every column including NULL placement.",
        "All entries sharing a complete leading tuple occupy one interval, including every locator and version. Use bounds before and after the whole group for inclusive and exclusive seeks. A proper prefix of a bytea value is a different value.",
        "Use only index key fields for uniqueness. Ignore INCLUDE columns, locator and version. For two otherwise eligible live rows all fields must tie, and any NULL exempts the pair unless NULLS NOT DISTINCT was declared. SQL predicate equality retains its own NULL semantics."
    ]
    satisfies = [ref.requirement("ordered_storage_keys")]
    preserves = [ref.invariant("key_boundaries"), ref.invariant("index_equivalence")]
}

ael.Flow("key_order_cases") {
    title = "Reference byte order and composite seeks"
    statement = "Compare unsigned lexicographic reference bytes against typed tuples, retaining suffixes after decoding each component."
    description = "The reference codec in formal/KeyOrder.lean covers int2 and bytea. Other types and production encodings need independent conformance evidence."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("storage").operation("order_key")) { action = "Encode a compound key with NULLs and descending fields. Compare byte sorting with the specified tuple order. Compare an ordered index interval and a heap scan at both endpoints, including duplicates and NULLs." },
        "First reproduce collisions between (empty,00) and (00,empty) under concatenation, raw signed inversion at -1 and 0, and failed DESC on empty and 00 without a terminator.",
        "For int2 add 32768 and emit two big-endian bytes. For bytea emit 01 before each byte and terminate with 00. For DESC complement the entire payload including its terminator. Prefix non-null payloads with 01. Encode NULL alone as 00 for FIRST or 02 for LAST.",
        "Check round trips and comparison with arbitrary tails. Include both integer limits, -1, 0, empty, embedded 00 and FF. Reject truncated or invalid encodings. Vary direction and NULL placement separately for adjacent fields.",
        "Replay the SQL in docs/key-order.md. Check both scan directions, complete leading groups, duplicate keys with different locators and both NULL uniqueness modes. Repeat against Blood across flush, replay and compaction."
    ]
    satisfies = [ref.requirement("ordered_storage_keys")]
    preserves = [ref.invariant("key_boundaries"), ref.invariant("index_equivalence")]
}

impl.Bind(ref.invariant("key_boundaries")) {
    verified_by = [
        impl.file("formal/KeyOrder.lean", purpose = "Prove reversible int2 and bytea framing and comparison with arbitrary suffixes for the reference codec."),
        impl.file("pkg/keys/codec_tests.blood", purpose = "Check typed framing, order, NULL placement, suffixes and malformed inputs across five field types."),
        impl.file("pkg/keys/group_tests.blood", purpose = "Compare complete leading groups and range endpoints before and after local WAL replay and compaction.")
    ]
    unverified = [
        impl.Gap { reason = "Validate production codecs, operator classes, collation versions and physical range bounds on Blood." },
        impl.Gap { reason = "Run the SQL probes against actual candidate index and sequential scans, including after storage transitions." }
    ]
}

impl.Bind(ref.flow("key_order_cases")) {
    verified_by = [impl.file("formal/KeyOrder.lean", purpose = "Check boundary counterexamples and reference tuples with direction and NULL tags.")]
}
