import ael
import ael.ref
import ael.impl

ael.Requirement("reviewed_work") {
    title = "Review and accept a bounded agent change"
    statement = "Give an agent an isolated workspace and a shared change budget. Preview the complete effect on an authorized target branch, test it and require explicit approval to publish it."
    description = "All management mutations below use the scoped /v1/databases/{database} API, immutable identities, current authorization, request_id, recorded terminal outcomes and JSON CLI rules of control.request. Never replay agent SQL on the target. Ordinary authorized application SQL on protected branches does not require a review."
}

ael.Invariant("exact_review") {
    title = "Only the approved result can become visible"
    statement = "One decision publishes all and only the reviewed target effects once, or none. A different source or target identity or head, a cross-scope transfer, invalid authority, expired review, failed check, conflict or masked origin cannot publish."
    scope = [ref.component("control"), ref.component("branches"), ref.component("commit")]
}

ael.Operation(ref.component("control"), "preview") {
    title = "Preview a branch against an authorized target"
    interface = ref.interface("branch_api")
    statement = "POST /reviews with source_branch_id and target_branch_id or zerolith review create SOURCE --into TARGET [--checks FILE] materializes an immutable proposal without altering either branch."
    description = "An approval makes its source version common history of both branches, and further approvals carry it on. The latest common cut is therefore the newest approved source version or fork that both heads contain. Compare a later review only from there, for existing and newly created tables alike. If approvals crossed and left several latest common cuts, merge them first. Follow creation provenance through every approval to the original creation. A relation created after the fork corresponds to another only if approval provenance names the same original creation. For independent creations skip only an identical complete definition and contents, otherwise block. Retain these cuts while two views can need them, beyond the ordinary history window. The report also shows the primary key of every row conflict and the lock mode required per table. Its state field alone changes from open to approved or closed. Keep both terminal reports readable until the deadline, then return 410."
    pre = [
        "Require a database administrator with complete current access to the retained common base and both views. A branch grant alone never admits review or approval.",
        "Resolve distinct live source and target IDs in one database and protection scope. Allow any authorized destination including main or another protected branch. Reject masked origins on either side, unrelated histories and cross-customer proposals even with administrator rights."
    ]
    post = [
        "Bind DatabaseId and protection scope. Pin the latest common cut, immutable branch IDs and both exact heads. Keep review metadata outside both heads. Bind the ordered checks, policy versions, SQL execution identity, candidate effects and applicable budget identity to review_id. GET /reviews/{id} or review show ID returns the frozen report under current rights. Do not refresh a stale report in place.",
        "Compare by stable table and primary key identity. Apply only source changes relative to the base to a private view of the current target. Preserve target-only changes. Skip identical final values. Report differing edits to the same key, edit versus deletion, colliding insertions and incompatible schema dependencies as blocking conflicts. Treat key moves as deletion plus insertion. Reject a changed table without an unambiguous key. Never guess correspondence by name.",
        "Include compatible schema changes in dependency order. Show before and after schema, affected keys, counts per operation and table, dropped data, rewrites, lock requirements and all indirect effects including foreign key actions. Compute counts and bytes on the target, including target-only rows affected by cascades. Return blocking diagnostics for unresolved constraints, schema conflicts, unmodelled side effects or incomplete estimates. An incomplete page never stands for the complete report.",
        "Never copy branch sequence counters. Show and separately approve any required transactional advancement of a supported ascending identity on the target, fencing cached ranges. Never rewind it. Block if collision freedom cannot be established. A preview consumes no real sequence values.",
        "Validate immediate and deferred constraints, then evaluate ordered checks against the complete target candidate. Each must be a single side-effect-free deterministic SELECT returning exactly one boolean column and one row equal to TRUE. Reject NULL, false, zero or extra rows or columns, errors, timeout, writes including CTEs, volatile or external dependencies and unknown functions. Fix role, namespace, types and session settings. Include administrator-required checks even when the caller supplies none.",
        "Return ready, blocked or empty, immutable versions, all warnings and check outcomes. Keep report and pins through an explicit deadline no later than the earliest of 24 hours after creation and either branch deadline. A closed, expired or consumed review admits no new application. Release its pins after the last reader. DELETE /reviews/{id} or review close ID closes without changing either branch."
    ]
    preserves = [ref.invariant("protected_scope"), ref.invariant("exact_review"), ref.invariant("reachable_history"), ref.invariant("scope_binding")]
}

ael.Operation(ref.component("control"), "approve") {
    title = "Approve and publish a frozen proposal"
    interface = ref.interface("branch_api")
    statement = "POST /reviews/{id}/approve or zerolith review approve ID --source-version S --target-version T [--allow-identity-advance] explicitly approves one ready review and publishes it in one transaction."
    pre = ["Bind approval to the report ID and both reviewed versions (source_version and target_version). Require the currently authenticated database administrator with full review access and target SQL privileges. Never grant approval by creating, inspecting or validating a proposal. If the report advances any identity, require allow_identity_advance=true via the explicit CLI flag or API field. Absent or false means 409 identity_consent_required with no changes. Consent applies only to the exact listed adjustments."]
    post = [
        "Under one serialized commit decision recheck the database, original live IDs, same protection scope, unmasked lineage, both heads including intervening edits reverted to identical values, current rights on both endpoints and the base, deadlines, policy and budget. Revalidate all checks and constraints on the exact proposed result. Never auto-rebase, pick a winner, drop a failed check or hold a target lock while awaiting human approval.",
        "Atomically publish target schema, rows, indexes, sequence adjustments, budget charge, approval identity, source provenance, consumed review and management outcome with one target version. Preserve the source. Concurrent approvals under different request IDs have at most one winner. Authorized identical retries return the recorded result even after consumption or subsequent review expiry. Recheck current result access independently from eligibility to apply the proposal. Response loss is not permission to apply again.",
        "On failure leave the target unchanged and release provisional resources. Report 409 stale_review on either identity, head or policy change, conflict for blocked, empty or consumed reviews, 410 for expired reports, and the existing authorization or availability errors. A stale proposal requires a new review and explicit approval."
    ]
    preserves = [ref.invariant("protected_scope"), ref.invariant("exact_review"), ref.invariant("request_identity"), ref.invariant("durable_before_ack")]
}

ael.Invariant("bounded_work") {
    title = "Shared agent budget"
    statement = "For each configured dimension, charged work plus all outstanding reservations never exceeds the limit across concurrent sessions, branches, rolls of credentials, run labels, retries and recovery."
    scope = [ref.component("control"), ref.component("transactions"), ref.component("commit")]
}

ael.Operation(ref.component("control"), "budget") {
    title = "Assign and account for change limits"
    interface = ref.interface("branch_api")
    statement = "PUT /budgets/{principal} or zerolith budget set PRINCIPAL sets optional nonnegative rows, write_bytes and execution_ms limits for an authenticated principal within one database. GET or budget show exposes limits, spent and reserved totals."
    description = "Read the current execution limit at each check, including for a request already waiting. Never refuse a client discarding its transaction or savepoint after exhaustion. Persist time grants outside database versions and wall time, so a wall clock step neither corrupts nor aborts elapsed-time metering that is already active. A new transaction still requires a monotonic commit clock and fails with 57P01 while the clock is behind. Consecutive requests can share one durable grant."
    pre = ["Only the database administrator assigns limits. No policy means unrestricted by this facility. Zero means no use of that dimension. Preserve spent counters on edits, reject a reduction below spent plus reserved. Only explicit administrative renewal with no outstanding work starts a fresh budget identity."]
    post = [
        "Charge every applied logical row mutation including equal-value updates, repeated changes, COPY, data-changing CTEs, referential actions and affected rows of bulk DDL. Skipped conflicts and unmatched rows cost zero. Do not change PostgreSQL command tags. A key change costs one update with both keys. Reject unmeterable destructive actions before effect.",
        "Count uncompressed logical write bytes using the versioned canonical record before physical splitting, one operation tag, stable object identity, length-framed key or row identity, changed key if any and complete resulting tuple with type and NULL framing. Deletions omit the new tuple. Include catalog and sequence records. Exclude indexes, replicas, WAL framing and compaction. Freeze byte vectors per encoding revision before enabling budgets.",
        "Reserve every required row and byte increment together before applying work, including work that streams. On exhaustion raise 53400 and abort the statement with ordinary transaction error semantics. ROLLBACK TO frees just discarded reservations, RELEASE transfers them to the parent. At commit validate scope and atomically convert reservations into spent counters with the changes. Independently durable sequence allocations are charged independently. Charge publication on the destination branch to the approving principal for the target work, separately from source edits.",
        "Meter monotonic elapsed execution per active request in started milliseconds, including waits after dispatch. Exclude idle sessions and queue time before dispatch. Concurrent requests add. Reserve before consuming each slice and stop work on exhaustion. Spent time is never refunded on abort. Fence any unreturned time grant on crash and count outstanding granted milliseconds as spent exactly once. An independent resource stop or cancellation may interrupt a fetch even when mere expiry would allow completion.",
        "Resolve in-doubt transactions before releasing their reservations. Reconnection, savepoints, lost replies, failover and replay cannot recreate spent capacity. Keep accounting separate from branch TTL, physical disk limits and capacity reserved for protected branches and recovery."
    ]
    preserves = [ref.invariant("bounded_work"), ref.invariant("scope_binding")]
}

ael.Flow("review_cases") {
    title = "Accept only the reviewed change"
    statement = "Exercise proposal creation, denial, competing approvals, retry after a lost response, and budget exhaustion through actual SQL, API and CLI."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("control").operation("approve")) { action = "Race two approvals for one frozen report. Require one publication, one charge and no additional effect on replay. Cut power before sync. For every acknowledged approval require the exact durable outcome on restart." },
        ael.Step(ref.component("control").operation("preview")) { action = "Update a reviewed head and restore its original value. Reject approval of the original report as stale. Pin both endpoints during GC and refuse a caller lacking read rights on either." },
        "Fork two rows. Independently edit distinct rows on main and trial, require both values in the candidate. Reject divergent edits on one row. Add a new referencing child on main after the fork and require its cascade deletion in the reviewed effects and charge. Repeat with a restricted reference and with a duplicate unique key.",
        "Create a table, an index and rows on trial. Approve trial into staging, then staging into main. Require one original creation on every branch and empty reviews on every route. Edit and delete approved rows and add columns twice on the source, then remove a row and an index on the target. Propose only the later source changes and never restore what the target removed. Cross the approvals, retire trial, pass the history window at a checkpoint and restart. Require the same comparison.",
        "Exhaust the time budget inside an explicit transaction. Refuse COMMIT while it is healthy. Accept COMMIT, END, ROLLBACK and ROLLBACK TO once it has failed, over both query protocols. Block Parse, Bind and Describe on a table lock and require the wait to be charged and stopped at the limit.",
        "Try false, NULL, empty, two rows, a modifying CTE and a successful check. Race approval with a changed head restored to its old value, name reuse, revocation, expiry, policy changes and duplicate approvals. Require separate consent for an advancing identity, then retry after publication with the review expired and result access intact. Revoke result access and refuse further disclosure. Crash before and after publication. Check main, audit, quota and retry outcomes together.",
        "Give two sessions one shared remaining row. Permit one reservation, release on abort and retry the other. Repeat at byte limit minus one, equal and plus one. Include COPY, SAVEPOINT, cascade, no-op updates, sequence gaps, execution timeout and restart with outstanding reservations."
    ]
    satisfies = [ref.requirement("reviewed_work")]
    preserves = [ref.invariant("exact_review"), ref.invariant("bounded_work"), ref.invariant("durable_before_ack"), ref.invariant("reachable_history"), ref.invariant("scope_binding")]
}

impl.Bind(ref.flow("review_cases")) {
    verified_by = [
        impl.file("formal/agent_work_process.py", purpose = "Race approvals and SQL reservations over the local server, check CLI reports, repeated and chained reviews after approval and terminal states, and recover the recorded decisions. Follow CASCADE, SET NULL and SET DEFAULT into rows that only the target contains, charge them, and block RESTRICT, NO ACTION, unique, foreign key and CHECK violations. Require consent for an identity advance and never move a position back.")
    ]
}

impl.Bind(ref.invariant("exact_review")) {
    verified_by = [
        impl.file("formal/agent_work_process.py", purpose = "Exercise local SQL and administrator operations against a release server across SIGKILL."),
        impl.file("pkg/branches/decision_tests.blood", purpose = "Check approval, attribution and budget charges through checkpoint and repeated recovery. Cut power before and after the approval sync and require target contents, receipt, charge and review consumption together."),
        impl.file("pkg/branches/ancestry_tests.blood", purpose = "Resolve the latest common cuts through chained and crossed approvals, and retain them past the history window, a retired source and repeated recovery only while two branches need them."),
        impl.file("formal/approval.py", purpose = "Apply exactly once and only if both endpoints still match the reviewed versions."),
        impl.file("formal/Changes.lean", purpose = "Prove the per-key three-way comparison rules for comparable optional values."),
        impl.file("formal/Review.tla", purpose = "Race two approvals against head changes, invalidation and reply loss for one ready report."),
        impl.file("formal/Review.cfg", purpose = "Check freshness, at most one effect, replay and enabled approvals."),
        impl.file("formal/postgres/review.py", purpose = "Observe cascade, restriction, sequence collision and the shapes of SQL check results on PostgreSQL.")
    ]
    unverified = [impl.Gap { reason = "Exercise general boolean SELECT expressions as checks, standalone sequence changes, table and column removal, column type changes, privilege and policy changes and distributed approval fencing." }]
}

impl.Bind(ref.invariant("bounded_work")) {
    verified_by = [
        impl.file("formal/ha_server.py", purpose = "Charge one restricted row change once across promotion and S3 restore."),
        impl.file("formal/single_server.py", purpose = "On a full disk refuse new execution time with 53100, allow ROLLBACK and keep the server available for the retry."),
        impl.file("formal/agent_work_process.py", purpose = "Exercise local SQL and administrator operations against a release server across SIGKILL."),
        impl.file("formal/logical_meter.py", purpose = "Keep consumed plus reserved work within both limits."),
        impl.file("formal/Changes.lean", purpose = "Prove conservation of a charged dimension on transfer and release."),
        impl.file("formal/Budget.tla", purpose = "Interleave two distinct reservations, release, expiry and publication with row limits 0..2 and byte limits 0..3."),
        impl.file("pkg/executor/logical_cost_tests.blood", purpose = "Match SQL DML costs to fixed v2 record vectors and retain only live changes at transaction boundaries."),
        impl.file("formal/WorkReservation.tla", purpose = "Interleave two sessions, a retried suffix and uncertain publication with row limits 0..3 and byte limits 0..5."),
        impl.file("formal/WorkReservation.cfg", purpose = "Check both counters against surviving prefixes and terminal outcomes."),
        impl.file("pkg/executor/work_budget_tests.blood", purpose = "Verify atomic row and byte reservations on SQL DML for a shared engine-local principal."),
        impl.file("pkg/executor/stored_types_tests.blood", purpose = "Reserve every row that MERGE and a data-modifying CTE would change and release it on rollback."),
        impl.file("pkg/executor/work_recovery_tests.blood", purpose = "Recover DML charges with their writes across restart, checkpoint and unknown outcomes."),
        impl.file("pkg/branches/work_recovery_tests.blood", purpose = "Reject truncated charged edits, duplicate checkpoint principals and counter overflow during replay."),
        impl.file("pkg/executor/catalog_budget_tests.blood", purpose = "Verify zero-row byte charges for table and index definitions, rollback and publication."),
        impl.file("pkg/transactions/time_budget_tests.blood", purpose = "Share durable time grants across requests, observe live limits, settle idle grants and recover outstanding ones once without consuming versions. On a full disk refuse a new grant but charge an overrun."),
        impl.file("pkg/branches/work_time_tests.blood", purpose = "Recover execution totals from WAL and checkpoint without versions or clock changes and reject damaged records."),
        impl.file("formal/postgres/offset_clock.c", purpose = "Shift only the tested server's wall clock during metered waits, leaving monotonic time and the host clock alone."),
        impl.file("pkg/transactions/sequence_budget_tests.blood", purpose = "Check independent shared counter charges across retries, rollback and refusal."),
        impl.file("pkg/executor/catalog_recovery_tests.blood", purpose = "Recover the table definition and the OID cost of a refused index exactly once."),
        impl.file("formal/Budget.cfg", purpose = "Reject overcommit, false refusal, lost charges and post-expiry commit.")
    ]
    unverified = [impl.Gap { reason = "Verify mid-statement CPU preemption, policy renewal, failover of reservations and elapsed time, bulk changes and catalog operations beyond CREATE TABLE, ADD COLUMN, CREATE INDEX and DROP INDEX." }]
}
