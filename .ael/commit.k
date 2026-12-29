import ael
import ael.ref
import ael.impl

ael.Requirement("recover_committed_prefix") {
    title = "Recover the committed prefix"
    statement = "Recovery preserves every acknowledged transaction in database order within the configured failure budget."
    description = "A later transaction can overwrite a key. The recovered history must still contain the earlier commit."
}

ael.Invariant("durable_before_ack") {
    title = "Durability before success"
    statement = "The database acknowledges a transaction only after durable commit and atomic publication to subsequent readers."
    scope = [ref.component("commit")]
}

ael.Invariant("register_order") {
    title = "Single key real-time order"
    statement = "Completed live-head autocommit reads and writes on one branch and key admit a sequential history respecting real-time precedence."
    description = "Overlapping operations can take either legal order. A dropped response leaves the commit outcome unknown. This guarantee does not imply serializability across statements."
    scope = [ref.component("commit")]
}

ael.Component("commit") {
    title = "Commit and recovery"
    statement = "One database orders commits and branch operations through a single leader across all its branches."
    uses = [ref.component("storage")]
    satisfies = [ref.requirement("recover_committed_prefix")]
    preserves = [ref.invariant("durable_before_ack"), ref.invariant("register_order"), ref.invariant("quorum_authority"), ref.invariant("local_replay_prefix"), ref.invariant("replicated_prefix")]
}

ael.Invariant("quorum_authority") {
    title = "Exclusive replicated authority"
    statement = "In replicated mode only the current majority-authorized leader may commit or serve fresh reads. Every new leader includes the entire previously committed prefix."
    scope = [ref.component("commit")]
}

ael.Operation(ref.component("commit"), "failover") {
    title = "Replace the write leader"
    statement = "After one replica fails, a communicating majority of the three WAL replicas establishes a fenced leader and recovers the committed prefix before resuming service."
    post = ["Once communication stabilizes, resume progress with two replicas. Reconcile a rejoining replica's divergent tentative suffix before serving from it."]
    errors = { no_quorum = "Stop committing and serving fresh reads until authority is reestablished. Never downgrade to local durability." }
    calls = [ref.component("commit").operation("recover")]
    preserves = [ref.invariant("quorum_authority"), ref.invariant("durable_before_ack")]
}

impl.Bind(ref.invariant("quorum_authority")) {
    verified_by = [
        impl.file("formal/quorum_tcp.py", purpose = "Require psql to receive no successful result on the isolated or superseded SQL leader. Distinguish an in-flight authorization from delayed requests and challenges across elections."),
        impl.file("formal/quorum_rejections.py", purpose = "Refuse foreign, obsolete and duplicate voters before promising and keep both existing majorities readable."),
        impl.file("quorumcheck.blood", purpose = "Use retained access for a fresh lookup before any other admission and contrast it with the original immutable reader. Exercise row lock retries."),
        impl.file("formal/quorum_sql.py", purpose = "Isolate the old leader before a direct live read, head, conflict lookup or wait retry. Deny fresh SQL and a staged COMMIT while the peer is unreachable after another pair has published a new value."),
        impl.file("replicated_sql_tests.blood", purpose = "Reject a staged commit and fresh SQL on the isolated leader after promotion and refuse reads on loss of the new peer."),
        impl.file("formal/TcpDecision.tla", purpose = "Freeze only the exact result authorized while the TCP voter holds its ballot and the leader is waiting."),
        impl.file("formal/PeerDecision.tla", purpose = "Fence a decision when the waiting member disappears even if its peer has not observed a newer epoch."),
        impl.file("formal/quorum_process.py", purpose = "Reject delayed requests on a lone member and fence old fresh reads across loss, restart and pair change."),
        impl.file("formal/Quorum.tla", purpose = "Allow only a leader with a current majority to respond.")
    ]
    unverified = [impl.Gap { reason = "Extend the local three-process authority test to independent hosts with real network partitions, crashes and delayed old-leader traffic." }]
}

ael.Assumption("surviving_log") {
    title = "Durable media survives"
    statement = "Synchronized WAL survives process failure on one host or the loss of one replica in a three-node group."
    if_broken = "Losing the sole disk or a majority can lose committed data beyond the last externally recoverable position."
}

ael.Decision("database_commit_order") {
    title = "Database-wide commit order"
    statement = "One fenced leader assigns increasing database-local versions to commits, forks, drops and checkpoint publications."
    rationale = "A single order makes the fork and its retention pin indivisible while allowing concurrent execution on different branches."
    governs = [ref.component("commit")]
    motivated_by = [ref.requirement("recover_committed_prefix")]
    assumes = [ref.assumption("surviving_log")]
}

ael.State(ref.component("commit"), "history") {
    title = "Ordered durability log"
    statement = "The log records branch identity and transaction boundaries so recovery can distinguish the committed prefix from tentative entries."
    form = "log"
    persistence = "disk"
    concurrency = "append_only"
    description = "Local mode synchronizes a WAL on the host. HA mode also requires consensus and durable storage on a majority of three independent replicas."
}

ael.Operation(ref.component("commit"), "publish") {
    title = "Publish committed changes"
    statement = "The leader validates constraints, commits the entire batch durably, publishes its version and then reports success."
    calls = [ref.component("storage").operation("append")]
    pre = ["The writer holds current authority and has validated the target branch identity and conflict conditions."]
    post = [
        "All row, index and transactional catalog changes are visible together at one version.",
        "A newly acquired live-head snapshot on that branch includes this commit. Existing transaction snapshots and explicit historical views retain their selected cut.",
        "S3 upload is asynchronous and does not determine the commit outcome."
    ]
    errors = {
        rejected = "A definitive abort exposes no changes. A failed write is definitive only if commitment is impossible."
        unknown = "After response loss the caller cannot infer rollback. Retrying a non-idempotent transaction may apply it twice."
        unavailable = "Without current authority, stop acknowledging writes and serving fresh reads."
    }
    writes = [ref.component("commit").state("history")]
    preserves = [ref.invariant("durable_before_ack"), ref.invariant("register_order")]
}

ael.Operation(ref.component("commit"), "recover") {
    title = "Restore committed state"
    statement = "Recovery installs a validated checkpoint and replays complete committed entries beyond its coverage in version order."
    reads = [ref.component("commit").state("history")]
    pre = ["Select a published checkpoint or the initial empty state and establish the authoritative commit boundary."]
    post = [
        "Replay restores the same rows, catalog, indexes, live branches and retention pins on every restart.",
        "Ignore uncommitted suffixes and unpublished objects. Resolve committed transactions even when their client response was lost."
    ]
    errors = { incomplete = "Fail closed if any required committed history is unavailable or corrupt." }
    preserves = [ref.invariant("local_replay_prefix"), ref.invariant("durable_before_ack")]
}

impl.Bind(ref.component("commit")) {
    owns = [
        impl.glob("verification/rust/crates/verification/tests/commit.rs"),
        impl.glob("pkg/commit/**"),
        impl.glob("pkg/replication/**")
    ]
}

impl.Bind(ref.invariant("durable_before_ack")) {
    verified_by = [
        impl.file("formal/quorum_rejections.py", purpose = "Require only BEGIN and UPDATE before an unknown COMMIT and all three completions after successful publication."),
        impl.file("formal/quorum_sql.py", purpose = "Check the deciding voter's synced publication before returning COMMIT, require unknown with no completion for either publication cut and check the recovered boundary before promotion."),
        impl.file("replicated_sql_tests.blood", purpose = "Withhold explicit COMMIT and implicit INSERT completion across a cut after majority sync and check the durable histories."),
        impl.file("formal/RecoveryOrder.tla", purpose = "Recover every acknowledged update."),
        impl.symbol("simulate_commit_faults", file = "verification/rust/crates/verification/tests/commit.rs"),
        impl.symbol("reject_invalid_recovery", file = "verification/rust/crates/verification/tests/commit.rs")
    ]
    unverified = [impl.Gap { reason = "Verify client-visible publication and acknowledgements over SQL, group sync, quorum persistence and leader fencing beyond the single-writer KV tests." }]
}

impl.Bind(ref.invariant("register_order")) {
    verified_by = [
        impl.file("formal/replicas.py", purpose = "Calibrate real-time ordering on two synchronous PostgreSQL writes, standby restart, replay pause and promotion."),
        impl.file("formal/register.py", purpose = "Accept only single-key histories consistent with real-time order."),
        impl.file("formal/quorum_tcp.py", purpose = "Check the observed psql register across leader replacement and restart against real-time order."),
        impl.symbol("simulate_commit_faults", file = "verification/rust/crates/verification/tests/commit.rs"),
        impl.symbol("reject_invalid_histories", file = "verification/rust/crates/verification/tests/commit.rs"),
        impl.file("verification/rust/crates/verification/tests/commit.rs", purpose = "Pin the register transition oracle and fault scheduler together with the histories.")
    ]
    unverified = [impl.Gap { reason = "Extend the loopback psql register history to concurrent clients and elections on separate hosts." }]
}

ael.Config(ref.component("commit"), "durability") {
    title = "Commit durability mode"
    statement = "Local mode requires WAL synchronization and replicated mode additionally requires majority agreement on durable records."
    values = ["local", "replicated"]
    set_at = "boot"
}
