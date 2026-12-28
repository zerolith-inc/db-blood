------------------------- MODULE LiveArchive --------------------------
EXTENDS Naturals, TLC
\* One owner, one pinned upload, one concurrent commit and checkpoint.
\* Either lose the PUT or verify the pinned cut, carry the two possible
\* selector outcomes into the current generation, and retry after GC.
CONSTANT Fault
VARIABLES phase, local, selected, pinned, proof, lost
vars == <<phase, local, selected, pinned, proof, lost>>
Init == /\ phase = "put" /\ local = 12 /\ selected = 11
        /\ pinned = 12 /\ proof = {11} /\ lost \in BOOLEAN
Advance == /\ local < 14 /\ local' = local + 1
           /\ proof' = IF Fault = "forget" /\ local = 13 THEN {} ELSE proof
           /\ UNCHANGED <<phase, selected, pinned, lost>>
Prepare == /\ phase = "put" /\ phase' = IF lost THEN "done" ELSE "prepared"
           /\ proof' = IF lost THEN proof ELSE {selected, pinned}
           /\ UNCHANGED <<local, selected, pinned, lost>>
Publish == /\ phase = "prepared" /\ phase' = "done"
           /\ selected' = IF Fault = "follow" THEN local ELSE pinned
           /\ UNCHANGED <<local, pinned, proof, lost>>
Retry == /\ phase = "done" /\ local = 14 /\ phase' = "retried"
         /\ selected' = IF selected \in proof THEN local ELSE selected
         /\ UNCHANGED <<local, pinned, proof, lost>>
Next == Advance \/ Prepare \/ Publish \/ Retry \/ (phase = "retried" /\ UNCHANGED vars)
Boundary == selected = CASE phase = "retried" -> 14
                         [] phase = "done" /\ ~lost -> 12
                         [] OTHER -> 11
Cases == phase # "retried" \/ PrintT(<<"retry", lost, selected>>)
=======================================================================
