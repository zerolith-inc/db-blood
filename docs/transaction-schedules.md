# Reproducing transaction contention

These 47 fixed schedules for PostgreSQL 18.7 supplement the [isolation level and lock matrix](../formal/postgres/isolation.py). They map the [AEL acceptance criteria](../.ael/contention.k) to the [SQL the tests execute](../formal/postgres/contention.py).

## How to read the schedules

- Each test runs in its own schema. The table `accounts(id PRIMARY KEY, v)` starts with rows `(1,10), (2,20)`. Operations use READ COMMITTED unless otherwise specified. Most values in the tables refer to v for id=1.
- A, B, and C are separate connections. B→A means B is waiting for A. Before proceeding, a dedicated observer connection uses `pg_blocking_pids` to identify the blocker. For safe snapshot waits, it uses `pg_safe_snapshot_blocking_pids`. Elapsed time alone never establishes that a connection is waiting.
- Once all connections have finished their transactions, the observer checks every row in primary key order. If a statement fails inside an explicit transaction block, the test also checks the failed transaction state, `25P02` on the next ordinary statement, the `ROLLBACK` response to COMMIT, and the return to idle.

## DROP INDEX and name reuse

| Test name (without `test_`) | Operations and expected results |
| --- | --- |
| `primary_name_after_drop` | While A is creating table `t`, B tries to create a table of the same name with a primary key. Verify B→A. Even after C drops index `t_pkey` on another table and commits, B→A persists. When A rolls back, B can use `t_pkey` as the primary key name. A duplicate insert fails with `23505` and the same constraint name. One row remains. |
| `select_during_drop_index` | A drops index `ix`, and B's `SELECT * FROM ix` waits for A. If A commits a table with the same name, B gets one row. If A rolls back, B gets `42809`. Committing only the drop gives `42P01`, and recreating the index on another table gives `42809`. All errors report position 15. |
| `drop_index_rechecks_owner` | On table `t`, A drops index `ix` and then creates an index of the same name on `u`. While B's `DROP INDEX ix` waits for A on `t`, C reads `u`. After A commits, B waits for C on `u`, `pg_locks` shows no remaining lock by B on `t`, and C can read `t`. When C commits, B's drop succeeds. C's next read of `u` waits for B to commit. Verify that `ix` is gone after the commit. |

## Wait queues and SAVEPOINT

| Test name (without `test_`) | Operations and expected results |
| --- | --- |
| `queued_exclusive` | A runs a plain SELECT, B requests ACCESS EXCLUSIVE, and C requests a SELECT. Verify B→A, then C→B. C continues to wait for B after A finishes and reads 11 after B commits 11. |
| `disjoint_table_queue` | D requests a lock on a table shared by C and F, forming a D→F→E→D cycle involving another table. Even when F proceeds first, C still waits for B on the original table and reads the updated value of 11. |
| `linked_table_queues` | Use A's connection for F in the preceding schedule and set `deadlock_timeout` so that D, the last requester, detects the cycle first. Letting A proceed before E suffices to break the cycle. C reads 11 after B. If another connection detects the cycle first, C may proceed first. |
| `queued_cancel` | Queue a SELECT, an ACCESS EXCLUSIVE request, and another SELECT as above, then cancel B. B gets `57014`. C reads 10 while A still holds its read lock. |
| `upgrade_rollback` | A acquires ACCESS SHARE and adds ACCESS EXCLUSIVE after a SAVEPOINT. After ROLLBACK TO, B's SELECT succeeds and C's ACCESS EXCLUSIVE NOWAIT gets `55P03`. |
| `row_upgrade_rollback` | A acquires FOR KEY SHARE and adds FOR UPDATE after a SAVEPOINT. After ROLLBACK TO, B can commit a non-key update to 11. C's FOR UPDATE NOWAIT gets `55P03` until A finishes. |
| `released_write_queue` | After A updates and issues RELEASE, observe B→A and C→B. Verify that C→B persists after A commits. The update sequence is 10→11→13→17. |
| `rolled_back_release_queue` | Once B→A and C→B hold, A rolls back to the outer savepoint. A new NOWAIT request can then obtain 10. The existing queue retains its order. After A finishes, B updates 10→12 and C updates 12→16. |
| `cancel_before_rewind`, `cancel_after_rewind` | If B is canceled and C starts waiting for A before A rolls back to the outer savepoint, C waits until A finishes. If A rolls back to the savepoint before B is canceled, C immediately updates 10→14. |
| `wait_across_release` | Start waiting when the inner subtransaction acquires a lock or performs an update. Verify that RELEASE redirects the wait to the top-level transaction. |
| `release_ownership` | Check 18 combinations of lock-only operations and updates in the outer subtransaction, in the inner subtransaction, and after RELEASE. Verify which XID blocks the waiter and when the waiter resumes after a rollback to the outer savepoint. |
| `compatible_row_reader` | Even while B's FOR UPDATE waits for A's FOR KEY SHARE, C's FOR SHARE reads 10 with NOWAIT, with SKIP LOCKED, and with neither option. Also check the case where C holds ACCESS SHARE on the table and D is waiting for ACCESS EXCLUSIVE. |
| `first_conflicting_xid` | A and B hold SHARE on row 1, and B waits for C on row 2. When C requests row 1, it waits only for A. Canceling B avoids a cycle. If A finishes first, exactly one of B and C gets `40P01`. |
| `row_xid_order` | Combine six compatible pairs of locks held by A and B on row 1 with requests from C that conflict with at least one holder, for 13 cases. A always acquires row 1 first. Repeat with B locking row 2 in advance, for 26 cases in total. C waits for the conflicting holder whose XID was assigned first. If both conflict, C waits for the other holder once the first finishes. |
| `row_xid_survives_rollback` | When B locks another row and rolls back to a SAVEPOINT, it releases the row but retains its top-level XID. If B acquires only ROW SHARE on the table and rolls back to the savepoint, it receives no XID, reversing the subsequent wait order. |
| `reversed_share_cycle` | B locks row 3, then A and B acquire SHARE on row 1 in that order. When B waits for C on row 2, C's update to row 1 waits for B. One of B and C gets `40P01` while A still holds SHARE. If B aborts, C then waits for A. |
| `released_row_relock` | Test 16 pairs of row lock modes by issuing RELEASE on the inner savepoint and reacquiring the lock in the outer subtransaction. Combining the pairs with conflicting lock requests gives 50 cases, plus 15 non-key update cases. For the six weaker and four equal reacquisitions, B waits for the top-level XID and keeps waiting after the outer ROLLBACK TO, while C's new FOR UPDATE NOWAIT succeeds. For the six stronger reacquisitions, B waits for the outer subtransaction and resumes on ROLLBACK TO. |
| `released_row_modes` | For each of the ten conflicting pairs of row lock modes, verify that B starts waiting for A's top-level XID after the inner RELEASE and continues waiting across the outer ROLLBACK TO. |
| `long_tuple_queue` | The wait chain on row 1 is C→F→B→A, and C holds row 2. Once A→E→D holds on another table, D requests row 2. Even if A proceeds before E, B, F, and C acquire row 1 in that order. |
| `row_holder_recheck` | B starts waiting for A, which holds SHARE on row 1. C then acquires SHARE and waits for B on row 2. Only when A finishes and B starts waiting for C does a cycle form. Exactly one of B and C gets `40P01`. |
| `tuple_wait_chain` | A issues RELEASE after an inner FOR UPDATE. Once B→A and C→B hold, A rolls back to the outer savepoint. D acquires row 1 with NOWAIT. Verify D→C→B→A when D requests row 2. Canceling C lets D update row 2 from 20 to 24, while B waits for A to finish. |
| `table_cycle_preserves_tuple_order` | Once C→B→A holds on row 1 and A→E→D holds on another table, D requests row 2, held by C. A proceeds before E on the table. On row 1, B updates 11→12, then C updates 12→13. |
| `tuple_lock_cycle` | B waits for A's top-level XID, and C waits for B's tuple lock. When A rolls back to the outer savepoint and requests C's row, exactly one of the three gets `40P01`. |
| `replacement_cycle` | C locks the row A released by rolling back to the outer savepoint, then waits for B's row. When A finishes, B starts waiting for C, forming a cycle. Exactly one of B and C gets `40P01`, and only the other's update remains. |
| `rolled_back_lock_read` | At SERIALIZABLE, A and B each read a different row with FOR UPDATE, issue ROLLBACK TO, then update the row the other read. After A commits, B's COMMIT fails with `40001`. The final values are 10 and 21. |
| `prior_row_lock` | A creates a SAVEPOINT after FOR UPDATE and rolls back a change to 11, leaving the value at 10. B's update waits for A to finish, then changes 10 to 11. |
| `nested_release` | When A issues RELEASE after an inner change, A reads 11 and C reads 10. Also use `pg_locks` to verify that B's update waits for A's top-level transaction ID. After the outer ROLLBACK TO, C's new FOR UPDATE NOWAIT can obtain 10, but B, already waiting, waits for A to finish before changing 10 to 11. |

In the last example, the change is undone before the existing waiter resumes. Internal transaction IDs identify which transaction blocks a waiter on the reference server.

## Updates and foreign keys

| Test name | Operations and expected results |
| --- | --- |
| `committed_middle`, `aborted_middle` | A adds 1, B adds 2, and C adds 4. Verify B→A and C→B and check `RETURNING old.v,new.v`. A updates 10→11 and B updates 11→13. C updates 13→17 if B commits or 11→15 if B rolls back. |
| `replaced_candidate` | A deletes key 1. While B's UPDATE waits for A, A reinserts the same key and value and commits. B updates zero rows. SQL must distinguish reuse of a primary key from an update to the same row. |
| `locking_predicate` | B's `WHERE v=10 FOR UPDATE` waits for A to commit 11, reevaluates the predicate, and returns zero rows. |
| `conditional_upsert` | After A commits, `WHERE accounts.v=10` is false for B's UPSERT, which returns zero rows. C's FOR UPDATE NOWAIT gets `55P03`. An ordinary update waits for B to commit, then changes 11→12. |
| `fixed_snapshot_commit`, `fixed_snapshot_abort` | After B reads 10 at REPEATABLE READ, A adds 1 and B attempts to add 2. If A commits, B gets `40001` and the final value is 11. If A rolls back, B commits 10→12. |
| `child_commit`, `child_abort` | A inserts a child row referencing parent 1. C can commit a non-key update to 11, but B's delete of the parent waits for A. If A commits, DELETE fails with `23503` and both parent and child remain. If A rolls back, the delete succeeds and only parent 2 remains. |
| `deferred_parent_commit`, `deferred_parent_abort` | A deletes parent 1. B can change parent 2 to 99 and insert a child row referencing parent 1 through a deferred foreign key. B's COMMIT waits for A. If A commits, B gets `23503` and immediately returns to idle. Parent 2 has value 20 and there are no child rows. If A rolls back, parent 1 remains, parent 2 has value 99, and there is one child row. |

## Serialization and aborts

| Test name | Operations and expected results |
| --- | --- |
| `range_repeatable_read`, `range_serializable` | A and B both find no rows with ids 3 through 9. They insert 3 and 4 respectively, then attempt to commit. At REPEATABLE READ, both rows remain. At SERIALIZABLE, one COMMIT fails with `40001`. Retrying from BEGIN, the failed transaction sees the one existing row in the range and skips the insert. |
| `safe_snapshot` | While A is updating the value to 11 at SERIALIZABLE, B's first SELECT at SERIALIZABLE READ ONLY DEFERRABLE waits for A. In this schedule, B reads 10 twice even after A commits. A fresh read after B finishes returns 11. |
| `cancel_releases_earlier_writes` | A changes row 1. B changes row 2 to 99 and then waits on row 1. C waits for B on row 2. Canceling B yields `57014`. C can commit 20→22 before B clears its failed transaction state. The final values are 11 and 22. |
| `three_way_deadlock` | Add a third row with value 30. Each connection adds 1 to its own row and requests an increment of 2 on the next row. Verify the A→B→C→A cycle. Exactly one connection gets `40P01`. Allow any connection to abort. Apply only the increments from the two successful connections to the initial values and compare every row. |

[SavepointWaiters](../formal/SavepointWaiters.tla) models the order of existing waiters after RELEASE and acquisition by a new NOWAIT request on a single row. TLC explores 56 states and checks that all 16 combinations of retry and completion outcomes are reachable. It also checks that the model detects two queue reorderings, premature resumption, and publication of a rolled-back value. PostgreSQL and Blood tests separately cover differences in cancellation timing and cycles involving two rows.

## Running the tests and interpreting the results

Run `nix develop -c tools/postgres` from the repository root. It creates a temporary cluster with a dedicated Unix socket and discards the cluster on exit. To run just these tests in that cluster's environment, use `python3 -I formal/postgres/contention.py -v`. `ZDB_REFERENCE_SOCKET` points to the cluster's socket directory.

These results apply only to the specified orderings on the reference server. Comparisons with Blood over SQL, serializability under arbitrary execution orders, bounds on wait times, and fairness require separate verification.

[Identifying blockers](https://www.postgresql.org/docs/18/functions-info.html) / [Lock conflicts and lifetimes](https://www.postgresql.org/docs/18/explicit-locking.html) / [Isolation levels and serialization](https://www.postgresql.org/docs/18/transaction-iso.html)

## Coverage in Blood's key-value layer

Run `nix develop -c blood test --engine native -k transactions -k locks`. The [transaction engine](../pkg/transactions/engine.blood) owns one database, and the caller interleaves operations using multiple transaction IDs.

- READ COMMITTED and READ UNCOMMITTED fix the snapshot for each statement. If two keys are updated together during a read and garbage collection runs after 24 hours have elapsed, the same statement still sees both old values. The next statement sees both new values.
- REPEATABLE READ and SERIALIZABLE fix the snapshot at the first statement. At commit, a SERIALIZABLE writer checks for changes to the keys and ranges it read, including empty ranges. A conflict aborts the entire transaction. This conservative check can require retries even for serializable histories that PostgreSQL allows.
- Writers request key locks and resume with the same arguments after waiting. They can evaluate update expressions using the value at lock acquisition. Tests cover rollback after SAVEPOINT, reuse of a savepoint name, 18 cases where the source of locks and updates determines which transaction blocks a waiter after the inner RELEASE, and the release of earlier writes when a wait is canceled.
- On a real disk, fork a child while the parent is writing and commit different values for the same key. Verify that updates still uncommitted at shutdown are invisible after restart and that only the committed rows on the parent and child remain.

The [lock manager tests](../pkg/locks/manager_tests.blood) identify the blocker in each of the 26 cases above by making each holder in turn wait on another row and checking whether a cycle forms. For the 50 reacquisition cases, they check the results of a retry after ROLLBACK TO and a new NOWAIT request. PostgreSQL tests cover the SQL for the 15 non-key update cases.

The standalone lock manager tests cover four row lock modes and eight table lock modes. Transactional writes use the UPDATE row lock mode. Future tests will cover SQL lock selection, predicate evaluation after waiting, constraints, timeouts, and connection responses.
