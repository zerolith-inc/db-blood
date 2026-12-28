import ael
import ael.ref
import ael.impl

ael.Operation(ref.component("postgres"), "describe_binding") {
    title = "Describe the prepared statement and each bound result"
    statement = "Resolve parameter types at Parse. Bind chooses input and output formats independently for each portal. Describe reports metadata without advancing execution."
    interface = ref.interface("pgwire")
    post = [
        "ParseComplete precedes the statement's ParameterDescription, including an explicit zero parameter count. Follow with RowDescription for a row-producing statement, otherwise NoData. The statement reports format zero for every field, even after a binary Bind.",
        "After BindComplete, Describe portal returns RowDescription or NoData alone. Preserve column order, aliases, source relation OID and attribute number (both zero for computed expressions), type OID, signed type length, type modifier and actual format.",
        "No format codes select all text. One code applies to all fields. Per-field codes follow the corresponding parameter or result order. Treat length -1 as NULL and 0 as empty. Use network byte order for binary int4.",
        "Distinguish an empty prepared query (NoData, EmptyQueryResponse), a command without RETURNING (NoData, CommandComplete), a zero-column SELECT (zero-field RowDescription and DataRow), and a typed result with zero rows.",
        "Execute itself sends no ParameterDescription or RowDescription. Repeated Describe of a suspended portal keeps its formats and position."
    ]
    satisfies = [ref.requirement("session_semantics")]
    preserves = [ref.invariant("sql_observations")]
}

ael.Operation(ref.component("postgres"), "fetch_portal") {
    title = "Execute, suspend and resume a bound result"
    description = "Apply scope_binding at dispatch of every Execute, including resumed, pipelined or final zero-row probes. Bind, Flush, Sync and a retained cursor position confer no permission to fetch."
    statement = "Each portal keeps its own bindings and next row. Observe the rows and terminal response for each Execute separately, including across Flush and explicit-transaction Sync."
    interface = ref.interface("pgwire")
    post = [
        "For an ordered SELECT, Execute(0) drains all remaining rows. A positive limit larger than the remaining count completes immediately. Reaching a positive limit exactly yields PortalSuspended without CommandComplete, even on the last row.",
        "On resumption send only the next rows. The completing SELECT tag counts rows in that Execute alone. After an exact final batch another Execute returns SELECT 0. A fully drained SELECT does not restart on another Execute.",
        "An INSERT RETURNING can suspend output after applying all changes. Closing the result early discards unread rows without undoing the writes. With three inserts returning one field per row, fetching one then draining reports INSERT 0 2. Fetching exactly three suspends and a final drain reports INSERT 0 0. Both leave three rows.",
        "Flush makes queued responses readable before the client sends Sync. Flush sends no acknowledgement or ReadyForQuery and leaves the implicit unit open. A later error can still roll back an already acknowledged write.",
        "Each Sync reports one ReadyForQuery. Implicit success or abort ends portals with status I. An explicit transaction with status T keeps its portals. A failed explicit block reports E until recovery."
    ]
    satisfies = [ref.requirement("session_semantics")]
    preserves = [ref.invariant("sql_observations"), ref.invariant("sync_recovery")]
}

ael.Operation(ref.component("postgres"), "portal_lifetime") {
    title = "Track statement and portal names independently"
    statement = "Keep separate session-local namespaces for prepared statements and portals. A bound portal retains its plan through source replacement or close."
    interface = ref.interface("pgwire")
    post = [
        "Allow the same name for a statement and a portal. Closing one sends CloseComplete and releases only its own name. Repeating Close for an absent name also succeeds. Bind a fresh portal after Close without parsing the source again.",
        "An unnamed Parse replaces the unnamed statement independently of either portal. An unnamed Bind replaces the unnamed portal independently of either statement. A nonempty Simple Query such as SAVEPOINT replaces both unnamed objects but preserves named objects in an open explicit transaction. An empty Query drops the unnamed statement but leaves the unnamed portal usable there.",
        "Prepared statements survive implicit Sync and transaction end unless independently removed or replaced. End both named and unnamed ordinary portals at commit or rollback, including when suspended. An explicit Sync alone does not remove them.",
        "ROLLBACK TO removes portals created in the discarded scope. An earlier portal keeps movement made in that scope. RELEASE promotes an open portal to the surrounding transaction."
    ]
    errors = {
        duplicate = "Binding an occupied named portal reports 42P03, even after the SELECT has completed. The remaining extended requests are ignored through Sync."
        missing = "Describe or Execute a missing portal with SQLSTATE 34000. Describe or Bind a missing prepared statement with 26000. Recovery after Sync must not replay skipped work."
    }
    satisfies = [ref.requirement("session_semantics")]
    preserves = [ref.invariant("sql_observations"), ref.invariant("sync_recovery")]
}

ael.Flow("portal_cases") {
    title = "Compare extended protocol message sequences"
    statement = "On a fresh protocol 3.0 session per case, require the same ordered response types, field metadata, row payloads, command tags, SQLSTATE, transaction status and subsequent effects as PostgreSQL 18.7. Reference traces alone cannot establish Blood compatibility."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("postgres").operation("extended_cycle")) { action = "Cause a Bind error, then send Execute before Sync. Require discarded commands and recovery at Sync." },
        "Send an implicit INSERT through Execute, Flush and Sync together, then half-close the client write side before reading. Require ParseComplete, BindComplete, INSERT 0 1, one idle ReadyForQuery and EOF. Check publication on another connection and after Blood restarts. Repeat with Flush before Parse and Close, and with a failing Parse before Sync. Preserve ordered responses and roll back the failed cycle.",
        "Pipeline an implicit INSERT and a named binary SELECT with a one-row limit. Flush after suspension, drain the remaining rows and Sync, then half-close before reading. Require ordered binary rows, SELECT 2, one idle ReadyForQuery and EOF. Verify the INSERT from another session and after Blood restarts.",
        "After the INSERT and Flush, omit Sync or truncate its header or the next Parse body before half-close. Require the INSERT completion then EOF without ReadyForQuery or publication. A truncated message after a complete Sync cannot undo that Sync.",
        "Send a complete Sync with a trailing byte twice while idle. Repeat once after an implicit INSERT and again inside BEGIN. Each reports 08P01 and one immediate ReadyForQuery, I or E. Require no publication, reuse of the unnamed statement after implicit rollback and recovery from discard even when Sync itself is malformed.",
        "An empty Parse has no statement to analyze. Keep supplied parameter OIDs, even zero, in ParameterDescription. Bind still checks arity before trying to decode a value for an unresolved type.",
        "Simple Query removes the unnamed statement at entry. Replace the unnamed portal only after successful analysis and planning. An execution failure leaves the new descriptor in the failed block. Successful execution closes the temporary portal.",
        "In BEGIN, Parse and Bind an unnamed SELECT with binary bigint and text results. Flush, then send an empty Simple Query before Sync. Require EmptyQueryResponse and ReadyForQuery T, then T again at Sync. Describe and execute the portal with its original formats and rows. Describe the removed statement and require 26000, E and successful rollback.",
        "In BEGIN suspend an unnamed SELECT after one row and Sync. Simple Query ADD COLUMN replaces that portal before checking table use. Require ALTER TABLE and T, then 34000 and E at Describe portal. Roll back and verify the original schema and data from another session.",
        "In BEGIN suspend a named SELECT with mixed formats at Flush. Before Sync update the remaining row by Simple Query. Check T twice, the original descriptor and row on resume, and isolation on a second connection. Close the portal, ADD COLUMN, require ParameterDescription then 0A000 on Describe statement and E. Roll back and reuse the named statement in text format against the original rows.",
        "In BEGIN, Flush an extended INSERT. Before Sync issue Simple Query SET application_name. Require SET, ParameterStatus and ReadyForQuery T, then another T at Sync. Keep the row private until COMMIT returns I. Read it on another connection.",
        "After idle Close or an extended COMMIT or ROLLBACK ending BEGIN, Flush and send Simple Query before Sync. Include COMMIT completing as ROLLBACK in E. Require idle ReadyForQuery for the query and again for Sync. Check SELECT, empty Query, INSERT visible on another connection before Sync and a successful next extended batch.",
        "From idle, Flush after Parse SELECT, after also binding it, or after binding an INSERT. Before Execute, Simple Query INSERT must report idle and publish to a second connection before Sync reports idle again. A missing relation instead reports 42P01 at position 15 with both idle boundaries. Even an empty Query ends the implicit portal before Sync.",
        "After Parse INSERT and Flush, send a Query body with invalid UTF-8 or trailing bytes. Expect 22021 or 08P01 followed immediately by idle ReadyForQuery. Describe the surviving statement before Sync and require another idle boundary at Sync. Repeat after Execute and require rollback and reuse.",
        "Through Session, Execute an INSERT then fail Parse (42P01), Bind (22003) or Execute (23505). Ignore the next INSERT and any queued recovery with no results or parameter metadata. Require no visible writes before or after Sync. Check I or E, repeat discard after 25P02, recover explicitly from E and publish only a fresh INSERT.",
        "Call Session.query_live directly after an implicit INSERT Execute. Reject a second INSERT with 0A000. Another session sees neither row before or after Sync. Verify a subsequent Simple Query succeeds.",
        "Wait for the Query response before sending Sync. On Blood also repeat the rejected switch followed immediately by another Simple Query. Require a normal response before Sync and neither INSERT visible.",
        "After target rejection in extended Parse, Bind, Describe or Execute, including a resumed wait, ignore queued ROLLBACK through Sync. Require I or failed E and allow fresh recovery.",
        "After an implicit INSERT Execute and a well-formed Simple Query INSERT before Sync, Bind the unnamed statement first after Sync. Require 26000 on both servers, including when Blood refuses the switch, and neither row visible.",
        "From idle, Flush a named parameterized SELECT after Parse alone or after a named Bind. Switch to Simple Query INSERT before Execute. Require idle and publication on another connection before Sync, reject the expired portal with 34000 and reuse the named statement with a new value to read the inserted row in binary.",
        "Keep a named SELECT alongside the unnamed INSERT. Rebind it after a malformed Sync rolls back the INSERT. After a well-formed Query interrupts a second implicit Execute, reject the unnamed Bind with 26000 but reuse the named SELECT to check the original row.",
        "Repeat the switch after an implicit SELECT Execute and after replacing a completed INSERT portal with a fresh Bind. Preserve the post-Execute guard through further analysis. Check the PostgreSQL T, I, XX000 sequence separately from Blood's 0A000, I, I and confirm rollback and reuse.",
        "After COMMIT start another implicit INSERT and Flush. Switch to Simple Query INSERT before Sync. PostgreSQL 18.7 reports T then I and XX000 on the next Parse. Blood reports 0A000 and I before the client sends Sync, then I again at Sync. Require no published writes and subsequent reuse on both servers.",
        "After an implicit INSERT, Parse an empty string with one zero OID and Describe the statement. Require ParseComplete, ParameterDescription [0], NoData and publication at Sync. Bind without a parameter fails with 08P01 and with a NULL or text parameter fails with XX000. Repeat the INSERT with a nonempty unresolved Parse and require 42P18 and no publication.",
        "Repeat the INSERT and empty Parse with int4 and oid (23, 26) together. Preserve both types in order, publish the INSERT at Sync and verify it from another connection. Bind valid text and binary values and require EmptyQueryResponse at Execute. Reject out-of-range text and short or long binary input at Bind.",
        "In BEGIN bind an unnamed ROLLBACK or SELECT. Fail Simple Query on a missing relation and require E, then NoData or 25P02 respectively at Describe and 25P02 at Execute. A duplicate INSERT instead leaves its own NoData descriptor. Recover with a fresh ROLLBACK.",
        "On one connection use Simple Query to set application_name to before, then BEGIN and SET temp. In extended Execute require 25001 immediately before repeated BEGIN completion. Flush a ROLLBACK completion, then issue COMMIT before Sync. Require 25P01 before COMMIT completion, then one restored before ParameterStatus immediately before idle ReadyForQuery. Check idle ROLLBACK warns too.",
        "Commit a Simple Query SET kept with extended COMMIT without repeating the notification. After BEGIN and SET tx, fail separately at Parse (42P01), Bind (08P01) and Execute (23505). Ignore queued ROLLBACK, report the error then restored kept before failed ReadyForQuery at Sync. Reject BEGIN with 25P02. COMMIT must complete as ROLLBACK without warning or another status. Repeat kept without notification.",
        "Before ParseComplete resolve SELECT and DML relation and column names, predicates, ORDER BY, assignment targets, unknown literals and VALUES widths. Report analysis errors immediately with PostgreSQL character positions, even without Bind or Execute. Leave row constraints and numeric-to-bigint casts for later phases.",
        "Execute an INSERT, then only Parse a SELECT with an unknown ORDER BY column. Require 42703 instead of ParseComplete, ReadyForQuery I at Sync, only the previously committed row on a second connection and successful reuse. Check invalid predicates, assignments and VALUES at Parse and repeat a failure inside BEGIN.",
        "For a constant numeric outside bigint range assigned by INSERT or UPDATE, including a later VALUES row or no matching row, require ParseComplete then 22003 without a position at Bind. Describe statement still returns zero parameters and NoData. Unknown strings fail at Parse with a position. Preserve numeric equality and text assignment, and defer NOT NULL checks to Execute.",
        "After a successful INSERT, Bind the overflowing statement without Execute. Sync must return I and keep the earlier INSERT invisible to another connection. Retry Bind after Sync. Inside BEGIN discard a queued ROLLBACK, report E at Sync, then roll back and reuse the connection.",
        ael.Step(ref.component("postgres").operation("fetch_portal")) { action = "Fetch exactly the last row at the Execute limit. Require suspension and completion on the next Execute." },
        "Bind an ordinary SELECT at its statement snapshot and private command boundary. Include earlier writes in this transaction. Exclude later writes here or committed elsewhere. Describe does not scan data or refresh that boundary. Recheck access before every Execute, even when drained.",
        ael.Step(ref.component("postgres").operation("portal_lifetime")) { action = "Replace an unnamed statement with an empty simple query in a transaction. Check that its existing unnamed portal can resume." },
        "Use real libpq prepare and exec_prepared with a UTF8 name on both servers. Require session isolation, 42P05 on duplicate Parse without replacement, 22P02 on bad input and successful binary retry. Compare parameter and row metadata, including 0A000 after a committed ADD COLUMN until Close and fresh Parse.",
        "Distinguish names differing at byte 63 and alias those differing only later, including inside a UTF8 character. Check duplicate Parse and Bind, both Describe targets, binary execution, independent Close and missing names.",
        "In BEGIN allow ADD COLUMN after Parse alone or portal Close. From Bind until the SELECT portal ends require 55006 on the same table at execution, even after source Close, partial or exact suspension or completion. Check failed status, COMMIT as ROLLBACK on error and committed columns and rows on a second connection in every case.",
        "In BEGIN bind a named SELECT. Reject CREATE INDEX on its table with 55006 at execution, also after draining it. Require E and rollback. After portal Close create the same index, commit and drop it from another session.",
        "Keep each SELECT scan's table and chosen index in use from Bind through portal end independently of the reader and prepared statement. Equality against a known NULL needs no scan. Capture the INSERT target row shape at Bind without holding a scan open.",
        "In BEGIN bind a named indexed equality SELECT, close its source and drop an unused index on the same table. Reject removal of the selected index with 55006 at execution before fetching, after partial or exact suspension and after completion. Check Simple Query and extended Execute, E, rollback and observer visibility. Permit removal after portal Close or replacement of an unnamed portal.",
        "Compare literal and bound NULL equality with a non-NULL lookup returning zero rows. Only the former allow DROP INDEX, CREATE INDEX and ADD COLUMN. Check plan-dependent differences separately for ORDER BY and for executing bound UPDATE and DELETE after index removal.",
        "For bigint equality against a numeric beyond bigint range, allow dropping the bigint index. After SELECT 0 keep the table in use and reject ADD COLUMN with 55006.",
        "Bind a single or multiple row INSERT, ADD COLUMN and Execute. Require 42804 before any write, discard to Sync, E, COMMIT as ROLLBACK and unchanged schema and rows on a second connection. Execute before ALTER and rebind the same statement after ALTER to commit both inserts with NULL padding.",
        "After decoding both Bind names, look up the statement before checking the input header. With two input codes and one value or a truncated header, require 26000 for an absent statement and 08P01 for a present one. Discard queued Execute through Sync and retry.",
        "Return named portal formats only with admitted Describe portal and Execute rows. After snapshot release deny both operations, including a suspended fetch. Return no formats for discarded requests.",
        "Bind named and unnamed portals concurrently with different values and formats. Update between Binds, delete before Execute and close and reuse the source name. Each Execute(0) reads its own committed and private prefix. Require 42P03 even after completion, ignore queued Close through Sync, and retain statements but remove portals at transaction end.",
        "Promote a named portal at RELEASE, write another row and bind a second portal. Retry the first after a row wait. Only the second sees the later private row. Require that row to survive commit and be visible to a new transaction.",
        "Resume a named Bind blocked behind DDL with the original arguments and destination. Check independent reader release on Close, rollback, failure, commit and disconnect. On a timed branch deny drained and pending named results at expiry.",
        "For a historical connection keep the original row and schema through concurrent UPDATE and ADD COLUMN, rebind, Close and transaction end. Release its borrowed reader only at disconnect. After branch deletion or snapshot release and name reuse, reject both first and drained Execute against the retired ID even in E. Allow a newly bound ROLLBACK.",
        "In a historical BEGIN bind an INSERT, Parse a SELECT and Execute the INSERT. After 25006 and Sync, Bind the surviving SELECT and require 25P02. Release and reuse the snapshot name. After Sync reject the same Bind against the retired ID before returning a failed-block diagnostic. Allow a freshly bound ROLLBACK.",
        "Recheck current access to the original target before disclosing cached portal or statement metadata, including parameter types for a statement with NoData.",
        "Return parameter OIDs only in an admitted Describe statement reply. Send them once before any row revalidation error, including across a lock wait. Never expose a separate unchecked lookup.",
        "On a live branch, Parse and Bind CREATE TABLE and empty SQL before expiry. After expiry or drop and name reuse, refuse both operations against the old ID, even without an active transaction. Preserve Sync status and allow fresh ROLLBACK in a failed block.",
        "Release a historical snapshot after Bind and reuse its name. Reject Describe portal before and after draining, including retry in a failed transaction. Also release after Parse and Sync and reject Describe statement for SELECT and parameterized INSERT.",
        "In the historical executor, drop a branch, reach its TTL or release a snapshot after one of two matching rows, exact suspension on the second or SELECT 0 completion. Keep Bind values, original columns, a single data scan after index discovery and pending application_name through Sync and Parse replacement. Deny the next Execute before any result, restore the committed setting, report E internally and allow a newly bound ROLLBACK.",
        "Execute an empty portal without a transaction, release its named snapshot and repeat Execute before Sync. Reject the retired identity before returning another empty result.",
        "With the original schema in a read-only transaction, reject bad names and unknown strings at Parse, numeric overflow and locking SELECT at Bind, and valid DML or DDL only at Execute. Verify 25006, E, recovery via fresh ROLLBACK and unchanged pinned rows.",
        "Bind an unnamed SELECT in BEGIN READ ONLY or a historical BEGIN. A Simple Query INSERT with planning overflow (22003) retains the row descriptor, so Describe portal fails with 25P02. A valid INSERT or locking SELECT denied at execution (25006) leaves NoData. Require E, Execute 25P02, rollback and unchanged rows.",
        "In BEGIN READ ONLY or a historical BEGIN, bind an unnamed SELECT then fail a named SELECT FOR UPDATE at Bind with 25006. In E, Describe of the named portal returns NoData and Execute returns 25P02. Describe of the unnamed portal still returns 25P02 for its retained row descriptor. Roll back and read the unchanged row.",
        "In BEGIN READ ONLY or a historical BEGIN, Describe statement before Bind. A locking SELECT reports its fields then fails at Bind with 25006. An overflowing INSERT reports NoData then 22003. After each failure Sync, Describe portal and Execute separately. Require NoData for both, Execute 25P02 for the locking SELECT and EmptyQueryResponse for the overflow. Preserve E through each Sync until rollback.",
        "On the first transition from T to E a previously bound nonempty portal loses its executable command, even for COMMIT or ROLLBACK. A recovery command newly bound in E remains executable across Sync and later Parse errors. Executing it rolls back and ends the portal.",
        "In BEGIN bind an unnamed ROLLBACK or COMMIT without executing it and Sync. After Parse failure or missing statement at Bind, require NoData and Execute 25P02. Bind planning overflow (22003) leaves NoData and EmptyQueryResponse. A wrong SELECT format count (08P01) leaves Describe and Execute both reporting 25P02. After Execute failure require 25P02 on retry and distinguish row from command descriptors.",
        "Ignore queued recovery until Sync. Keep E across portal probes and reject the next write. Confirm unchanged rows on a second connection. Bind ROLLBACK anew in E, Sync, fail another Parse, then Execute to I. Check portal removal and a subsequent published write.",
        "A completed SELECT retains its descriptor until the portal ends. Repeated unlimited Execute returns SELECT 0. Repeating a completed command without RETURNING fails with 55000. An empty statement returns another EmptyQueryResponse.",
        ael.Step(ref.component("postgres").operation("describe_binding")) { action = "After Parse and Sync, describe the unnamed statement and bind with zero, one or one text code per result. Compare a wrong count and retry, then CREATE INDEX and ADD COLUMN from another session. Check error timing and fresh fields after reparse." },
        "Use libpq exec_params and raw unnamed frames for INSERT VALUES and column equality on bigint and text. Resolve omitted and zero OIDs from the column at Parse. Check explicit types, reordered references, absent and conflicting parameters, error positions and Describe statement in parameter-number order. Failed replacement leaves no unnamed statement.",
        "In each INSERT VALUES row reject an invalid parameter number at its position with 42P02 before checking width or coercing earlier unknown strings. Preserve an earlier row's 22P02 ahead of a later row's invalid reference.",
        "In one VALUES row reject conflicting inference for the same unknown number with 42P08. A later row sees the previously inferred type, allowing bigint assignment to text and rejecting text assignment to bigint with 42804. A lone $65536 has earlier untyped parameters (42P18).",
        "Defer 42P18 for sparse parameter numbers through analysis. With k=$65536, an unknown ORDER BY column wins (42703). In VALUES, prefer conflicting inference for the same number (42P08) or an invalid bigint string in a later row (22P02).",
        "Decode each Bind independently of result formats. Distinguish NULL from empty text, preserve UTF8 and SQL-looking bytes as data and accept network-order signed bigint. Compare Bind errors for arity, input codes, invalid text, overflow and both short and long binary values before BindComplete.",
        "Rebind through Sync, replace the source while retaining a portal's earlier values, and check indexed and heap equality including NULL. A conversion failure rolls back prior implicit writes and discards queued requests. In BEGIN require E until a new ROLLBACK after Sync. Check committed rows on a second connection and retry on the original session.",
        "In BEGIN with a bound ROLLBACK, reject Bind input format or parameter count mismatches before portal replacement (Execute 25P02). Replace with an empty portal before reading or converting values (Execute EmptyQueryResponse on failure). Require NoData, E and refusal of the next write in both cases.",
        "In E preserve a newly bound ROLLBACK when a subsequent Bind to a parameterized ROLLBACK fails. Check arity (08P01) before failed-block permission (25P02) and permission before value conversion.",
        "On both servers compare libpq binary results and raw unnamed portals with global or mixed codes. Require signed network-order bigint at both limits and -42, four-byte network-order oid equal to the table origin, unchanged UTF8, NULL and empty text. Simple Query and Describe statement remain text. Preserve portal formats through explicit Sync and Parse replacement. Replace them at the next Bind.",
        "A result code outside 0 and 1 survives Bind and Describe portal. Allow NoData and zero rows. On a nonempty result fail Execute with 22023 before the first DataRow, even for a NULL field. Discard commands to Sync, roll back earlier implicit writes or report E for an explicit block, then check recovery.",
        "For a SELECT with more than one result format code, require one per field or reject Bind with 08P01. Accept explicit text for every field. A command with NoData ignores the result count.",
        "Revalidate the stored result type on Bind and on Describe statement for a row-producing query. If ADD COLUMN changes SELECT *, report 0A000 before BindComplete or after ParameterDescription and before RowDescription. Repeating Bind after Sync still fails until the result type is compatible or the statement is replaced.",
        "Parse SELECT * after an uncommitted column addition, execute a previously bound ROLLBACK, then add a differently named column of the same type from another session. Require 0A000 on Bind and after ParameterDescription on Describe statement. Reparse to obtain the new field name.",
        "Reuse the unnamed statement after implicit Sync, including after Bind failure. Keep a bound portal across explicit Sync and statement replacement. Clear the statement on Simple Query and failed replacement.",
        "In BEGIN insert a row, Bind a SELECT, Sync, Execute, Sync, Describe the portal, Sync and COMMIT. Require unchanged metadata, T until COMMIT, SELECT 0 on another Execute and the new row on a second connection. Probe a completed DELETE and an empty statement twice.",
        "Commit changes between Parse and Bind and between Bind and Execute. Check row contents and counts through explicit Sync and implicit Flush, repeated Describe, rebind, Close, failure and disconnect. On PostgreSQL also issue a later private write through another portal. Verify the private edit boundary separately at the transaction engine.",
        "Use libpq 18.7 exec_params with no parameters and unnamed text portals on the local SQL subset. Compare single-statement DDL, DML and SELECT with PostgreSQL. Flush before Execute and Sync separately. Check publication from a second connection and error recovery on the first.",
        "Describe the same statement and multiple portals with text, binary and mixed formats. Compare direct and computed columns, empty and NULL values, NoData and zero-field responses.",
        "On both servers fetch an unnamed three-row SELECT through Flush in batches of 2+1, 2+2 and 1+0. Check exact-limit suspension, per-Execute tags, implicit expiry, early Close, recovery and reuse. Across explicit Sync, preserve a binary parameter and mixed results through concurrent update and delete, Parse replacement and repeated Describe. In Blood check one scan and deny expired resumes with or without remaining rows.",
        "On both servers interleave two named SELECTs bound across an update with different parameters and formats. Suspend an unnamed sibling, replace the source and one suspended portal by name, then check independent positions, duplicate Bind, failed resume, rollback and retry. On Blood expire a branch with two suspended portals and deny both the next row and the final probe.",
        "Read rows 1,2,3 in batches 2+1 and 2+2, then with no limit. Read through Flush before sending another request. Check the final tag and absence of unsolicited descriptions or ReadyForQuery.",
        "Interleave bound results, rebind after Close, replace unnamed objects and reuse a statement name while the previous plan is suspended. Repeat across Sync, Simple Query, savepoint rollback, release and transaction end.",
        "Observe INSERT RETURNING effects after early Close and completion. Flush a successful write before a duplicate error, discard queued work through Sync and inspect the recovered session."
    ]
    satisfies = [ref.requirement("postgres_clients"), ref.requirement("session_semantics")]
    preserves = [ref.invariant("sql_observations"), ref.invariant("sync_recovery")]
}

impl.Bind(ref.flow("portal_cases")) {
    verified_by = [
        impl.file("formal/negative/rules.py", purpose = "Require TLC counterexamples for lost statement lifetime, stale bindings and incorrect portal recovery at each failure boundary."),
        impl.file("tools/readiness", purpose = "Require the portal schedule count, named counterexamples and complete extended checks on both servers."),
        impl.file("formal/extended_process.py", purpose = "Compare libpq and exact named and unnamed portal frames through Flush and Sync on PostgreSQL and Blood."),
        impl.file("formal/postgres/portals.py", purpose = "Replay ordinary protocol 3.0 operations and compare ordered frames on the disposable PostgreSQL 18.7 socket."),
        impl.file("formal/Extended.tla", purpose = "Check one Boolean write across Flush, Simple Query SET in an explicit transaction, empty Parse and the switch to Simple Query before and after implicit Execute."),
        impl.file("formal/Extended.cfg", purpose = "Require preserved staged writes and publication only at a successful boundary."),
        impl.file("pkg/transactions/portal_tests.blood", purpose = "Check committed and private prefixes, reader release and savepoint scope."),
        impl.file("pkg/transactions/portal_retry_tests.blood", purpose = "Resume a waiting portal with its bound view and commit both later private statements."),
        impl.file("pkg/executor/cycle_entry_tests.blood", purpose = "Prevent direct Simple Query submission from publishing an implicit Execute before Sync."),
        impl.file("pkg/executor/portal_plan_tests.blood", purpose = "Check index choice, ownership across sibling Close and no scan for NULL equality."),
        impl.file("pkg/executor/portal_wait_tests.blood", purpose = "Exercise indexed Bind after a DDL wait, resume and cancellation."),
        impl.file("formal/check.sh", purpose = "Require consecutive Execute results from two named portals bound across an external commit before the statement name is reused."),
        impl.file("formal/NamedBindings.tla", purpose = "One reusable statement name, two plans, two values, two concurrently bound names and one external commit."),
        impl.file("formal/NamedBindings.cfg", purpose = "Check independent plan, value and reader ownership through source reuse, execution, Close and transaction end."),
        impl.file("pkg/executor/named_tests.blood", purpose = "Resume the original named Bind after a DDL wait, recheck branch expiry and fence cached formats after snapshot release."),
        impl.file("pkg/transactions/named_tests.blood", purpose = "Check reader lifetimes and private writes across savepoint release, row wait and retry."),
        impl.file("formal/PortalError.tla", purpose = "One explicit transaction and one unnamed portal across Parse, Bind and Execute failures, repeated Sync and recovery."),
        impl.file("formal/PortalError.cfg", purpose = "Check failed portal responses and distinguish a stale transaction end from a new recovery Bind."),
        impl.file("formal/PortalView.tla", purpose = "One SELECT portal, two external commits and two private writes in either order, unlimited Execute and replacement."),
        impl.file("formal/PortalView.cfg", purpose = "Check both snapshot boundaries, descriptor lifetime and reader release."),
        impl.file("pkg/executor/fetch_tests.blood", purpose = "Check one scan and branch expiry before the next unnamed page or final probe."),
        impl.file("pkg/executor/named_fetch_tests.blood", purpose = "Check independent scans and branch admission for two suspended named results."),
        impl.file("pkg/executor/history_fetch_tests.blood", purpose = "Reject retired historical targets at all three batch boundaries and check executor SET recovery."),
        impl.file("pkg/executor/history_named_bind_tests.blood", purpose = "Check separate descriptors after read-only startup failure on a named portal."),
        impl.file("pkg/executor/history_portal_tests.blood", purpose = "Exercise historical portal identity, cut ownership and PostgreSQL 18.7 read-only error stages through recovery."),
        impl.file("pkg/executor/metadata_tests.blood", purpose = "Reject cached portal and statement metadata after snapshot release, including parameter types without a row descriptor."),
        impl.file("pkg/executor/portal_tests.blood", purpose = "Check scan timing and deny first and drained Execute after branch expiry."),
        impl.file("formal/Rebind.tla", purpose = "Model an unnamed SELECT, implicit Sync and one committed column addition between cycles."),
        impl.file("formal/Rebind.cfg", purpose = "Check statement retention, portal expiry and rejection of obsolete results at Bind."),
        impl.file("formal/Portals.tla", purpose = "Model two named SELECT portals, three rows, limits zero through four, explicit Sync and one savepoint level."),
        impl.file("formal/Portals.cfg", purpose = "Check row advancement, exact-limit suspension and portal lifetimes on successful operations.")
    ]
}
