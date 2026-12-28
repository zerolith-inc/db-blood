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

This check represents a stopped node as unreachable. Separate tests will use three Blood processes, each with independent storage, to verify process restarts combined with [local WAL recovery](recovery-order.md), actual syncing of votes and logs, corruption, competing candidates, repeated leader changes, delayed or duplicate responses in transit, and recovery of actual rows, indexes, and branches.
