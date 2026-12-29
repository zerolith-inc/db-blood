# WAL replication across three nodes and leader changes

**History agreed on by a majority survives even if the leader stops before publishing it or sending a response.** In `ha_s3`, all branches of a database share a single history order. If only one node remains, the system stops acknowledging writes and serving reads of the latest state. Neither a completed S3 upload nor multiple responses from the same node count toward a majority.

The [`replicated_quorum_cases` acceptance criteria](../.ael/quorum.k) cover the ordering of persistence, consensus, publication, success responses, and failover in [commit and recovery](../.ael/commit.k). Each read here obtains a fresh snapshot of the latest state. Reads from existing snapshots and reads as of a specified point in the past are outside the scope of these checks.

## Observable histories

Starting with an empty table, the old leader, node 1, proposes two separate transactions, A and then B. After the leader change, the new leader, node 2, adds C. Each operation inserts a distinct row. The test compares row identifiers in commit order. A, B, and C are operations in the database-wide history. When branch creation takes the place of an insert, the test checks that creating the branch and retaining the parent's history form a single operation.

| State at the leader change | History carried forward and permitted responses |
| --- | --- |
| Only one node has synced A | No success response is allowed. Consensus during recovery may retain or discard A. |
| Two nodes have accepted and synced A in the same generation, but A is unpublished | The new leader retains A. If the old leader did not publish A before the change, a read at that point may still return an empty result. |
| A was published, but the success response was lost | A read of the latest state after the change includes A. Retrying SQL on a timeout alone can duplicate the operation. |
| A committed. Only one node has B. The other two retain A and commit C. | The history is A, C. The old node's A, B has the same length, but the system discards B and brings that node up to date with C. |
| A and B both committed by majority agreement | Recovery restores A and then B. Adding C produces A, B, C. |
| All nodes are isolated from one another around the leader change | No new success responses or reads of the latest state are allowed. Responses sent before the partition may still arrive. |

## How the finite model makes decisions

[Quorum.tla](../formal/Quorum.tla) models three fixed nodes, two generations, and one leader change. Each node's `wal` is a sequence of fully synced operations. The model starts with A and B already sent in the old generation. Each node syncs them in order. All three nodes may be connected, any single pair may be connected, or all nodes may be isolated. Connectivity may change any number of times. Delayed requests from the old generation may still arrive after a partition or a leader change.

1. Candidate 2 persists a promise to reject further requests from the old generation. One other node persists the same promise. The two nodes select a sequence to carry forward from their accepted logs. The old generation has only one proposer, so one log must be a prefix of the other and the longer log is safe to choose. **This length rule does not generalize to logs that diverge across multiple generations.**
2. Each node persists the selected sequence again along with the new generation record. This replaces any divergent tail on the node that did not participate in the election. The new leader completes this step on itself and one other node, then publishes the recovered sequence before serving reads of the latest state or processing C. Even an empty sequence requires confirmation in the new generation.
3. Publication requires the leader and one other node to have synced the same prefix. For each read of the latest state and each success response, the leader reconfirms that a majority will respond in that generation and uses the published sequence. The model combines confirmation and authorization to respond into one operation. It does not model delivery.

In the [check configuration](../formal/Quorum.cfg), `PrefixSafety` and `Preserve` examine all three pairs of disks for a common prefix independently of the vote. They detect the loss of a prefix present on two nodes, including an unpublished prefix, and any failure to carry it forward during a leader change. This comparison works only for the finite histories above. On a real system, counting logs across different generations is insufficient to establish consensus.

When two nodes each hold A, choosing A, A would still preserve the initial A. To catch this duplication, `ElectionSource` checks that the history selected at election time matches one voter's log immediately before the election and that the selection never changes. `LegalHistories` limits each node's log and the published history to six sequences. These are the empty sequence, A, (A, B), C, (A, C), and (A, B, C).

`Fencing` checks for revoked persistent promises, appends from the old generation, and unauthorized publication. `Responses` checks each response against the connectivity, generation, and published history at the instant the response was authorized. `Progress` assumes that candidate 2 has started its campaign, stays connected to the same peer, and that enabled leader change, sync, and publication steps are never postponed indefinitely. Under these conditions, it checks that C is eventually published, the peer syncs through C, and the pair gains authority to respond. The peer must catch up even if a different pair already published C. The model guarantees neither the start of an election nor a bound on recovery time.

## Reproducing a counterexample

From the repository root, run the standard check, then introduce a fault in a temporary copy that selects the shorter history. The second TLC run stops with a `Preserve` violation.

```sh
nix develop -c bash <<'SH'
set -eu
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp formal/Quorum.tla formal/Quorum.cfg "$work"
cd "$work"
tlc -workers 1 Quorum.tla
sed -i 's/Len(wal\[2\]) >= Len(wal\[i\])/Len(wal[2]) <= Len(wal[i])/' Quorum.tla
tlc -workers 1 Quorum.tla
SH
```

In the shortest counterexample, node 2 declares its candidacy, then nodes 1 and 3 sync A in turn. When node 2 receives node 1's vote, it discards node 1's A and selects its own empty sequence, losing the unpublished A. The following faults can also be detected individually in temporary copies.

| Fault | Example that exposes it |
| --- | --- |
| Append the peer's log to the candidate's log at election time | Nodes 1 and 2 each sync A once, and candidate 2 selects A, A. The [`ElectionSource` regression test](../formal/negative/rules.py) rejects this before publication. |
| `OldSync` ignores the generation promise | Node 2 accepts A from the old generation immediately after declaring its candidacy. |
| `Serve` skips the majority recheck | Node 1 returns an empty history as the latest state after all nodes become isolated. |
| Acknowledge success through the local WAL tail instead of the published position | Node 1 syncs A and B, while node 2 syncs only A. Immediately after publishing A, node 1 also acknowledges B. |
| Prevent old leader 1 from rejoining after C is published | After nodes 2 and 3 publish C, only the link between nodes 1 and 2 stabilizes. Node 1 never catches up, so the majority never recovers. |
| Disable `NewSync` | Execution can continue indefinitely without publishing C even though the new leader and its peer can communicate. |

The model above treats a stopped member as unreachable. The following tests combine [local WAL recovery](recovery-order.md) with one leadership change. They cover process restarts, durable writes and duplicate or delayed votes and replies.

## Votes and replies across restart

[Handoff](../formal/Handoff.tla) models message ordering during one election. Members 1 and 3 have synchronized A. Leader 1 has published A and sent success. Member 2 has an empty WAL. Object uploads are paused. The relay holds the success reply for A while another connection submits B.

1. After 1 syncs B, replay its vote and an old vote for A from 3. Neither can authorize success for B. In the schedules where 3 also syncs B, hold its vote. Isolate 1 before publication.
2. Restart 3 immediately after 2 and 3 promise the new epoch. Member 3 must refuse an append of B in the old epoch. Delivering its held vote to isolated leader 1 must allow neither a new success nor a fresh read. Drop the old success reply for A or deliver it to the original connection.
3. Recover on 2 and 3, read from 2, then sync and publish C. Switch communication to 1 and 2 and check the rejoining WAL on 1.

| Members that synced B | First fresh read on 2 before C | History on 1 after rejoin |
| --- | --- | --- |
| 1 | A | AC |
| 1 and 3 | AB | ABC |

In the first case neither voter in the new election has B. Other elections can adopt a minority entry if a voter carries it.

```sh
nix develop -c bash <<'SH'
set -euo pipefail
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp formal/Handoff.{tla,cfg} "$work"
(cd "$work" && tlc -workers 1 Handoff) | tee "$work/Handoff.log"
python3 -I formal/negative/handoff.py "$work/Handoff.log"
SH
```

The [checker](../formal/negative/handoff.py) compares all 16 observations in each of the four schedules in order and saves the reference histories in `target/evidence/quorum-handoff.json`. The [mutation tests](../formal/negative/rules.py) inject nine faults separately, including retaining AB when the new leader has the equally long AC.

### Replaying the handoff in three Blood processes

```sh
nix develop -c tools/verify quorum
```

The [relay](../formal/quorum_process.py) launches three [WAL members](../quorumcheck.blood) on one host. Each process opens its own WAL directory. The relay forwards votes over pipes. During isolation it reports a disconnection or replays an earlier reply to a new probe. It drops the success reply already sent by 1 or delivers it over a local socket pair. When 3 promises the new epoch, the relay sends `SIGKILL`, checks the exit status and restarts 3 in the same directory.

The two choices for B (`one` or `two` copies) and A (`drop` or `deliver`) give four keys in `target/evidence/quorum-process.json`. The same `handoff.check` compares 16 ordered observations for each key. Only an explicit `unavailable` counts as a refusal. A timeout or unexpected exit fails the test. Leader 1 must leave B unpublished while isolated. After publishing C, leader 2 must refuse fresh reads alone and resume once 1 catches up.

### Probes and completed decisions

[PeerDecision](../formal/PeerDecision.tla) starts with A published and B synchronized on 1 and 3. For both publication and fresh reads, the model varies when 1 loses contact relative to the probe, the decision on 3 and delivery. It checks the delivered result against the reply saved at failover. Member 3 may join the new majority or lose contact with 1 in the original epoch. Another schedule loses the reply after 3 publishes B. Leader 1 republishes with 2, with or without a restart. The model covers one additional entry B. The process test repeats the loss with C after failover.

The [mutations](../formal/negative/rules.py) check six faults. `NoLateDecision` catches missing epoch and connectivity checks. `PublishedBeforeReply` catches a reply containing unpublished B. `NoRollback` catches losing the pending record at restart and reading A while publication is uncertain. `Recovered` catches returning A after republication.

Four process tests use separate WALs. In each case 2 and 3 publish ABC before the relay delivers the held packet to 1.

| Held packet from 3 | Publication of B on 1 | Fresh read on 1 |
| --- | --- | --- |
| Vote for the current probe | Refuse and keep A published | Refuse |
| Completed decision | Deliver AB | Deliver A |

The tests inspect the publication position on 3 before and after the decision and after restart. Member 3 refuses delayed old-epoch requests. Members 2 and 3 still return ABC and cannot reuse a completed read reply for the next request.

### Delayed requests and lost replies

Eight more schedules use separate WALs. On failure, `target/evidence/quorum-process-failure.json` records the failing schedule, available histories, process starts and restarts, pipe requests and replies. Each exchange has one ten-second deadline from the first write through the reply newline. A partial reply stays in the failure trace alongside the entire attempted request. The [negative controls](../formal/negative/quorum_failure.py) exercise duplicate votes, split replies, premature EOF, silence and stalled or resumed writes.

| Schedule | Required result |
| --- | --- |
| Stop 1 after it requests publication or a fresh read. Restart 1, publish ABC with 2 and deliver the old request to 3. | Member 3 refuses even in epoch 1 and keeps A published. Members 2 and 1 can read ABC. |
| Cut communication before the decision for either operation while 1 remains alive. | Member 3 refuses even while 1 waits. A new request can publish AB after reconnection. |
| Publish AB on 1 and 3 or AC on 2 and 3. Drop the reply from 3 or kill the leader before receipt. | Stop 3 and sync the remaining pair. Refuse fresh reads of A across restarts and failed retries. After republishing the same tail, return AB or AC and check it again after restart. |

Separate cases restart the target while the leader waits. Advancing only the promised epoch must prevent the decision. The relay also injects stale, mismatched and malformed replies. A bad probe or fresh read returns `unavailable`. A missing or invalid publication decision after dispatch returns `unknown`. An explicit refusal returns `unavailable` if the leader can still cancel that exact request. The leader moves the request out of reach and checks the moved file against its locked descriptor. If 3 already published AB and the relay delivers only the refusal of a duplicate, the result on 1 is `unknown` even if another file now occupies the same path. The test verifies that the read fence survives restart until AB is republished.

## Handoff on disk

The [replication package](../pkg/replication/quorum.blood) uses the same selection, synchronization and publication rules for direct access to a peer in one process and for votes from another process. Assign each member ID from 1 through 3 exactly one fixed directory for its database. Directory locks do not enforce uniqueness across separate copies of the same member. [commit.Journal](../pkg/commit/generation.blood) holds an exclusive lock and checks database and member identity before recovery. Each member processes one request at a time. A remote peer can change epochs while a message is in transit.

1. `promise` persists the epoch and candidate together. It refuses older epochs and a different candidate in the same epoch. A promise leaves the accepted epoch unchanged.
2. The candidate checks promises from itself and one other member. `recover` selects the log with the [newer accepted epoch](../formal/ReplicatedPrefix.lean). For equal epochs, one log must be a prefix of the other and the longer one wins. The candidate saves its selection first and keeps it on retry in that epoch. A returning member promises the new epoch before calling `follow`.
3. `propose` adds an unpublished entry on one member. In the same accepted epoch, `follow` appends missing entries. In an older epoch it replaces even an equal-length divergent history. Before recording the publication position, `publish` requires matching epochs and complete histories on two members. For both `fresh` and `publish`, the leader must contain the voter's entire accepted log as a prefix. For `fresh`, the voter must cover at least the published position. A tentative proposal on the leader alone or on both members still allows reading the previous publication.
4. The [disk format](../pkg/replication/disk.blood) stores ballot metadata in the first block of a generation and numbered events in subsequent blocks. `ZRP4` binds the database, member and cluster IDs. The cluster ID is zero without an S3 archive. Earlier formats are rejected. Empty WAL records mark publication. The leader syncs one before requesting publication of a new tail and another after confirming the result. The peer syncs one at decision time. Events form one ordered stream of nonempty database journal payloads bounded by `commit.MAX_ENTRY_SIZE`. The implementation holds the history in memory and compares the full prefix on publication.

```sh
nix develop -c lean -DwarningAsError=true formal/ReplicatedPrefix.lean
nix develop -c blood test --engine native -k replication
```

The [raw rotation tests](../pkg/replication/rotation_tests.blood) compare a proposed checkpoint with the selected image including all WAL entries. A promise keeps the accepted epoch and history. A new acceptance can select a different history only at the promised epoch. Within an accepted ballot a checkpoint may extend the prefix, but the checkpoint format cannot encode pending or completed publication markers. Once either marker exists, rotation requires a newer promise. Rolling back even an empty voter's ballot could let a superseded leader acknowledge writes.

The [member creation tests](../pkg/replication/genesis_tests.blood) distinguish a new voter from a recovered checkpoint. A blank voter may start with a promise alone or as an empty follower in the first epoch. Starting with a later acceptance could override an unpublished majority during the next election. Appending events or extending the checkpoint gives the writer no authority to accept a later ballot.

The [accepted prefix tests](../pkg/replication/accepted_prefix_tests.blood) also cover an empty third voter trying to claim a higher acceptance. A promise clears the current publication position but preserves the minimum history witnessed by a follower, a publication or a pending decision. A nonzero minimum occupies the final run, whose ID is the maximum unsigned 64-bit integer. The payload is `ZRF1` followed by a little-endian 64-bit event count. The journal computes this count and rejects a supplied floor or a stored count outside the history. A follower preserves its entire accepted history when promising a new ballot, including extensions made before closing the journal. Opening the member log as a standalone KV store cannot repair its head.

For a new acceptance the journal checks the promised peer and recomputes the selected history. An empty first-epoch follower can bootstrap without a vote. When a former leader rejoins with AB after only A was published, a raw rotation to AC fails. The same AC from the elected leader can replace the tentative B. A retry at an already published position completes any pending marker before serving further reads.

The [handoff tests](../pkg/replication/handoff_tests.blood) reopen independent directories and check AC and ABC. TLC's `Complete` invariant and the Blood read after rejoin both detect retaining an old suffix of equal length. The [branch test](../pkg/replication/branch_tests.blood) records a parent write, a fork and a child write. It replays the published stream into another journal, opens it with `branches.Database` and compares parent and child values.

A [peer vote](../pkg/replication/peer.blood) carries the format, member and database IDs, promised epoch and candidate, accepted epoch, history, publication information and a challenge. Each publication or fresh read uses a new 16-byte random challenge. A matching challenge, epoch and history are necessary but the vote alone cannot authorize a reply. Each pipe handles one request at a time and reads through the newline across multiple reads. Long-term bandwidth and memory costs remain unmeasured.

Before dispatching a new publication decision the leader persists uncertainty. It blocks further proposals and fresh reads until it records the outcome. Recovery replays the same rule when only the first marker exists. The leader can sync the same tail to a stable peer, retry publication and record the result. Retrying does not duplicate the first marker. A newer promise requires a new election and publication before service resumes.

### Decision point on one host

The [decision protocol](../pkg/replication/peer.blood) places sibling WAL directories under a private parent directory. The leader derives a file name from the entire request, including the challenge, operation, destination, epoch and history. It holds an exclusive OS lock while waiting. After checking its promise, history and publication position, the peer checks that the leader still holds the lock. The peer and a cancelling leader compete to rename that request into a private slot. Only the winner can confirm that the renamed file is the one it opened. The peer checks the sender lock again on that descriptor after winning the rename. A replacement at the original name cannot turn a withdrawn request into a publication, and owner exit during the first observation cannot authorize a decision. Exiting releases the lock. The relay can disconnect live processes by unlinking the name. A file left after a crash cannot authorize a decision.

A peer that refuses before authorization leaves the name in place. The leader can remove it even after repeated refusals. If removal succeeds, the peer cannot have claimed the request. If the name is gone, a refusal could be for a duplicate of a completed publication. The leader preserves uncertainty in that case.

For publication, the peer syncs the chosen position to its WAL before returning the decided history. The leader checks the database, challenge, member, epoch, operation and every entry. It records the same publication position before delivering the result. A completed reply can arrive after failover and cannot authorize another read. A mismatched reply leaves publication uncertain and a fresh read unavailable even if cleanup of the rendezvous name fails.

Once the reply matches, the peer has already consumed the rendezvous. Failure to remove a replacement at that path leaves the result intact. With A published and B synchronized, the process test requires AB for publication and A for a fresh read, both with and without the cleanup fault. Replaying that reply on a new challenge fails. The confirmed prefix remains readable across restart.

This mechanism assumes trusted IPC on one host. An asynchronous request alone cannot tell the receiver whether the sender still waits or has stopped. Local directories share physical failure modes. Partitions across independent hosts, peer authentication, S3, physical disk faults, competing candidates and repeated elections require separate safety and progress checks.

### SQL through a direct majority

`branches.Database.replicated(move leader, move peer, epoch)` takes two open [Replica handles](../pkg/replication/disk.blood) from the same three-member database. Assign fixed IDs and directories before opening the handles. The first member is the candidate. Both must promise that candidate in the requested epoch. The [database](../pkg/branches/journal.blood) replays the selected stream with the same validation as local WAL before either member adopts it. It uses the resulting catalog only after both members synchronize the stream and the leader publishes it. Pass the resulting database to `transactions.Engine.new` and use ordinary `executor.Session` calls.

A raw replica accepts opaque events. If the selected stream contains an invalid branch journal event, SQL recovery reports corruption. The members may have persisted new promises, but the invalid stream stays on its original member and gains no new publication. A subsequent election can replace an unselected tentative suffix with a valid history from a newer accepted epoch.

Both locks stay held during service. A fresh read checks the live pair against the published prefix. Catalog edits, transactions, forks and clock records all use the same ordered stream. After the leader proposes an edit, the peer follows it and the leader publishes before the catalog changes become visible. An interruption after proposing can leave an unknown outcome. Reopen and recover before serving again. `Engine.disconnect_peer()` releases the voter and fences the old engine, including its existing sessions. Close the engine to release its remaining member.

```sh
nix develop -c blood test --engine native --release -k "replicated SQL"
```

The [native tests](../replicated_sql_tests.blood) commit a table and row together, roll back another insert, fork, and interrupt a child commit after majority sync or publication. They check both WALs, read both branches after election on members 2 and 3, then restart with 2 and 1. A simulated disk crash discards unsynced data after agreement.

A separate schedule closes the engine after a two-row COMMIT and a private third insert. Member 2 starts empty. After election with 3 and again after reopening the same pair, a new SQL session reads exactly the first two rows. Another schedule keeps the old engine open while 2 and 3 acknowledge a new value. The old reader must fail before the old writer tries to commit and again after the commit fails.

### SQL across three local WAL processes

`branches.Database.remote(move leader, peer, epoch)` owns one replica. The caller keeps the two descriptors of the [trusted peer pipe](../pkg/replication/pipe.blood) open and serializes requests through the entire operation. The same serialized probe and decision protocol serves both SQL and raw WAL operations. No other process writes a member's directory.

Construct the peer with `replication.Peer.new(input, output)` under `std.sys.Random.Live`. On the supported x86-64 Linux host, the pinned Blood runtime calls [getrandom with flags zero](https://man7.org/linux/man-pages/man2/getrandom.2.html), which waits for kernel initialization. Construction checks this once. Journal operations use the existing filesystem service to read 16 fresh bytes per probe from [the same kernel source](https://man7.org/linux/man-pages/man4/urandom.4.html). This requires the real `/dev/urandom` device and a free descriptor in the member's environment. Failure to obtain a complete challenge prevents dispatch. If an edit was already proposed, its SQL outcome remains unknown until recovery.

The candidate first checks the peer's format, database and member ID with a fresh challenge. The voter checks the intended pair before promising. The candidate validates the returned vote before recording its own promise. It replays the selected history inside `adopt_checked` before installation, synchronization or publication. A new `transactions.Engine` can serve sessions only after the pair publishes that history. Each journal edit requires a local proposal, a follower vote and a completed publication. Any failure after the proposal can leave an entry eligible for recovery. The SQL caller receives an unknown outcome and the engine fences further reads and edits until reopen.

A timed live admission and each direct live lookup through `current`, `read_live` or `changed_except` require a fresh peer decision, even when using an earlier admission. Untimed head lookups cannot perform that exchange and fail. A failed exchange invalidates previously issued live accesses, including after reconnection. An existing reader keeps its immutable cut and can release it. Request a new live admission before starting another operation. Each SQL session retains its transaction state across messages.

Within one uninterrupted dispatch, the writer can apply concurrent majority publications without invalidating other statements. Row locking uses the current committed value for READ COMMITTED and checks for a conflicting replacement for fixed snapshots. The original scan reader stays pinned. A failed authority check invalidates the generation. A lock wait suspends the dispatch. Only a fresh decision through `Engine.resume_write` can resume it. The next statement and commit each require a fresh admission.

Run `nix develop -c tools/verify quorum` for the [SQL relay](../formal/quorum_sql.py) and the raw WAL schedules. The relay sends SQL to the leader and forwards protocol messages to a separate voter. It checks the actual command tags, rows and publication positions. On failure it saves the schedule and pipe traffic in `target/evidence/quorum-sql-failure.json`.

* The [rejection schedules](../formal/quorum_rejections.py) check both stores and the original majority after a database mismatch. For a batch that loses the commit reply the driver reports `{"completed":["BEGIN","UPDATE 1"],"error":"unknown"}`. Only statements completed before COMMIT appear in the prefix.
* Commit two rows on 1 and 3, roll back another insert and fork. Submit the child edit and either deliver the reply, cut the request after synchronization or lose the deciding member's completed reply. The last two cases require an unknown outcome with no completion and a read fence across restart. Before promotion compare the restarted voter's entire journal and publication boundary. Only an undelivered publication request leaves the previous boundary in place.
* Hold a live handle and a reader on 1 across a new write by 2 and 3. Try each direct lookup first on isolated 1, then read the original value from the reader. Repeat with a blocked writer and compare a connected retry with an isolated one.
* Start two READ COMMITTED statements on branch 0. Hold row 1 at 10 with a pending update to 11. Publish a shared counter on key 2, then require the second statement to wait on row 1. After commit and a fresh vote, the lock must return 11 while the original reader still sees 10. Repeat without the counter publication.
* In the successful case, leave a private insert on 1. Reopen 3, promote empty 2 with 3, then change the parent. Refuse fresh SQL and the staged commit on isolated 1. Isolate 2 and refuse both SQL reads and edits. Reopen 2 with each voter and compare both branches and the recovered WAL.
* Select a malformed tentative journal event from either the incumbent or its peer. Reject it before copying. Rejoin the losing member, disconnect during a live admission and distinguish the revoked access from a registered reader.

These runs use the executor directly in local processes. They hold full histories in memory and reject replicated checkpoints. They do not exercise a resident PostgreSQL listener in HA mode, independent hosts or S3 integration.

### WAL voters over TCP

Use the release executable on a trusted private network. Each member owns an independent, pre-provisioned directory on durable storage. Give the database a single fresh 16-byte ID, represented by 32 hex digits. Keep one copy of each member ID (1, 2 and 3). Never clone a live voter or replace a lost directory with an empty one under the same ID.

For example, to start member 3 on a private address, set `DATABASE_ID` to the database's ID and run the following on that host.

```sh
mkdir -m 700 /var/lib/zerolith/wal3
zerolith member create /var/lib/zerolith/wal3 "$DATABASE_ID" 3 10.0.0.3:7432
```

After stopping the process, reopen it with the same identity.

```sh
zerolith member recover /var/lib/zerolith/wal3 "$DATABASE_ID" 3 10.0.0.3:7432
```

Use a distinct address and directory for member 2. The `member ID PORT` line means the voter has opened its WAL and can receive requests. SQL readiness requires a separate majority election and replay. The listener accepts numeric IPv4 and bracketed IPv6 addresses. Port 0 requests an ephemeral listener for a test. Keep these ports isolated from clients. The protocol assumes trusted peers and provides no authentication or encryption.

On the SQL host, supply `std.sys.Net`, `std.sys.Poll`, `std.sys.Clock`, `std.sys.Random` and `std.sys.Fs` at the entry point. Wire `replication.Tcp` over the commit event provider, for example `provide { commit.Silent, replication.Tcp }`. To elect member 1 with member 3, open member 1's local replica, construct `replication.Peer.tcp(address, 3)?` with member 3's socket address and call `branches.Database.remote(move leader, peer, epoch)?`. The peer owns no persistent descriptor. The existing SQL engine receives the recovered database only after both voters have published the selected history.

Each exchange uses a new TCP connection with a three-second connect timeout and a five-second window for control messages. A bulk transfer gets a fresh five-second window for every 256 KiB transferred. Waiting for the voter to verify and sync large appends or rotate a member image during election allows an extra second per 8 MB, up to 60 extra seconds.

Members compare the entry count and SHA-256 of the ordered entry digests. They rebuild these digests from the verified WAL on open and image replacement. Reads exchange only summaries. A normal append sends the suffix after the published boundary as base64 entries. During election the voter returns its missing suffix when the candidate proves a matching prefix, or its full history when that comparison fails. The candidate checks the selected history and sends the voter only the entries after their common prefix. All TCP peers must use the same protocol version.

A voter serializes calls, checking the destination ID before dispatch. Before a fresh read or publication it checks the ballot and history, sends a fresh random challenge and a digest of the exact request, then waits on the same connection for the leader to confirm both. The leader checks the digest against its outstanding request. No directory or lock is shared between processes.

[TcpDecision](../formal/TcpDecision.tla) starts with A published and AB synced on 1 and 3. It covers one request (read A or publish AB), at most one message fault and one election of 2 with a restarted member. The old exchange has three distinct ordering requirements.

1. The waiting leader checks the challenge against its outstanding request while the voter still holds the validated ballot and history. This freezes the only result the exchange can complete. `NoLateDecision` keeps that authorization unchanged across the election. A delayed request alone cannot obtain it. Even a matching challenge delivered after the voter restarts can elicit an echo, but the original exchange is gone.
2. Only the matching echo on that uninterrupted connection can complete the frozen result. The echo can arrive after the leader dies. For publication, the voter must persist the marker before replying. Losing the echo leaves the marker unchanged. The agreed WAL entries survive in either case.
3. The original leader must validate the exact decision and durably mirror publication before returning COMMIT. A missing reply leaves the leader uncertain and blocks fresh reads through restart until recovery. A dead leader cannot turn the voter's later completion into client success.

A leader uses one configured voter at a time. If that path fails, the leader refuses fresh work. To change the pair, reopen the candidate with a reachable voter. To promote 2 after losing 1, stop the voter process on 2 and open its original directory as candidate 2 with voter 3 and a higher epoch. A live 1 can no longer obtain a decision from 3. To rejoin 1, stop its old engine and run `member recover` on its original directory. Never start a second process for that ID against a different copy.

Run `nix develop -c tools/verify quorum` for the [TCP schedules](../formal/quorum_tcp.py). The driver sends SQL to the executor and starts release voters on separate loopback addresses with unrelated directory roots. It kills both voters, checks refusal, restarts the intersecting voter, promotes an initially empty candidate, checks the old leader's refusal, and recovers the updated rows after switching pairs. The driver also delays an initial election request and replays an old echo on a new connection.

For the two-row COMMIT, the driver records the agreed entries and inspects each recovered WAL before that store receives election traffic. After killing 1, it promotes 2 with restarted 1, reads both rows and updates one before releasing traffic to 3. A delayed request or dropped echo leaves the previous publication on 3. The original in-flight echo advances publication to the agreed boundary. Both a lost COMMIT reply and acknowledged success require the full voter marker. Another run kills 3, promotes 2 with restarted 3 and updates a row before delivering the old challenge to 1. COMMIT must report unknown and reads must remain fenced.

The driver writes client exchanges, intercepted packets, fault order and recovered positions to `target/evidence/quorum-tcp.json`. On failure it retains prior schedules and the interrupted exchange in `quorum-tcp-failure.json` alongside the member directories in `quorum-tcp-wal/`. A single ten-second deadline covers each startup line or intercepted exchange through its last newline. Partial lines remain in the failure trace.

These tests cover process loss on one machine. Operator-directed promotion, in-memory catch-up, one request at a time on each voter and the absence of replicated checkpoints limit this deployment. Multi-host partitions and power loss require separate tests.

### Replicated SQL server

The release binary accepts PostgreSQL clients on a WAL leader. Run the two
[WAL voters](#wal-voters-over-tcp) first. Set `ZEROLITH_ADMIN_FILE` on the
SQL host to the private SCRAM verifier used by the [local server](../README.md#run-the-local-server-checks).
Use the same database ID on all three hosts.

```text
zerolith leader create|recover DIR HEX32 ID EPOCH PEER_ID IP:PORT [--port SQL_PORT]
```

For example, start member 1 in epoch 1 with member 3 as its peer. The WAL
directory must already exist and be empty on first creation. Use `recover`
on subsequent starts, including after an interrupted election that created
the member. SQL listens on IPv4 loopback, by default on port 5432, only
after election, replay and publication on the pair.

```sh
mkdir -m 700 /var/lib/zerolith/wal1
zerolith leader create /var/lib/zerolith/wal1 "$DATABASE_ID" 1 1 3 10.0.0.3:7432 --port 5432
# In a second shell on the SQL host
psql -X -W 'host=127.0.0.1 port=5432 user=postgres dbname=main sslmode=disable require_auth=scram-sha-256'
```

To promote 2, stop its voter process and run the following on that host
with its existing directory and a higher epoch. Reconnect clients there.

```sh
zerolith leader recover /var/lib/zerolith/wal2 "$DATABASE_ID" 2 2 3 10.0.0.3:7432
```

The [psql handoff test](../formal/quorum_tcp.py) runs in `tools/verify quorum`.
It checks a two-row commit and a rollback. With both voters stopped, a new
read or write closes the session with `FATAL 57P03`. A new login gets the
same code because its database name and credential come from the latest
history. Management requests return 503 `unavailable`. Retry with the same
request ID after recovering the majority. Member 1 can serve
again when 3 returns at the same address in the original epoch. After 2
wins the election, 1 refuses both requests even with 3 reachable. The
test verifies an acknowledged update after restarting 2 with 3 and again
with the rejoined 1. For key 1, the [register oracle](../formal/register.py)
checks the five successful reads against the invocation and response times
of both acknowledged writes. A leader cannot start alone.

If publication becomes uncertain, the client receives `FATAL 08007` when
the connection still works. Recover the majority and check the outcome
before retrying. The low-level `Replica.recover` installs the adopted history. Its callers
must still publish it on the pair. The SQL startup path completes both
steps before binding the socket. A first SELECT needs no further write.

### Manage a leader

Set `ZEROLITH_ADMIN_SOCKET` before starting the leader to serve the
[management CLI and API](phase-1.md) on that host. The socket belongs to
one process. Point clients at the socket of the new leader after a handoff.

### Running ha_s3

Use the same three WAL directories and private TCP network as above. Give
each SQL candidate access to the same bucket through a loopback endpoint
supporting [conditional publication](archive-gc.md#conditional-publication-on-s3).
Provision an empty prefix under a unique nonzero database ID. Start the voters,
then run the first command on member 1. For a handoff, stop the voter on
member 2 and run the second command there with the higher epoch.

```sh
zerolith leader create /var/lib/zerolith/wal1 "$DATABASE_ID" 1 1 3 10.0.0.3:7432 \
  --profile ha_s3 --s3-port 9000 --bucket zdb
zerolith leader recover /var/lib/zerolith/wal2 "$DATABASE_ID" 2 2 3 10.0.0.3:7432 \
  --profile ha_s3 --s3-port 9000 --bucket zdb
```

Creation locks an existing empty, writable member directory and checks
that the bucket is reachable and the prefix empty. A refusal at this
point creates no file. It then writes and syncs every initial file and
claims the prefix with a `cluster-v1` object containing the database ID
and a new random cluster identity. After reading that object back it
publishes the member's first selector. If the disk fills or another
cluster claims the prefix in the meantime, creation removes its own
files. Fix the cause and retry `create` on the same directory. An
occupied prefix is refused. Never delete an existing archive to make
room for a new cluster. If creation dies after the claim, or cannot read
back a claim that did arrive, the object still occupies the prefix.
Inspect it before retrying with another database ID.

The election stores the cluster identity on both members with their
ballots. A member keeps the first identity it joins and must join before
it accepts any history. `recover --profile ha_s3` checks the identity
recorded by the pair before either member promises, so a refusal leaves
the current leader in place.

| Identity on the pair | S3 | `recover` |
| --- | --- | --- |
| None, including after a refused `create` | Any | Refuse |
| Recorded | Claim matches | Continue |
| Recorded | Missing bucket, missing claim or another cluster's claim | Refuse |
| Recorded | Endpoint offline | Continue and archive later |

The last case keeps an S3 outage from blocking failover. A recorded
identity proves that creation claimed the archive. Every later upload
checks the claim again before writing. A replicated group created without
`ha_s3` has no identity and cannot adopt an archive.

Each archive job captures the published application entries under a fresh
vote. The worker encodes them into the same generation-zero journal on every
leader, omitting ballots and publication markers. It checks the selected
prefix byte for byte, replays the uploaded dependencies and conditionally
replaces the selector. A delayed PUT from a previous leader can lose that
race safely. The SQL writer retains the full member history and coalesces
new commits during the transfer. Replicated checkpoints remain unsupported.

```sh
zerolith status --profile ha_s3 --database-id "$DATABASE_ID" --s3-port 9000 --bucket zdb
```

This command replays the selected objects and rechecks the selector. Save
the reported `external` position and `token` outside the members. They
describe the external recovery point only. More recent acknowledged commits
may still exist on the WAL majority. Recover from that majority whenever
possible. After catastrophic loss, fence all original writers and voters
before using the selected token in an isolated, empty directory.

```sh
mkdir -m 700 recovered
zerolith restore --data-dir recovered --database-id "$DATABASE_ID" --token "$TOKEN" \
  --s3-port 9000 --bucket zdb
zerolith start --profile single_s3 --data-dir recovered --s3-port 9000 --bucket zdb
```

The restored database has a single writer. It retains the database identity
and has no membership in the old quorum. Never run the recovered writer
alongside the original cluster or reuse a surviving member as its data
directory. Promotion remains operator-directed. The [HA process test](../formal/ha_server.py)
uses three independent directories and processes, a disposable S3 server,
and real PostgreSQL clients on one Linux host. It covers a rejected stale
selector switch, authentication after rotation, loss of all member disks,
and a concurrent fork on a live majority. It also delays an upload reply
by seven seconds, fills the disk during creation and rebuilds a cluster
over an existing archive. Another schedule replays management requests and
compares forced index and heap reads after promotion and after S3 restore.
Client calls and verified positions stay in `target/evidence/ha-server.json`.
A run fails if any schedule lacks a completed call or a durable position.
It also issues branch credentials, approves a review and masks a branch
on the first leader. After promotion and after S3 restore, the credential
opens only its own branch over SQL and restricted management, and a revoked
one stays refused. The test does not cover loss of power or an independently
hosted network.
