---------------------------- MODULE Budget ----------------------------
EXTENDS Naturals, FiniteSets
\* A common budget for two transactions. Both request one row, with
\* different byte costs. Try contention on each dimension separately.
VARIABLES held, committed, spentRows, spentBytes, live, rowLimit, byteLimit
vars == <<held, committed, spentRows, spentBytes, live, rowLimit, byteLimit>>
Tx == {1, 2}
Bytes(S) == (IF 1 \in S THEN 1 ELSE 0) + (IF 2 \in S THEN 2 ELSE 0)
Init == /\ held = {} /\ committed = {} /\ spentRows = 0 /\ spentBytes = 0
        /\ live = TRUE /\ rowLimit \in 0..2 /\ byteLimit \in 0..3
Reserve(i) ==
    /\ live /\ i \notin (held \cup committed)
    /\ spentRows + Cardinality(held) + 1 <= rowLimit
    /\ spentBytes + Bytes(held) + i <= byteLimit
    /\ held' = held \cup {i}
    /\ UNCHANGED <<committed, spentRows, spentBytes, live>>
Release(i) == /\ i \in held /\ held' = held \ {i}
              /\ UNCHANGED <<committed, spentRows, spentBytes, live>>
Commit(i) == /\ live /\ i \in held
             /\ held' = held \ {i} /\ committed' = committed \cup {i}
             /\ spentRows' = spentRows + 1 /\ spentBytes' = spentBytes + i
             /\ UNCHANGED live
Expire == /\ live /\ live' = FALSE
          /\ UNCHANGED <<held, committed, spentRows, spentBytes>>
Next == /\ UNCHANGED <<rowLimit, byteLimit>>
        /\ (Expire \/ (\E i \in Tx : Reserve(i) \/ Release(i) \/ Commit(i))
            \/ (held = {} /\ ~live /\ UNCHANGED vars))
Spec == Init /\ [][Next]_vars

Accounting == /\ held \cap committed = {}
              /\ spentRows = Cardinality(committed) /\ spentBytes = Bytes(committed)
              /\ Cardinality(held \cup committed) <= rowLimit
              /\ Bytes(held \cup committed) <= byteLimit
NoFalseRefusal == \A i \in Tx :
    LET active == held \cup committed IN
    /\ (live /\ i \notin active /\ Cardinality(active \cup {i}) <= rowLimit
        /\ Bytes(active \cup {i}) <= byteLimit => ENABLED Reserve(i))
    /\ (i \in held => ENABLED Release(i))
    /\ (live /\ i \in held => ENABLED Commit(i))
Fence == [][~live => committed' = committed /\ held' \subseteq held]_vars
=========================================================================
