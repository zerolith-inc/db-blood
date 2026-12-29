------------------------- MODULE ArchiveClose --------------------------
EXTENDS Naturals
\* One pending cleanup, a competing close (or writer restart) and one
\* replacement. Both writers may reuse the very same path and bytes.
CONSTANT Serialize
VARIABLES copy, pending, acquired
vars == <<copy, pending, acquired>>
Init == /\ copy = 1 /\ pending = FALSE /\ acquired = FALSE
Begin == /\ copy = 1 /\ ~pending /\ pending' = TRUE
         /\ UNCHANGED <<copy, acquired>>
Retire == /\ copy = 1 /\ (~Serialize \/ ~pending) /\ copy' = 0
          /\ UNCHANGED <<pending, acquired>>
Replace == /\ copy = 0 /\ ~acquired /\ copy' = 2 /\ acquired' = TRUE
           /\ UNCHANGED pending
Finish == /\ pending /\ pending' = FALSE /\ copy' = 0
          /\ UNCHANGED acquired
Next == Begin \/ Retire \/ Replace \/ Finish \/ (acquired /\ UNCHANGED vars)
Survives == acquired => copy = 2
=======================================================================
