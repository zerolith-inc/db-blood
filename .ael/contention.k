import ael
import ael.ref
import ael.impl

ael.Operation(ref.component("transactions"), "queue_handoff") {
    title = "Resolve competing lock requests"
    statement = "Account for earlier conflicting requests, changes of lock strength and the transaction scope owning each grant."
    post = [
        "With A holding ACCESS SHARE and B waiting for ACCESS EXCLUSIVE, a new reader C waits behind B. After A exits, B can write before C reads. If B cancels instead, C can read while A still holds ACCESS SHARE.",
        "When A adds ACCESS EXCLUSIVE after a savepoint, rolling back to it admits an ordinary reader but retains the earlier ACCESS SHARE against a competing ACCESS EXCLUSIVE NOWAIT.",
        "After FOR KEY SHARE then a savepoint and FOR UPDATE, rolling back to the savepoint lets a waiting non-key update finish. The earlier KEY SHARE still conflicts with FOR UPDATE NOWAIT.",
        "Rolling back an UPDATE of a row previously locked FOR UPDATE restores the old value without surrendering the earlier lock. RELEASE of an inner savepoint keeps its writes private.",
        "After RELEASE of an inner update and ROLLBACK TO the enclosing savepoint, a new FOR UPDATE NOWAIT can lock the restored row. An updater already waiting on the top-level transaction ID can remain blocked until that transaction ends. Distinguish the target of a wait from the lifetime of the discarded change.",
        "A failed top-level statement aborts earlier writes in the block and releases their locks even before the client clears the failed transaction state. Wake affected waiters without requiring another grant or release."
    ]
    errors = {
        cancel = "A cancelled active wait reports 57014. The failed block rejects ordinary commands with 25P02 and COMMIT returns ROLLBACK."
        conflict = "A conflicting NOWAIT request reports 55P03."
        cycle = "For three transactions each updating one row then requesting the next in a ring, one 40P01 victim suffices. Commit the other two as their requests complete. Publish neither update of the victim."
    }
    preserves = [ref.invariant("lock_compatibility"), ref.invariant("atomic_batch")]
}

ael.Operation(ref.component("transactions"), "contended_write") {
    title = "Apply a write after its predecessors resolve"
    statement = "Use the surviving row version, the statement's isolation level and the actual constraint check point to decide success."
    post = [
        "At READ COMMITTED each queued increment uses the latest committed value. RETURNING old and new must identify the exact transition. A rolled-back middle writer contributes nothing to the last transition.",
        "A locking read queued behind an update rechecks its predicate. Do not return the original row when the replacement no longer matches.",
        "ON CONFLICT DO UPDATE with a false action condition after waiting still locks the conflicting row. Return no rows and exclude another updater until transaction end.",
        "A successful immediate referencing insert protects its parent key even while ordinary non-key updates remain possible. A competing parent delete waits for that insert and fails if it commits. If the insert aborts, the delete can succeed.",
        "With an initially deferred reference, a child insert can finish while a parent delete is pending. Its COMMIT must wait. Parent rollback permits commit. Parent commit causes the entire child transaction, including unrelated writes, to abort."
    ]
    errors = {
        foreign_key = "For the tested NO ACTION references report 23503 at the failing statement for an immediate violation or at COMMIT for a deferred violation. A failed COMMIT returns to idle."
        snapshot = "An updating REPEATABLE READ transaction waiting on a post-snapshot change fails with 40001 if the writer commits. After writer abort it updates the original row."
    }
    preserves = [ref.invariant("atomic_batch"), ref.invariant("lock_compatibility")]
}

ael.Operation(ref.component("transactions"), "predicate_conflicts") {
    title = "Protect decisions based on an empty range"
    statement = "If each transaction inserts a distinct key into the same range only when it is empty, SERIALIZABLE must prevent both empty reads from justifying committed inserts."
    post = [
        "Compare REPEATABLE READ where both may commit. In the SERIALIZABLE schedule with both inserts completed before either commit, one commit fails with 40001. Retry that transaction from BEGIN. It now sees the winner and skips insertion.",
        "A SERIALIZABLE READ ONLY DEFERRABLE reader can wait on a concurrent serializable writer before its first read. When its candidate snapshot proves safe, it can still exclude that writer's newly committed update. A fresh reader sees the update."
    ]
    satisfies = [ref.requirement("serializable")]
    preserves = [ref.invariant("serial_execution")]
}

ael.Flow("contention_cases") {
    title = "Replay overlapping transaction schedules"
    statement = "Exercise PostgreSQL 18.7 with independent sessions A, B and C and a separate observer on one live database."
    description = "Replay against Blood remains pending. These schedules do not establish fairness or serializability over arbitrary histories."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("transactions").operation("contended_write")) { action = "Race ON CONFLICT with a competing insert. Compare chosen action, returned row and final state after release." },
        ael.Step(ref.component("transactions").operation("interrupt")) { action = "Cancel a blocked statement inside a transaction. Compare the error, failed transaction state and recovery after rollback." },
        ael.Step(ref.component("transactions").operation("queue_handoff")) { action = "Queue an exclusive request before a new compatible reader. Check blocking order and acquisition after release." },
        ael.Step(ref.component("transactions").operation("row_locks")) { action = "Hold an update lock and request NOWAIT then SKIP LOCKED. Require 55P03 and omission respectively." },
        ael.Step(ref.component("transactions").operation("scope_exit")) { action = "Release an inner savepoint then roll back its parent. Compare an existing wait and a fresh lock request separately." },
        ael.Step(ref.component("transactions").operation("table_locks")) { action = "Exercise every ordered pair of table modes in separate transactions. Require the PostgreSQL conflict matrix." },
        "Start each case with accounts (1,10), (2,20). Confirm each required wait against the blocker PID before advancing. Use safe snapshot blockers for the deferrable reader. Check final ordered rows through the observer after transaction resolution.",
        "While B waits for A to create t, have C drop another table's t_pkey index. Roll A back and require B to create t with primary key t_pkey. Check the duplicate key diagnostic and surviving row.",
        "Wait for SELECT on the index being dropped. Compare a committed replacement table, rollback, deletion and a replacement index with the final catalog and rows.",
        "Queue B behind A and C behind B on the table. Grant B, change 10 to 11, then commit and require C to see 11. Repeat with B cancelled while A remains active and require C to see 10.",
        "Roll back table and row lock upgrades and a write under a prior row lock. Release an inner savepoint containing a write, then roll back its enclosing scope. Check which competitors advance at each boundary.",
        "Queue increments of 1, 2 and 4 on row 1. Require 17 with all three commits and 15 after middle rollback. Race an update with a locking predicate, a conditional upsert and a fixed-snapshot writer.",
        "Race a referencing insert against parent deletion in both orders. Compare immediate statement failure and deferred commit failure with the corresponding blocker rollback paths. Check both tables.",
        "Have A and B observe no keys from 3 through 9 and insert keys 3 and 4 respectively. Compare both isolation levels and retry the serialization victim. Separately wait for a safe snapshot while A changes 10 to 11.",
        "Cancel a middle writer waiting on row 1 while another session waits for its row 2. Then use three rows for a lock cycle. Match committed effects to the actual survivors without choosing a victim."
    ]
    satisfies = [ref.requirement("pg_isolation"), ref.requirement("serializable")]
    preserves = [ref.invariant("atomic_batch"), ref.invariant("lock_compatibility"), ref.invariant("serial_execution")]
}

impl.Bind(ref.flow("contention_cases")) {
    verified_by = [
        impl.file("formal/postgres/contention.py", purpose = "Observe PostgreSQL wait edges, statement results, SQLSTATE, transaction recovery and committed rows for fixed schedules.")
    ]
}
