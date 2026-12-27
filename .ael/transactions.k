import ael
import ael.ref
import ael.impl

ael.Requirement("read_committed") {
    title = "PostgreSQL read committed"
    statement = "Each ordinary SELECT sees one committed branch snapshot plus the transaction's own preceding changes."
    description = "READ COMMITTED is the default. Two statements in one transaction may see different concurrent commits. This contract excludes sequences and volatile external effects."
}

ael.Component("transactions") {
    title = "Transaction visibility"
    statement = "Transactions bind to one tenant, database and branch identity and keep tentative changes private."
    uses = [ref.component("commit")]
    satisfies = [ref.requirement("read_committed")]
    preserves = [ref.invariant("statement_view"), ref.invariant("atomic_batch")]
}

ael.Invariant("statement_view") {
    title = "Stable statement view"
    statement = "An ordinary scan chooses the newest reachable committed version at statement start unless a private write overrides it."
    scope = [ref.component("transactions")]
    description = "Each ancestor is bounded by the corresponding fork version. A visible tombstone ends lookup. A statement never mixes two snapshots."
}

ael.Invariant("atomic_batch") {
    title = "Atomic transaction visibility"
    statement = "Other transactions see all committed effects of a transaction together and never see rolled-back changes."
    scope = [ref.component("transactions"), ref.component("commit")]
}

ael.State(ref.component("transactions"), "workspace") {
    title = "Private transaction changes"
    statement = "A transaction buffers tentative writes and deletions by key until commit or rollback."
    form = "store"
    concurrency = "single_owner"
}

ael.Operation(ref.component("transactions"), "select") {
    title = "Read statement snapshot"
    statement = "Each statement captures one branch view and overlays prior writes from the current transaction."
    reads = [ref.component("transactions").state("workspace")]
    pre = ["The session is authorized for this tenant, database and immutable branch identity."]
    post = ["A concurrent commit after capture cannot change an ordinary SELECT already in progress."]
    errors = { denied = "Reject cross-tenant access and stale or dropped branch identities." }
    satisfies = [ref.requirement("read_committed")]
}

ael.Operation(ref.component("transactions"), "modify") {
    title = "Stage row changes"
    statement = "Conflicting updates wait for the concurrent writer and recheck the predicate against the committed replacement row."
    writes = [ref.component("transactions").state("workspace")]
    post = ["Skip a deleted row or a row that no longer matches. After concurrent abort use the previous committed row."]
    errors = {
        duplicate_key = "Report SQLSTATE 23505 for an unhandled unique violation."
        deadlock = "Abort the deadlock victim with SQLSTATE 40P01."
    }
}

ael.Operation(ref.component("transactions"), "commit") {
    title = "Commit one transaction"
    statement = "A successful write transaction publishes its private batch exactly once at a single commit version."
    reads = [ref.component("transactions").state("workspace")]
    calls = [ref.component("commit").operation("publish")]
    post = ["Release locks and the private workspace after resolution. A new client submission is a distinct transaction."]
    preserves = [ref.invariant("atomic_batch")]
}

ael.Operation(ref.component("transactions"), "rollback") {
    title = "Abort tentative writes"
    statement = "Rollback discards private writes and releases locks without publishing a new committed version."
    writes = [ref.component("transactions").state("workspace")]
    pre = ["The transaction has not durably committed."]
    preserves = [ref.invariant("atomic_batch")]
}

impl.Bind(ref.invariant("statement_view")) {
    verified_by = [
        impl.file("formal/Transaction.tla", purpose = "Check FreshStart, StableCut and StatementView across interleaved statement reads and writer steps."),
        impl.file("formal/Transaction.cfg", purpose = "Enable FreshStart, StableCut and StatementView during model checking.")
    ]
    unverified = [impl.Gap { reason = "Real SQL snapshots, lock rechecks and historical ancestor lookup require the transaction and SQL engines." }]
}

impl.Bind(ref.invariant("atomic_batch")) {
    verified_by = [
        impl.file("formal/Transaction.tla", purpose = "Check AtomicBatch across interleaved statement reads and writer steps."),
        impl.file("formal/Transaction.cfg", purpose = "Enable AtomicBatch during model checking.")
    ]
    unverified = [impl.Gap { reason = "Crash recovery of a real multi-key batch including indexes and transactional DDL remains untested." }]
}
