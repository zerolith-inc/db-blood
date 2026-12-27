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
        "Run BEGIN and require an active transaction. SELECT 42::int4, current_user, current_database(), pg_backend_pid() must return one row with 42, startup, postgres and the original PID. Require the transaction to stay active until COMMIT, then require idle state."
    ]
    satisfies = [ref.requirement("sql_surface"), ref.requirement("postgres_clients")]
    preserves = [ref.invariant("sql_observations")]
}

impl.Bind(ref.flow("startup_cases")) {
    verified_by = [impl.file("formal/postgres/startup.py", purpose = "Use a private PostgreSQL 18.7 cluster to verify libpq TLS, SCRAM authentication, startup parameters and transaction state.")]
}
