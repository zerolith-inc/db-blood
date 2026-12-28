-------------------------- MODULE PortalView --------------------------
EXTENDS Naturals
\* One explicit transaction. Up to two commits by another session and
\* two private writes via independent commands, each adding a distinct row.
\* A cut is a pair of prefix lengths. SELECT is unlimited; a drained
\* portal keeps metadata but no longer needs a reader.
VARIABLES head, edits, state, pin, expected, action, reply
vars == <<head, edits, state, pin, expected, action, reply>>
cut == <<head, edits>>
Init == /\ head = 0 /\ edits = 0 /\ state = "absent"
        /\ pin = "none" /\ expected = "none"
        /\ action = "start" /\ reply = "none"

Write == /\ \/ /\ head < 2 /\ head' = head + 1 /\ UNCHANGED edits
             \/ /\ edits < 2 /\ edits' = edits + 1 /\ UNCHANGED head
         /\ action' = "write" /\ reply' = "none"
         /\ UNCHANGED <<state, pin, expected>>
Bind == /\ state' = "bound" /\ pin' = cut /\ expected' = cut
        /\ action' = "bind" /\ reply' = "none"
        /\ UNCHANGED <<head, edits>>
KeepBound == /\ state = "bound" /\ action' \in {"flush", "emptyQuery"}
             /\ reply' = IF action' = "flush" THEN "none" ELSE "EmptyQueryResponse"
             /\ UNCHANGED <<head, edits, state, pin, expected>>
Observe == /\ action' \in {"describe", "sync"}
           /\ reply' = IF action' = "sync" THEN "T"
                        ELSE IF state = "absent" THEN "34000" ELSE "columns"
           /\ UNCHANGED <<head, edits, state, pin, expected>>
Execute == /\ state # "absent" /\ action' = "execute"
           /\ reply' = IF state = "bound" THEN pin ELSE <<0, 0>>
           /\ state' = "drained" /\ pin' = "none"
           /\ UNCHANGED <<head, edits, expected>>
Drop == /\ action' \in {"close", "end"} /\ reply' = "none"
        /\ state' = "absent" /\ pin' = "none" /\ expected' = "none"
        /\ UNCHANGED <<head, edits>>
Next == Write \/ Bind \/ KeepBound \/ Observe \/ Execute \/ Drop
Spec == Init /\ [][Next]_vars
Release == (state = "bound") <=> (pin # "none")
Snapshot == [][action' = "execute" =>
                  reply' = IF state = "bound" THEN expected ELSE <<0, 0>>]_vars
Lifetime == [][/\ (action' = "execute" => state' = "drained")
                /\ (action' \in {"describe", "sync", "flush", "emptyQuery"} => UNCHANGED <<state, pin>>)
                /\ (action' = "describe" /\ state # "absent" => reply' = "columns")
                /\ (action' \in {"close", "end"} => state' = "absent")]_vars
=======================================================================
