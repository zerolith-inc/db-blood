----------------------- MODULE ArchiveLineage ------------------------
EXTENDS Naturals, TLC
\* Two writers start at 2. A prepares publication of 3 while B retains
\* its restore of 2. Either then checkpoints and collects its original WAL.
CONSTANT Fault
VARIABLES phase, selected, proof, writer, published
vars == <<phase, selected, proof, writer, published>>
Init == /\ phase = "start" /\ selected = 2 /\ proof = {2}
        /\ writer \in {"A", "B"} /\ published = FALSE
Prepare == /\ phase = "start" /\ phase' = "prepared"
           /\ proof' = IF Fault = "forget" THEN {3} ELSE {2, 3}
           /\ UNCHANGED <<selected, writer, published>>
Switch == /\ phase = "prepared" /\ phase' = "restart"
          /\ selected' \in {2, 3}
          /\ UNCHANGED <<proof, writer, published>>
Checkpoint == /\ phase = "restart" /\ phase' = "gc"
              /\ proof' = IF writer = "A" THEN proof ELSE {2}
              /\ UNCHANGED <<selected, writer, published>>
\* Both present the current token and a higher generation and position.
Publish == /\ phase = "gc" /\ phase' = "done"
           /\ published' = (Fault = "position" \/ selected \in proof)
           /\ UNCHANGED <<selected, proof, writer>>
Next == IF phase = "done" THEN UNCHANGED vars ELSE Prepare \/ Switch \/ Checkpoint \/ Publish
ExtendsSelection == phase = "done" => (published = (selected = 2 \/ writer = "A"))
Cases == phase # "done" \/ PrintT(<<"lineage", writer, selected, published>>)
=======================================================================
