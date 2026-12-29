import ael
import ael.ref
import ael.impl

ael.Flow("preflight_cases") {
    title = "Account for implementation prerequisites and try to falsify each family"
    statement = "Derive the population from the evaluated specification, including unbound and partial entities. A passing reference check never discharges a candidate obligation."
    mode = "pipeline"
    steps = [
        "Bind each operation to a qualified AEL step with a concrete input and expected observation in its declared flow. Check secondary obligations across flows. Map every requirement, fully qualified operation and invariant to a reachable Phase 1 acceptance flow, a concrete experiment, an expected observation, a distinguishing failure and an evidence source. Refuse omissions, stale references and unresolved gaps. Include the inline acceptance steps and the original reasons for every gap.",
        "Separate the current run from plans and old results. Require positive executions before accepting negative controls. Modify a private copy of the input or rule and require the intended contradiction or counterexample. Parser failures, empty runs, generic nonzero exits and timeouts cannot satisfy a negative control.",
        "Require review of newly encountered failures, freeze the distinguishing cases and rerun. Retain failed experiments and pending product checks with their acceptance conditions. Do not infer release readiness from preflight success."
    ]
    satisfies = [ref.requirement("phase_one")]
    preserves = [ref.invariant("evidence_integrity")]
}

ael.Flow("retained_index_cases") {
    title = "Compare retained heap and secondary index observations"
    statement = "For every retained cut, including a fixed reader on a retired branch, retain the winning mutation per key including a tombstone. Lookup by a rebuilt index must agree with scanning that cut."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("postgres").operation("access_paths")) { action = "Compare an indexed predicate at the same retained cut with forced index and sequential plans. Require equal rows and field metadata. Compare NULLs, type OIDs, modifiers and ordered row counts as well as keys." },
        ael.Step(ref.component("postgres").operation("execute")) { action = "Bind a parameter equal to a simple literal. Require the same matching rows before and after concurrent reindexing in one fixed snapshot. Compare command tag and transaction status in both runs." },
        ael.Step(ref.component("storage").operation("compact_versions")) { action = "Compact around a pinned deletion and an older ancestor value. Reject resurrection at every retained cut." },
        ael.Step(ref.component("storage").operation("lookup")) { action = "Query a tombstone and a SQL NULL by index and by scan. Require absence and a present NULL respectively." },
        ael.Step(ref.component("storage").operation("rewrite")) { action = "Replace runs during an active historical read. Preserve its rows, column identities and origins before retiring inputs." },
        "Fork with duplicate secondary values. Update one key, delete another and set a third to SQL NULL. Hold a historical reader and descendant across a later update, drop, compaction and reclamation. Preserve the winning logical origin and column identity. Test a dropped and recreated column with the same name.",
        "Check the result before and after replacing runs including stale index candidates and a shared ancestor. Reject resurrected deletes, missing old winners, stale postings, lost NULLs, duplicate or missing rows. Hold a repeatable read snapshot on PostgreSQL across concurrent writes and an index rebuild and compare both actual plans with fixed expected rows.",
        "Repeat on the candidate with forced plans and real files after a restart. An unreadable required block is an error even if an older index entry matches."
    ]
    satisfies = [ref.requirement("shared_storage"), ref.requirement("branch_history"), ref.requirement("sql_surface")]
    preserves = [ref.invariant("index_equivalence"), ref.invariant("historical_views"), ref.invariant("layout_independence"), ref.invariant("reachable_history"), ref.invariant("sql_observations")]
}

ael.Flow("decision_recovery_cases") {
    title = "Recheck review, accounting and admission at the same decision"
    statement = "One recovered decision binds authorization, budget, audit and visible effects. Replaying a recorded outcome requires current result access."
    mode = "pipeline"
    steps = [
        "Run every reference wake schedule. On every product race two connections with restart and leadership change, recovering one authority and rechecking grants before dispatch. Also exercise suspension and wake on hosts offering the optional timer.",
        ael.Step(ref.component("host").operation("suspend")) { action = "Keep a transaction open beyond idle expiry. Require it to remain usable and prevent suspension until it ends." },
        ael.Step(ref.component("host").operation("resume")) { action = "Race two arrivals after sleep. Require one current owner and no dispatch before complete replay and reauthorization." },
        "From a frozen report for a two-row cascade including an independently consented identity advance, race expiry, stale heads, exhausted quota, failed checks, loss of result access and a second approval. Preserve preexisting effects. Reject masked descendants.",
        ael.Step(ref.component("control").operation("approve")) { action = "Observe the entire main view before each crash. A reservation and a durable but unpublished decision must still expose the initial rows, index, sequence, charge, audit, origin and version. After publication expose the complete new view even if the reply is lost." },
        "Cut before and after the durable publication. Resolve the outstanding reservation with no hold left, replay twice, require a single atomic charge, mutation, origin and terminal outcome or no publication. Reject a second effect after losing the response. Preserve the 409 result for stale versions and absent identity consent across retries. A denial before admission does not bind a request ID. Compare the initial response with the durable decision and authorized retries for every outcome including expired, blocked and budget refusals. Treat a final business refusal separately from an interrupted request. Match old decisions even if the review has since expired, subject to current result access.",
        "Veto suspension during work. Race two arrivals on a sleeping database with recovery, epoch replacement, expiry and name reuse. Require a single wake owner for each epoch and no dispatch before current authority, complete replay and a fresh grant check.",
        "Repeat through management and SQL endpoints with persisted counters and a surviving quorum. Compare all fields, authorization decisions and the durable audit record after recovery."
    ]
    satisfies = [ref.requirement("reviewed_work"), ref.requirement("self_host")]
    preserves = [ref.invariant("exact_review"), ref.invariant("bounded_work"), ref.invariant("safe_wake"), ref.invariant("observable_decision"), ref.invariant("request_identity")]
}

impl.Bind(ref.flow("preflight_cases")) {
    verified_by = [
        impl.file("tools/readiness", purpose = "Reconcile the complete evaluated specification with runtime observations, candidate obligations and gaps."),
        impl.file(".github/scripts/ci_plan.py", purpose = "Select affected verification groups for pull requests while failing closed to full verification."),
        impl.file(".github/scripts/test_ci_plan.py", purpose = "Verify pull-request path classification and fail-closed controls."),
        impl.file("formal/vectors/operations.tsv", purpose = "Require one primary schedule per qualified operation and preserve all additional operation-to-flow edges."),
        impl.file("formal/vectors/preflight.tsv", purpose = "Map each invariant to its distinguishing failure, reference source, expected detector and candidate condition."),
        impl.file("formal/negative/rules.py", purpose = "Challenge TLC, Lean, Alloy and Z3 in private copies."),
        impl.file("formal/negative/blood_rules.py", purpose = "Challenge native and VM Blood in private copies."),
        impl.file("formal/branch_scope.py", purpose = "Exercise the customer scope reference model independently from product behavior."),
        impl.file("formal/vectors/branch_scope.tsv", purpose = "Require every distinct branch scope fault and its expected detector."),
        impl.file("formal/BranchScope.lean", purpose = "Check the laws for scoped identity and review."),
        impl.file("formal/ProtectedAdmission.tla", purpose = "Check protected branch service before product admission tests."),
        impl.file("formal/ProtectedAdmission.cfg", purpose = "Select admission safety, progress and witnesses."),
        impl.file("formal/extended_process.py", purpose = "Challenge live libpq rows, DataRow payloads and extended response order on PostgreSQL and Blood."),
        impl.file("formal/postgres/negative.py", purpose = "Mutate actual lock and Simple Query expectations on the pinned server.")
    ]
}

impl.Bind(ref.flow("decision_recovery_cases")) {
    verified_by = [
        impl.file("formal/approval.py", purpose = "Check the recovered effect, charge, authority, audit and outcome."),
        impl.file("formal/wake.py", purpose = "Check coalesced wake and new admissions at recovery boundaries."),
        impl.file("formal/register.py", purpose = "Compare legal single-key outcomes with real-time constraints under lost replies.")
    ]
}

impl.Bind(ref.flow("retained_index_cases")) {
    verified_by = [
        impl.file("formal/RetainedIndex.lean", purpose = "Prove retained winners and rebuilt logical index entries agree."),
        impl.file("formal/retained_index.py", purpose = "Compare retained rows, origins, column identities and secondary entries against eager copies."),
        impl.file("formal/postgres/plans.py", purpose = "Check fixed snapshots and actual heap and index scans across reindex.")
    ]
}

impl.Bind(ref.flow("durability_cases")) {
    verified_by = [
        impl.file("formal/quorum_tcp.py", purpose = "Require the release SQL leader to recover acknowledged rows after promotion and restart and to refuse startup without a voter."),
        impl.file("formal/single_server.py", purpose = "Hold a WAL PUT during SQL commits, recover offline, retry and restore only the explicit selected cut after source loss."),
        impl.file("formal/ha_server.py", purpose = "Refuse unavailable or occupied storage before creating a directory entry, roll back a full disk or lost claim race, reject recovery without this cluster's archive claim, and advance the verified recovery point past slow uploads and delayed replies. Compare request outcomes, branch protection, grants, revocation, an approval, a masked root, a tracked commit, spent work and forced index and heap reads with the committed trace after promotion and S3 restore."),
        impl.file("formal/client_history.py", purpose = "Record every client call before it starts and each verified durable position, reject a schedule without a completed call or durable position, and save the history or its failing prefix outside the test directories."),
        impl.file("pkg/replication/cluster_tests.blood", purpose = "Require the archive check before any write to the member directory and synced initial files before the claim, an empty directory after refusal and one durable cluster identity per member."),
        impl.file("pkg/replication/journal_callback_tests.blood", purpose = "After member WAL sync, refuse a permissive local callback before advancing the head. Recover the entry once under the matching member identity."),
        impl.file("pkg/replication/journal_identity_tests.blood", purpose = "Open a selected member through the raw journal with the same database ID. Require refusal before collection and allow only the matching member to collect the stale run."),
        impl.file("pkg/replication/identity_tests.blood", purpose = "Interrupt initial creation before and after the first selector. Require only the selected member to recover and preserve the directory on refusal. Stop after WAL sync on member 3. Reject member 1 and local branch recovery with the same database ID without changing the selector, metadata, WAL or head. Preserve an unselected run on local refusal. Replay the entry once and advance the head as member 3."),
        impl.file("formal/local_process.py", purpose = "Run the foreground Blood server on an empty directory and require exclusive open, SCRAM libpq sessions, SQL recovery and refusal of damaged state."),
        impl.file("formal/store_open.py", purpose = "Use independent directory descriptors and temporary Linux files to check exclusive open, stable IDs and refusal without destructive initialization."),
        impl.file("formal/replay.py", purpose = "Compare process interruption traces with local recovery actions.")
    ]
}
