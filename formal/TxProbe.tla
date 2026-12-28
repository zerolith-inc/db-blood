---------------------------- MODULE TxProbe ----------------------------
EXTENDS Naturals, Sequences, TLC

\* One key. A holds its outer update through one savepoint. B's first
\* snapshot is taken on a read, possibly after A has ended. Only B can
\* wait, and only on A. This bound excludes deadlocks and write skew.
VARIABLES level, scope, finish, request, history, phase, reads, committed, cut
choices == <<level, scope, finish, request>>
vars == <<choices, history, phase, reads, committed, cut>>
Private == IF scope = "rewind" THEN 11 ELSE 13
Fixed == level \in {"repeatable read", "serializable"}

Init ==
    /\ level \in {"read uncommitted", "read committed", "repeatable read", "serializable"}
    /\ scope \in {"rewind", "release"}
    /\ finish \in {"commit", "abort"}
    /\ request \in {"lock", "increment"}
    /\ history = << <<"beginA", "BEGIN">>, <<"beginB", "BEGIN">>,
                    <<"outer", 11>>, <<"save", "SAVEPOINT">>, <<"inner", 13>>,
                    <<"own", 13>> >>
    /\ phase = 1 /\ reads = 0 /\ committed = 10 /\ cut = 0

Savepoint ==
    /\ phase = 1
    /\ history' = history \o
        << <<scope, IF scope = "rewind" THEN "ROLLBACK" ELSE "RELEASE">>, <<"own", Private>> >>
    /\ phase' = 2
    /\ UNCHANGED <<reads, committed, cut>>

Read ==
    /\ reads < 2 /\ (reads = 0 \/ phase >= 2)
    /\ cut' = IF Fixed /\ reads > 0 THEN cut ELSE committed
    /\ history' = Append(history, <<"read", cut'>>)
    /\ reads' = reads + 1
    /\ UNCHANGED <<phase, committed>>

Resolve ==
    /\ phase = 2
    /\ LET edge == IF reads = 2 THEN << <<"wait", "B->A">> >> ELSE <<>>
       IN history' = Append(history \o edge, <<finish, IF finish = "commit" THEN "COMMIT" ELSE "ROLLBACK">>)
    /\ committed' = IF finish = "commit" THEN Private ELSE committed
    /\ phase' = 3
    /\ UNCHANGED <<reads, cut>>

Recheck ==
    /\ phase = 3 /\ reads = 2
    /\ LET conflict == Fixed /\ cut # committed
           next == IF request = "increment" /\ ~conflict THEN committed + 4 ELSE committed
           result == IF request = "lock" /\ committed # 10 THEN "empty" ELSE next
       IN history' = history \o
          << <<request, IF conflict THEN "40001" ELSE result>>,
             <<"after", IF conflict THEN "25P02" ELSE next>>,
             <<"endB", IF conflict THEN "ROLLBACK" ELSE "COMMIT">>,
             <<"observer", next>> >>
    /\ phase' = 4
    /\ UNCHANGED <<reads, committed, cut>>

Next == UNCHANGED choices /\
        (Savepoint \/ Read \/ Resolve \/ Recheck \/ (phase = 4 /\ UNCHANGED vars))

\* The complete finite trace language, including returns, not just SQL inputs.
Cases == phase # 4 \/ PrintT(<<level, history>>)
=========================================================================
