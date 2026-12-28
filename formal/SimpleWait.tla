------------------------- MODULE SimpleWait -------------------------
EXTENDS Sequences, Naturals
\* Connection A holds the row. B has submitted BEGIN; UPDATE; COMMIT
\* followed by a second Query. A disconnects or commits. B may depart.
VARIABLES holder, peer, sent, value
vars == <<holder, peer, sent, value>>

Init == /\ holder = "active" /\ peer = "pending" /\ sent = <<>> /\ value = 0
Release == /\ holder = "active" /\ holder' \in {"commit","disconnect"}
           /\ value' = IF holder' = "commit" THEN 1 ELSE 0
           /\ UNCHANGED <<peer, sent>>
Prefix == /\ peer = "pending" /\ peer' = "waiting"
          /\ sent' = <<"begin">> /\ UNCHANGED <<holder,value>>
Retry == /\ peer = "waiting" /\ holder = "active"
         /\ sent' = sent /\ UNCHANGED <<peer, holder, value>>
Resume == /\ peer = "waiting" /\ holder # "active"
          /\ peer' = "ready" /\ value' = value + 2
          /\ sent' = sent \o <<"update","commit","idle">> /\ UNCHANGED holder
Read == /\ peer = "ready" /\ peer' = "done"
        /\ sent' = sent \o <<value,"idle">> /\ UNCHANGED <<holder,value>>
Leave == /\ peer \in {"pending","waiting"} /\ peer' = "gone"
         /\ UNCHANGED <<holder,sent,value>>
Next == Release \/ Prefix \/ Retry \/ Resume \/ Read \/ Leave
Spec == Init /\ [][Next]_vars /\ WF_vars(Release) /\ WF_vars(Prefix)
        /\ WF_vars(Resume) /\ WF_vars(Read)
Once == LET completed == peer \in {"ready","done"}
            prefix == <<"begin","update","commit","idle">>
        IN /\ value = (IF holder = "commit" THEN 1 ELSE 0) + (IF completed THEN 2 ELSE 0)
           /\ (completed => holder # "active")
           /\ CASE peer = "pending" -> sent = <<>>
                [] peer = "waiting" -> sent = <<"begin">>
                [] peer = "ready" -> sent = prefix
                [] peer = "done" -> sent = prefix \o <<value,"idle">>
                [] peer = "gone" -> sent \in {<<>>, <<"begin">>}
Progress == <>(peer \in {"done","gone"} /\ holder # "active")
====================================================================
