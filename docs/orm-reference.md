# SQL issued by five ORMs

**For the same parent–child relationship, the foreign key created by each migration determines whether a parent ID can change and when a violation surfaces.** We run five ORMs against PostgreSQL 18.7 and check both the resulting table definitions and the behavior visible to the application.

[AEL acceptance criteria](../.ael/orm_reference.k) · [Test runner and comparison code](../formal/postgres/orm.py) · [Phase 1 clients](phase-1.md)

## Foreign key behavior

For each ORM, we populate the tables it creates with author 1 and book 10, which references that author. From a separate connection, we try changing the author's ID from 1 to 2 and deleting the author in independent trials. For these operations only, we send SQL directly to the database so the ORM cannot delete related rows on its own. We roll back each trial.

| Foreign key created by the migration | Change the parent ID | Delete the parent |
| --- | --- | --- |
| SQLAlchemy, Active Record, Drizzle — immediate NO ACTION | UPDATE fails with `23503` | DELETE fails with `23503` |
| Django — deferred NO ACTION | UPDATE succeeds for one row | DELETE succeeds for one row |
| Prisma — CASCADE on update, RESTRICT on delete | The child reference also changes to 2 | DELETE fails with `23001` |

In both Django trials, the subsequent `SET CONSTRAINTS ALL IMMEDIATE` fails with `23503`. Treating Django's `on_delete=models.CASCADE` as the delete action of the generated database foreign key would miss this distinction. We also check `pg_constraint` for the referencing and referenced tables and columns, validation status, deferrability, initial timing, and update and delete actions.

## Operations common to all five ORMs

1. Create the authors and books tables in an empty database. Author names must be unique. Each book references an author ID and allows a NULL note.
2. Insert author `(1, ivy)` and book `(10, 1, NULL)`. Load the relationship and check that the note is NULL.
3. Change the note to `O'Brien 日本` and commit. Check that the string, including the apostrophe and Japanese characters, round-trips exactly.
4. In a new transaction, change the note to `undo` and read it back on the same connection. Insert the same author name with a different ID. Check both the ORM-specific exception and the server's `23505`.
5. After ROLLBACK, close the connection and read the original author and book on a new connection. The note should be `O'Brien 日本` again. Delete the child, then the parent. Verify on an independent connection that both tables contain zero rows.

## Pinned versions and reference data

| Versions and test code | Migration and read operations | SQL and error logs |
| --- | --- | --- |
| [SQLAlchemy 2.0.54, Alembic 1.19.1](../formal/postgres/orm/sqlalchemy_case.py) | Run DDL with Alembic Operations, inspect constraints, use joinedload | [40 entries](../formal/postgres/orm/sqlalchemy.jsonl) |
| [Django 5.2.19](../formal/postgres/orm/django_case.py) | Run Migration.apply, inspect constraints, use select_related | [29 entries](../formal/postgres/orm/django.jsonl) |
| [Active Record 7.2.3](../formal/postgres/orm/active_record.rb) | Run Migration, query foreign keys, use eager_load | [49 entries](../formal/postgres/orm/active_record.jsonl) |
| [Drizzle 0.45.4](../formal/postgres/orm/drizzle_case.cjs) | Apply the [pinned migration SQL](../formal/postgres/orm/drizzle/0000_library.sql) with the migrator, use innerJoin | [27 entries](../formal/postgres/orm/drizzle.jsonl) |
| [Prisma 7.10.1](../formal/postgres/orm/prisma_case.cjs) | Generate the client and DDL diff from the [model](../formal/postgres/orm/schema.prisma), apply the DDL with db execute, load the relationship with include | [26 entries](../formal/postgres/orm/prisma.jsonl) |

Python uses Psycopg 3.3.6, Ruby uses pg 1.6.2, and Node.js uses pg 8.23.1. [Nix](../flake.nix) and the [Node dependency lockfile](../formal/postgres/orm/package-lock.json) pin the environment. Running `nix develop -c tools/postgres` creates five databases and a temporary directory and removes them on exit.

The 171 entries correspond to client requests recorded in the server logs. Five capture intentional unique constraint violations. A single request can contain several DDL statements. The count excludes foreign key trials and checks for remaining rows on separate verification connections.

- We compare the statements PostgreSQL logged, their execution order, bind values when logged, and SQLSTATEs. In some Django examples the client interpolates values. With other drivers, the logs sometimes record SQL and values separately.
- We renumber session IDs in order of first appearance. For SQLAlchemy's constraint query, we replace the table OID with the table name only after verifying that it matches the OID of `public.authors` in that database. This catches queries against the wrong table.
- The fixtures capture one typical migration, read, and write workflow per ORM. This run alone cannot establish coverage of all migration history features, driver settings, wire protocol fields, or behavior on Blood and its branches.

## Comparing the product

Run `nix develop -c blood build --release -o target/zerolith` followed by
`nix develop -c python3 -I formal/orm_process.py target/zerolith`. The same
comparison runs in `tools/verify blood` and fails if any workflow fails. Each client gets an
empty PostgreSQL 18.7 database and a separate empty Blood store, both named
`main`, using SCRAM over loopback. Both runs use the same migration tools,
application code and independent schema and foreign key probes. Keep the
logged Unix socket reference above as a separate check of the exact SQL.

For a routed run, call `compare(name, reference_port, target_port, database)`
with a fresh branch database name from the creation receipt and the same
disposable credentials as the local process fixture. After the branch
workflow, the two migrated tables must still be absent on the empty parent.
A successful connection or partial migration alone cannot pass this check.
