--------------------------- MODULE MemberStart ---------------------------
\* One member (3) under an exclusive lock. A missing selector is distinct
\* from a selected empty local WAL, even with identical database IDs.
\* The archive claim names this cluster, not just the database ID.
\* seen is the prefix observed by this attempt before its first local write.
VARIABLES phase, current, claim, seen, wrote, request, opened
vars == <<phase, current, claim, seen, wrote, request, opened>>

Init == /\ phase = "empty" /\ current = "absent"
        /\ claim \in {"free", "foreign"}
        /\ seen = "none" /\ wrote = FALSE
        /\ request \in {"local", "member1", "member3"}
        /\ opened = FALSE

\* Read the prefix before creating any local file. A refusal here has
\* nothing to remove.
Check == /\ phase = "empty" /\ seen' = claim
         /\ phase' = IF claim = "free" THEN "checked" ELSE "refused"
         /\ UNCHANGED <<current, claim, wrote, request, opened>>
\* Another cluster can take the prefix at any point before our claim.
Race == /\ phase \in {"checked", "sealed"} /\ claim = "free" /\ claim' = "foreign"
        /\ UNCHANGED <<phase, current, seen, wrote, request, opened>>

\* Sync every local file before writing to the object store. A full disk or
\* a lost claim removes the new files and leaves the directory empty.
Allocate == /\ phase = "checked" /\ phase' \in {"sealed", "cleaned"}
            /\ wrote' = TRUE
            /\ claim' = claim /\ UNCHANGED <<current, seen, request, opened>>
Claim == /\ phase = "sealed"
         /\ phase' = IF claim = "free" THEN "claimed" ELSE "cleaned"
         /\ claim' = IF claim = "free" THEN "own" ELSE claim
         /\ UNCHANGED <<current, seen, wrote, request, opened>>
Retry == /\ phase \in {"refused", "cleaned"} /\ phase' = "empty"
         /\ seen' = "none" /\ wrote' = FALSE
         /\ UNCHANGED <<current, claim, request, opened>>

Rename == /\ phase = "claimed" /\ phase' = "renamed"
          /\ current' = "member3" /\ UNCHANGED <<claim, seen, wrote, request, opened>>
Sync == /\ phase = "renamed" /\ phase' = "switched"
        /\ UNCHANGED <<current, claim, seen, wrote, request, opened>>

\* A crash after rename but before directory sync may lose the new name.
Crash == /\ phase \in {"checked", "sealed", "claimed", "renamed", "switched"}
         /\ phase' = "restart"
         /\ current' \in IF phase = "renamed" THEN {current, "absent"} ELSE {current}
         /\ UNCHANGED <<claim, seen, wrote, request, opened>>
Recover == /\ phase = "restart" /\ phase' = "done"
           /\ opened' = (request = current)
           /\ UNCHANGED <<request, current, claim, seen, wrote>>

Next == Check \/ Race \/ Allocate \/ Claim \/ Retry \/ Rename \/ Sync \/ Crash \/ Recover
        \/ (phase = "done" /\ UNCHANGED vars)
DurableSelection == phase = "switched" => current = "member3"
MemberOnly == phase = "done" => (opened <=> (current # "absent" /\ request = "member3"))
ClaimFirst == current = "member3" => claim = "own"
RetryFree == phase \in {"refused", "cleaned"} => current = "absent" /\ claim # "own"
CheckFirst == wrote => seen = "free"
=============================================================================
