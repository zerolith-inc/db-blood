-------------------------- MODULE Transaction --------------------------
EXTENDS Naturals
\* One writer stages two rows, while a reader scans them one at a time.
\* A reader may have an earlier private write to a third independent row.
VARIABLES writer, pending, committed, own, cut, result
vars == <<writer, pending, committed, own, cut, result>>
Old == <<0, 0>>
New == <<1, 1>>
Init == /\ writer = "open"
        /\ pending = Old
        /\ committed = Old
        /\ own \in {0, 2}
        /\ cut = "idle"
        /\ result = <<>>

Stage == /\ writer = "open"
         /\ writer' = "partial"
         /\ pending' = <<1, 0>>
         /\ UNCHANGED <<committed, own, cut, result>>
Finish == /\ writer = "partial"
          /\ writer' = "ready"
          /\ pending' = New
          /\ UNCHANGED <<committed, own, cut, result>>
Commit == /\ writer = "ready"
          /\ writer' = "committed"
          /\ committed' = pending
          /\ UNCHANGED <<pending, own, cut, result>>
Abort == /\ writer \in {"open", "partial", "ready"}
         /\ writer' = "aborted"
         /\ pending' = Old
         /\ UNCHANGED <<committed, own, cut, result>>

Start == /\ cut = "idle"
         /\ cut' = committed
         /\ UNCHANGED <<writer, pending, committed, own, result>>
ReadFirst == /\ cut # "idle" /\ result = <<>>
             /\ result' = <<cut[1]>>
             /\ UNCHANGED <<writer, pending, committed, own, cut>>
ReadRest == /\ cut # "idle" /\ result = <<cut[1]>>
            /\ result' = <<result[1], cut[2], own>>
            /\ UNCHANGED <<writer, pending, committed, own, cut>>
End == /\ cut # "idle" /\ result = <<cut[1], cut[2], own>>
       /\ result' = <<>> /\ cut' = "idle"
       /\ UNCHANGED <<writer, pending, committed, own>>

Next == Stage \/ Finish \/ Commit \/ Abort \/ Start \/ ReadFirst \/ ReadRest \/ End
Spec == Init /\ [][Next]_vars

AtomicBatch == committed = (IF writer = "committed" THEN New ELSE Old)
FreshStart == [][(cut = "idle" /\ cut' # "idle") => cut' = committed]_vars
StableCut == [][(cut # "idle" /\ cut' # "idle") => cut' = cut]_vars
StatementView == IF cut = "idle" THEN result = <<>>
                 ELSE result \in {<<>>, <<cut[1]>>, <<cut[1], cut[2], own>>}
========================================================================
