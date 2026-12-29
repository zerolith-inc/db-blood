import ael
import ael.ref
import ael.impl

ael.Operation(ref.component("postgres"), "copy_rows") {
    title = "Transfer rows through client streams"
    statement = "Support COPY FROM STDIN and COPY TO STDOUT for the covered CSV and binary data. Keep row constraints and normal transaction recovery in force."
    post = [
        "Distinguish a CSV null field from quoted empty text. Handle delimiters, doubled quotes, embedded newlines and UTF-8 sequences crossing arbitrary input chunks. Preserve ordered export values.",
        "Preserve a binary field length of minus one for NULL and zero for empty bytes. Emit the binary trailer on export. Check the signature, flags, extension length, field counts and network byte order on import. With CopyDone, PostgreSQL accepts complete records ending without a trailer and ignores a single byte of the next count in the reference probes. Reject a truncated field or extra bytes after a full trailer with 22P04. Distinguish CopyDone from CopyFail and transport loss.",
        "On duplicate keys or invalid input abort the statement, including earlier records. Keep the failing transaction unusable until rollback or rollback to a prior savepoint. Preserve effects outside that savepoint.",
        "Reject malformed input with the server's SQLSTATE. A client-aborted import leaves no partial write. Never infer successful commit from a row already read by the client."
    ]
    preserves = [ref.invariant("sql_observations"), ref.invariant("atomic_batch")]
}

ael.Operation(ref.component("postgres"), "pool_reset") {
    title = "Distinguish transaction and session lock ownership"
    statement = "Check both advisory lock lifetimes and complete session cleanup when a pooled connection is reset."
    post = [
        "A transaction-level lock acquired after a savepoint is released by rollback to it. A session lock survives that rollback and transaction end. Repeated session acquisition requires matching releases.",
        "DISCARD ALL inside a transaction fails with 25001. Outside a block it releases session advisory locks and discards prepared statements, temporary tables and changed settings before reuse.",
        "Keep lock resources scoped to the relevant database and branch. Test with an independent competing connection. After retirement and recreation a previously established session cannot acquire a lock on the new identity."
    ]
    preserves = [ref.invariant("sql_observations")]
}

ael.Flow("transfer_cases") {
    title = "Exercise COPY, connection reset and key ordering"
    statement = "Use real client streams, independent sessions and PostgreSQL ordering as reference observations."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("postgres").operation("copy_rows")) { action = "Copy one valid and one invalid row in the same transfer. Require the matching diagnostic and no partial insertion. Inspect the destination in another session after rollback and require its original contents." },
        "Send CSV and binary data with one-byte chunks. Compare a full exported binary stream to independently encoded bytes, and successful imports to exact rows.",
        "Exercise late errors, explicit rollback to a savepoint and a subsequent command. Observe advisory lock contention from another session before and after reset.",
        "Cross both directions and both NULL placements on each of int2 and bytea. Compare typed SQL order with the reference byte ordering, including duplicate locators and prefix keys."
    ]
    satisfies = [ref.requirement("postgres_clients"), ref.requirement("ordered_storage_keys")]
    preserves = [ref.invariant("key_boundaries"), ref.invariant("sql_observations"), ref.invariant("atomic_batch")]
}

impl.Bind(ref.flow("transfer_cases")) {
    verified_by = [
        impl.file("formal/postgres/transfer.py", purpose = "Run real CSV and binary COPY, session cleanup, advisory lock and key comparator regressions on PostgreSQL."),
        impl.file("formal/transfer_process.py", purpose = "Run the same reference methods on PostgreSQL and the release server before and after SIGKILL. Compare streams, late errors, lost connections, savepoints, TRUNCATE and exported bytes on permanent tables.")
    ]
}
