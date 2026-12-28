------------------------- MODULE SimpleWait -------------------------
EXTENDS Sequences, Naturals
\* Connection A holds the row. B has submitted BEGIN; UPDATE; COMMIT
\* followed by a second Query. A disconnects or commits. B may depart.
VARIABLES locked, half, holder, peer, sent, value
vars == <<locked, half, holder, peer, sent, value>>

Init == /\ locked = FALSE /\ half = FALSE /\ holder = "active" /\ peer = "pending" /\ sent = <<>> /\ value = 0
Release == /\ holder = "active" /\ holder' \in {"commit","disconnect"}
           /\ UNCHANGED locked
           /\ value' = IF holder' = "commit" THEN 1 ELSE 0
           /\ UNCHANGED <<half, peer, sent>>
Prefix == /\ peer = "pending" /\ peer' = "waiting"
          /\ locked' = TRUE
          /\ sent' = <<"begin">> /\ UNCHANGED <<half, holder,value>>
Retry == /\ peer = "waiting" /\ holder = "active"
         /\ UNCHANGED locked
         /\ sent' = sent /\ UNCHANGED <<half, peer, holder, value>>
Resume == /\ peer = "waiting" /\ holder # "active"
          /\ locked' = FALSE
          /\ peer' = "ready" /\ value' = value + 2
          /\ sent' = sent \o <<"update","commit","idle">> /\ UNCHANGED <<half, holder>>
Read == /\ peer = "ready" /\ peer' = "done"
        /\ UNCHANGED locked
        /\ sent' = sent \o <<value,"idle">> /\ UNCHANGED <<half, holder,value>>
HalfClose == /\ peer = "waiting" /\ ~half /\ half' = TRUE
             /\ UNCHANGED locked
             /\ UNCHANGED <<peer, holder, sent, value>>
\* A reset releases the row held by an earlier statement. A FIN
\* alone keeps the reply channel open and the Query running.
Leave == /\ ~half /\ peer \in {"pending","waiting"} /\ peer' = "gone"
         /\ locked' = FALSE
         /\ UNCHANGED <<half, holder,sent,value>>
\* A matching cancellation can win only while this Query is in flight.
\* It cannot retract a completed statement or resume a cancelled write.
Cancel == /\ peer = "waiting" /\ peer' = "cancelled"
          /\ locked' = FALSE
          /\ sent' = sent \o <<"57014","failed">>
          /\ UNCHANGED <<half, holder, value>>
Next == Cancel \/ Release \/ Prefix \/ Retry \/ Resume \/ Read \/ Leave \/ HalfClose
Spec == Init /\ [][Next]_vars /\ WF_vars(Release) /\ WF_vars(Prefix)
        /\ WF_vars(Resume) /\ WF_vars(Read)
Once == LET completed == peer \in {"ready","done"}
            prefix == <<"begin","update","commit","idle">>
        IN /\ locked = (peer = "waiting")
           /\ (half => peer # "gone")
           /\ value = (IF holder = "commit" THEN 1 ELSE 0) + (IF completed THEN 2 ELSE 0)
           /\ (completed => holder # "active")
           /\ CASE peer = "pending" -> sent = <<>>
                [] peer = "waiting" -> sent = <<"begin">>
                [] peer = "ready" -> sent = prefix
                [] peer = "done" -> sent = prefix \o <<value,"idle">>
                [] peer = "cancelled" -> sent = <<"begin","57014","failed">>
                [] peer = "gone" -> sent \in {<<>>, <<"begin">>}
Cancellable == peer = "waiting" => ENABLED (Next /\ Cancel /\ peer' = "cancelled")
Progress == <>(peer \in {"done","gone","cancelled"} /\ holder # "active")
====================================================================
