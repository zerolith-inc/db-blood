import ael
import ael.ref
import ael.impl

ael.Requirement("self_host") {
    title = "Self-hosted Phase 1"
    statement = "Run one Linux executable locally, with an existing S3-compatible bucket, or as a three-node replicated group with object storage. No hosted control plane is required."
    description = "Idle suspension is optional and off by default. Always verify recovery and reauthorization before serving. Operators can distinguish the acknowledged WAL position from the independently restorable object-store position."
}

ael.Decision("blood_engine") {
    title = "Keep the current Phase 1 implementation runnable during redesign"
    statement = "Keep the Blood product in the root package with its existing default shell, builds, tests and release commands until the Rust successor passes cutover review. Isolate the Rust comparison fixtures from both engines."
    rationale = "Retain a working baseline for behavior and cost comparisons. Use independent PostgreSQL observations, models and regression inputs to check the product guarantees."
    governs = [
        ref.component("host"), ref.component("postgres"), ref.component("control"),
        ref.component("branches"), ref.component("transactions"), ref.component("commit"), ref.component("storage")
    ]
    motivated_by = [ref.requirement("self_host")]
}

ael.Decision("next_engine") {
    title = "Redesign the engine before implementing it in Rust"
    statement = "Use Rust for the next self-hosted engine. Specify its acceptance from public interfaces, PostgreSQL behavior, branch and transaction semantics, authorization, durability, recovery and performance requirements. Design the internals independently."
    description = "Keep the current acceptance graph and pins for Blood. When a clause mixes a guarantee with a mechanism, restate the guarantee and its distinguishing failure in the successor contract before implementation. Existing component boundaries, algorithms, formats and internal test steps have no automatic force in the successor."
    rationale = "Reuse mature systems components for general infrastructure and reserve engine work for visibility, planning, isolation and durability. Validate cost and compatibility on real entry points before switching the default product."
    rejected_alternatives = {
        mechanical_translation = "Reproduces separate planning paths and serial admission while paying for a full port."
        immediate_cutover = "Loses the runnable baseline before product checks and fault injection cover the new implementation."
    }
    governs = [
        ref.component("host"), ref.component("postgres"), ref.component("control"),
        ref.component("branches"), ref.component("transactions"), ref.component("commit"), ref.component("storage")
    ]
    motivated_by = [ref.requirement("self_host"), ref.requirement("pg_semantics"), ref.requirement("fork_visibility"), ref.requirement("recover_committed_prefix")]
}

ael.Component("host") {
    title = "Storage and compute lifecycle"
    statement = "Manage database compute, durable WAL, shared immutable storage and disposable caches under one database authority."
    uses = [ref.component("transactions"), ref.component("commit"), ref.component("branches"), ref.component("storage")]
    satisfies = [ref.requirement("self_host"), ref.requirement("recover_committed_prefix")]
    preserves = [ref.invariant("restorable_root"), ref.invariant("safe_wake")]
}

impl.Bind(ref.component("host")) {
    owns = [impl.glob("pkg/host/**"), impl.glob("server.blood"), impl.glob("operator.blood"), impl.glob("management.blood"), impl.glob("access.blood"), impl.glob("transport.blood"), impl.glob("pkg/tls/**"), impl.glob("member.blood"), impl.glob("single.blood"), impl.glob("pkg/runtime/s3.c"), impl.glob("pkg/objectstore/**")]
}

ael.Invariant("restorable_root") {
    title = "Verified restore boundary"
    statement = "An advertised external restore point identifies a published checkpoint and a contiguous committed suffix with all transitively required data durable in object storage."
    description = "Local-only mode has no external restore point. Only a validated publication record advances the external position. Never infer it from file names or upload order."
    scope = [ref.component("host")]
}

ael.Invariant("safe_wake") {
    title = "Safe restart and optional wake"
    statement = "Suspension cannot lose committed state or interrupt active transactions. After restart, failover or wake no request observes stale authority, an incomplete replay or a revived expired branch."
    scope = [ref.component("host")]
}

ael.Operation(ref.component("host"), "archive") {
    title = "Publish an external restore point"
    statement = "Asynchronously persist immutable runs, manifests and committed WAL under a database-specific prefix. Publish the restore record only after checking its dependencies and commit evidence."
    calls = [ref.component("storage").operation("rewrite"), ref.component("branches").operation("checkpoint")]
    post = ["Retain the prior restore point until its replacement is independently recoverable. Protect published roots during GC."]
    errors = { interrupted = "Keep the last complete boundary visible. Retry safely without making client commit success depend on an upload." }
    preserves = [ref.invariant("restorable_root")]
}

ael.Operation(ref.component("host"), "restore") {
    title = "Restore from external storage"
    statement = "On explicit disaster restore to an isolated target, validate the selected published root and replay only through the advertised external position."
    calls = [ref.component("commit").operation("recover")]
    post = ["Report the restored position. Never present an older archive as an up-to-date restart of the original writer."]
    errors = { incomplete = "Refuse a corrupt or incomplete dependency chain. Do not silently restore an earlier position." }
    preserves = [ref.invariant("restorable_root")]
}

ael.Operation(ref.component("host"), "suspend") {
    title = "Suspend idle compute"
    statement = "When supported and enabled, after the configured idle interval, serialize admission with draining and release idle compute and disposable caches."
    pre = ["No active transaction, pinned statement or unresolved publication depends on the compute being released."]
    post = ["Keep the wake listener, WAL durability, quorum duties and all recovery roots available."]
    errors = { busy = "Cancel suspension or queue the arriving work for wake. Never discard work to reach idle." }
    preserves = [ref.invariant("safe_wake")]
}

ael.Operation(ref.component("host"), "resume") {
    title = "Resume a database"
    statement = "Coalesce concurrent arrivals during restart, leadership change or optional wake. Establish authority and restore the current committed prefix before allowing admission."
    calls = [ref.component("commit").operation("recover")]
    post = ["A running database reuses its current authoritative view. A cold cache reads verified files on demand."]
    errors = { unavailable = "Block or fail if authority or necessary durable state is missing. Never serve an earlier external restore point as current." }
    preserves = [ref.invariant("safe_wake")]
}

impl.Bind(ref.invariant("restorable_root")) {
    verified_by = [
        impl.file("formal/durable_space.c", purpose = "Supply bounded writer filesystem samples to the release server during an outage."),
        impl.file("pkg/commit/cutover_space_tests.blood", purpose = "Require one additional file at rotation for an existing receipt or a held archive copy, independently of replay reservations."),
        impl.file("pkg/host/space_tests.blood", purpose = "Check capacity before checkpoint, clock frames and appends across rotation with a pinned replay."),
        impl.file("formal/restore_status.py", purpose = "Compare live SQL and checkpoint cuts with verified S3 replay, missing objects, selector loss and interrupted uploads. Kill status at the selector recheck and verify no replay writes or store changes."),
        impl.file("formal/SingleServer.tla", purpose = "Bound one SQL commit during a pinned transfer, crash or finish, retry and restore from the selected prefix."),
        impl.file("formal/ha_server.py", purpose = "Exercise majority SQL and a branch fork during paused object writes, multi-megabyte catch-up, concurrent current and stale operator logins during promotion and restart, stale leader fencing, offline restart, loss of all three disks and exact verified restore."),
        impl.file("formal/single_server.py", purpose = "Hold a WAL PUT during SQL commits, recover offline, retry and restore only the explicit selected cut after source loss. Check read-only pin pressure and independent foreground admission failures."),
        impl.file("pkg/objectstore/objects_tests.blood", purpose = "Check exact local reads, extent probes and conditional writes independently of archive keys."),
        impl.file("pkg/objectstore/list_xml_tests.blood", purpose = "Check strict S3 ListObjectsV2 XML parsing, entity and namespace validation, ordering, BOM/CRLF handling and continuation-token encoding."),
        impl.file("pkg/host/restore_tests.blood", purpose = "Require the full uploaded object extent even for a selected empty WAL prefix."),
        impl.file("pkg/branches/restore_tests.blood", purpose = "Check incremental checkpoint validation and byte-preserving installation after WAL replay."),
        impl.file("pkg/wal/frame_tests.blood", purpose = "Validate surplus frame and change boundaries without fetching their values."),
        impl.file("pkg/host/archive_scratch_tests.blood", purpose = "Reject a different database before reclaiming interrupted verification scratch."),
        impl.file("pkg/host/selector_tests.blood", purpose = "Require local publication exclusion and durable selector visibility before reporting the restore point."),
        impl.file("formal/LiveArchive.tla", purpose = "Interleave one pinned upload, one commit and one rotation. Check selector safety and retry after GC with and without a PUT reply."),
        impl.file("formal/publication_guard.py", purpose = "Preserve a recoverable selection across loss of a prepared dependency and changes to a quiescent writer during publication."),
        impl.file("formal/s3_restore.py", purpose = "Check anonymous S3 GETs, conditional publication, delayed writers, exact replay after source loss, reopening and refusal without local substitution."),
        impl.file("formal/negative/restore_start.py", purpose = "After source loss, boot the published SQL store with the same database ID and retain a new write across restart."),
        impl.file("formal/archive_restore.py", purpose = "Check exact external replay bounds and rejection of incomplete checkpoint and WAL files using Blood local storage in isolation."),
        impl.file("formal/archive_gc.py", purpose = "Restore only cuts with all dependencies and a contiguous log.")
    ]
    unverified = [impl.Gap { reason = "Exercise authenticated remote storage, physical storage failure during transfer and fresh-host restore outside loopback." }]
}

impl.Bind(ref.invariant("safe_wake")) {
    verified_by = [
        impl.file("formal/quorum_tcp.py", purpose = "Start the release WAL listener on distinct addresses and recover independent member directories after process failure."),
        impl.file("formal/ha_server.py", purpose = "Exercise majority SQL and a branch fork during paused object writes, multi-megabyte catch-up, concurrent current and stale operator logins during promotion and restart, stale leader fencing, offline restart, loss of all three disks and exact verified restore."),
        impl.file("formal/single_server.py", purpose = "Hold a WAL PUT during SQL commits, recover offline, retry and restore only the explicit selected cut after source loss. Check read-only pin pressure and independent foreground admission failures."),
        impl.file("formal/local_process.py", purpose = "Check local startup, single-writer exclusion, durable commit with one free descriptor, cancellation under connection pressure, ordinary connections after limit restoration, shutdown, stable storage and database identities across restart and damaged-store refusal through the release executable."),
        impl.file("pkg/host/restore_parent_tests.blood", purpose = "Refuse restore before staging if the parent of the destination cannot be synchronized."),
        impl.file("pkg/host/single_restore_parent_tests.blood", purpose = "Fail single_s3 restore before fetching dependencies if syncing the destination parent fails."),
        impl.file("pkg/host/local_tests.blood", purpose = "Check exclusive local bootstrap, stable identities, directory shape and refusal of damaged, foreign or mismatched state on Linux. Fail before initializing state if the directory containing the new data root cannot be synced."),
        impl.file("formal/MemberStart.tla", purpose = "Check HA initialization and retry across the archive check, local allocation, a concurrent claim, unsynced rename and durable selector cuts, followed by one recovery attempt."),
        impl.file("formal/MemberStart.cfg", purpose = "Require the first selector to admit only the original member after its archive claim, no local file before the archive check, and no claim after a refusal."),
        impl.file("pkg/replication/identity_tests.blood", purpose = "Stop initial member publication before and after selection. Refuse local or foreign authority without modifying either generation."),
        impl.file("formal/wake.py", purpose = "Resume exactly once with current permissions and the restored version.")
    ]
    unverified = [impl.Gap { reason = "Local bootstrap, exclusion and restart are checked on the Blood server. Check stable IDs through the management API and invalid memberships in replicated mode. Extend the operator connection races to branch grants, TTL expiry and name reuse. Race active transactions with optional suspension when supported." }]
}

ael.Config(ref.component("host"), "deployment") {
    title = "Deployment profiles"
    statement = "Select a persistent data directory and a compatible durability profile before opening the store."
    values = ["local", "single_s3", "ha_s3"]
    default = "local"
    set_at = "boot"
    description = "local uses one disk with synchronized WAL and local checkpoint files. single_s3 uses the same WAL guarantee and asynchronous object storage. ha_s3 uses three independent durable WAL replicas, majority commit and asynchronous object storage."
}

ael.Config(ref.component("host"), "idle_seconds") {
    title = "Idle suspension interval"
    statement = "Zero disables automatic suspension. Only hosts offering idle suspension accept a positive interval. Reject unsupported positive values explicitly."
    set_at = "dynamic"
    default = "0"
    description = "Measure elapsed idle time with a monotonic clock. An open transaction counts as active. Keep session state for idle connections or wait for their release."
}

ael.Operation(ref.component("host"), "start") {
    title = "Start or reopen a database"
    statement = "zerolith start opens a local data directory and listens on loopback for PostgreSQL clients on port 5432 by default."
    description = "Initialize a private local directory only when it has no entries. Persist a fresh globally unique database ID. Reopen only with that same ID bound to the recovered journal. Never replace a missing identity or journal, even after interrupted initialization."
    post = [
        "Lock the directory against concurrent writers. Distinguish a new empty store from restart. Validate identity, format, profile and durable membership before accepting work.",
        "Both S3 profiles take an existing endpoint, bucket and isolated prefix with credentials supplied separately. Require verifiable reads, range reads, immutable writes and safe publication under one authority.",
        "HA requires stable distinct member IDs, peer addresses and independent WAL directories. Reopening one replica alone cannot bootstrap a different cluster or force local mode.",
        "Report readiness only after recovery and authority checks. On graceful shutdown stop admission, drain or abort open transactions and retain the synchronized prefix."
    ]
    errors = { invalid = "Reject ambiguous existing storage, incompatible profiles, conflicting membership or unusable configuration without reformatting the directory or replacing a remote root." }
    calls = [ref.component("commit").operation("recover")]
    satisfies = [ref.requirement("self_host")]
    preserves = [ref.invariant("safe_wake"), ref.invariant("local_replay_prefix")]
}

ael.Operation(ref.component("host"), "status") {
    title = "Report durability and capacity"
    statement = "zerolith status exposes scoped readiness, profile, authority, replica health, committed position, local persistence, archive coverage and effective retention."
    post = [
        "Restrict database-wide status and capacity to database administrators. Report branch and database IDs, compute state, WAL bytes, run bytes, cache usage, active pins, pending uploads and the oldest accessible position. Distinguish unknown from zero.",
        "During upload failure report degraded archive health, retain uncovered WAL and bound pending work. Apply backpressure or refuse work before exhausting safe durable space. Never delete protected history to admit writes.",
        "On local disk loss only explicitly archived history is externally recoverable. Report a missing archive as unavailable. Do not claim zero data loss after destruction of the sole disk or a replicated majority."
    ]
    preserves = [ref.invariant("restorable_root")]
}
