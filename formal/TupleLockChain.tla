------------------------ MODULE TupleLockChain ------------------------
EXTENDS Integers, Sequences, FiniteSets, TLC
\* Bounded model of tuple update-chain locking, snapshot retention, and
\* EvalPlanQual / 40001 resolution across PostgreSQL row lock strengths.
\* Bounds: one initial tuple <<1, 1>> filtered by key = 1; writer W applying
\* 1..2 mutations ("nonkey", "key", "delete") and committing or aborting;
\* locker L with level \in {"RC", "RR", "S"} and mode \in {"KeyShare", "Update"};
\* and post-commit follow-up writer W2 testing surviving lock protection.

Levels == {"RC", "RR", "S"}
Modes == {"KeyShare", "Update"}
Ops == {"nonkey", "key", "delete"}

VARIABLES head, staged, wState, wLock, wSteps,
          level, mode, lState, lSnapTaken, lSnapRow, lSnapBeforeCommit, lObserved,
          w2Op, w2Blocked

vars == <<head, staged, wState, wLock, wSteps,
          level, mode, lState, lSnapTaken, lSnapRow, lSnapBeforeCommit, lObserved,
          w2Op, w2Blocked>>

ConflictsWithWrite(m, w) ==
    \/ w = "Update"
    \/ (w = "NoKeyUpdate" /\ m = "Update")

ChainConflicts(m, before, after) ==
    \/ after = <<>>
    \/ before[1] # after[1]
    \/ m = "Update"

MatchesKey1(row) == row # <<>> /\ row[1] = 1

Init ==
    /\ head = <<1, 1>>
    /\ staged = <<1, 1>>
    /\ wState = "idle"
    /\ wLock = "None"
    /\ wSteps = 0
    /\ level \in Levels
    /\ mode \in Modes
    /\ lState = "new"
    /\ lSnapTaken = FALSE
    /\ lSnapRow = <<>>
    /\ lSnapBeforeCommit = FALSE
    /\ lObserved = <<>>
    /\ w2Op = "none"
    /\ w2Blocked = FALSE

TakeLockerSnapshot ==
    /\ lState = "new"
    /\ ~lSnapTaken
    /\ lSnapTaken' = TRUE
    /\ lSnapRow' = head
    /\ lSnapBeforeCommit' = (wState # "committed")
    /\ UNCHANGED <<head, staged, wState, wLock, wSteps, level, mode, lState, lObserved, w2Op, w2Blocked>>

WriterStep(op) ==
    /\ op \in Ops
    /\ wState \in {"idle", "active"}
    /\ wSteps < 2
    /\ staged # <<>>
    /\ ~(lState = "locked" /\
         ((op \in {"key", "delete"}) \/ (op = "nonkey" /\ mode = "Update")))
    /\ LET nextRow == CASE op = "nonkey" -> <<staged[1], 2>>
                        [] op = "key"    -> <<2, staged[2]>>
                        [] op = "delete" -> <<>>
           nextLock == IF op = "nonkey" /\ wLock # "Update" THEN "NoKeyUpdate" ELSE "Update"
       IN /\ wState' = "active"
          /\ wSteps' = wSteps + 1
          /\ staged' = nextRow
          /\ wLock' = nextLock
          /\ UNCHANGED <<head, level, mode, lState, lSnapTaken, lSnapRow, lSnapBeforeCommit, lObserved, w2Op, w2Blocked>>

WriterSkip ==
    /\ wState = "idle"
    /\ wState' = "aborted"
    /\ UNCHANGED <<head, staged, wLock, wSteps, level, mode, lState, lSnapTaken, lSnapRow, lSnapBeforeCommit, lObserved, w2Op, w2Blocked>>

WriterCommit ==
    /\ wState = "active"
    /\ wState' = "committed"
    /\ head' = staged
    /\ wLock' = "None"
    /\ UNCHANGED <<staged, wSteps, level, mode, lState, lSnapTaken, lSnapRow, lSnapBeforeCommit, lObserved, w2Op, w2Blocked>>

WriterAbort ==
    /\ wState = "active"
    /\ wState' = "aborted"
    /\ staged' = head
    /\ wLock' = "None"
    /\ UNCHANGED <<head, wSteps, level, mode, lState, lSnapTaken, lSnapRow, lSnapBeforeCommit, lObserved, w2Op, w2Blocked>>

LockerWait ==
    /\ lState = "new"
    /\ lSnapTaken
    /\ MatchesKey1(lSnapRow)
    /\ wState = "active"
    /\ ConflictsWithWrite(mode, wLock)
    /\ lState' = "waiting"
    /\ UNCHANGED <<head, staged, wState, wLock, wSteps, level, mode, lSnapTaken, lSnapRow, lSnapBeforeCommit, lObserved, w2Op, w2Blocked>>

LockerSkipEmpty ==
    /\ lState = "new"
    /\ lSnapTaken
    /\ ~MatchesKey1(lSnapRow)
    /\ lState' = "done_empty"
    /\ lObserved' = <<>>
    /\ UNCHANGED <<head, staged, wState, wLock, wSteps, level, mode, lSnapTaken, lSnapRow, lSnapBeforeCommit, w2Op, w2Blocked>>

LockerAcquire ==
    /\ lState \in {"new", "waiting"}
    /\ lSnapTaken
    /\ MatchesKey1(lSnapRow)
    /\ ~(wState = "active" /\ ConflictsWithWrite(mode, wLock))
    /\ LET committedChange == (lSnapBeforeCommit /\ wState = "committed")
       IN IF ~committedChange
          THEN /\ lState' = "locked"
               /\ lObserved' = lSnapRow
          ELSE IF ~ChainConflicts(mode, lSnapRow, head)
               THEN /\ lState' = "locked"
                    /\ lObserved' = lSnapRow
               ELSE IF level \in {"RR", "S"}
                    THEN /\ lState' = "aborted_40001"
                         /\ lObserved' = <<>>
                    ELSE IF MatchesKey1(head)
                         THEN /\ lState' = "locked"
                              /\ lObserved' = head
                         ELSE /\ lState' = "done_empty"
                              /\ lObserved' = <<>>
    /\ UNCHANGED <<head, staged, wState, wLock, wSteps, level, mode, lSnapTaken, lSnapRow, lSnapBeforeCommit, w2Op, w2Blocked>>

FollowUpProbe(op) ==
    /\ op \in Ops
    /\ wState = "committed"
    /\ head # <<>>
    /\ lState = "locked"
    /\ w2Op = "none"
    /\ LET reqLock == IF op = "nonkey" THEN "NoKeyUpdate" ELSE "Update"
       IN /\ w2Op' = op
          /\ w2Blocked' = ConflictsWithWrite(mode, reqLock)
    /\ UNCHANGED <<head, staged, wState, wLock, wSteps, level, mode, lState, lSnapTaken, lSnapRow, lSnapBeforeCommit, lObserved>>

LockerFinish ==
    /\ lState = "locked"
    /\ wState \in {"committed", "aborted"}
    /\ (wState # "committed" \/ head = <<>> \/ w2Op # "none")
    /\ lState' = "committed"
    /\ w2Blocked' = FALSE
    /\ UNCHANGED <<head, staged, wState, wLock, wSteps, level, mode, lSnapTaken, lSnapRow, lSnapBeforeCommit, lObserved, w2Op>>

Done ==
    /\ wState \in {"committed", "aborted"}
    /\ lState \in {"committed", "done_empty", "aborted_40001"}

Next ==
    \/ TakeLockerSnapshot
    \/ \E op \in Ops : WriterStep(op)
    \/ WriterSkip \/ WriterCommit \/ WriterAbort
    \/ LockerWait \/ LockerSkipEmpty \/ LockerAcquire
    \/ \E op \in Ops : FollowUpProbe(op)
    \/ LockerFinish
    \/ (Done /\ UNCHANGED vars)

Spec == Init /\ [][Next]_vars

LockExclusion ==
    ~(lState = "locked" /\ wState = "active" /\ ConflictsWithWrite(mode, wLock))

KeyShareSnapshotRetention ==
    (lSnapBeforeCommit /\ mode = "KeyShare" /\ lState \in {"locked", "committed", "done_empty", "aborted_40001"} /\
     (wState # "committed" \/ (head # <<>> /\ head[1] = 1)))
        => (lState \in {"locked", "committed"} /\ lObserved = <<1, 1>>)

ConflictingUpdateResolution ==
    /\ (lSnapBeforeCommit /\ wState = "committed" /\ ChainConflicts(mode, <<1, 1>>, head) /\ level \in {"RR", "S"})
       => lState \notin {"locked", "committed", "done_empty"}
    /\ (lSnapBeforeCommit /\ wState = "committed" /\ mode = "Update" /\ head = <<1, 2>> /\ level = "RC" /\
        lState \in {"locked", "committed", "done_empty", "aborted_40001"})
       => (lState \in {"locked", "committed"} /\ lObserved = <<1, 2>>)
    /\ (lSnapBeforeCommit /\ wState = "committed" /\ (head = <<>> \/ head[1] # 1) /\ level = "RC" /\
        lState \in {"locked", "committed", "done_empty", "aborted_40001"})
       => (lState = "done_empty" /\ lObserved = <<>>)

AbortedWriterRestoresOriginal ==
    (lSnapBeforeCommit /\ wState = "aborted" /\ lState \in {"locked", "committed", "done_empty", "aborted_40001"})
        => (lState \in {"locked", "committed"} /\ lObserved = <<1, 1>>)

TraversedLockProtectsSuccessor ==
    (lState = "locked" /\ mode = "KeyShare" /\ w2Op # "none")
        => (w2Blocked <=> (w2Op \in {"key", "delete"}))

Cases ==
    /\ (Done /\ lSnapBeforeCommit /\ mode = "KeyShare" /\ level \in {"RR", "S"} /\ wState = "committed" /\
        head = <<1, 2>> /\ lState = "committed" /\ lObserved = <<1, 1>>)
       => PrintT("keyshare retains pre-commit snapshot")
    /\ (Done /\ lSnapBeforeCommit /\ mode = "KeyShare" /\ wState = "committed" /\
        head = <<2, 1>> /\ level = "S" /\ lState = "aborted_40001")
       => PrintT("conflicting key update aborts rr/s with 40001")
    /\ (Done /\ lSnapBeforeCommit /\ mode = "KeyShare" /\ wState = "committed" /\
        head = <<2, 1>> /\ level = "RC" /\ lState = "done_empty" /\ lObserved = <<>>)
       => PrintT("conflicting key update skips row under rc")
    /\ (Done /\ lSnapBeforeCommit /\ mode = "Update" /\ wState = "committed" /\
        head = <<1, 2>> /\ level = "RC" /\ lState = "committed" /\ lObserved = <<1, 2>>)
       => PrintT("conflicting update triggers rc epq")
    /\ (lState = "locked" /\ mode = "KeyShare" /\ wState = "committed" /\
        head = <<1, 2>> /\ w2Op = "delete" /\ w2Blocked)
       => PrintT("traversed keyshare blocks follow-up delete")
=====================================================================
