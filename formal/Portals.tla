----------------------------- MODULE Portals -----------------------------
EXTENDS Naturals
\* Two named SELECT portals in an explicit transaction. One savepoint level.
\* Only successful requests. Sync/error recovery is modeled in Extended.
VARIABLES scope, owner, pos, event
vars == <<scope, owner, pos, event>>
Names == {"a", "b"}
Rows == 3
Absent == 2
Blank == [p \in Names |-> Absent]
Zero == [p \in Names |-> 0]
Mark(k) == <<k, "", 0, 0, "">>
Init == /\ scope = 0 /\ owner = Blank /\ pos = Zero /\ event = Mark("start")

Bind(p) == /\ owner[p] = Absent
           /\ owner' = [owner EXCEPT ![p] = scope]
           /\ event' = <<"bind", p, 0, 0, "">>
           /\ UNCHANGED <<scope, pos>>

Close(p) == /\ owner[p] # Absent
            /\ owner' = [owner EXCEPT ![p] = Absent]
            /\ pos' = [pos EXCEPT ![p] = 0]
            /\ event' = <<"close", p, 0, 0, "">>
            /\ UNCHANGED scope

Fetch(p, n) ==
    LET left == Rows - pos[p]
        capped == n # 0 /\ n <= left
        sent == IF capped THEN n ELSE left
    IN /\ owner[p] # Absent
       /\ pos' = [pos EXCEPT ![p] = @ + sent]
       /\ event' = <<"fetch", p, n, sent, IF capped THEN "suspended" ELSE "complete">>
       /\ UNCHANGED <<scope, owner>>

Save == /\ scope = 0 /\ scope' = 1 /\ event' = Mark("save")
        /\ UNCHANGED <<owner, pos>>
RollBackTo == /\ scope = 1 /\ event' = Mark("undo")
              /\ owner' = [p \in Names |-> IF owner[p] = 1 THEN Absent ELSE owner[p]]
              /\ pos' = [p \in Names |-> IF owner[p] = 1 THEN 0 ELSE pos[p]]
              /\ UNCHANGED scope
Release == /\ scope = 1 /\ scope' = 0 /\ event' = Mark("release")
           /\ owner' = [p \in Names |-> IF owner[p] = 1 THEN 0 ELSE owner[p]]
           /\ UNCHANGED pos
Finish == /\ event' = Mark("finish")
          /\ scope' = 0 /\ owner' = Blank /\ pos' = Zero
Sync == /\ event' = Mark("sync") /\ UNCHANGED <<scope, owner, pos>>

Next == \/ Save \/ RollBackTo \/ Release \/ Finish \/ Sync
        \/ \E p \in Names : Bind(p) \/ Close(p) \/ (\E n \in 0..4 : Fetch(p, n))
Spec == Init /\ [][Next]_vars

Valid == \A p \in Names :
         /\ pos[p] \in 0..Rows
         /\ owner[p] \in ({Absent} \cup (0..scope))
         /\ owner[p] = Absent => pos[p] = 0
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
