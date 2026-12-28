# Checking PostgreSQL 18.7 semantics with SQLancer

Run `nix develop -c tools/sqlancer` as an unprivileged user.
Nix pins SQLancer 2.0.0, JDBC and the Unix socket library by hash.
Each run creates a UTF-8 cluster with the C locale and UTC time zone and disables TCP.
The runner accepts no external connection target. The Java code also checks the PostgreSQL version,
data directory and Unix socket connection before creating tables. The runner removes the cluster on exit.

## Acceptance criteria

SQLancer's PostgreSQL NoREC oracle counts the rows that a generated predicate selects in `WHERE`.
It compares that count with the sum of the same predicate cast to an integer for each row.
For example, on the initial data, `SELECT c1 FROM t0 WHERE c1` returns two rows and
`SELECT sum(c1::int) FROM t0` returns 2.

- The [input and run configuration](../nix/SqlancerCheck.java) use four rows of integers, Booleans and text,
  including NULLs and duplicates. Run 64 attempts on one thread with seed 42 and maximum expression depth 2.
  The schema and initial data are fixed because SQLancer 2.0.0 can generate DDL for
  `UNLOGGED` partitioned tables that PostgreSQL 18.7 rejects.
- Exactly 32 comparisons must complete. SQLancer skips the other 32 attempts for reasons such as
  unsupported `FULL JOIN` conditions or invalid casts. Check separate hashes for all generated SQL
  and the skipped subset. Changes to the counts or cases, mismatched values, exceptions and timeouts all fail the check.
- Within [independent_checks](../.ael/simulation.k), this test establishes row count consistency inside PostgreSQL.
  Comparing identical inputs against Blood still requires separate checks for row contents, types,
  SQLSTATE, transaction state and final writes.

## Reproduction and investigation

Repeat the same command at the same revision. Each run prints its `target/sqlancer/run.*/` directory.
It contains SQLancer input up to the current step in `postgres-cur.log`, skipped inputs in `skipped.sql`,
diagnostics in `sqlancer.log` and server logs in `postgres.log`.
Successful runs also retain `generated.sql` with the leading timestamp removed.
For a mismatch, inspect both SQL statements and row counts. Minimize the initial data and SQL and save a regression case.
When changing the generator or inputs, review the diff including skipped inputs before updating hashes.
