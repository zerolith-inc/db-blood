------------------------- MODULE RequestRecovery -------------------------
EXTENDS Naturals, Sequences, FiniteSets, TLC

\* Two POST /branches request IDs, one authorized caller, database, source
\* and destination name. Payloads differ by TTL. Serialize at admission.
\* One independent retirement of branch 1 allows the name to be reused.
\* No torn frames: restart before sync loses the proposal, after sync
\* replays the whole durable suffix. RecoveryOrder covers physical prefixes.
Requests == 1..2
Payloads == {10, 20}
Result(ttl, id, version) == [ttl |-> ttl, id |-> id, version |-> version]
\* TTL 0 is reserved for absence and a payload mismatch.
Missing == Result(0, 0, 0)
Mismatch == Result(0, 0, 1)
\* A terminal result with id 0 and a real TTL is an occupied-name rejection.
Empty == [name |-> 0, created |-> <<>>, version |-> 0,
          results |-> [r \in Requests |-> Missing]]
Batch(r, effect, result) == [key |-> r, effect |-> effect, result |-> result]
Drop == Batch(0, 0, Missing)
Answer(r, ttl, result) == [key |-> r, ttl |-> ttl, result |-> result]
Silent == Answer(0, 0, Missing)

\* The oracle retains only the ordered input intents at sync, never the
\* assigned identity or recorded answer. interrupted identifies the
\* last crash point and recovery root for the reachability checks only.
VARIABLES input, stage, pending, live, root, wal, reply, intents, interrupted
vars == <<input, stage, pending, live, root, wal, reply, intents, interrupted>>
Init == /\ input = <<0, 0>> /\ stage = "idle" /\ pending = Silent /\ live = Empty
        /\ root = Empty /\ wal = <<>> /\ reply = Silent
        /\ intents = <<>> /\ interrupted = <<>>

Apply(s, b) ==
    [s EXCEPT !.version = @ + 1,
              !.name = IF b.key = 0 \/ b.effect # 0 THEN b.effect ELSE @,
              !.created = IF b.effect = 0 THEN @ ELSE Append(@, b.effect),
              !.results = IF b.key = 0 THEN @ ELSE [@ EXCEPT ![b.key] = b.result]]
RECURSIVE Replay(_, _)
Replay(s, log) == IF log = <<>> THEN s ELSE Replay(Apply(s, Head(log)), Tail(log))

\* Preparation issues no acceptance, reservation, reply or effect. An
\* admission is the single durable decision at AdmitAndSync. Neither
\* the client nor another operation can observe a prepared proposal.
Prepare(r, ttl) ==
    /\ stage = "idle" /\ live.results[r] = Missing
    /\ pending' = Answer(r, ttl, Missing)
    /\ stage' = "prepared" /\ reply' = Silent
    /\ UNCHANGED <<live, root, wal, intents, interrupted>>

Proposal ==
    LET id == IF live.name = 0 THEN Len(live.created) + 1 ELSE 0
    IN Batch(pending.key, id, Result(pending.ttl, id, live.version + 1))

AdmitAndSync ==
    /\ stage = "prepared"
    /\ wal' = Append(wal, Proposal)
    /\ live' = Apply(live, Proposal)
    /\ intents' = Append(intents, input)
    /\ stage' = "synced"
    /\ UNCHANGED <<pending, root, reply, interrupted>>

Respond ==
    /\ stage = "synced"
    /\ reply' \in {Silent, [pending EXCEPT !.result = live.results[pending.key]]}
    /\ stage' = "idle" /\ pending' = Silent
    /\ UNCHANGED <<live, root, wal, intents, interrupted>>

Retry(r, ttl) ==
    /\ stage = "idle" /\ live.results[r] # Missing
    /\ LET saved == live.results[r]
           result == IF ttl = saved.ttl THEN saved ELSE Mismatch
       IN reply' = Answer(r, ttl, result)
    /\ UNCHANGED <<stage, pending, live, root, wal, intents, interrupted>>

Retire ==
    /\ stage = "idle" /\ live.name = 1
    /\ live' = Apply(live, Drop) /\ wal' = Append(wal, Drop)
    /\ intents' = Append(intents, <<0, 0>>) /\ reply' = Silent
    /\ UNCHANGED <<stage, pending, root, interrupted>>

Checkpoint ==
    /\ wal # <<>> /\ root' = live /\ wal' = <<>>
    /\ UNCHANGED <<stage, pending, live, reply, intents, interrupted>>

Restart ==
    /\ live' = Replay(root, wal)
    /\ interrupted' = <<stage, pending.key, pending.ttl, root.version>>
    /\ stage' = "idle" /\ pending' = Silent /\ reply' = Silent
    /\ UNCHANGED <<root, wal, intents>>

\* Capture the caller's intent before admission or lookup. The oracle
\* cannot trust the stored proposal or the echoed request ID and TTL.
Next == \/ \E r \in Requests, ttl \in Payloads :
              /\ input' = <<r, ttl>>
              /\ (Prepare(r, ttl) \/ Retry(r, ttl))
        \/ /\ UNCHANGED input
           /\ (AdmitAndSync \/ Restart \/ Respond \/ Retire \/ Checkpoint)
Spec == Init /\ [][Next]_vars

\* The first fork always succeeds. Only a drop at position 2 lets the
\* other request succeed at position 3. No retry adds a commit or effect.
At(r) == {i \in DOMAIN intents : intents[i][1] = r}
Expected(r) ==
    IF At(r) = {} THEN Missing
    ELSE LET i == CHOOSE j \in At(r) : TRUE
             id == CASE i = 1 -> 1 [] i = 3 -> 2 [] OTHER -> 0
         IN Result(intents[i][2], id, i)
Reused == Len(intents) = 3 /\ intents[2][1] = 0
Effects ==
    /\ live.version = Len(intents)
    /\ \A r \in Requests : Cardinality(At(r)) <= 1
    /\ live.created = CASE Reused -> <<1, 2>> [] intents = <<>> -> <<>> [] OTHER -> <<1>>
    /\ live.name = CASE Reused -> 2 [] intents = <<>> \/ At(0) # {} -> 0 [] OTHER -> 1
DurableResults == \A r \in Requests : live.results[r] = Expected(r)
InputIdentity ==
    /\ stage # "idle" => <<pending.key, pending.ttl>> = input
    /\ reply # Silent => <<reply.key, reply.ttl>> = input
StableReply ==
    reply # Silent =>
        LET original == Expected(input[1])
        IN /\ original # Missing
           /\ reply.result = IF input[2] = original.ttl THEN original ELSE Mismatch

Cases ==
    /\ (interrupted = <<"synced", 1, 10, 0>> /\ reply = Answer(1, 20, Mismatch)
        /\ live.version = 1 /\ live.results[1] = Result(10, 1, 1))
       => PrintT("bound at admission")
    /\ (interrupted = <<"prepared", 1, 10, 0>> /\ reply = Answer(1, 10, Result(10, 1, 1))
        /\ live.version = 1 /\ root.version = 0)
       => PrintT("crash before sync")
    /\ (interrupted = <<"synced", 1, 10, 0>> /\ reply = Answer(1, 10, Result(10, 1, 1))
        /\ live.name = 2 /\ root.version = 0)
       => PrintT("original after reuse")
    /\ (interrupted = <<"synced", 2, 10, 1>> /\ reply = Answer(2, 10, Result(10, 0, 2))
        /\ live.name = 1 /\ root.version = 1)
       => PrintT("checkpoint plus WAL")
    /\ (interrupted = <<"synced", 2, 10, 2>> /\ reply = Answer(2, 10, Result(10, 0, 2))
        /\ live.name = 0 /\ root.version = 2)
       => PrintT("occupied after release")
    /\ (interrupted = <<"synced", 1, 10, 0>> /\ reply = Answer(1, 20, Mismatch)
        /\ live.version = 1 /\ root.version = 0)
       => PrintT("changed payload")
=========================================================================
