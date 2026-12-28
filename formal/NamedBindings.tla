------------------------ MODULE NamedBindings ------------------------
EXTENDS Naturals, TLC
\* One prepared name, two possible plans, two portal slots, two values
\* and one external commit. One explicit transaction at a time.
VARIABLES plan, head, bound, pin, event
vars == <<plan, head, bound, pin, event>>
Names == {"a", "b"}
Vacant == <<0,0,0>>
Free == [p \in Names |-> Vacant]
Empty == [p \in Names |-> 0]
Init == /\ plan = 0 /\ head = 1 /\ bound = Free /\ pin = Empty
        /\ event = <<"init", "-">>

Source == /\ plan' \in IF plan = 0 THEN {1,2} ELSE {0}
          /\ event' = <<"source", "-">>
          /\ UNCHANGED <<head, bound, pin>>
CommitElsewhere == /\ head = 1 /\ head' = 2
                   /\ event' = <<"commit", "-">>
                   /\ UNCHANGED <<plan, bound, pin>>
Bind(p,v) == /\ plan # 0 /\ bound[p] = Vacant
             /\ event' = <<"bind", p, v>>
             /\ bound' = [bound EXCEPT ![p] = <<plan,v,head>>]
             /\ pin' = [pin EXCEPT ![p] = head]
             /\ UNCHANGED <<plan,head>>

\* Each SELECT projects a plan-specific literal, its argument and the
\* version of one row. Execute(0) drains it but keeps the name occupied.
Execute(p) ==
    /\ bound[p] # Vacant
    /\ LET row == <<bound[p][1], bound[p][2], pin[p]>>
       IN event' = <<"execute", p, IF pin[p] = 0 THEN <<>> ELSE row>>
    /\ pin' = [pin EXCEPT ![p] = 0]
    /\ UNCHANGED <<plan,head,bound>>
Close(p) == /\ bound[p] # Vacant
            /\ event' = <<"close",p>>
            /\ bound' = [bound EXCEPT ![p] = Vacant]
            /\ pin' = [pin EXCEPT ![p] = 0]
            /\ UNCHANGED <<plan,head>>
End == /\ bound' = Free /\ pin' = Empty
       /\ event' = <<"end", "-">>
       /\ UNCHANGED <<plan,head>>
\* Each plan scans a distinct index. Probe only the local DDL check,
\* leaving catalog changes and transaction failure to the wire tests.
Probe(i) == /\ event' = <<"probe", "-", i, IF \E p \in Names: bound[p][1] = i
                                              THEN "55006" ELSE "free">>
            /\ UNCHANGED <<plan,head,bound,pin>>
Next == \/ Source \/ CommitElsewhere \/ End
        \/ \E i \in {1,2}: Probe(i)
        \/ \E p \in Names: (\E v \in {1,2}: Bind(p,v)) \/ Execute(p) \/ Close(p)
Spec == Init /\ [][Next]_vars
OwnCut == \A p \in Names: pin[p] # 0 => (bound[p] # Vacant /\ pin[p] = bound[p][3])
Independent == [][\A p \in Names:
                    (event'[1] # "end" /\ event'[2] # p) =>
                      UNCHANGED <<bound[p], pin[p]>>]_vars
Released == event[1] = "end" => (bound = Free /\ pin = Empty)
InUse == event[1] = "probe" =>
    (event[4] = "free" <=> event[3] \notin {bound[p][1] : p \in Names})

CanBind == \A p \in Names, v \in {1,2}:
    ENABLED Bind(p,v) <=> (plan # 0 /\ bound[p] = Vacant)
Capture == [][\A p \in Names: (event'[1] = "bind" /\ event'[2] = p) =>
    /\ bound'[p] = <<plan, event'[3], head>>
    /\ pin'[p] = head]_vars
Result == [][\A p \in Names: (event'[1] = "execute" /\ event'[2] = p) =>
    /\ event'[3] = (IF pin[p] = 0 THEN <<>> ELSE bound[p])
    /\ bound'[p] = bound[p] /\ pin'[p] = 0]_vars
Closed == \A p \in Names: event = <<"close",p>> => (bound[p] = Vacant /\ pin[p] = 0)

\* Consecutive replies under a replacement plan. The two distinct cuts
\* force a commit between the Binds, both of which used the old plan.
Cases == [][(plan = 2 /\ event = <<"execute", "a", <<1,1,1>>>>
                      /\ event' = <<"execute", "b", <<1,2,2>>>>)
            => PrintT(<<"named results", event[3], event'[3]>>)]_vars
=======================================================================
