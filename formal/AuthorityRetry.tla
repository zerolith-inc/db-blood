------------------------- MODULE AuthorityRetry -------------------------
EXTENDS Sequences

\* One parent/principal. The prefix includes a fork whose response was
\* lost, a rejected duplicate, a separate SQL grant and two queued fetches.
\* The pending write uses a different connection. A and B are immutable IDs.
VARIABLES leader, agreed, serving, portal, rows, write, event
vars == <<leader, agreed, serving, portal, rows, write, event>>
None == <<"none", "">>
Initial == [name |-> "A", rights |-> "both", fork |-> "A", duplicate |-> "occupied"]
Init == /\ leader = "old" /\ agreed = Initial /\ serving = Initial
        /\ portal = "queued" /\ rows = <<>> /\ write = "pending" /\ event = None

\* Collapse agreement and publication into one step. Quorum models the
\* election separately. No new dispatch during the recovery gap.
Online == leader # "gap"
Publish(image) ==
    /\ Online /\ agreed' = image /\ serving' = image
    /\ event' = None /\ UNCHANGED <<leader, portal, rows, write>>
Revoke == /\ agreed.rights = "both"
          /\ Publish([agreed EXCEPT !.rights = "none"])
Reauthorize == /\ agreed.rights = "none"
               /\ Publish([agreed EXCEPT !.rights = "manage"])
Retire == /\ agreed.name = "A" /\ Publish([agreed EXCEPT !.name = "free"])
Reuse == /\ agreed.name = "free" /\ Publish([agreed EXCEPT !.name = "B"])

Failover == /\ leader = "old" /\ leader' = "gap"
            /\ serving' = [k \in DOMAIN Initial |-> "missing"]
            /\ event' = None /\ UNCHANGED <<agreed, portal, rows, write>>
Recover == /\ leader = "gap" /\ leader' = "new" /\ serving' = agreed
           /\ event' = None /\ UNCHANGED <<agreed, portal, rows, write>>

\* Retry either request, or submit a changed payload under the fork ID.
Attempts == {"fork", "duplicate", "changed"}
Retry(kind) ==
    /\ event' = <<kind, CASE ~Online -> "unavailable"
                         [] serving.rights = "none" -> "denied"
                         [] kind = "changed" -> "conflict"
                         [] OTHER -> serving[kind]>>
    /\ UNCHANGED <<leader, agreed, serving, portal, rows, write>>

\* Independent administrator, first delivery lost before reaching the server.
DropRetry ==
    LET target == "A"
    IN /\ Online /\ serving.name = "B"
       /\ event' = <<"drop", target>>
       /\ agreed' = IF serving.name = target THEN [agreed EXCEPT !.name = "free"] ELSE agreed
       /\ serving' = agreed'
       /\ UNCHANGED <<leader, portal, rows, write>>

CanUseSQL == serving.rights = "both" /\ serving.name = "A"
Dispatch ==
    /\ Online /\ portal = "queued"
    /\ portal' = IF CanUseSQL THEN "running" ELSE "denied"
    /\ event' = <<"dispatch", portal'>>
    /\ UNCHANGED <<leader, agreed, serving, rows, write>>
Finish ==
    /\ portal = "running"
    /\ rows' = Append(rows, "A")
    /\ portal' = IF rows = <<>> THEN "queued" ELSE "done"
    /\ event' = <<"finish", "">>
    /\ UNCHANGED <<leader, agreed, serving, write>>
Commit ==
    /\ Online /\ write = "pending"
    /\ write' = IF CanUseSQL THEN "committed" ELSE "denied"
    /\ event' = <<"commit", write'>>
    /\ UNCHANGED <<leader, agreed, serving, portal, rows>>

Next == \/ Revoke \/ Reauthorize \/ Retire \/ Reuse \/ Failover \/ Recover
        \/ (\E k \in Attempts : Retry(k)) \/ DropRetry \/ Dispatch \/ Finish \/ Commit
Spec == Init /\ [][Next]_vars

\* Check observations against the agreed prefix, independent of serving.
RecoveredRegistry == /\ (leader # "gap" => serving = agreed)
                     /\ agreed.fork = "A" /\ agreed.duplicate = "occupied"
RetryAnswer ==
    event[1] \in Attempts =>
        event[2] = CASE leader = "gap" -> "unavailable"
                     [] agreed.rights = "none" -> "denied"
                     [] event[1] = "fork" -> "A"
                     [] event[1] = "duplicate" -> "occupied"
                     [] OTHER -> "conflict"
DropTarget == event[1] = "drop" => event[2] = "A" /\ agreed.name = "B"
NoReplayEffects == [][(leader' # leader \/ event'[1] \in Attempts) => agreed' = agreed]_vars
\* Check grant changes independently of the registry used by both SQL decisions.
ManagementOnly == [][agreed'.rights # agreed.rights =>
    <<agreed.rights, agreed'.rights>> \in {<<"both", "none">>, <<"none", "manage">>}]_vars
Authorized == agreed.rights = "both" /\ agreed.name = "A"
FetchBoundary == event[1] = "dispatch" =>
    /\ leader # "gap" /\ portal = IF Authorized THEN "running" ELSE "denied"
WriteBoundary == event[1] = "commit" =>
    /\ leader # "gap" /\ write = IF Authorized THEN "committed" ELSE "denied"
CanFinish == portal = "running" => ENABLED (Next /\ Finish)
PinnedOutput == [][
    /\ (rows' # rows => portal = "running" /\ portal' # "running")
    /\ (portal = "running" /\ portal' # "running" =>
          /\ rows' = Append(rows, "A")
          /\ portal' = IF Len(rows) = 0 THEN "queued" ELSE "done")
]_vars
========================================================================
