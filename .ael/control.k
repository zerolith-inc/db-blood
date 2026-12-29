import ael
import ael.ref
import ael.impl

ael.Requirement("agent_branches") {
    title = "Isolated production branches and agent workspaces"
    statement = "One database can isolate each application's customers on separate production branches. Agents can create, list, connect to, inspect and retire bounded-lifetime work branches through the same management API used by the CLI."
    description = "Isolate data and authority logically, including independent agents and runs on one host. A shared writer, storage and recovery domain do not provide independent performance or failure domains."
}

ael.Interface("branch_api") {
    title = "Branch management API"
    statement = "Expose branch identities, scoped connection details, snapshots, diffs and operation history. Mutations accept stable request identifiers."
    mechanism = "api"
    delivery = "A caller can retry an unknown management outcome with the original request identifier."
}

ael.Component("control") {
    title = "Database and branch management"
    statement = "Enforce permissions and branch lifetimes for SQL connections and management operations."
    implements = [ref.interface("branch_api"), ref.interface("cli")]
    uses = [ref.component("branches"), ref.component("commit"), ref.component("host")]
    satisfies = [ref.requirement("agent_branches"), ref.requirement("branch_per_customer")]
    preserves = [ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Invariant("scope_binding") {
    title = "Authority follows identity"
    category = "security"
    statement = "Require current permission on the database and each immutable target. Neither a path, a shared cut, a parent grant nor a reused name confers access to another branch or snapshot. Keep customer protection scopes separate through restart and failover."
    description = "Check permissions at admission and dispatch of each statement and each fetch, and validate write authority at commit. Only the executing fetch may finish on its pinned view after authority expires. Enforce the same boundary for rows, schemas, indexes, catalogs, statistics, names, histories, diagnostics and management results."
    scope = [ref.component("control")]
}

ael.Invariant("request_identity") {
    title = "One management effect per request"
    statement = "An admitted management request binds its ID to one payload and terminal result across response loss, restart and failover."
    description = "Key by DatabaseId, authenticated principal and request_id. For database creation, including import, use the local store, authenticated operator and request_id. Bind operation, typed immutable IDs and canonical arguments, independent of agent or run labels. Persist a successful result and mutation in the same commit and record terminal business rejections such as duplicate names. Never replay against a different identity or deduplicate SQL submissions."
    scope = [ref.component("control")]
}

ael.Operation(ref.component("control"), "admit") {
    title = "Admit a connection"
    statement = "Authenticate the caller and validate the requested branch or independent named snapshot and credential lifetime before admitting a session."
    calls = [ref.component("host").operation("resume")]
    post = [
        "After restart, failover or an optional wake, recover authority, grants, scope, protection and deadlines before admission. Revalidate permissions, expirations and the same identity before exposing data.",
        "Bind pooled sessions to the authenticated database, target kind and ID, principal, SQL role and applicable run. Never reuse another context's transactions, portals, prepared statements, cached results or cancellation authority."
    ]
    errors = { expired = "Deny expired credentials and expired branches even if cleanup is pending." }
    preserves = [ref.invariant("protected_scope"), ref.invariant("scope_binding")]
}

ael.Operation(ref.component("control"), "manage") {
    title = "Manage a workspace"
    statement = "Create, protect or retire a branch, manage named snapshots, set a branch TTL, or grant and revoke branch-specific access under current management permissions."
    interface = ref.interface("branch_api")
    calls = [
        ref.component("branches").operation("fork"), ref.component("branches").operation("drop"),
        ref.component("branches").operation("pin"), ref.component("branches").operation("restore"),
        ref.component("commit").operation("publish")
    ]
    post = [
        "A successful creation returns the fresh identity, source cut and connection target. A retry after reauthorization reports the original outcome without renewing access.",
        "Only a database administrator can change protection. Protect any live branch without a TTL. Never unprotect main. Reject a TTL or drop while protected. Serialize protection changes with expiry, TTL updates and drop at the commit decision. Neither protection nor its removal changes scope, grants, ancestry or ordinary authorized application SQL.",
        "To start a customer scope, require explicit database administrator approval of one retained, unmasked, customer-free template cut in the database's shared scope, with full export, fork and destination creation rights. Approval attests to the schema and seed data at that exact version for this creation only. Never use a moving head or another customer's branch. Publish a fresh protected root without inheriting access to the template.",
        "Record caller, agent and run when present, request, target, operation and committed version. Never record credentials in history.",
        "At TTL expiry block new work and retire the identity through the same drop operation, preserving all dependent cuts."
    ]
    errors = { conflict = "Reject reuse of a request identifier with a different operation or payload." }
    preserves = [ref.invariant("protected_scope"), ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Operation(ref.component("control"), "inspect") {
    title = "Inspect workspaces"
    statement = "List authorized branches, inspect history by agent or run, and read snapshots and diffs only with permission on all requested views including the base."
    post = ["Filter before reporting counts, pagination or diagnostics. Do not distinguish hidden from absent identities or disclose other customers through name conflicts, paths, statistics, history or retry lookups."]
    interface = ref.interface("branch_api")
    calls = [ref.component("branches").operation("snapshot"), ref.component("branches").operation("diff")]
    preserves = [ref.invariant("scope_binding")]
}

impl.Bind(ref.invariant("scope_binding")) {
    verified_by = [
        impl.file("formal/ha_server.py", purpose = "Admit one branch credential to its branch over SQL and restricted management before and after promotion and after S3 restore. Refuse main, every administrator agent route, a revoked credential and the reused name of a retired branch. Refuse logins and management without a majority."),
        impl.file("pkg/branches/grant_tests.blood", purpose = "Check grant and credential decisions before and after revocation, resource reuse, checkpoint and clock rollback. Verify the SQL role bounds the grant and the earliest deadline wins."),
        impl.file("formal/local_workspace.py", purpose = "Use the private local operator socket and SCRAM SQL sessions to check explicit database scope, branch name and ID admission, stale sessions, main protection, expiry before commit and exactly one automatic retirement before the next independent edit. Reject ordinary startup on the cancellation reserve with 53300 across target spellings. On shutdown preserve a replacement file or socket. After restart check the secondary index in both parent and child. As two restricted management principals compare hidden with absent identities across lists, history, views, diffs, outcomes and mutations, then revoke or expire their credentials."),
        impl.file("formal/tls_process.py", purpose = "Manage one branch over HTTPS as a restricted principal through an independent client and the release CLI. Require a bearer credential on every remote request, even for operator routes. Reject an untrusted CA, a mismatched host and plaintext HTTP. Compare a retried mutation with its first receipt and search the server log, CLI output, journal and database for the issued secrets and private key."),
        impl.file("pkg/http/remote_tests.blood", purpose = "Accept one nonempty Host from a remote client and only localhost on the local socket."),
        impl.file("pkg/cli/endpoint_tests.blood", purpose = "Require an HTTPS origin with a port and a CA file. Refuse credentials, paths and other schemes in the URL."),
        impl.file("access_tests.blood", purpose = "Authenticate a bearer credential against its durable verifier. Reject malformed, wrong, expired and administrator-named credentials without operator fallback. Never combine rights from two grants or use another run's grant."),
        impl.file("pkg/http/authorization_tests.blood", purpose = "Distinguish an empty authorization field from an absent one, reject a repeated field and prevent header injection from the CLI token."),
        impl.file("pkg/cli/client_tests.blood", purpose = "Scope CLI reads to the current database, distinguish branches and snapshots and encode opaque outcome IDs as path segments."),
        impl.file("pkg/executor/activity_tests.blood", purpose = "Read authorized SQL and lifecycle effects in database order across WAL replay and checkpoint, including expiry, name reuse, tied times, rollback, retention and clock regression. Does not test permission enforcement."),
        impl.file("pkg/pgwire/startup_tests.blood", purpose = "Check PostgreSQL startup against the available database names, including rejection of trial when only main is available, and SCRAM-SHA-256 against the RFC 7677 exchange."),
        impl.file("formal/local_process.py", purpose = "Require explicit SCRAM authentication even for the local administrator and isolate simultaneous transactions. Check the recovered WAL commit time after a clock tick during direct and resumed Simple Queries."),
        impl.file("formal/local_activity.py", purpose = "Commit and roll back inserts through authenticated psql on main and check the recovered activity after server shutdown."),
        impl.file("activitycheck.blood", purpose = "Reopen the local store and require exactly the CREATE and INSERT writes in order, with the database, main ID, scope, postgres principal and final branch cut."),
        impl.file("pkg/executor/history_tests.blood", purpose = "Bind historical SQL to the original branch or named pin. Check TTL within a batch, independent source retirement and name reuse after release. Authorization is external."),
        impl.file("list_page_tests.blood", purpose = "Frame listings of 44,000 escaped names through the HTTP encoder. Bind continuations to the authenticated caller and reject an expired branch even without a version change."),
        impl.file("pkg/cli/list_page_tests.blood", purpose = "Traverse both lists for complete JSON output and named reads. Refuse partial results when the next page fails."),
        impl.file("formal/Listing.lean", purpose = "Prove selection of exactly the permitted live roots, preserving strict ID order independently of permission order and duplicates."),
        impl.file("pkg/control/list_tests.blood", purpose = "List branches and independent pins with supplied ID permissions. Check current heads, deadlines, name reuse, release, failed sync and clock rollback across file recovery."),
        impl.file("pkg/control/dispatch_tests.blood", purpose = "For an already authorized caller, observe expiry during outcome lookup and deny access after restart and clock rollback. Observe deadlines before rejecting an invalid payload, route or outcome ID. Propagate clock synchronization failures on submission and lookup. Covers branch deadlines only."),
        impl.file("pkg/cli/command_tests.blood", purpose = "Preserve names and explicit IDs for branch view NAME --at CUT and snapshot view NAME. Require a version or time only for a branch and reject mutation requests for both reads."),
        impl.file("formal/BatchExpiry.tla", purpose = "Check the clock at every dispatch, resume and commit within one Query, preserving an in-flight read."),
        impl.file("formal/BatchExpiry.cfg", purpose = "Require publication only before the deadline in explicit and implicit transactions."),
        impl.file("formal/HistoryClock.tla", purpose = "Order explicit history selection, clock correction, restart and a new branch deadline installed after admission."),
        impl.file("formal/HistoryClock.cfg", purpose = "Check inclusive retention, durable expiry and stale dispatch against the new deadline."),
        impl.file("pkg/transactions/expiry_tests.blood", purpose = "Reject a new statement and read-only commit on an expired branch at every isolation level, allowing the running read to finish. Persist expiry across a shared counter retry or exhausted allocation, crash and clock rollback. Reuse the retired name at the deadline without changing active reads or inherited cuts."),
        impl.file("pkg/executor/expiry_tests.blood", purpose = "Reject COMMIT and further SQL at expiry before asynchronous cleanup. Advance the injected wall clock inside a Query and through a resumed write. Report failed deadline synchronization on submission and resume. Allow DROP INDEX catalog reads before expiry on main and a fork, and stop a waiting drop at the fork deadline."),
        impl.file("pkg/executor/prefix_tests.blood", purpose = "Keep the admitted fetch and published COMMIT when expiry rejects a later dispatch or resumed suffix. Exclude the last command on failed implicit commit."),
        impl.file("pkg/branches/managed_tests.blood", purpose = "Check committed decisions and conflicts across a lost WAL response, checkpoint, TTL changes, pinned reads and name reuse."),
        impl.file("formal/ExpiryFloor.tla", purpose = "Remember crossed deadlines across crashes and backwards clock adjustments without publishing an edit."),
        impl.file("formal/ExpiryFloor.cfg", purpose = "Require durable admission before reply, version preservation and untimed refusal."),
        impl.file("formal/BranchExpiry.tla", purpose = "Order TTL changes, retries, pending work and retirement with a pinned reader and descendant."),
        impl.file("formal/BranchExpiry.cfg", purpose = "Check deadline boundaries, single retirement and progress under fair cleanup."),
        impl.file("pkg/executor/owner_tests.blood", purpose = "Keep simultaneous and reopened engines distinct even when their local transaction numbers and branch IDs match."),
        impl.file("formal/AuthorityRetry.tla", purpose = "Stop at the end of the current fetch and reject the next one.")
    ]
    unverified = [impl.Gap { reason = "Exercise grantee self-service, delegated branch creation and failover between separate hosts." }]
}

impl.Bind(ref.component("control")) {
    owns = [impl.glob("pkg/control/**"), impl.glob("pkg/cli/**"), impl.glob("pkg/http/**")]
}

impl.Bind(ref.invariant("request_identity")) {
    verified_by = [
        impl.file("pkg/control/grant_tests.blood", purpose = "Replay operator grant and revocation results on disk. Invalid scopes and rights consume no request ID."),
        impl.file("formal/local_portable.py", purpose = "Recover an import receipt without the file after response loss and restart. Distinguish a database receipt under the same ID and retrieve a recorded import conflict. Kill the CLI around its first import or database creation send, then recover the automatic request ID and arguments from its private journal."),
        impl.file("pkg/cli/legacy_context_tests.blood", purpose = "Reject a legacy context before saving or sending a database-scoped command."),
        impl.file("pkg/http/outcome_tests.blood", purpose = "Check the full percent-encoded outcome ID separately from the ordinary header budget in both directions."),
        impl.file("pkg/http/database_tests.blood", purpose = "Refuse the extended outcome lookup budget on obsolete tenant routes in both HTTP directions."),
        impl.file("formal/local_workspace.py", purpose = "Drive the release CLI and an independent HTTP client against the same store. Retain the fork and a recorded conflict through restart, then retry a named drop after name reuse. Compare fork receipts with retries and both lookup clients for long ASCII and escaped UTF-8 IDs. Keep an unambiguous request ID on early CLI errors, including a missing option value and an invalid show option."),
        impl.file("pkg/cli/client_tests.blood", purpose = "Require a saved binding before sending a named drop, inject request and response loss against real control dispatch, reuse the name and replay without listing. Reject named retries without a journal and interrupted sync before submission. On transport loss or 503 return request_id and target_id separately from terminal results. After journal loss, query the outcome and replay by the returned ID despite name reuse. Before an import or database creation send, require the automatic ID and digest in the journal without the image."),
        impl.file("pkg/cli/diagnostic_tests.blood", purpose = "Replace a committed drop reply with HTTP 504 and recover after journal loss and name reuse. Keep the submitted request, source or target and destination parent on uncertain replies, including empty HTTP 200 responses to creation and retry. Preserve the supplied key and server guidance on context, outcome and submission failures."),
        impl.file("pkg/executor/activity_tests.blood", purpose = "Count each effective management change once with the original actor, source, request and target. Exclude business rejections and preserve receipts beyond activity expiry."),
        impl.file("pkg/branches/activity_tests.blood", purpose = "Check the durable actor after a lost response and a retry from another run. Reject ambiguous SQL record framing and malformed activity at recovery."),
        impl.file("pkg/control/dispatch_tests.blood", purpose = "Dispatch six JSON mutations for an already authorized actor and database. On clock rollback, replay known results and return 503 for new decisions without reserving the ID. Check durable receipts, another run, principal isolation, invalid input, changed payloads and lost replies on a real file store. Confirm that observing expiry on rejected input leaves the request ID free and consumes no operation version."),
        impl.file("formal/CommandReplay.tla", purpose = "Interleave one drop or TTL request, interruption, name reuse, lost requests and replies, and loss of the local record."),
        impl.file("formal/CommandReplay.cfg", purpose = "Require the original durable target before send, refuse changed name retries and distinguish lookup from replay."),
        impl.file("pkg/cli/replay_tests.blood", purpose = "Reopen private CLI journals, bind named retries to the original ID and payload, and reject missing records, mismatched context, corruption and concurrent opens."),
        impl.file("pkg/cli/database_tests.blood", purpose = "Refuse old or mixed replay journals without a write. Keep request IDs independent across databases and principals."),
        impl.file("pkg/cli/record_tests.blood", purpose = "Refuse misplaced journal keys and complete legacy WAL under published and temporary CLI names even if the tenant starts with ZCJ2. Retain retries across every byte cut of a staged record."),
        impl.file("pkg/cli/temporary_tests.blood", purpose = "Replay a published request across an interrupted sibling write. Never replay or remove the temporary file. Refuse legacy or malformed siblings without writing."),
        impl.file("formal/Command.lean", purpose = "Recover the selected resource kind, ID and action from typed CLI routes and bodies, preserving explicit request and resource IDs."),
        impl.file("pkg/cli/command_tests.blood", purpose = "Resolve branch and snapshot selectors separately and decode CLI mutations through the management API. Preserve an explicitly assigned leading hyphen in a request ID without consuming a following flag. Reject ambiguous options, changed IDs and unsupported commands."),
        impl.file("pkg/http/frame_tests.blood", purpose = "Before management admission, deliver only one complete local HTTP/1.1 frame. Check every split of independent client requests and a UTF-8 response, exact byte counts, bounded lengths and rejection of ambiguous framing. This does not check authorization or replay."),
        impl.file("formal/Response.lean", purpose = "Recover the original public decision, prove that new targets use the creation version and keep replay independent of audit labels."),
        impl.file("pkg/control/response_tests.blood", purpose = "Check all six durable operations, terminal HTTP statuses and retry codes, credential-free targets, exact cuts and deadlines, and rejection of mismatched outcomes."),
        impl.file("formal/Mutation.lean", purpose = "Recover the original selectors and TTL patch from every accepted typed source and lifetime change."),
        impl.file("pkg/control/mutation_tests.blood", purpose = "Decode branch and snapshot JSON into the submitted request ID and exact action, rejecting malformed and ambiguous requests before admission."),
        impl.file("pkg/transactions/expiry_tests.blood", purpose = "Check name reuse for a new request and preserve the original decision for both accepted and rejected requests across recovery."),
        impl.file("pkg/branches/managed_tests.blood", purpose = "Check committed decisions and conflicts across a lost WAL response, checkpoint, TTL changes, pinned reads and name reuse."),
        impl.file("formal/ExpiryFloor.tla", purpose = "Remember crossed deadlines across crashes and backwards clock adjustments without publishing an edit."),
        impl.file("formal/ExpiryFloor.cfg", purpose = "Require durable admission before reply, version preservation and untimed refusal."),
        impl.file("formal/BranchExpiry.tla", purpose = "Order TTL changes, retries, pending work and retirement with a pinned reader and descendant."),
        impl.file("formal/BranchExpiry.cfg", purpose = "Check deadline boundaries, single retirement and progress under fair cleanup."),
        impl.file("pkg/branches/receipt_tests.blood", purpose = "Preserve the caller, request ID, typed branch payload, version and terminal result in one record and reject malformed or truncated encodings."),
        impl.file("formal/RequestRecovery.tla", purpose = "Check a first decision and its stable retry against the submitted request through restart, retirement and name reuse."),
        impl.file("formal/RequestRecovery.cfg", purpose = "Require the original effect, response identity and durable acceptance or rejection."),
        impl.file("formal/AuthorityRetry.tla", purpose = "Use the original immutable ID and recorded decision exactly once.")
    ]
    unverified = [impl.Gap { reason = "Sequential management requests, branch grants and credential revocations replay across HA promotion and S3 restore. Replay concurrent requests and lost responses across a failover." }]
}

ael.Interface("cli") {
    title = "Server and agent commands"
    statement = "One zerolith executable provides start, status, database, branch, snapshot, access, history and restore commands with machine-readable output."
    mechanism = "api"
    description = "Use the same validation, request identifiers, permissions and results as the management API. On --json write one JSON result to stdout, diagnostics to stderr and exit zero only on success."
}

ael.State(ref.component("control"), "registry") {
    title = "Database registry"
    statement = "Each standalone DatabaseId owns its main branch, roles, membership, scoped grants, request results and activity history. BranchId and SnapshotId are immutable, never reused and local to that database. Always qualify them by database and resource kind."
    form = "store"
    persistence = "disk"
    concurrency = "mvcc"
    description = "DatabaseId namespaces versions, catalogs, caches, locks, WAL and objects. Independent databases may use identical branch names and keys. The authority tree records immutable parent identities and protection scopes separately from physical fork history. Main starts the shared scope. Each customer root starts a separate scope. Protection is a mutable scheduling and lifecycle attribute, never a scope selector."
}

ael.Operation(ref.component("control"), "provision") {
    title = "Provision a database"
    statement = "An authenticated local operator initializes an empty store or explicitly creates a database with an initial administrator and an empty protected main branch."
    interface = ref.interface("branch_api")
    post = [
        "Bootstrap one default database only on an empty store. Restart reopens by identity and never reinitializes damaged or incompatible data. Additional creation requires explicit operator authority and a free database name in this store. Return stable database and main IDs.",
        "The initial database administrator has admission, SQL administration and lifecycle rights on current and future branches and snapshots in that database. Authenticate the local operator explicitly. Loopback alone conveys no privilege.",
        "Reserve main permanently against expiry and branch drop. Use slash-separated paths of nonempty case-sensitive UTF-8 segments, unique among live siblings. A/staging and B/staging coexist. Resolve each path within its authorized namespace. Keep a separate snapshot namespace per protection scope. Reject ambiguous selectors rather than searching other scopes. Never rebind descendants after parent retirement. Use immutable IDs when no live path resolves."
    ]
    writes = [ref.component("control").state("registry")]
    errors = { denied = "A branch grant alone cannot enumerate or provision databases." }
    preserves = [ref.invariant("protected_scope"), ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Operation(ref.component("control"), "access") {
    title = "Delegate restricted access"
    statement = "Grant an authenticated principal explicit rights on a database, branch or named snapshot, optionally bounded by expiry and agent run."
    interface = ref.interface("branch_api")
    post = [
        "Default deny. Database administrators manage grants. Branch rights are connect, read, write, schema, fork, export, history and manage. Snapshot rights are read, export and manage. A fork needs fork and export on the source plus database create_branch authority covering the destination namespace. No branch or snapshot inherits grants.",
        "Require export for named snapshot creation and export plus create_branch for restore. The database administrator grants access to new targets. Creation alone does not confer admission. A grantee with source export must be authorized for the entire view. Restrict diffs to authorized endpoints and base. No historical schema, role change or snapshot restores revoked admission.",
        "Issue DSNs bound to DatabaseId, target kind and immutable ID. Local shorthand uses the default database. Neither a changed DSN nor SQL role membership can expand the scoped credential.",
        "Check expiry against authoritative time at or after the deadline. A credential expires independently of its branch. Revocation and TTL prevent new statements and later commit, including on existing pooled sessions.",
        "Authenticate remote traffic over TLS. Return secrets only at issuance. Redact them from logs, history, command diagnostics, pagination cursors and retry results."
    ]
    errors = { invalid_scope = "Reject ambiguous, unauthorized or expired targets without revealing inaccessible names or metadata." }
    preserves = [ref.invariant("protected_scope"), ref.invariant("scope_binding")]
}

ael.Operation(ref.component("control"), "request") {
    title = "Management request and response"
    statement = "Expose versioned JSON operations under /v1 with explicit database scope and stable results for automation."
    description = "GET /v1/requests/{id} returns the operator's import outcomes as well as database creation outcomes."
    interface = ref.interface("branch_api")
    pre = [
        "Use POST /v1/databases for creation, POST /v1/imports for independent import and GET /v1/requests/{id} for the operator's database creation outcomes. Database-relative paths use /v1/databases/{database} with DatabaseId and immutable resource IDs.",
        "A mutation carries request_id and its typed payload. Resolve CLI names including destination parents to IDs once before submission. Require authority to see occupied names in the destination namespace before testing availability. Deny creation independently of occupancy otherwise."
    ]
    post = [
        "POST /branches takes name, source_branch_id and optionally version or at, or a snapshot_id instead of a source. ttl_seconds is optional and positive. Bind a nested name to its authority parent_id independently of the source. Return id, name, source cut, head, protected, expires_at and a credential-free connection target.",
        "For a new customer root use template_branch_id and explicit version instead of other selectors in POST /branches. Require the template approval in manage and reject a TTL. PATCH /branches/{id} with protected true or false changes protection. Reject incompatible changes and attempts to drop, expire or unprotect main.",
        "GET /branches lists visible branches. PATCH /branches/{id} sets ttl_seconds from the change commit or clears it with null. A deadline already reached cannot be extended. DELETE /branches/{id} retires the identity. Expiry and deletion race through one retirement. Never retarget an old request to a reused name.",
        "POST /snapshots records name, branch_id and an optional cut. GET /snapshots lists pins. DELETE /snapshots/{id} releases one pin. GET /view resolves a branch and cut or a snapshot to a read-only connection pinned through close.",
        "GET /diff takes left and right endpoints, each with an optional cut. GET /history filters by branch_id, agent_id, run_id and version range. Return stable pages in committed order with an opaque cursor bound to caller, DatabaseId, typed target IDs, filters and pinned versions. Reauthorize each page.",
        "POST /grants takes principal, scope, rights, SQL role and optional expiry. DELETE /grants/{id} revokes. POST /credentials issues a scoped credential and DELETE /credentials/{id} revokes it. GET /requests/{id} returns the caller's recorded outcome subject to current permission.",
        "Persist successful outcomes with the effect and final business conflicts before replying. Concurrent identical retries converge. Retain IDs and terminal results for the database lifetime. Include request_id, operation, resource ID and committed version in the response.",
        "Authentication, authorization and malformed requests fail before admission and reserve no ID. An unknown result is nonterminal. After a recorded business rejection use a new ID for a changed intent. Use 2xx for success. For failures return a stable code, request_id when supplied and retry guidance. CLI maps failures to nonzero exit and preserves the code."
    ]
    errors = {
        invalid = "400 for inconsistent selectors, invalid TTL, malformed names or requests."
        forbidden = "401 for missing authentication, 403 for insufficient operation rights, 404 for absent or hidden resources."
        conflict = "409 for a visible occupied name, incompatible protection or TTL state, stale identity precondition or different payload under an earlier request_id."
        unavailable_version = "410 for a known authorized expired cut or cursor. Never advance to a different view."
        unavailable = "503 for missing authority or possible response loss. Query the outcome or retry the identical management request. A missing result alone does not prove abort."
    }
    calls = [
        ref.component("control").operation("provision"), ref.component("control").operation("manage"),
        ref.component("control").operation("access"), ref.component("control").operation("credential"),
        ref.component("control").operation("inspect"), ref.component("control").operation("export_branch"),
        ref.component("control").operation("import_branch")
    ]
    preserves = [ref.invariant("request_identity"), ref.invariant("scope_binding")]
}

ael.Operation(ref.component("control"), "command") {
    title = "Operate from the CLI"
    statement = "Map CLI operations to the management API with named targets or IDs, an explicit context and reusable request IDs."
    description = "Use request show REQUEST_ID to query the current database first. On a missing outcome (404), look up the operator outcome at GET /v1/requests/{id}. Keep recorded database decisions, including terminal rejections. Accept --operator only on request show to query the operator directly, even when both scopes have the same ID."
    interface = ref.interface("cli")
    post = [
        "Support start for local bootstrap, database create NAME, request show REQUEST_ID, branch ttl NAME --seconds SECONDS or --clear, and branch view NAME --at CUT for a read-only target.",
        "Support branch create NAME --from-template SOURCE --at VERSION for explicit template approval and creation, branch protect NAME and branch unprotect NAME.",
        "Support branch create NAME --from SOURCE [--at CUT] [--ttl SECONDS], list, drop, diff LEFT RIGHT, and branch create NAME --snapshot ID.",
        "Support snapshot create NAME --from SOURCE [--at CUT], list, drop and read-only connection details. Support access grant, access issue --grant ID --ttl SECONDS --output FILE, access revoke --grant ID or --credential ID and history filtered by agent and run.",
        "Before first send, persist the request key, resolved immutable target IDs and canonical nonsecret arguments locally. A retry reuses that payload even after name reuse. If lost, require original IDs or outcome lookup before replay. Return the selected immutable IDs and request ID for automation. Allow explicit --request-id and expose unresolved outcomes without automatically resubmitting SQL."
    ]
    calls = [ref.component("control").operation("request")]
    preserves = [ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Operation(ref.component("control"), "credential") {
    title = "Issue a scoped SQL credential"
    statement = "An administrator or the authenticated grantee can request a time-limited SQL credential for an active grant."
    interface = ref.interface("branch_api")
    pre = ["Supply grant_id, positive ttl_seconds and optional run_id. Require connect on a live branch or read on a named snapshot and a permitted SQL role."]
    post = [
        "Bind the credential to that principal, role, DatabaseId, target kind, immutable ID and run. Limit access to the intersection of current grant rights and SQL privileges. Honor the earliest applicable deadline.",
        "Return credential ID, expiry, username and connection target. Deliver the password once over the authenticated channel. The CLI writes it only to an explicitly selected private output destination.",
        "On retry return the original nonsecret metadata. If delivery was lost, revoke that ID and issue a replacement under a fresh request ID. Grant revocation invalidates all credentials derived from it."
    ]
    errors = { invalid_grant = "Reject a missing, expired, revoked or mismatched grant without creating a credential." }
    preserves = [ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Operation(ref.component("control"), "audit") {
    title = "Inspect committed activity"
    statement = "Associate committed SQL writes and lifecycle changes with DatabaseId, immutable target kind and ID, protection scope, principal, version, commit time and operation."
    post = [
        "Capture authenticated agent and run context when supplied. Distinguish caller labels from authenticated identity. Include source cut for forks and request_id for management changes.",
        "History follows database order across failover. Keep entries for retired identities within retention, while preserving access restrictions. Do not log raw SQL parameters, row contents or secrets.",
        "An aborted transaction adds no committed activity. Deduplicated management retries share a single activity entry."
    ]
    preserves = [ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Decision("foreground_priority") {
    title = "Protect production branches and recovery under contention"
    statement = "Reserve capacity for recovery and cancellation even when all foreground slots are occupied. At each contested foreground grant prefer eligible protected branches including main. Schedule them fairly by immutable branch identity so a continuously eligible branch cannot starve as grants recur. Work branches share spare capacity within their budgets."
    rationale = "Opening additional sessions or runs cannot multiply a production branch's share. Priority alone does not cancel executing work or promise a latency bound."
    governs = [ref.component("host"), ref.component("control")]
    motivated_by = [ref.requirement("agent_branches"), ref.requirement("self_host")]
}

ael.Flow("agent_pressure_cases") {
    title = "Resource pressure and expiry across parallel agents"
    description = "Test default foreground priority, authorization per fetch and a rolling 86400-second ordinary history window independently of named snapshots."
    statement = "Keep resource accounting consistent under database, branch, session and request churn. Apply configured priorities and budgets without compromising isolation, progress of recovery or retention."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("control").operation("admit")) { action = "Exhaust work capacity and enqueue main and recovery work. Preserve both reserves and deny an expired waiter on recheck." },
        "Queue a complete Simple Query on a live work branch before its deadline. Keep main writes ready across expiry. Refuse the queued write with fatal 57P01 before the backlog drains and retain only the main writes.",
        "Pipeline empty Queries on another connection to the expired branch. Preserve each empty response and allow a ready main write to finish before that pipeline drains.",
        "Keep unrelated protected writes queued while a work branch expires during a lock wait. Deny the suspended statement before the backlog drains, without committing its prefix. Under the same pressure complete cancellation of a queued Query before granting its successor.",
        "With protected work ready, send Flush and an extended Parse on a work branch. Keep Parse queued, cancel it with 57014 and skip Bind and Execute through Sync. Report idle exactly once and preserve the rows.",
        "Hold 32 idle local operator connections and queue a GET /v1/context on the next connection. Keep serving SQL and wait without busy polling while full. When one peer disconnects, serve the queued request with HTTP 200 and the original administrator context.",
        "Track simultaneous sessions and runnable queries, memory grants, spill and private run bytes, pinned obsolete bytes, outstanding object requests and unsynced WAL separately. Attribute work to immutable database and branch IDs within their protection scopes. Avoid counting the same shared run repeatedly as physical allocation.",
        "Fill available execution slots with scans on independent child branches. Submit another branch request, a main write, a cancellation and a recovery action. Verify recovery and cancellation remain runnable. At the next shared grant admit the eligible main write before the waiting branch. Once spare capacity returns, let eligible branch work proceed. Observe queue time and admission separately for each. Run again with one run distributed across many child branches and with the same name in another customer scope and another database.",
        "Bound waiting and in-flight reservations. At admission and dispatch recheck validity and deadline against the original identity. A cancelled or expired queued operation has no effects. On error or disconnect release its reservations exactly once. Never release a pin still owned by a reader or a descendant.",
        "At a branch deadline, refuse a relation probe before it can queue or resume. If clock synchronization fails, release the failed statement's locks, wait and reader. Reject a mismatched statement timestamp after recording crossed deadlines for this database. Reject foreign access before touching the clock. After a durable refusal, restart with an earlier clock and deny the expired branch.",
        "Interrupt an admitted write before commit and revoke its grant. Deny commit if authority has been lost at the commit decision. If already committed, preserve it across response loss. No automatic SQL retry. Recheck each management page independently even when the original endpoint versions remain pinned.",
        "Run a read across expiry, resume a suspended result, request a new statement and reconnect using the retired identity after creating a branch of the same name. Finish only the executing fetch on its stable snapshot up to its requested limit (all remaining rows for Execute(0)). Deny the next Execute or SQL FETCH before advancing or returning rows, including requests sent before expiry but dispatched at or after it. Repeat for credential expiry, revocation and branch expiry. Never use buffered rows or a surviving portal to bypass this check.",
        "At the default accept exactly 24 hours ago, reject one tick earlier and reject future cuts. Verify a separately authorized named snapshot beyond the window. Set the history window to zero, a positive value and a shorter value while snapshots, children and active readers exist. Check the predecessor at the lower bound, exact-boundary ties and explicit pins. An expired ordinary selector must not silently resolve to a newer version."
    ]
    satisfies = [ref.requirement("agent_branches"), ref.requirement("branch_history")]
    preserves = [ref.invariant("scope_binding"), ref.invariant("reachable_history"), ref.invariant("safe_wake")]
}

impl.Bind(ref.flow("agent_pressure_cases")) {
    verified_by = [
        impl.file("formal/local_workspace.py", purpose = "With 32 idle operator peers and one queued request, check SQL progress, observe the release process sleeping while the request waits and verify its HTTP response after one disconnect."),
        impl.file("formal/Admission.tla", purpose = "Interleave two fetches, loss of authority, a main request and independent recovery."),
        impl.file("formal/Admission.cfg", purpose = "Check dispatch order, expiry safety, completion and progress under weak fairness."),
        impl.file("formal/ProtectedAdmission.tla", purpose = "Check that expiry denial stays enabled for queued and lock-blocked requests under recurring protected grants."),
        impl.file("formal/ProtectedAdmission.cfg", purpose = "Require independent progress for denial, cancellation and recovery."),
        impl.file("formal/admission_send.c", purpose = "Pause the release process after selected socket writes to observe cancellation and expiry during a protected burst."),
        impl.file("formal/protected_admission.py", purpose = "Under local socket pressure check main before work, spare grants during lock waits, cancellation with one spare descriptor and a queued write across expiry. Cancel a queued Simple Query and a Parse following Flush."),
        impl.file("formal/HistoryWindow.lean", purpose = "Prove the inclusive elapsed-time boundary and preservation of the latest eligible state across trimming.")
    ]
}
