import ael
import ael.ref
import ael.impl

ael.Operation(ref.component("postgres"), "orm_roundtrip") {
    title = "Execute native ORM migrations and relation writes"
    statement = "Exercise the PostgreSQL provider of each ORM on its own clean database, observing actual client SQL and effects across transactions."
    pre = ["Start with no user tables. Pin each driver and generator. Use the disposable reference socket and stable fixture names and values."]
    post = [
        "Migrate a parent with a unique name and a child with a foreign key and nullable note. Observe the constraints from the database, not only the client model.",
        "Probe the emitted foreign key with direct SQL on separate rolled-back fixtures. SQLAlchemy, Active Record and Drizzle reject changing or deleting the referenced key immediately with 23503. Django defers both failures until constraints are forced. Prisma cascades the key update and rejects deletion immediately with 23001.",
        "Insert a parent and related child, load the relation and observe SQL NULL. Update the note using an apostrophe and Unicode. Require exact round-trip text.",
        "In one transaction replace that note, verify it through the relation in that transaction and then violate the unique name. Require the ORM's duplicate indication and an actual PostgreSQL 23505. Roll back the transaction. A fresh connection sees exactly one original parent with its committed note.",
        "Delete the child and parent, verify both tables are empty and retain the emitted statements and parameter information for review. Record migrations, introspection, transaction boundaries and reconnection separately from the product verdict."
    ]
    satisfies = [ref.requirement("postgres_clients")]
    preserves = [ref.invariant("sql_observations")]
}

ael.Flow("orm_reference") {
    title = "Observe pinned PostgreSQL ORM traffic"
    statement = "Keep executable inputs and actual statements from reference clients independent of the product under test."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("postgres").operation("orm_roundtrip")) { action = "Execute each pinned client workflow and compare emitted statements, errors and rollback observations with PostgreSQL." },
        "Use separate databases for SQLAlchemy with Alembic, Django ORM, Active Record, Drizzle and Prisma. Require the same logical rows, unique name and referenced columns. Preserve each migration's actions and deferral settings.",
        "Check the real PostgreSQL server log for each client's SQL, transaction rollback, failure code and reconnection. Do not replace ORM emissions with hand-written equivalent SQL.",
        "Normalize only incidental values such as backend IDs and temporary paths. Review changes to observed SQL before accepting an updated version. Do not use query count as an application compatibility metric.",
        "Retain client_matrix obligations for protocol formats, the candidate endpoint and branch isolation. A reference-only run leaves them pending."
    ]
    satisfies = [ref.requirement("postgres_clients")]
    preserves = [ref.invariant("sql_observations")]
}

impl.Bind(ref.flow("orm_reference")) {
    verified_by = [
        impl.file("formal/postgres/orm.py", purpose = "Run the clients and check database constraints, logs, duplicate diagnostics and fresh connections."),
        impl.file("formal/postgres/orm/sqlalchemy_case.py", purpose = "Exercise Alembic and SQLAlchemy reflection and relationship operations."),
        impl.file("formal/postgres/orm/django_case.py", purpose = "Apply Django migrations and load the relation using the PostgreSQL backend."),
        impl.file("formal/postgres/orm/active_record.rb", purpose = "Exercise Active Record migration, reflection and transaction rollback."),
        impl.file("formal/postgres/orm/package.json", purpose = "Pin the Node client dependencies."),
        impl.file("formal/postgres/orm/package-lock.json", purpose = "Lock transitive packages for offline reference runs."),
        impl.file("formal/postgres/orm/drizzle_case.cjs", purpose = "Use the Drizzle migrator and node-postgres with parameterized operations."),
        impl.file("formal/postgres/orm/drizzle/0000_library.sql", purpose = "Migrate the Drizzle fixture with unique and foreign key constraints."),
        impl.file("formal/postgres/orm/drizzle/meta/_journal.json", purpose = "Fix the Drizzle migration sequence."),
        impl.file("formal/postgres/orm/prisma_case.cjs", purpose = "Check nested create, relation load, P2002, rollback and reconnect with the generated Prisma client."),
        impl.file("formal/postgres/orm/schema.prisma", purpose = "Define the Prisma migration source and client model."),
        impl.file("formal/postgres/orm/prisma.config.ts", purpose = "Use the local disposable database for Prisma CLI operations."),
        impl.file("formal/postgres/orm/sqlalchemy.jsonl", purpose = "Freeze SQLAlchemy and Alembic statements and diagnostics."),
        impl.file("formal/postgres/orm/django.jsonl", purpose = "Freeze Django statements and diagnostics."),
        impl.file("formal/postgres/orm/active_record.jsonl", purpose = "Freeze Active Record statements and diagnostics."),
        impl.file("formal/postgres/orm/drizzle.jsonl", purpose = "Freeze Drizzle statements and diagnostics."),
        impl.file("formal/postgres/orm/prisma.jsonl", purpose = "Freeze Prisma CLI and client statements and diagnostics.")
    ]
}
