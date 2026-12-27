---------------------------- MODULE Replay ----------------------------
EXTENDS RecoveryOrder
CONSTANT Histories
VARIABLES run, pos
Trace == Histories[run]

\* Advance exactly one observed state per model step. A blocked step is
\* a mismatch, not a successful prefix or an allowed terminal stutter.
Begin == /\ run \in 1..Len(Histories)
         /\ pos = 1
         /\ Init
         /\ vars = Trace[1]
Advance == /\ pos < Len(Trace)
           /\ Next
           /\ vars' = Trace[pos + 1]
           /\ pos' = pos + 1
           /\ UNCHANGED run
Walk == Advance \/ (pos = Len(Trace) /\ UNCHANGED <<vars, run, pos>>)
Matches == IF pos = Len(Trace) THEN phase = "ready" ELSE ENABLED Advance
======================================================================
