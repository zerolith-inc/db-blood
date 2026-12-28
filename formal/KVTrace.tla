----------------------------- MODULE KVTrace -----------------------------
EXTENDS Naturals, Sequences, TLC
\* Each invocation of kvcheck reopens the store. SIGKILL leaves the kernel
\* page cache intact, so even an unsynced complete append survives here.
VARIABLES plan, events, wal
Init == /\ plan = <<>> /\ events = <<>> /\ wal = <<>>

Open(n) == [i \in 1..n |-> "replay"] \o <<"recovery_synced", "opened">>
Write == <<"before", "written", "wal_synced", "head_synced", "published", "ack">>
\* Cut at the indicated event, or let the command finish and return rows.
Step(batch, cut) ==
    /\ Len(plan) < 2
    /\ plan' = Append(plan, <<batch, IF cut = 7 THEN "-" ELSE Write[cut]>>)
    /\ events' = Append(events, Open(Len(wal)) \o
                         (IF cut = 7 THEN Write ELSE SubSeq(Write, 1, cut)))
    /\ wal' = IF cut >= 2 THEN Append(wal, batch) ELSE wal

Next == \/ \E b \in {"a", "b"}, c \in 1..7 : Step(b, c)
        \/ Len(plan) = 2 /\ UNCHANGED <<plan, events, wal>>

Cases == Len(plan) < 2 \/ PrintT(<<"KV", plan>>)

\* Second pass. Each observed schedule gets one initial state and exactly
\* two steps. A mismatch must fail even when the rows happen to agree.
VARIABLE run
Seed == Init /\ run = 0
Generate == Next /\ UNCHANGED run
Begin(data) == Init /\ run \in 1..Len(data)
Follow(data) == /\ Next /\ UNCHANGED run
                /\ plan' = SubSeq(data[run][1][1], 1, Len(plan'))
Matches(data) ==
    Len(plan) < 2 \/
    LET open == Open(Len(wal))
        trace == <<plan, events, wal, <<open, open>>>>
    IN (trace = data[run][1]) = data[run][2]
==========================================================================
