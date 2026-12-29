import ael
import ael.ref
import ael.impl

ael.Requirement("branch_per_customer") {
    title = "One protected production branch per customer"
    statement = "Run independent customer workloads in one database with scoped SQL and management access, private child workspaces and portable committed views."
    description = "The application maps its customers to immutable roots. No owner account, organization, tenant registry or hosted allocator is required. A database still shares one commit order, resources and disaster recovery boundary. Do not promise dedicated hardware, independent failure domains or traffic-analysis resistance."
}

ael.Invariant("protected_scope") {
    title = "Authority is independent of copy ancestry and service priority"
    category = "security"
    statement = "An immutable database, scope, object kind and target identify an authorization decision. Neither a common template, protection change, reused name, session, snapshot nor a replay may transfer rights. Review cannot publish between scopes."
    scope = [ref.component("control"), ref.component("branches"), ref.component("transactions")]
    description = "A scoped observer cannot distinguish another customer's private names, rows or metadata from absent objects through SQL, catalogs, error classes, API pages or stored results. A database operator is trusted. Shared timing, global order and physical resource consumption do not imply physical isolation."
}

ael.Decision("standalone_identity") {
    title = "Start with a fresh database identity after the pre-release format change"
    statement = "Require a new storage namespace and version wherever the old tenant and database pair was stored or used for routing. Refuse tenant-bearing identities, manifests, heads, WAL, archive publications, lineage, replica state, CLI replay journals and their old storage keys. Reject mixed sets before serving, replaying or writing. Leave existing data untouched. Only an empty store permits bootstrap."
    rationale = "Two legacy tenants can use the same database ID. Dropping the tenant field aliases distinct databases. No in-place upgrade or automatic conversion of pre-release stores is defined."
    governs = [ref.component("control"), ref.component("host"), ref.component("storage"), ref.component("commit")]
    motivated_by = [ref.requirement("branch_per_customer")]
}

ael.Operation(ref.component("control"), "export_branch") {
    title = "Export one portable view"
    interface = ref.interface("branch_api")
    statement = "POST /v1/databases/{database}/exports or zerolith branch export NAME --at VERSION --output FILE materializes one authorized committed view independent of its store."
    pre = ["Require full-view export, current read access and history access for a past cut. Bind the immutable source, cut and caller. Reject an inaccessible or unavailable cut before publication."]
    post = [
        "Pin one view through completion. Include schema, constraints, visible rows, usable index definitions, safe sequence state and immutable masking provenance. Exclude other views, private history, WAL, source ACLs, role secrets, requests, budgets and object storage references.",
        "Verify the complete versioned artifact and recheck current authority before release. Never publish a partial result. A management retry recovers the recorded outcome, not renewed access to the bytes."
    ]
    preserves = [ref.invariant("protected_scope"), ref.invariant("historical_views"), ref.invariant("masked_lineage"), ref.invariant("request_identity")]
}

ael.Operation(ref.component("control"), "import_branch") {
    title = "Install a portable view independently"
    interface = ref.interface("branch_api")
    statement = "POST /v1/imports or zerolith branch import NAME --input FILE creates a fresh database NAME whose protected main starts at the exported view. Require an explicitly trusted export."
    pre = ["Scope request replay to the local store and authenticated operator as for database creation. Require database creation authority, an explicit destination administrator and a vacant database name. Bind the authenticated artifact identity, destination and intent to the request. Refuse unsupported formats, corruption, incomplete dependencies or untrusted provenance."]
    post = [
        "Rebuild and validate indexes, constraints and sequence state in isolation. Publish the complete view, new identities, masking marker and recorded decision atomically. Do not overwrite existing targets, grant source access, transfer privileges or recreate the original lineage.",
        "A retry after response loss returns the same new ID under current authorization. A changed input conflicts. A failed import leaves no visible target. The new root must be usable after entirely removing the source store."
    ]
    preserves = [ref.invariant("protected_scope"), ref.invariant("atomic_batch"), ref.invariant("masked_lineage"), ref.invariant("request_identity")]
}

ael.Flow("protected_branch_cases") {
    title = "Two customers with identical workspace names"
    statement = "Use real SQL pools and management clients as an operator and two restricted principals. Recheck through restart, garbage collection and leader replacement. Record failures independently from model results. Reset the fixture between destructive scenarios."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("control").operation("provision")) { action = "Initialize two standalone databases without a tenant account. Repeat names, local IDs and request IDs. Reject swapped identity files, WAL, replica votes, manifests and cached results across the databases. Present two legacy stores with equal database IDs but different tenant IDs. Refuse both, including mixed old and new records, with original bytes and names untouched." },
        "Introduce a legacy WAL suffix before a live pin, while the live worker owns its cut or during a quiescent upload. Refuse the pin or receipt without rewriting the source WAL or publishing a selector.",
        "Refuse legacy and foreign metadata even in interrupted temporary writes before repair or collection. Permit partial new writes with matching identity without promoting them.",
        "Reopen a valid database with an abandoned run. Reject generation zero, noncanonical names and mismatched run IDs including legacy WAL under a run name before collection. Preserve prior CLI retries across a zero-filled unpublished sibling without accepting mixed or published zero-filled records.",
        ael.Step(ref.component("branches").operation("fork")) { action = "From a reviewed customer-free template cut create protected A and B. Edit the template between creations. Both see only its selected schema and seed. Fork staging under each, then fork another staging under a different parent within A. Require all three names, refuse duplicates locally and grant no access through ancestry." },
        ael.Step(ref.component("control").operation("manage")) { action = "Allow ordinary SQL writes on protected roots. Reject drop and TTL. Protect and unprotect a work branch without changing scope or grants. Reject protecting a branch with a live TTL until explicitly cleared. Never unprotect main." },
        ael.Step(ref.component("control").operation("access")) { action = "Reuse pooled sessions, role changes, stale cursors and a lost management response after revocation and name reuse. Compare B present and absent from A across SQL, lists, history, catalog, provenance, statistics, diff, stored outcomes and snapshot restoration. Recheck admission and commit after failover." },
        "On a write-only SQL connection allow a plain INSERT. Require read permission for INSERT RETURNING a column. Without it return 42501 with no rows or effects and verify the original insertion from an independent connection.",
        ael.Step(ref.component("branches").operation("pin")) { action = "Pin both staging branches as saved in their own scopes. Reject a local duplicate. Revoke branch access and check the separate pin grants." },
        ael.Step(ref.component("branches").operation("restore")) { action = "Restore saved to a fresh A child after source retirement. Reject restoration into B even when the caller controls both scopes." },
        ael.Step(ref.component("branches").operation("diff")) { action = "Compare two authorized A views from their retained base. Refuse A versus B through the shared template and revoke base access between pages." },
        "Commit budgeted SQL in a protected root before and after a checkpoint. After WAL recovery verify both rows, the charge and the two matching principal and scope records. Reject an over-budget write without an activity entry.",
        "Reject checkpoint edges from shared KV forks into customer data. Check each managed cut against the source timeline through its original selector, including intervening deletes. Reject activity or authority that uses a known write or snapshot as a branch ID even after collection.",
        "Compare the stored checkpoint retention floor with the inclusive window computed from the durable timeline. Reject a floor shifted in either direction before replay or repair.",
        "Replay branch and snapshot names in order. Require a matching live name for each occupied result and a distinct retirement before reuse or disappearance. Reserve the checkpoint position for the checkpoint. Recover mixed raw and managed edits across collection and restart.",
        "Require a ZBD1 directory log from version zero on every branch checkpoint, even with no raw edits. Reject missing logs and nonzero origins before WAL replay, repair or collection. Leave all files untouched. Never infer missing directory events.",
        "Check each refusal against the recorded directory prefix. A nested fork or restore can report Missing only if the typed source or destination is unavailable or their scopes differ. A private top-level restore can also be blocked by a live branch in its scope. Check the creation and retirement of a collected fork that supplied a pin.",
        "Open two comparisons on one database. Substitute one or all reader IDs. Refuse reads and cleanup through the altered handle without releasing either original set.",
        ael.Step(ref.component("branches").operation("drop")) { action = "Refuse retirement of protected A. On a separate unprotected root with a live child, retire and reuse the root name. Require the original child and pin bindings by immutable ID." },
        ael.Step(ref.component("control").operation("preview")) { action = "Require current authority on both endpoints and their base. Preview a same-scope peer transfer. Reject either masked endpoint, B and shared main before exposing the comparison." },
        ael.Step(ref.component("control").operation("approve")) { action = "Approve A/staging into A exactly once. Also admit an authorized same-scope peer target and an unprotected A without changing the boundary. Refuse B and main as targets even with both grants. Change a reviewed target and restore its value. Refuse stale approval and masked descendants after restore. Leave rows, sequence and audit untouched on denial." },
        ael.Step(ref.component("control").operation("admit")) { action = "Keep A and B eligible while A opens more sessions. Check bounded turn-taking by protected branch at shared grants, separate recovery and cancellation progress, then work admission as protected demand clears." },
        "Block a protected writer behind an implicit transaction on its own branch. After a spare grant proves the retry blocked, release the lock with extended Sync during protected contention. Return the waiter to rotation before the next grant and commit its prefix and resumed statement exactly once.",
        "Send cancellation for the waiting writer during the holder's committing Sync. Before resuming SQL, return 57014 and idle on the waiter, roll back its prefix, preserve the holder's commit and allow another query. Repeat after a full intake of startup connections before Sync.",
        "Move ix from t to u while DROP INDEX ix and then a reader wait on t. Keep u locked. When DROP INDEX releases t and waits on u without replying, give the reader its protected turn amid continuous main writes. Let main drain before unlocking u and completing the drop.",
        "Repeat the index move and cancel the suspended reader during the DROP retry. Require 57014 and idle, no inserted row, a usable connection and completion of the drop only after u is released.",
        "Reject a trace of two consecutive writes per branch repeated twice while both protected branches remain ready.",
        "After main wins a turn, keep a protected writer blocked on a row and pipeline eight Sync messages on the holder in an explicit transaction. Complete a ready main write before the pipeline drains. Keep the writer blocked and the holder in its transaction through every Sync.",
        "Share a protected branch turn between live and historical sessions on its immutable ID, including main. Recheck protection on existing connections. Neither an independent snapshot nor a work branch named after a history selector inherits that priority.",
        ael.Step(ref.component("control").operation("export_branch")) { action = "Pin A before a concurrent edit. Export that version alone. Repeat after masking. Revoke before release and require no artifact. Distinguish portable export from a snapshot or a disaster backup." },
        ael.Step(ref.component("control").operation("import_branch")) { action = "Remove source storage. Import into a new database, compare schema, rows, both scan plans and next sequence allocation, and refuse old credentials. Keep an imported masked view masked and reject its use in reviews. Reject altered bytes and overwrite. Crash before publication and after commit before reply, then reopen and retry twice." }
    ]
    satisfies = [ref.requirement("branch_per_customer"), ref.requirement("agent_branches"), ref.requirement("reviewed_work"), ref.requirement("branch_history")]
    preserves = [ref.invariant("protected_scope"), ref.invariant("scope_binding"), ref.invariant("request_identity"), ref.invariant("reachable_history"), ref.invariant("branch_cut"), ref.invariant("exact_review"), ref.invariant("safe_wake"), ref.invariant("historical_views"), ref.invariant("masked_lineage"), ref.invariant("atomic_batch")]
}

impl.Bind(ref.invariant("protected_scope")) {
    verified_by = [
        impl.file("formal/local_workspace.py", purpose = "Use local administrator grants and one-time credentials with two PostgreSQL clients on same-name forks. Check restricted writes and reads, protection changes, revocation before commit, expiry, restart, snapshots and name reuse."),
        impl.file("pkg/executor/rights_tests.blood", purpose = "Pair every parsed statement form with the read, write, schema or administrator right that a scoped credential needs before name resolution."),
        impl.file("pkg/branches/directory_tests.blood", purpose = "Reject impossible occupancy and missing managed pins on encode and restore. Keep one directory event per version across raw and managed edits. Reject expired conflicts and raw sources unavailable at publication. Check nested Missing against recorded names and scope after collection."),
        impl.file("pkg/branches/comparison_reader_tests.blood", purpose = "Reject substitution of any reader in an active comparison without releasing the original pins."),
        impl.file("pkg/branches/retained_graph_tests.blood", purpose = "Reject shared forks of private cuts, stale selectors, write IDs used as branches and protection changes inconsistent with TTL or retirement. Bind recovered names and terminal decisions to the evidence at each version."),
        impl.file("formal/BranchScope.lean", purpose = "Prove scoped lookup, immutable target checks and same-scope approval laws."),
        impl.file("formal/branch_scope.py", purpose = "Compare scoped observations and portable logical images in a bounded reference model with targeted faults.")
    ]
    unverified = [impl.Gap { reason = "Check failover between separate hosts." }]
}

impl.Bind(ref.flow("protected_branch_cases")) {
    verified_by = [
        impl.file("formal/local_portable.py", purpose = "Move a historical SQL view through the release CLI and local API. Check one-time delivery, independent psql access, request replay after a lost reply and overwrite refusal across restarts. Create independent empty databases in the same operator catalog."),
        impl.file("formal/portable_publish.c", purpose = "Kill the release process immediately before the staged import directory becomes visible."),
        impl.file("formal/local_workspace.py", purpose = "Use local administrator grants and one-time credentials with two PostgreSQL clients and two restricted management principals on same-name forks. Check restricted writes and reads, protection changes, revocation before commit, expiry, restart, snapshots and name reuse."),
        impl.file("pkg/branches/directory_tests.blood", purpose = "Recover mixed directory edits and reuse after restart. Distinguish raw release, checkpoint and ordinary encoded catalog positions. Require zero-origin ZBD1 for ZBC1–4 and refuse incomplete histories before altering the journal. Recover a surviving snapshot after a drop, reverse-order releases, continuous occupancy, a collected fork supplying a pin and nested refusals."),
        impl.file("formal/BranchProtection.tla", purpose = "Interleave protection, TTL, deadline crossing and retirement on one work identity."),
        impl.file("formal/BranchProtection.cfg", purpose = "Require every protected state to be live without a TTL."),
        impl.file("pkg/control/protection_tests.blood", purpose = "Exercise already authorized management on a local store, including separate parent and source IDs, protection, scope checks, name reuse, WAL and checkpoint replay."),
        impl.file("pkg/branches/snapshot_scope_tests.blood", purpose = "Restore the last retired customer branch from its pin without transferring scope to main or another customer, including WAL and checkpoint recovery."),
        impl.file("pkg/executor/protected_write_tests.blood", purpose = "Check protected writes, independent template state and recovery of work attribution and spend."),
        impl.file("formal/branch_scope.py", purpose = "Check the two-customer, same-name reference cases and negative controls."),
        impl.file("formal/negative/storage_format.py", purpose = "Start two standalone servers and refuse legacy, mixed and foreign inputs without repair or collection."),
        impl.file("formal/vectors/legacy_stores.json", purpose = "Retain two acknowledged pre-release stores with different tenant IDs and the same database ID."),
        impl.file("pkg/host/format_tests.blood", purpose = "Refuse legacy selector names and bytes before publishing objects."),
        impl.file("pkg/host/mixed_wal_tests.blood", purpose = "Refuse an obsolete WAL suffix or damaged first frame before any upload or verification cleanup."),
        impl.file("pkg/replication/format_tests.blood", purpose = "Refuse foreign and obsolete replica metadata and votes before accepting a ballot."),
        impl.file("pkg/replication/vote_format_tests.blood", purpose = "Require strict standalone vote, request and decision schemas, including the nested leader vote."),
        impl.file("formal/ProtectedAdmission.tla", purpose = "Interleave grants to two protected branches, spare work, recovery and cancellation."),
        impl.file("formal/ProtectedAdmission.cfg", purpose = "Select the finite admission model and its checks."),
        impl.file("formal/admission_send.c", purpose = "Pause after socket writes and at a selected commit fsync to schedule branch contention and cancellation."),
        impl.file("formal/protected_admission.py", purpose = "Compare durable SQL write order for one pipelined and four independently connected sessions on two protected branches. Check lock handoff after an index moves, cancellation during Sync and protection changes on existing sessions."),
        impl.file("formal/negative/rules.py", purpose = "Reject session-biased service and blocked recovery or cancellation.")
    ]
}

impl.Bind(ref.decision("standalone_identity")) {
    verified_by = [
        impl.file("formal/s3_restore.py", purpose = "Refuse obsolete keys throughout a paged S3 database prefix before publication or cold restore, including mixed archives."),
        impl.file("pkg/host/admission_tests.blood", purpose = "Keep the local data directory and identity consistent with the opened database before acknowledging changes."),
        impl.file("pkg/commit/recovery_admission_tests.blood", purpose = "Inject legacy names and changed selectors or runs during journal recovery. Preserve WAL and head before repair or promotion and recover the complete frame on retry."),
        impl.file("pkg/commit/receipt_admission_tests.blood", purpose = "Preserve a legacy command under a staged receipt name before collecting an unselected log. Permit a genuine interrupted receipt on retry."),
        impl.file("append_selection_tests.blood", purpose = "Refuse detached generation and WAL names, changed selectors, stale heads and foreign heads before journal appends, including expiry writes during a checkpoint."),
        impl.file("checkpoint_files_tests.blood", purpose = "On native disk, refuse replaced log directories, renamed WALs and mixed log files before staging or collecting a checkpoint.")
    ]
}

ael.Flow("portable_sql_cases") {
    title = "Move a committed SQL view to independent storage"
    statement = "At the trusted engine boundary, exercise one pinned SQL view and an isolated new main. Keep authorization, masking, management publication and retries pending in protected_branch_cases."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("control").operation("export_branch")) { action = "Fork the PostgreSQL items fixture. Delete the highest locator, roll back DDL after OID allocation and open a past cut after a later write. Hold it through collection and file release. Include only the cut's schema, constraints, definitions, rows and durable allocation marks. Exclude raw postings, private KV and source management data." },
        ael.Step(ref.component("control").operation("import_branch")) { action = "Delete the source. Require an independently trusted digest. Refuse damage, unsupported versions, malformed dependencies, unsafe counters and invalid rows even with recomputed digests. Install a complete image once in an empty staging database. Reopen and replay PostgreSQL rows, both scan ranges and constraint errors. Check the next OID and heap locator, including gaps." }
    ]
    satisfies = [ref.requirement("branch_per_customer")]
    preserves = [ref.invariant("protected_scope"), ref.invariant("historical_views"), ref.invariant("atomic_batch")]
}

impl.Bind(ref.flow("portable_sql_cases")) {
    verified_by = [
        impl.file("formal/local_portable.py", purpose = "Move a historical SQL view through the release CLI and local API. Check one-time delivery, independent psql access, request replay after a lost reply and overwrite refusal across restarts. Compare every catalog definition, row, constraint error, row policy and next identity on the import, and require roles and privileges to stay behind. Compare 20 column types, standalone sequences, constraints, a view, a row policy and masked provenance with PostgreSQL 18.7 after restart, export and import. Block a review of a changed sequence."),
        impl.file("pkg/executor/stored_types_tests.blood", purpose = "Reject imported values that are not canonical for their column type and sequence states that no statement could produce."),
        impl.file("formal/portable_publish.c", purpose = "Kill the release process immediately before the staged import directory becomes visible."),
        impl.file("pkg/branches/export_tests.blood", purpose = "Retain a receipt for a cut earlier than the database selector through branch retirement, checkpoint and recovery."),
        impl.file("formal/BranchScope.lean", purpose = "Prove membership after index reconstruction, independence from private keys and fresh bounded tickets."),
        impl.file("formal/postgres/direct_sql.jsonl", purpose = "Freeze the child SQL, fields, rows and diagnostics on PostgreSQL 18.7."),
        impl.file("formal/postgres/direct_sql.py", purpose = "Compare real PostgreSQL sequential and index scans on the child."),
        impl.file("pkg/executor/direct_tests.blood", purpose = "Observe the Blood SQL results and physical scan intervals against the same fixture."),
        impl.file("pkg/executor/portable_tests.blood", purpose = "Exercise pinned export, independent installation, allocation gaps and semantic rejection on native files. Reexport the complete relational schema byte for byte. Preserve the mask policy byte for byte across two independent imports, forks and checkpoints, and reject a malformed policy."),
        impl.file("formal/workspace_protection_process.py", purpose = "Import two masked images and one raw image into independent databases. Return the policy revision and label in the receipt, refuse reviews and templates before and after SIGKILL and export the same bytes again.")
    ]
}
