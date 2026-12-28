import ael
import ael.ref
import ael.impl

ael.Requirement("agent_branches") {
    title = "Isolated agent workspaces"
    statement = "An agent can create, list, connect to, inspect and retire bounded-lifetime branches through the same management API used by the CLI."
    description = "Scope access and history to tenant, database and immutable branch identity. Support independent agents and runs on one host."
}

ael.Interface("branch_api") {
    title = "Branch management API"
    statement = "Expose branch identities, scoped connection details, snapshots, diffs and operation history. Mutations accept stable request identifiers."
    mechanism = "api"
    delivery = "A caller can retry an unknown management outcome with the original request identifier."
}

ael.Component("control") {
    title = "Tenant and branch management"
    statement = "Enforce permissions and branch lifetimes for SQL connections and management operations."
    implements = [ref.interface("branch_api"), ref.interface("cli")]
    uses = [ref.component("branches"), ref.component("commit"), ref.component("host")]
    satisfies = [ref.requirement("agent_branches")]
    preserves = [ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Invariant("scope_binding") {
    title = "Authority follows identity"
    category = "security"
    statement = "Every operation requires current permission on its target identities. A grant never follows a reused name or confers authority over sibling or ancestor heads."
    description = "Check permissions at admission and dispatch of each statement and each fetch, and validate write authority at commit. Only the executing fetch may finish on its pinned view after authority expires."
    scope = [ref.component("control")]
}

ael.Invariant("request_identity") {
    title = "One management effect per request"
    statement = "An admitted management request binds its ID to one payload and terminal result across response loss, restart and failover."
    description = "Scope by parent resource and principal. Record terminal business rejections such as a duplicate name as well as successful effects. Persist a successful result and mutation in the same commit. Never replay a mutation against a different identity. This does not deduplicate SQL submissions."
    scope = [ref.component("control")]
}

ael.Operation(ref.component("control"), "admit") {
    title = "Admit a connection"
    statement = "Authenticate the caller and validate the requested branch or independent named snapshot and credential lifetime before admitting a session."
    calls = [ref.component("host").operation("resume")]
    post = ["After any wake, revalidate permissions, expirations and the same identity before exposing data."]
    errors = { expired = "Deny expired credentials and expired branches even if cleanup is pending." }
    preserves = [ref.invariant("scope_binding")]
}

ael.Operation(ref.component("control"), "manage") {
    title = "Manage a workspace"
    statement = "Create or drop a branch, manage named snapshots, set a branch TTL, or grant and revoke branch-specific access under current management permissions."
    interface = ref.interface("branch_api")
    calls = [
        ref.component("branches").operation("fork"), ref.component("branches").operation("drop"),
        ref.component("branches").operation("pin"), ref.component("branches").operation("restore"),
        ref.component("commit").operation("publish")
    ]
    post = [
        "A successful creation returns the fresh identity, source cut and connection target. A retry after reauthorization reports the original outcome without renewing access.",
        "Record caller, agent and run when present, request, target, operation and committed version. Never record credentials in history.",
        "At TTL expiry block new work and retire the identity through the same drop operation, preserving all dependent cuts."
    ]
    errors = { conflict = "Reject reuse of a request identifier with a different operation or payload." }
    preserves = [ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Operation(ref.component("control"), "inspect") {
    title = "Inspect workspaces"
    statement = "List authorized branches, inspect history by agent or run, and read snapshots and diffs only with permission on all requested views."
    interface = ref.interface("branch_api")
    calls = [ref.component("branches").operation("snapshot"), ref.component("branches").operation("diff")]
    preserves = [ref.invariant("scope_binding")]
}

impl.Bind(ref.invariant("scope_binding")) {
    verified_by = [
        impl.file("pkg/executor/history_tests.blood", purpose = "Bind historical SQL to the original branch or named pin. Check TTL within a batch, independent source retirement and name reuse after release. Authorization is external."),
        impl.file("formal/local_workspace.py", purpose = "Use the private local operator socket and SCRAM SQL sessions to check explicit database scope, branch name and ID admission, stale sessions, main protection, expiry before commit and exactly one automatic retirement before the next independent edit."),
        impl.file("pkg/cli/client_tests.blood", purpose = "Scope CLI reads to the current database, distinguish branches and snapshots and encode opaque outcome IDs as path segments."),
        impl.file("pkg/cli/command_tests.blood", purpose = "Preserve names and explicit IDs for branch view NAME --at CUT and snapshot view NAME. Require a version or time only for a branch and reject mutation requests for both reads."),
        impl.file("formal/Listing.lean", purpose = "Prove selection of exactly the permitted live roots, preserving strict ID order independently of permission order and duplicates."),
        impl.file("pkg/control/list_tests.blood", purpose = "List branches and independent pins with supplied ID permissions. Check current heads, deadlines, name reuse, release, failed sync and clock rollback across file recovery."),
        impl.file("pkg/control/dispatch_tests.blood", purpose = "For an already authorized caller, observe expiry during outcome lookup and deny access after restart and clock rollback. Observe deadlines before rejecting an invalid payload, route or outcome ID. Propagate clock synchronization failures on submission and lookup. Covers branch deadlines only."),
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
        impl.file("pkg/pgwire/startup_tests.blood", purpose = "Check PostgreSQL startup against the available database names, including rejection of trial when only main is available, and SCRAM-SHA-256 against the RFC 7677 exchange."),
        impl.file("formal/local_process.py", purpose = "Require explicit SCRAM authentication even for the local administrator and isolate simultaneous transactions. Check the recovered WAL commit time after a clock tick during direct and resumed Simple Queries."),
        impl.file("pkg/executor/owner_tests.blood", purpose = "Keep simultaneous and reopened engines distinct even when their local transaction numbers and branch IDs match."),
        impl.file("formal/AuthorityRetry.tla", purpose = "進行中の取得単位で止まり次回取得を拒否する。")
    ]
    unverified = [impl.Gap { reason = "Exercise actual SQL and API access across tenants, revocation, credential expiry, name reuse and wake-up." }]
}

impl.Bind(ref.component("control")) {
    owns = [impl.glob("pkg/control/**"), impl.glob("pkg/cli/**"), impl.glob("pkg/http/**")]
}

impl.Bind(ref.invariant("request_identity")) {
    verified_by = [
        impl.file("formal/local_workspace.py", purpose = "Drive the release CLI and an independent HTTP client against the same store. Retain the fork and a recorded conflict through restart, then retry a named drop after name reuse. Compare fork receipts with retries and both lookup clients for long ASCII and escaped UTF-8 IDs. Keep an unambiguous request ID on early CLI errors, including a missing option value and an invalid show option."),
        impl.file("formal/CommandReplay.tla", purpose = "Interleave one drop or TTL request, interruption, name reuse, lost requests and replies, and loss of the local record."),
        impl.file("formal/CommandReplay.cfg", purpose = "Require the original durable target before send, refuse changed name retries and distinguish lookup from replay."),
        impl.file("pkg/cli/client_tests.blood", purpose = "Require a saved binding before sending a named drop, inject request and response loss against real control dispatch, reuse the name and replay without listing. Reject named retries without a journal and interrupted sync before submission. On transport loss or 503 return request_id and target_id separately from terminal results. After journal loss, query the outcome and replay by the returned ID despite name reuse."),
        impl.file("pkg/cli/replay_tests.blood", purpose = "Reopen private CLI journals, bind named retries to the original ID and payload, and reject missing records, mismatched context, corruption and concurrent opens."),
        impl.file("formal/Command.lean", purpose = "Recover the selected resource kind, ID and action from typed CLI routes and bodies, preserving explicit request and resource IDs."),
        impl.file("pkg/cli/command_tests.blood", purpose = "Resolve branch and snapshot selectors separately and decode CLI mutations through the management API. Preserve an explicitly assigned leading hyphen in a request ID without consuming a following flag. Reject ambiguous options, changed IDs and unsupported commands."),
        impl.file("pkg/control/dispatch_tests.blood", purpose = "Dispatch six JSON mutations for an already authorized actor and database. On clock rollback, replay known results and return 503 for new decisions without reserving the ID. Check durable receipts, another run, principal isolation, invalid input, changed payloads and lost replies on a real file store. Confirm that observing expiry on rejected input leaves the request ID free and consumes no operation version."),
        impl.file("pkg/http/frame_tests.blood", purpose = "Before management admission, deliver only one complete local HTTP/1.1 frame. Check every split of independent client requests and a UTF-8 response, exact byte counts, bounded lengths and rejection of ambiguous framing. Check a full-size percent-encoded outcome ID separately from the ordinary header budget. This does not check authorization or replay."),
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
        impl.file("formal/AuthorityRetry.tla", purpose = "元の不変IDと記録済みの決定を一度だけ使う。")
    ]
    unverified = [impl.Gap { reason = "Replay concurrent management requests and lost responses through real recovery and failover." }]
}

ael.Interface("cli") {
    title = "Server and agent commands"
    statement = "One zerolith executable provides start, status, branch, snapshot, access, history and restore commands with machine-readable output."
    mechanism = "api"
    description = "Use the same validation, request identifiers, permissions and results as the management API. On --json write one JSON result to stdout, diagnostics to stderr and exit zero only on success."
}

ael.State(ref.component("control"), "registry") {
    title = "Tenant and database registry"
    statement = "A tenant owns isolated database identities, each with its own main branch, membership, scoped grants, request results and activity history."
    form = "store"
    persistence = "disk"
    concurrency = "mvcc"
    description = "A database identity namespaces versions, catalogs, caches, locks, WAL and objects. Independent databases may use identical names and keys. A branch belongs to exactly one database."
}

ael.Operation(ref.component("control"), "provision") {
    title = "Provision a database"
    statement = "The operator creates a tenant and a database with an initial administrator and an empty main branch."
    interface = ref.interface("branch_api")
    post = [
        "Return stable tenant, database and branch IDs. Reject duplicate names within one parent. Only a tenant administrator may create additional databases in that tenant.",
        "The local bootstrap creates one default tenant and database on an empty store. Restart reopens them by identity and never reinitializes damaged or incompatible data.",
        "The initial database administrator has admission, SQL administration and lifecycle rights on current and future branches and snapshots in that database. Authenticate the local operator explicitly. Loopback alone conveys no privilege.",
        "Reserve main against expiry and branch drop. Other names are nonempty case-sensitive UTF-8 path segments, unique among live branches in that database."
    ]
    writes = [ref.component("control").state("registry")]
    errors = { denied = "A caller with a branch grant alone cannot list tenants or provision databases." }
    preserves = [ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Operation(ref.component("control"), "access") {
    title = "Delegate restricted access"
    statement = "Grant an authenticated principal explicit rights on a database, branch or named snapshot, optionally bounded by expiry and agent run."
    interface = ref.interface("branch_api")
    post = [
        "Default deny. Database administrators manage grants. Branch rights are connect, read, write, schema, fork, export, history and manage. Snapshot rights are read, export and manage. Database rights include create_branch. A fork needs fork and export on the source plus create_branch on the database.",
        "Require export for named snapshot creation and export plus create_branch for restore. The database administrator grants access to new targets. Creation alone does not confer admission. A grantee with source export must be authorized for the entire view. Restrict diffs to authorized endpoints and base. No historical schema, role change or snapshot restores revoked admission.",
        "Issue branch-specific DSNs bound to tenant, database and immutable target. Local shorthand uses the default tenant and database. A scoped credential cannot select another target by changing the DSN.",
        "Check expiry against authoritative time at or after the deadline. A credential expires independently of its branch. Revocation and TTL prevent new statements and later commit, including on existing pooled sessions.",
        "Authenticate remote traffic over TLS. Return secrets only at issuance. Redact them from logs, history, command diagnostics, pagination cursors and retry results."
    ]
    errors = { invalid_scope = "Reject ambiguous, unauthorized or expired targets without revealing inaccessible names or metadata." }
    preserves = [ref.invariant("scope_binding")]
}

ael.Operation(ref.component("control"), "request") {
    title = "Management request and response"
    statement = "Expose versioned JSON operations under /v1 with explicit database scope and stable results for automation."
    interface = ref.interface("branch_api")
    pre = [
        "Use POST /v1/tenants and POST /v1/tenants/{tenant}/databases for provisioning. For existing databases use /v1/tenants/{tenant}/databases/{database} and immutable resource IDs.",
        "A mutation carries request_id and its typed payload. Scope provisioning retries to the caller and parent. Resolve any CLI name to an ID once before submission."
    ]
    post = [
        "POST /branches takes name, source_branch_id and optionally version or at, or a snapshot_id instead of a source. ttl_seconds is optional and positive. Return id, name, source cut, head, expires_at and a credential-free connection target.",
        "GET /branches lists visible branches. PATCH /branches/{id} sets ttl_seconds from the change commit or clears it with null. A deadline already reached cannot be extended. DELETE /branches/{id} retires the identity. Expiry and deletion race through one retirement. Never retarget an old request to a reused name.",
        "POST /snapshots records name, branch_id and an optional cut. GET /snapshots lists pins. DELETE /snapshots/{id} releases one pin. GET /view resolves a branch and cut or a snapshot to a read-only connection pinned through close.",
        "GET /diff takes left and right endpoints, each with an optional cut. GET /history filters by branch_id, agent_id, run_id and version range. Return stable pages in committed order with an opaque cursor bound to caller, filters and pinned versions. Reauthorize each page.",
        "GET /diff requires immutable left and right IDs. Independently allow left_version or left_at and right_version or right_at (seconds), otherwise use each head. A positive limit counts whole changes across left then right. Always fit the 64 MiB local JSON response limit. If the next change cannot fit on its own page, return 413 too_large without skipping it.",
        "Return an opaque cursor only when more changes remain. Repeat the original IDs, selectors and limit with cursor. Pin the base and both endpoints, recheck both live IDs and the operator context on every fetch and preserve retries, including the last page. Local cursors expire on restart, timeout or bounded eviction.",
        "POST /grants takes principal, scope, rights, SQL role and optional expiry. DELETE /grants/{id} revokes. POST /credentials issues a scoped credential and DELETE /credentials/{id} revokes it. GET /requests/{id} returns the caller's recorded outcome subject to current permission.",
        "Persist successful outcomes with the effect and final business conflicts before replying. Concurrent identical retries converge. Retain IDs and terminal results for the database lifetime. Include request_id, operation, resource ID and committed version in the response.",
        "Authentication, authorization and malformed requests fail before admission and reserve no ID. An unknown result is nonterminal. After a recorded business rejection use a new ID for a changed intent. Use 2xx for success. For failures return a stable code, request_id when supplied and retry guidance. CLI maps failures to nonzero exit and preserves the code."
    ]
    errors = {
        invalid = "400 for inconsistent selectors, invalid TTL, malformed names or requests."
        forbidden = "401 for missing authentication, 403 for insufficient operation rights, 404 for absent or hidden resources."
        conflict = "409 for an occupied name, stale identity precondition or different payload under an earlier request_id."
        unavailable_version = "410 for a known authorized expired cut or cursor. Never advance to a different view."
        unavailable = "503 for missing authority or possible response loss. Query the outcome or retry the identical management request. A missing result alone does not prove abort."
    }
    calls = [
        ref.component("control").operation("provision"), ref.component("control").operation("manage"),
        ref.component("control").operation("access"), ref.component("control").operation("credential"),
        ref.component("control").operation("inspect")
    ]
    preserves = [ref.invariant("request_identity"), ref.invariant("scope_binding")]
}

ael.Operation(ref.component("control"), "command") {
    title = "Operate from the CLI"
    statement = "Map CLI operations to the management API with named targets or IDs, an explicit context and reusable request IDs."
    interface = ref.interface("cli")
    post = [
        "Support tenant create NAME, database create NAME, request show REQUEST_ID, branch ttl NAME --seconds SECONDS or --clear, and branch view NAME --at CUT for a read-only target.",
        "Support branch create NAME --from SOURCE [--at CUT] [--ttl SECONDS], list, drop, diff LEFT RIGHT, and branch create NAME --snapshot ID.",
        "branch diff LEFT RIGHT accepts independent --left-version or --left-at and --right-version or --right-at, --limit and --cursor with the same semantics as GET /diff.",
        "Support snapshot create NAME --from SOURCE [--at CUT], list, drop and read-only connection details. Support access grant, access issue --grant ID --ttl SECONDS --output FILE, access revoke --grant ID or --credential ID and history filtered by agent and run.",
        "Before first send, persist the request ID, resolved immutable target IDs and canonical nonsecret arguments locally. A retry reuses that payload even after name reuse. If lost, require original IDs or outcome lookup before replay. Return the selected immutable IDs and request ID for automation. Allow explicit --request-id and expose unresolved outcomes without automatically resubmitting SQL."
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
        "Bind the credential to that principal, role, target ID and run. Limit access to the intersection of current grant rights and SQL privileges. Honor the earliest applicable deadline.",
        "Return credential ID, expiry, username and connection target. Deliver the password once over the authenticated channel. The CLI writes it only to an explicitly selected private output destination.",
        "On retry return the original nonsecret metadata. If delivery was lost, revoke that ID and issue a replacement under a fresh request ID. Grant revocation invalidates all credentials derived from it."
    ]
    errors = { invalid_grant = "Reject a missing, expired, revoked or mismatched grant without creating a credential." }
    preserves = [ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Operation(ref.component("control"), "audit") {
    title = "Inspect committed activity"
    statement = "Associate committed SQL writes and lifecycle changes with tenant, database, immutable target, principal, version, commit time and operation."
    post = [
        "Capture authenticated agent and run context when supplied. Distinguish caller labels from authenticated identity. Include source cut for forks and request_id for management changes.",
        "History follows database order across failover. Keep entries for retired identities within retention, while preserving access restrictions. Do not log raw SQL parameters, row contents or secrets.",
        "An aborted transaction adds no committed activity. Deduplicated management retries share a single activity entry."
    ]
    preserves = [ref.invariant("scope_binding"), ref.invariant("request_identity")]
}

ael.Decision("foreground_priority") {
    title = "Protect main and recovery under contention"
    statement = "By default protect capacity for main and recovery. Allow work branches to use spare foreground capacity within their budgets. At each contested grant prefer eligible main work over waiting work branches. Preserve capacity for recovery and cancellation even when all foreground slots are occupied."
    rationale = "Parallel agents can use idle capacity without delaying recovery or repeatedly overtaking a waiting main request. Priority alone does not cancel an executing request."
    governs = [ref.component("host"), ref.component("control")]
    motivated_by = [ref.requirement("agent_branches"), ref.requirement("self_host")]
}

ael.Flow("agent_pressure_cases") {
    title = "Resource pressure and expiry across parallel agents"
    description = "Test default foreground priority, authorization per fetch and a rolling 86400-second ordinary history window independently of named snapshots."
    statement = "Keep resource accounting consistent under tenant, branch, session and request churn. Apply configured priorities and budgets without compromising isolation, progress of recovery or retention."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("control").operation("admit")) { action = "Exhaust work capacity and enqueue main and recovery work. Preserve both reserves and deny an expired waiter on recheck." },
        "Track simultaneous sessions and runnable queries, memory grants, spill and private run bytes, pinned obsolete bytes, outstanding object requests and unsynced WAL separately. Attribute work to immutable tenant, database and branch IDs. Avoid counting the same shared run repeatedly as physical allocation.",
        "Fill available execution slots with scans on independent child branches. Submit another branch request, a main write, a cancellation and a recovery action. Verify recovery and cancellation remain runnable. At the next shared grant admit the eligible main write before the waiting branch. Once spare capacity returns, let eligible branch work proceed. Observe queue time and admission separately for each. Run again with one run distributed across many child branches and with the same name in another tenant.",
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
        impl.file("formal/Admission.tla", purpose = "Interleave two fetches, loss of authority, a main request and independent recovery."),
        impl.file("formal/Admission.cfg", purpose = "Check dispatch order, expiry safety, completion and progress under weak fairness."),
        impl.file("formal/HistoryWindow.lean", purpose = "Prove the inclusive elapsed-time boundary and preservation of the latest eligible state across trimming.")
    ]
}
