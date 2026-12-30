-------------------------- MODULE AsyncNotify --------------------------
EXTENDS Naturals, Sequences, FiniteSets
\* One publisher, one listener, one channel, two payloads, one savepoint.
\* The listener may start a transaction on either side of publication.
VARIABLES listening, staged, busy, pending, saved, inbox, delivered, eligible
vars == <<listening, staged, busy, pending, saved, inbox, delivered, eligible>>
Init == /\ listening = FALSE /\ staged = FALSE /\ busy = FALSE
        /\ pending = <<>> /\ saved = 0 /\ inbox = <<>>
        /\ delivered = <<>> /\ eligible = {}
At(s) == {s[i] : i \in DOMAIN s}
Enqueue == /\ \E p \in {1,2} : pending' = IF p \in At(pending) THEN pending ELSE Append(pending,p)
           /\ UNCHANGED <<listening, staged, busy, saved, inbox, delivered, eligible>>
Save == /\ saved = 0 /\ saved' = Len(pending)+1
        /\ UNCHANGED <<listening, staged, busy, pending, inbox, delivered, eligible>>
Undo == /\ saved > 0 /\ pending' = SubSeq(pending,1,saved-1) /\ saved' = 0
        /\ UNCHANGED <<listening, staged, busy, inbox, delivered, eligible>>
Publish == /\ eligible = {} /\ eligible' = IF listening THEN At(pending) ELSE {}
           /\ inbox' = IF listening THEN pending ELSE <<>>
           /\ pending' = <<>> /\ saved' = 0
           /\ UNCHANGED <<listening, staged, busy, delivered>>
Abort == /\ pending' = <<>> /\ saved' = 0
         /\ UNCHANGED <<listening, staged, busy, inbox, delivered, eligible>>
Begin == /\ ~busy /\ busy' = TRUE /\ staged' \in BOOLEAN
         /\ UNCHANGED <<listening, pending, saved, inbox, delivered, eligible>>
Finish == /\ busy /\ busy' = FALSE /\ listening' \in {staged,listening}
          /\ inbox' = IF listening' THEN inbox ELSE <<>>
          /\ UNCHANGED <<staged, pending, saved, delivered, eligible>>
Deliver == /\ ~busy /\ listening /\ inbox # <<>>
           /\ delivered' = inbox /\ inbox' = <<>>
           /\ UNCHANGED <<listening, staged, busy, pending, saved, eligible>>
Next == Enqueue \/ Save \/ Undo \/ Publish \/ Abort \/ Begin \/ Finish \/ Deliver
Visibility == At(inbox) \cup At(delivered) \subseteq eligible
Unique == /\ Len(pending) = Cardinality(At(pending))
          /\ Len(delivered) = Cardinality(At(delivered))
=============================================================================
