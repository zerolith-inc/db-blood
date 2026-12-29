----------------------- MODULE SavepointScopes -----------------------
EXTENDS Naturals, Sequences, TLC
\* One explicit transaction with up to two same-name savepoints, one
\* two-valued row and a setting with session and local forms. Compare
\* snapshot restoration with a stack of independently updated workspaces.
VARIABLES saved, current, levels, failed
vars == <<saved, current, levels, failed>>
Initial == [row |-> 0, session |-> 0, visible |-> 0]
Init == /\ saved = <<>> /\ current = Initial
        /\ levels = <<Initial>> /\ failed = FALSE

Save == /\ ~failed /\ Len(saved) < 2
        /\ saved' = Append(saved, current)
        /\ levels' = Append(levels, levels[Len(levels)])
        /\ UNCHANGED <<current, failed>>
Edit(s, v) == { [s EXCEPT !.row = v], [s EXCEPT !.visible = v],
                [s EXCEPT !.visible = v, !.session = v] }
Change == /\ ~failed
          /\ \E v \in 0..1 : current' \in Edit(current,v)
          /\ levels' = [levels EXCEPT ![Len(levels)] = current']
          /\ UNCHANGED <<saved, failed>>
Release == /\ ~failed /\ saved # <<>>
           /\ saved' = SubSeq(saved, 1, Len(saved)-1)
           /\ levels' = Append(SubSeq(levels, 1, Len(levels)-2), levels[Len(levels)])
           /\ UNCHANGED <<current, failed>>
Restore == /\ current' = IF saved = <<>> THEN Initial ELSE saved[Len(saved)]
           /\ levels' = [levels EXCEPT ![Len(levels)] =
                            IF Len(levels) = 1 THEN Initial ELSE levels[Len(levels)-1]]
           /\ UNCHANGED saved
Error == ~failed /\ Restore /\ failed' = TRUE
RollbackTo == saved # <<>> /\ Restore /\ failed' = FALSE
Next == Save \/ Release \/ Change \/ Error \/ RollbackTo \/ (failed /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars
Boundaries == /\ Append(saved, current) = levels
              /\ failed => current = IF saved = <<>> THEN Initial ELSE saved[Len(saved)]
Witness == (failed /\ Len(saved) = 2 /\ current.row = 1 /\ current.visible # current.session)
           => PrintT("failed inner scope with outer local setting")
========================================================================
