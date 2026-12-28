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
        "Keep two sessions open with distinct startup names first and peer. Change both to second. SET application_name = DEFAULT restores each session's own startup value. Repeating DEFAULT emits no status. Quoted 'DEFAULT' is literal. Check integer normalization (123 and 00123), zero, negative, decimal and exponent spelling, an unquoted name and restoration after clearing. Apply the same standalone SET response order and suppression to each."
    ]
    satisfies = [ref.requirement("sql_surface"), ref.requirement("postgres_clients")]
    preserves = [ref.invariant("sql_observations")]
}

impl.Bind(ref.flow("startup_cases")) {
    verified_by = [
        impl.file("formal/postgres/JdbcStartup.java", purpose = "Read the driver's parameters and state immediately after an ordinary connection."),
        impl.file("nix/sqlancer.nix", purpose = "Run the startup probe with pgJDBC 42.7.8 in UTC."),
        impl.file("formal/local_process.py", purpose = "Run the same driver and parallel session status checks against the foreground Blood server."),
        impl.file("formal/postgres/simple_frames.py", purpose = "Frame and read the companion session's Simple Queries."),
        impl.file("formal/postgres/startup.py", purpose = "Use a private PostgreSQL 18.7 cluster to verify libpq TLS, SCRAM authentication, startup parameters and transaction state.")
    ]
}
