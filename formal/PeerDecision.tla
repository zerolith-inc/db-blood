--------------------------- MODULE PeerDecision ---------------------------
EXTENDS Naturals, Sequences
\* 1 and 3 have synced AB. A was published. Hold the matching probe,
\* the request for a decision, or the decision itself across one election.
A == <<"A">>
AB == <<"A", "B">>
VARIABLES op, phase, epoch, published, sent, atCut, received
vars == <<op, phase, epoch, published, sent, atCut, received>>

Init == /\ op \in {"publish", "fresh"} /\ phase = "probe"
        /\ epoch = 1 /\ published = A
        /\ sent = <<>> /\ atCut = <<>> /\ received = <<>>

Probe == /\ phase = "probe" /\ phase' = "request"
         /\ UNCHANGED <<op, epoch, published, sent, atCut, received>>

\* The current member checks its promise in the same step as publication
\* and fixing the exact success packet. An old request may arrive after 2 wins.
Decide == /\ phase = "request" /\ phase' = "reply"
          /\ LET current == epoch = 1 IN
             /\ published' = IF current /\ op = "publish" THEN AB ELSE published
             /\ sent' = IF current THEN published' ELSE <<>>
          /\ UNCHANGED <<op, epoch, atCut, received>>

Cut == /\ epoch = 1 /\ epoch' = 2 /\ atCut' = sent
       /\ UNCHANGED <<op, phase, published, sent, received>>

Deliver == /\ phase = "reply" /\ epoch = 2 /\ phase' = "done"
           /\ received' = sent
           /\ UNCHANGED <<op, epoch, published, sent, atCut>>

Next == Probe \/ Decide \/ Cut \/ Deliver \/ (phase = "done" /\ UNCHANGED vars)

\* atCut records only a completed response, never a vote for the right nonce.
NoLateDecision == epoch = 2 => sent = atCut
PublishedBeforeReply == /\ (sent # <<>> => sent = published)
                        /\ (published = AB => op = "publish" /\ sent = AB)
ExactResult == phase = "reply" /\ epoch = 1 => sent = IF op = "publish" THEN AB ELSE A
DeliveryOnly == phase = "done" => received = atCut
=============================================================================
