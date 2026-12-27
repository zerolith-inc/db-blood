import ael
import ael.ref

ael.Requirement("phase_one") {
    title = "Phase 1 release scope"
    statement = "Ship a standalone self-hosted relational database that ordinary PostgreSQL applications and isolated agent runs can use against the same data."
    description = "Target an open-source release of the Blood executable. All acceptance flows are required. A successful local demo establishes only that scenario. Advanced merge, graph, hybrid search, typed SDK, managed hosting, distributed SQL and HTAP are later work."
}

ael.Decision("verification_first") {
    title = "Verify before implementing"
    statement = "Specify the observable outcome, review the oracle and demonstrate a counterexample before changing product behavior."
    rationale = "Keep independent evidence reusable across languages and prevent the implementation from redefining a passing result."
    governs = [ref.requirement("phase_one")]
    description = "Use Lean for pure laws, TLA+ for ordering, PostgreSQL 18 for SQL, Blood verification for product code and seeded simulation for failures. Keep Rust evidence scoped to its fixtures. Preserve minimized failures, versions, seeds and schedules. Bind verifiers only for behavior they actually exercise."
}

ael.Flow("before_implementation") {
    title = "Prepare acceptance evidence before changing the engine"
    statement = "For each behavior, enumerate outcomes, independently check the expected result and freeze its strongest applicable executable evidence before implementing it."
    mode = "pipeline"
    steps = [
        "Name the requirement, invariant, observable inputs, initial data, session state and permitted outcomes. Include empty inputs, mutations, error timing, rollback, retry and concurrent effects where applicable.",
        "Prove pure laws in Lean. For ordering, model the smallest distinguishing states in TLA+ and record bounds. For PostgreSQL behavior, minimize and replay real observations including diagnostics and final state. Keep permitted nondeterminism explicit.",
        "Challenge the expected outcome with a counterexample or intentionally wrong result. Review it independently. Retain the distinguishing input and review verifier bindings, then pin the checks before engine changes.",
        "For each uncovered obligation record the missing evidence and affected entry point. Resolve material compatibility tradeoffs before changing the contract. Keep candidate output separate and never convert missing evidence into a pass."
    ]
    satisfies = [ref.requirement("phase_one")]
    preserves = [ref.invariant("evidence_integrity")]
}

ael.Decision("library_boundary") {
    title = "Reuse compatible libraries"
    statement = "Prefer existing libraries for protocol handling, parsing, compression, object I/O and other utilities when they preserve the contracts."
    rationale = "Retain control over branch visibility, recovery, version order and reclamation. A core dependency must pass the same workloads and failure cases without imposing a conflicting storage model."
    governs = [ref.decision("blood_engine")]
}

ael.Flow("retained_fork_recovery") {
    title = "Recover a nested branch"
    statement = "Exercise a durable fork before object upload, divergent migrations, ancestor deletion, compaction and crash recovery."
    mode = "pipeline"
    steps = [
        "Create items(id bigint primary key, label text not null), an index on label and rows (1,'base'), (2,'keep') on main. Pause object upload before committing the rows.",
        "Fork trial from main at that version. Check that the request completes without upload or a full copy. Save the base and branch versions.",
        "On main change row 1 to 'parent' and add parent_only. On trial delete row 1, add child_only and change row 2 to 'child'.",
        "Pin trial as a named snapshot and fork leaf from trial. Compare main and leaf from their pinned base. Verify the two sets of net row and schema changes.",
        "Drop trial, restore its snapshot into restored and release the named snapshot. Before dropping restored, require only (2,'child'), child_only present, parent_only absent and identical results by index and full scan. Write to restored and confirm main and leaf are untouched.",
        "Drop restored. Expire the ordinary time window. Run compaction, checkpoint and GC. Repeat with TTL retirement.",
        "Force process exit and recover with surviving WAL. On main expect (1,'parent'), (2,'keep') and only parent_only as the added column. On leaf expect only (2,'child') and only child_only as the added column. Check catalog and both scan plans.",
        "Repeat in S3 profiles after upload resumes and a complete external restore point is published. Clear caches, restore into a fresh isolated directory at that point and repeat the assertions."
    ]
    satisfies = [ref.requirement("branch_history"), ref.requirement("shared_storage"), ref.requirement("fork_visibility")]
    preserves = [ref.invariant("historical_views"), ref.invariant("reachable_history"), ref.invariant("index_equivalence"), ref.invariant("branch_cut")]
}

ael.Flow("isolation_cases") {
    title = "Transaction acceptance schedules"
    statement = "Compare supported SQL with independent PostgreSQL sessions using synchronization barriers and fixed inputs."
    mode = "pipeline"
    steps = [
        "Hold a reader mid-scan across a two-row commit. Require a consistent original view, then the new pair in the next READ COMMITTED statement. Repeat with abort.",
        "Read 10 in a SERIALIZABLE transaction. Commit a concurrent change to 20. Require 10 on a repeated ordinary read and 40001 on SELECT FOR UPDATE of that changed row. A new live transaction reads 20.",
        "Compare a scan of keys 1 and 2 with a descending index. Either key is legal for LIMIT 1 alone. ORDER BY key ASC LIMIT 1 must select 1 on both plans.",
        "Allocate 1 from an existing identity sequence, fork while the insert is tentative, then abort the insert. Expect an empty table and next value 2 on both branches. A read-only allocation on a persistent sequence fails with 25006.",
        "Race two updates and SELECT FOR UPDATE with a predicate changed by a waiting writer's predecessor. Compare blocking, deletion, rollback and recheck outcomes. Induce a lock cycle and verify victim cleanup.",
        "Roll back DDL and row changes together, recover from a duplicate with SAVEPOINT, and race foreign key deletion with insertion. Compare rows, metadata and SQLSTATE.",
        "At SERIALIZABLE let two transactions observe two on-call users, then each remove a different one if both are present. Never allow both removals to commit. Repeat with range phantoms and retry a 40001 from the beginning.",
        "Compare RLS visibility and rejected writes for distinct roles before and after privilege changes and pooled connection reuse."
    ]
    satisfies = [ref.requirement("read_committed"), ref.requirement("serializable"), ref.requirement("sql_surface")]
    preserves = [ref.invariant("statement_view"), ref.invariant("atomic_batch"), ref.invariant("serial_execution"), ref.invariant("lock_compatibility")]
}

ael.Flow("workspace_cases") {
    title = "Agent lifecycle acceptance"
    statement = "Exercise authorization, idempotency, time travel and wake-up against actual API, CLI and SQL entry points."
    mode = "pipeline"
    steps = [
        "As the administrator grant an agent connect, read and write on trial with a matching SQL role. Issue a short-lived credential, update trial and deny the same credential on main. Revoke the grant and reject further writes on the existing session.",
        "Use two tenants with the same database and branch names. Lose a committed fork response, restart or change leader, then retry twice. Require one identity and one history entry. Change the payload and require conflict.",
        "Reject a duplicate branch name, free the name and replay the same request. Require the recorded conflict. Lose a CLI drop before delivery and recreate that name. Retrying the drop must not touch the new ID.",
        "Authorize a named snapshot separately, retire its source and read the snapshot successfully. Release it during a scan. Finish that scan and reject the following statement.",
        "Hold an active transaction past the idle interval. Verify it survives. Release it, observe suspension, then race two new connections with revocation, branch expiry and recreation under the same name.",
        "Require one authoritative resume. Reject stale credentials and late commits, keep the new branch untouched, and deny cross-tenant reads including lists, diffs, cursors and historical views.",
        "Resolve before, at and after a retained commit by time and version. Race a pinned read with GC. Reject expired cuts while preserving acquired pins and test diff pagination during concurrent edits."
    ]
    satisfies = [ref.requirement("agent_branches"), ref.requirement("branch_history")]
    preserves = [ref.invariant("request_identity"), ref.invariant("scope_binding"), ref.invariant("safe_wake"), ref.invariant("historical_views")]
}

ael.Flow("durability_cases") {
    title = "Recovery acceptance matrix"
    statement = "Exercise real processes and independent storage directories in all three profiles, retaining client histories and durable positions."
    mode = "pipeline"
    steps = [
        "Interrupt writes before sync, after sync, after publication and after success. Resolve unknown responses against the committed prefix. Check acknowledged history, torn tails, failed sync, repeated replay and corrupt committed records.",
        "In S3 profiles interrupt individual uploads and publication. Remove a required archived block and require explicit restore failure. Recover from the last complete reported point after loss of local media. Do not assume unarchived commits survive that loss.",
        "In HA partition the leader away from two replicas. Check that only the majority can progress, including fresh reads. Replace the leader, rejoin the old node, then remove quorum and verify no success until recovery.",
        "Compare single-key histories with a real-time register oracle. Verify multi-row batches, branch catalog, grants, deduplication and index state separately against the committed trace."
    ]
    satisfies = [ref.requirement("recover_committed_prefix"), ref.requirement("self_host")]
    preserves = [ref.invariant("durable_before_ack"), ref.invariant("register_order"), ref.invariant("replicated_prefix"), ref.invariant("restorable_root"), ref.invariant("safe_wake"), ref.invariant("local_replay_prefix")]
}

ael.Flow("phase_one_acceptance") {
    title = "Phase 1 acceptance"
    statement = "Require reproducible installation, client workflows, transaction schedules, branching, authorization, archival recovery and replicated failover before declaring Phase 1 complete."
    mode = "pipeline"
    steps = [
        ref.flow("before_implementation"),
        ref.flow("preflight_cases"), ref.flow("retained_index_cases"), ref.flow("decision_recovery_cases"),
        ref.flow("archive_gc_cases"), ref.flow("logical_meter_cases"), ref.flow("fork_recovery_cases"), ref.flow("authority_retry_cases"),
        ref.flow("blood_reference"),
        "Build the Blood product from a pinned toolchain on clean Linux. Start a local store without a managed service. Check local psql, branch creation, isolated writes and restart.",
        ref.flow("pg_reference"), ref.flow("orm_reference"), ref.flow("expression_cases"), ref.flow("contention_cases"), ref.flow("portal_cases"),
        ref.flow("ddl_cut_acceptance"), ref.flow("client_matrix"), ref.flow("isolation_cases"), ref.flow("retained_fork_recovery"),
        ref.flow("record_cases"), ref.flow("archive_interruption_cases"), ref.flow("key_order_cases"), ref.flow("branch_oracle_cases"),
        ref.flow("replicated_quorum_cases"), ref.flow("query_oracles"), ref.flow("transfer_cases"),
        ref.flow("review_cases"), ref.flow("workspace_protection_cases"), ref.flow("simulation_cases"), ref.flow("independent_checks"), ref.flow("evidence_cases"),
        ref.flow("workspace_cases"), ref.flow("agent_pressure_cases"), ref.flow("fork_order_cases"), ref.flow("local_recovery_cases"), ref.flow("durability_cases"),
        "Record the candidate revision, exact inputs and environments, failures and limitations per workflow. A skipped case, mock-only result or missing candidate is not a pass."
    ]
    satisfies = [ref.requirement("phase_one")]
    preserves = [ref.invariant("evidence_integrity")]
}
