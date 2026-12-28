------------------------ MODULE ArchiveRestore ------------------------
EXTENDS Naturals, TLC
\* The external selector is fixed before disk loss. A complete unselected
\* WAL through 13 also exists. Model at most one kill per isolated restore.
CONSTANT Early
VARIABLES point, replayed, synced, admitted, stop
vars == <<point, replayed, synced, admitted, stop>>

Init == /\ point \in {11, 12} /\ replayed = 10
        /\ synced = FALSE /\ admitted = FALSE /\ stop = "-"

Replay == /\ replayed < point /\ replayed' = replayed + 1
          /\ UNCHANGED <<point, synced, admitted, stop>>
Sync == /\ replayed = point /\ ~synced /\ synced' = TRUE
        /\ UNCHANGED <<point, replayed, admitted, stop>>
Crash == /\ stop = "-" /\ (replayed = 11 \/ synced)
         /\ stop' = IF synced THEN "recovery_synced" ELSE "replay"
         /\ replayed' = 10 /\ synced' = FALSE
         /\ UNCHANGED <<point, admitted>>
Admit == /\ (synced \/ (Early /\ replayed < point /\ replayed = 11)) /\ admitted' = TRUE
         /\ UNCHANGED <<point, replayed, synced, stop>>
Next == IF admitted THEN UNCHANGED vars ELSE Replay \/ Sync \/ Crash \/ Admit

Exact == /\ replayed <= point
         /\ (admitted => (synced /\ replayed = point))
Cases == ~admitted \/ PrintT(<<"restore", point, stop>>)
=======================================================================
