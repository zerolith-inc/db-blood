# Review an agent's changes and apply them to production

Creating a work branch and letting an agent write to it leaves production unchanged. An administrator reviews the effects on production and explicitly approves the reviewed changes. The database then applies them exactly once to the specified target. The examples below use `main` as the target.

The local server exposes these commands on the same administrator socket as branch management. Reviews and masking cover every column type and constraint the SQL catalog stores: composite and unique keys, foreign keys with their actions, CHECK, NOT NULL, defaults, generated columns, identity, and partial, expression and covering indexes. A review can add schemas, domains, tables, views, columns, constraints and indexes and can remove indexes and constraints. It blocks column removal, column type changes, table removal, renamed tables, schemas and indexes, removed primary and foreign keys, changes to standalone sequences, and changes to roles, privileges or policies.

For [per-customer production branches](phase-1.md#a-production-branch-for-each-customer), use `zerolith review create A/staging --into A --checks checks.sql`. Administrators may also choose another authorized work branch in the same isolation scope, whether protected or unprotected, if they can read the source, target and common base. Even administrators cannot apply changes from A to B or to the shared `main`, or review a proposal involving a branch with masked ancestry.

## 1. Choose what data to share

**To bring the results back into production**, use a regular fork. As an administrator, run `zerolith branch create trial --from main --ttl 3600` and grant the agent access only to the work branch.

**If you cannot share production values**, run `zerolith branch mask demo --from main --policy policy.json` as an administrator. Pin the tables and columns by identifier and type. For each column, explicitly choose whether to keep its values, replace them with a specified value or NULL, or use a shared mapping to assign consistent fictitious values across related columns. The database refuses to publish the branch if the policy omits a column, a type has changed, or the replacements violate a uniqueness or foreign key constraint.

For example, a table created on main with OID 16384, a bigint key and a text label can use this policy. The creating branch ID defaults to 0. Column IDs are PostgreSQL attribute numbers. Types use the spelling of `format_type`, such as `integer`, `character varying(4)` or `numeric(6,2)`. Use `keep` or `null` without a value or group. Give numeric, floating-point, date, time, UUID, JSONB and array values as strings and bytea values as `\\x` hexadecimal strings.

Use the same group name for a primary key and every foreign key column that references it. Equal originals then get equal replacements, and `integer` columns can share a group with `bigint`. Masking only one side normally leaves a dangling reference, and the database refuses the policy. A generated column accepts only `keep` and is recomputed from the masked inputs. A view needs no rule because it reads the masked table. Definitions are copied unchanged, including literals in defaults, CHECK constraints, index predicates and row policies. Identity positions restart after the largest masked value instead of revealing how many values production issued.

```json
{
  "columns": [
    {"table_branch": 0, "table_id": 16384, "column_id": 1, "type": "bigint", "action": "synthetic", "group": "items"},
    {"table_branch": 0, "table_id": 16384, "column_id": 2, "type": "text", "action": "constant", "value": "sample"}
  ]
}
```

The optional top-level `revision` string labels a policy. The receipt returns it as `policy_label` together with `policy_revision`, a SHA-256 over the canonical rules and label. Reordering the rules, changing the request ID or choosing another branch name keeps the same revision. The database stores it with the masked root.

Masking may require transforming every row. The database rebuilds indexes and statistics from the transformed data alone and starts an independent history at that point. The agent receives neither the original history nor the replacement mapping. Even after repeated copies and restores from checkpoints, you cannot diff the result against the original production branch or apply it directly to production. Row counts or combinations of retained columns may still identify individuals.

## 2. Set limits on the work

An administrator can set a budget with a command such as `zerolith budget set agent-a --rows 1000 --write-bytes 1048576 --execution-ms 60000`. An unspecified limit leaves that resource unrestricted by this budget. Zero disallows all use of the resource. All connections, branches and run IDs for the same authenticated principal in the same database share the limits.

- **Row count** measures actual row changes. Repeated updates to one row, updates that leave the value unchanged, COPY and cascading foreign key actions all count. An update that matches no rows costs zero.
- **Write volume** counts bytes in uncompressed logical change records. The database measures index and replica storage separately. It rejects operations such as bulk deletions before execution if it cannot measure them exactly.
- **Execution time** sums elapsed milliseconds across connections from the start of execution. Two connections running concurrently for five seconds each use ten seconds. This includes lock waits during execution and excludes time spent idle or queued before execution.

The database reserves rows and bytes together before making a change. If two connections request the last available row at the same time, only one can reserve it. Exceeding a limit fails the statement with `53400`. A rollback releases the reservations for the work it discards. It cannot refund elapsed execution time or independently committed sequence allocations. Exhausting the time budget or stalling while sending results can interrupt work independently of any loss of authorization.

Use `zerolith budget show agent-a` to inspect limits, spent work and reservations. Each set replaces all limits and preserves consumption. The local server checks elapsed time at statement and row boundaries, during waits and during result delivery. Each check reads the current limit, so raising or removing it also applies to a statement already waiting. Wall clock corrections do not affect this accounting. A new transaction can still fail with `57P01` while the clock is behind the last commit. In the extended protocol, Parse and Execute count from dispatch. Bind and Describe count only while they wait for a lock. After exhaustion a client can still run ROLLBACK or ROLLBACK TO SAVEPOINT in either protocol. COMMIT or END in a transaction that has already failed also works, because it only rolls back. A synchronous call such as parsing or sorting can run until the next check. Consecutive statements can share one durable grant of up to 50 milliseconds. If the disk is too full to record a new grant, the statement fails with `53100` and ROLLBACK still works. A tracked transaction rolled back in this state can report `unknown`. An outstanding grant counts as spent after a crash.

To save progress, an authorized user creates a named snapshot. To retry, create a new branch from that snapshot. A checkpoint excludes uncommitted changes, and restoring it does not replenish the budget.

## 3. Preview the effects on production

As an administrator, run `zerolith review create trial --into main --checks checks.sql`. This step leaves production untouched. The report includes the review ID, common ancestor, both branch versions, before and after values and table definitions, affected row counts, cascading changes, required locks, sequence adjustments and check results. `schema` shows each changed table before and after. `locks` lists the PostgreSQL mode per table. `constraints` lists added and removed keys, references, CHECK constraints, defaults and index definitions. `conflicts` names the primary key of each conflicting row, shows both definitions of a conflicting relation, or names the violated constraint. `foreign_key_actions` counts the production rows that each foreign key action reaches and names the `event`, `DELETE` or `UPDATE`, that triggered it. In `effects`, a change caused by such an action ends with the constraint name. `identity_advances` lists each production sequence that must move forward. The review itself advances neither branch version.

| What happened after the fork | Review result |
| --- | --- |
| Production changed row 1 and the work branch changed row 2 | Keep row 1 as it is in production and change only row 2. |
| Both sides changed the same row to the same final state | Skip that row. |
| Both sides set different values on the same row, or one deleted a row the other updated | Report a conflict and block the change. |
| The work branch deleted a parent row and production added two child rows referencing it | With CASCADE, list all three rows and charge them to the budget. With SET NULL or SET DEFAULT, list the updated child rows. With RESTRICT or NO ACTION, block the change. |
| The work branch changed a primary key and production added a row that references the old key | Follow the row to its new key and apply ON UPDATE. ON DELETE never applies. With RESTRICT or NO ACTION, block the change. If the two branches share no record of the row, report `ambiguous_key_change` and block. |
| The combined result violates a unique, foreign key, CHECK or NOT NULL constraint | Name the constraint and block the change. |
| The work branch generated a new ID | Check for collisions with future IDs in production. Show the required sequence advance. Approval then needs `--allow-identity-advance`. The branch's own position is never copied, and production's never moves back. |
| Production already received work from this branch in an earlier approval | Start from the approved source version. Compare only later changes to rows, columns, tables and indexes. Keep what production has since changed or removed. Report a conflict if both sides changed the same row or table definition since then. |
| The work branch created, advanced, altered or dropped a standalone sequence | Report `unsupported_sequence` and block the change. No column shows where the values went, so a collision with production cannot be ruled out. |
| Both sides independently created a table with the same name | Skip it if the definition and all rows match. Otherwise block the change without merging the two. |
| A table lacks a primary key and the rows cannot be matched unambiguously, or column type changes conflict | Allow inspection of the diff. Block the change without guessing how to match the objects. |

Approvals also connect branches through intermediate steps. After `trial` into `staging` and `staging` into `main`, a review of `trial` into `main` starts from the `trial` version that `staging` carried. The report's `base` is the latest version that both branches contain. Approvals that cross through different routes can leave several such versions. The review then combines them, and `base` names the newest. The database retains these versions for as long as two branches can need them, even after the history window has passed.

Validation SQL runs against a private view of production with all proposed changes applied. For example, this query checks that no product has negative inventory.

```sql
SELECT NOT EXISTS (SELECT 1 FROM inventory WHERE quantity < 0);
```

Supply one SELECT in the CLI file. HTTP accepts an ordered `checks` array of SQL strings. The server can prepend a mandatory check from `ZEROLITH_REQUIRED_CHECK` at startup. The local evaluator accepts boolean literals and EXISTS or NOT EXISTS over one table with an optional column-to-literal comparison. It rejects expressions outside this subset.

Every check must return the Boolean value `TRUE` in exactly one row and one column. The check fails on `NULL`, the integer 1, an empty result, multiple rows, multiple columns or an error. Checks cannot use data-modifying CTEs, produce external side effects or contain expressions whose results vary between executions. You cannot skip checks that an administrator has made mandatory.

## 4. Approve the review

Inspect the report with `zerolith review show ID`. It stays readable until `expires_at`, even after approval or closing. Only its `state` changes from `open` to `approved` or `closed`. For example, if the work branch is at version 42 and production is at version 57, an administrator runs `zerolith review approve ID --source-version 42 --target-version 57`.

- Only a `ready` review can be approved. An `empty` review has nothing to apply. For a `blocked` review, fix the cause and create a new review.
- **If either version advances after review, create a new review.** This applies even when someone changes a value and then restores it. In this initial design, frequent unrelated writes to production can make approval difficult.
- If production needs to advance an identity sequence, check the before and after values and add `--allow-identity-advance` to the approval command. Omitting it leaves all changes unapplied.
- At approval, the database rechecks the resources involved, permissions, deadlines, validation conditions and budget. A review lasts at most 24 hours and expires no later than either branch. Applying changes to production incurs a separate charge against the approver's budget.
- The database commits the production changes, approval record, budget charge and request outcome together. A review can take effect only once. If the response is lost, anyone authorized to look up the outcome can use the same management request ID to retrieve the committed result even after the review expires. The work branch remains available.

## 5. Investigate changes and resource use

- Use `zerolith branch origin trial --table items --key '[2]'` to find the transaction that last changed the row identified by the primary key, the authenticated principal, the run and the committed version. Compaction and rollbacks preserve attribution. The result reveals neither the existence of inaccessible rows nor their origins before masking. For a row you can read whose origin you cannot, such as one inherited from a customer template, the command returns `unavailable` without naming the origin. An absent key returns `not_found`.
- Use `zerolith status --retention` to see which branches, reads, reviews, snapshots and recovery points require history. If two branches share 10 GB, deleting just one frees 0 GB of that shared data. `physical_bytes`, `reclaimable_bytes` and the bytes per root count only run files installed by a checkpoint. Runs still held by the WAL alone contribute zero. A `base` root is an approved version of one branch that two others still need for their next review. Deleting the first branch does not free it. The `*_estimate` fields give the logical encoded size of every retained run. `recovery` lists the WAL and checkpoint directory bytes that recovery needs. `reclaimed_bytes` counts files removed since this server opened the store. Totals exclude filesystem overhead and remote replicas.
- To prepare for a lost commit response in regular SQL, run `SELECT zerolith.track_transaction()` immediately after an explicit `BEGIN` and save the tracking ID locally before writing. Use `zerolith transaction show ID` to distinguish an in-progress transaction, a commit with its version, a rollback and an unknown outcome. If restoring an old backup or losing evidence leaves the outcome unknown, the system never resubmits the transaction automatically.

[AEL for changes and budgets](../.ael/agent_work.k) · [AEL for masking and investigation](../.ael/workspaces.k) · [AEL for failures and outcome lookups](../.ael/simulation.k)
