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

\* A switched to 3. Both write 40, rotate at 5 and discard the old
\* value. A publishes 5. Compare with and without a retry before 6.
\* Distinct tuples stand for distinct content digests.
Root(v) == IF Fault = "image" THEN <<40>> ELSE <<v, 40>>
Candidate == Root(IF writer = "A" THEN 30 ELSE 99)
Converge == /\ phase = "gc" /\ selected = 3
            /\ phase' \in {"retry", "append"} /\ selected' = 5
            /\ UNCHANGED <<proof, writer, published>>
Retry == /\ phase = "retry" /\ phase' = "retried"
         /\ published' = (Candidate = Root(30))
         /\ UNCHANGED <<proof, writer, selected>>
Append == /\ phase \in {"append", "retried"}
          /\ phase' = IF phase = "append" THEN "direct" ELSE "afterRetry"
          /\ published' = (Candidate = Root(30))
          /\ UNCHANGED <<proof, writer, selected>>
Next == IF phase \in {"done", "direct", "afterRetry"} THEN UNCHANGED vars
        ELSE Prepare \/ Switch \/ Checkpoint \/ Publish \/ Converge \/ Retry \/ Append
ExtendsSelection ==
    /\ phase = "done" => (published = (selected = 2 \/ writer = "A"))
    /\ phase \in {"retried", "direct", "afterRetry"} => (published = (writer = "A"))
Cases == /\ phase # "done" \/ PrintT(<<"lineage", writer, selected, published>>)
         /\ phase \notin {"retried", "direct", "afterRetry"} \/ PrintT(<<"compact", writer, phase, published>>)
=======================================================================
