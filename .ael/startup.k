import ael
import ael.ref
import ael.impl

ael.Flow("startup_cases") {
    title = "Establish a TLS and SCRAM session with libpq"
    statement = "Connect a PostgreSQL protocol 3.0 client over verified TLS with SCRAM-SHA-256. Check the authenticated session and its first queries on the reference and candidate servers."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("postgres").operation("protocol")) {
            action = "Connect to the postgres database as startup on a private loopback port with sslmode=verify-full, the test server certificate, require_auth=scram-sha-256 and channel_binding=disable to select the base SCRAM mechanism. Require a successful TLS connection, SCRAM password authentication and idle ReadyForQuery."
        },
        "Require protocol 3.0, UTF8 client encoding and UTC TimeZone from libpq before the first query. Record a positive backend PID.",
        "On PostgreSQL 18.7, verify that pg_stat_ssl shows TLS for this backend and SYSTEM_USER identifies scram-sha-256:startup.",
        "Run BEGIN and require an active transaction. SELECT 42::int4, current_user, current_database(), pg_backend_pid() must return one row with 42, startup, postgres and the original PID. Require the transaction to stay active until COMMIT, then require idle state.",
        "Separately, connect pgJDBC 42.7.8 to main as postgres over loopback with SCRAM, sslmode=disable, JVM UTC and default query mode. Accept its UTF8, DateStyle ISO and TimeZone UTC startup. After the driver's Simple Query SET application_name, require server 18.7, UTF8, ISO, MDY date style, UTC, PostgreSQL JDBC Driver and IDLE. Score extended queries and pool reuse separately.",
        "On a concurrent session starting with application_name first, repeat the existing value, change it to the driver name, set a quoted UTF8 name twice and clear it. Each standalone SET must complete before idle ReadyForQuery. Emit application_name ParameterStatus between them exactly when the reported value changes.",
        "Keep two sessions open with distinct startup names first and peer. Change both to second. SET application_name = DEFAULT restores each session's own startup value. Repeating DEFAULT emits no status. Quoted 'DEFAULT' is literal. Check integer normalization (123 and 00123), zero, negative, decimal and exponent spelling, an unquoted name and restoration after clearing. Apply the same standalone SET response order and suppression to each.",
        "Before restoring peer, repeat second on that connection and require no status despite intervening changes on first.",
        "With the current name mixed, BEGIN and SET application_name to tx in separate Queries. Require active state and a tx status after SET. ROLLBACK must report mixed before idle. In one Query setting multi then end, require two SET completions and only the final end status before idle. Repeat mixed after rollback and restore it after the batch to probe the resulting value.",
        "Report any candidate 0A000 for these two SET forms as a compatibility gap. Check rejection separately for no status or name change, failed explicit transaction until ROLLBACK, and idle state after rollback or implicit failure. Never count rejection as a PostgreSQL match.",
        "Fail on either compatibility gap. Require identical responses on both servers. Emit at most one application_name status per Query, after completed commands and errors and immediately before ReadyForQuery, only for a net change. Check a batch returning to the initial value, an empty prior name, DEFAULT in a transaction, commit without repeated notification, and an interleaved peer.",
        "On missing relation or syntax error after a reported SET, restore the committed name with the error before failed ReadyForQuery. A blocked SET returns 25P02 and ROLLBACK does not repeat the status. A final read in a successful implicit batch retains its SET. An implicit failing batch loses its SET. A COMMIT inside a batch preserves its SET even if a later statement fails.",
        "With one row held, suspend a Query after SET and before UPDATE. Require one SET completion, no premature status, and a single final change on successful resume. Cancel a waiting Query with an already reported transaction value and require 57014, restoration and failed state before rollback. Allow PostgreSQL to buffer completed commands until the wait ends.",
        "For Simple Query, require a WARNING NoticeResponse immediately before each COMMIT or ROLLBACK completion outside an explicit block (25P01), and before a repeated BEGIN completion in a live explicit block (25001). Check both severities, SQLSTATE and primary text against PostgreSQL, excluding PostgreSQL source locations. Check psql output and libpq notices, command results, cached name and state.",
        "Exercise standalone and batched controls with SET. An implicit COMMIT retains the setting across a later failure and an implicit ROLLBACK discards it. BEGIN may promote an implicit transaction without warning. A repeated BEGIN preserves the transaction. On subsequent error restore the committed name before failed ReadyForQuery. Failed BEGIN returns only 25P02 and failed COMMIT completes as ROLLBACK without warning.",
        "Repeat BEGIN after SET before a blocked UPDATE. Require exactly one 25001 before that BEGIN completion across wait and resume, then one status before idle. Reject missing, repeated, late or spurious notices.",
        "Replay private mutations of the measured startup parameters, driver state, each SET response, completion and status order, redundant notifications, session interference, transaction states and rollback through the same verifier. Require rejection at the modified observation.",
        "On the release Blood server repeat the libpq steps with sslmode=verify-full as a branch credential whose SQL role is writer. Require pg_stat_ssl and SYSTEM_USER to report TLS and scram-sha-256 with the credential username. current_user reports the role. Compare field types, widths, origins and text and binary values with PostgreSQL. Without TLS on loopback require ssl false.",
        "On both servers require 28000 for a plaintext startup where TLS is mandatory, independently of whether the database exists. Require 0A000 for SSLRequest or GSSENCRequest inside TLS, refuse plaintext sent ahead of the handshake and accept TLS 1.2 and 1.3 but not 1.1.",
        "On Blood reject an untrusted CA and a mismatched host name in the client. Before creating any state refuse a private key file accessible to group or others, a mismatched or unreadable key, and a non-loopback host, required TLS or a remote management listener without a certificate and key. Apply the same rules to a replicated leader and require its SQL and management listeners to use TLS.",
        "Leave SQL and management handshakes incomplete at several points and require concurrent encrypted sessions and the local operator to proceed. Split the login at every byte, exchange values larger than a TLS record and socket buffer, cancel over encrypted and plaintext connections and commit a Query sent in the same write as close_notify."
    ]
    satisfies = [ref.requirement("sql_surface"), ref.requirement("postgres_clients")]
    preserves = [ref.invariant("sql_observations")]
}

impl.Bind(ref.flow("startup_cases")) {
    verified_by = [
        impl.file("formal/postgres/JdbcStartup.java", purpose = "Read the driver's parameters and state immediately after an ordinary connection."),
        impl.file("nix/sqlancer.nix", purpose = "Run the startup probe with pgJDBC 42.7.8 in UTC."),
        impl.file("formal/local_process.py", purpose = "Run the same driver and parallel session status checks against the foreground Blood server and compare waiting, resumed and cancelled SET batches on both servers."),
        impl.file("formal/SimpleWait.tla", purpose = "Bound a waiting Query to one optional SET before UPDATE and one queued read. Check status ordering on completion and suppression on abort."),
        impl.file("formal/SimpleWait.cfg", purpose = "Check the Once invariant and wait progress."),
        impl.file("formal/postgres/local_server.py", purpose = "Run psql with SQLSTATE verbosity and observe libpq Simple Query results."),
        impl.file("formal/postgres/queries.py", purpose = "Read libpq result tags, diagnostics and transaction state for the warning cases."),
        impl.file("formal/postgres/simple_frames.py", purpose = "Frame and read the companion session's Simple Queries."),
        impl.file("formal/postgres/startup.py", purpose = "Use a private PostgreSQL 18.7 cluster to verify libpq TLS, SCRAM authentication, startup parameters and transaction state. Check pgJDBC and raw SET transcripts on both servers and reject mutations."),
        impl.file("formal/tls_process.py", purpose = "Run the verified TLS startup on the release Blood server with the same checks as PostgreSQL. Refuse unsafe configurations, plaintext and injected startups, then hold incomplete handshakes open while other clients proceed."),
        impl.file("pkg/pgwire/encryption_tests.blood", purpose = "Accept one SSLRequest, refuse either negotiation inside TLS and any plaintext behind the request, and keep plaintext cancellation when TLS is required."),
        impl.file("pkg/executor/connection_tests.blood", purpose = "Return the authenticated client's connection values inside a transaction and reject other backends, functions and query shapes."),
        impl.file("tools/readiness", purpose = "Require the PostgreSQL and Blood startup runs, SET boundary observations and negative controls.")
    ]
}
