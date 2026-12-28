------------------------- MODULE SimpleWait -------------------------
EXTENDS Sequences, Naturals
\* Connection A holds the row. B has submitted BEGIN; [SET]; UPDATE; COMMIT
\* followed by a second Query. A disconnects or commits. B may depart.
\* One optional nested BEGIN must be reported exactly once, before waiting.
VARIABLES nested, setting, free, probe, locked, half, holder, peer, sent, value
query == <<locked, half, holder, peer, sent, value>>
vars == <<free, probe, query>>

Init == /\ nested \in BOOLEAN
        /\ setting \in BOOLEAN
        /\ free \in {2,3} /\ probe = "new"
        /\ locked = FALSE /\ half = FALSE /\ holder = "active" /\ peer = "pending" /\ sent = <<>> /\ value = 0
Release == /\ holder = "active" /\ holder' \in {"commit","disconnect"}
           /\ UNCHANGED locked
           /\ value' = IF holder' = "commit" THEN 1 ELSE 0
           /\ UNCHANGED <<half, peer, sent>>
Prefix == /\ peer = "pending" /\ peer' = "waiting"
          /\ locked' = TRUE
          /\ sent' = (IF setting THEN <<"begin","set">> ELSE <<"begin">>)
                      \o (IF nested THEN <<"25001","begin">> ELSE <<>>)
          /\ UNCHANGED <<half, holder,value>>
Retry == /\ peer = "waiting" /\ holder = "active"
         /\ UNCHANGED locked
         /\ sent' = sent /\ UNCHANGED <<half, peer, holder, value>>
Resume == /\ peer = "waiting" /\ holder # "active"
          /\ locked' = FALSE
          /\ peer' = "ready" /\ value' = value + 2
          /\ sent' = sent \o (IF setting THEN <<"update","commit","status","idle">> ELSE <<"update","commit","idle">>)
          /\ UNCHANGED <<half, holder>>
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
\* free counts descriptors after the two existing sessions. A single
\* startup may use the cancel slot. Bound the backlog to one incomplete
\* startup followed by one complete cancellation, and one deadline tick.
Accept == /\ probe = "new" /\ free >= 2 /\ probe' = "startup"
          /\ free' = free - 1 /\ UNCHANGED query
\* The reserved startup yields to a valid login after the limit rises.
\* Count space left after accepting its replacement, before refill.
Replace == /\ probe = "startup" /\ free = 1
           /\ probe' = "fresh" /\ free' = 2 /\ UNCHANGED query
Classify == /\ probe \in {"startup","fresh"}
            /\ probe' \in (IF free >= 2 THEN (IF probe = "fresh" THEN {"client"} ELSE {"client","closed"})
                           ELSE {"closed"})
            /\ free' = IF probe' = "closed" THEN free + 1 ELSE free
            /\ UNCHANGED query
\* A queued, complete cancellation replaces an incomplete startup in
\* the same slot, without a timer tick or a spare descriptor.
Handoff == /\ probe = "startup" /\ free = 1 /\ peer = "waiting"
           /\ probe' \in {"received","behind"} /\ UNCHANGED <<free, query>>
\* The ordinary startup may precede both SQL connections in dispatch
\* order. During a synchronous holder Query, arrival is visible only
\* on return from commit. No cancellation can retract that commit.
Ordinary == /\ probe = "startup" /\ free = 2 /\ peer = "waiting"
            /\ probe' = "ordinary" /\ UNCHANGED <<free, query>>
During == /\ probe = "new" /\ peer = "waiting" /\ Release /\ holder' = "commit"
          /\ probe' = "backlog" /\ UNCHANGED free
\* One earlier synchronous Query has finished with a cancellation
\* queued and no waiter. Prefix starts the next Query on this socket.
\* Draining the old request must leave that Query untouched.
Boundary == /\ probe = "new" /\ free = 2 /\ peer = "pending" /\ holder = "active"
            /\ probe' \in {"prior","full"} /\ free' = IF probe' = "prior" THEN 1 ELSE 0
            /\ UNCHANGED query
\* Only an external limit cut can remove even WAL capacity. While the
\* prior cancellation cannot be accepted, one unrelated read can finish.
\* Assume eventual limit restoration for progress, not for safety.
Full == probe \in {"full","observed","partial","buffered"}
\* The holder's previous UPDATE is complete. A partial Query can
\* receive the rest of its frame or EOF. Only the latter releases it.
Fragment == /\ probe = "observed" /\ holder = "active"
            /\ probe' = "partial" /\ UNCHANGED <<free, query>>
Finish == /\ probe = "partial" /\ probe' = "buffered" /\ UNCHANGED <<free, query>>
Eof == /\ probe = "partial" /\ Release /\ holder' = "disconnect"
       /\ probe' = "observed" /\ UNCHANGED free
Observe == /\ probe = "full" /\ probe' = "observed" /\ UNCHANGED <<free, query>>
Reopen == /\ Full /\ probe' = "prior" /\ free' = 1 /\ UNCHANGED query
Discard == /\ probe = "prior" /\ probe' = "served" /\ UNCHANGED <<free, query>>
\* A lower soft limit leaves only WAL capacity and defers a queued
\* cancellation. Admission can recover on holder reset (before retry),
\* or when the limit is restored while the holder commits.
\* With no recovery the independent standby descriptor is exchanged
\* for a startup only, never consuming the last slot left for WAL.
Defer == /\ probe = "new" /\ free = 2 /\ holder = "active" /\ peer = "waiting"
         /\ probe' = "deferred" /\ free' = 1 /\ UNCHANGED query
Recover == /\ probe = "deferred" /\ Release /\ holder' = "disconnect"
           /\ probe' = "recovered" /\ free' = free + 1
Restore == /\ probe = "deferred" /\ Release /\ holder' = "commit"
           /\ probe' = "restored" /\ free' = free + 1
Held == /\ probe = "deferred" /\ Release /\ holder' = "commit"
        /\ probe' = "held" /\ UNCHANGED free
Standby == /\ probe \in {"held","deferred"} /\ Cancel
           /\ probe' = "served" /\ free' \in {free, free + 1}
\* A limit cut may put the startup fd above the soft limit. Its
\* close then adds no usable slot. Only replenish from surplus.
Refill == /\ probe = "served" /\ free > 1
          /\ free' = free - 1 /\ UNCHANGED <<probe, query>>
Stall == /\ probe = "received" /\ probe' = "expired"
         /\ UNCHANGED <<free, query>>
Pending == Full \/ probe \in {"prior","received","expired","behind","ordinary","backlog","deferred","recovered","restored","held"}
Deliver == /\ Pending /\ Cancel /\ probe \notin {"held","deferred"}
           /\ probe' = "closed" /\ free' = IF probe \in {"backlog","recovered","restored"} THEN free ELSE free + 1
NextProbe == Replace \/ Fragment \/ Finish \/ Eof
          \/ Refill \/ Observe \/ Reopen \/ Boundary \/ Discard \/ Accept \/ Classify \/ Handoff
          \/ Ordinary \/ During \/ Defer \/ Recover \/ Restore \/ Held \/ Standby \/ Stall \/ Deliver
Reserve == /\ IF Full THEN free = 0 ELSE free >= 1
           /\ (probe \notin {"startup","served"} /\ ~Pending => free >= 2)
           /\ (probe = "startup" => ENABLED (NextProbe /\ probe' = "closed"))
QueryStep == Cancel \/ Release \/ Prefix \/ Retry \/ Resume \/ Read \/ Leave \/ HalfClose
\* The cancellation barrier applies to the next Query. A completed
\* session can still terminate and release an open transaction.
Terminate == Full /\ peer = "pending" /\ Leave /\ UNCHANGED <<free, probe>>
Next == /\ UNCHANGED <<nested,setting>>
        /\ (Terminate \/ NextProbe \/ (~Pending /\ QueryStep /\ UNCHANGED <<free, probe>>))
Admission == probe = "fresh" => /\ ENABLED (Next /\ probe' = "client")
                                /\ ~ENABLED (Next /\ probe' = "closed")
FrameOrder == /\ (probe = "partial" => ENABLED (Next /\ Finish) /\ ENABLED (Next /\ Release))
              /\ (probe = "buffered" => ~ENABLED (Next /\ Release))
Service == /\ (probe = "startup" /\ free = 1 /\ peer = "waiting" =>
               ENABLED (Next /\ probe' = "received"))
           /\ (Pending => ~ENABLED (Next /\ probe' = "closed" /\ peer' # "cancelled"))
\* Delivery includes draining the bounded queue. Check priority at the
\* point of dispatch, not just eventual cancellation after a resume.
Priority == Pending => ~ENABLED (Next /\ Resume)
BoundaryOrder == probe = "prior" => /\ ~ENABLED (Next /\ Prefix)
                                    /\ ENABLED (Next /\ Discard)
DeferredOrder == Full => /\ ~ENABLED (Next /\ Prefix)
                         /\ ENABLED (Next /\ Reopen)
                         /\ (peer = "pending" => ENABLED (Next /\ Terminate))
                         /\ (probe = "full" => ENABLED (Next /\ Observe))
Drain == (probe \in {"startup","fresh"} \/ Pending) ~> probe \in {"client","closed","served"}
Spec == Init /\ WF_vars(Reopen) /\ WF_vars(Discard) /\ WF_vars(Classify) /\ WF_vars(Standby) /\ WF_vars(Deliver) /\ [][Next]_<<nested,setting,vars>> /\ WF_query(Release) /\ WF_query(Prefix)
        /\ WF_query(Resume) /\ WF_query(Read)
Once == LET completed == peer \in {"ready","done"}
            initial == IF setting THEN <<"begin","set">> ELSE <<"begin">>
            commands == IF nested THEN Append(Append(initial, "25001"), "begin") ELSE initial
            prefix == commands \o <<"update","commit">> \o (IF setting THEN <<"status">> ELSE <<>>) \o <<"idle">>
        IN /\ locked = (peer = "waiting")
           /\ (half => peer # "gone")
           /\ value = (IF holder = "commit" THEN 1 ELSE 0) + (IF completed THEN 2 ELSE 0)
           /\ (completed => holder # "active")
           /\ CASE peer = "pending" -> sent = <<>>
                [] peer = "waiting" -> sent = commands
                [] peer = "ready" -> sent = prefix
                [] peer = "done" -> sent = prefix \o <<value,"idle">>
                [] peer = "cancelled" -> sent = commands \o <<"57014","failed">>
                [] peer = "gone" -> sent \in {<<>>, commands}
Cancellable == peer = "waiting" => ENABLED (Next /\ Cancel /\ peer' = "cancelled")
Progress == <>(peer \in {"done","gone","cancelled"} /\ holder # "active")
====================================================================
