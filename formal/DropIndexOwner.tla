------------------------- MODULE DropIndexOwner -------------------------
EXTENDS TLC

\* One name and two tables at READ COMMITTED. A holds t and is moving ix
\* to u. B has requested t for DROP INDEX. C can already be reading u.
\* held is B's set of AccessExclusive grants, not C's AccessShare.
VARIABLES owner, target, held, reader, phase
vars == <<owner, target, held, reader, phase>>

Init == /\ owner = "t" /\ target = "t" /\ held = {}
        /\ reader \in BOOLEAN /\ phase = "waiting for A"

FinishA == /\ phase = "waiting for A"
           /\ owner' \in {"t", "u"}  \* rollback or commit
           /\ phase' = "retry"
           /\ UNCHANGED <<target, held, reader>>

Grant == /\ phase = "retry" /\ ~(target = "u" /\ reader)
         /\ held' = held \cup {target}
         /\ phase' = "lookup"
         /\ UNCHANGED <<owner, target, reader>>

Recheck == /\ phase = "lookup"
           /\ IF target = owner
                 THEN /\ phase' = "dropped" /\ UNCHANGED <<target, held>>
                 ELSE /\ phase' = "retry" /\ target' = owner
                      /\ held' = held \ {target}
           /\ UNCHANGED <<owner, reader>>

FinishC == /\ phase = "retry" /\ target = "u" /\ reader
           /\ reader' = FALSE
           /\ UNCHANGED <<owner, target, held, phase>>

Next == FinishA \/ Grant \/ Recheck \/ FinishC \/ (phase = "dropped" /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars

ReleaseOld == phase = "retry" => held = {}
WaitForReader == reader => "u" \notin held
LockOwner == phase = "dropped" => held = {owner}
Cases == /\ (phase = "retry" /\ target = "u" /\ reader) => PrintT(<<"wait", target>>)
         /\ phase = "dropped" => PrintT(<<"drop", owner, reader>>)
=========================================================================
