--------------------------- MODULE Outcome ---------------------------
\* One tracked transaction, observed after RETURNING. Publication sets
\* both row and marker. Old restore points and expired evidence differ.
VARIABLES decision, evidence, row, reply, lookup, tick
vars == <<decision, evidence, row, reply, lookup, tick>>
Init == /\ decision = "open" /\ evidence = "open" /\ row = 0
        /\ reply = FALSE /\ lookup = "none" /\ tick = FALSE

Decide(d) == /\ decision = "open" /\ evidence = "open"
             /\ decision' = d /\ evidence' = d
             /\ row' = IF d = "committed" THEN 1 ELSE 0
             /\ reply' \in BOOLEAN
             /\ UNCHANGED <<lookup, tick>>
Forget == /\ evidence \in {"committed", "aborted"}
          /\ evidence' = "missing"
          /\ UNCHANGED <<decision, row, reply, lookup, tick>>
RestoreOlder == /\ evidence # "missing"
                /\ evidence' = "missing" /\ row' = 0
                /\ UNCHANGED <<decision, reply, lookup, tick>>
Query == /\ tick' = ~tick
         /\ lookup' = CASE evidence = "open" -> "pending"
                         [] evidence = "missing" -> "unknown"
                         [] OTHER -> evidence
         /\ UNCHANGED <<decision, evidence, row, reply>>
Next == Decide("committed") \/ Decide("aborted") \/ Forget \/ RestoreOlder \/ Query
Spec == Init /\ [][Next]_vars

Reports == [][(tick' # tick) =>
             (/\ (lookup' = "unknown" <=> evidence = "missing")
              /\ (lookup' = "pending" <=> evidence = "open")
              /\ (lookup' = "committed" => row = 1 /\ decision = "committed")
              /\ (lookup' = "aborted" => decision = "aborted"))]_vars
Evidence == /\ (evidence # "missing" => evidence = decision)
            /\ (evidence = "committed" => row = 1)
            /\ (row = 1 => decision = "committed")
======================================================================
