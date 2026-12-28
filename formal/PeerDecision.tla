--------------------------- MODULE PeerDecision ---------------------------
EXTENDS Naturals, Sequences
\* 1 and 3 have synced AB. A was published. Hold the matching probe,
\* the request for a decision, or the decision itself across one election.
A == <<"A">>
AB == <<"A", "B">>
VARIABLES op, phase, epoch, live, published, sent, atCut, received, pending
vars == <<op, phase, epoch, live, published, sent, atCut, received, pending>>

Init == /\ op \in {"publish", "fresh"} /\ phase = "probe"
        /\ epoch = 1 /\ live = TRUE /\ published = A /\ pending = FALSE
        /\ sent = <<>> /\ atCut = <<>> /\ received = <<>>

Probe == /\ phase = "probe" /\ phase' = "request"
         /\ pending' = (op = "publish")
         /\ UNCHANGED <<op, epoch, live, published, sent, atCut, received>>

\* The rendezvous with 1 and the ballot on 3 must both be current.
Decide == /\ phase = "request" /\ phase' = "reply"
          /\ LET current == epoch = 1 /\ live IN
             /\ published' = IF current /\ op = "publish" THEN AB ELSE published
             /\ sent' = IF current THEN published' ELSE <<>>
          /\ UNCHANGED <<op, epoch, live, atCut, received, pending>>

\* 2 may win with 3 (fencing 3's ballot) or with a restarted 1
\* (revoking the request while 3's ballot is unchanged).
CutOccurred == epoch = 2 \/ ~live
Cut == /\ ~CutOccurred /\ phase \in {"probe", "request", "reply"}
       /\ epoch' \in {1, 2} /\ live' \in BOOLEAN /\ (epoch' = 2 \/ ~live')
       /\ atCut' = sent
       /\ UNCHANGED <<op, phase, published, sent, received, pending>>

Deliver == /\ phase = "reply" /\ CutOccurred /\ phase' = "done"
           /\ received' = sent
           /\ UNCHANGED <<op, epoch, live, published, sent, atCut, pending>>

\* Drop the success and return a denial on replay, or deliver a first
\* denial (possibly repeated) after the peer promised another epoch.
\* Only an unclaimed, still-live rendezvous can be cancelled by 1.
Refusal == /\ phase = "reply" /\ op = "publish"
           /\ phase' = IF live /\ sent = <<>> THEN "refused" ELSE "ambiguous"
           /\ UNCHANGED <<op, epoch, live, published, sent, atCut, received, pending>>

\* In the other schedule 3 goes down after deciding. 1 can only see its
\* own marker and the replacement's synced AB with no publication record.
Lose == /\ phase = "reply" /\ ~CutOccurred /\ op = "publish"
        /\ phase' \in {"lost", "restart"}
        /\ UNCHANGED <<op, epoch, live, published, sent, atCut, received, pending>>
Reopen == /\ phase = "restart" /\ phase' = "lost" /\ pending' = pending
          /\ UNCHANGED <<op, epoch, live, published, sent, atCut, received>>
Fresh == /\ phase = "lost" /\ phase' = "checked"
         /\ received' = IF pending THEN <<>> ELSE A
         /\ UNCHANGED <<op, epoch, live, published, sent, atCut, pending>>
Republish == /\ phase = "checked" /\ phase' = "recovered"
             /\ pending' = FALSE /\ received' = AB
             /\ UNCHANGED <<op, epoch, live, published, sent, atCut>>

Next == Probe \/ Decide \/ Cut \/ Deliver \/ Refusal \/ Lose \/ Reopen \/ Fresh \/ Republish
        \/ (phase \in {"done", "recovered", "refused", "ambiguous"} /\ UNCHANGED vars)

NoLateDecision == CutOccurred => sent = atCut
PublishedBeforeReply == /\ (sent # <<>> => sent = published)
                        /\ (published = AB => op = "publish" /\ sent = AB)
ExactResult == phase = "reply" /\ ~CutOccurred => sent = IF op = "publish" THEN AB ELSE A
DeliveryOnly == phase = "done" => received = atCut
RefusalEvidence == /\ (phase = "refused" => published = A /\ live)
                   /\ (phase = "ambiguous" => pending /\ (published = AB \/ ~live))
NoRollback == phase = "checked" => received = <<>>
Recovered == phase = "recovered" => ~pending /\ received = published
=============================================================================
