------------------------ MODULE SafeSnapshot ------------------------
EXTENDS Integers, FiniteSets, TLC
\* Bounded model of SERIALIZABLE READ ONLY DEFERRABLE snapshot acquisition.
\* Bounds: 3 transactions {"W", "P", "D"}, 2 keys {"x", "y"}, and at most
\* 2 writer publications (ver \in 0..2). W writes "x"; P reads "x" and
\* writes "y"; D acquires a safe read-only snapshot, optionally cancelling
\* an incomplete wait before reacquiring, then reads "x" and "y" without
\* predicate tracking or serialization aborts.
Tx == {"W", "P", "D"}
Keys == {"x", "y"}

VARIABLES ver, state, cut, commitVer, reads, writes,
          firstOut, wait, safe, initialCut, cancelled

vars == <<ver, state, cut, commitVer, reads, writes,
          firstOut, wait, safe, initialCut, cancelled>>

Committed == {t \in Tx : state[t] = "committed"}
ActiveWriters == {t \in {"W", "P"} : state[t] = "active"}

Unsafe(c) == \E p \in Committed :
    /\ commitVer[p] > c
    /\ firstOut[p] # 0
    /\ firstOut[p] <= c
    /\ writes[p] # {}

Init ==
    /\ ver = 0
    /\ state = [t \in Tx |-> "new"]
    /\ cut = [t \in Tx |-> 0]
    /\ commitVer = [t \in Tx |-> 0]
    /\ reads = [t \in Tx |-> {}]
    /\ writes = [t \in Tx |-> {}]
    /\ firstOut = [t \in Tx |-> 0]
    /\ wait = {}
    /\ safe = FALSE
    /\ initialCut = -1
    /\ cancelled = FALSE

BeginWriter(t) ==
    /\ t \in {"W", "P"}
    /\ state[t] = "new"
    /\ state' = [state EXCEPT ![t] = "active"]
    /\ cut' = [cut EXCEPT ![t] = ver]
    /\ UNCHANGED <<ver, commitVer, reads, writes, firstOut,
                   wait, safe, initialCut, cancelled>>

ReadP ==
    /\ state["P"] = "active"
    /\ "x" \notin reads["P"]
    /\ LET wCommitted == state["W"] = "committed" /\ commitVer["W"] > cut["P"]
           nextOut == IF wCommitted /\ firstOut["P"] = 0 THEN commitVer["W"] ELSE firstOut["P"]
       IN /\ reads' = [reads EXCEPT !["P"] = @ \cup {"x"}]
          /\ firstOut' = [firstOut EXCEPT !["P"] = nextOut]
    /\ UNCHANGED <<ver, state, cut, commitVer, writes,
                   wait, safe, initialCut, cancelled>>

WriteTx(t, k) ==
    /\ ((t = "W" /\ k = "x") \/ (t = "P" /\ k = "y"))
    /\ state[t] = "active"
    /\ k \notin writes[t]
    /\ writes' = [writes EXCEPT ![t] = @ \cup {k}]
    /\ UNCHANGED <<ver, state, cut, commitVer, reads, firstOut,
                   wait, safe, initialCut, cancelled>>

CommitWriter(t) ==
    /\ t \in {"W", "P"}
    /\ state[t] = "active"
    /\ writes[t] # {}
    /\ LET v == ver + 1
       IN /\ ver' = v
          /\ state' = [state EXCEPT ![t] = "committed"]
          /\ commitVer' = [commitVer EXCEPT ![t] = v]
          /\ firstOut' = [p \in Tx |->
                 IF p = "P" /\ t = "W" /\ state["P"] = "active" /\
                    "x" \in reads["P"] /\ firstOut["P"] = 0
                 THEN v ELSE firstOut[p]]
    /\ UNCHANGED <<cut, reads, writes, wait, safe, initialCut, cancelled>>

AbortWriter(t) ==
    /\ t \in {"W", "P"}
    /\ state[t] = "active"
    /\ state' = [state EXCEPT ![t] = "aborted"]
    /\ UNCHANGED <<ver, cut, commitVer, reads, writes, firstOut,
                   wait, safe, initialCut, cancelled>>

TakeCandidate ==
    /\ state["D"] = "new"
    /\ cut' = [cut EXCEPT !["D"] = ver]
    /\ initialCut' = IF initialCut = -1 THEN ver ELSE initialCut
    /\ IF ActiveWriters = {}
       THEN /\ state' = [state EXCEPT !["D"] = "active"]
            /\ safe' = TRUE
            /\ wait' = {}
       ELSE /\ state' = [state EXCEPT !["D"] = "waiting"]
            /\ safe' = FALSE
            /\ wait' = ActiveWriters
    /\ UNCHANGED <<ver, commitVer, reads, writes, firstOut, cancelled>>

CancelWait ==
    /\ state["D"] = "waiting"
    /\ ~cancelled
    /\ state' = [state EXCEPT !["D"] = "new"]
    /\ wait' = {}
    /\ cancelled' = TRUE
    /\ UNCHANGED <<ver, cut, commitVer, reads, writes, firstOut, safe, initialCut>>

ResumeCandidate ==
    /\ state["D"] = "waiting"
    /\ wait \cap ActiveWriters = {}
    /\ IF Unsafe(cut["D"])
       THEN /\ cut' = [cut EXCEPT !["D"] = ver]
            /\ IF ActiveWriters = {}
               THEN /\ state' = [state EXCEPT !["D"] = "active"]
                    /\ safe' = TRUE
                    /\ wait' = {}
               ELSE /\ state' = state
                    /\ safe' = FALSE
                    /\ wait' = ActiveWriters
       ELSE /\ state' = [state EXCEPT !["D"] = "active"]
            /\ safe' = TRUE
            /\ wait' = {}
            /\ cut' = cut
    /\ UNCHANGED <<ver, commitVer, reads, writes, firstOut, initialCut, cancelled>>

ReadD ==
    /\ state["D"] = "active"
    /\ safe
    /\ reads["D"] # Keys
    /\ reads' = [reads EXCEPT !["D"] = Keys]
    /\ UNCHANGED <<ver, state, cut, commitVer, writes, firstOut,
                   wait, safe, initialCut, cancelled>>

CommitD ==
    /\ state["D"] = "active"
    /\ reads["D"] = Keys
    /\ state' = [state EXCEPT !["D"] = "committed"]
    /\ commitVer' = [commitVer EXCEPT !["D"] = cut["D"]]
    /\ UNCHANGED <<ver, cut, reads, writes, firstOut,
                   wait, safe, initialCut, cancelled>>

Done == \A t \in Tx : state[t] \in {"committed", "aborted"}

Next ==
    \/ \E t \in {"W", "P"} : BeginWriter(t) \/ CommitWriter(t) \/ AbortWriter(t)
    \/ ReadP \/ WriteTx("W", "x") \/ WriteTx("P", "y")
    \/ TakeCandidate \/ CancelWait \/ ResumeCandidate \/ ReadD \/ CommitD
    \/ (Done /\ UNCHANGED vars)

Spec == Init /\ [][Next]_vars

Writers(k) == {w \in Committed : k \in writes[w]}
WR(a, b) == \E k \in writes[a] \cap reads[b] :
    /\ commitVer[a] <= cut[b]
    /\ ~\E m \in Writers(k) : commitVer[a] < commitVer[m] /\ commitVer[m] <= cut[b]
WW(a, b) == \E k \in writes[a] \cap writes[b] : commitVer[a] < commitVer[b]
RW(a, b) == \E k \in reads[a] \cap writes[b] :
    /\ commitVer[b] > cut[a]
    /\ ~\E m \in Writers(k) : cut[a] < commitVer[m] /\ commitVer[m] < commitVer[b]
Edge(a, b) == a # b /\ (WR(a, b) \/ WW(a, b) \/ RW(a, b))
Step2(a, b) == Edge(a, b) \/ \E c \in Committed : Edge(a, c) /\ Edge(c, b)
Step3(a, b) == Step2(a, b) \/ \E c \in Committed : Step2(a, c) /\ Edge(c, b)

NoCycle == ~\E t \in Committed : Step3(t, t)
NeverAbortsOnceSafe == safe => state["D"] \in {"active", "committed"}
KeepSafeCut ==
    (~cancelled /\ safe /\ initialCut >= 0 /\ firstOut["P"] = 0 /\ firstOut["W"] = 0)
        => cut["D"] = initialCut
CancelClearsWait == state["D"] # "waiting" => wait = {}

Cases ==
    /\ (Done /\ ~cancelled /\ initialCut = 0 /\ state["P"] = "committed" /\
        firstOut["P"] = 0 /\ state["D"] = "committed" /\ cut["D"] = 0)
       => PrintT("safe cut retained")
    /\ (Done /\ ~cancelled /\ initialCut = 1 /\ state["W"] = "committed" /\
        state["P"] = "committed" /\ firstOut["P"] = 1 /\
        state["D"] = "committed" /\ cut["D"] = 2)
       => PrintT("unsafe cut reacquired")
    /\ (Done /\ cancelled /\ state["D"] = "committed")
       => PrintT("cancelled wait cleared")
=====================================================================
