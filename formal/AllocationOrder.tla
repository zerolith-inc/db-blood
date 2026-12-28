----------------------- MODULE AllocationOrder -----------------------
EXTENDS Naturals, Sequences, FiniteSets, TLC
\* One branch and counter, two transactions with an initially empty row
\* snapshot. Each inserts a distinct row, reserving one unit with at most
\* one same-statement retry. Tickets are exclusive ends (zero means none).
\* RR and Serializable use private locators. OID uses a shared counter.
\* Only successful durable writes are modeled, not WAL or crash recovery.
VARIABLES mode, phase, ticket, high, rows, atGrant, retry, seen
vars == <<mode, phase, ticket, high, rows, atGrant, retry, seen>>
Tx == {1, 2}
Other(t) == 3 - t
Cut == 0
Both(v) == [t \in Tx |-> v]
Init == /\ mode \in {"RR", "Serializable", "OID"}
        /\ phase = Both("open") /\ ticket = Both(0)
        /\ high = 0 /\ rows = <<>> /\ atGrant = Both(0)
        /\ retry = Both(<<>>) /\ seen = Both({})

Busy(t) == phase[Other(t)] = "held"
Blocked(t) == mode = "Serializable" /\ Busy(t)
Wait(t) == /\ phase[t] = "open" /\ Blocked(t)
           /\ phase' = [phase EXCEPT ![t] = "waiting"]
           /\ UNCHANGED <<mode, ticket, high, rows, atGrant, retry, seen>>

\* A serializable locker must recheck its counter against the original cut
\* after the owner finishes. RR has no such dependency.
Ready(t) == phase[t] \in {"open", "waiting"} /\ ~Blocked(t)
Stale == mode = "Serializable" /\ high > 0
Conflict(t) == /\ Ready(t) /\ Stale
               /\ phase' = [phase EXCEPT ![t] = IF @ = "waiting" THEN "conflict" ELSE "stale"]
               /\ UNCHANGED <<mode, ticket, high, rows, atGrant, retry, seen>>

Max(a, b) == IF a > b THEN a ELSE b
Reserve(t) ==
    /\ Ready(t) /\ ~Stale
    /\ LET live == IF Busy(t) THEN ticket[Other(t)] ELSE 0
           next == Max(high, live) + 1
       IN /\ ticket' = [ticket EXCEPT ![t] = next]
          /\ high' = IF mode = "OID" THEN next ELSE high
    /\ phase' = [phase EXCEPT ![t] = "held"]
    /\ atGrant' = [atGrant EXCEPT ![t] = high]
    /\ UNCHANGED <<mode, rows, retry, seen>>

\* Record the return value and the competing transaction's state at retry.
Retry(t) == /\ phase[t] = "held" /\ retry[t] = <<>>
            /\ retry' = [retry EXCEPT ![t] = <<ticket[t], high, phase[Other(t)]>>]
            /\ UNCHANGED <<mode, phase, ticket, high, rows, atGrant, seen>>

Abort(t) == /\ phase[t] = "held"
            /\ phase' = [phase EXCEPT ![t] = "abort"]
            /\ high' = high
            /\ UNCHANGED <<mode, ticket, rows, atGrant, retry, seen>>

\* Read the fixed empty snapshot plus the private row before publishing.
Commit(t) == /\ phase[t] = "held"
             /\ seen' = [seen EXCEPT ![t] = {rows[i] : i \in 1..Cut} \cup {t}]
             /\ rows' = Append(rows, t)
             /\ high' = IF mode = "OID" THEN high ELSE Max(high, ticket[t])
             /\ phase' = [phase EXCEPT ![t] = "commit"]
             /\ UNCHANGED <<mode, ticket, atGrant, retry>>

Done == \A t \in Tx : phase[t] \in {"abort", "commit", "conflict", "stale"}
Next == (\E t \in Tx : Wait(t) \/ Conflict(t) \/ Reserve(t) \/ Retry(t) \/ Abort(t) \/ Commit(t))
        \/ (Done /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars

Committed == {t \in Tx : phase[t] = "commit"}
Issued == {t \in Tx : ticket[t] > 0}
Live == {t \in Issued : mode = "OID" \/ phase[t] # "abort"}
Disjoint == Cardinality({ticket[t] : t \in Live}) = Cardinality(Live)
PrivateBatch == /\ {rows[i] : i \in DOMAIN rows} = Committed
                /\ mode # "OID" =>
                    /\ \A t \in Committed : high >= ticket[t]
                    /\ high = 0 \/ \E t \in Committed : high = ticket[t]
SharedDurable == mode = "OID" => {ticket[t] : t \in Issued} = 1..high
SameStatement == \A t \in Tx : retry[t] # <<>> => retry[t][1] = ticket[t]
FixedView == \A t \in Committed : seen[t] = {t}
Dependency == mode = "Serializable" =>
              /\ Cardinality(Live) <= 1
              /\ \A t \in Issued : atGrant[t] = 0

\* Require actual paths, including a late RR grant after publication and
\* resumption of a blocked serializable request. check.sh checks each witness.
Cases ==
    /\ (mode = "RR" /\ ticket = <<1, 2>> /\ rows = <<2, 1>>) => PrintT("reverse")
    /\ (mode = "RR" /\ ticket = <<1, 2>> /\ atGrant[2] = 0 /\ rows = <<1, 2>>) => PrintT("early")
    /\ (mode = "RR" /\ atGrant[2] = 1 /\ rows = <<1, 2>>) => PrintT("late")
    /\ (mode = "RR" /\ phase = <<"abort", "commit">> /\ ticket = <<1, 1>>) => PrintT("reuse")
    /\ (mode = "OID" /\ phase = <<"commit", "abort">> /\ retry[1] = <<1, 2, "abort">>)
       => PrintT("durable retry")
    /\ (mode = "Serializable" /\ phase = <<"commit", "conflict">>) => PrintT("conflict")
======================================================================
