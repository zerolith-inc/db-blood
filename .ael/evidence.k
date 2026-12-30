import ael
import ael.ref
import ael.impl

ael.Decision("evidence_selection") {
    title = "Choose verifiers by independent failure detection"
    statement = "Cover each applicable failure class with a repeatable check. For equivalent scope prefer the tool which detects the fixed negative controls, applies closest to the product, shrinks or replays failures and has the smallest maintenance footprint, in that order."
    rationale = "Counting tools obscures blind spots. Separate logical proofs, bounded searches, reference behavior, implementation traces, and deployed system evidence. Never count a fixture as the Blood server."
    governs = [ref.requirement("phase_one")]
}

ael.Invariant("evidence_integrity") {
    title = "A passing check must exercise its declared subject"
    statement = "Preserve the accepted verifier population across revisions. Detect removed checks and changed reference inputs even when repinned. Require positive witnesses and distinguishing failures and preserve the failed input for replay."
    scope = [ref.component("evidence"), ref.component("storage_reference"), ref.component("postgres_reference")]
}

ael.Flow("evidence_cases") {
    title = "Cross-check the implementation boundary before release"
    statement = "Check the same frozen contract by independent methods. Include the observed implementation, environment and limits in the evidence."
    mode = "pipeline"
    steps = [
        "Interrupt a file-backed two-batch test process at each write, sync, publication and acknowledgement boundary. Match every observed step from the initial state through recovery against RecoveryOrder. Reject incomplete traces, fabricated early replies and skipped actions. Distinguish process death from power loss.",
        "Exercise shared budget arithmetic at the machine word boundary. Reject wrapping acceptance. Generate and shrink branch histories across drop, fork, pin, restore and collection. Compare every available cut with the independent eager copies.",
        "Run upstream SQL regression inputs unchanged on the pinned reference and compare their complete expected output. Cross-check generated inputs and history anomalies. Require a negative control for each checker before using it to qualify a product revision.",
        "Compare independent fresh endpoints per ordered frontend message and per upstream regression and isolation case. Require the pinned reference to satisfy frozen expectations first. Keep exact reviewed differences by case and reject changed differences, missing inputs, false passes and unknown failures. A second PostgreSQL process calibrates comparison only.",
        "Replay upstream driver, ORM and application tests and binary protocol workflows on private endpoints. Count executed cases, distinguish missing, skipped and failed checks, and retain the first divergent response with its reproduction input.",
        "Soak a disposable reference cluster with concurrent transfers at a fixed offered rate. After restart compare committed count, each account balance and totals with the history. Report duration, throughput and latency without treating reference performance as product evidence.",
        "Before implementation, resolve a qualified operation or invariant to its acceptance criteria, distinguishing fault, evidence sources and open gaps without replacing execution results. Reject unknown targets. At commit time check the staged contract, verifier pins and coverage in isolation from unstaged fixes. Neither check counts as an executed experiment.",
        "Interrupt a Blood handoff with a false success for a duplicate vote. Require the original failure, the selected synchronization and delivery schedule, completed and partial observations, and ordered member requests and replies including any unanswered request. Keep this evidence separate from the four complete histories.",
        "Give each member reply one ten-second deadline through its terminating newline. Accept a complete line across multiple reads without extending the deadline. On timeout or premature EOF retain the received prefix, or null if no bytes arrived, with the failing exchange and partial history. Never count the incomplete line as a reply.",
        "Start that same deadline before writing the member request. Stop reading partway through a long vote, then separately resume after five seconds and return only a reply prefix. Neither write progress nor the transition to reading may renew the deadline. Preserve the entire attempted request including its unsent suffix in both failure traces.",
        "Retain complete TCP schedules, client traffic, interposed peer messages and recovered WAL positions. Preserve the failed schedule, partial bytes and member directories on error. Include listener startup and proxied lines in the ten-second deadline through the terminating newline.",
        "Check the base revision's evidence and runner changes separately from current pins. Keep old verifier inputs for unchanged guarantees. Refuse a missing previous check, reduced execution count or unreviewed replacement. Keep failure traces and report unknown or unexecuted work separately."
    ]
    satisfies = [ref.requirement("phase_one")]
    preserves = [ref.invariant("evidence_integrity"), ref.invariant("local_replay_prefix"), ref.invariant("bounded_work")]
}

impl.Bind(ref.invariant("evidence_integrity")) {
    verified_by = [
        impl.file(".githooks/pre-commit", purpose = "Check staged AEL bindings and the acceptance inventory in a separate directory."),
        impl.file(".github/scripts/test_preflight.sh", purpose = "Exercise target selection and reject a stale staged verifier even when the working copy is restored."),
        impl.file("tools/readiness", purpose = "Check coverage against the compiled AEL graph and distinguish execution from pending product work."),
        impl.file("tools/evidence", purpose = "Compare previous verifier bindings, metadata mappings and frozen oracle baselines, verify Blood test completion and check execution floors."),
        impl.file("formal/quorum_tcp.py", purpose = "Record TCP schedules and interrupted exchanges with bounded line reads and retain failed stores."),
        impl.file("formal/quorum_process.py", purpose = "Bound each request and reply by one deadline and retain the active handoff schedule, partial histories and pipe exchanges on failure without accepting incomplete runs."),
        impl.file("formal/negative/quorum_tcp_failure.py", purpose = "Stall a split TCP member startup line and verify the deadline, partial history and retained WAL."),
        impl.file("formal/negative/quorum_failure.py", purpose = "Verify a split proposal, replace, truncate or delay a real duplicate-vote denial, stall a long vote during transmission and require the corresponding failure and its replay evidence."),
        impl.file("formal/vectors/python_cases.tsv", purpose = "Preserve every Python process command and its execution group."),
        impl.file("formal/postgres/harness/__init__.py", purpose = "Pin the shared Python verification package."),
        impl.file("formal/postgres/harness/cases.py", purpose = "Run registered probes in fresh interpreters and report successful exits."),
        impl.file("formal/postgres/harness/checksum.py", purpose = "Independent Castagnoli CRC for the persistent format probes."),
        impl.file("formal/postgres/harness/dml.py", purpose = "Authenticated psql and libpq fixtures for catalog and DML comparisons."),
        impl.file("formal/postgres/harness/extended.py", purpose = "libpq extended query execution and cycle-table readback."),
        impl.file("formal/postgres/harness/jdbc.py", purpose = "Pinned pgJDBC connection pool transcript and mutations."),
        impl.file("formal/postgres/harness/local.py", purpose = "Authenticated loopback fixtures for the Blood and PostgreSQL clients."),
        impl.file("formal/postgres/harness/orm.py", purpose = "SQL from the pinned ORM transcripts and shared foreign-key observations."),
        impl.file("formal/postgres/harness/probe.py", purpose = "Run the same assertions against a disposable reference and release server."),
        impl.file("formal/postgres/harness/process.py", purpose = "Drive the pause gate shared by the release process probes."),
        impl.file("formal/postgres/harness/reference.py", purpose = "Private PostgreSQL 18.7 clusters for reference and calibration runs."),
        impl.file("formal/postgres/harness/sql.py", purpose = "Shared PostgreSQL results, assertions and client commands."),
        impl.file("formal/postgres/harness/wire.py", purpose = "PostgreSQL frontend frames and bounded response decoding."),
        impl.file("tools/parallel-blood", purpose = "Overlap Blood unit checks with release builds and process probes while requiring every lane to pass."),
        impl.file(".github/scripts/pg_reuse.py", purpose = "Match official PR results to the tested tree and comparison base."),
        impl.file(".github/workflows/pg-official.yml", purpose = "Run the official suites or reference matching PR evidence on an identical merge."),
        impl.file("tools/verify", purpose = "Run the declared local and CI suites, separating independent and soak checks."),
        impl.file("verification/rust/tools/verify", purpose = "Run isolated comparison tests and proofs with their original vector data."),
        impl.file("verification/rust/tools/fuzz", purpose = "Require all 10000 AddressSanitizer fuzz iterations."),
        impl.file("formal/check.sh", purpose = "Execute Lean, TLC, Alloy, branch properties, replay checks and the solver."),
        impl.file("formal/vectors/visibility.tsv", purpose = "Keep the exact twelve child-read cases."),
        impl.file(".github/scripts/review_corpus.json", purpose = "Pin historical pre-fix and control commits and matching topics for reviewer regression checks."),
        impl.file(".github/workflows/verify.yml", purpose = "Run revision checks and preserve failure output in CI.")
    ]
    unverified = [impl.Gap { reason = "A local checkout cannot enforce protected-branch policy. Deliberate changes to the trusted CI entry point and semantic changes to models require independent review." }]
}

impl.Bind(ref.flow("evidence_cases")) {
    verified_by = [
        impl.file("formal/quorum_process.py", purpose = "Enforce the original request deadline through the final read and retain incomplete exchanges."),
        impl.file("formal/negative/quorum_failure.py", purpose = "Retain each interrupted handoff separately, including a response missing only its final newline."),
        impl.file("formal/Replay.tla", purpose = "Validate complete observed histories against the RecoveryOrder actions without accepting dead ends."),
        impl.file("formal/replay.py", purpose = "Stop a real writer at thirteen boundaries and reject three invalid traces on the reference format."),
        impl.file("formal/Budget.smt2", purpose = "Find a wrapping counterexample and check overflow-safe admission of unsigned 64-bit work."),
        impl.file("formal/histories.py", purpose = "Shrink generated branch, pin and GC histories against the complete copy oracle."),
        impl.file("tools/postgres", purpose = "Check upstream PostgreSQL regression transcripts and post-restart balance conservation.")
    ]
}

impl.Bind(ref.flow("independent_checks")) {
    verified_by = [
        impl.file("formal/KVTrace.tla", purpose = "Generate two-call schedules and complete allowed process traces for local WAL batches."),
        impl.file("formal/kv_trace.py", purpose = "Match native Blood traces against TLC and check every returned version against full copies."),
        impl.file("formal/replicas.py", purpose = "Exercise the register oracle on PostgreSQL only, including a real stale read."),
        impl.file("tools/index-lookup", purpose = "Guard correspondence between Blood revision search and its Lean translation."),
        impl.file("tools/apalache", purpose = "Launch independent bounded model checks."),
        impl.file("nix/apalache.nix", purpose = "Fix the Apalache distribution."),
        impl.file("formal/apalache/check.py", purpose = "Require matching TLC predicates and witnesses for four faulty models."),
        impl.file("tools/elle", purpose = "Require all five offline history verdicts."),
        impl.file("nix/elle.nix", purpose = "Pin the offline checker and its dependencies."),
        impl.file("formal/elle/check.clj", purpose = "Separate serial and snapshot histories, unknown outcomes and aborted reads."),
        impl.file("tools/sqlancer", purpose = "Check the generated and skipped inputs in a private PostgreSQL cluster."),
        impl.file("nix/sqlancer.nix", purpose = "Pin the SQLancer runtime."),
        impl.file("nix/SqlancerCheck.java", purpose = "Check completed NoREC comparisons on the fixed reference dataset.")
    ]
}

ael.Component("evidence") {
    title = "Independent model checks"
    statement = "Run bounded cross-checks on the exact safety predicates used in the explicit state models."
    runtime = "python"
    preserves = [ref.invariant("evidence_integrity")]
}

impl.Bind(ref.component("evidence")) {
    owns = [impl.glob("formal/apalache/check.py"), impl.glob("formal/native_probe.py"), impl.glob("formal/kv_trace.py"), impl.glob("formal/replicas.py"), impl.glob("formal/quorum_process.py"), impl.glob("formal/quorum_sql.py"), impl.glob("formal/quorum_tcp.py"), impl.glob("formal/quorum_rejections.py"),
        impl.glob("formal/local_activity.py"), impl.glob("formal/protected_admission.py"), impl.glob("formal/admission_send.c"),
        impl.glob("formal/agent_work_process.py"), impl.glob("formal/workspace_protection_process.py"),
        impl.glob("formal/local_process.py"), impl.glob("formal/local_workspace.py"), impl.glob("formal/tls_process.py"), impl.glob("formal/local_portable.py"), impl.glob("formal/portable_publish.c"), impl.glob("formal/store_open.py"), impl.glob("formal/approval.py"), impl.glob("formal/branch_scope.py"), impl.glob("formal/wake.py"), impl.glob("formal/register.py"), impl.glob("formal/logical_meter.py"), impl.glob("formal/negative/**"),
        impl.glob(".github/scripts/pg_reuse.py"), impl.glob(".github/scripts/ci_plan.py"), impl.glob(".github/scripts/test_ci_plan.py"),
        impl.glob("formal/perf_scaling.py"), impl.glob("formal/test_perf_scaling.py"),
        impl.glob("formal/perf_fuzz.py"), impl.glob("formal/test_perf_fuzz.py")]
}

ael.Component("pr_review") {
    title = "Independent change review"
    statement = "Keep review inputs separate from author conversations. Bind each verdict to the reviewed revision, distinguish missing results from success and keep review separate from executable product evidence."
    runtime = "python"
    preserves = [ref.invariant("evidence_integrity")]
}

impl.Bind(ref.component("pr_review")) {
    owns = [
        impl.glob(".github/scripts/review.py"),
        impl.glob(".github/scripts/test_review.py"),
        impl.glob(".github/scripts/triage.py"),
        impl.glob(".github/scripts/test_triage.py"),
        impl.glob(".github/scripts/eval_review.py"),
        impl.glob(".github/scripts/test_eval_review.py"),
        impl.glob(".github/scripts/review_corpus.json")
    ]
}
