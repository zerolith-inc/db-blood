import ael
import ael.ref
import ael.impl

ael.Invariant("replicated_prefix") {
    title = "Recover the agreed database prefix before serving"
    statement = "A change agreed durably by a majority of distinct WAL replicas survives leadership change even before publication or reply. An isolated or superseded leader cannot authorize new success or fresh reads."
    description = "Recover ordered transaction and branch identities exactly once. Copies on multiple replicas represent the same operation. Recovery must neither invent nor duplicate entries. Reconciliation may replace a divergent tentative tail. Previously authorized replies can still arrive."
    scope = [ref.component("commit")]
}

ael.Flow("replicated_quorum_cases") {
    title = "Fence the old leader and recover on a majority"
    statement = "Exercise ha_s3 with three independently persisted voting members, one database and one leadership change. Measure authority at the decision to serve, separately from later packet delivery."
    mode = "pipeline"
    steps = [
        ael.Step(ref.component("commit").operation("failover")) { action = "Isolate leader 1 after a majority sync. Require 2 and 3 to recover that exact prefix and refuse new successes from 1." },
        ael.Step(ref.component("commit").operation("publish")) { action = "Withhold one vote, then sync on two distinct current members. Require no premature success and one atomic publication." },
        ael.Step(ref.component("storage").operation("journal_replay")) { action = "Keep an unagreed tail on only the old member. Reopen against the new majority and never infer commitment from those bytes alone." },
        "In the serialized disk path, bind each WAL directory to one of three fixed member IDs in the same standalone database. Reject earlier disk and vote formats and votes from another database before changing any durable state. Persist one candidate per epoch. Before publishing the adopted log require two current voters to synchronize it. Keep the last publication readable on that pair while a longer proposal is tentative. Select by accepted epoch before length, require prefix compatibility within an epoch, and replace even an equally long conflicting old suffix. Replay the published database journal including parent, fork and child edits.",
        "Keep one database and one fixed member for the lifetime of the journal. Refuse a foreign or obsolete member image before selector rotation, WAL append, repair or collection, including an unselected block zero. Preserve every file on refusal. Recover interrupted writes with matching identity prefixes and collect only stale runs.",
        "Reopen a checksummed checkpoint for the correct member with a synced WAL suffix beyond its head and a surviving predecessor. Validate its ballot and every checkpoint event before replay, repair or collection. If the accepted epoch exceeds the promise or the event tag is invalid, report corruption and preserve every file. With a valid image recover the suffix once, advance the head and collect the predecessor.",
        "Before rotating a raw member checkpoint or appending an event, require the same ballot, event framing and publication state that recovery accepts. Reject invalid requests without writing a new generation or extending the WAL. Close and reopen after a valid continuation.",
        "After A, supply a checksummed journal frame containing a nonempty key, multiple changes or a deletion. Only one put at the empty key represents a journal event. Refuse before repair or collection and keep the same changes legal in a standalone KV store.",
        "Compare a raw rotation with the selected member checkpoint and its WAL. Never lower the promise, change its candidate in the same epoch or lower acceptance. Advance acceptance only to the promised epoch. A newer promise alone preserves the accepted history exactly. In one ballot preserve the entire prefix and never erase a pending or completed publication. Reject before staging, reopen and keep the old leader fenced. Allow a new acceptance to replace a divergent tentative tail.",
        "Synchronize A on 1 and 3. Against 3 try a raw newer acceptance of an empty history after publication, or a conflicting entry after a promise and restart without publication. Preserve the selector and recover exactly A on 2 and 3. A raw writer may replace its own private projected suffix under the same exclusive lock. Refuse that replacement after reopening.",
        "Keep an unpublished A on 1 and 3. Deny an empty epoch-2 acceptance on blank 2 without a promised peer. Elect 2 with 1 in epoch 3 and require exactly A. Initializing an empty epoch-1 follower confers no authority to accept a later ballot, even after a private extension and another promise to the same candidate.",
        "Apply the empty follower bootstrap rule to first installation as well as rotation. Retry a refused installation in the untouched directory. Appended events alone cannot confer the right to replace an imported projection.",
        "Before accepting a raw election result, validate the losing peer history as well as the winner. Reject an empty event even on an older vote and reject any caller-supplied minimum run. Keep the selector unchanged, then admit the same winning history with a valid peer vote.",
        "Carry the witnessed prefix independently of current publication. Interrupt a promise before or after switching the selector with A published and B tentative. Across reopen, refuse a conflicting leader vote before staging and allow the elected AC to replace AB.",
        "At an already published boundary try one more uncertainty marker. Require successful republication, fresh A and a new proposal after reopen. Refuse standalone KV access to a member generation before repairing its head, even through an alias of the locked directory.",
        "With a valid checkpoint and a synced tail beyond the head, reject extensions before acceptance, after a newer promise or during uncertain leader publication. Both member and raw journal recovery must preserve the head, WAL and predecessor.",
        "Publish an opaque event that together with its checkpoint position forms a checksummed CLI record. Reelect, synchronize, restart and require byte-identical fresh reads. Keep rejecting actual misplaced records.",
        "Start empty on main. Submit A and B in order on leader 1, then C on replacement 2. Use separate append-only effects so the ordered identities remain visible. Repeat with a fork, its retention pin and a child commit. Pause object uploads.",
        "Stop at each replica synchronization, at majority agreement, after atomic publication and after sending success. Delay or drop replies. A single durable copy cannot justify success. Two distinct durable votes for the same ordered batch under current authority suffice for durability. Require publication before success.",
        "Isolate 1. Delay old requests and duplicate votes across the election, including after process restart. A replica that persisted a higher epoch must reject older writes. A single reachable member must never authorize success or a fresh read. Do not count S3, cached votes or retransmissions as extra replicas.",
        "On 1 and 3 sync AB after publishing A. For publish and fresh, hold the matching challenge response across isolation of 1 and publication of ABC by 2 and 3. The matching response alone must not publish B or authorize a read. Reject a delayed decision request on 3. Separately hold the completed reply: verify 3 has durably published the exact boundary before delivery, allow only that result to arrive and refuse reuse on a new request.",
        "Hold the actual request for fresh or publish after its matching probe. Kill 1, elect 2 with the restarted 1 and publish ABC without 3. Deliver the old request to isolated 3, still in its original epoch. Require explicit refusal and no publication. Also cut the live pair before the decision without killing either member. Require a single-use, synchronous rendezvous with the waiting leader at authorization. A delayed packet alone cannot establish reachability.",
        "Before dispatching a new publication persist uncertainty on the leader. After 3 decides AB with 1 or AC with 2, lose the response or kill and reopen the leader. Stop 3 and synchronize the third member. Refuse fresh reads of A even after restart until the current pair reestablishes publication. Require the full result on retry and after restart. Preserve fresh A while B is still tentative before dispatch.",
        "Publish a history whose probe and decision span multiple pipe reads. Reopen the writer, then elect another member. Compare every byte of the published history and both fresh reads.",
        "Distinguish publication response loss from a definitive refusal. Report an unknown outcome after dispatch without a confirmed decision, forbid a stale read and recover by publishing the same agreed history.",
        "After 3 publishes AB, inject an I/O error returning its decision. Report unknown on 1 and refuse fresh reads through restart until republication. An I/O error losing a fresh decision refuses that read alone.",
        "After a real decision, deliver a reply naming the wrong voter while removing the rendezvous name fails. Require unknown for publication and unavailable for a fresh read. Keep the publication fence through restart until retry succeeds.",
        "Deliver the matching decision with and without a failure removing the consumed rendezvous name. Require AB for publication and A for a fresh read with B tentative. Keep serving that prefix through restart. Replay the reply for a new challenge at the same boundary and require unknown for publication or unavailable for the read.",
        "After 3 publishes AB, lose its reply and relay only the refusal of a duplicate request. Deny the duplicate on 3 but report unknown on 1. Fence reads across restart until republication. Preserve unavailable for a first refusal before authorization, including a repeated refusal.",
        "Repeat the duplicate refusal after recreating the consumed name with another file. Cancellation must refer to the original locked file. Keep the publication unknown and deny fresh reads through restart until the retry succeeds.",
        "Under fixed membership, require the leader to include the complete accepted same-epoch history of the voter used for fresh reads and publication. Exercise a stale leader image with a shorter or divergent history. Keep fresh A available with tentative B on just the leader or on both members.",
        "After 3 publishes AB, deliver a completed fresh reply for A to 1 instead. Also vary just the challenge, member, epoch, operation or history in the publication reply. Require an unknown outcome for each mismatch and refuse fresh reads before and after restarting 1 until the pair republishes exactly AB. Keep a mismatched probe, a mismatched fresh reply and an explicit decision refusal unavailable.",
        "Substitute invalid or truncated JSON, omit the member ID, change its type or add an unknown field in a complete peer response line. Keep 1 running. Require unavailable for a probe or fresh decision and allow a new fresh read of A. After 3 publishes AB require unknown for an undecodable publication decision. Fence reads across restart until retry confirms AB. An explicit refusal still means unavailable.",
        "Repeat the malformed reply schedule with a complete line containing invalid UTF-8. Separately change only the database ID in the completed publication reply and require the same unknown outcome and read fence through restart. Keep EOF and malformed top-level commands fatal.",
        "Hold a fresh or publication request while its target restarts with the same leader, accepted epoch and AB history. Keep the rendezvous locked and the target unpublished. Require success with the original promise and explicit refusal without publication when only the promised epoch advances.",
        "Have 2 recover with 3. Preserve every agreed batch in order, including a majority entry never published or acknowledged. If both voters hold only A, recover A once and verify a fresh read before C. An unresolved minority entry may be adopted by agreement or discarded. Withhold service until the new authority is established and replay reaches the recovered boundary. Compare fresh reads with published history.",
        "Commit C with one member down. Rejoin the old leader with a conflicting tentative suffix and reconcile it before using its log. Remove quorum again, then restore a stable pair. Require each stable pair containing the replacement leader to converge on the published log and regain authority, including after a different pair published the last batch. Require progress on the stable majority and no rollback of published history. Check delayed replies separately from newly issued ones."
    ]
    satisfies = [ref.requirement("recover_committed_prefix"), ref.requirement("self_host")]
    preserves = [ref.invariant("quorum_authority"), ref.invariant("replicated_prefix"), ref.invariant("durable_before_ack"), ref.invariant("register_order")]
}

impl.Bind(ref.flow("replicated_quorum_cases")) {
    verified_by = [
        impl.file("formal/Quorum.tla", purpose = "Interleave two old batches, durable promises, one election, prefix adoption, a new batch, rejoin, partitions, publication, success and live reads."),
        impl.file("formal/PeerDecision.tla", purpose = "Interleave the matching probe and decision with isolation of either voter, delivery, loss, restart and publication on the surviving pair."),
        impl.file("formal/PeerDecision.cfg", purpose = "Require publication before success and forbid decisions or changed replies after the cut."),
        impl.file("quorumcheck.blood", purpose = "Run one WAL member and transport distinct probe, decision request and completed reply packets over lockstep pipes."),
        impl.file("formal/Quorum.cfg", purpose = "Check the source of the adopted history, durable prefix preservation, fencing, publication and client observations, plus progress after a stable majority can communicate."),
        impl.file("formal/Handoff.tla", purpose = "Hold the sent A reply and the third member's vote across isolation, election and restart. Distinguish a tentative B from an unpublished agreement."),
        impl.file("formal/Handoff.cfg", purpose = "Check vote identity, durable fencing, delayed delivery, the first recovered read and exact convergence after C."),
        impl.file("formal/quorum_process.py", purpose = "Relay votes between three Blood processes, isolate the old leader, kill and reopen member 3 after its promise and compare all four schedules with handoff.check. Exercise lost publication replies, pair changes and delayed requests to a member with an unchanged ballot."),
        impl.file("formal/negative/handoff.py", purpose = "Require four complete ordered TLC traces and compare every observation with the controlled handoff schedule.")
    ]
}

impl.Bind(ref.invariant("replicated_prefix")) {
    verified_by = [
        impl.file("formal/PeerDecision.tla", purpose = "Separate the current peer's publication and read decisions from the arrival of packets at the old leader."),
        impl.file("quorumcheck.blood", purpose = "Observe the deciding member's publication independently of the leader and transport only the decided result."),
        impl.file("formal/ReplicatedPrefix.lean", purpose = "Prefer the newer accepted epoch, preserve comparable same-epoch inputs and exclude equal-length conflicts from prefix agreement."),
        impl.file("pkg/commit/journal_frame_tests.blood", purpose = "Reject complete KV frames outside journal framing before repair or collection."),
        impl.file("pkg/replication/genesis_tests.blood", purpose = "Require an empty unaccepted voter or first follower before creating any files. Preserve the agreed prefix through the next election and distinguish a WAL tail from an imported checkpoint."),
        impl.file("pkg/replication/accepted_prefix_tests.blood", purpose = "Check intersecting votes, private projections, interrupted promises, publication retries and standalone KV admission on member directories."),
        impl.file("pkg/replication/ballot_tail_tests.blood", purpose = "Preserve synced evidence when the selected member cannot accept its WAL tail."),
        impl.file("pkg/replication/rotation_tests.blood", purpose = "Refuse superseded ballots, erased publication markers and incompatible checkpoint or WAL histories across raw rotation and restart. Allow a safe extension and a new ballot."),
        impl.file("pkg/replication/checkpoint_replay_tests.blood", purpose = "Compare head advancement and predecessor collection on a valid member checkpoint with byte preservation on invalid ballots and framed events."),
        impl.file("pkg/replication/ownership_tests.blood", purpose = "Reject identity changes before rotation, append, recovery or collection and replay opaque events across election and restart."),
        impl.file("pkg/replication/handoff_tests.blood", purpose = "Check serialized Blood votes, fencing after reopen, publication and AC versus ABC on three native directories."),
        impl.file("formal/quorum_process.py", purpose = "Observe durable epochs, rejection of stale requests and votes, first fresh history and exact AC or ABC after rejoin over local pipes."),
        impl.file("pkg/replication/peer_tests.blood", purpose = "Refuse a delayed same-epoch prefix without losing the longer WAL, distinguish a divergent prefix and reject an empty event before appending anything."),
        impl.file("pkg/replication/branch_tests.blood", purpose = "Recover the published journal through the branch database and check parent and child effects."),
        impl.file("formal/Handoff.tla", purpose = "Preserve A or AB across restart of the intersecting voter, then reconcile the old WAL to AC or ABC."),
        impl.file("formal/Quorum.tla", purpose = "Include every committed record in the new leader's history and in the history after rejoining.")
    ]
    unverified = [impl.Gap { reason = "The synchronous rendezvous is local to one host. Verify distributed authority under network partitions, transport and sync failures beyond the scheduled cuts, repeated elections, branch effects and externally recorded SQL histories." }]
}
