----------------------------- MODULE Portals -----------------------------
EXTENDS Naturals
\* Two named SELECT portals in an explicit transaction. One savepoint level.
\* A parent fetch error is followed by ROLLBACK TO. Extended models Sync
\* and discard. Retry and DDL probes only observe recovered portal state.
VARIABLES scope, owner, pos, failed, event
vars == <<scope, owner, pos, failed, event>>
Names == {"a", "b"}
Rows == 3
Absent == 2
Blank == [p \in Names |-> Absent]
Zero == [p \in Names |-> 0]
Mark(k) == <<k, "", 0, 0, "">>
Init == /\ scope = 0 /\ owner = Blank /\ pos = Zero /\ failed = {} /\ event = Mark("start")

Bind(p) == /\ owner[p] = Absent
           /\ owner' = [owner EXCEPT ![p] = scope]
           /\ event' = <<"bind", p, 0, 0, "">>
           /\ UNCHANGED <<scope, pos, failed>>

Close(p) == /\ owner[p] # Absent
            /\ owner' = [owner EXCEPT ![p] = Absent]
            /\ pos' = [pos EXCEPT ![p] = 0]
            /\ event' = <<"close", p, 0, 0, "">>
            /\ failed' = failed \ {p}
            /\ UNCHANGED scope

Fetch(p, n) ==
    LET left == Rows - pos[p]
        capped == n # 0 /\ n <= left
        sent == IF capped THEN n ELSE left
    IN /\ owner[p] # Absent /\ p \notin failed
       /\ pos' = [pos EXCEPT ![p] = @ + sent]
       /\ event' = <<"fetch", p, n, sent, IF capped THEN "suspended" ELSE "complete">>
       /\ UNCHANGED <<scope, owner, failed>>

Save == /\ scope = 0 /\ scope' = 1 /\ event' = Mark("save")
        /\ UNCHANGED <<owner, pos, failed>>
RollBackTo == /\ scope = 1 /\ event' = Mark("undo")
              /\ owner' = [p \in Names |-> IF owner[p] = 1 THEN Absent ELSE owner[p]]
              /\ pos' = [p \in Names |-> IF owner[p] = 1 THEN 0 ELSE pos[p]]
              /\ UNCHANGED <<scope, failed>>
Release == /\ scope = 1 /\ scope' = 0 /\ event' = Mark("release")
           /\ owner' = [p \in Names |-> IF owner[p] = 1 THEN 0 ELSE owner[p]]
           /\ UNCHANGED <<pos, failed>>
Finish == /\ event' = Mark("finish")
          /\ scope' = 0 /\ owner' = Blank /\ pos' = Zero /\ failed' = {}
Sync == /\ event' = Mark("sync") /\ UNCHANGED <<scope, owner, pos, failed>>

Failure(p) == /\ scope = 1 /\ owner[p] = 0 /\ pos[p] < Rows /\ p \notin failed
              /\ failed' = failed \cup {p}
              /\ event' = <<"fail", p, 0, 0, "22023">>
              /\ UNCHANGED <<scope, owner, pos>>
Retry(p) == /\ p \in failed /\ event' = <<"retry", p, 0, 0, "55000">>
            /\ UNCHANGED <<scope, owner, pos, failed>>
DDL == /\ event' = Mark(IF \E p \in Names \ failed : owner[p] # Absent
                        THEN "55006" ELSE "free")
       /\ UNCHANGED <<scope, owner, pos, failed>>

Next == IF event[1] = "fail" THEN RollBackTo ELSE
        \/ Save \/ RollBackTo \/ Release \/ Finish \/ Sync \/ DDL
        \/ \E p \in Names : Failure(p) \/ Retry(p)
        \/ \E p \in Names : Bind(p) \/ Close(p) \/ (\E n \in 0..4 : Fetch(p, n))
Spec == Init /\ [][Next]_vars

Valid == \A p \in Names :
         /\ pos[p] \in 0..Rows
         /\ owner[p] \in ({Absent} \cup (0..scope))
         /\ owner[p] = Absent => pos[p] = 0
ScanUse == event[1] \in {"55006", "free"} =>
    (event[1] = "free" <=> \A p \in Names : owner[p] = Absent \/ p \in failed)
FailedPortal == [][\A p \in Names :
    /\ (event'[1] = "fail" /\ event'[2] = p => p \in failed' /\ owner'[p] = 0)
    /\ (p \in failed /\ owner'[p] # Absent => p \in failed')
    /\ (event'[1] = "retry" /\ event'[2] = p => event'[5] = "55000")
    /\ (event'[1] = "fetch" /\ event'[2] = p => p \notin failed)]_vars
Movement == [][\A p \in Names :
    /\ (owner[p] # Absent /\ owner'[p] # Absent /\ event'[2] # p => pos'[p] = pos[p])
    /\ (event'[1] = "fetch" /\ event'[2] = p =>
        /\ owner[p] # Absent /\ owner' = owner
        /\ pos'[p] = pos[p] + event'[4]
        /\ (event'[3] # 0 => event'[4] <= event'[3])
        /\ (event'[5] = "suspended" <=> event'[3] # 0 /\ event'[4] = event'[3])
        /\ (event'[5] = "complete" => pos'[p] = Rows))]_vars
Lifetime == [][\A p \in Names :
    /\ (event'[1] = "undo" => (owner'[p] # Absent <=> owner[p] = 0))
    /\ (event'[1] = "release" => (owner'[p] # Absent <=> owner[p] # Absent))
    /\ (event'[1] = "finish" => owner'[p] = Absent)
    /\ (event'[1] = "sync" => owner'[p] = owner[p])]_vars
=========================================================================
