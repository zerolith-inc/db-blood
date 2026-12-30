import ael
import ael.ref
import ael.impl

ael.Decision("postgres_default") {
    title = "Default to PostgreSQL behavior"
    statement = "Preserve PostgreSQL 18 application semantics wherever possible and request a product decision before making a material compatibility tradeoff."
    rationale = "A working application should be able to switch endpoints without rewriting its queries or relying on silent changes in results."
    governs = [ref.component("postgres"), ref.component("transactions")]
    motivated_by = [ref.requirement("postgres_clients")]
    description = "For ambiguity, minimize the case and run it on the pinned server with recorded session settings and concurrency order. Keep the result as a regression. Before diverging, present the observed behavior, alternatives, affected applications and costs. Uncovered behavior is not permission to diverge. Preserve the existing boundary for physical files, WAL format and extension ABI."
}

ael.Requirement("pg_semantics") {
    title = "PostgreSQL query semantics"
    statement = "For every supported SQL construct preserve PostgreSQL 18 expression semantics, type resolution, result metadata, errors and transaction effects in composition."
    description = "A finite corpus supplies examples, not an exhaustive whitelist. Compare command tags, column names, type OIDs and modifiers, NULL positions, exact values, SQLSTATE and post-command transaction state. Compare built-in identifiers directly and user-created identifiers by a consistent mapping."
}

ael.Operation(ref.component("postgres"), "resolve_types") {
    title = "Resolve names and types"
    statement = "Resolve each reference and operator under the active schema path, argument types, compatible casts and parameter context."
    post = [
        "Fold unquoted identifiers, preserve quoted case, honor aliases and search_path, distinguish unknown columns from ambiguous references and re-resolve prepared names after a search path change or relevant dependency invalidation.",
        "Distinguish untyped string literals, typed text and unbound parameters. Resolve overloaded operators by available implicit conversions, not general string coercion. Reject unresolved or ambiguous parameter types.",
        "Resolve common types for CASE, COALESCE, UNION, VALUES and arrays including domains, unknown inputs and nested set operations. Expose the selected result type even when every returned value is NULL or no row is returned.",
        "Preserve integer truncation toward zero, numeric scale and rounding, overflow, special floating values, typmod enforcement, fixed character padding and differences between explicit casts and assignment."
    ]
    errors = {
        arithmetic = "Preserve 22012 for division by zero and 22003 for out-of-range numeric operations."
        conversion = "Preserve 22P02 for invalid text input, 22001 for overlength assignment and 42804 for incompatible types."
        resolution = "Distinguish 42703 missing column, 42702 ambiguous column, 42P01 missing relation, 42883 absent operator or function, and 42P18 indeterminate parameter type."
    }
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "expressions") {
    title = "Evaluate typed expressions"
    statement = "Preserve three-valued logic, short-circuit behavior, comparison semantics and type-specific boundaries across scalar and compound expressions."
    post = [
        "WHERE, HAVING and JOIN ON accept only true. CHECK rejects false but permits unknown. Preserve IS DISTINCT FROM, NULLIF, IN and NOT IN with NULL, ANY and ALL over empty or nullable arrays, and row comparisons.",
        "Preserve CASE and COALESCE evaluation of necessary alternatives without promising left-to-right evaluation of general Boolean expressions or suppressing planning-time errors.",
        "Preserve multibyte length versus byte length, collation-sensitive comparisons, bytea round trips, UUID normalization, array lower bounds, slices, NULL elements and out-of-range reads.",
        "For JSONB preserve JSON null versus SQL NULL, missing field and path results, normalized duplicate keys, containment and array indexing. Match text extraction separately from JSONB extraction.",
        "Distinguish local timestamps and instants. Use the active TimeZone for conversions, date boundaries and DST transitions. Preserve interval arithmetic, transaction-stable time and statement-stable time. Fix variable inputs or compare relations rather than absolute clocks."
    ]
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "relational") {
    title = "Compose relational operators"
    statement = "Apply PostgreSQL cardinality, ordering and duplicate rules across joins, subqueries, set operations, grouping and windows."
    post = [
        "Keep duplicate matches and null-extension in outer joins. ON and WHERE predicates are not interchangeable. Preserve USING column merging, LATERAL correlation, empty scalar subqueries and 21000 for multiple scalar rows.",
        "Preserve duplicate counts for ALL variants of UNION, INTERSECT and EXCEPT. Follow PostgreSQL precedence, parentheses, DISTINCT and DISTINCT ON with an ordered first row.",
        "Group NULLs together, distinguish count(*) and count(expression) and preserve empty aggregate values. Support aggregate FILTER, DISTINCT and ordered aggregate inputs.",
        "For windows honor PARTITION BY, peer ties, rank versus dense_rank, default frames and explicit ROWS, RANGE and GROUPS boundaries including EXCLUDE GROUP and EXCLUDE TIES. Preserve grouping sets, ROLLUP, GROUPING flags and FETCH WITH TIES. Window ordering alone does not impose final output order.",
        "Preserve default and explicit NULL ordering. LIMIT NULL is unbounded, OFFSET NULL is zero. Reject negative LIMIT with 2201W and negative OFFSET with 2201X. Test deterministic slices with a total order.",
        "Preserve recursive CTE termination and deduplication rules, and data-modifying CTE visibility through RETURNING. Do not assume an execution order between sibling writers."
    ]
    preserves = [ref.invariant("sql_observations"), ref.invariant("index_equivalence")]
}

ael.Operation(ref.component("postgres"), "write_effects") {
    title = "Check complete statement outcomes"
    statement = "Preserve statement atomicity, row counts, returned values and subsequent session usability, including after constraint or protocol errors."
    post = [
        "For UPDATE FROM with multiple source matches, allow one legal matching row per target, checking returned and persisted values together. DELETE USING must not delete a single target twice.",
        "Test defaults, generated and identity columns, ordinary UNIQUE with NULLs and NULLS NOT DISTINCT, immediate and deferred checks, cascades, and failed multi-row statements. Earlier rows of a failed statement cannot survive.",
        "Preserve the exact frontend message boundary. Multiple statements in one simple Query share an implicit block unless explicitly divided by transaction control. Stop at the first error even if a later command is ROLLBACK.",
        "Extended Parse accepts one statement. Verify typed parameters, Bind formats and recovery at Sync. Inspect ReadyForQuery I, T or E independently of whether rows were returned."
    ]
    preserves = [ref.invariant("sql_observations")]
}

ael.Flow("pg_reference") {
    title = "Record reference observations"
    statement = "Keep deterministic SQL transcripts and synchronized session schedules reproducible on the pinned PostgreSQL reference server."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("postgres").operation("catalog_context")) { action = "Change the effective role and path between executions. Compare catalog visibility and selected relation with PostgreSQL." },
        ael.Step(ref.component("postgres").operation("cursor")) { action = "Roll back to a savepoint after fetching. Compare the next row and lifetime of cursors created before and after the savepoint." },
        ael.Step(ref.component("postgres").operation("describe_binding")) { action = "Describe an untyped parameter then bind a typed one with binary output. Compare parameter OIDs, field formats and errors." },
        ael.Step(ref.component("postgres").operation("execute")) { action = "After waiting for a competing CREATE TABLE to roll back at READ COMMITTED, choose and reserve the primary key name from the current catalog. Reuse the default name if a concurrent DROP INDEX freed it during the wait." },
        "After a DROP INDEX wait, recheck the name under the requested table lock. If the owner changed, discard only the provisional lock acquired for this lookup before waiting on the new table. Retain earlier locks and hold the confirmed owner through transaction end.",
        "Once the owner is confirmed, DROP INDEX also locks the index through transaction end. A SELECT naming that index waits, then resolves the surviving relation and reads the replacement table or reports the resulting missing or wrong relation kind.",
        ael.Step(ref.component("postgres").operation("migration_constraints")) { action = "Insert a violating child with deferred checks. Compare error timing, diagnostic names, transaction state and surviving rows." },
        ael.Step(ref.component("postgres").operation("policy")) { action = "Switch roles across a prepared read of a protected table. Require the newly applicable policy and matching rows. Check that role reset restores the original visibility on the next execution." },
        ael.Step(ref.component("postgres").operation("pool_reset")) { action = "Set session state and prepare a statement, then DISCARD ALL while idle. Require reset settings and no reusable statement." },
        ael.Step(ref.component("postgres").operation("prepared_environment")) { action = "Change search_path between executions of an unqualified prepared read. Require the newly resolved relation or the matching cached-plan error." },
        ael.Step(ref.component("postgres").operation("protocol")) { action = "Send a query, cause an error and synchronize. Require the expected ReadyForQuery status and successful next query." },
        "Reject unsupported startup majors before authentication. Compare the legacy fatal error for nonzero versions below 3.0 and fatal 0A000 for framed errors, then require EOF.",
        "At the local connection limit keep one descriptor for durable commits. If another connection queues, let an incomplete reserved startup yield the slot. Process a complete matching cancellation before expiring that startup or resuming the suspended Query.",
        "Keep WAL capacity through holder commit even without disconnect or a raised descriptor limit. Cancel the first suspended implicit Query, discard its private prefix and let a second pipelined Query commit after its own wait, in either connection order.",
        "With only the WAL descriptor free, queue a complete matching cancellation and reset the lock holder. When closing the holder restores admission capacity, retry the listener before resuming the waiter, within the same intake bound. Require 57014, rollback of both sessions’ private writes and a successful next Query in either connection order.",
        "With one descriptor free for WAL and no suspended sessions, send a complete cancellation during synchronous Query A. Service it before dispatching Query B on the same connection. Observe A separately (this check does not establish interruption of synchronous work). Require B to wait, commit and leave the session idle in both connection orders.",
        "Repeat with no free descriptors. During a synchronous INSERT followed by ROLLBACK, queue cancellation. Deliver A's reply and an independent session's read while admission is deferred. Do not start B on A's connection until the backlog at completion has been serviced. Restore capacity, require B's BEGIN and lock wait, release the holder and check B commits exactly once, the session is idle and A left no rows. Exercise both connection orders.",
        "While the listener is deferred, let an open transaction complete an UPDATE and send Terminate in one or two writes. Close without a response before raising the limit. Require rollback, lock release and subsequent listener progress.",
        "Repeat with the next Query cut at the tag, inside the length or before the final body byte, followed by FIN. Close and roll back the open transaction before restoring admission. Require another session to update the same row and roll back, with no private changes left.",
        "Restore descriptor capacity after exchanging the standby for a reserved startup. Admit the first ordinary connection and a queued batch when space remains for WAL and cancellation. Require successful authentication and reads without retries.",
        "Have that reader queue a second SELECT followed by a TCP half-close before admission recovers. Even if another connection runs first after recovery, return the buffered SELECT and its idle status before closing the reader.",
        "Lower the descriptor limit during a cancellation startup so closing its socket adds no usable slot. Preserve the last free descriptor for COMMIT, check the response and idle state, then recover the committed row in both connection orders.",
        "Measure available descriptors during cancellation-only startup and verify a durable COMMIT under the unchanged limit. A negotiation reply or cancellation EOF alone does not establish whether WAL capacity was consumed. Race cancellation against holder commit when restoring the limit, including recovery from zero free descriptors.",
        "Before resuming a suspended local Query, service complete matching cancellations on existing startup connections and in the listener backlog, including arrivals during another Query. Order must not depend on connection order or an incomplete startup ahead of the cancellation. Bound intake per turn so continuing arrivals cannot starve established sessions.",
        ael.Step(ref.component("postgres").operation("query")) { action = "Compare a correlated aggregate over two outer rows. Require one sum of 30 and the expected int8 result metadata." },
        ael.Step(ref.component("postgres").operation("query_levels")) { action = "Reference an outer column in a subquery aggregate and add an ungrouped projection. Require SQLSTATE 42803." },
        ael.Step(ref.component("postgres").operation("relational")) { action = "Join disjoint keys with FULL JOIN USING. Compare the merged key and the two original null-extended keys separately. Repeat a totally ordered indexed join using sequential scans. Require identical rows, multiplicities and field types." },
        ael.Step(ref.component("postgres").operation("resolve_types")) { action = "Resolve an untyped parameter used only with IS NULL. Require SQLSTATE 42P18." },
        ael.Step(ref.component("postgres").operation("returning")) { action = "Update a row with RETURNING. Compare old and new images, command count and the stored row." },
        ael.Step(ref.component("postgres").operation("session")) { action = "Begin a transaction and bind a portal, then disconnect. Check from a new session that private writes and session-local state are gone." },
        ael.Step(ref.component("postgres").operation("simple_batch")) { action = "Send a valid insert followed by invalid syntax in one Query. Require syntax failure without an inserted row." },
        "On a fatal local branch admission failure after COMMIT in one Simple Query, send only newly completed results once before FATAL 57P01 and EOF, with no ReadyForQuery. Roll UTC back one second between a durable COMMIT and SELECT, then recover the committed row after restart. Compare frame order with PostgreSQL terminating its own backend after COMMIT.",
        ael.Step(ref.component("postgres").operation("write_effects")) { action = "Fail the second row of a multi-row insert. Require no inserted row and the same subsequent transaction status." },
        "Start a fresh UTF-8 cluster in C locale with UTC time. Replay queries.jsonl, sessions.jsonl, boundaries.jsonl, migrations.jsonl and catalog.jsonl each on a fresh session in file order. Include diagnostic fields, empty commands and zero-column tuple counts. Each entry is one Query message. Compare all recorded results and final transaction status.",
        "Run formal/postgres/isolation.py on independent connections. Synchronize lock waits using observed blockers. Test both orders of each lock pair and permit either deadlock victim with the corresponding committed state.",
        "Exercise the typed expression matrix and predicate laws, concurrent wait schedules, portal frames and physical access paths on the same reference release.",
        "Run formal/postgres/extended.py with the same reference cluster. Compare prepared parameter and result metadata, NULL versus empty payload, skipped requests and successful or failed publication at Sync.",
        "Review any reference drift before replacing expectations. On the product replay identical workloads on equivalent fresh data and preserve failures separately. Passing the reference alone cannot establish product compatibility."
    ]
    satisfies = [ref.requirement("pg_semantics"), ref.requirement("pg_isolation"), ref.requirement("session_semantics")]
    preserves = [ref.invariant("sql_observations"), ref.invariant("predicate_truth"), ref.invariant("statement_view"), ref.invariant("scope_binding"), ref.invariant("index_equivalence")]
}

impl.Bind(ref.flow("pg_reference")) {
    verified_by = [
        impl.file("tools/postgres", purpose = "Create the disposable PostgreSQL cluster and run all reference checks."),
        impl.file("formal/postgres/queries.jsonl", purpose = "Freeze the SQL, text results, column metadata, command tags, errors and transaction states observed on PostgreSQL 18.7."),
        impl.file("formal/postgres/sessions.jsonl", purpose = "Freeze cursor, savepoint, prepared plan, DDL, MERGE, diagnostic and relational expression outcomes."),
        impl.file("formal/postgres/boundaries.jsonl", purpose = "Compare scalar, container, recursive, aggregate, join and window boundaries."),
        impl.file("formal/postgres/query_surface_process.py", purpose = "Compare window counts across the work limit with NULLs, changing frames, partitions and exclusions on both servers."),
        impl.file("formal/postgres/migrations.jsonl", purpose = "Check referential actions, identity progress, validation, dependencies and remaining state."),
        impl.file("formal/postgres/catalog.jsonl", purpose = "Check transactional metadata, cached statement execution, privileges and row policies."),
        impl.file("formal/postgres/queries.py", purpose = "Replay each simple Query and compare every response before ReadyForQuery."),
        impl.file("formal/postgres/simple_frames.py", purpose = "Check split and pipelined Query frames, relation and attribute metadata, diagnostics and the single final ReadyForQuery per message."),
        impl.file("formal/postgres/local_server.py", purpose = "Compare Simple Query results, transaction boundaries, disconnect rollback and psql reconnect on the pinned reference."),
        impl.file("formal/postgres/extended.py", purpose = "Exercise extended query metadata, binary parameters and implicit, explicit and deferred pipeline recovery."),
        impl.file("formal/postgres/isolation.py", purpose = "Check lock matrices, synchronized transactions, timeout effects, cancellation and extended query bindings on PostgreSQL.")
    ]
}

ael.Component("postgres_reference") {
    title = "PostgreSQL reference harness"
    statement = "Replay deterministic SQL and synchronized schedules on a disposable PostgreSQL cluster independently of the product server."
    runtime = "python_psycopg"
    preserves = [ref.invariant("evidence_integrity")]
}

impl.Bind(ref.component("postgres_reference")) {
    owns = [impl.glob("formal/postgres/**")]
}
