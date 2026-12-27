--------------------------- MODULE ForkOrder ---------------------------
\* Two present rows, one parent transaction and a default (head) fork.
\* An empty tuple means no request, no published child or no local edit.
VARIABLES writer, pending, parent, requested, cut, edit
vars == <<writer, pending, parent, requested, cut, edit>>
Old == <<10, 20>>
New == <<11, 21>>
Deleted == 0

Init == /\ writer = "open" /\ pending = Old /\ parent = Old
        /\ requested = <<>> /\ cut = <<>> /\ edit = <<>>

First == /\ writer = "open" /\ writer' = "partial"
         /\ pending' = [pending EXCEPT ![1] = 11]
         /\ UNCHANGED <<parent, requested, cut, edit>>
Second == /\ writer = "partial" /\ writer' = "ready"
          /\ pending' = [pending EXCEPT ![2] = 21]
          /\ UNCHANGED <<parent, requested, cut, edit>>
Commit == /\ writer = "ready" /\ writer' = "published"
          /\ parent' = pending
          /\ UNCHANGED <<pending, requested, cut, edit>>
Ack == /\ writer = "published" /\ writer' = "acknowledged"
       /\ UNCHANGED <<pending, parent, requested, cut, edit>>
Abort == /\ writer \in {"open", "partial", "ready"} /\ writer' = "aborted"
         /\ pending' = parent
         /\ UNCHANGED <<parent, requested, cut, edit>>

\* Retain the head at request time to distinguish capturing it too early.
Request == /\ requested = <<>> /\ requested' = parent
           /\ UNCHANGED <<writer, pending, parent, cut, edit>>
Fork == /\ requested # <<>> /\ cut = <<>>
        /\ cut' = parent
        /\ UNCHANGED <<writer, pending, parent, requested, edit>>
ChildWrite == /\ cut # <<>> /\ edit = <<>>
              /\ edit' \in {1, 2} \X {99, Deleted}
              /\ UNCHANGED <<writer, pending, parent, requested, cut>>
Done == /\ writer \in {"acknowledged", "aborted"} /\ edit # <<>>
        /\ UNCHANGED vars

Next == First \/ Second \/ Commit \/ Ack \/ Abort \/ Request \/ Fork \/ ChildWrite \/ Done
Spec == Init /\ [][Next]_vars

\* A deletion masks its key. An untouched key consults the fork cut.
Read(i) == IF edit # <<>> /\ edit[1] = i THEN edit[2] ELSE cut[i]
Visible == <<Read(1), Read(2)>>

\* Derive expected rows from the transaction phase, independently of pending.
Published == IF writer \in {"published", "acknowledged"} THEN New ELSE Old
ParentRows == /\ parent = Published
              /\ pending = CASE writer = "partial" -> <<11, 20>>
                             [] writer = "ready" -> New
                             [] OTHER -> Published
ChildRows == cut # <<>> =>
             Visible = (IF edit = <<>> THEN cut ELSE [cut EXCEPT ![edit[1]] = edit[2]])
PublicationOrder == [][(cut = <<>> /\ cut' # <<>>) =>
                        /\ cut' = Published /\ Visible' = Published]_vars
FixedCut == [][cut # <<>> =>
                /\ cut' = cut
                /\ (edit' = edit => Visible' = Visible)]_vars
IndependentEdit == [][edit' # edit =>
                        /\ cut # <<>>
                        /\ UNCHANGED <<writer, pending, parent>>]_vars
========================================================================
