import ael
import ael.ref
import ael.impl

ael.Flow("logical_meter_cases") {
    title = "Count logical effects before reserving write capacity"
    statement = "Compare uncompressed logical records to fixed reference bytes before charging an effect. Reserve rows and bytes together. Preserve independently spent work across partial and complete rollback."
    description = "Reference revision 1 covers text keys, small typed tuples and two metadata examples. Field widths, type tags and metadata row counts are fixture conventions. Revision 2 covers bigint and text SQL DML, supported catalog changes and shared sequence publications. Engine-local reservations cover two dimensions for explicitly bound sessions. Local recovery resolves principal charges from durable publications. Other types, elapsed time and failover require separate evidence."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("control").operation("budget")) { action = "Reserve the last row and request another. Refuse the excess, release on rollback and retain independent sequence costs. Attempt to set a principal's budget in another database without administrative rights there. Deny the call and preserve the prior limits." },
        "For each logical effect fix one operation tag, stable object identity and length-framed key. Include a changed key and one complete typed result on a key move. Distinguish NULL, empty text and multibyte text. Cover repeated equal updates, deletion without a result tuple, catalog change and sequence allocation. Exclude WAL framing, indexes, replicas and compaction.",
        "Match the exact versioned bytes and length of every vector. With sufficient rows, test the byte limit one below, at and one above the cost. Separately exhaust rows. A refusal returns 53400 before the effect and leaves neither dimension partially reserved.",
        "With one row and 100 bytes, reserve the 25-byte insert then refuse the 35-byte key move. With one row and 25 bytes, independently spend 25 bytes on the sequence then refuse the insert. Require 53400 on each second request and preserve both counters in both dimensions. With spent and held charges together test every permutation of the insert, independent allocation and delete at the exact combined byte cost and one byte below it.",
        "Hold a parent mutation across SAVEPOINT. Reserve a key change and independently charge a durable sequence allocation against the same remaining limit. ROLLBACK TO releases the discarded work only. RELEASE transfers later reservations to the parent. Test both outer commit and abort. An independent allocation cannot spend capacity already reserved by the transaction.",
        "Under the same checks require distinct counterexamples for faulty encoding, admission and reservation lifetime.",
        "For an implicit extended INSERT, require zero cost after Parse, Describe and Bind. Count the bound UTF-8 tuple once at Execute and publish only on successful Sync. Reject a premature Simple Query and discard the pending cost.",
        "For supported SQL INSERT, UPDATE and DELETE, freeze logical record v2 in network byte order. Write version 2 and ASCII I/U/D as one byte each, the creating branch (u64) and relation OID (u32), then the primary key or u64 row locator with a u32 byte length. On update write a one-byte key change flag and frame the new key if changed. For non-deletes write the u16 column count, then each type (ASCII b/t), presence byte and, if present, a u32 length and the signed eight-byte bigint or UTF-8 text. Do not persist the measurement record.",
        "Use ASCII i for integer in v2 table definitions and typed values. Frame a non-NULL integer key or value as four signed network-order bytes. Verify exact bytes and session charges for a moved key, NULL assignment, deletion and rollback with a secondary index.",
        "Extend v2 with bytea type tag ASCII a in both table definitions and typed values. Use unescaped raw bytes for non-NULL data and keys, including a zero-length frame for empty bytea.",
        "Compare complete v2 records with fixed bytes and lengths. In real sessions count every applied row before staging, including transient and repeated updates, independent of indexes and command tags. Compare pending and committed DML totals across no matches, partial failures, lock retries, engine savepoints, rollback and publication. Session totals measure observed commits only and do not enforce a shared budget.",
        "Bind two SQL sessions to the same engine-issued work identity, including on different branches. Isolate another principal and reject stale identities. Test the 44-byte v2 insert and two such inserts at one byte below, exactly and one above. Distinguish omitted and zero limits. Check 53400 and statement atomicity for either exhausted dimension. Preserve live reservations and charges on edits and reject reductions below their sum.",
        "Before Sync let an implicit Execute hold all 44 bytes. Reject a competing Simple Query. On a second Execute exceeding the limit free the entire unit, ignore queued work through Sync and permit the competitor to reserve immediately. On success transfer the hold only once at Sync.",
        "After a waiting UPDATE, distinguish a committed predicate change from the lock owner rolling back. In the latter case retain the preceding 49-byte INSERT and reapply two 52-byte updates once each. At 152 bytes reject the cycle with 53400 and discard all rows and charges. At 153 bytes publish all three on Sync.",
        "Observe shared costs while waiting and across retry, cancellation, engine savepoint rollback and release, disconnect and commit. Convert the successful publication exactly once. A lost outcome must remain reserved in this engine even when the transaction handle has been consumed.",
        "Reach simultaneous reservations by both sessions at the exact limit of three rows and five bytes in WorkReservation. Disable the second participant in a private copy and require the witness to disappear while conservation still holds.",
        "On disk spend one row and 44 bytes. Reopen the database, reapply the same one-row limit and require 53400 on the next insert. Recover per-principal charges across branch deletion, checkpoint and a WAL suffix. Exclude unpublished reservations. Rebind in reverse order, reject reductions below either spent dimension and preserve usage on edits.",
        "Stop before appending a DML commit, after append with surviving bytes, and after sync with a crash. Require Unknown to hold the reservation until recovery. Reopen twice. Only the first stop leaves neither row nor charge. Both other stops recover the row and its exact charge once.",
        "For budgeted catalog changes count zero rows. Encode v2 C, creating branch u64, relation OID u32 and u32-framed UTF-8 name. End a deletion there. For definitions append the v2 tuple count and typed presence and length frames. Each table column in order is c with kind b/t, flags byte (primary bit 0, required bit 1) and UTF-8 name. An index has one x containing its owner branch u64, owner OID u32, zero-based column u64 and primary byte. Count a generated primary definition separately. Exclude derived postings and heap locator allocation.",
        "Use final v2 index byte 3 for a nonunique text_pattern_ops index and retain the ordinary length.",
        "Extend the final v2 index byte with value 2 for a UNIQUE constraint. Preserve 0 for an ordinary index and 1 for a primary key. Count each generated unique definition separately. Freeze its bytes and test one byte below, at and above the combined table, index and OID charge.",
        "For a shared sequence publication count zero rows and encode v2 S, branch u64 and u32-framed sequence key, then one present u with the u64 high-water mark. Use network order. Count each published range once, including a range of relation OIDs. Preserve the charge across failed DDL, retry, savepoint rollback and abort. A refused or exhausted allocation cannot advance the counter.",
        "Compare full bytes to independent vectors. Refuse CREATE TABLE and DROP INDEX with zero bytes. At zero rows and a byte short, exact and one over, check CREATE TABLE with and without a primary key, ADD COLUMN, CREATE INDEX and DROP INDEX. Deny competing sequence use of held capacity. Verify catalog rollback and successful publication separately from independently spent bytes.",
        "Checkpoint a committed 62-byte table creation. At a total limit of 94 bytes, spend the last 32 on an index OID in the WAL tail and refuse the definition with 53400. Reopen twice and require exactly 94 spent bytes, no reservations, no index and no remaining capacity for another OID."
    ]
    satisfies = [ref.requirement("reviewed_work")]
    preserves = [ref.invariant("bounded_work"), ref.invariant("scope_binding")]
}

impl.Bind(ref.flow("logical_meter_cases")) {
    verified_by = [
        impl.file("formal/logical_meter.py", purpose = "Compare logical record bytes to fixed vectors, exercise row and byte admission, savepoints and independent sequence charges, and detect faulty rules."),
        impl.file("formal/vectors/logical_meter.tsv", purpose = "Freeze the expected rows, byte lengths and exact logical bytes of reference revision 1."),
        impl.file("pkg/executor/int4_tests.blood", purpose = "Freeze integer v2 schema and mutation bytes and verify indexed SQL charges across rollback."),
        impl.file("pkg/executor/bytea_tests.blood", purpose = "Freeze v2 bytes for a binary key, empty payload and NULL and their table definition."),
        impl.file("pkg/executor/logical_cost_tests.blood", purpose = "Check exact v2 DML bytes and counts through SQL, including equal writes, changed keys, rollback and retry."),
        impl.file("pkg/executor/work_budget_tests.blood", purpose = "Check shared admission and reservation lifetime in live SQL sessions, including interrupted publication."),
        impl.file("pkg/executor/work_recovery_tests.blood", purpose = "Check durable DML spend, rebinding and admission after disk recovery and fault injection."),
        impl.file("pkg/executor/catalog_budget_tests.blood", purpose = "Compare catalog records to independent vectors and check SQL DDL admission, rollback and publication against shared budgets."),
        impl.file("pkg/executor/pattern_tests.blood", purpose = "Freeze the v2 operator class tag and exact length."),
        impl.file("pkg/executor/foreign_tests.blood", purpose = "Charge both sides of a cascade and release all row and byte reservations on failure and rollback."),
        impl.file("pkg/executor/unique_tests.blood", purpose = "Check the exact v2 unique constraint bytes, OID charge, budget edges and rollback."),
        impl.file("pkg/transactions/sequence_budget_tests.blood", purpose = "Check the shared sequence record and preserve independent spending across retry, rollback and refusal."),
        impl.file("pkg/executor/catalog_recovery_tests.blood", purpose = "Recover committed catalog and independent OID charges once across a checkpoint and a refused index definition.")
    ]
}
