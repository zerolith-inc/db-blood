--------------------------- MODULE MemberStart ---------------------------
\* One member (3) under an exclusive lock. A missing selector is distinct
\* from a selected empty local WAL, even with identical database IDs.
\* The archive claim names this cluster, not just the database ID.
VARIABLES phase, current, claim, request, opened
vars == <<phase, current, claim, request, opened>>

Init == /\ phase = "empty" /\ current = "absent"
        /\ claim \in {"free", "foreign"}
        /\ request \in {"local", "member1", "member3"}
        /\ opened = FALSE

\* Sync every local file before touching the object store. A full disk or a
\* refused claim removes the new files and leaves the directory empty.
Allocate == /\ phase = "empty" /\ phase' \in {"sealed", "cleaned"}
            /\ claim' = claim /\ UNCHANGED <<current, request, opened>>
Claim == /\ phase = "sealed"
         /\ phase' = IF claim = "free" THEN "claimed" ELSE "cleaned"
         /\ claim' = IF claim = "free" THEN "own" ELSE claim
         /\ UNCHANGED <<current, request, opened>>
Retry == /\ phase = "cleaned" /\ phase' = "empty"
         /\ UNCHANGED <<current, claim, request, opened>>

Rename == /\ phase = "claimed" /\ phase' = "renamed"
          /\ current' = "member3" /\ UNCHANGED <<claim, request, opened>>
Sync == /\ phase = "renamed" /\ phase' = "switched"
        /\ UNCHANGED <<current, claim, request, opened>>

\* A crash after rename but before directory sync may lose the new name.
Crash == /\ phase \in {"sealed", "claimed", "renamed", "switched"}
         /\ phase' = "restart"
         /\ current' \in IF phase = "renamed" THEN {current, "absent"} ELSE {current}
         /\ UNCHANGED <<claim, request, opened>>
Recover == /\ phase = "restart" /\ phase' = "done"
           /\ opened' = (request = current)
           /\ UNCHANGED <<request, current, claim>>

Next == Allocate \/ Claim \/ Retry \/ Rename \/ Sync \/ Crash \/ Recover
        \/ (phase = "done" /\ UNCHANGED vars)
DurableSelection == phase = "switched" => current = "member3"
MemberOnly == phase = "done" => (opened <=> (current # "absent" /\ request = "member3"))
ClaimFirst == current = "member3" => claim = "own"
RetryFree == phase = "cleaned" => current = "absent" /\ claim # "own"
=============================================================================
