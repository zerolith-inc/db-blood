--------------------------- MODULE MemberStart ---------------------------
\* One member (3) under an exclusive lock. A missing selector is distinct
\* from a selected empty local WAL, even with identical database IDs.
VARIABLES phase, current, request, opened
vars == <<phase, current, request, opened>>

Init == /\ phase = "sealed" /\ current = "absent"
        /\ request \in {"local", "member1", "member3"}
        /\ opened = FALSE

Rename == /\ phase = "sealed" /\ phase' = "renamed"
          /\ current' = "member3" /\ UNCHANGED <<request, opened>>
Sync == /\ phase = "renamed" /\ phase' = "switched"
        /\ UNCHANGED <<current, request, opened>>

\* A crash after rename but before directory sync may lose the new name.
Crash == /\ phase \in {"sealed", "renamed", "switched"}
         /\ phase' = "restart"
         /\ current' \in IF phase = "renamed" THEN {current, "absent"} ELSE {current}
         /\ UNCHANGED <<request, opened>>
Recover == /\ phase = "restart" /\ phase' = "done"
           /\ opened' = (request = current)
           /\ UNCHANGED <<request, current>>

Next == Rename \/ Sync \/ Crash \/ Recover \/ (phase = "done" /\ UNCHANGED vars)
DurableSelection == phase = "switched" => current = "member3"
MemberOnly == phase = "done" => (opened <=> (current # "absent" /\ request = "member3"))
=============================================================================
