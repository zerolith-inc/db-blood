# Zerolith DB Phase 1 review guide

> Phase 1 is a development milestone. See the [README](../README.md) for working commands and current limitations.

The goal is to let you use your existing PostgreSQL applications and give an agent a writable database forked from a point in production history. The agent can add columns or delete rows without affecting production. When the work is done, you can inspect the diff and discard the entire branch. To bring changes from a regular fork into production, an administrator must review their effects on production and explicitly approve them.

The single Linux **Blood** binary supports [local storage](branch-kv.md), [transactions](transaction-schedules.md#coverage-in-bloods-key-value-layer) and [SQL](verification-map.md#m5-branching-and-ddl). The source is available under the [Functional Source License (FSL-1.1-ALv2)](../LICENSE.md). Local administrators can create branches, edit data, compare results and issue scoped SQL credentials.

See the [implementation milestones](milestones.md) for the development sequence and acceptance criteria at each stage.

## Default behavior for agent workloads

| Situation | Specified behavior | What to expect |
| --- | --- | --- |
| Many branches start heavy workloads at once | The server reserves capacity for recovery and cancellation. Work branches can use spare foreground capacity. Under contention, protected branches including `main` take priority and receive a fair share per branch regardless of connection count. | Priority alone never interrupts running work. Sustained load can increase wait times on work branches. |
| The local server lacks a free file descriptor to accept a cancellation that arrives during SQL execution | The server replies to the completed Query and handles the pending cancellation before starting the next Query on that connection. | Another connection can still run a read. If the listener is still blocked when that read finishes, that connection's next Query must also wait. If the client closes its sending side with an incomplete next Query, the server rolls back the transaction and releases locks. If the full Query has arrived, the server replies once the listener recovers. |
| The clock moves backward just after a commit, preventing the next statement in the same Simple Query from starting | The server sends each completed response once, in order, and closes the connection with `FATAL 57P01`. | A transaction for which you received a `COMMIT` response has committed. The server closes without sending `ReadyForQuery`. |
| You raise the local connection limit | If enough capacity remains for WAL and cancellation, ordinary authentication and SQL execution work from the first connection after capacity returns. | When only the cancellation slot remains, ordinary connections receive `53300`. |
| All 32 operator slots are occupied | SQL continues without busy polling. | A disconnect lets the next request proceed. |
| Credentials or the branch expire, or permissions are revoked, while fetching results in batches | The current fetch finishes. The server rejects the next `Execute` or `FETCH` before returning any rows. | The server rechecks queued requests at dispatch, even if the client has already sent them. See [how the requested row count affects the result](pgwire-portals.md#batched-reads-and-loss-of-authorization). |
| You need an earlier state | By default, ordinary history covers the last 24 hours. Create a named snapshot to keep a point in time longer. | More updates require more storage. Other protections may prevent reclamation even after 24 hours. |

See the [acceptance criteria](../.ael/control.k) and [verification coverage](verification-map.md) for the requirements and the checks performed so far.

## Apply an agent's work to production

1. Give the agent a regular work branch or a masked branch with the original values replaced. Changes from masked branches remain ineligible for production even after further forks or restores.
2. If needed, set limits on row changes, write volume and execution time across all connections for the same agent.
3. An administrator reviews the effects on production, including cascading deletes. Run validation SQL and block the changes if any conflicts or unverified effects remain.
4. At approval, verify the versions of both the work branch and production. A change to either version requires a new review. On success, all changes commit together.

See [administrator commands, budget accounting, blocked approvals, row origins and storage usage](agent-work.md).

[SQL DML v2](logical-meter.md#sql-dml-encoding-v2) measures supported row changes through Simple Query and extended execution, including retries and rollback. [SQL budgets](logical-meter.md#sql-reservations-and-recovery) enforce row and byte limits on INSERT, UPDATE and DELETE for explicitly bound sessions. [Catalog and sequence charges](logical-meter.md#catalog-and-sequence-encoding-v2) cover CREATE TABLE, ADD COLUMN, CREATE INDEX, DROP INDEX and independent shared counter advances, including OID ranges. Local recovery restores each principal’s spent counters with the committed changes, including after a lost reply. The local server binds durable limits to authenticated principals across branches and meters active SQL time. The [agent workflow](agent-work.md) covers reviewed publication, masked roots, provenance, retention and tracked SQL outcomes. Cross-node failover and renewal remain open.

## Core design decisions

| Decision | Proposed approach | What it means for users |
| --- | --- | --- |
| Restore a past state | Create a new branch from a saved point in time. | A failed restore leaves current data intact. You can restore a saved snapshot even after deleting the original branch. |
| Present a diff | Show changes on both sides relative to the common ancestor. | If both sides edit the same row, you see both edits. For tables without a primary key, the diff shows the change in the number of copies of each distinct row. |
| Authorize a production fork | Require permission to export all source data and permission to create the destination. | An agent allowed to read only some rows cannot fork the branch to access the rest. An administrator can prepare a work branch and grant access to that branch alone. |
| Retry an operation | Keep successful management API results and final business errors by request ID for the database's lifetime. | If a create response is lost, you can look up or retry the operation with the same ID. Storage costs grow with the number of requests. The system never automatically resends ordinary SQL. |
| Assess compatibility | Use PostgreSQL 18 as the baseline and pass all specified operations for the nine clients below. | Passing a subset of SQL tests is insufficient for a compatibility claim. We record versions and state exactly what we verified. |

## 1. Give an agent a work branch

[Configure the socket and credentials](../README.md#branch-a-local-database). Use separate admin shells.

```sh
zerolith start --data-dir "$HOME/.zerolith-local/data"
```

```sh
psql -X -w -d main -c \
  "CREATE TABLE items (id bigint PRIMARY KEY, label text NOT NULL);
   CREATE INDEX items_label ON items(label);
   INSERT INTO items VALUES (1, 'base'), (2, 'keep');"
zerolith branch create trial --from main --ttl 3600
psql -X -w -d trial -c \
  "ALTER TABLE items ADD COLUMN child_only text;
   DELETE FROM items WHERE id = 1;
   UPDATE items SET label = 'child' WHERE id = 2;"
zerolith branch diff main trial --json
```

At this point, `main` still contains the two original rows. Only `trial` has the extra column, and only row 2 remains there. The same results must hold after a server restart. This is the first demo we plan to show. **Completing Phase 1 also requires the failure and compatibility tests below.**

### List branches and snapshots

`branch list` and `snapshot list` return one complete JSON result. Name lookups follow the same pages. The CLI discards partial results if any fetch fails.

A successful branch or snapshot creation returns the new `id`, the selected `source_id` and the data version `source_cut`. For a restore, `source_id` identifies the snapshot. For a fork, template or pin, it identifies the branch. A nested branch also records its destination `parent_id` separately. Request lookup and replay preserve these IDs when names are reused.

Scoped `GET /branches` and `GET /snapshots` return increasing IDs. Each page fits in 64 MiB after JSON encoding. Repeat the same optional positive `limit` with the returned `cursor` until the cursor is absent. Start again on 410, including after a database version change or branch expiry changes the list.

### Inspect committed activity

Run `zerolith history --branch-id 3 --limit 10 --json` or `GET /history?branch_id=3&limit=10`. IDs survive retirement and reuse. Omit the branch filter for snapshots. Filter by exact `--agent-id`, `--run-id` or inclusive `--from-version` and `--to-version`. HTTP uses underscores.

`activity` records each committed SQL write transaction once in order. Local `postgres` has no agent or run even with `application_name`. Expiry logs `expire` with a null principal. Reads, rollback, allocations, rejections and retries add nothing. Legacy writes stay unattributed. Receipts outlive activity.

### Compare and page through changes

Run `zerolith branch diff main trial --limit 2 --json` or `GET /diff?left=0&right=3&limit=2`. Pages start on the left. Pin both heads or select versions or Unix seconds with `--left-version`, `--left-at` and their right equivalents. The server pins the base too. A change over the 64 MiB page limit returns 413.

Repeat options with `--cursor TOKEN` or `&cursor=TOKEN`. Each API retains 32 scans of 64 cursors, checks access on every page and excludes later commits. Rescan on 410 after eviction, five idle minutes, restart or event expiry.

### Connect to a historical view

`zerolith branch view trial --at 42 --json`, `--at at:SECONDS`, `zerolith snapshot view save --json` and scoped `GET /view` return a cut and credential-free `target.dbname`. Connect as admin with `psql -d`.

Login pins `history:BRANCH_ID:CUT` or `snapshot:SNAPSHOT_ID:CUT` read-only until disconnect. After retirement or release, Simple Query ends the session. Extended queries reject the old target and allow transaction recovery at Sync. Snapshots survive retirement. Prefix names starting with `branch:`, `history:`, `snapshot:` or `name:` with `name:`.

### Permissions and access

The local administrator socket accepts `POST /v1/databases/{database}/grants`.
For example, to grant read access to branch 1 for a single run, send

```json
{"request_id":"allow-trial","principal":"dev","scope":{"branch_id":1},"rights":["connect","read"],"sql_role":"reader","run_id":"job"}
```

Specify exactly one of `branch_id` and `snapshot_id`. A snapshot permits only
`read`, `export` and `manage`. Both `run_id` and the absolute Unix deadline
`expires_at` are optional. Revoke the returned grant ID with
`DELETE /v1/databases/{database}/grants/{id}` and a new `request_id`.
Replaying the original request returns its stored result, even after revocation.
Use the administrator socket to issue a branch credential. In the example
below, the administrator has already created `trial` and configured the
[operator socket](../README.md#branch-a-local-database). Run the commands
in Bash with `jq`, PostgreSQL 18 and the release binary on `PATH`.

```sh
grant=$(zerolith access grant --branch trial --principal dev --sql-role writer \
  --rights connect,read,write --json | jq -r .id)
private=$(mktemp -d)
issued=$(zerolith access issue --grant "$grant" --ttl 600 --output "$private/password" --json)
(
  umask 077
  export PGPASSFILE="$private/client.pgpass"
  export PGUSER=$(jq -r .username <<<"$issued")
  printf '127.0.0.1:*:*:%s:%s\n' "$PGUSER" "$(cat "$private/password")" > "$PGPASSFILE"
  PGREQUIREAUTH=scram-sha-256 PGSSLMODE=disable psql -X -w -h 127.0.0.1 -p 5432 \
    -d "$(jq -r .target.dbname <<<"$issued")" -c 'SELECT * FROM items'
)
zerolith access revoke --grant "$grant" --json
rm "$private/client.pgpass" "$private/password"
rmdir "$private"
```

For a customer workspace use `--branch A/staging`. The credential also
accepts that exact path while it identifies the original branch. To grant
an independent snapshot use `--snapshot ID --sql-role reader --rights read`.
The local roles are `reader` for queries, `writer` for queries and DML, and
`developer` for those operations plus DDL. Each operation also needs the
corresponding grant right. To use a historical cut, grant `history` and
`read` in addition to `connect`. Use `--run-id` to attribute a run and
`--expires-at` for a grant deadline in Unix seconds.

`POST /v1/databases/{database}/credentials` takes `request_id`, `grant_id`,
`ttl_seconds` and optionally `run_id`. Only the initial response contains
`password`. The CLI creates a new mode-0600 file and prints only the metadata.
A retry or outcome lookup cannot recover a lost password. Revoke that
credential with `zerolith access revoke --credential ID` or
`DELETE /v1/databases/{database}/credentials/{id}` with a fresh request ID,
then issue a replacement. Revoking the grant invalidates every derived
credential. Keep the operator socket and data directory private to the
administrator. Applications need only the SQL target, username and password.

### Manage a branch with restricted access

An issued credential also authenticates management requests. Send
`Authorization: Bearer USERNAME.PASSWORD` to the local socket, or set
`ZEROLITH_TOKEN` for the CLI. From another machine use the
[HTTPS management listener](development.md#accept-remote-clients-over-tls). Using `issued` and `private` from the example
above before the cleanup, run

```sh
ZEROLITH_TOKEN="$(jq -r .username <<<"$issued").$(cat "$private/password")" \
  zerolith branch list --json
```

The credential identifies a principal and run. Each request then checks that
principal's current grants, including grants on other branches and snapshots.
SQL with the same credential still opens only its own target.

| Request | Required grant |
| --- | --- |
| List a branch or snapshot | Any right on it |
| `branch view`, `history` | `read` and `history` for a view, `history` for activity |
| `snapshot view`, snapshot activity | `read` for a view, `manage` for activity |
| `branch diff` | `read` on both branches and their common base, plus `history` on each one compared at an earlier version than its head |
| `branch ttl`, `branch drop`, `snapshot drop` | `manage` |
| `branch export` | `read` and `export`, plus `history` for an earlier version |
| `snapshot create` | `export` on the branch and `manage` on the root of its customer scope, plus `history` for an earlier version |

One grant must contain all the rights required on a target. A hidden target
returns the same 404 as an absent one. A visible target without the right
returns 403. If the caller cannot see a parent, the list reports a null
`parent_id` and the CLI resolves the child by its leaf name, such as `staging`
for `A/staging`. Creating branches or databases, changing protection, and
managing grants or credentials require the administrator.

A missing, revoked or expired credential returns 401 on the next request. So
does a credential whose branch was dropped. Another live credential of the
same principal can look up the outcome while the original grant remains in force.

The socket accepts only the server's Unix account, which has administrator
access when it sends no credential. Do not expose the socket directly to an
untrusted client. A trusted proxy must attach the client's credential.

The broader Phase 1 requirements include the following behavior.

- To hand off the work, an administrator grants the agent connect, read and write permissions on `trial` and the corresponding SQL role. The agent can then obtain time-limited credentials. The password is available only once, at issuance. These credentials cannot connect to `main`.
- The database is the root of administration. Grant access to branches and named snapshots separately within it. Authorization uses the database ID, the resource kind and immutable ID, and the scope to which the resource belongs.
- A connection selects its target at startup. SQL cannot switch an open connection to another branch. Reusing a deleted name leaves existing connections, grants and operation history tied to the original ID. [Checkpoint recovery](branch-kv.md#persistence-and-recovery) checks that a name was occupied when a duplicate was refused and that each retirement has a separate version.
- Separate permissions govern reads, writes, schema changes, branching, history access and administration. SQL roles and row-level policies apply within the limits of branch permissions.
- Credentials and branches can expire independently. After expiry or revocation, the server rejects new statements and commits. A read already in progress can finish the current fetch up to its requested limit.
- The CLI and management API offer the same branch operations. Use `zerolith branch ttl trial --clear` to remove a deadline and `zerolith request show REQUEST_ID` to look up an operation whose response was lost. You can trace committed operations by agent ID or run ID. History excludes passwords, SQL arguments and row contents.

See [management API and CLI inputs, outputs and errors](../.ael/control.k).

### A production branch for each customer

Under the [customer isolation acceptance criteria](../.ael/branch_scope.k), the application maps each customer ID to the database ID and the production branch's immutable ID. Branch IDs are unique only within a database. Running the database requires no customer registry, organizations, contracts, pricing plans or placement automation. The design trusts database administrators. All branches in a database share commit order, hardware and a recovery unit. The design does not prevent inference from timing or guarantee dedicated performance or fault isolation.

Use the approved template at `main` version 12.

```sh
zerolith branch create A --from-template main --at 12
zerolith branch create B --from-template main --at 12
zerolith branch create A/staging --from A
zerolith branch create B/staging --from B
```

To assign a request ID on the first call, supply both immutable IDs.
For example, if A has ID 1, run
`zerolith branch create staging --parent-id 1 --from id:1 --request-id r`.
Use a single name with `--parent-id`. The source may be a different branch
ID in the same scope or a snapshot selected with `--snapshot ID`.

For a named path such as `A/staging`, let the CLI generate the request ID.
Retry with that ID and the original arguments. If the journal is missing,
use `zerolith request show r` with your request ID or supply the original
parent and source IDs. The CLI refuses to resolve names again.

- **Fork ancestry and authorization scope are independent.** A and B are separate protected production branches. Neither inherits the shared template's permissions or prior history. Later schema changes on `main` leave existing customer branches unchanged. Rolling changes out to all customers at once is outside Phase 1. Regular forks and restores stay within the same scope. You cannot initialize a customer from another customer or from masked data.
- **Branch names resolve within a parent, and snapshot names resolve within an isolation scope.** For a user authorized only for A, the existence of B must have no effect on listings, counts, errors, statistics, diffs or retry results. Check this property when reusing pooled connections as well.
- **Protected branches reject deletion and expiry settings while allowing authorized SQL.** The `main` branch is always protected. Administrators can toggle protection on other branches with `branch protect NAME` and `branch unprotect NAME`. Explicitly clear any deadline before enabling protection. Removing protection preserves scope membership and permissions.
- **Live and historical SQL on a protected branch share its turn.** The server checks protection by branch ID before each grant. A named snapshot has independent priority. A protected waiter rejoins the rotation as soon as its lock becomes available, including when a concurrent DROP INDEX switches tables. The server processes cancellation received during a committing Sync before resuming the waiter. A retry that remains blocked leaves the grant available to ready queries, even under continuous Sync traffic. Expired work fails even under sustained protected load, whether queued or waiting on a lock. Cancelling a queued Simple Query returns `57014` and leaves the next Query intact. Cancelling a queued Parse after Flush skips Bind and Execute until Sync. A cancelled, well-formed Simple Query or unnamed Parse still retires the prior unnamed statement.
- **Exports and imports cover a single committed version.** A portable image excludes source permissions, credentials, other branches, history and WAL. It carries the visible SQL catalog and rows. A new database receives an independent ID and protected `main`.

### Create an empty database

Before starting the server, set `ZEROLITH_DATABASES_DIR` to the absolute path of
a dedicated private directory (mode 0700) outside the server data and CLI state
directories. Then run

```sh
zerolith database create app --json
```

or send `request_id` and `name` to `POST /v1/databases`. The receipt gives the
database ID, `main_id` and `data_dir`. The new database has an empty protected
`main` and a local `postgres` administrator. Start it as described for an import
below. Creations and imports share one set of names and request IDs. Look up
either outcome, including a recorded name conflict, with
`zerolith request show ID --operator`.

The CLI saves the request ID and arguments in `ZEROLITH_STATE_DIR` before it
sends a creation or import. If it stops before printing a result, read
`request_id` from the newest `zcj2-*` file there, then look up the outcome or
repeat the command with `--request-id`. The file records an import's digest, not
its rows.

### Move one committed SQL view

Use the local administrator socket and [private CLI state directory](../README.md#branch-a-local-database).
Configure `ZEROLITH_DATABASES_DIR` on the receiving server as for an empty
database. The receiving process owns this catalog. The following example assumes branch A has a retained head at version 42.

```sh
zerolith branch export A --at 42 --output view.zpv --json
# On the receiving operator socket, supply the trusted source receipt's digest.
zerolith branch import copy --input view.zpv --admin postgres \
  --sha256 "$TRUSTED_SHA256" --request-id move-copy --json
```

Obtain the lowercase SHA-256 of the complete file from the authenticated
export receipt through a trusted channel. Computing it from an untrusted
file would only attest to those same bytes. The CLI publishes a complete
0600 file without replacing an existing path. The server returns the
artifact only on first success. A retry or `zerolith request show ID`
recovers the export receipt alone. After a lost file delivery, start a
new export with a fresh request ID.

If the import reply is lost, run `zerolith request show move-copy --operator`
on the receiving socket. This retrieves the recorded success or conflict
without the export file. By default, `request show` checks the current
database first and looks up the operator result only when the database has
no decision for that ID. Use `--operator` to disambiguate a shared ID.

The import receipt gives the database ID and `data_dir`. Start that database
with `zerolith start --data-dir "$DATA_DIR" --port 5433` and its own
`ZEROLITH_ADMIN_FILE`. Use a separate socket path if both servers run at once.
A single rename publishes the complete database with its receipt. An
interrupted import may leave a private `.stage-*` directory outside the
published catalog. Retry the same command and request ID. Reusing an ID
with different arguments or occupying an existing database name conflicts.

The JSON API accepts `request_id`, `branch_id` and `version` at
`POST /v1/databases/{database}/exports`. The initial reply adds a
hex-encoded `artifact` to the receipt. Send `request_id`, `name`,
`admin`, `sha256` and `artifact` to `POST /v1/imports`. Query
`GET /v1/requests/{id}` on the receiving operator for an import outcome.

[Release checks](../formal/local_portable.py) exercise the same-UID operator
and `postgres` administrator. The inline format supports up to 500,000 image
bytes within the 1 MiB JSON request limit. The [engine checks](../pkg/executor/portable_tests.blood)
cover rebuilt indexes, durable OID and heap allocation marks and a single
bounded WAL edit. Other SQL types, further constraints and user-defined
sequences remain open. Only import images from a source you trust.

An export of a masked branch carries the policy revision and label of its
latest masking. The import receipt returns them as `policy_revision` and
`policy_label` with `masked` set to true. The new `main` and all its
descendants stay masked. You cannot review them, use them as a customer
template or clear the mark by exporting again. The
[protection checks](../formal/workspace_protection_process.py) compare both
exports byte for byte across two independent databases and a restart.

Management retries use the database, authenticated principal and request ID to identify the operation. Database creation and imports use the local store, operator and request ID. Database IDs could overlap across tenants in the old format, so the database rejects that format and preserves the original files. Start the new format in an empty storage location.

Local branch checkpoints require a complete `ZBD1` directory log starting at version zero. Recovery rejects missing logs and nonzero origins before changing any files. It checks each decision against the directory at that version. A nested fork or restore can return `Missing` if its source or parent is unavailable or their scopes differ. Restoring a private snapshot at the top level also returns `Missing` while a live branch remains in that scope. A name stays occupied by the same ID until a replacement can be created. A collected fork that supplied a snapshot still needs its own retirement position.

The same leaf name is available under distinct parents, such as `A/staging` and `B/staging`. A duplicate under the same parent conflicts. Customer isolation still requires [end-to-end verification](verification-map.md) of access decisions. Do not rely on it to separate customers until the implementation passes acceptance tests on a real system.

[Admin tests](../formal/local_workspace.py) cover both paths, name reuse and cross-scope refusal. They also exercise two restricted management principals.

## 2. Concurrent changes

[Comparing diffs against full copies](branch-oracle.md) and [forking during a parent transaction](fork-order.md) explain how results depend on the order of fork admission, parent commit, fork commit and acknowledgment to the parent.

For [history reclamation in the local KV store](branch-kv.md#additional-checks-for-history-reclamation), Lean proves that reads at retained versions and diffs between them stay unchanged. The Blood tests vary the order of operations, compare results with full copies and check that deleted values stay deleted even after consecutive failures during checkpoint creation and recovery.

The following acceptance test extends the demo. Pause transfers to S3, fork the branch while transfers remain paused and make different changes on the parent and child.

| Read from | Row 1 | Row 2 | Added column |
| --- | --- | --- | --- |
| Fork point | base | keep | none |
| Parent main | parent | keep | parent_only |
| Child trial | deleted | child | child_only |
| Grandchild leaf forked from trial | deleted | child | child_only |

1. Save a snapshot of the child and create the grandchild. Relative to the common ancestor, the diff must show an update to row 1 on the parent and a deletion of row 1 and an update to row 2 on both the child and grandchild.
2. Delete the child and restore the snapshot to another branch. After deleting the snapshot, verify that the restored branch still matches the child's rows, columns and indexes and that writing to it leaves the parent and grandchild unchanged. Then delete the restored branch.
3. After the ordinary history retention period elapses, compact files, reclaim obsolete data and kill the process.
4. Restart and check the parent and grandchild against the table. If either a full scan or an index scan finds row 1 on the grandchild, the test fails. The same criteria apply when the child is deleted on expiry.

**Historical reads** take a version or timestamp. A timestamp selects the last committed state at or before that time, with version order breaking ties. Requests outside retention or before branch creation fail. Ordinary history reclamation preserves points in time held by active reads and named snapshots.

For an ordinary `SELECT`, the server also resolves column names and types in `WHERE` and `ORDER BY` against the table definition at the read point. `tableoid` is the OID of that table. `WHERE tableoid=NULL` returns no rows. For a single table, all rows tie under `ORDER BY tableoid`. As in PostgreSQL, `ORDER BY xmin` fails with `42883`. Expressions that require actual physical row locations, transaction IDs or command IDs are currently unsupported and return `0A000`.

On a historical connection, the server resolves column names and types against the saved table definition before executing a write or a read that locks rows. For example, `WHERE ctid=1` produces an operator error (`42883`), and `FOR UPDATE OF public.t` produces a syntax error in the target name (`42601`). If resolution succeeds, the server returns a read-only error (`25006`).

Ordinary retention applies to historical reads, forks from the past and the history of committed operations. The default window covers 86,400 seconds of elapsed time, including the point exactly 24 hours ago. For example, if the last update was 30 hours ago, a timestamp 24 hours ago returns the state after that update. Requesting the version from 30 hours ago directly falls outside the window. Authorized users can access saved points by snapshot ID.

Setting retention to zero seconds disables ordinary historical reads. The database still protects the current state, snapshots already acquired by readers, child branches, common ancestors needed for diffs, named snapshots and data needed for recovery. Extending the window cannot restore history that has already been reclaimed.

[Branching, point-in-time selection and diffs](../.ael/branches.k) · [Files and reads](../.ael/storage.k)

## 3. PostgreSQL compatibility

[Compatibility details and examples from a live PostgreSQL server](postgres-compatibility.md) cover read results by isolation level, lock waits, state after errors, query types and values. Ordinary connections follow PostgreSQL even when a table rewrite makes an older snapshot see zero rows. Saved history and other branches retain the original table definition and rows. The default is to match PostgreSQL 18 behavior as seen by applications. If that entails a material tradeoff, seek a decision before changing compatibility.

| Client | Required Phase 1 operations |
| --- | --- |
| psql | Create tables, run parameterized reads and writes, recover from duplicate key errors and display table definitions. |
| DBeaver | Inspect schemas, columns, indexes and foreign keys, and edit rows. |
| sqlx, PostgreSQL JDBC | Use connection pools, prepared statements, NULL and binary values, rollbacks and connection reuse after errors. |
| Drizzle, Prisma, SQLAlchemy with Alembic, Django ORM, Active Record | With standard PostgreSQL connection settings, run migrations, fetch related data, create, read, update and delete records, handle unique constraint violations, roll back and reconnect. |

The [extended query process test](../formal/extended_process.py) uses libpq 18.7
`exec_params` and raw frames to compare single DDL, DML and SELECT statements
with named and unnamed portals, including limited SELECT batches.
An unnamed statement survives Sync.
In an explicit transaction, Describe still works after Execute. A SELECT sees
committed rows and the session's own writes up to Bind. A second Execute on a
drained SELECT returns `SELECT 0`. Repeating DML without RETURNING gives `55000`.

**Column selection.** A single-table SELECT accepts unqualified stored column
names and `*` in any order. Each star expands against the visible schema.
For example, `SELECT label, id, id FROM items ORDER BY id` returns both copies
of `id` with the same source attribute number. Bind can request different
formats for the copies. An empty target list returns one zero-field row per
match. Filtering and sorting can use columns absent from the output. The
1,664-entry limit includes any extra sort key. Adding an unrelated column
leaves an explicit projection valid. A historical connection keeps the
original names, star expansion and rows. A subsequent INSERT RETURNING
starts at its own first row even in the same Simple Query. For an ordered
SELECT, DataRow errors preserve the preceding rows in fetch order.

**Analysis and revalidation.** Parse checks relation and column names, WHERE
operators, assignment targets, string conversions and VALUES widths. After an
INSERT, parsing `SELECT * FROM t ORDER BY bad` before Sync gives `42703` at
position 26. Another connection sees only rows committed through the preceding
Sync. The first connection can retry the INSERT. If a concurrent ADD COLUMN
changes the result of `SELECT *`, Bind fails before BindComplete and Describe
statement fails just after reporting zero parameters. Both report `0A000`.
Reparse to see the new column. Replacing a rolled-back column with one of the
same type and a different name also invalidates the old result.

Parse and Bind check the original branch even for DDL and empty SQL. Expiry
or drop and name reuse prevent both operations on the old branch. Statement
Describe checks the target before returning parameter types, including for
NoData. A lock wait during row revalidation never repeats that parameter list.

**Batched SELECT.** For a named or unnamed three-row SELECT, limits of 2 then 2
produce two rows and PortalSuspended, followed by one row and `SELECT 1`.
Limits of 2 then 1 suspend on the final row too. The next Execute returns
`SELECT 0`. A limit of zero drains the remaining rows. An explicit transaction
allows resumption across Sync.

When a client pipelines an INSERT, a named binary SELECT in two batches and
Sync, then closes its write side, the server processes both batches through
Flush and Sync before EOF. The test checks the final `SELECT 2` tag, one idle
ReadyForQuery and the committed insert after restart.

**INSERT RETURNING.** For a table with columns k and v, `RETURNING v,*,k`
produces v, k, v, k with their original attribute numbers. Describe statement
reports text and Describe portal reports the formats chosen at Bind. The local
subset accepts unqualified user columns and stars, including repeated targets.
The first Execute stages the whole VALUES batch before sending any rows. A late
duplicate therefore fails without a result prefix. A later error before Sync
can also roll back a previously flushed batch. Closing a suspended portal leaves
the writes intact. For three rows, fetching one then draining gives `INSERT 0 2`.
Fetching exactly three then draining gives `INSERT 0 0`. Further fetches return
the same zero count. A local ADD COLUMN between Bind and Execute leaves the
bound descriptor intact but invalidates the insert at Execute with `42804`.

Each statement in a Simple Query starts at its own first row. PostgreSQL
18.7 accepts 1,665 through 32,767 RETURNING fields at Parse and Bind, then
fails with `54011` when Execute forms the first output tuple. A duplicate
or null primary key in that row fails first with `23505` or `23502`.
A later duplicate cannot mask the first tuple error.

At 32,768 fields (including expanded stars)
Describe and Execute report `XX000`. Describe statement first sends the
parameter types. A wrong result format count still fails at Bind with
`08P01`. A Parse alone leaves earlier writes eligible to commit at Sync.
Bind and Describe statement still check the prepared field names and types.
A changed result of the same width fails with `0A000` before BindComplete
or after ParameterDescription, rolling back earlier implicit writes.

[Repeated projections](pgwire-portals.md#repeated-columns-and-row-size)
must fit the portal tuple before any rows are sent. A row that fits the tuple
but exceeds the DataRow buffer in its bound formats fails only when fetched.
On a later DataRow error the client receives the preceding rows in that
fetch, followed by ErrorResponse without a completion tag or suspension.
Both failures roll back implicit writes. Close can discard unread output.

**Named portals.** The [portal checks](../.ael/portals.k) also compare named
`prepare` and `exec_prepared` calls with PostgreSQL 18.7. A statement and a
portal can share a name. Duplicate names within one namespace fail with `42P05`
for Parse and `42P03` for Bind. Closing or reusing a statement name preserves
each existing portal's parameters, formats and snapshot. Commit and rollback
release ordinary portals while retaining prepared statements. The [bounded
model](../formal/NamedBindings.tla) uses a one-row SELECT that returns a
plan-specific literal, the bound parameter and the row version. Bind portal
`a` with parameter 1, commit version 2 in another session, then bind `b` with
parameter 2. Close the source and prepare plan 2 under the same name. The
[check](../formal/check.sh) requires consecutive Execute(0) replies of
`(1, 1, 1)` and `(1, 2, 2)`. Executing either portal again returns no rows.
Each Execute releases only that portal's reader and leaves its name occupied.
The model also probes whether either plan's index is in use by any bound
portal, including a drained portal. The wire tests cover actual DDL and rollback.

The [batch model](../formal/Portals.tla) separately checks that each SELECT
resumes at its own next row after Sync, even if another portal is closed and
rebound under the same name.

After reading both Bind names, the server reports a missing statement
(`26000`) before checking the input format count or a truncated input header.
The executor returns portal formats with admitted Describe and Execute results.
A retired snapshot cannot supply cached formats.

**Savepoints.** The [process checks](../formal/savepoint_process.py) compare
Simple Query and extended execution on PostgreSQL 18.7 and Blood. After an
extended query error, Sync ends the discard period. A fresh ROLLBACK TO
restores the most recent matching boundary, including DDL, locks, rows and
both SET and SET LOCAL values for application_name. The target remains
available until RELEASE or transaction end.

ROLLBACK TO removes portals bound in the discarded scope. Earlier portals
keep their positions. For example, bind an INSERT RETURNING before the
savepoint and fetch one result inside it. Rolling back the insert still
leaves the remaining results available. An Execute rejected with `25P02`
preserves an earlier binding. Retrying the portal that caused a duplicate key
error or exceeded the DataRow limit during a later fetch returns `55000`
after recovery. The same rule applies when a lock wait during Execute is
cancelled with `57014`. Cancelling Parse or Bind leaves an unrelated
parent portal usable after recovery.

An invalid result format fails at the first row with `22023`. After
ROLLBACK TO, Describe still reports the original columns and formats.
The failed portal keeps its name and rejects Execute with `55000`, but its
scan no longer prevents ADD COLUMN. The process checks cover a table scan,
a regclass OID lookup and INSERT RETURNING.

RELEASE promotes open portals and preserves each portal's original view of
private writes. Retrying it after a row lock wait preserves later completed
writes for subsequently bound portals and for commit.

Protocol names match on the first 63 bytes, even when that boundary splits a
UTF-8 character. In an explicit transaction, a named SELECT scan keeps its
table in use from Bind until execution failure, Close or transaction end. The same session gets
`55006` on `ALTER TABLE ... ADD COLUMN` or `CREATE INDEX` while it is open, even after
fetching all rows or closing the source statement. Parse alone permits the
change.

A Simple Query ALTER TABLE replaces the unnamed portal before checking table
use, so a suspended unnamed SELECT alone allows the change.

The same lifetime applies to a SELECT's secondary index. Dropping that
index fails with `55006` even when the lookup finds no rows. Dropping another
index on the same table succeeds. A live bound SELECT uses the first matching
secondary index in catalog key order for a stored column equality or, with no
predicate, a single-column ORDER BY. An ordered traversal reads the entire
posting range, including NULLs last.

UPDATE and DELETE retain the chosen equality index's OID at Bind and open
it at Execute. DROP INDEX succeeds between those steps. If the index was
removed, even if replaced under the same name, Execute fails with `XX000`
before changing rows. COMMIT then rolls back. Writes maintain the indexes
visible at execution. The [wire transcript](../formal/extended_process.py)
checks the PostgreSQL 18.7 plans with EXPLAIN and compares these effects.
[Native tests](../pkg/executor/portal_plan_tests.blood) check the actual
storage ranges read by each path.

A literal NULL equality or a custom plan with a NULL parameter needs no scan.
A generic equality plan keeps its scan even with a NULL argument. After five
custom plans, Blood compares the estimated generic cost with the average
custom cost including planning. For a fresh indexed bigint and text table,
the sixth NULL Bind holds the scan after zero or one NULL in the first five.
It skips the scan after two or five. Closing and parsing the statement again
resets this history. The estimate assumes one relation with default page and
tuple costs. PostgreSQL statistics, competing paths and other query shapes
can produce different plans and therefore different DDL outcomes.

INSERT captures the target row width at Bind. ADD COLUMN can run before
Execute, but the old INSERT then fails with `42804` and the transaction
rolls back. Rebinding the prepared statement after ADD COLUMN uses the new
width and fills omitted trailing columns with NULL.

After a named SELECT suspends and the client sends Flush, a Simple Query UPDATE
before Sync leaves the bound formats and remaining rows intact. Closing the
portal permits ADD COLUMN. Describe of the original statement then reports its
parameter types and fails with `0A000`. After rollback, the same statement can
bind again.

**Parameters.** For INSERT VALUES and column equality, Parse infers parameter
types from columns when OIDs are omitted or zero. Explicit OIDs 20 and 25 mean
bigint and text. Describe statement lists types in parameter order. Bind accepts
text or binary per parameter and distinguishes NULL from an empty string.
A binary bigint uses eight signed bytes in network order. Short input gives
`08P01` and long input gives `22P03`. Conversion failure skips BindComplete
and discards requests through Sync. Rebinding uses fresh values. Replacing the
statement leaves an existing portal's values intact.

Assigning `9223372036854775808` to bigint gives `22003`. Quoted input fails at
Parse with a position. Numeric input passes Parse and fails at Bind without a
position, even for an UPDATE matching no rows. After Sync without Execute,
another connection cannot see the preceding uncommitted INSERT. A bigint
equality comparison matches no rows and assignment to text preserves the digits.

**Result formats.** Bind defaults to text and accepts one code for all columns
or one per column. Text uses 0 and binary uses 1. Binary bigint and oid use
eight and four bytes respectively in network order. Text retains its UTF-8
bytes. Lengths −1 and 0 distinguish NULL and empty text. Portal Describe and
Execute keep the selected formats across explicit Sync and statement replacement
until the next Bind. Statement Describe and Simple Query always use text.

Multiple result codes must match the number of result columns or Bind returns
`08P01`. Describe portal echoes even an unsupported code. Execute reports
`22023` just before sending the first row. Empty results and commands without
result columns avoid that error.

**Visibility and recovery.** Flush exposes responses while writes stay private.
A successful implicit Sync publishes them. After an extended error, the
server and direct Session calls discard queued requests through Sync.
This includes target rejection on resume. Even a queued Simple Query
or ROLLBACK returns no results or parameter metadata.
In a failed explicit transaction Sync reports `E` and the session
rejects further writes. A previously bound COMMIT or ROLLBACK cannot end the
failed block. After a Parse error its Execute gives `25P02`. After numeric
overflow during Bind, Execute gives EmptyQueryResponse. A SELECT result format
count mismatch leaves both Describe portal and Execute reporting `25P02`.

A complete Sync with trailing data ends discard and reports `08P01` followed
immediately by ReadyForQuery. It rolls back an implicit unit (`I`) or fails
the explicit block (`E`). The next request needs no extra Sync.

With a pending ROLLBACK, an input format count or parameter count mismatch at
Bind leaves Execute reporting `25P02`. A value read or conversion failure
already replaced the portal, so Execute returns EmptyQueryResponse. In the
failed block a parameterized ROLLBACK cannot bind. A fresh parameterless
ROLLBACK bound after failure remains executable across Sync and another Parse
error, and restores idle status `I`.

**Historical sessions.** The original rows and columns survive rebind after a
concurrent UPDATE and ADD COLUMN. DML and DDL return `25006` at Execute and a
locking SELECT returns it at Bind. In a failed block, Describe portal then
returns NoData and Execute reports `25P02`. Numeric overflow at Bind also
leaves NoData, but Execute returns EmptyQueryResponse because planning
failed before portal startup. Reusing a branch or snapshot name cannot
restore access through the retired ID. Even a drained portal rejects Execute.
Bind of a surviving SELECT checks the original identity before reporting
`25P02`. A fresh ROLLBACK can still run after failure.
A failed named Bind for SELECT FOR UPDATE leaves NoData on its own portal.
The unnamed SELECT retains its row descriptor, so Describe in the failed
transaction reports `25P02`.

The local server has a Zerolith-specific rule for retired targets. PostgreSQL
has no equivalent branch or named snapshot connection. If an extended Parse,
Bind, Describe or Execute rejects the target, the server sends `ERROR 3D000`
and discards requests through Sync. Sync reports `I` or `E`. In `E`, send a fresh
Parse, Bind and Execute for ROLLBACK. This clears the transaction without
granting access to a replacement target. Simple Query target rejection still
ends the connection with `FATAL 57P01`.

After Close on an idle connection or an extended COMMIT or ROLLBACK,
a Simple Query before Sync returns its own idle ReadyForQuery. This includes
COMMIT completing as ROLLBACK in a failed block. A new Simple Query INSERT
is visible to another session before Sync, which returns idle again.

Parse, Bind and Describe may acquire locks without executing a command.
From idle, a Simple Query before Execute still has its own idle response,
including errors such as a missing table (`42P01`). Even an empty Query ends
the implicit portal. An explicit block retains it on an empty Query.
A named statement survives the switch after Parse or Bind. An INSERT via
Simple Query publishes before Sync. Execute of the expired portal fails with
`34000`, then a fresh Bind can read the inserted row in binary.

A malformed Query body reports invalid UTF-8 (`22021`) or trailing data
(`08P01`) and its own ReadyForQuery, even after an implicit Execute. This
aborts implicit work but leaves the prepared statement available for Describe
before Sync.

Once an implicit command executes, even a SELECT, Blood rejects a switch
to a well-formed Query with `0A000` in both the server and the Session API.
Rebinding before the switch cannot bypass this check. The rejection rolls
back the unit and returns idle immediately. Another Query can run before
Sync, which reports idle again. PostgreSQL 18.7 reports T then I for an INSERT
via Simple Query
and fails the next Parse with `XX000`. If the client instead tries Bind first
after Sync, both servers report `26000`. The well-formed Query removed the
unnamed statement at entry. A named statement on the same connection
remains usable after either a malformed Sync or this switch. Neither server
publishes the writes.

[The historical executor test](../pkg/executor/history_fetch_tests.blood) drops
a branch, reaches its TTL or releases a snapshot with unread rows, at
exact-limit suspension, and after completion. Each next Execute fails before
returning a row or completion tag. The internal executor API restores the
committed `application_name`, reports `E` at Sync and accepts a newly bound
ROLLBACK. The SQL server closes the connection with `FATAL 57P01` on target
invalidation.

When extended queries follow Simple Query `SET application_name`, warnings
immediately precede the corresponding command completion. After ROLLBACK or
an explicit transaction error at Parse, Bind or Execute, the server reports
the restored value once, immediately before ReadyForQuery at Sync. Flush sends
no notification. Committing the setting or completing COMMIT as ROLLBACK after
failure sends no duplicate. Extended SET remains a separate target.

The [pgJDBC 42.7.8 connection test](../.ael/startup.k) connects to the local `main` with the JVM set to UTC. It checks `DateStyle=ISO`, `TimeZone=UTC` and the effect of the driver's standalone `SET application_name`. Connection pool operations that use the extended query protocol have separate acceptance criteria.

In the Simple Query protocol, `COMMIT` and `ROLLBACK` outside an explicit transaction each produce warning `25P01`. A repeated `BEGIN` inside a transaction produces warning `25001`. Each warning appears once, immediately before its command completion. Moving from an implicit transaction into the first `BEGIN` produces no warning. In a failed transaction, the server rejects `BEGIN` with `25P02` and completes `COMMIT` as `ROLLBACK` without a warning.

We compare Simple Query behavior for `SET application_name` with PostgreSQL 18.7 across two separate connections. Even if a Query contains multiple SET statements, the server reports only the final effective value, once, after all command completions or errors and immediately before ReadyForQuery. It sends no notification if the value returns to the one last reported. `DEFAULT` restores the startup value for that connection.

Inside an explicit transaction, the server reports changes at the end of the Query. COMMIT preserves the value, and ROLLBACK restores the pre-transaction value. A statement error or a cancellation during a wait restores the pre-transaction value in the error response, so the subsequent ROLLBACK sends no further notification. A successful COMMIT partway through a Query preserves the committed value even if a later statement fails. During a lock wait the server sends no setting notification. It decides what to report when the Query resumes and finishes.

- **SQL** coverage includes multiple JOIN types, aggregates, window functions, recursive CTEs, subqueries, UPSERT, RETURNING, schema changes, composite indexes, primary keys, foreign keys, uniqueness, CHECK and NOT NULL.
- **Types** include integers, floating-point numbers, NUMERIC, strings, Booleans, binary data, UUID, dates and times, JSONB and arrays. Compare value types, NULL handling and both text and binary representations.
- **Transactions** default to READ COMMITTED, where each ordinary read uses a statement snapshot. Coverage also includes READ UNCOMMITTED, REPEATABLE READ, SERIALIZABLE, row locks, SAVEPOINT and DDL rollback. [Table creation and reads that conflict with index removal](transaction-schedules.md#drop-index-and-name-reuse) must reflect name changes committed during the wait. The server tells the caller when a conflict requires a retry. Ordinary sequence allocations survive rollback. Newly created or restarted sequences are exceptions.
- **Compatibility checks** compare results, types, row counts, error codes, transaction state and final data against PostgreSQL 18 from the same initial state and operations. The server explicitly rejects unsupported features and isolation levels.

[SQL emitted by five ORMs and differences in constraints](orm-reference.md) · [SQL and client-specific criteria](../.ael/postgres.k) · [Transactions and conflicts](../.ael/transactions.k)

## 4. Failure tolerance

[File layout and reclamation](storage-records.md), [three-node WAL replication and leader changes](quorum.md) and [local WAL recovery by interruption point](recovery-order.md) distinguish failures before and after sync, before and after publication, lost acknowledgments and a second crash during recovery.

| Configuration | When the server acknowledges a write | Recovery guarantee |
| --- | --- | --- |
| One local node | The server syncs WAL to disk and publishes the committed changes. | If the disk survives, acknowledged changes survive a process crash. There is no recovery guarantee after disk loss. |
| One node with S3-compatible storage | The same conditions as one local node. S3 transfers run asynchronously. | After disk loss, recovery extends only to the point verified as restorable from S3 alone. |
| Three nodes with S3-compatible storage | At least two of the three nodes persist the WAL, and the cluster reaches consensus and publishes the changes. | Acknowledged changes survive one node failure. Losing a majority stops writes and reads of the latest state. |

- Each database has one leader that orders writes across all branches. A former leader cannot resume writes on its own when it rejoins.
- The first selector fixes the member ID. [Creation and WAL sync crash tests](../pkg/replication/identity_tests.blood) require a partial bootstrap to fail closed. Only the original member may reopen a published replica. Rejected opens preserve the WAL and recovery position, even with the same database ID.
- [Leader changes](quorum.md#handoff-on-disk) preserve the agreed prefix across promises and restarts, including entries synchronized on two members before publication. An empty voter cannot claim a later acceptance on its own. A rejoining member can replace its tentative suffix with the elected history.
- The database first records committed changes in a write-ahead log (WAL) for recovery. Branches share sorted, read-only files and store only the child's changes separately. You can fork even when S3 transfers lag, as long as the required log is available.
- A write may have succeeded even if you lost the response. Look up or retry a management operation with the same ID. The server also records final duplicate-name errors. Blindly retrying ordinary SQL may apply a change twice. For explicit transactions, you can look up the commit outcome using a tracking ID obtained before writing. If the evidence is lost, the outcome is unknown.
- A gateway timeout can hide a committed branch or snapshot change. When the outcome is uncertain, the CLI reports the saved `request_id`, the selected source or target as `target_id`, and the destination `parent_id` if present. Use `zerolith request show REQUEST_ID` to check the result. If you lose the local journal, replay only with the original IDs and arguments. A reused name can select a different resource.
- During local checkpoint cleanup, verify the prior receipt and its exact carry even if the old WAL has already been removed. A private archive copy can span several checkpoints. Validate its remaining files against the cut pinned by this writer before deleting them.
- After disk loss, [external restore](archive-gc.md) stops at the reported position, even if complete WAL exists beyond it. If required data is missing, the restore fails without falling back to an earlier position.
- The [S3 test](../formal/s3_restore.py) publishes from a quiescent database to an anonymous loopback server. A stale writer loses the race. An exact retry succeeds after reply loss. Across checkpoints, a writer can retry with the latest token if it [proves ancestry](archive-gc.md). Restore uses the S3 selector after source loss.
- [Publication guards](../formal/publication_guard.py) remove or damage the replacement WAL after preparation. Local and S3 restore must still return 11, then reach 13 after repair and retry. A different source history of the same length during the last S3 listing before receipt sync must leave the original receipt and selector intact.
- A live completion requires the original writer and pin. Even an exact retry must verify every selected object. Local publication and restore refuse nested legacy keys. Local publication checks the selector or its absence after replay and again at the switch. A replacement directory or selector must survive refusal unchanged.
- [S3 namespace checks](archive-gc.md#conditional-publication-on-s3) require prefix-scoped listing for publication and selector-based restore. Refuse obsolete keys even beside a valid selector or on a later page. Only an initial, untruncated page may be empty. Preserve unselected V2 uploads for retry and ignore other databases.
- Publication rejects a zero database ID and validates the uploaded journal with the disaster restore decoder. Each journal frame must contain exactly one put at the empty key. The quiescent publisher checks the source manifest, head and WAL prefix again before recording its receipt. A live worker must finish against the same endpoint, bucket and selector key it prepared.
- A legacy WAL suffix blocks a live archive pin. If the suffix appears during a live or quiescent upload, the publisher must refuse the local receipt and leave the external selector unchanged.
- Quiescent publication to local storage or S3 holds the source lock and reuses one private replay directory under `.archive-v2/replay-<database hex>`. After repeated kills during verification of 12, position 11 stays restorable. A damaged WAL header, a bad final checksum or a missing manifest leaves the interrupted replay intact. A successful retry removes the replay and publishes 12. Both locations retain unrelated `.verify-*` files.
- The running engine pins 12 while the test delays an S3 PUT reply. The same engine syncs commit 13, checkpoints at 14 and collects the old log. Restore returns 11 during the stall, 12 after a successful reply and 11 after reply loss. In both cases the reopened engine can publish 14. A third run forks at 15 before the PUT returns, publishes the new history and recovers the child after source loss.
- Repeated downloads of a WAL through 13 stop at the selected position 12. A missing run, a WAL one byte short or an offline server prevents installation even with matching local files. Authenticated transport outside loopback remains unverified.
- Both [single_s3](../formal/single_server.py) and [ha_s3](../formal/ha_server.py) advance the external recovery point after a WAL upload lasting over five seconds. The single writer also cancels an active upload on shutdown and reopens with both committed rows before a buffered PUT completes. The HA leader does the same with a reply delayed by seven seconds. It refuses an occupied prefix or an unreachable bucket before creating any member file. It syncs its member files before claiming the prefix and removes them on a full disk or when another cluster claims the prefix first. Recovery requires the [claim of the same cluster](quorum.md#running-ha_s3).
- The [single_s3 SQL test](../formal/single_server.py) rejects a missing bucket, an offline endpoint, an occupied database prefix and failed writes or readback before local initialization. Retry uses a new ID and leaves other prefixes intact.
- The same test holds a real WAL PUT reply twice. With two to four free SQL descriptors it also pauses selector retry and replay, cancels blocked updates, checks durable commits and verifies publication after an upload failure with no free SQL descriptors. The first writer commits another row before a crash. It reopens from disk with S3 offline. After retry, the selector catches up to a second concurrent commit. With the disk lost, [explicit restore](archive-gc.md#running-the-single_s3-sql-server) excludes rolled-back and unarchived rows, retains the database ID and accepts a new durable write.
- The [space admission test](../formal/single_server.py) interrupts S3, reduces available blocks or inodes and checks that the writer refuses unsafe commits and independent OID allocations with `53100`. It checks reads, rollback, offline restart and catch-up after space returns. The [checkpoint test](../pkg/host/space_tests.blood) also checks the [recovery reserve](archive-gc.md#when-the-writer-runs-low-on-space) during compaction with an older pin. The same suite checks that a branch expiring at 3 stays inaccessible at 2 after restart even with zero reported blocks at expiry. A second case interrupts a deadline update after WAL sync and verifies recovery without a new database version.
- The [durability status test](../formal/restore_status.py) checks [`zerolith status`](archive-gc.md#check-the-durability-of-a-surviving-writer) against live local and single_s3 writers, interrupted uploads, independent checkpoint replay and damaged archives. It rejects new PUTs while the old selection is readable, checks the degradation warning through retry and writer exit, and verifies that status leaves both writer locks intact. It kills status at the selector recheck and requires zero replay writes. The SQL pressure test distinguishes block, inode and sampling failures after `53100` and during read-only pin retries. Admitting a smaller pin preserves the foreground refusal. The status test also changes the selector during the last dependency GET and checks that restore leaves the target empty for retry. This covers single-writer durability. Retention and replica health require separate checks.
- The [manifest history](archive-gc.md) distinguishes divergent writes after old WAL collection even when the remaining rows and timestamps match. The latest token cannot authorize a divergent copy to reconfirm or advance the selected position.
- The [local selector test](../pkg/host/selector_tests.blood) requires an exclusive destination lock and a parent directory sync before reporting a restore point. Failure of either operation prevents a result even after an interrupted rename. A quiescent publisher also syncs the source directory before retiring a predecessor receipt. If that sync fails, both receipts and the restore point must survive.
- `zerolith status` shows the committed position and the external recovery point separately. If transfer failures leave too little free space, the server limits new writes and preserves the history needed for recovery.
- Automatic suspension is optional and disabled by default. Even when enabled, it leaves transactions uninterrupted and keeps accepting connections and replicating the log. After a restart, leader change or resume from suspension, the server admits requests only after recovery and authorization checks finish.

[Commits and leader changes](../.ael/commit.k) · [Startup, suspension, S3 and recovery](../.ael/host.k)

## 5. Phase 1 acceptance

The [PostgreSQL comparison procedure](compatibility-checks.md) distinguishes calibration of the comparator from measurements on the product.

See the [prerequisites for implementation](preflight.md) for each operation's acceptance procedure and the items awaiting implementation. The [verification map and boundary cases](verification-map.md) describe the expected results fixed in advance, when to use live systems or formal models and which product checks remain.

| Evidence | What it establishes |
| --- | --- |
| AEL | How requirements, operations, failure outcomes and verification targets relate, and where verification is missing. |
| Lean and TLA+ | Laws for overwrites, deletion and three-valued logic, plus concurrency, history reclamation and portal lifetimes in finite models. |
| Comparison with a live PostgreSQL server | Whether the specified SQL and client operations have the same semantics. |
| Blood checks and real-process tests | Whether the implementation meets the specification, including reproducible failures, partition and recovery of a three-node cluster and restore from S3. |

For the local KV store, we generate operations with TLA+, run them in Blood and recheck the recorded order with TLC. We compare every recovered version against an independent full copy. We inject repeated faults with SimDisk and verify the binary search for versions in Lean. Shutdown and promotion tests on three PostgreSQL nodes validate the history checker. M7 separately requires the [quorum acceptance procedure](../.ael/quorum.k) on three Blood nodes, including network partitions and nodes rejoining.

The [Blood handoff test](quorum.md#replaying-the-handoff-in-three-blood-processes) checks four WAL histories over local IPC. It covers isolation, restart after voting, rejoin, refusal of delayed decisions and fresh read fencing until uncertain publication is confirmed. Cross-host partitions remain open.

[Direct SQL replication](quorum.md#sql-through-a-direct-majority) exercises the Blood engine with two independently persisted voting members at a time in one process. It checks DDL, rollback, fork isolation, recovery of an agreed child transaction, rejection of invalid journal events before replication during election and refusal of fresh reads and commits after losing a peer. [SQL over local IPC](quorum.md#sql-across-three-local-wal-processes) runs the same executor with a separate voter. It checks command completion against durable publication, unknown outcomes, fresh admission after isolation, and the two branch histories after promotion and restart. [TCP WAL voters](quorum.md#wal-voters-over-tcp) run as `zerolith member` on trusted private addresses with separate durable directories. The SQL executor can promote a new pair, recover after process loss and fence a superseded leader without a shared filesystem. The TCP schedules check recovered publication before election traffic and distinguish a delayed request from completion of an already authorized exchange after leader death. The [replicated SQL server](quorum.md#replicated-sql-server) accepts `psql` on an elected leader. The process test checks refusal on the isolated and superseded leader and reads back committed rows after promotion and two restarts. The [ha_s3 process checks](../formal/ha_server.py) pause an upload, race stale and current operator connections during promotion and restart, require the first SELECT to see the recovered rows, reject the old writer’s delayed selector change and catch up a lagging member. [Explicit disaster restore](quorum.md#running-ha_s3) starts an isolated single writer at the verified external position. Replicated checkpoints remain unsupported.

The [default executable](../main.blood) checks the value of one key as seen from a forked child. A separate [KV test executable](../kvcheck.blood) exercises real persistence and recovery. The [local KV tests](local-kv.md) verify that the storage destination stays fixed even if the parent directory is swapped, the store rejects WAL shared through hard links and committed history survives another crash immediately after recovery. You can build and test the default package without Cargo. Independent Rust comparisons run in a dedicated environment. See [verification methods and coverage](verification-tools.md) for the guarantees each test provides. A test cannot count as passing until the relevant implementation exists and the test has run.

## Standalone storage identity

Start with a private, empty store. A local server records one 128-bit database
ID in `identity.v2` (ZID2) and opens `db.v2`. Checkpoint manifests (ZJM3),
durable heads (ZHD2) and WAL frames (ZWL2) bind replay to this database.
A checkpoint also records a digest of its predecessor, committed WAL prefix
and ordered blocks so converging data cannot erase a difference in history.
Before staging a checkpoint, the writer verifies the selected manifest, runs,
head and complete WAL. It rechecks both generations and the selected manifest
before publication and cleanup. A mismatch stops the switch and leaves the
previous WAL available for repair. Recovery rechecks the selected generation
before removing old files. Every complete archive receipt in the active
log must match its checksum, the selected manifest and the digest of a WAL
prefix ending at a frame boundary or zero. Recovery accepts interrupted
writes and zero-filled staging without promoting a temporary receipt.
Recovery and checkpoint staging retire validated temporary receipts while
the source WAL still exists. A temporary receipt in a retired log therefore
stops recovery. Numbered verification directories may contain unrelated
files, but a nested journal stops recovery before repair or collection.
A local checkpoint with a publication receipt
or a held archive pin stores one fixed-size `cutover.v1` in the next log.
It binds the two manifest digests, the previous WAL length and digest,
the prior receipt and the held copy to that switch. It is never a restore
dependency or a replacement for the selected manifest.

An unpublished log needs independent evidence for each complete receipt,
including a temporary one. The installed cutover and any fully staged next
selector must agree. Earlier directories with just a complete staged selector
can still prove the binding. Without either witness, even matching tokens
cannot distinguish another checkpoint and recovery leaves the files intact.
Cleanup syncs receipt removal before removing either witness. Publication
also checks the active log's temporary receipts before retiring the preceding
generation's receipt, even when its WAL has already been removed.

Each journal frame must contain one put at the empty key. A member also
checks the checkpoint, accepted ballot and publication markers against
the complete WAL before replay, repair or collection. A failed decision
read after publication leaves the outcome unknown and fresh reads blocked
until the leader confirms publication.
The CLI journal scopes its ZCJ2 key by database, principal and request ID.
Each record starts with ZCR2 and four reserved zero bytes, followed by the
key and numeric target ID. This keeps all target IDs distinct from the type
tags used by WAL and checkpoint files.

Stores and journals from the tenant-based pre-release must remain separate.
Opening an old or mixed store fails. There is no in-place upgrade. Keep the
original files and names intact. A fresh installation needs a new empty
directory. The same rule applies to the destination of a cold restore.

**Later work** includes automatic merges, schema conflict resolution, graphs, combined vector and full-text search, typed SDKs, a managed service and horizontal sharding of a single database. Phase 1 also makes no compatibility guarantees for PostgreSQL physical files, the WAL binary format or C extensions.

[Phase 1 acceptance criteria and test procedures](../.ael/phase1.k) · [Verification environment](development.md)
