import ael
import ael.ref
import ael.impl

ael.Requirement("read_committed") {
    title = "PostgreSQL read committed"
    statement = "At READ COMMITTED on a live connection each ordinary SELECT sees one committed branch snapshot plus the transaction's own preceding changes."
    description = "READ COMMITTED is the default. Two statements in one transaction may see different concurrent commits. This contract excludes sequences and volatile external effects."
}

ael.Component("transactions") {
    title = "Transaction visibility"
    statement = "Transactions bind to one database, immutable scope and branch identity and keep tentative changes private."
    uses = [ref.component("commit"), ref.component("storage")]
    satisfies = [ref.requirement("read_committed"), ref.requirement("serializable"), ref.requirement("pg_isolation")]
    preserves = [ref.invariant("statement_view"), ref.invariant("atomic_batch"), ref.invariant("serial_execution"), ref.invariant("lock_compatibility")]
}

ael.Invariant("statement_view") {
    title = "Stable statement view"
    statement = "At READ COMMITTED a live scan chooses the newest reachable committed version at execution snapshot acquisition unless a private write overrides it."
    scope = [ref.component("transactions")]
    description = "Each ancestor is bounded by the corresponding fork version. A visible tombstone ends lookup. A relation lock wait before execution can precede snapshot acquisition. Ordinary snapshot reads exclude volatile effects, sequences and the post-wait rechecks of locking or modifying commands."
}

ael.Invariant("atomic_batch") {
    title = "Atomic transaction visibility"
    statement = "Transactional row, index and catalog effects become visible atomically. Abort publishes none of these changes. Ordinary allocations on shared sequences are independent. A private creation or restart is transactional."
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
    description = "For a split read, permission to finish after retirement extends only through the executing fetch. The snapshot stays stable but every subsequent fetch requires fresh authority."
    statement = "Each live READ COMMITTED statement captures one branch view and overlays prior writes from the current transaction."
    calls = [ref.component("storage").operation("lookup")]
    reads = [ref.component("transactions").state("workspace")]
    pre = ["The session is authorized for this database, scope and immutable branch or named snapshot identity."]
    post = ["A concurrent commit after capture cannot change an ordinary SELECT already in progress."]
    errors = { denied = "Reject cross-scope access and retired session targets. A live snapshot ID is independent of the source branch. A pinned statement may finish after retirement." }
    satisfies = [ref.requirement("read_committed")]
    preserves = [ref.invariant("statement_view")]
}

ael.Operation(ref.component("transactions"), "modify") {
    title = "Stage row changes"
    statement = "At READ COMMITTED conflicting updates wait for the concurrent writer and recheck the predicate against the committed replacement row."
    writes = [ref.component("transactions").state("workspace")]
    post = ["At READ COMMITTED skip a deleted row or a row that no longer matches. After concurrent abort use the previous committed row."]
    errors = {
        duplicate_key = "Report SQLSTATE 23505 for an unhandled unique violation."
        deadlock = "Abort the deadlock victim with SQLSTATE 40P01."
    }
    preserves = [ref.invariant("atomic_batch"), ref.invariant("lock_compatibility")]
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

impl.Bind(ref.component("transactions")) {
    owns = [impl.glob("pkg/transactions/**"), impl.glob("pkg/locks/**")]
}

impl.Bind(ref.invariant("statement_view")) {
    verified_by = [
        impl.file("pkg/transactions/portal_retry_tests.blood", purpose = "Retain the bound private prefix for point reads and scans after a portal row wait."),
        impl.file("pkg/executor/planning_tests.blood", purpose = "Compare two reads inside a SQL transaction before and after another transaction publishes its update."),
        impl.file("pkg/transactions/allocation_tests.blood", purpose = "Keep private locator reservations disjoint from concurrent exclusive edits, including rollback and publication."),
        impl.file("pkg/executor/contention_tests.blood", purpose = "Compare SQL row waits, predicate rechecks, primary-key contention and reverse-order publication of distinct inserts through recovery."),
        impl.file("pkg/transactions/transactions_tests.blood", purpose = "Hold a statement reader through publication and reclamation, then refresh it. Check private changes and tombstones."),
        impl.file("formal/Transaction.tla", purpose = "Check FreshStart, StableCut and StatementView across interleaved statement reads and writer steps."),
        impl.file("formal/Transaction.cfg", purpose = "Enable FreshStart, StableCut and StatementView during model checking.")
    ]
    unverified = [impl.Gap { reason = "Direct SQL covers statement cuts and lock rechecks for the demo. Repeat all SQL schedules and historical ancestor reads over live connections." }]
}

impl.Bind(ref.invariant("atomic_batch")) {
    verified_by = [
        impl.file("formal/Savepoint.lean", purpose = "Prove nearest-name lookup and repeatable rollback for an arbitrary stack of private states."),
        impl.file("formal/SavepointScopes.tla", purpose = "Compare restore, release and failure to private workspaces with two same-name boundaries, a row and local and session settings."),
        impl.file("formal/SavepointScopes.cfg", purpose = "Require stack agreement and reach a failed inner scope under a local override."),
        impl.file("formal/negative/rules.py", purpose = "Reject restoring the oldest same-name savepoint on error and on ROLLBACK TO after an error."),
        impl.file("formal/serial_process.py", purpose = "Separate private SERIAL creation from durable shared defaults across failed batches, rollback, concurrent sessions and reopen."),
        impl.file("pkg/executor/serial_tests.blood", purpose = "Retain per-row SERIAL reservations through repeated waits and resume without replaying their effects."),
        impl.file("formal/savepoint_process.py", purpose = "Compare savepoint tags, diagnostics, failed-block recovery, settings, lock waits, DDL, rows and disconnect on PostgreSQL 18.7 and Blood."),
        impl.file("pkg/executor/savepoint_tests.blood", purpose = "Check parent waits, fresh writers, disconnect and recovery under a pinned read-only view."),
        impl.file("pkg/parser/savepoint_tests.blood", purpose = "Keep named savepoint commands distinct from plain ROLLBACK in the session parser and statement projection."),
        impl.file("pkg/transactions/portal_retry_tests.blood", purpose = "Publish all completed writes across a portal retry and discard only the unfinished attempt."),
        impl.file("pkg/executor/expiry_tests.blood", purpose = "Abort private writes and release the session transaction even if deadline synchronization fails during rollback or resume."),
        impl.file("pkg/executor/origin_tests.blood", purpose = "Keep the OID allocator independent of transactional catalog changes across abort and restart."),
        impl.file("pkg/executor/publication_tests.blood", purpose = "Keep both parallel CREATE INDEX results after reopening, reject duplicate tables promptly and report branch retirement as rollback."),
        impl.file("pkg/transactions/allocation_tests.blood", purpose = "Keep private locator reservations disjoint from concurrent exclusive edits, including rollback and publication."),
        impl.file("pkg/executor/contention_tests.blood", purpose = "Compare SQL row waits, predicate rechecks, primary-key contention and reverse-order publication of distinct inserts through recovery."),
        impl.file("pkg/transactions/transactions_tests.blood", purpose = "Check multi-key publication, savepoint rollback and lock lifetime on the branch KV engine."),
        impl.file("pkg/transactions/recovery_tests.blood", purpose = "Reopen a local database after a fork during a tentative two-key update. Check both branches and discard an unfinished writer."),
        impl.file("pkg/transactions/commit_tests.blood", purpose = "Cut a two-key transaction around WAL append and sync. Check fencing, refusal of a retry and two recoveries of the complete batch."),
        impl.file("formal/ForkRecovery.cfg", purpose = "Require atomic catalog, row and index publication in recovery."),
        impl.file("formal/ForkRecovery.tla", purpose = "Commit or discard rows, DDL and indexes together."),
        impl.file("formal/AllocationOrder.tla", purpose = "Interleave two private locator or shared OID reservations with fixed row snapshots, statement retry, abort and reverse publication."),
        impl.file("formal/AllocationOrder.cfg", purpose = "Check disjoint tickets, transactional locator publication, durable OIDs, stable retries and serializable locator dependencies."),
        impl.file("formal/Transaction.tla", purpose = "Check AtomicBatch across interleaved statement reads and writer steps."),
        impl.file("formal/Transaction.cfg", purpose = "Enable AtomicBatch during model checking."),
        impl.file("formal/AsyncNotify.tla", purpose = "Model transactional LISTEN, UNLISTEN and NOTIFY across savepoint rollback, deduplication and idle delivery boundaries."),
        impl.file("formal/AsyncNotify.cfg", purpose = "Check notification subscription visibility, savepoint rollback exclusion, idle-only delivery, deduplication and schedule witnesses."),
        impl.file("pkg/transactions/wave5_notify_tests.blood", purpose = "Check committed notification subscription cuts, savepoint rollback, intra-transaction deduplication, database/branch isolation and nested advisory lock rollback.")
    ]
    unverified = [impl.Gap { reason = "Local direct SQL covers recovery of multi-key batches with indexes and DDL. Replay the full batch and crash matrix through live connections and remote profiles." }]
}

ael.Requirement("serializable") {
    title = "Serializable transactions"
    statement = "A client may explicitly request SERIALIZABLE and retry a transaction when concurrent results cannot be reconciled with a serial execution."
}

ael.Invariant("serial_execution") {
    title = "Serializable committed histories"
    statement = "Transactional reads and writes of committed SERIALIZABLE transactions on one branch admit a serial execution including predicates, absent rows and constraints."
    scope = [ref.component("transactions")]
    description = "Check histories where all participating transactions use SERIALIZABLE. Apply the specific PostgreSQL exceptions for TRUNCATE, live relation rewrites and internal catalog lookups in ddl_visibility. Keep transactional DML checks in force across other DDL. Never infer whole-transaction serializability from the single-key register check."
}

ael.Operation(ref.component("transactions"), "begin") {
    title = "Transaction options and lifetime"
    statement = "Start explicit transactions with BEGIN or START TRANSACTION and use implicit transactions for commands outside a block."
    post = [
        "Default to READ COMMITTED. Honor all four isolation names, READ ONLY and READ WRITE. SHOW preserves the requested isolation name, including READ UNCOMMITTED.",
        "Reject unsupported isolation requests and illegal mid-transaction changes explicitly. Never execute a requested stronger mode as READ COMMITTED.",
        "At SERIALIZABLE keep a stable MVCC snapshot plus private changes, subject to PostgreSQL live DDL visibility. Detect nonserializable histories including write skew and phantoms before reporting success."
    ]
    errors = { serialization = "Emit 40001 on serialization failure. Retry the entire transaction from the client. Never silently replay client effects." }
    satisfies = [ref.requirement("serializable")]
    preserves = [ref.invariant("serial_execution")]
}

ael.Operation(ref.component("transactions"), "savepoint") {
    title = "Nested savepoint recovery"
    statement = "SAVEPOINT records a private boundary in an explicit transaction and ROLLBACK TO restores that boundary even after a statement failure."
    post = [
        "Resolve the most recent matching name. ROLLBACK TO keeps the target usable and discards newer savepoints, changes and locks acquired after it.",
        "RELEASE combines the selected scope and its nested work into the outer transaction without making any change public.",
        "Restore transactional DDL, rows, indexes and local settings together. Transaction end removes all savepoints."
    ]
    errors = { unknown_name = "Report the PostgreSQL error for a missing savepoint without publishing tentative work." }
    preserves = [ref.invariant("atomic_batch")]
}

ael.Operation(ref.component("transactions"), "allocate") {
    title = "Branch-local sequence values"
    calls = [ref.component("commit").operation("publish")]
    statement = "Ordinary allocation on a shared sequence survives rollback. A newly created or transactionally restarted sequence stays private until commit."
    description = "Order nextval and setval on the current public sequence independently of the caller's row transaction. Persist this position in WAL before reporting allocation. Fork, pin and recovery include allocations through their cut even if the allocating transaction later aborts. For a sequence created or restarted in the open transaction, publish the new state and its allocations only with that transaction. Abort restores the prior public state but does not rewind session-local currval."
    post = ["Compare nextval, currval, setval, defaults and failed inserts with PostgreSQL within one branch. ALTER SEQUENCE RESTART is transactional and blocks competing allocation until resolution. Exclude sequence allocations from row diffs. Gaps and independent child allocation are legal. Reject changes to persistent sequences on read-only views with 25006."]
    preserves = [ref.invariant("atomic_batch"), ref.invariant("branch_cut")]
}

impl.Bind(ref.invariant("serial_execution")) {
    verified_by = [
        impl.file("formal/CounterRead.tla", purpose = "Compare serializable counter and range reads after independent publication, an intervening snapshot, external changes and compaction against complete history."),
        impl.file("formal/CounterRead.cfg", purpose = "Reject cycles and lost conflicts without treating an isolated allocation as a concurrent change."),
        impl.file("formal/SerialPivot.tla", purpose = "Model bounded three-transaction Cahill SSI pivot schedules, intervening overwrites and lock release against the MVCC serialization graph."),
        impl.file("formal/SerialPivot.cfg", purpose = "Check cycle freedom, immediate lock release on write-time rejection, deferred mutual-writer failure and absence of false-positive pivot aborts."),
        impl.file("formal/SafeSnapshot.tla", purpose = "Model bounded SERIALIZABLE READ ONLY DEFERRABLE snapshot waits, unsafe-cut reacquisition and wait cancellation against the MVCC serialization graph."),
        impl.file("formal/SafeSnapshot.cfg", purpose = "Check cycle freedom, safe-cut retention without unnecessary advancement and wait-set cleanup on cancellation."),
        impl.file("pkg/transactions/allocation_tests.blood", purpose = "Prevent locator ordering from contradicting a serializable read of an absent row."),
        impl.file("pkg/transactions/conflict_tests.blood", purpose = "Keep dependencies from locking reads across rollback to savepoint."),
        impl.file("pkg/transactions/transactions_tests.blood", purpose = "Compare repeatable read with serializable writers after both scan an empty range."),
        impl.file("pkg/transactions/ssi_tests.blood", purpose = "Reject a serializable pivot write only when an observer can close the rw-antidependency cycle, and check retained version overwrites."),
        impl.file("pkg/executor/ssi_tests.blood", purpose = "Compare immediate write-time 40001 and lock release on read-only anomalies with deferred commit-time failure for active mutual writers."),
        impl.file("formal/postgres/query_oracles.py", purpose = "Commit all transactions only if a serial order respects their dependencies.")
    ]
    unverified = [impl.Gap { reason = "Check write skew, predicate phantoms and concurrent unique insertion with a serial history oracle and a live server." }]
}
