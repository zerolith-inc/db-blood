import ael
import ael.ref
import ael.impl

ael.Invariant("observable_decision") {
    title = "Outcome reports require evidence"
    statement = "An explicit SQL outcome is committed only on a durable published decision and aborted only when a final abort is known. Silence, missing history, an incomplete restore and a statement reply cannot prove either outcome."
    scope = [ref.component("transactions"), ref.component("commit"), ref.component("control")]
}

ael.Operation(ref.component("control"), "sql_outcome") {
    title = "Resolve an uncertain SQL commit"
    interface = ref.interface("branch_api")
    statement = "Optionally track one explicit top-level SQL transaction. After BEGIN and before work call SELECT zerolith.track_transaction() once and retain the returned opaque ID before sending mutations. GET /sql-outcomes/{id} or zerolith transaction show ID resolves it."
    post = [
        "Issue a never-reused database-scoped tracking ID tied to principal and immutable branch. Reject a call outside an explicit live transaction or after a savepoint or prior work. Keep tracking independent of savepoint rollback. Existing untracked sessions and SQL wire semantics are unchanged.",
        "Require the original principal and current branch access or an authorized database administrator. Hide other IDs. Return pending while known open, committed with version after publication, aborted for a recorded final rollback or unknown without evidence. Commit the marker with the effects. A rollback report concerns transactional effects only, not independent sequence allocation.",
        "Retain terminal evidence at least through ordinary history. Expiry, response loss, unavailable authority and restoration behind the decision never imply abort. Report unavailable authority as 503. Never deduplicate or automatically resend ordinary SQL, and do not substitute an unrelated management request ID."
    ]
    preserves = [ref.invariant("observable_decision"), ref.invariant("scope_binding")]
}

ael.Decision("replayable_environment") {
    title = "Run product code under a deterministic scheduler"
    statement = "Separate wall and monotonic clocks, entropy, task scheduling, timers, disk, object I/O and network delivery at the Blood runtime boundary. Drive the same engine logic with real adapters and with a deterministic simulation."
    rationale = "Replay the actual fault schedule, including ties and missing replies, while retaining independent physical crash tests."
    governs = [ref.component("host"), ref.component("storage"), ref.component("commit")]
    motivated_by = [ref.requirement("recover_committed_prefix")]
}

ael.Flow("simulation_cases") {
    title = "Replay failure schedules and require recovery"
    statement = "Record revision, initial state, configuration, generator version, seed, event order, faults, acknowledgements, state observations and permitted results. Replay twice. Reject extra, missing, reordered or unused events and unreached fault injections. Require progress after healing."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("control").operation("sql_outcome")) { action = "Disconnect after a tracked commit but before receipt. Resolve its single durable outcome without rerunning SQL. Repeat the lookup in another database and as a principal restricted to a different customer scope. Do not disclose the original decision." },
        "Exercise repeated storage faults on the same Blood engine with deterministic schedules. Force rare legal boundary cases, count actual outcomes by class, replay each schedule twice and compare all historical reads with independent expected results. Fail on an unreached class.",
        "Select eligible cut sites by seed, then inject on individual batches. After each reply notify a fresh reader outside the store. Check monotone generations, one closed cycle, absence after deletion and all retained cuts against eager copies. Replay twice and minimize a real first-write-wins mutation to its first visible resurrection.",
        "Separate authoritative expiry from elapsed timers. Roll time back after a deadline and promote an older clock. Never revive expired access. With uncertain time refuse deadline-sensitive admission and commit. Do not use an unconfirmed 48-hour forward jump to reclaim history. After reconciliation advance history monotonically.",
        "Stop uploads and fill normal disk space. Reserve room for recovery, cancellation and safe cleanup. Inject short WAL writes, failed sync and durable deletion failure separately. No successful unpersisted deletion or trimming of uncovered WAL. Free space, restore uploads and restart twice.",
        "Cycle creation, writes, expiry and name reuse while retaining the original child. Replay old deletion. After the last pin, window and checkpoint dependency disappear, require reclamation of unreachable private runs, caches and reservations. Count permanent request results separately.",
        "Stop receiving during Execute(0). Bound buffered output and keep cancellation and recovery runnable. On configured send-stall timeout disconnect and release owned locks, reservations and pins once. Distinguish this timeout from loss of authority alone.",
        "Checkpoint v integer = 10, drop and recreate v as text DEFAULT 'new' on main. After GC and recovery old data and index metadata still resolve as integer. Main sees text. Require distinct column identities in the diff.",
        "Version file headers and catalog formats. Stage replacement files while the old generation remains readable. Crash before and after durable manifest publication. Resume idempotently with exactly one complete generation. Refuse unsupported formats without writing. Permit fallback only before publication or through a verified lossless downgrade preserving all later commits.",
        "Track UPDATE RETURNING. Contrast Flush followed by rollback with lost commit acknowledgement after publication. Observe committed, then repeat the same lookup after leader replacement, evidence expiry and restoration to an earlier archive. Do not reuse the earlier committed answer without evidence. Never infer abort from absence. Verify the same actions against real files, processes and transport."
    ]
    satisfies = [ref.requirement("self_host"), ref.requirement("recover_committed_prefix")]
    preserves = [ref.invariant("observable_decision"), ref.invariant("durable_before_ack"), ref.invariant("reachable_history"), ref.invariant("scope_binding")]
}

ael.Flow("independent_checks") {
    title = "Cross-check models, generated SQL and live histories"
    statement = "Pin tool versions and inputs per suite before using the evidence. Record bounds, unsupported cases, failures and minimized counterexamples. An absent engine or skipped generator does not pass."
    mode = "pipeline"
    steps = [
        "Generate bounded operation and interruption schedules from TLA+ and run them on Blood. Require complete observed traces to belong to the model for that schedule, from private replay through recovery sync and open, append, publication and return. Compare every historical view with independent full copies. Reject reordered and missing events even when final rows match.",
        "Prove the revision search over ordered histories against the last visible change, including deletion and boundary cuts. Check the correspondence with the shipped Blood lookup. Record the translation and library assumptions separately from an implementation proof. Extend to transaction visibility when that implementation exists.",
        "Calibrate the register history checker with real replica stops, recovery and reads on an isolated PostgreSQL cluster. Never substitute that evidence for the three Blood replicas required by replicated_quorum_cases.",
        "Check masked lineage and restoration in Alloy including a positive witness and a deliberately broken rule. Cross-check finite TLA+ safety properties in Apalache with explicit bounds, retain TLC for temporal properties and require a known counterexample before trusting a translation.",
        "Use SQLancer on the supported SQL subset and differential fuzzing against PostgreSQL 18 and Blood on identical isolated fixtures. Fix session settings and seeds. Compare bags unless ordered, types, SQLSTATE, transaction state and final writes. Retain generated unsupported inputs separately without dropping mismatches.",
        "Record Jepsen invocations, completions, indeterminate results, partitions and recoveries on real replicas. Check compatible transactional histories with Elle at their requested isolation level and registers against real-time order. Keep SQL and management effects outside those models under independent trace checks.",
        "Mutate guards, result comparisons and publication order one at a time. Preserve the killing trace. Report survived and unbuildable mutants separately. Interrupt real writes at sync and manifest boundaries and compare recovered generations with the legal prefixes from the model."
    ]
    satisfies = [ref.requirement("phase_one")]
    preserves = [ref.invariant("evidence_integrity"), ref.invariant("serial_execution"), ref.invariant("sql_observations")]
}

impl.Bind(ref.flow("simulation_cases")) {
    verified_by = [
        impl.file("formal/agent_work_process.py", purpose = "Discard the SQL commit reply and recover its decision from the local release process."),
        impl.file("nativeprobe.blood", purpose = "Observe the M3 database on SimDisk with an external reply barrier and fresh reader."),
        impl.file("formal/native_probe.py", purpose = "Compare generated cycles, replay determinism, coverage and a real seeded implementation mutation."),
        impl.file("pkg/commit/simulation_tests.blood", purpose = "Reach repeated write and recovery faults using the native Blood store on SimDisk."),
        impl.file("pkg/runtime/package.blood", purpose = "Keep host capabilities at the caller."),
        impl.file("pkg/runtime/runtime.blood", purpose = "Select real or simulated providers for clocks, timers, entropy, tasks, filesystem, object reads and network."),
        impl.file("runtime_tests.blood", purpose = "Exercise the same probe on live files and TCP and replay an ordered read error, timeout and recovery twice. This only checks the runtime boundary.")
    ]
}

impl.Bind(ref.invariant("observable_decision")) {
    verified_by = [
        impl.file("formal/agent_work_process.py", purpose = "Exercise local SQL and administrator operations against a release server across SIGKILL."),
        impl.file("formal/Outcome.tla", purpose = "Model tracked decision, reply loss, earlier restore, evidence expiry and query."),
        impl.file("formal/Outcome.cfg", purpose = "Check reports against retained decision evidence for one transaction.")
    ]
    unverified = [impl.Gap { reason = "Verify leader replacement, evidence pruning, earlier archive restore and simulated storage faults for tracked SQL." }]
}
