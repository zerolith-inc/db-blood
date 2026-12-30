import ael
import ael.ref
import ael.impl

ael.Requirement("pg_isolation") {
    title = "PostgreSQL transaction semantics"
    statement = "Preserve PostgreSQL 18 snapshots, conflicts, failed transaction states and retry boundaries across independent sessions on a live branch."
    description = "The effective isolation level governs concurrent behavior. A historical connection always retains its selected read-only cut. Locks on branch-private logical objects cannot block unrelated branches solely because their data files are shared."
}

ael.Invariant("lock_compatibility") {
    title = "Compatible lock acquisition"
    statement = "For different transactions on the same object, grant compatible lock modes together and never grant a conflicting pair simultaneously."
    scope = [ref.component("transactions")]
    description = "Match observable blocking, errors and release. Lock storage and deadlock victim selection are implementation choices. Include queued waiters when testing lock grants."
}

ael.Operation(ref.component("transactions"), "isolation") {
    title = "Acquire a snapshot"
    statement = "Take a statement or transaction snapshot at the point PostgreSQL would first need it, respecting earlier private writes."
    post = [
        "READ UNCOMMITTED reports its own name but uses READ COMMITTED visibility. Never expose dirty reads. A new ordinary statement can see later commits and phantoms.",
        "REPEATABLE READ and SERIALIZABLE fix the snapshot at the first query or data modification requiring one, not at BEGIN. Later ordinary reads retain that snapshot, including predicate scans and absent rows. Apply the live rewrite and catalog rules of ddl_visibility when DDL changes the relation.",
        "REPEATABLE READ permits write skew on disjoint rows. SERIALIZABLE must prevent a nonserializable committed result, including cycles through empty predicate reads. Do not prescribe which participant aborts.",
        "Apply transaction defaults to future transactions, SET TRANSACTION to the current one, and SET LOCAL until end or savepoint rollback. A read-only transaction cannot write or lock rows of persistent tables. Existing temporary tables allow both operations in a live session.",
        "Honor SERIALIZABLE READ ONLY DEFERRABLE by allowing snapshot acquisition to wait for a safe read-only snapshot. DEFERRABLE has no effect in other modes."
    ]
    errors = {
        late_change = "Changing isolation after the first query fails with 25001. Isolation changes inside a savepoint also obey PostgreSQL restrictions."
        read_only = "Reject writes and SELECT FOR UPDATE on persistent tables in read-only transactions with 25006."
        concurrent_change = "At REPEATABLE READ or SERIALIZABLE a row changed or deleted since the snapshot can cause 40001 after the conflicting writer commits. On abort, continue with the original row."
    }
    satisfies = [ref.requirement("pg_isolation")]
    preserves = [ref.invariant("statement_view"), ref.invariant("serial_execution")]
}

ael.Operation(ref.component("transactions"), "recheck") {
    title = "Recheck concurrent writes"
    statement = "At statement isolation, wait for blockers and re-evaluate affected candidates against their committed successors without restarting the whole scan."
    post = [
        "For UPDATE, DELETE and locking reads skip a concurrently deleted row or a successor that fails the predicate. Apply expressions to the replacement row. An initially nonmatching row is not newly discovered by rechecking a different row.",
        "After waiting on a unique arbiter, ON CONFLICT DO NOTHING may skip a row invisible to the initial snapshot. DO UPDATE can update that row. After blocker abort the insertion can succeed.",
        "Lock the conflicting row even if DO UPDATE WHERE is false. Return only rows actually inserted or updated. A multi-row DO UPDATE affecting the same target twice raises 21000.",
        "Foreign key checks coordinate referencing inserts with key changes and deletes. Check ordinary non-deferrable unique keys per affected row. Check DEFERRABLE INITIALLY IMMEDIATE uniqueness and immediate foreign keys by statement end. Validate deferred checks on SET CONSTRAINTS IMMEDIATE or COMMIT. An unsuccessful commit publishes no partial effects."
    ]
    errors = {
        constraint = "Preserve 23502 for NOT NULL, 23503 for missing referenced keys or NO ACTION, 23001 for a parent change rejected by RESTRICT, 23505 for unique and 23514 for CHECK. Preserve available schema, table, column and constraint diagnostics."
    }
    preserves = [ref.invariant("atomic_batch")]
}

ael.Operation(ref.component("transactions"), "row_locks") {
    title = "Lock selected rows"
    statement = "Support FOR UPDATE, FOR NO KEY UPDATE, FOR SHARE and FOR KEY SHARE including OF, NOWAIT and SKIP LOCKED."
    post = [
        "The symmetric conflicts are UPDATE with every mode, NO KEY UPDATE with itself and SHARE, plus their reverses. KEY SHARE conflicts only with UPDATE. SHARE is compatible with itself and KEY SHARE.",
        "DELETE and updates of relevant unique keys usable by a foreign key take UPDATE strength. Other updates take NO KEY UPDATE strength. A plain snapshot read never waits for a row lock alone.",
        "OF limits target relations. NOWAIT reports 55P03 on a row conflict. SKIP LOCKED continues past conflicting rows until LIMIT is satisfied or candidates end. Neither bypasses a required table lock.",
        "At READ COMMITTED an ordered locking read may return updated values in the original pre-wait sort order. Do not resort a locked row after the wait.",
        "Keep locks to transaction end. ROLLBACK TO releases only locks acquired in the discarded scope. RELEASE transfers responsibility to the outer scope."
    ]
    preserves = [ref.invariant("lock_compatibility")]
}

ael.Operation(ref.component("transactions"), "table_locks") {
    title = "Coordinate DDL and DML"
    statement = "Honor LOCK TABLE and implicit table locks using the PostgreSQL eight-mode conflict matrix, including self-conflicting modes across transactions."
    description = "The executable matrix in formal/postgres/isolation.py tests all 64 ordered pairs. Conflicts apply to different transactions. A transaction may acquire another mode on its own lock."
    post = [
        "Ordinary SELECT needs ACCESS SHARE, row locking needs ROW SHARE on the locked table, and INSERT, UPDATE and DELETE need ROW EXCLUSIVE on their target.",
        "Ordinary CREATE INDEX takes SHARE, allowing ordinary reads and blocking writers. DROP TABLE and ALTER TABLE ADD COLUMN take ACCESS EXCLUSIVE and block even ordinary reads.",
        "Honor the actual subcommand's mode for ALTER TABLE. For multiple actions acquire the strongest required mode. A waiter sees the committed schema or the original schema after rollback."
    ]
    errors = { nowait = "LOCK TABLE NOWAIT fails with 55P03 rather than waiting on a conflicting holder." }
    preserves = [ref.invariant("lock_compatibility")]
}

ael.Operation(ref.component("transactions"), "interrupt") {
    title = "Timeout and deadlock handling"
    statement = "Distinguish cancellation of a statement, failure of a transaction and termination of a session."
    post = [
        "Apply lock_timeout separately to each lock acquisition and statement_timeout across execution including lock waits. Zero disables each timer. A shorter statement deadline can expire first.",
        "idle_in_transaction_session_timeout ends an idle open transaction session, idle_session_timeout applies outside transactions and transaction_timeout covers transaction lifetime including implicit transactions. Session termination aborts uncommitted work.",
        "In a two-transaction deadlock without savepoints and with no earlier timeout, abort one participant with 40P01, release its locks and allow the other to finish. Never depend on the victim identity.",
        "After a statement error outside a block return to idle. In an explicit failed block reject ordinary commands with 25P02. ROLLBACK TO a valid savepoint resumes work. COMMIT of an unrecovered failed block reports ROLLBACK."
    ]
    errors = {
        lock_wait = "Report 55P03 on lock_timeout."
        cancelled = "Report 57014 for statement_timeout or user cancellation of an active cancellable command."
        terminated = "Report 25P03 for idle in transaction, 57P05 for idle session and 25P04 for transaction lifetime expiration when the fatal response is delivered."
    }
    preserves = [ref.invariant("lock_compatibility")]
}

impl.Bind(ref.invariant("lock_compatibility")) {
    verified_by = [
        impl.file("pkg/transactions/allocation_tests.blood", purpose = "Exercise counter reservation waits, deadlock, cancellation and concurrent shared holders."),
        impl.file("formal/SavepointWaiters.tla", purpose = "Distinguish row queue priority from top-level XID waits through RELEASE and ROLLBACK TO."),
        impl.file("formal/SavepointWaiters.cfg", purpose = "Check queue order, surviving rows, wait lifetime and schedule reachability."),
        impl.file("formal/TupleLockChain.tla", purpose = "Model bounded tuple update-chain locking, FOR KEY SHARE snapshot retention across non-key updates, EvalPlanQual vs 40001 resolution and post-commit lock protection."),
        impl.file("formal/TupleLockChain.cfg", purpose = "Check lock exclusion, snapshot retention, conflicting-update resolution, writer-abort recovery and surviving lock protection."),
        impl.file("pkg/transactions/conflict_tests.blood", purpose = "Keep both waiters ordered when a released write commits."),
        impl.file("pkg/locks/modes_tests.blood", purpose = "Exercise all 80 ordered mode pairs and independent branch and object namespaces."),
        impl.file("pkg/locks/manager_tests.blood", purpose = "Check queue priority, upgrades, cancellation and deadlock handling."),
        impl.file("pkg/locks/retry_tests.blood", purpose = "Alternate competing upgrades and require a single stable queue entry per waiting owner."),
        impl.file("pkg/transactions/recovery_tests.blood", purpose = "Check waiting writer cancellation and the lifetime of a wait after nested RELEASE."),
        impl.file("formal/postgres/isolation.py", purpose = "Return 55P03 on a NOWAIT conflict.")
    ]
    unverified = [impl.Gap { reason = "The reference schedules establish PostgreSQL outcomes. Replay against the Blood lock manager and compare wait edges, transaction states and committed effects." }]
}
