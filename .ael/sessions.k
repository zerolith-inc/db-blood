import ael
import ael.ref
import ael.impl

ael.Requirement("session_semantics") {
    title = "Reusable PostgreSQL sessions"
    statement = "A PostgreSQL client can reuse a session across errors without losing its transaction boundary, settings or prepared statement semantics."
    description = "On a live branch compare each message, transaction state and subsequent database effects, including which work never ran. Branch admission still applies to every command."
}

ael.Invariant("sync_recovery") {
    title = "Extended query recovery"
    statement = "After an extended query error, ignore remaining operations through the next Sync and never publish the failed unit's writes."
    scope = [ref.component("postgres")]
    description = "Sync ends a normal implicit unit. Sync alone cannot recover a failed explicit transaction. Earlier completed transactions of the same session remain committed."
}

ael.Operation(ref.component("postgres"), "simple_batch") {
    title = "Parse and run Simple Query"
    statement = "Parse the whole Query string for syntax before running its statements, then analyze and execute in order."
    interface = ref.interface("pgwire")
    post = [
        "Empty input, whitespace and comments alone yield EmptyQueryResponse. Extra separators between nonempty statements add no results. A zero-column SELECT still produces one DataRow per qualifying row.",
        "A syntax error later in the string prevents execution of even an earlier BEGIN. A name or type error at execution time preserves preceding responses, then skips the rest of that message.",
        "Without an explicit block all statements in the implicit unit succeed or roll back together. BEGIN can convert the current implicit unit to an explicit one. An explicit COMMIT protects its prefix from later execution errors.",
        "Report one final ReadyForQuery. Distinguish idle I, active transaction T and failed transaction E. A following message in E must recover explicitly before normal execution."
    ]
    errors = {
        position = "Compare one-based character positions in the SQL source that failed, including multibyte characters and earlier statements in its Query string. On prepared statement reanalysis the position can refer to the original PREPARE source instead of EXECUTE."
        details = "Preserve SQLSTATE and the presence and values of schema, table, column, type and constraint fields supplied for the failure. Localized message text and server source locations need not match."
    }
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "extended_cycle") {
    title = "Extended protocol boundaries"
    statement = "Distinguish completing an individual statement, draining pending messages and establishing the transaction status at Sync."
    interface = ref.interface("pgwire")
    post = [
        "Parse creates one prepared statement. Describe statement returns parameter type OIDs and row metadata or NoData. Bind supplies parameter formats, values and result formats. A NULL parameter has no payload and differs from an empty value.",
        "Before ParseComplete resolve SELECT and DML relation and column names, predicates, ORDER BY, assignment targets, unknown literals and VALUES widths. Report analysis errors immediately with PostgreSQL character positions, even without Bind or Execute. Leave row constraints and numeric-to-bigint casts for later phases.",
        "A named statement lives until close or session reset. Replacing the unnamed statement, including by Simple Query, does not destroy named statements. A portal already bound has its own lifetime.",
        "A positive Execute limit can suspend a portal. Continue from the next row on another Execute. Distinguish PortalSuspended from CommandComplete even when a batch exactly fills the limit. Execution does not itself imply commit.",
        "Flush delivers buffered responses without a transaction boundary. Sync returns a single ReadyForQuery, publishing a successful implicit unit or rolling back a failed implicit unit. Preserve T or E inside an explicit block.",
        "An Execute completion tag does not imply a successful commit. A deferred foreign key failure at the implicit Sync can follow INSERT 0 1 with 23503 and then ReadyForQuery I. Publish no inserted row and require no extra Sync for the next request.",
        "An error before Sync discards later extended operations up to Sync, including a queued recovery command. In an explicit block send ROLLBACK or ROLLBACK TO again after Sync. A later independent cycle can proceed."
    ]
    errors = {
        parse = "Reject multiple statements in one extended Parse with 42601. Duplicate named statements report 42P05. Missing prepared statements report 26000."
        portal = "Report 42P03 for a duplicate named portal and 34000 for an invalid portal when executing it."
    }
    preserves = [ref.invariant("sync_recovery"), ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "cursor") {
    title = "SQL cursor lifetime"
    statement = "Keep the cursor's own view and position distinct from the surrounding transaction's ordinary statement snapshots."
    post = [
        "Standalone DECLARE without WITH HOLD outside a transaction fails with 25P01. A multi-statement Simple Query supplies an implicit block for DECLARE followed by FETCH. That ordinary cursor expires at implicit commit. A later READ COMMITTED statement can see newer data while the open cursor keeps reading its original result.",
        "Support FETCH and MOVE with counts, direction and end-of-stream tags. SCROLL permits backward access. NO SCROLL rejects it. CLOSE removes the cursor.",
        "ROLLBACK TO closes cursors opened in the discarded scope. For older cursors neither movement nor CLOSE is undone. A cursor whose own query failed remains unusable after savepoint recovery.",
        "End ordinary cursors on commit or abort. WITH HOLD preserves a successfully committed result until close or session end. Abort of its creating transaction never leaves a held cursor."
    ]
    errors = { missing = "A closed cursor reports 34000. A failed cursor reports 55000 when fetched again after transaction recovery." }
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "prepared_environment") {
    title = "Prepared statement environment"
    statement = "Bind names against the applicable search path and recheck dependent objects and client-visible result shape at execution."
    post = [
        "SQL PREPARE and DEALLOCATE are session operations. A successful PREPARE survives savepoint rollback and full transaction abort. Recheck permissions under the effective role on every execution.",
        "Creating an unrelated earlier same-name table on an unchanged path does not by itself rebind an already prepared name. Changing search_path or invalidating a dependency can trigger fresh resolution.",
        "Re-analyze names before checking output shape. If a projected name no longer resolves after a rename, report 42703. After successful resolution, reject incompatible output changes including a renamed SELECT * result column with 0A000. Explicit projections remain usable when an unrelated column is added.",
        "DEALLOCATE ALL removes prepared statements. DISCARD ALL also clears held cursors, temporary objects and modified session settings. Reject DISCARD ALL inside a transaction."
    ]
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("transactions"), "scope_exit") {
    title = "Transaction scope boundaries"
    statement = "Resolve nested transaction scopes and chained transactions separately from session state and the lifetime of the connection."
    post = [
        "BEGIN inside an open block is not a nested transaction. Use SAVEPOINT for nesting. A savepoint name resolves to the most recent matching live scope. RELEASE removes that scope and everything nested within it.",
        "ROLLBACK TO keeps its target usable. A later rollback to the same target restores its original boundary. A rollback after RELEASE can still undo changes merged into the outer transaction.",
        "SET in a transaction survives commit but rolls back on abort. SET LOCAL masks a session value only through the current transaction. Savepoint rollback restores the settings at the target.",
        "On normal exit, COMMIT AND CHAIN and ROLLBACK AND CHAIN inherit isolation, access mode and deferrability. Start with a fresh snapshot, no old savepoints and no prior transaction-local settings.",
        "For either chain command after an unrecovered error, check ROLLBACK and T. After a top-level error the observed next transaction uses the session defaults. For an error inside a savepoint it retains the outer transaction characteristics."
    ]
    errors = { no_transaction = "Reject AND CHAIN without an active block. A missing savepoint reports 3B001." }
    preserves = [ref.invariant("atomic_batch")]
}

impl.Bind(ref.invariant("sync_recovery")) {
    verified_by = [
        impl.file("formal/extended_process.py", purpose = "Check visibility on a second connection, discarded writes and explicit rollback after Sync on both live servers."),
        impl.file("formal/postgres/extended.py", purpose = "Observe pipeline errors and implicit commit boundaries."),
        impl.file("formal/Extended.tla", purpose = "Model a single-session Boolean write, discard until Sync and explicit versus implicit transaction recovery."),
        impl.file("formal/Extended.cfg", purpose = "Check publication and recovery boundaries across the finite protocol model.")
    ]
    unverified = [impl.Gap { reason = "The model excludes savepoints, COPY and intermediate transaction control within a cycle. Check the actual Blood message decoder, publication and cleanup on a live connection." }]
}

ael.Operation(ref.component("postgres"), "migration") {
    title = "Evolve existing application data"
    statement = "Apply schema changes transactionally while preserving PostgreSQL validation timing, existing row contents and dependency resolution."
    post = [
        "Adding a column with a constant default exposes that value on existing rows. A later default change affects new rows only. Column renames preserve dependencies by identity.",
        "CHECK and foreign key constraints added NOT VALID permit preexisting violations and check new writes. VALIDATE CONSTRAINT fails until repaired. Expose convalidated and the ordered key columns through catalogs.",
        "Roll back failed casts, constraint additions and dependent changes together. An existing reader holding ACCESS SHARE delays rewriting DDL until it releases its lock.",
        "Preserve unique-arbiter inference for partial indexes and distinguish deferrable constraints. A duplicate against an unrelated key still raises a unique violation."
    ]
    preserves = [ref.invariant("sql_observations"), ref.invariant("index_equivalence")]
}

ael.Operation(ref.component("postgres"), "returning") {
    title = "Report changed rows"
    statement = "Match row images, action choice, command counts and final state for INSERT, UPDATE, DELETE, UPSERT and MERGE."
    post = [
        "In PostgreSQL 18 RETURNING, expose old and new images with the absent side null for a plain insert or delete. An upsert update returns the conflicting row as old. Support explicit output aliases.",
        "For MERGE evaluate applicable WHEN clauses in order and apply only the first match. Check MATCHED, NOT MATCHED BY TARGET and NOT MATCHED BY SOURCE. DO NOTHING emits no RETURNING row and does not increment the changed count.",
        "A MERGE updating one target twice fails with cardinality violation and leaves no partial update. At READ COMMITTED, re-evaluate actions after a concurrent update. Do not silently turn a conflicting concurrent insert into an upsert.",
        "Compare conditional updates that lock but return no row with a concurrent NOWAIT probe. Compare RETURNING rows with the persisted values after both statement success and rollback."
    ]
    preserves = [ref.invariant("sql_observations")]
}

ael.Decision("live_rewrite_visibility") {
    title = "Preserve PostgreSQL rewrite visibility"
    statement = "Live sessions follow PostgreSQL's MVCC exceptions for table rewrites and TRUNCATE while retained historical views and forks preserve their own versions."
    rationale = "An application on a live branch must see PostgreSQL's DDL behavior. A durable user-selected past version has a separate immutable schema and row contract."
    governs = [ref.component("transactions"), ref.component("postgres"), ref.component("branches")]
    motivated_by = [ref.requirement("pg_isolation"), ref.invariant("reachable_history")]
}

ael.Operation(ref.component("transactions"), "ddl_visibility") {
    title = "Observe concurrent schema changes"
    statement = "Distinguish the live relation definition, an explicit catalog scan and the tuple versions visible to a preexisting transaction snapshot."
    post = [
        "A prior SELECT on the table holds ACCESS SHARE. A rewriting ALTER TABLE requiring ACCESS EXCLUSIVE waits until the reader releases the lock. A query of a different relation or SELECT 42 does not pin that table's definition.",
        "On an untouched relation rewritten or truncated after a live REPEATABLE READ or SERIALIZABLE snapshot, resolve the current definition. Old storage is not a source of rows for that query. New physical tuples beyond the snapshot are invisible.",
        "After a metadata-only ADD COLUMN with a constant default, a first access can return the new column and its default for an old visible row. Explicit pg_catalog scans still follow the SQL snapshot. Internal name resolution may see a newer definition.",
        "At READ COMMITTED a fresh statement after publication sees the committed replacement. A rolled-back rewrite exposes no new definition or new rows.",
        "Never apply this exception to an explicitly pinned historical view, named snapshot or inherited fork cut. Keep its original schema, rows and index roots reachable through compaction and restart."
    ]
    satisfies = [ref.requirement("pg_isolation")]
    preserves = [ref.invariant("statement_view"), ref.invariant("historical_views")]
}

ael.Flow("ddl_cut_acceptance") {
    title = "Distinguish DDL visibility boundaries"
    statement = "Check the same table rewrite through a live transaction and preexisting branch history without conflating their read contracts."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("postgres").operation("migrate")) { action = "Alter a column referenced by a view. Require 0A000 and the unchanged catalog." },
        ael.Step(ref.component("postgres").operation("migration")) { action = "Rewrite a previously unread table from integer to text after taking a repeatable read snapshot. Require the PostgreSQL empty scan and preserve separately pinned history. Compare result field types and rows with the pinned server in the old and a fresh transaction." },
        "On main create t(v integer) with value 10. Record the version, open a named snapshot and fork a child at that cut. Do not hold a live SQL table lock in the parent.",
        "In a live REPEATABLE READ transaction on main fix the snapshot with SELECT 42. A second connection commits ALTER TABLE t ALTER COLUMN v TYPE text USING v::text.",
        "Require type text and zero rows in the original transaction, then text value '10' in a fresh transaction. On the child, the historical cut and a branch restored from the named pin require integer 10.",
        "Recheck the retained views after GC and restart. Repeat with an initial SELECT on t, proving the writer waits. Repeat with metadata-only ADD COLUMN, TRUNCATE and aborted DDL.",
        "Run the live side against PostgreSQL. Use the saved immutable cut as the branch oracle. A reference-only run cannot pass the combined product scenario."
    ]
    satisfies = [ref.requirement("pg_isolation"), ref.requirement("branch_history")]
    preserves = [ref.invariant("branch_cut"), ref.invariant("reachable_history"), ref.invariant("index_equivalence"), ref.invariant("statement_view"), ref.invariant("sql_observations")]
}
