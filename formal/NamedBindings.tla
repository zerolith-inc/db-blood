------------------------ MODULE NamedBindings ------------------------
EXTENDS Naturals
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
Bind(p) == /\ plan # 0 /\ bound[p] = Vacant
           /\ \E v \in {1,2}: bound' = [bound EXCEPT ![p] = <<plan,v,head>>]
           /\ pin' = [pin EXCEPT ![p] = head]
           /\ event' = <<"bind", p>>
           /\ UNCHANGED <<plan,head>>
Drop(p) == /\ bound[p] # Vacant
           /\ event' \in {<<"execute",p>>, <<"close",p>>}
           /\ bound' = IF event'[1] = "close" THEN [bound EXCEPT ![p] = Vacant] ELSE bound
           /\ pin' = [pin EXCEPT ![p] = 0]
           /\ UNCHANGED <<plan,head>>
End == /\ bound' = Free /\ pin' = Empty
       /\ event' = <<"end", "-">>
       /\ UNCHANGED <<plan,head>>
Next == Source \/ CommitElsewhere \/ End \/ \E p \in Names: Bind(p) \/ Drop(p)
Spec == Init /\ [][Next]_vars
OwnCut == \A p \in Names: pin[p] # 0 => (bound[p] # Vacant /\ pin[p] = bound[p][3])
Independent == [][\A p \in Names:
                    (event'[1] # "end" /\ event'[2] # p) =>
                      UNCHANGED <<bound[p], pin[p]>>]_vars
Released == event[1] = "end" => (bound = Free /\ pin = Empty)
=======================================================================
