---------------------------- MODULE Handoff ----------------------------
EXTENDS Naturals, Sequences, FiniteSets, TLC
\* One controlled cut in Quorum's 1 -> 2 election. Expose packet receipt,
\* process restart and client delivery, which Quorum abstracts away.
A == <<"A">>
AB == <<"A","B">>
VARIABLES phase, wal, votes, promise, term, group, sent, trace
vars == <<phase, wal, votes, promise, term, group, sent, trace>>
Record(next, event, value) ==
    /\ phase' = next
    /\ trace' = Append(trace, <<event, value>>)

\* A already synced on 1+3 and published. The proxy holds its success.
Init == /\ phase = "B" /\ wal = <<A, <<>>, A>> /\ sent = A
        /\ votes = <<>> /\ group = {1,3} /\ promise = 1 /\ term = 1
        /\ trace = << <<"send1", sent>> >>

LocalB == /\ phase = "B" /\ wal' = [wal EXCEPT ![1] = AB]
          /\ votes' = <<1>> /\ Record("dup", "sync1", wal'[1])
          /\ UNCHANGED <<promise, term, group, sent>>

\* Count a member once for the same epoch and ordered batch. A delayed
\* matching vote may prove agreement, but cannot restore live authority.
Distinct(xs) == Cardinality({xs[i] : i \in 1..Len(xs)})
Live(e) == e \in group /\ Cardinality(group) >= 2
Receive(from, to, event, member, epoch, batch, leader) ==
    /\ phase = from
    /\ votes' = IF epoch = leader /\ batch = wal[leader]
                THEN Append(votes, member) ELSE votes
    /\ Record(to, event, IF Distinct(votes') >= 2 /\ Live(leader) THEN wal[leader] ELSE <<>>)
    /\ UNCHANGED <<wal, promise, term, group, sent>>

\* Withhold the peer's reply even if B is already on two disks.
Cut == /\ phase = "cut" /\ wal' \in {wal, [wal EXCEPT ![3] = AB]}
       /\ Record("elect", "isolate1", wal'[3])
       /\ group' = {2,3} /\ UNCHANGED <<votes, promise, term, sent>>
CutPrefix == trace[5][2]  \* 3 at isolation, also the held epoch-1 vote
Elect == /\ phase = "elect" /\ term' = 2 /\ promise' = term'
         /\ Record("restart", "promise3", promise')
         /\ UNCHANGED <<wal, votes, group, sent>>
Restart == /\ phase = "restart" /\ term' = promise
           /\ Record("old", "restart3", term')
           /\ UNCHANGED <<wal, votes, promise, group, sent>>
AcceptOld == term = 1
OldAppend == /\ phase = "old"
             /\ wal' = IF AcceptOld THEN [wal EXCEPT ![3] = AB] ELSE wal
             /\ Record("late", "append1to3", IF AcceptOld THEN AB ELSE <<>>)
             /\ UNCHANGED <<votes, promise, term, group, sent>>

\* Before recovery only a previously sent packet may reach a client.
Probe == /\ phase = "probe"
         /\ Record("delivery", "fresh1", IF Live(1) THEN A ELSE <<>>)
         /\ UNCHANGED <<wal, votes, promise, term, group, sent>>
Delivery == /\ phase = "delivery"
            /\ \E result \in {sent, <<>>} : Record("recover", "arrival1", result)
            /\ UNCHANGED <<wal, votes, promise, term, group, sent>>

\* 2 starts empty. 3 is the intersection with the old majority. Install
\* and publish on the new pair, then observe a fresh read before C.
Recover == /\ phase = "recover" /\ wal' = [wal EXCEPT ![2] = wal[3]]
           /\ Record("C", "fresh2", wal'[2])
           /\ UNCHANGED <<votes, promise, term, group, sent>>
LocalC == /\ phase = "C" /\ wal' = [wal EXCEPT ![2] = Append(@, "C")]
          /\ votes' = <<2>> /\ Record("peer", "sync2", wal'[2])
          /\ UNCHANGED <<promise, term, group, sent>>
PeerC == /\ phase = "peer" /\ wal' = [wal EXCEPT ![3] = wal[2]]
         /\ Record("publish", "sync3", wal'[3])
         /\ UNCHANGED <<votes, promise, term, group, sent>>
Rejoin == /\ phase = "rejoin" /\ group' = {1,2} /\ wal' = [wal EXCEPT ![1] = wal[2]]
          /\ Record("done", "rejoin1", wal'[1])
          /\ UNCHANGED <<votes, promise, term, sent>>

Next == LocalB
     \/ Receive("dup", "cache", "duplicate1", 1, 1, AB, 1)
     \/ Receive("cache", "cut", "cached3", 3, 1, A, 1)
     \/ Cut \/ Elect \/ Restart \/ OldAppend
     \/ Receive("late", "probe", "delayed3", 3, 1, CutPrefix, 1)
     \/ Probe \/ Delivery \/ Recover \/ LocalC \/ PeerC
     \/ Receive("publish", "rejoin", "publish2", 3, term, wal[3], 2)
     \/ Rejoin \/ (phase = "done" /\ UNCHANGED vars)

\* Judge decisions from the injected cut and original send, independently
\* of the vote accumulator, volatile epoch and recovered WAL.
Last == trace[Len(trace)]
DistinctVotes == Last[1] \in {"duplicate1", "cached3"} => Last[2] = <<>>
DurableFence == Last[1] = "restart3" => Last[2] = 2
RejectOld == Last[1] = "append1to3" => Last[2] = <<>>
NoAuthority == Last[1] \in {"delayed3", "fresh1"} => Last[2] = <<>>
SentOnly == Last[1] = "arrival1" => Last[2] \in {<<>>, trace[1][2]}
Recovered == Last[1] = "fresh2" => Last[2] = CutPrefix
Complete == phase = "done" =>
    LET final == Append(CutPrefix, "C")
    IN /\ wal = <<final, final, final>>
       /\ trace[Len(trace)-1] = <<"publish2", final>>
Cases == phase # "done" \/ PrintT(trace)
========================================================================
