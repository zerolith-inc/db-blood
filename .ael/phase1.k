import ael
import ael.ref
import ael.impl

ael.Requirement("phase_one") {
    title = "Phase 1 release scope"
    statement = "Ship a standalone self-hosted relational database for PostgreSQL applications, protected customer branches and isolated agent workspaces."
    description = "Publish the source of Zerolith DB under the Functional Source License (FSL-1.1-ALv2). All acceptance flows are required. Automatic idle suspension is an optional capability. Test sleep-specific product transitions when offered and record capability absence explicitly otherwise. Always execute the reference schedules and the equivalent restart and failover checks. A successful local demo establishes only that scenario. Fleet-wide schema rollout, advanced merge, graph, hybrid search, typed SDK, managed hosting, distributed SQL and HTAP are later work."
}

ael.Decision("verification_first") {
    title = "Verify before implementing"
    statement = "Specify the observable outcome, review the oracle and demonstrate a counterexample before changing product behavior."
    rationale = "Keep independent evidence reusable across languages and prevent the implementation from redefining a passing result."
    governs = [ref.requirement("phase_one")]
    description = "Use Lean for pure laws, TLA+ for ordering, PostgreSQL 18 for SQL, Blood verification for the current product and seeded simulation for failures. Keep Rust comparison evidence scoped to its fixtures. Require separate product evidence for the Rust successor. Preserve minimized failures, versions, seeds and schedules. Bind verifiers only for behavior they actually exercise."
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
    governs = [ref.decision("blood_engine"), ref.decision("next_engine")]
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
        ael.Step(ref.component("transactions").operation("allocate")) { action = "Allocate from an existing sequence then roll back. Require the next allocation to advance. On the candidate fork before the next allocation. Check that advancing the parent leaves the child's captured sequence state unchanged." },
        ael.Step(ref.component("transactions").operation("begin")) { action = "Start repeatable read before another connection commits. Take the first snapshot afterwards and require the committed change." },
        ael.Step(ref.component("transactions").operation("commit")) { action = "Commit two row changes and read from another session. Never expose only one change from the batch." },
        ael.Step(ref.component("transactions").operation("ddl_visibility")) { action = "Fix a repeatable read snapshot then rewrite an unread table. Compare catalog, relation descriptor and row visibility separately. On the candidate pin the pre-rewrite cut. Require its original rows and types even when the live repeatable read sees an empty table." },
        ael.Step(ref.component("transactions").operation("isolation")) { action = "Update between two reads. Require a new statement snapshot at read committed and the original snapshot at repeatable read." },
        ael.Step(ref.component("transactions").operation("modify")) { action = "Change a waiting update target so its predicate no longer matches. Require zero affected rows at read committed." },
        ael.Step(ref.component("transactions").operation("predicate_conflicts")) { action = "Let two serializable writers observe an empty predicate then insert distinct keys into it. Require a serialization failure." },
        ael.Step(ref.component("transactions").operation("recheck")) { action = "Commit a conflicting row change while a writer waits. Re-evaluate the candidate under the selected isolation level." },
        ael.Step(ref.component("transactions").operation("rollback")) { action = "Write a row and take a lock, then roll back. Require no visible row and release of the lock." },
        ael.Step(ref.component("transactions").operation("savepoint")) { action = "Fail a statement after a savepoint, roll back to it twice and require the earlier changes to survive." },
        "Use Simple and extended queries to shadow a savepoint, fail inside it, restore the parent setting and recover twice. RELEASE exposes the older boundary. Compare 25P01 outside a block, 3B001 for missing names, 25P02 for blocked work and ROLLBACK for an unrecovered COMMIT. Check row and DDL visibility, lock retention after RELEASE and cleanup on disconnect.",
        ael.Step(ref.component("transactions").operation("select")) { action = "Read after an uncommitted private write. Return the private row only to the writer." },
        "Hold a reader mid-scan across a two-row commit. Require a consistent original view, then the new pair in the next READ COMMITTED statement. Repeat with abort.",
        "Read 10 in a SERIALIZABLE transaction. Commit a concurrent change to 20. Require 10 on a repeated ordinary read and 40001 on SELECT FOR UPDATE of that changed row. A new live transaction reads 20.",
        "Compare a scan of keys 1 and 2 with a descending index. Either key is legal for LIMIT 1 alone. ORDER BY key ASC LIMIT 1 must select 1 on both plans.",
        "On a SERIAL primary key keep allocated values through a failed row, rollback and savepoint recovery. Consume only the attempted prefix of a failed batch. Retry a wait on the second row without reallocating. Roll back a new table with its private sequence, retain advances when only a later savepoint rolls back, and observe the committed rows and next unused value after reopening.",
        "Allocate 1 from an existing identity sequence, fork while the insert is tentative, then abort the insert. Expect an empty table and next value 2 on both branches. A read-only allocation on a persistent sequence fails with 25006.",
        "Project unqualified column names and stars in target order, preserving duplicates, NULLs and source attribute numbers. Compare Simple Query, statement and portal descriptors, per-result formats and DataRows with PostgreSQL. Resolve targets before predicates, allow ordering by an omitted column and keep explicit projections usable after unrelated ADD COLUMN.",
        "Resolve ordinary SELECT predicates and ordering at the live or retained catalog cut across ALTER TABLE. Compare system attribute diagnostics and error positions with PostgreSQL. Check tableoid equality against each table's regclass OID, NULL rejection and ties within one relation.",
        "On a historical table compare DML and locking reads with PostgreSQL 18 read-only diagnostics. Resolve WHERE and ORDER BY with the pinned columns and system types, then OF names in order. A qualified lock target fails with 42601 at its start. Preserve type, operator and literal errors before 25006 without scanning or writing rows.",
        "Resolve a table name as the whole row only when no column shadows it. On historical connections recheck the pinned identity even after a read-only violation. Retiring a branch or releasing a snapshot must stop the next read before a failed-transaction diagnostic.",
        "Race two updates and SELECT FOR UPDATE with a predicate changed by a waiting writer's predecessor. Compare blocking, deletion, rollback and recheck outcomes. Induce a lock cycle and verify victim cleanup.",
        "Roll back DDL and row changes together, recover from a duplicate with SAVEPOINT, and race foreign key deletion with insertion. Compare rows, metadata and SQLSTATE.",
        "At SERIALIZABLE let two transactions observe two on-call users, then each remove a different one if both are present. Never allow both removals to commit. Repeat with range phantoms and retry a 40001 from the beginning.",
        "Compare RLS visibility and rejected writes for distinct roles before and after privilege changes and pooled connection reuse."
    ]
    satisfies = [ref.requirement("read_committed"), ref.requirement("serializable"), ref.requirement("sql_surface")]
    preserves = [ref.invariant("statement_view"), ref.invariant("atomic_batch"), ref.invariant("serial_execution"), ref.invariant("lock_compatibility"), ref.invariant("branch_cut"), ref.invariant("historical_views")]
}

ael.Flow("workspace_cases") {
    title = "Agent lifecycle acceptance"
    statement = "Exercise authorization, idempotency, time travel, restart and any supported idle wake through actual API, CLI and SQL entry points."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("postgres").operation("session")) { action = "Retire a bound branch and reuse its name. Refuse to redirect existing prepared statements to the replacement." },
        ael.Step(ref.component("control").operation("access")) { action = "Grant trial only. Check trial admission, refuse main and revoke the grant before another request." },
        "Persist the operator's principal, typed grant, SQL role, rights and optional run and expiry. Check all requested rights on the same live identity. Revoke by immutable grant ID. After clock rollback, restart or name reuse, retry the original request without reviving permission.",
        ael.Step(ref.component("control").operation("audit")) { action = "Commit one edit and roll another back. Require the committed record to identify the immutable target, principal and version without a committed edit for the rollback." },
        "As the local administrator read scoped GET /history and CLI history. Return committed activity in ascending database version through the initial cut. Intersect optional branch_id (branch targets only, including retired IDs), exact agent_id and run_id, and inclusive from_version and to_version. Distinguish system expiry from authenticated users.",
        "Append a write between pages. Bind each opaque cursor to the caller, database, cut, filters and positive limit. Recheck current permission on every page and retry. Refuse an expired cursor or a continuation whose next event has left retention with 410. After restart require a fresh scan, with committed records intact and no failed or disconnected transaction.",
        "Read activity beyond the last committed version just after retention expires. Even an empty page must preserve expiry across restart and clock rollback. A malformed or unauthorized request does not select history.",
        "In one authenticated session change application_name across rollback, a duplicate key error and commit. Restore the prior name on rollback and error, keep the committed name and record only the successful write under the authenticated principal. Never use the setting as principal, agent or run.",
        "On one database, interleave a multi-statement SQL write with a managed fork. Check one attributed write at commit, the resolved source cut, and no activity for rollback, read-only work, rejected requests, internal allocation or checkpoint. Never infer a missing actor from surviving rows.",
        "Lose a durable reply, recover, retry as another run of the same principal, expire the branch and reuse its name. Keep the original actor, immutable IDs and database order through checkpoint and repeated recovery. Page strictly after the last position. Include age 86400 seconds, exclude age 86401 and prevent clock rollback from reopening expired activity.",
        "As the local database operator create A and B from the same explicitly approved main version across a later edit. Resolve sibling-local paths, including A/staging, B/staging and A/team/staging, independently of copy ancestry. Never attach children or retries to a reused parent path. Deny cross-scope forks, restores and diffs.",
        "Check template and ordinary creation receipts before and after protection changes, retirement, name reuse and restart. Preserve the initial protected bit, immutable IDs and source cut. Require 409 on protected drop or TTL, protection with a live deadline, or unprotecting main. Check ordinary SQL, scoped snapshot names, protection events and stable history.",
        "Return the immutable protection scope with each activity, including SQL and management activity for retired targets after path reuse.",
        ael.Step(ref.component("control").operation("command")) { action = "Lose the CLI drop response and reuse the branch name. Require retry to address the original immutable target." },
        "Check source_id on CLI and API creation receipts. Use the selected branch for a fork, template or pin and the selected snapshot for a restore. Preserve it independently of parent_id, source_cut and the new id across restart and name reuse.",
        "For branch create LEAF --parent-id N require --from id:ID or --snapshot ID. Bind both immutable IDs before sending. Reject mixed paths, named sources and templates. Never resolve a named parent for an explicit request ID without a matching journal entry.",
        "With a fresh journal refuse a nested path and explicit request ID. Supply the leaf, parent ID and source ID to create the branch. After replacing both named branches and restarting, replay the fork and snapshot restore with and without the journal. Reject changed IDs and verify one committed event per request.",
        "Run a JSON drop without a configured socket and a create with zero TTL. Reject invalid arguments or missing operator socket configuration before dispatch with exit 2. With --json return one invalid result with fix_request and any unambiguous, valid request ID. A leading hyphen requires --request-id=VALUE. Omit absent, empty or repeated IDs and ignore options after --. Distinguish these failures from a failed connection.",
        ael.Step(ref.component("control").operation("credential")) { action = "Issue a trial credential and let it expire. Reject a new statement and refuse using it for another branch." },
        ael.Step(ref.component("control").operation("inspect")) { action = "List branches as a restricted principal. Omit unauthorized branches and refuse their history and diffs." },
        "List visible branches and snapshots in increasing immutable ID order. Limit each JSON body to 64 MiB including escapes and framing. Return an opaque cursor only when more entries remain. Repeat the same optional positive limit and endpoint with the cursor. Bind each scan to the database, caller and version. Refuse a stale continuation with 410 after a version change, loss of visibility through expiry, timeout, eviction or restart.",
        "Observe branch deadlines at authorized database dispatch for lists, activity and diffs, even on malformed requests or rejected cursors. After restart and clock rollback keep expired branches hidden without a version change. Resuming a pinned diff alone does not advance ordinary history.",
        "Traverse all branch and snapshot pages before displaying one complete list or resolving names. On any failed page propagate the error without displaying a prefix or submitting a mutation.",
        "List escaped 255-byte names on both endpoints across the 64 MiB HTTP boundary. Compare each complete traversal with the visible ID order, retry page requests, and reject a changed limit, namespace, operator or stale version. Resolve nested branch paths and snapshot names across pages in the CLI. Discard a partial list on failure.",
        ael.Step(ref.component("control").operation("manage")) { action = "Expire trial while a reader is pinned. Finish that read, refuse new work on the retired ID and permit fresh name reuse." },
        "Keep the fixture customer ID in the calling application. Persist its mapping to the returned database and protected root there. Require no tenant field, tenant endpoint or managed account. Run the equal-name scenario both in separate stores and as A/staging and B/staging in one database.",
        ael.Step(ref.component("control").operation("provision")) { action = "Bootstrap one empty directory and reopen it. Preserve the initial database and main IDs. Require the application fixture to retain its customer mapping separately. Reject duplicate names, branch-only provisioning, loopback without operator authorization, main expiry and main deletion." },
        ael.Step(ref.component("control").operation("request")) { action = "Replay the same ID after a recorded name conflict and name release. Return the conflict again without creating a branch." },
        "GET /diff requires immutable left and right IDs. Independently allow left_version or left_at and right_version or right_at (seconds), otherwise use each head. A positive limit counts whole changes across left then right. Always fit the 64 MiB local JSON response limit. If the next change cannot fit on its own page, return 413 too_large without skipping it.",
        "Return an opaque cursor only when more changes remain. Repeat the original IDs, selectors and limit with cursor. Pin the base and both endpoints, recheck both live IDs and the operator context on every fetch and preserve retries, including the last page. Local cursors expire on restart, timeout or bounded eviction.",
        "branch diff LEFT RIGHT accepts independent --left-version or --left-at and --right-version or --right-at, --limit and --cursor with the same semantics as GET /diff.",
        "Compare the divergent SQL fixture through scoped GET /diff and branch diff. Mix a version and a time in either order, advance both branches during pagination, and retry intermediate and final pages. Require the original cuts and exactly the original left then right changes. Reject changed targets, filters, principal or database and deny the next page after branch retirement.",
        "With no limit, split six changes whose JSON strings each occupy 12 MiB into five and one under the 64 MiB response cap. Return 413 for one indivisible change over the cap. Reject an evicted or expired cursor and release the comparison readers.",
        "For local HTTP, keep the JSON request limit at 1 MiB and the request line plus headers at 16 KiB, excluding only the scoped GET /requests/{id} ID segment. Allow up to 3 MiB for that percent-encoded segment so every accepted mutation ID can be queried.",
        "Fork with a 17000-byte ASCII request ID and with an ID that exceeds 16 KiB only after percent encoding. For each, require the same receipt on retry, CLI request show and scoped HTTP GET.",
        "Expose recorded operator database creation and import outcomes, including terminal conflicts, at GET /v1/requests/{id}. Have CLI request show REQUEST_ID query the current database first, fall back to GET /v1/requests/{id} on 404 while preserving recorded database rejections, and accept --operator to query the operator directly even when both scopes share an ID.",
        "As the operator run database create NAME and POST /v1/databases. Publish an independent empty database with a protected main and its receipt together. Share names and request IDs with imports. Recover creation and name conflicts through GET /v1/requests/{id} and request show REQUEST_ID --operator after restart.",
        "Kill the CLI before and after the server decides branch import or database create with an automatic request ID. Require the ID and canonical arguments in the private journal before the first send, without artifact bytes. Look up the outcome or retry the original request, and refuse changed arguments.",
        "Send an issued credential as Authorization: Bearer USERNAME.PASSWORD or through ZEROLITH_TOKEN. It authenticates one principal and run, whose current grants authorize each target. Never fall back to operator authority on an empty, malformed, revoked or expired credential. Refuse database creation, operator outcomes, grants, credentials, protection, forks and restores with 403.",
        "As principals A and B with grants on A/staging and B/staging, list branches and snapshots, read history, compare versions, change a TTL, export and release through the API and CLI. Give hidden and absent identities the same reply. Hide unauthorized parent IDs. Require current access to both endpoints and their base on every diff page. Keep request IDs, outcomes and cursors separate per principal. Revoke, expire and restart, then deny the old credentials.",
        "As the administrator grant an agent connect, read and write on trial with a matching SQL role. Issue a short-lived credential, update trial and deny the same credential on main. Revoke the grant and reject further writes on the existing session.",
        "Use two independent local stores with the same database and branch names, then separate customer roots with identical child names in one database. Lose a committed fork response, restart or change leader, then retry twice. Require one identity and one history entry. Change the payload and require conflict.",
        "Reject a duplicate branch name, free the name and replay the same request. Require the recorded conflict. Lose a CLI drop before delivery and recreate that name. Retrying the drop must not touch the new ID.",
        "Authorize a named snapshot separately, retire its source and read the snapshot successfully. Release it during a scan. Finish that scan and reject the following statement.",
        "Use the local administrator CLI branch view NAME --at VERSION or --at at:SECONDS and snapshot view NAME with scoped GET /view. Return read_only=true, the resolved cut and a credential-free target with branch_id or snapshot_id and dbname history:ID:CUT or snapshot:ID:CUT. Reserve typed prefixes even when invalid, and use name: for a literal branch.",
        "Connect psql to the returned target. Cover a retained time whose last change predates the window. Reject ambiguous selectors, wrong cuts and stale IDs. Keep schema and rows through live edits and rollback, reject writes and row locks with 25006 and subsequent statements in the failed block with 25P02. Release readers on close.",
        "After source retirement and name reuse, terminate the old branch view at next dispatch with 57P01 and preserve the named view through restart. Reject the old pin after release and the new branch view at TTL, both on existing connections and on reconnect.",
        "Always run the following connection race across restart and leader change with suspension off. Verify no idle transaction is interrupted by the disabled timer. Additionally run the idle-triggered variant when supported.",
        "Hold an active transaction past the idle interval. Verify it survives. Release it, observe suspension, then race two new connections with revocation, branch expiry and recreation under the same name.",
        "Require one authoritative resume. Reject stale credentials and late commits, keep the new branch untouched, and deny cross-scope and cross-database reads including lists, diffs, cursors and historical views.",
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
        ael.Step(ref.component("host").operation("start")) { action = "Start a second writer on the same directory with a distinct port. Reject it and keep the first ready. Reopen a stopped HA member as local or with conflicting membership and reject without rewriting metadata. Reject a fresh HA configuration with duplicate member IDs before writing any files. Never initialize a damaged existing store, even when the identity parses but has the wrong shape." },
        "Lock an empty, writable HA member directory. Before creating any member file, refuse a missing, unwritable or nonempty directory, an unreachable endpoint, a missing bucket and an occupied S3 prefix. The refusal must not create any directory entry, even one removed later. Accept a retry once the cause is gone.",
        "After that check, write and sync every initial HA member file before claiming the S3 prefix for a new cluster identity. Publish the first member selector only after the claim. If the disk fills or another cluster takes the prefix between the check and the claim, leave no claim by this cluster and no member files, and keep the other claim unchanged.",
        "Refuse HA recovery after rejected creation on every member, including one that never saw the rejection, before changing any ballot. Require the claim of this exact cluster, even for the same database ID on rebuilt disks or a majority without an archive. A member that recorded the claimed identity can recover while the endpoint is offline.",
        "Before initializing an empty single_s3 directory, require a reachable bucket and an empty database-specific prefix. Refuse a missing bucket, an occupied prefix, a denied write or an unverified immutable upload before creating local state or serving SQL. Lose the first PUT reply, retry with a new identity alongside the unselected object and restart the initialized writer offline.",
        "Stop member 3 during creation after sealing its initial image and again after publishing its first selector. Before publication require no selector and refuse all recovery. After publication recover only as member 3. At both cuts refuse reinitialization, local recovery and member 1 with the same database ID. Preserve all files on refusal.",
        ael.Step(ref.component("control").operation("provision")) { action = "Bootstrap only an empty store. Restore an existing store with a missing or unreadable identity and require refusal without creating default IDs or replacing any files. Change a single bit in a database ID to another valid spelling. Reject corruption and also reject separately valid metadata belonging to a different WAL history." },
        "Interrupt writes before sync, after sync, after publication and after success. Resolve unknown responses against the committed prefix. Check acknowledged history, torn tails, failed sync, repeated replay and corrupt committed records.",
        "In S3 profiles interrupt individual uploads and publication. Remove a required archived block and require explicit restore failure. Recover from the last complete reported point after loss of local media. Do not assume unarchived commits survive that loss.",
        "In both S3 profiles allow an active WAL upload and a response delayed after the whole body to outlast the stall timeout and require the verified external cut to catch up. Cancel active transfers on shutdown and release the writer lock promptly.",
        "In HA partition the leader away from two replicas. Check that only the majority can progress, including fresh reads. Replace the leader, rejoin the old node, then remove quorum and verify no success until recovery.",
        "After an HA promotion recover a multi-megabyte history on the first attempt and verify fresh reads and a new write.",
        "Compare single-key histories with a real-time register oracle. Verify multi-row batches, branch catalog, grants, deduplication and index state separately against the committed trace.",
        "Issue two credentials from one branch grant and one on a branch to be retired. After HA promotion revoke one, retire that branch and reuse its name. After promotion and again after S3 restore, require the remaining credential to reach only its own branch through SQL and restricted management. Without a majority refuse management with 503 and keep the request ID retryable.",
        "Fill the disk under a single_s3 writer. Refuse new branches with 503 and new execution time with 53100. Keep listings, ROLLBACK and the server available, close an expired branch at once and accept the same request ID after space returns.",
        "Repeat the comparison with the committed trace after HA promotion and after restore from S3 with all member disks lost. Keep the client calls and durable positions of every S3 schedule after the test directories are gone, and reject a schedule without both."
    ]
    satisfies = [ref.requirement("recover_committed_prefix"), ref.requirement("self_host")]
    preserves = [ref.invariant("durable_before_ack"), ref.invariant("register_order"), ref.invariant("replicated_prefix"), ref.invariant("restorable_root"), ref.invariant("safe_wake"), ref.invariant("local_replay_prefix"), ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Flow("phase_one_acceptance") {
    title = "Phase 1 acceptance"
    statement = "Require reproducible installation, client workflows, transaction schedules, branching, authorization, archival recovery and replicated failover before declaring Phase 1 complete."
    mode = "pipeline"
    steps = [
        ref.flow("before_implementation"), ref.flow("performance_evidence"),
        ref.flow("preflight_cases"), ref.flow("retained_index_cases"), ref.flow("decision_recovery_cases"),
        ref.flow("archive_gc_cases"), ref.flow("logical_meter_cases"), ref.flow("fork_recovery_cases"), ref.flow("authority_retry_cases"),
        ref.flow("blood_reference"), ref.flow("protected_branch_cases"), ref.flow("portable_sql_cases"),
        "Build the Blood product from a pinned toolchain on clean Linux. Start a local store without a managed service. Check local psql, branch creation, isolated writes and restart.",
        ref.flow("pg_reference"), ref.flow("startup_cases"), ref.flow("orm_reference"), ref.flow("expression_cases"), ref.flow("contention_cases"), ref.flow("portal_cases"),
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

impl.Bind(ref.component("evidence")) {
    owns = [impl.glob("formal/phase1_acceptance.py")]
}

impl.Bind(ref.flow("phase_one_acceptance")) {
    verified_by = [
        impl.file("formal/phase1_acceptance.py", purpose = "Run local, single_s3 and ha_s3 release processes through crash, partition, disk loss and exact restore. Audit saved client histories against acknowledged commits and reported positions, reject damaged histories and fail the full run for every Phase 1 workflow that is absent, skipped or failing."),
    ]
}

impl.Bind(ref.flow("retained_fork_recovery")) {
    verified_by = [
        impl.file("formal/postgres/direct_sql.jsonl", purpose = "Freeze SQL, rows, metadata, tags and transaction states for the initial fork, divergent edits and rolled back DDL."),
        impl.file("formal/postgres/direct_sql.py", purpose = "Use a PostgreSQL template copy as the logical fork and compare actual index and sequential plans. This does not establish fork cost, retention or Blood recovery."),
        impl.file("sqlcheck.blood", purpose = "Run local SQL on divergent branches, retire the ancestor and restored copy, and compare recovered rows, column metadata and actual heap and index ranges on main and leaf."),
        impl.file("formal/sql_process.py", purpose = "Kill the local process around checkpoint collection, WAL sync, SQL completion and replay. Reopen twice per crash scenario and reject a stale checkpoint missing the surviving SQL transaction.")
    ]
}

impl.Bind(ref.flow("workspace_cases")) {
    verified_by = [
        impl.file("pkg/control/grant_tests.blood", purpose = "Submit operator requests to the management dispatcher and retry after reopening a file store."),
        impl.file("pkg/branches/grant_tests.blood", purpose = "Exercise durable grant decisions, target retirement, independent pin rights and revocation at the database boundary. SQL credential delivery is separate."),
        impl.file("formal/local_workspace.py", purpose = "Resolve version, time and pin targets with the local administrator API and CLI. Use psql and libpq to check pinned SQL through DDL, branch deletion, expiry, snapshot release, name reuse and restart. Check authenticated activity across application_name changes, rollback, commit, failed SQL, disconnect, concurrent appends, request retries and crash recovery. Exercise protected paths, template cuts and parent reuse as the local administrator. Detect missing or transposed real diff pages and same-request replies from independent databases."),
        impl.file("activity_page_tests.blood", purpose = "Intersect actor, branch and version filters. Recheck admin permission, caller identity, retention and cursor lifetime with supplied actors and time."),
        impl.file("page_clock_tests.blood", purpose = "Recover branch expiry after early page refusals and activity expiry after an empty range. Distinguish pinned diff continuations and rejected history inputs from fresh history reads."),
        impl.file("formal/Listing.lean", purpose = "Prove that a filtered activity prefix is unaffected by appends beyond the pinned version."),
        impl.file("diff_page_tests.blood", purpose = "Keep a retained time predecessor across updates, deny foreign contexts, bound scans and release readers on eviction and timeout. Initial comparisons persist explicit expiry across a missing endpoint, restart and clock rollback."),
        impl.file("history_connection_tests.blood", purpose = "At the durable lower bound after restart and clock rollback, reopen the predecessor by exact target until the next commit enters the boundary."),
        impl.file("pkg/executor/history_tests.blood", purpose = "Check actual reader release on disconnect, inclusive expiry and pinned reads during collection.")
    ]
}
