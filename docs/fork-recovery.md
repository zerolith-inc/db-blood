# Forking during a column addition and restarting

**The child has the new column only if the parent's change committed before the fork in the recovered history.** If the parent committed after the child was created, the child still reads the old schema and rows after restart. Whether the response to the parent's COMMIT arrived has no effect on this order.

## Expected results after recovery

Under the [acceptance criteria](../.ael/fork_recovery.k), the test starts on the parent branch `main`. It creates `items(id integer primary key, v integer not null)` and an index on `v`, then commits row `(1,10)`. A transaction on the parent executes `ALTER TABLE items ADD COLUMN extra integer` followed by `UPDATE items SET v = 11 WHERE id = 1`. P denotes this batch of changes. F denotes creating the child branch `trial` from another connection without specifying a point in time. The tests also cover rolling back after each statement.

| Recovered order | Parent's extra column and v | Child's extra column and v |
| --- | --- | --- |
| No records | Absent, 10 | No child |
| P | Present, 11 | No child |
| F | Absent, 10 | Absent, 10 |
| F → P | Present, 11 | Absent, 10 |
| P → F | Present, 11 | Present, 11 |

A fork after the column addition followed by a rollback on the parent corresponds to the F row. In product tests, run a new statement after the conflicting locks are released and check the catalog for the column. In addition to a full table scan, use the index to look up 10 and 11 separately. Verify that only the lookup for the value shown in the table returns id 1.

## Verification method

The [TLA+ model](../formal/ForkRecovery.tla) represents column presence, row value, and index key separately. The log holds at most two complete records. The values in the F record represent what the child references at the fork point. Even when P and F sync together, they retain their order. After sync, the system publishes one record at a time from the start of the log. Success responses may arrive individually after publication or may never arrive.

All synced records survive a crash, along with any contiguous prefix of the remaining records. After the first crash, the model adds no writes. It syncs the surviving records again and replays them from the beginning. Another crash can occur during replay. The system accepts no reads until it has replayed every record.

The [check configuration](../formal/ForkRecovery.cfg) derives the expected results in the table from the types and order of the applied records and compares them with the actual parent and child states. TLC explored 113 states. The [automated tests](../formal/negative/fork_recovery.py) verify that all 13 cases are reachable by combining the five rows above with the possible outcomes for each success response (delivered or lost). They then change one transition at a time in a temporary copy and require the same configuration to detect the specified violation and counterexample state.

| Faulty transition | Shortest counterexample | Check that detected it |
| --- | --- | --- |
| Include the parent's uncommitted column in F | Add column → log F → sync → publish F | `LiveCut` |
| Use the parent's value at the end of the log when replaying F | Add column → update row → F → P → crash → resync → replay F | `ReplayCut` |
| Omit only the parent's index update after restoring the child | Follow the preceding sequence through replay of F → replay P. The parent row holds 11, but the index holds 10. | `ParentBatch` |
| Truncate the synced log at the replay position on a second crash | Add column → update row → P → F → crash → resync → replay P → crash again. F disappears. | `Prefix` |

Run the following from the repository root.

```sh
nix develop -c python3 -I formal/negative/fork_recovery.py
```

The model covers one parent row, one index, one column addition, one fork at the default point, and operation ordering when the local disk survives. Separate models cover [fork admission and edits on the child](fork-order.md) and [incomplete log tails and recovery progress](recovery-order.md). Actual SQL and locking, WAL corruption, physical indexes, and termination and recovery of Blood processes remain for product tests.
