import ael
import ael.ref
import ael.impl

ael.Requirement("postgres_clients") {
    title = "Practical PostgreSQL compatibility"
    statement = "Unmodified PostgreSQL clients can connect, introspect a branch, migrate its schema and transact on it using the Phase 1 SQL surface and client workflows."
    description = "Compare supported behavior against PostgreSQL 18. Reject unsupported features explicitly, including requests for isolation guarantees the engine cannot provide."
}

ael.Interface("pgwire") {
    title = "PostgreSQL frontend protocol"
    statement = "Support startup, authentication, simple and extended query cycles, prepared statements, text and binary values, cancellation and error recovery."
    mechanism = "wire"
    compatibility = "PostgreSQL protocol 3.0 with the supported types and catalog queries in the Phase 1 matrix."
}

ael.Component("postgres") {
    title = "SQL server"
    statement = "Plan and execute SQL against the connected branch's transactional catalog, rows and indexes."
    implements = [ref.interface("pgwire")]
    uses = [ref.component("control"), ref.component("transactions")]
    satisfies = [ref.requirement("postgres_clients"), ref.requirement("read_committed"), ref.requirement("sql_surface"), ref.requirement("pg_semantics"), ref.requirement("session_semantics"), ref.requirement("typed_evaluation")]
    preserves = [ref.invariant("sql_observations"), ref.invariant("index_equivalence"), ref.invariant("sync_recovery"), ref.invariant("predicate_truth")]
}

ael.Invariant("sql_observations") {
    title = "Client-visible SQL behavior"
    statement = "For a supported workload on equivalent initial data, result values, types, affected counts, transaction status, SQLSTATE and final logical state match the PostgreSQL oracle."
    description = "Compare complete unordered results as multisets. Preserve duplicate multiplicities. Respect ordering with ties, accounting for values changed after sorting during locking waits. For LIMIT or OFFSET require a total order for exact comparison or validate membership in the allowed slices. Compare concurrent outcomes against legal schedules."
    scope = [ref.component("postgres")]
}

ael.Invariant("index_equivalence") {
    title = "Indexes reflect the same view as rows"
    statement = "At one statement snapshot, an index plan and a full scan satisfy the same query semantics including private changes, inherited entries and tombstones. Compare complete matches before any nondeterministic slicing."
    scope = [ref.component("postgres")]
}

ael.Operation(ref.component("postgres"), "session") {
    title = "Open a branch session"
    statement = "Resolve an authorized DSN at startup. Bind all portals, prepared plans and transaction state to the immutable branch or named snapshot target. Historical sessions remain read-only at a fixed cut."
    interface = ref.interface("pgwire")
    calls = [ref.component("control").operation("admit")]
    post = ["A normal connection to main requires no branch command. Revalidate cached plans after changes to their dependencies."]
    errors = { invalid_target = "Reject an invalid, retired or unauthorized target without falling back to main. A named snapshot has its own admission grant after source drop." }
    preserves = [ref.invariant("scope_binding"), ref.invariant("statement_view")]
}

ael.Operation(ref.component("postgres"), "execute") {
    title = "Execute SQL"
    statement = "Execute simple and parameterized statements through the same transaction engine in autocommit and explicit transactions."
    interface = ref.interface("pgwire")
    calls = [
        ref.component("transactions").operation("select"), ref.component("transactions").operation("modify"),
        ref.component("transactions").operation("commit"), ref.component("transactions").operation("rollback")
    ]
    post = [
        "At READ COMMITTED, SELECT FOR UPDATE waits and rechecks the latest qualifying row. At REPEATABLE READ and SERIALIZABLE, conflicting changes since snapshot acquisition can require 40001. Retain transaction locks until commit or abort of the owning scope. A top-level error can release them before the client clears its failed block.",
        "Enforce constraints against concurrent changes. Publish transactional DDL with its catalog, index and row changes or roll back the entire batch.",
        "Explicit catalog reads use the SQL snapshot. Live name resolution follows PostgreSQL catalog invalidation and can see newer DDL. Retained views always resolve their own schema."
    ]
    errors = {
        foreign_key = "Report 23503 for missing referenced keys or NO ACTION violations and 23001 for a parent change rejected by RESTRICT. Preserve any error raised by the resulting child update."
        failed_transaction = "After an error in an explicit transaction reject ordinary commands with 25P02 until recovery."
        protocol_sync = "After an extended query error discard messages through Sync, then return ReadyForQuery with the actual transaction status."
    }
    preserves = [ref.invariant("sql_observations"), ref.invariant("index_equivalence")]
}

impl.Bind(ref.component("postgres")) {
    owns = [impl.glob("pkg/parser/**"), impl.glob("pkg/pgquery/**"), impl.glob("pkg/executor/**"), impl.glob("pkg/bigdecimal/**"), impl.glob("pkg/catalog/**"), impl.glob("pkg/pgwire/**"), impl.glob("pkg/pgcodec/**"), impl.glob("formal/sql_process.py"), impl.glob("formal/extended_process.py"), impl.glob("formal/savepoint_process.py"), impl.glob("formal/psql_dml.py"), impl.glob("formal/psql_process.py"), impl.glob("formal/catalog_joins.py"), impl.glob("formal/catalog_not_null.py"), impl.glob("formal/bytea_process.py"), impl.glob("formal/lower_bound_process.py"), impl.glob("formal/regclass_portal_process.py"), impl.glob("formal/client_sql.py"), impl.glob("formal/orm_process.py"), impl.glob("formal/sqlalchemy_process.py"), impl.glob("formal/int4_process.py"), impl.glob("formal/alembic_process.py"), impl.glob("formal/django_process.py"), impl.glob("formal/reflection_process.py"), impl.glob("formal/constraint_keys_process.py"), impl.glob("formal/foreign_process.py"), impl.glob("formal/jdbc_process.py"), impl.glob("formal/field_metadata_process.py"), impl.glob("verification/rust/sqlx/**"), impl.glob("formal/session_process.py"), impl.glob("formal/schema_process.py"), impl.glob("formal/serial_process.py"), impl.glob("formal/active_record_process.py"), impl.glob("formal/prisma_process.py"), impl.glob("formal/retired_portal.py"), impl.glob("formal/dbeaver_process.py"), impl.glob("formal/transfer_process.py")]
}

impl.Bind(ref.invariant("sql_observations")) {
    verified_by = [
        impl.file("formal/constraint_keys_process.py", purpose = "Compare constraint array order, referenced attributes, index subscripts and field origins with PostgreSQL 18.7 through restart."),
        impl.file("formal/reflection_process.py", purpose = "Check reflection field origins, parameter inference and visibility on PostgreSQL 18.7 and Blood."),
        impl.file("formal/prisma_process.py", purpose = "Compare named primary keys, constraint ownership and standalone unique indexes with PostgreSQL 18.7 through rollback and restart."),
        impl.file("formal/foreign_process.py", purpose = "Check foreign key timing, rollback, validation and parent-child waits against PostgreSQL 18.7."),
        impl.file("formal/serial_process.py", purpose = "Replay Drizzle's SERIAL table and prepared INSERT and compare target binding, failures, rollback and recovery with PostgreSQL 18.7."),
        impl.file("formal/active_record_process.py", purpose = "Verify the real Ruby adapter, type discovery and generated non-composite system catalog against a fresh PostgreSQL 18.7 server."),
        impl.file("formal/schema_process.py", purpose = "Compare ORM namespace creation, discovery, diagnostics, isolation and durable qualified tables with PostgreSQL 18.7."),
        impl.file("formal/session_process.py", purpose = "Check the pinned Active Record settings, reported values and transaction scopes on PostgreSQL and Blood."),
        impl.file("formal/int4_process.py", purpose = "Compare typed integer DDL, DML, range predicates, conversion timing, metadata and recovery with PostgreSQL 18.7."),
        impl.file("formal/bytea_process.py", purpose = "Replay bytea format, inference, escape, index and rollback checks against PostgreSQL 18.7 and the release server, including restart."),
        impl.file("pkg/executor/projection_tests.blood", purpose = "Resolve projected names, source attributes, star expansion and portal rows at the historical cut after a live update and ADD COLUMN."),
        impl.file("pkg/executor/select_attributes_tests.blood", purpose = "Compare ordinary SELECT system attribute diagnostics, error precedence, NULL predicates and tableoid matches with PostgreSQL 18.7."),
        impl.file("pkg/executor/history_error_tests.blood", purpose = "Compare PostgreSQL 18.7 read-only diagnostics, character positions and failed transaction recovery for DML, locking SELECT and DDL."),
        impl.file("formal/postgres/contention.py", purpose = "Observe PostgreSQL waits for CREATE TABLE and SELECT across DROP INDEX, including primary key names, error positions and final rows. Check that a waiting DROP INDEX releases the old table before waiting on the replacement owner."),
        impl.file("formal/DropIndexOwner.tla", purpose = "Model one replacement or rollback, a waiting DROP INDEX and an optional reader of the new owner."),
        impl.file("formal/DropIndexOwner.cfg", purpose = "Check release before retry, reader exclusion and deletion under the confirmed owner's lock."),
        impl.file("formal/DataRow.lean", purpose = "Prove the four-byte length and field payload round trip, preserving NULL, empty data and arbitrary trailing bytes."),
        impl.file("formal/SimpleWait.tla", purpose = "Distinguish a blocked peer from the holder that must commit or disconnect before resumption. Model handoff of one reserved startup slot and service of a complete cancellation across a stalled event loop, behind an incomplete queued startup, on an ordinary startup, during holder commit, or when the descriptor limit is restored without a disconnect. Replenish the standby only from space beyond the WAL slot. Admit ordinary startups after recovery and distinguish a truncated Query from buffered work at FIN."),
        impl.file("formal/SimpleWait.cfg", purpose = "Require cancellation during a wait even after the startup deadline, one prefix, one completion, a consistent read and progress for a pair of pipelined queries."),
        impl.file("pkg/pgwire/startup_tests.blood", purpose = "Check incremental startup, one refusal per SSL or GSS negotiation method, fatal 0A000 on repetition, protocol negotiation and authentication exchange before Simple Query."),
        impl.file("pkg/pgwire/frontend_tests.blood", purpose = "Consume one complete frontend frame and preserve later messages across partial reads and recoverable Query errors."),
        impl.file("pkg/pgwire/reply_tests.blood", purpose = "Compare Simple Query wire bytes, field origins, NULL lengths, error fields and prefix-only output during waits with one final ReadyForQuery."),
        impl.file("pkg/pgwire/wave6_wire_tests.blood", purpose = "Check NoticeResponse severity, detail, hint and context framing in append_warnings and RowDescription widths for timetz, jsonpath, system identifier and reg types."),
        impl.file("verification/rust/sqlx/compare.py", purpose = "Require the frozen SQLx observations on PostgreSQL 18.7 and compare physical connection events, SQLSTATEs and committed binary values on main."),
        impl.file("formal/extended_process.py", purpose = "Compare exec_params command tags, typed rows, source identities, errors and transaction states on the local SQL subset."),
        impl.file("formal/local_process.py", purpose = "Replay psql and Simple Query through the release server, cancel lock waits in explicit and implicit transactions under descriptor pressure with queued startups and a paused event loop, race holder commit against libpq cancellation on ordinary and reserved connections, check ordinary logins after capacity returns, release locks on truncated input, drain accepted work after a half-close, and use libpq to verify each restart. Check COMMIT before a fatal error and EOF against PostgreSQL and recover the row after a local clock rollback."),
        impl.file("formal/postgres/rollback_clock.c", purpose = "Roll back only the tested server's wall clock after its WAL append, leaving monotonic time and the host clock alone."),
        impl.file("pkg/executor/drop_index_tests.blood", purpose = "Replay PostgreSQL 18.7 DROP INDEX tags, SQLSTATE, multi-target lists, CASCADE, IF EXISTS, identity replacement and concurrent name resolution."),
        impl.file("pkg/executor/origin_tests.blood", purpose = "Check source table OIDs and column numbers against regclass after ALTER, rollback and restart."),
        impl.file("pkg/executor/width_tests.blood", purpose = "Exercise physical row width, alignment, NULL bitmap, compression and external values at the pinned heap limits."),
        impl.file("pkg/executor/namespace_tests.blood", purpose = "Reject implicit catalog collisions before publication, excessive columns and mismatched operator types at their source."),
        impl.file("formal/postgres/relations.py", purpose = "Check the built-in relations that precede public tables in the pinned default search path."),
        impl.file("pkg/executor/index_size_tests.blood", purpose = "Check PostgreSQL compressed and uncompressed B-tree boundaries, diagnostic names, rollback and backfill retry."),
        impl.file("formal/postgres/tuple_limits.py", purpose = "Replay PostgreSQL heap and B-tree size boundaries including PGLZ, diagnostic names and transaction rollback."),
        impl.file("formal/postgres/local_server.py", purpose = "Check the exact Simple Query sequence and observations, including transaction state after errors and effects visible on reconnect."),
        impl.file("formal/postgres/parser.jsonl", purpose = "Distinguish parse failures from later errors by checking whether a leading statement ran on PostgreSQL 18.7."),
        impl.file("pkg/parser/parser_tests.blood", purpose = "Parse whole Query messages from the PostgreSQL transcripts, check statement counts and character positions, and retain owned diagnostics."),
        impl.file("pkg/parser/statements_tests.blood", purpose = "Check typed DDL and row operands and reject silent loss of SQL clauses when converting PostgreSQL parse trees."),
        impl.file("pkg/executor/direct_tests.blood", purpose = "Replay each direct Query with its transaction state, tags, errors, column metadata and rows on live Blood branches."),
        impl.file("pkg/executor/boundary_tests.blood", purpose = "Separate syntax, unsupported operations and execution failure across an explicit commit and a failed transaction."),
        impl.file("pkg/executor/prefix_tests.blood", purpose = "Recover completed Simple Query results once on executor error. Exclude prior wait replies and clear unclaimed results before the next call."),
        impl.file("pkg/executor/write_tests.blood", purpose = "Check type conversion, arity, affected rows, key changes and constraint failures in direct statements."),
        impl.file("pkg/executor/ddl_tests.blood", purpose = "Reject invisible relations and system column collisions, and retain generated primary key names."),
        impl.file("pkg/executor/retention_tests.blood", purpose = "Recover a multi-statement transaction whose encoded UPDATE exceeds sixteen MiB."),
        impl.file("pkg/executor/diagnostic_tests.blood", purpose = "Compare error priority, SQLSTATE and one-based character position across multibyte Query batches."),
        impl.file("pkg/executor/integer_tests.blood", purpose = "Check the SQLSTATE and value of signed, separated and nondecimal bigint input."),
        impl.file("pkg/executor/input_validation_tests.blood", purpose = "Check PostgreSQL 18 non-decimal and underscore-separated numeric tokens, pg_input_is_valid, pg_input_error_info, format() and scalar casts."),
        impl.file("pkg/executor/settings_tests.blood", purpose = "Check startup GUC defaults, set_config and current_setting across extended execution, local overrides and rollback."),
        impl.file("pkg/executor/recursive_cte_tests.blood", purpose = "Check recursive CTE self-reference diagnostics, non-recursive siblings inside WITH RECURSIVE and outer LIMIT bounds."),
        impl.file("pkg/executor/lock_table_tests.blood", purpose = "Compare row lock modes, unfiltered locking reads, LOCK TABLE across all eight table modes, deadlock detection, zero-column tables and SERIALIZABLE READ ONLY DEFERRABLE snapshots."),
        impl.file("pkg/executor/dml_expression_tests.blood", purpose = "Check ON CONFLICT DO UPDATE general scalar expressions and predicates, multi-column UPDATE expressions, scalar VALUES expressions and target-table alias diagnostics."),
        impl.file("pkg/executor/query_compat_tests.blood", purpose = "Compare column-list range aliases, GROUP BY expressions and ordinals, DISTINCT ON, SELECT INTO, integer bitwise/math functions and string functions against PostgreSQL 18.7."),
        impl.file("pkg/executor/wave4_isolation_tests.blood", purpose = "Check tuple update-chain locking, EvalPlanQual recheck, shared and two-key advisory locks, statement_timeout vs lock_timeout precedence, DROP OWNED and TRUNCATE privilege ordering."),
        impl.file("pkg/executor/wave4_scalar_tests.blood", purpose = "Compare unsigned 32-bit oid wrapping and ordering, time precision and timezone parsing, macaddr and geometric scalar types, to_char numeric pictures, md5, hash index metadata and operator-class diagnostics with PostgreSQL 18.7."),
        impl.file("pkg/executor/prepare_view_tests.blood", purpose = "Check general query and temporary views, COPY (SELECT ...) TO, SQL PREPARE/EXECUTE parameter inference and arity diagnostics, CTAS WITH NO DATA/EXECUTE and pg_prepared_statements."),
        impl.file("pkg/executor/wave5_isolation_pipeline_tests.blood", purpose = "Compare NOT VALID and VALIDATE CONSTRAINT foreign key locks, transactional LISTEN/UNLISTEN/NOTIFY delivery, deferred primary key Sync checks, pipelined Sync boundaries, SSI write subqueries and sequence DDL locks with PostgreSQL 18.7."),
        impl.file("pkg/executor/wave5_query_json_tests.blood", purpose = "Check functional-dependency GROUP BY over primary keys and dependent views, column-list CTAS, window execution over grouped rows, raw json slices and Unicode escape diagnostics."),
        impl.file("pkg/executor/wave5_types_tests.blood", purpose = "Compare point/box/line/circle geometry tolerances, extra_float_digits formatting, money rounding and overflow rules, fixed/varying bit strings and macaddr8 operations with PostgreSQL 18.7."),
        impl.file("formal/InheritTempLock.tla", purpose = "Model parent-child table inheritance locking, concurrent detach and private temporary child isolation across SELECT and TRUNCATE."),
        impl.file("formal/InheritTempLock.cfg", purpose = "Check temporary child privacy, exclusive TRUNCATE and discovered inheritance tree stability with schedule witnesses."),
        impl.file("pkg/executor/wave6_roles_reg_inherit_tests.blood", purpose = "Check waiting inheritance discovery, inherited tuple update ordering, foreign temporary child TRUNCATE isolation, role verifier rules, pg_authid access, reciprocal operator drops and regprocedure formatting."),
        impl.file("pkg/executor/wave6_temporal_sequence_tests.blood", purpose = "Compare timetz comparison and binary framing, BC/Julian date boundaries, signed-limit sequence cycling, read-only temporary sequence draws, savepoint sequence RESTART rollback and owned sequence lifetime with PostgreSQL 18.7."),
        impl.file("pkg/executor/wave6_jsonpath_unicode_tests.blood", purpose = "Compare SQL/JSON jsonpath canonicalization and soft input diagnostics, Unicode 16 normalization and builtin collation case mappings and regex classes across permanent and temporary tables with PostgreSQL 18.7."),
        impl.file("pkg/executor/wave8a_lookup_plan_tests.blood", purpose = "Compare commuted comparisons, complete OR and = ANY probes, BETWEEN and BETWEEN SYMMETRIC three-valued bounds, parameter inference and composite IN deduplication with PostgreSQL 18.7."),
        impl.file("pkg/executor/wave8b_pushdown_plan_tests.blood", purpose = "Check ordered expression LIMIT pushdown, RLS residual page refills, zero-row constant-folding diagnostics, extremum probes, inner-join partner probes and parameterized page bounds."),
        impl.file("formal/postgres/compat.py", purpose = "Calibrate per-message comparison on separate disposable clusters. Record product trials separately."),
        impl.file("formal/postgres/known.json", purpose = "Require a reviewed signature for each tolerated pair of observations."),
        impl.file("formal/postgres/upstream.py", purpose = "Check pinned pg_regress, isolation, wire protocol and external client cases."),
        impl.file("formal/postgres/django_settings.py", purpose = "Bind upstream Django application tests to the private PostgreSQL endpoint."),
        impl.file("formal/postgres/negative.py", purpose = "Reject changed observations on the pinned reference."),
        impl.file("formal/postgres/queries.py", purpose = "Compare results, types, errors and connection state for identical inputs.")
    ]
    unverified = [
        impl.Gap { reason = "Compare predicates and ordering that require actual tuple locations or transaction and command IDs. PostgreSQL evaluates these values. The candidate currently rejects such reads with 0A000." },
        impl.Gap { reason = "The 767 Simple Query messages, 12 policy cases and nine client workflows match PostgreSQL. SQL outside those inputs, including user-defined functions, is refused with 0A000. Extend the corpus with each added feature and compare the remaining concurrent schedules." }
    ]
}

impl.Bind(ref.invariant("index_equivalence")) {
    verified_by = [
        impl.file("formal/prisma_process.py", purpose = "Compare backfilled non-NULL keys, repeated NULLs and visibility after failed builds, updates, drops and retries."),
        impl.file("pkg/executor/stored_types_tests.blood", purpose = "Keep the key form of numeric, floating-point, character, interval and timestamp values in PostgreSQL order, with equal SQL values sharing one key."),
        impl.file("pkg/executor/unique_tests.blood", purpose = "Verify standalone unique posting scans, constraint ownership and fork-local drops."),
        impl.file("pkg/executor/drop_index_tests.blood", purpose = "Check rollback scan bounds, inherited posting removal after restart, table locking and independent index replacement on a fork."),
        impl.file("pkg/executor/planning_tests.blood", purpose = "Choose a visible index for equality and trace its real bounds across rollback and two reads of the same transaction."),
        impl.file("pkg/executor/publication_tests.blood", purpose = "Exercise both physical indexes after concurrent backfill and check atomic rejection of an oversized key."),
        impl.file("pkg/executor/index_size_tests.blood", purpose = "Check PostgreSQL compressed and uncompressed B-tree boundaries, diagnostic names, rollback and backfill retry."),
        impl.file("formal/RetainedIndex.lean", purpose = "Show compaction preserves the winning mutation and logical posting lists for every retained cut."),
        impl.file("pkg/catalog/codec_tests.blood", purpose = "Require intact typed schema and row frames including append-only changes and NULL extension of inherited rows."),
        impl.file("pkg/catalog/keys_tests.blood", purpose = "Keep physical locators in disjoint, typed table and index namespaces, including duplicate values."),
        impl.file("pkg/executor/direct_tests.blood", purpose = "Compare both paths independently with each PostgreSQL result across the same committed and private changes."),
        impl.file("pkg/executor/boundary_tests.blood", purpose = "Check backfill and historical index deletion across checkpoint, primary key reuse and restart."),
        impl.file("pkg/executor/write_tests.blood", purpose = "Inspect physical entries for both secondary indexes after key moves, NULL transitions, deletion and rollback."),
        impl.file("pkg/executor/retention_tests.blood", purpose = "Compare three-column rows and five index probes on restored and surviving branches before and after compaction."),
        impl.file("formal/postgres/plans.py", purpose = "Compare PostgreSQL sequential and named index paths with expected rows across private writes and fixed snapshots.")]
    unverified = [impl.Gap { reason = "Direct SQL exercises both paths for the demo. Force both plans across the full candidate corpus before and after fork, rollback, compaction and restart, including historical connections." }]
}

ael.Requirement("sql_surface") {
    title = "Phase 1 SQL surface"
    statement = "Support relational queries, transactional schema migrations, constraints, access policies and typed parameters for the listed client workflows."
    description = "The floor includes every operation below plus the real queries emitted by the client matrix. Reject unsupported syntax or semantics without effects. Physical PostgreSQL files, WAL format, extension ABI and server internals are outside compatibility."
}

ael.Operation(ref.component("postgres"), "query") {
    title = "Relational query surface"
    statement = "Resolve quoted and schema-qualified names, aliases, casts, expressions, parameter types and NULL semantics against the session's search path."
    post = [
        "Support SELECT, DISTINCT, WHERE, INNER, LEFT, RIGHT, FULL and CROSS JOIN, correlated subqueries, EXISTS, UNION ALL, CTEs and recursive CTEs.",
        "Support GROUP BY, HAVING, count, sum, avg, min, max, window functions including row_number, rank and aggregate OVER, ORDER BY with NULL placement, LIMIT and OFFSET.",
        "Support boolean, smallint, integer, bigint, real, double precision, numeric with precision and scale, text, varchar, bytea, uuid, date, time, timestamp, timestamptz, interval, jsonb and arrays of supported scalar types.",
        "Round-trip NULL, empty strings, Unicode, numeric boundaries, timestamps with offsets, JSONB field and containment operators and array subscripts through text and binary bindings.",
        "Provide SHOW, SET, SET LOCAL and RESET for search_path, TimeZone and transaction isolation, and identify the actual server and its compatibility target."
    ]
    errors = { unsupported = "Return an explicit error on an unsupported feature, type or setting. Never accept a setting and ignore its effects." }
    satisfies = [ref.requirement("sql_surface")]
    preserves = [ref.invariant("sql_observations"), ref.invariant("predicate_truth")]
}

ael.Operation(ref.component("postgres"), "migrate") {
    title = "Transactional schema migrations"
    statement = "Create, rename and drop schemas, tables and indexes, and alter columns and constraints using the same branch transaction as data changes."
    post = [
        "Cover ADD, DROP and RENAME COLUMN, ALTER TYPE with conversion, defaults, identity and serial columns, nullability, primary and unique keys, CHECK and foreign keys including composite keys.",
        "Cover ordinary and unique multi-column B-tree indexes with equality, range and ordered scans. A new index becomes usable only when complete at publication.",
        "CREATE, ALTER and DROP update dependent metadata atomically. Enforce dependency checks, RESTRICT and explicit CASCADE. Validate existing rows by default. Where PostgreSQL accepts NOT VALID, publish the constraint as unvalidated and enforce it on subsequent writes before the explicit validation scan.",
        "Support INSERT with multiple VALUES or SELECT, UPDATE FROM, DELETE USING, RETURNING and ON CONFLICT DO NOTHING or DO UPDATE against a unique arbiter.",
        "Enforce immediate and deferrable foreign keys on both sides, including NO ACTION, RESTRICT, CASCADE, SET NULL and SET DEFAULT. Check the same invariants after conflict waits."
    ]
    errors = {
        invalid_data = "Compare invalid conversions, NOT NULL, CHECK, unique and referential violations with PostgreSQL. A failed migration leaves no partial catalog or backfill after rollback."
        stale_plan = "Invalidate dependent plans or fail with the PostgreSQL error when the prepared result shape can no longer be honored."
    }
    satisfies = [ref.requirement("sql_surface")]
    preserves = [ref.invariant("index_equivalence")]
}

ael.Operation(ref.component("postgres"), "policy") {
    title = "SQL authorization and row policies"
    statement = "Enforce roles, membership, GRANT, REVOKE, object privileges and row-level security inside the caller's branch authority."
    post = [
        "Support SET ROLE and RESET ROLE within authorized membership. SQL privileges cannot expand the database, scope or branch grant.",
        "Support ENABLE, DISABLE and FORCE ROW LEVEL SECURITY and CREATE, ALTER and DROP POLICY with USING and WITH CHECK. Test owner, member and unprivileged roles against PostgreSQL.",
        "Apply current access restrictions to historical reads, snapshots, diffs and their metadata. Reject an inspection if equivalent filtering cannot be enforced.",
        "A branch fork copies schema policies but grants no admission to the target. Roles and grants on a child cannot change its parent."
    ]
    errors = { denied = "Reject insufficient privileges with 42501 where PostgreSQL reports an error. Preserve filtering where it hides rows instead." }
    satisfies = [ref.requirement("sql_surface")]
    preserves = [ref.invariant("scope_binding"), ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "protocol") {
    title = "Wire session lifecycle"
    statement = "Negotiate startup, authenticate, report session parameters and support repeated simple and extended queries on one connection."
    interface = ref.interface("pgwire")
    post = [
        "Support protocol 3.0 startup and version negotiation, TLS for remote sessions, SCRAM-SHA-256, ParameterStatus, BackendKeyData and ReadyForQuery.",
        "Handle Query with multiple statements, Parse, Bind, Describe, Execute with row limits, portal suspension, Close, Flush, Sync, Terminate and cancellation of the matching active command.",
        "Support named and unnamed statements and portals, parameter inference, per-column formats, RowDescription, affected row counts and transaction states idle, active transaction and failed transaction.",
        "After cancellation roll back the interrupted statement when still abortable. Resolve an in-flight commit by its durable outcome. Disconnect releases session resources and aborts uncommitted work."
    ]
    errors = { invalid_message = "For invalid messages, transaction errors and synchronization, compare protocol outcomes and subsequent usability with the pinned server." }
    preserves = [ref.invariant("sql_observations")]
}

ael.Flow("client_matrix") {
    title = "Required client workflows"
    statement = "Run each workflow on PostgreSQL 18 and the Blood server with the same client version, driver settings and initial schema."
    mode = "pipeline"
    steps = [
        "Compare output alias precedence, nullable JOIN filters and IN lists, atomic multi-column updates, boolean and bounded varchar, catalog OID ordering, type aliases, system attributes, information schema, SQLAlchemy index inspection, DEALLOCATE and rollback reuse, and DROP TABLE with dependent keys.",
        "Calibrate client SQL with PostgreSQL in both slots. Track uncovered server features separately and keep session advisory lock acquisition and release as positive pool_reset expectations. Distinguish unimplemented catalog columns (0A000) from unknown names (42703), including partial star projections.",
        "Compare transactional table recreation, fresh relation identity and sequence state, rollback to savepoint, deferred checks on unrelated tables and DROP TABLE IF EXISTS after a conflicting drop commits. Include selective reflection above 100 tables and parameter assignment timing on generic UPDATE plans.",
        "Record exact client, driver, ORM and server versions, SQL, protocol formats, configuration and normalized observations. Only the target and credentials may vary.",
        "With psql run a migration, parameterized CRUD, a duplicate key recovered through a savepoint and table description. With DBeaver browse schemas, columns, indexes and foreign keys and edit a row.",
        "Run both psql comparisons on loopback TCP as postgres against main. Require SCRAM-SHA-256 in libpq and verify password authentication on the actual connections.",
        "In BEGIN, Bind a named filtered DELETE RETURNING * and Sync. Add a column locally. Preserve the original portal descriptor and return only the bound fields at Execute. Repeat Execute for DELETE 0, commit and check the deletion.",
        "Render index identifiers as PostgreSQL 18.7 quote_ident does. Compare keyword categories against pg_get_keywords() and check psql table descriptions.",
        "Check the source relation OID and attribute number of every column in the eleven psql description results, including empty results. Reject a changed origin and missing identifier quotes.",
        "Compare catalog IN grouping across nested query levels, resolve pg_get_indexdef arguments even in dead arms and distinguish duplicate ORDER BY targets by their bound operators, conversions and explicit collations.",
        "Compare scalar subquery ordering by bound key, direction and default NULL placement. Check strict definition arguments, duplicate catalog range names before filtering and legal shadowing across query levels.",
        "Bind function arguments and empty UNION arms in psql catalog queries. Materialize grouped IN inputs before comparison. Reject unsupported array casts on the candidate, record PostgreSQL outcomes separately and verify implicit batch rollback on errors.",
        "Bind catalog CASE arms, comparisons and IN lists before scanning. Compare PostgreSQL 18.7 field types, origins, converted literals, NULL truth values and diagnostics even for unreachable branches and empty results.",
        "Describe a 63-byte public table with psql. Compare name and text operands in anchored patterns, equality and IN with constants and column references. Check duplicate ORDER BY targets by expression identity and integer input error precedence before scanning.",
        "Describe public table names containing a dollar sign or a quoted dot with psql. Compare regtype and regnamespace text casts, one-argument primary key and NOT NULL definitions, and NULL for an unknown constraint OID against PostgreSQL 18.7.",
        "Describe one of 30 primary-key tables with psql. Match selective multi-way catalog queries, duplicate rows, ordering, NULL extension and empty descriptors. Bind all expressions before filtering and retain the engine limit on unfiltered products.",
        "Compare explicit and primary-key-implied NOT NULL constraints with PostgreSQL 18.7. Check one row per required table column, generated names and definitions, stable distinct identities, table and index nullability, psql descriptions and fresh identities on retry after ADD COLUMN rollback.",
        "With sqlx and PostgreSQL JDBC exercise pooling, prepared bindings, NULL and binary data, rollback and connection reuse after error.",
        ael.Step(ref.component("postgres").operation("protocol")) { action = "Use pgJDBC 42.7.8 in extended mode with prepareThreshold=-1. Commit bytea 00ff, NULL and empty bytes, then insert a fourth row in an explicit transaction. Require 23505 on a duplicate, 25P02 on the next insert and idle after rollback. Borrow the same physical connection again and require autocommit, binary int8 and bytea fields and exactly the three committed rows in key order." },
        "Use SQLx 0.9.1 with its default startup parameters (client_encoding=UTF8, DateStyle=ISO, MDY, TimeZone=UTC and extra_float_digits=2), SCRAM over loopback without TLS and one pooled connection. Commit prepared bigint and bytea inserts for 00ff, NULL and empty bytes. Read a fourth pending row, require 23505 then 25P02 and roll back. Require the original physical connection on checkout, then force a reconnect. Both reads must return exactly the three committed rows in key order with binary int8 and bytea fields.",
        "Use bytea OID 17 with binary and text parameters and results. Distinguish all octets, NULL and empty, reject malformed escapes and mismatched types, check binary key order and uniqueness, roll back a change and recheck committed rows after restart.",
        "For an ordered SELECT with an inclusive lower bound, exclude NULL, retain duplicate matches, and require the same rows with and without a secondary index. Exercise binary parameters, signed boundaries and type errors.",
        "Run the frozen pool comparison on both servers via SCRAM on loopback as postgres against main. Require session-private temporary tables to shadow permanent names, preserve bound namespaces and snapshots, respect savepoints and mixed rollback and disappear at disconnect. Across a failed mixed commit recover only the surviving permanent writes. Exclude temporary data from forks and refuse temporary creation for budgeted sessions pending accounting.",
        "Resolve user and temporary relation identities from the statement snapshot in extended catalog joins. Compare repeated attribute requests, origin metadata, text and binary values, required flags and nullable expressions. Require the temporary namespace in errors to agree with the same session catalog.",
        "On a clean main over loopback with SCRAM, initialize SQLAlchemy 2.0.54 with Psycopg 3.3.6 and Alembic 1.19.1. Match the first transaction from orm_reference through the hstore lookup and rollback. Compare protocol messages, schemas, READ COMMITTED, conforming strings, aliased Session projections, present and absent type lookups and idle after commit. Only the version banner build suffix may differ. Separately shadow pg_type with a temporary table, preserve qualified lookups, reject a bigint argument to to_regtype with 42883 at the function name and recover unqualified lookup after rollback. This stops before migration DDL.",
        "Compare pg_type.oid with to_regtype in either operand order. Resolve unknown string literals and text arguments to the same type identity as bound text, preserving NULL for absent names.",
        "For integer columns require int4 OID 23, signed four-byte network values, text and binary parameters, typed assignment, stable field origins and integer catalog display. Reject unknown-string overflow at Parse with position and numeric constant overflow at Bind without one, even on a zero-match UPDATE. Compare inclusive bounds, duplicates and NULL before and after indexing, rollback and restart.",
        "For prepared UPDATE from bigint to integer compare BindComplete, SQLSTATE, affected counts and Sync on PostgreSQL 18.7. Require custom cast overflow at Bind, generic overflow only on matching rows at Execute, and input overflow at Bind. Exercise NULL and non-NULL plan histories, source Close and replacement, and cost retention across ADD COLUMN. Cost the indexed equality independently of an out-of-range Bind value. After five normal Binds on an empty indexed integer column, reuse a single bigint parameter for assignment and equality at both overflows. Require BindComplete, UPDATE 0, transaction status T and COMMIT. Explicit integer input still fails at Bind.",
        "Compare CREATE INDEX over an existing row after five NULL probes. Require a fresh source to plan a cheap scan, including after ADD COLUMN and restart. Keep a previously rejected generic estimate. Roll back index creation and verify the index disappears. PostgreSQL retains the table size estimate on an existing definition, but discards it with an earlier uncommitted ADD COLUMN. Test both sides of the two-page cost boundary with 239 and 240 integer/bigint pairs.",
        "Look up int4 and integer through Psycopg on PostgreSQL 18.7 and Blood. Require the same int4 type name, OID 23, array OID 1007 and integer display name.",
        "On a separate clean main execute the first real Alembic create_table and compare the emitted SQL with orm_reference. Check single-column table PRIMARY KEY and UNIQUE constraints through catalog definitions, implicit and explicit NOT NULL, distinct NULLs, generated names, SQLSTATE, failed writes, rollback, fresh reads and restart. Preserve index postings and uniqueness on UPDATE, DELETE, retry and lock waits. Distinguish a unique constraint from a plain index in the schema diff.",
        "Replay the exact first Django CREATE TABLE from orm_reference in a transaction. Require an inline UNIQUE duplicate to identify authors_name_key with 23505 and roll back the table. Check repeated NULLs and preservation of both NOT NULL constraints alongside the Alembic primary and unique keys after restart.",
        "Replay single-column inline, table and ALTER TABLE references to a primary key from the ORM migrations. Check existing rows, explicit NULL on ADD COLUMN, generated and supplied names, table and index ownership, validation and action metadata, immediate NO ACTION, deferred NO ACTION and CASCADE on update with RESTRICT on delete.",
        "Compare the exact constraint and SQLSTATE on failed child writes, SET CONSTRAINTS ALL IMMEDIATE, COMMIT and implicit Sync after Execute. Roll back to a savepoint, repair and force deferred checks. Race both orders of immediate child insertion and parent deletion, plus deferred child commit after a pending deletion. Verify blocker commit and rollback outcomes and repeat action checks after restart.",
        "Check statement-end FK validation after immediate uniqueness, reject conflicting constraint names and allow a parent lookup during a non-key update while blocking it during a unique key change. After waiting for index creation a cascade must maintain the new child index. Retain the complete constraint in the fork diff and charge both writes atomically.",
        "Run the real Django migration through commit. In a C database distinguish a nonunique single-column B-tree text_pattern_ops index from the separate UNIQUE constraint. Preserve the class in definitions and diffs. Check equality with duplicates, ordinary range and ordering operators, rollback and restart. Reject text_pattern_ops on integer with 42804.",
        "Compare full SQLAlchemy unique key, column, domain and enum reflection, Django index discovery and Active Record column defaults in text and binary. Group by the bound catalog values and apply each aggregate's own ordering. Preserve array elements, type metadata, SERIAL defaults and missing comments through restart.",
        "Bind aliased inner and left equality joins at one statement cut. Match duplicate keys, exclude NULL key matches and extend unmatched left rows with NULL. Apply SQL LIMIT and OFFSET after sorting and before portal batching. Resolve qualified targets and predicates for INSERT, UPDATE and DELETE RETURNING.",
        "Replay Active Record foreign key and Django constraint reflection and the inner SQLAlchemy key query. Compare one-based constraint attributes and zero-based index subscripts in text and binary, ordinality, NULLs, distinct constraint and index identities, temporary shadow rollback and restart. Reject a swapped non-first referenced column.",
        "Reflect the migrated books key with SQLAlchemy get_foreign_keys and get_multi_foreign_keys. Distinguish empty and missing relations, shadow a permanent table with a temporary table, roll back and rebind the same statement. Compare the frozen reflection query's parameter types, field origins, binary boolean errors, VARCHAR array equality with NULLs, qualified column references and values before and after restart.",
        "Replay Active Record startup SET and SHOW requests. Verify client_min_messages and IntervalStyle across independent connections, SET LOCAL, reset, savepoint rollback, failed transactions and reconnect. Match ParameterStatus and reject invalid values with 22023.",
        "Use the frozen Drizzle latest-migration SELECT on empty and populated tables. Apply descending order with NULLs first before a literal LIMIT. Check a hidden order column, zero and positive limits, heap and ordered index scans, recovery and a retained snapshot. Resolve names before a negative LIMIT and report 2201W at execution even for an empty result.",
        "Replay the frozen Drizzle migration table CREATE and prepared INSERT. Infer text and bigint in target order and expose SERIAL as int4. Resolve missing, duplicate and mismatched target lists before allocation. Distinguish explicit NULL and explicit keys from omitted columns and DEFAULT, including reordered parameters, repeated CREATE IF NOT EXISTS, RETURNING and restart.",
        "Replay the Drizzle and Prisma CREATE SCHEMA requests. Resolve a bound namespace EXISTS probe, preserve catalog identities and qualified tables across restart, and distinguish reserved names, missing namespaces and duplicates. Keep uncommitted schemas private and roll them back with their contents. Report skipped names at NOTICE unless suppressed.",
        "Compare the four Active Record type probes from orm_reference on a clean PostgreSQL 18.7 database and Blood. Match unordered row multiplicities, pg_type and pg_range field origins, text and binary values, regproc input functions and NULL extension. Initialize the pinned adapter twice across disconnect.",
        "Replay Prisma's two CREATE TABLE statements, standalone CREATE UNIQUE INDEX and named foreign key in one batch. Preserve supplied primary key names. Distinguish constraint and backing index OIDs and expose no constraint for a standalone unique index. Check duplicate keys during build and writes, distinct NULLs, rollback, name reuse, CASCADE and RESTRICT before and after restart.",
        "With each of Drizzle, Prisma, SQLAlchemy with Alembic, Django ORM and Active Record use its PostgreSQL provider for schema migration, relation load, parameterized CRUD, uniqueness failure, rollback and reconnect.",
        "On separate, empty main databases use authenticated loopback connections for the same five native ORM programs and the independent metadata and foreign key probes from orm_reference. Report each reference and product result separately. Fail the comparison on any unsuccessful migration, application assertion or observer check.",
        "Compare actual pg_catalog and information_schema queries including namespaces, classes, attributes, types, indexes, constraints, defaults and object relationships. Normalize generated identifiers by consistent identity mapping.",
        "Repeat branch-local operations after a fork. Verify the parent separately. Record any unsupported operation or work-around as a failing case for that workflow."
    ]
    satisfies = [ref.requirement("postgres_clients")]
    preserves = [ref.invariant("sql_observations")]
}

impl.Bind(ref.flow("client_matrix")) {
    verified_by = [
        impl.file("formal/serial_process.py", purpose = "Replay Drizzle's SERIAL table and prepared INSERT and compare target binding, failures, rollback and recovery with PostgreSQL 18.7."),
        impl.file("formal/active_record_process.py", purpose = "Verify the real Ruby adapter, type discovery and generated non-composite system catalog against a fresh PostgreSQL 18.7 server."),
        impl.file("formal/schema_process.py", purpose = "Compare ORM namespace creation, discovery, diagnostics, isolation and durable qualified tables with PostgreSQL 18.7."),
        impl.file("formal/session_process.py", purpose = "Check the pinned Active Record settings, reported values and transaction scopes on PostgreSQL and Blood."),
        impl.file("formal/sqlalchemy_process.py", purpose = "Compare SQLAlchemy first connect, Alembic setup, Session reads and Psycopg type discovery on PostgreSQL 18.7 and the Blood release."),
        impl.file("formal/postgres/orm/sqlalchemy.jsonl", purpose = "Require the first nine logged SQL and parameter observations and the first CREATE TABLE from the unchanged full ORM reference workflow."),
        impl.file("formal/int4_process.py", purpose = "Exercise ordinary integer keys and fields through libpq, raw Bind and a fresh connection."),
        impl.file("formal/postgres/orm/django.jsonl", purpose = "Replay the pinned first Django CREATE TABLE with an inline UNIQUE constraint."),
        impl.file("formal/constraint_keys_process.py", purpose = "Compare constraint array order, referenced attributes, index subscripts and field origins with PostgreSQL 18.7 through restart."),
        impl.file("formal/reflection_process.py", purpose = "Use both real SQLAlchemy FK inspection APIs and rebind the logged SQL with different inputs."),
        impl.file("formal/django_process.py", purpose = "Check all native Django migration DDL and text pattern index behavior against PostgreSQL 18.7."),
        impl.file("formal/postgres/orm/django_case.py", purpose = "Run exactly the migration from the full Django workflow."),
        impl.file("pkg/executor/pattern_tests.blood", purpose = "Check duplicates, index eligibility, operator class and branch diff."),
        impl.file("formal/foreign_process.py", purpose = "Replay emitted foreign key clauses and independent transaction schedules on separate clean main databases."),
        impl.file("formal/prisma_process.py", purpose = "Run the four emitted migration statements after schema bootstrap, inspect ownership and reject a spurious unique constraint."),
        impl.file("formal/postgres/orm/prisma.jsonl", purpose = "Use the migration's named foreign key and referential actions."),
        impl.file("formal/postgres/orm/active_record.jsonl", purpose = "Use the Rails foreign key independently of serial generation."),
        impl.file("formal/postgres/orm/drizzle.jsonl", purpose = "Replay the inline REFERENCES declaration."),
        impl.file("formal/alembic_process.py", purpose = "Compare the first Alembic CREATE, catalog and constraint diagnostics on PostgreSQL 18.7 and Blood through restart."),
        impl.file("pkg/executor/foreign_tests.blood", purpose = "Require fork-local foreign key definitions and maintain the child index after a DDL wait."),
        impl.file("pkg/executor/unique_tests.blood", purpose = "Check waiting writers, NULL postings, failed updates, forced index reads and unique schema changes."),
        impl.file("pkg/executor/drop_table_tests.blood", purpose = "Exercise DROP TABLE IF EXISTS queued behind a committing or aborting drop and immediately reuse the waiter."),
        impl.file("formal/client_sql.py", purpose = "Compare client SQL, descriptors, SQLSTATEs and session reuse with PostgreSQL 18.7."),
        impl.file("formal/orm_process.py", purpose = "Run each ORM against PostgreSQL 18.7 and the release server, with a separate parent check on routed databases."),
        impl.file("formal/postgres/orm.py", purpose = "Share the native migrations, workloads and independent observer with the frozen reference."),
        impl.file("formal/local_process.py", purpose = "Configure the shared SCRAM verifier and disposable PostgreSQL 18.7 main database for the psql and SQLx comparisons."),
        impl.file("verification/rust/sqlx/Cargo.toml", purpose = "Use the PostgreSQL driver and Tokio runtime without adding Cargo to Blood."),
        impl.file("verification/rust/sqlx/Cargo.lock", purpose = "Freeze SQLx and all driver dependencies for both runs."),
        impl.file("verification/rust/sqlx/src/main.rs", purpose = "Observe prepared transactions, errors, pool reuse, physical reconnect and binary rows using SQLx."),
        impl.file("verification/rust/sqlx/compare.py", purpose = "Check the pinned PostgreSQL 18.7 transcript, reject mutations and require the same SQLx observations from Blood on main."),
        impl.file("verification/rust/tools/verify", purpose = "Run the SQLx comparison in the isolated rust-reference job."),
        impl.file("formal/psql_dml.py", purpose = "Compare simple and extended UPDATE, bound parameter types, filtered DELETE RETURNING and count(*) on PostgreSQL 18.7 and the release process, including empty results, rollback after a constraint violation and a bound DELETE across ADD COLUMN."),
        impl.file("formal/psql_process.py", purpose = "Replay the identical psql workload and controls, reissue all 11 catalog queries, check transactional changes and compare index definitions for all PostgreSQL keywords. Check catalog sort identity, strict NULL propagation and per-query alias scope. Compare empty UNION descriptors, argument binding, grouped IN cardinality and rollback including unsupported array casts."),
        impl.file("formal/catalog_joins.py", purpose = "Compare a 30-table psql description and selective catalog joins against PostgreSQL 18.7 and reject an oversized Cartesian product on the candidate."),
        impl.file("formal/catalog_not_null.py", purpose = "Compare pg_constraint, pg_get_constraintdef, pg_attribute and psql descriptions for required columns including a primary key, UTF-8 name collisions and transactional DDL."),
        impl.file("formal/postgres/keywords.tsv", purpose = "Freeze PostgreSQL 18.7 keyword categories for quote_ident and index definition comparisons."),
        impl.file("formal/describe_results.jsonl", purpose = "Preserve PostgreSQL 18.7 command tags, field names, types, modifiers and rows behind the psql display. Only the relation OID varies."),
        impl.file("formal/bytea_process.py", purpose = "Check binary values, committed data and bytea type and collation metadata on both authenticated loopback servers."),
        impl.file("formal/lower_bound_process.py", purpose = "Compare SELECT >= for bigint, C text and bytea with PostgreSQL 18.7, then repeat on recovered storage."),
        impl.file("formal/jdbc_process.py", purpose = "Compare the complete pinned JDBC transcript and two simultaneous temporary namespaces on PostgreSQL 18.7 and Blood, including rollback, portal cuts, session end and restart."),
        impl.file("formal/field_metadata_process.py", purpose = "Compare independent field metadata joins with reordered aliases, duplicate derived rows and one missing attribute against PostgreSQL 18.7 and the release process."),
        impl.file("pkg/executor/temporary_tests.blood", purpose = "Check fork isolation, work limits, disconnect and mixed publication failure before append and after surviving append."),
        impl.file("formal/postgres/JdbcPool.java", purpose = "Observe prepared writes, the fourth row and its byte 0x2a before failure, transaction states and binary results across two logical leases on one pgJDBC connection."),
        impl.file("nix/sqlancer.nix", purpose = "Run the JDBC probe with the pinned PostgreSQL driver over loopback or a private Unix socket."),
        impl.file("formal/postgres/compat.py", purpose = "Check the frozen JDBC transcript on PostgreSQL 18.7, reject mutations and compare the same workload on the peer."),
        impl.file("formal/postgres/describe_notes.sql", purpose = "Match every catalog query issued by psql 18.7 for the notes table, normalizing its single generated OID."),
        impl.file("formal/dbeaver_process.py", purpose = "Compare DBeaver catalog results, pgJDBC metadata and committed row edits with PostgreSQL 18.7 on main or a fork, pair generated identifiers one to one, reject changed schemas and require the parent to lack the fork's tables."),
        impl.file("formal/postgres/DBeaver.java", purpose = "Replay the captured DBeaver sessions with pgJDBC 42.7.8, read schemas, tables, columns, primary keys, indexes and foreign keys through DatabaseMetaData and edit rows."),
        impl.file("formal/postgres/dbeaver.sql", purpose = "Freeze the statements that DBeaver 26.2.0 sent to PostgreSQL 18.7 while connecting and browsing a table's columns. The trace has no index or foreign key query."),
        impl.file("formal/postgres/local_server.py", purpose = "Record psql 18.7 parameterized CRUD, a duplicate key recovered with a savepoint, table description and index names on PostgreSQL. Product and other client runs remain separate.")
    ]
}
