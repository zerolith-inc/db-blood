------------------------ MODULE WorkReservation ------------------------
EXTENDS Naturals, TLC
\* Two sessions on one account. Session 1 can pause after a second
\* mutation, then retry or roll back to its first. Unknown is terminal
\* for this engine instance. Recovery is outside this model.
VARIABLES phase, count, reserved, spent, limit
vars == <<phase, count, reserved, spent, limit>>
Sessions == {1, 2}
Zero == <<0, 0>>
Add(x,y) == <<x[1]+y[1], x[2]+y[2]>>
Sub(x,y) == <<x[1]-y[1], x[2]-y[2]>>
Fits(x) == x[1] <= limit[1] /\ x[2] <= limit[2]
Delta(i) == IF i = 1 /\ count[i] = 0 THEN <<1,1>> ELSE <<1,2>>
Init == /\ phase = <<"open","open">> /\ count = <<0,0>>
        /\ reserved = Zero /\ spent = Zero
        /\ limit \in (0..3) \X (0..5)
Reserve(i) ==
    /\ phase[i] = "open" /\ count[i] < 3-i
    /\ Fits(Add(Add(spent,reserved),Delta(i)))
    /\ count' = [count EXCEPT ![i] = @ + 1]
    /\ reserved' = Add(reserved,Delta(i))
    /\ UNCHANGED <<phase,spent>>
Rewind ==
    /\ phase[1] = "open" /\ count[1] = 2
    /\ count' = [count EXCEPT ![1] = 1]
    /\ reserved' = Sub(reserved,<<1,2>>)
    /\ UNCHANGED <<phase,spent>>
Finish(i,outcome) ==
    /\ phase[i] = "open"
    /\ phase' = [phase EXCEPT ![i] = outcome]
    /\ LET charge == <<count[i], IF count[i] = 2 THEN 3 ELSE count[i]*i>>
       IN /\ reserved' = IF outcome = "unknown" THEN reserved ELSE Sub(reserved,charge)
          /\ spent' = IF outcome = "commit" THEN Add(spent,charge) ELSE spent
    /\ UNCHANGED count
Next == /\ UNCHANGED limit
        /\ (Rewind \/ (\E i \in Sessions : Reserve(i) \/
              (\E outcome \in {"rollback","commit","unknown"} : Finish(i,outcome)))
            \/ (("open" \notin {phase[1],phase[2]}) /\ UNCHANGED vars))
Spec == Init /\ [][Next]_vars

\* Independent ledger reconstructed from the surviving per-session prefix.
Total(p) ==
    LET a == IF phase[1] \in p THEN count[1] ELSE 0
        b == IF phase[2] \in p THEN count[2] ELSE 0
    IN <<a+b, <<0,1,3>>[a+1] + 2*b>>
Conservation == /\ reserved = Total({"open","unknown"})
                /\ spent = Total({"commit"})
                /\ Fits(Total({"open","unknown","commit"}))
BothReserved ==
    (phase = <<"open","open">> /\ count = <<2,1>> /\ reserved = limit /\ limit = <<3,5>>)
        => PrintT("both sessions at capacity")
=========================================================================
