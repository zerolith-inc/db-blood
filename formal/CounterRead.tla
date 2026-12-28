------------------------ MODULE CounterRead ------------------------
EXTENDS Integers, Sequences, FiniteSets, TLC
\* A serializable writer at cut zero reads the counter or the entire
\* [counter, limit) range and stages a separate row. Compare validation
\* on retained versions to the full event history. A second snapshot
\* can observe the public value and the still absent private row.
\* Two independent increments, one external publication, one compaction.
VARIABLES scan, log, kept, skip, snapshot, observer, trimmed, result
vars == <<scan, log, kept, skip, snapshot, observer, trimmed, result>>
Init == /\ scan \in BOOLEAN /\ log = <<>> /\ kept = {} /\ skip = {}
        /\ snapshot = -1 /\ observer = "new" /\ trimmed = FALSE /\ result = "open"
Counter == {"own", "update", "delete"}
Own == {i \in DOMAIN log : log[i] = "own"}
Span == IF scan THEN Counter \cup {"neighbor"} ELSE Counter
Relevant(s) == {i \in kept : log[i] \in s}
Publish(event) ==
    /\ IF event = "own" THEN Cardinality(Own) < 2 ELSE Own = DOMAIN log
    /\ log' = Append(log, event)
    /\ kept' = kept \cup {Len(log')}
    /\ skip' = IF event = "own" /\ Relevant(Counter) \subseteq skip
               THEN skip \cup {Len(log')} ELSE skip
    /\ UNCHANGED <<scan, snapshot, observer, trimmed, result>>
Snapshot ==
    /\ observer = "new"
    /\ snapshot' = Len(log) /\ observer' = "active"
    /\ UNCHANGED <<scan, log, kept, skip, trimmed, result>>
Visible == \E i \in skip : i <= snapshot
Finish ==
    /\ observer = "active"
    /\ observer' \in {"abort", "commit"}
    /\ skip' = IF observer' = "commit" /\ Visible THEN {} ELSE skip
    /\ UNCHANGED <<scan, log, kept, snapshot, trimmed, result>>
Compact ==
    /\ ~trimmed /\ trimmed' = TRUE
    /\ kept' = {i \in kept : log[i] \notin Counter \/
                   ~(\E j \in Relevant(Counter) : j > i)}
    /\ UNCHANGED <<scan, log, skip, snapshot, observer, result>>
Validate ==
    /\ Own # {}
    /\ LET mask == IF observer = "active" /\ Visible THEN {} ELSE skip
       IN result' = IF Relevant(Span) \subseteq mask THEN "commit" ELSE "retry"
    /\ UNCHANGED <<scan, log, kept, skip, snapshot, observer, trimmed>>
Next == IF result # "open" THEN UNCHANGED vars ELSE
        Snapshot \/ Finish \/ Compact \/ Validate \/
        (\E event \in Counter \cup {"neighbor", "limit"} : Publish(event))
Spec == Init /\ [][Next]_vars

Foreign == \E i \in DOMAIN log : log[i] \in Span \ {"own"}
Exposed == observer # "abort" /\ \E i \in Own : i <= snapshot
NoLostConflict == result = "commit" => ~Foreign
NoCycle == result = "commit" => ~Exposed
SelfOnly == result = "retry" => Foreign \/ Exposed
Cases ==
    /\ (log = <<"own", "limit">> /\ snapshot = 1 /\ observer = "abort" /\ result = "commit")
       => PrintT("aborted observer")
    /\ (log = <<"own">> /\ snapshot = 1 /\ observer = "active" /\ result = "retry")
       => PrintT("active observer")
    /\ (trimmed /\ kept = {2} /\ log = <<"delete", "own">> /\ result = "retry")
       => PrintT("covered deletion")
    /\ (trimmed /\ kept = {2} /\ log = <<"update", "own">> /\ result = "retry")
       => PrintT("covered update")
    /\ (scan /\ log = <<"own", "neighbor">> /\ result = "retry")
       => PrintT("adjacent change")
    /\ (scan /\ log = <<"own", "limit">> /\ result = "commit")
       => PrintT("exclusive end")
    /\ (log = <<"own", "own">> /\ snapshot = 0 /\ result = "commit")
       => PrintT("earlier snapshot")
    /\ (log = <<"own", "own">> /\ snapshot = 1 /\ observer = "commit" /\ trimmed /\ kept = {2} /\ result = "retry")
       => PrintT("intermediate snapshot")
=====================================================================
