----------------------- MODULE SavepointWaiters -----------------------
EXTENDS Naturals, Sequences, TLC

\* One READ COMMITTED row. A has staged 10 -> 11 inside a savepoint.
\* After RELEASE, B waits on A's top XID. C either queues behind B or
\* makes a fresh NOWAIT probe after ROLLBACK TO an enclosing savepoint.
\* If C queued first, D probes the restored row and releases it immediately.
VARIABLES rewound, a, b, c, queue, xidWait, row, oldB, oldC
vars == <<rewound, a, b, c, queue, xidWait, row, oldB, oldC>>
Ends == {"commit", "abort"}
Init == /\ rewound = FALSE /\ a = "inner" /\ b = "new" /\ c = "new"
        /\ queue = <<>> /\ xidWait = FALSE
        /\ row = 10 /\ oldB = 0 /\ oldC = 0

Release == /\ a = "inner" /\ a' = "released"
           /\ UNCHANGED <<rewound, b, c, queue, xidWait, row, oldB, oldC>>
WaitB == /\ a = "released" /\ b = "new"
         /\ b' = "waiting" /\ xidWait' = TRUE /\ queue' = Append(queue, "B")
         /\ UNCHANGED <<rewound, a, c, row, oldB, oldC>>
SecondRequest == a = "released" /\ b = "waiting" /\ c = "new"
WaitC == /\ SecondRequest
         /\ c' = "queued" /\ queue' = Append(queue, "C")
         /\ UNCHANGED <<rewound, a, b, xidWait, row, oldB, oldC>>

\* The restored row is free. B's outstanding XID wait is independent.
RollbackTo == /\ a = "released" /\ b = "waiting" /\ c \in {"new", "queued"}
              /\ a' = "rewound" /\ rewound' = TRUE
              /\ queue' = IF c = "new" THEN <<>> ELSE queue
              /\ UNCHANGED <<b, c, xidWait, row, oldB, oldC>>
RowFree == a \notin {"inner", "released"} /\ b # "writing"
CanLock(w) == RowFree /\ (IF queue = <<>> THEN TRUE ELSE Head(queue) = w)
FreshProbe == /\ a = "rewound" /\ c = "queued" /\ RowFree
              /\ c' = "probed"
              /\ UNCHANGED <<rewound, a, b, queue, xidWait, row, oldB, oldC>>
Probe == /\ a = "rewound" /\ c = "new" /\ CanLock("C")
         /\ c' = "nowait" /\ oldC' = row
         /\ UNCHANGED <<rewound, a, b, queue, xidWait, row, oldB>>

FinishA == /\ IF a = "released" THEN c = "queued" ELSE a = "rewound" /\ c \in {"probed", "nowait"}
           /\ a' \in Ends /\ xidWait' = FALSE
           /\ row' = IF a' = "commit" /\ a = "released" THEN 11 ELSE row
           /\ queue' = queue
           /\ UNCHANGED <<rewound, b, c, oldB, oldC>>

\* Either writer may retry first. B holds the row through its own end.
ResumeB == /\ b = "waiting" /\ ~xidWait /\ CanLock("B")
           /\ b' = "writing" /\ oldB' = row
           /\ queue' = IF queue = <<>> THEN <<>> ELSE Tail(queue)
           /\ UNCHANGED <<rewound, a, c, xidWait, row, oldC>>
FinishB == /\ b = "writing" /\ b' \in Ends
           /\ row' = IF b' = "commit" THEN oldB + (IF c = "nowait" THEN 1 ELSE 2) ELSE row
           /\ UNCHANGED <<rewound, a, c, queue, xidWait, oldB, oldC>>
RetryC == /\ c \in {"queued", "probed"} /\ a \in Ends /\ ~CanLock("C")
          /\ c' = "blocked"
          /\ UNCHANGED <<rewound, a, b, queue, xidWait, row, oldB, oldC>>
ResumeC == /\ c \in {"queued", "probed", "blocked"} /\ CanLock("C")
           /\ c' = "done" /\ oldC' = row /\ row' = row + 4 /\ queue' = <<>>
           /\ UNCHANGED <<rewound, a, b, xidWait, oldB>>

Done == b \in Ends /\ c \in {"done", "nowait"}
Next == Release \/ WaitB \/ WaitC \/ RollbackTo \/ FreshProbe \/ Probe \/ FinishA
        \/ ResumeB \/ FinishB \/ RetryC \/ ResumeC \/ (Done /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars

XidLifetime == a = "rewound" => b = "waiting"
QueueOrder == c = "done" => b \in Ends
AfterA == IF a = "commit" /\ ~rewound THEN 11 ELSE 10
AfterB == IF b = "commit" THEN AfterA + (IF c = "nowait" THEN 1 ELSE 2) ELSE AfterA
SurvivingRow == /\ b \in {"writing", "commit", "abort"} => oldB = AfterA
                /\ c = "nowait" => oldC = 10
                /\ c = "done" => oldC = AfterB
                /\ row = (IF c = "done" THEN AfterB + 4 ELSE AfterB)

\* check.sh fixes the first retry and terminal observations independently.
Cases == /\ (c = "blocked" /\ b = "waiting") => PrintT(<<"retry", a, rewound>>)
         /\ Done => PrintT(<<c, a, b, oldB, oldC, row, rewound>>)
========================================================================
