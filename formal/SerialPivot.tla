------------------------ MODULE SerialPivot ------------------------
EXTENDS Naturals, FiniteSets, TLC
\* Bounded model of Cahill serializable snapshot isolation on one branch.
\* Bounds: 4 transactions {"W", "P", "R", "M"}, 2 keys {"x", "y"}, and at
\* most 4 publications (ver \in 0..4). P reads "x" and writes "y"; W writes
\* "x" (and also reads "y" when mutual = TRUE); R reads "y" (and optionally
\* "x", as READ ONLY when ro = TRUE or READ WRITE when ro = FALSE); M is an
\* optional intervening writer on "y" (useM = TRUE).
Tx == {"W", "P", "R", "M"}
Keys == {"x", "y"}

VARIABLES ro, mutual, useM, ver, state, cut, commitVer,
          reads, writes, firstOut, doomed, held, stage, rAbortedFirst

vars == <<ro, mutual, useM, ver, state, cut, commitVer,
          reads, writes, firstOut, doomed, held, stage, rAbortedFirst>>

AllowedRead(t, k) ==
    \/ (t = "P" /\ k = "x")
    \/ (t = "W" /\ mutual /\ k = "y")
    \/ (t = "R" /\ (k = "y" \/ k = "x"))

AllowedWrite(t, k) ==
    \/ (t = "P" /\ k = "y")
    \/ (t = "W" /\ k = "x")
    \/ (t = "M" /\ useM /\ k = "y")

ReadOnly(t) == t = "R" /\ ro
Committed == {t \in Tx : state[t] = "committed"}
Release(t) == {h \in held : h[1] # t}

SameVersion(k, rCut, wCut) ==
    IF rCut >= wCut THEN TRUE
    ELSE ~\E m \in Committed :
             commitVer[m] > rCut /\ commitVer[m] <= wCut /\ k \in writes[m]

IncomingFrom(p, k, fOut) ==
    /\ fOut # 0
    /\ \/ \E r \in Committed :
              /\ commitVer[r] >= fOut
              /\ k \in reads[r]
              /\ SameVersion(k, cut[r], cut[p])
       \/ \E r \in Tx \ {p} :
              /\ state[r] = "active" /\ ~doomed[r]
              /\ ~(ReadOnly(r) /\ cut[r] < fOut)
              /\ k \in reads[r]
              /\ SameVersion(k, cut[r], cut[p])

Incoming(p, k) == IncomingFrom(p, k, firstOut[p])

MinPos(S) == CHOOSE v \in S : \A u \in S : v <= u

Init ==
    /\ ro \in BOOLEAN
    /\ mutual \in BOOLEAN
    /\ useM \in BOOLEAN
    /\ ~(mutual /\ useM)
    /\ ver = 0
    /\ state = [t \in Tx |-> IF t = "M" /\ ~useM THEN "idle" ELSE "new"]
    /\ cut = [t \in Tx |-> 0]
    /\ commitVer = [t \in Tx |-> 0]
    /\ reads = [t \in Tx |-> {}]
    /\ writes = [t \in Tx |-> {}]
    /\ firstOut = [t \in Tx |-> 0]
    /\ doomed = [t \in Tx |-> FALSE]
    /\ held = {}
    /\ stage = [t \in Tx |-> "none"]
    /\ rAbortedFirst = FALSE

Begin(t) ==
    /\ state[t] = "new"
    /\ state' = [state EXCEPT ![t] = "active"]
    /\ cut' = [cut EXCEPT ![t] = ver]
    /\ UNCHANGED <<ro, mutual, useM, ver, commitVer, reads, writes,
                   firstOut, doomed, held, stage, rAbortedFirst>>

DoRead(t, k) ==
    /\ state[t] = "active"
    /\ AllowedRead(t, k)
    /\ k \notin reads[t]
    /\ LET later == {w \in Committed : commitVer[w] > cut[t] /\ k \in writes[w]}
           conflictOut == \E w \in later :
               /\ firstOut[w] # 0
               /\ (~ReadOnly(t) \/ firstOut[w] <= cut[t])
               /\ SameVersion(k, cut[t], cut[w])
           firstW == IF later = {} THEN 0 ELSE MinPos({commitVer[w] : w \in later})
           nextOut == IF ~ReadOnly(t) /\ firstW # 0 /\ (firstOut[t] = 0 \/ firstW < firstOut[t])
                      THEN firstW ELSE firstOut[t]
           selfDoom == ~ReadOnly(t) /\ firstW # 0 /\
                       (doomed[t] \/ \E wk \in writes[t] : IncomingFrom(t, wk, nextOut))
       IN IF conflictOut \/ selfDoom
          THEN /\ state' = [state EXCEPT ![t] = "rejected"]
               /\ held' = Release(t)
               /\ stage' = [stage EXCEPT ![t] = "read"]
               /\ UNCHANGED <<ro, mutual, useM, ver, cut, commitVer,
                              reads, writes, firstOut, doomed, rAbortedFirst>>
          ELSE /\ reads' = [reads EXCEPT ![t] = @ \cup {k}]
               /\ firstOut' = [firstOut EXCEPT ![t] = nextOut]
               /\ doomed' = [p \in Tx |->
                      IF p # t /\ state[p] = "active" /\ firstOut[p] # 0 /\
                         ~(ReadOnly(t) /\ cut[t] < firstOut[p]) /\
                         k \in writes[p] /\ SameVersion(k, cut[t], cut[p])
                      THEN TRUE ELSE doomed[p]]
               /\ UNCHANGED <<ro, mutual, useM, ver, state, cut, commitVer,
                              writes, held, stage, rAbortedFirst>>

DoWrite(t, k) ==
    /\ state[t] = "active"
    /\ AllowedWrite(t, k)
    /\ k \notin writes[t]
    /\ ~\E o \in Tx \ {t} : <<o, k>> \in held
    /\ IF \E w \in Committed : commitVer[w] > cut[t] /\ k \in writes[w]
       THEN /\ state' = [state EXCEPT ![t] = "aborted"]
            /\ held' = Release(t)
            /\ rAbortedFirst' = (rAbortedFirst \/ (t = "R" /\ state["P"] \in {"new", "active"} /\ "y" \notin writes["P"]))
            /\ UNCHANGED <<ro, mutual, useM, ver, cut, commitVer,
                           reads, writes, firstOut, doomed, stage>>
       ELSE IF doomed[t] \/ (firstOut[t] # 0 /\ Incoming(t, k))
            THEN /\ state' = [state EXCEPT ![t] = "rejected"]
                 /\ held' = Release(t)
                 /\ stage' = [stage EXCEPT ![t] = "write"]
                 /\ UNCHANGED <<ro, mutual, useM, ver, cut, commitVer,
                                reads, writes, firstOut, doomed, rAbortedFirst>>
            ELSE /\ writes' = [writes EXCEPT ![t] = @ \cup {k}]
                 /\ held' = held \cup {<<t, k>>}
                 /\ UNCHANGED <<ro, mutual, useM, ver, state, cut, commitVer,
                                reads, firstOut, doomed, stage, rAbortedFirst>>

DoCommit(t) ==
    /\ state[t] = "active"
    /\ (reads[t] # {} \/ writes[t] # {})
    /\ IF doomed[t]
       THEN /\ state' = [state EXCEPT ![t] = "rejected"]
            /\ held' = Release(t)
            /\ stage' = [stage EXCEPT ![t] = "commit"]
            /\ UNCHANGED <<ro, mutual, useM, ver, cut, commitVer,
                           reads, writes, firstOut, doomed, rAbortedFirst>>
       ELSE LET wrote == writes[t] # {}
                v == IF wrote THEN ver + 1 ELSE 0
                cVer == IF wrote THEN v ELSE cut[t]
            IN /\ state' = [state EXCEPT ![t] = "committed"]
               /\ ver' = IF wrote THEN v ELSE ver
               /\ commitVer' = [commitVer EXCEPT ![t] = cVer]
               /\ held' = Release(t)
               /\ firstOut' = [p \in Tx |->
                      IF wrote /\ p # t /\ state[p] = "active" /\ ~ReadOnly(p) /\
                         (reads[p] \cap writes[t] # {}) /\
                         (firstOut[p] = 0 \/ v < firstOut[p])
                      THEN v ELSE firstOut[p]]
               /\ doomed' = [p \in Tx |->
                      IF p = t THEN doomed[p]
                      ELSE IF wrote /\ state[p] = "active" /\ ~ReadOnly(p) /\
                              (reads[p] \cap writes[t] # {})
                           THEN LET pOut == IF firstOut[p] = 0 \/ v < firstOut[p] THEN v ELSE firstOut[p]
                                IN doomed[p] \/ \E wk \in writes[p] :
                                       (/\ cVer >= pOut /\ wk \in reads[t] /\ SameVersion(wk, cut[t], cut[p]))
                                       \/ IncomingFrom(p, wk, pOut)
                           ELSE doomed[p]]
               /\ UNCHANGED <<ro, mutual, useM, cut, reads, writes, stage, rAbortedFirst>>

DoAbort(t) ==
    /\ t = "R"
    /\ state[t] = "active"
    /\ reads[t] # {}
    /\ state' = [state EXCEPT ![t] = "aborted"]
    /\ held' = Release(t)
    /\ rAbortedFirst' = (rAbortedFirst \/ (state["P"] \in {"new", "active"} /\ "y" \notin writes["P"]))
    /\ UNCHANGED <<ro, mutual, useM, ver, cut, commitVer,
                   reads, writes, firstOut, doomed, stage>>

Done == \A t \in Tx : state[t] \in {"idle", "committed", "aborted", "rejected"}

Next ==
    \/ \E t \in Tx : Begin(t) \/ DoCommit(t) \/ DoAbort(t)
    \/ \E t \in Tx, k \in Keys : DoRead(t, k) \/ DoWrite(t, k)
    \/ (Done /\ UNCHANGED vars)

Spec == Init /\ [][Next]_vars

\* Independent MVCC serialization graph over committed transactions.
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
Step4(a, b) == Step2(a, b) \/ \E c \in Committed : Step2(a, c) /\ Step2(c, b)

NoCycle == ~\E t \in Committed : Step4(t, t)
LockReleasedOnReject == \A t \in Tx :
    state[t] \in {"rejected", "aborted", "committed"} => ~\E k \in Keys : <<t, k>> \in held
DeferActiveWriters == \A t \in Tx :
    stage[t] = "write" => firstOut[t] # 0
SoundRejection ==
    /\ (~mutual /\ ro /\ firstOut["P"] > 0 /\
        (state["R"] = "new" \/ cut["R"] < firstOut["P"])) => state["P"] # "rejected"
    /\ (~mutual /\ rAbortedFirst) => state["P"] # "rejected"
    /\ (~mutual /\ useM /\ state["M"] = "committed" /\ state["R"] # "new" /\
        cut["R"] < commitVer["M"] /\ commitVer["M"] <= cut["P"]) => state["P"] # "rejected"

Cases ==
    /\ (Done /\ ro /\ ~mutual /\ ~useM /\ state["W"] = "committed" /\
        state["R"] = "committed" /\ state["P"] = "rejected" /\ stage["P"] = "write")
       => PrintT("eager pivot write abort")
    /\ (Done /\ mutual /\ state["R"] = "aborted" /\ "y" \in writes["P"] /\ "x" \in writes["W"] /\
        state["W"] = "committed" /\ state["P"] = "rejected" /\ stage["P"] = "commit")
       => PrintT("deferred mutual writer commit abort")
    /\ (Done /\ ro /\ ~mutual /\ ~useM /\ "x" \in reads["P"] /\ "y" \in writes["P"] /\
        "x" \in writes["W"] /\ "y" \in reads["R"] /\ cut["R"] < commitVer["W"] /\
        state["W"] = "committed" /\ state["P"] = "committed" /\ state["R"] = "committed")
       => PrintT("pre-out readonly commits")
    /\ (Done /\ ~mutual /\ ~useM /\ rAbortedFirst /\ "x" \in reads["P"] /\ "y" \in writes["P"] /\
        state["W"] = "committed" /\ state["R"] = "aborted" /\ state["P"] = "committed")
       => PrintT("aborted reader commits")
    /\ (Done /\ useM /\ "y" \in reads["R"] /\ cut["R"] < commitVer["M"] /\ commitVer["M"] <= cut["P"] /\
        "x" \in reads["P"] /\ "y" \in writes["P"] /\
        state["M"] = "committed" /\ state["W"] = "committed" /\
        state["P"] = "committed" /\ state["R"] = "committed")
       => PrintT("intervening overwrite commits")
=====================================================================
