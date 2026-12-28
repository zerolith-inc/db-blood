# Creating a branch while the parent is being updated

**When you fork without specifying a point in time, the child inherits only the parent changes that precede the fork in the database's commit order.** If the parent commits an update after the database accepts the fork request but before it commits the creation of the child, the child reads the updated values. The parent's client need not have received the COMMIT response yet.

## Two-row test procedure

The [acceptance criteria](../.ael/fork_order.k) start with `accounts(id integer primary key, v integer not null)` on the parent and committed rows `(1,10), (2,20)`. In one transaction, the writer on the parent first sets the value for id 1 to 11, then the value for id 2 to 21. Each pair in the table gives the two values returned by `SELECT v FROM accounts ORDER BY id` on the indicated connection.

| When the database commits the creation of the child | Parent writer | Another connection to the parent | Initial values on the child |
| --- | --- | --- | --- |
| After BEGIN, before either update | 10, 20 | 10, 20 | 10, 20 |
| After updating just one row | 11, 20 | 10, 20 | 10, 20 |
| After updating both rows, before commit | 11, 21 | 10, 20 | 10, 20 |
| After the parent issues ROLLBACK with zero, one, or two rows updated | 10, 20 | 10, 20 | 10, 20 |
| After the parent commits, while the response is withheld | Awaiting response | 11, 21 | 11, 21 |
| After the parent receives a successful COMMIT response | 11, 21 | 11, 21 | 11, 21 |

Test each row independently. Include the ordering in which the parent commits between acceptance of the fork request and commit of the fork. In product tests, synchronize the steps of each operation, record the database's commit order, and compare the results using READ COMMITTED connections to the parent and child.

On the child, pick either row and set its value to 99 or delete it. For example, fork after the parent has updated only one row, delete id 1 on the child, then have the parent update the second row and commit. The parent now holds `(1,11), (2,21)`, and the child holds only `(2,20)`. If the parent rolls back, only the parent returns to its initial values. Also test editing the child after the parent commits or rolls back. Verify that the edit leaves the parent and the other row on the child unchanged.

## Errors the model detects

The [TLA+ model](../formal/ForkOrder.tla) and [TLC configuration](../formal/ForkOrder.cfg) cover one parent transaction, one fork, and at most one committed edit on the child. The model uses 0 to represent a missing row after deletion. TLC explored 64 states in the correct model. The table lists the shortest counterexamples obtained by injecting one fault at a time into a temporary copy. “Request” and “fork” mark acceptance and commit of the child creation request. “Commit” refers to the parent's update.

| Injected fault | Order of operations | Violated invariant |
| --- | --- | --- |
| Read uncommitted values at the fork (`cut' = pending`) | Update row 1 → request → fork | `PublicationOrder` |
| Use the values at request time (`cut' = requested`) | Update both rows in order → request → commit → fork | `PublicationOrder` |
| Use the old values until the response arrives | Update both rows in order → commit → request → fork | `PublicationOrder` |
| Always read the parent's current values | Update both rows in order → request → fork → commit | `ChildRows` |
| Advance the child's fork point when the parent commits | Update both rows in order → request → fork → commit | `FixedCut` |
| Keep uncommitted values after rollback | Update row 1 → roll back | `ParentRows` |
| Apply a deletion on the child to the parent as well | Request → fork → delete id 1 on the child | `ParentRows` |
| Read a deleted row from the parent again | Request → fork → delete id 1 on the child | `ChildRows` |

Run `nix develop -c bash formal/check.sh` from the repository root. The model covers visibility over a finite set of operation orderings. Forking is specific to Zerolith. The model cannot verify live Blood connections, indexes, schema changes, crash recovery, or progress guarantees.
