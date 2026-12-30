-------------------------- MODULE AsyncNotify --------------------------
EXTENDS Naturals, Sequences, FiniteSets, TLC
\* One publisher, one listener, one channel, two payloads, one savepoint.
\* The listener may start a transaction on either side of publication.
VARIABLES listening, staged, busy, published, pending, saved, discarded, inbox, delivered, eligible, busyDelivered
vars == <<listening, staged, busy, published, pending, saved, discarded, inbox, delivered, eligible, busyDelivered>>
Init == /\ listening = FALSE /\ staged = FALSE /\ busy = FALSE /\ published = "none"
        /\ pending = <<>> /\ saved = 0 /\ discarded = {} /\ inbox = <<>>
        /\ delivered = <<>> /\ eligible = {} /\ busyDelivered = FALSE
At(s) == {s[i] : i \in DOMAIN s}
Enqueue == /\ published = "none"
           /\ \E p \in {1,2} :
               /\ pending' = IF p \in At(pending) THEN pending ELSE Append(pending,p)
               /\ discarded' = discarded \ {p}
           /\ UNCHANGED <<listening, staged, busy, published, saved, inbox, delivered, eligible, busyDelivered>>
Save == /\ published = "none" /\ saved = 0 /\ saved' = Len(pending)+1
        /\ UNCHANGED <<listening, staged, busy, published, pending, discarded, inbox, delivered, eligible, busyDelivered>>
Undo == /\ published = "none" /\ saved > 0
        /\ discarded' = discarded \cup (At(pending) \ At(SubSeq(pending,1,saved-1)))
        /\ pending' = SubSeq(pending,1,saved-1)
        /\ saved' = 0
        /\ UNCHANGED <<listening, staged, busy, published, inbox, delivered, eligible, busyDelivered>>
Publish == /\ published = "none" /\ pending # <<>> /\ published' = "committed"
           /\ eligible' = IF listening THEN At(pending) ELSE {}
           /\ inbox' = IF listening THEN pending ELSE <<>>
           /\ pending' = <<>> /\ saved' = 0
           /\ UNCHANGED <<listening, staged, busy, discarded, delivered, busyDelivered>>
Abort == /\ published = "none" /\ published' = "aborted"
         /\ pending' = <<>> /\ saved' = 0 /\ discarded' = {}
         /\ UNCHANGED <<listening, staged, busy, inbox, delivered, eligible, busyDelivered>>
Begin == /\ ~busy /\ busy' = TRUE /\ staged' \in BOOLEAN
         /\ UNCHANGED <<listening, published, pending, saved, discarded, inbox, delivered, eligible, busyDelivered>>
Finish == /\ busy /\ busy' = FALSE /\ listening' \in {staged,listening}
          /\ inbox' = IF listening' THEN inbox ELSE <<>>
          /\ UNCHANGED <<staged, published, pending, saved, discarded, delivered, eligible, busyDelivered>>
Deliver == /\ ~busy /\ listening /\ inbox # <<>>
           /\ delivered' = inbox /\ inbox' = <<>>
           /\ busyDelivered' = busy
           /\ UNCHANGED <<listening, staged, busy, published, pending, saved, discarded, eligible>>
Next == Enqueue \/ Save \/ Undo \/ Publish \/ Abort \/ Begin \/ Finish \/ Deliver
Visibility == /\ (At(inbox) \cup At(delivered)) \subseteq eligible
              /\ (~listening => inbox = <<>>)
SavepointRollback == (At(inbox) \cup At(delivered)) \cap discarded = {}
IdleDelivery == ~busyDelivered
Unique == /\ Len(pending) = Cardinality(At(pending))
          /\ Len(delivered) = Cardinality(At(delivered))
Cases == /\ (delivered = <<1, 2>>) => PrintT("committed notify delivered in order")
         /\ (delivered = <<1>> /\ 2 \in discarded) => PrintT("savepoint rollback discards inner notify")
         /\ (~listening /\ staged /\ busy /\ published = "committed" /\ inbox = <<>> /\ delivered = <<>>) => PrintT("uncommitted listen isolated before commit")
=============================================================================
