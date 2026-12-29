-------------------------- MODULE TcpDecision --------------------------
EXTENDS TLC
\* 1 and 3 have synced AB. Both published A. One outstanding request,
\* at most one exchange fault and one promotion of 2 with a restarted peer.
VARIABLES op, fault, phase, cut, authorized, atCut, voter, reply, leader
vars == <<op, fault, phase, cut, authorized, atCut, voter, reply, leader>>
Result == IF op = "publish" THEN "AB" ELSE "A"
Init == /\ op \in {"publish", "fresh"}
        /\ fault \in {"none", "wrong request", "old echo", "lost echo", "lost reply", "wrong reply"}
        /\ phase = "request" /\ cut = "none"
        /\ authorized = "" /\ atCut = "" /\ reply = ""
        /\ voter = "A" /\ leader = IF op = "publish" THEN "pending" ELSE "A"

\* A restart of 3 releases its serialized ballot and closes its socket.
\* A restart of 1 leaves that ballot unchanged but ends the client call.
Promote == /\ cut = "none" /\ phase \notin {"done", "success"}
           /\ cut' \in {"dead 1", "dead 3"} /\ atCut' = authorized
           /\ UNCHANGED <<op, fault, phase, authorized, voter, reply, leader>>

\* A delayed request can still reach an unchanged 3 and elicit a challenge.
Request == /\ phase = "request"
           /\ phase' = IF cut = "dead 3" THEN "done" ELSE "challenge"
           /\ UNCHANGED <<op, fault, cut, authorized, atCut, voter, reply, leader>>

\* An echo may leave 1 even for a closed socket. Only a still-serialized
\* exchange can freeze a result. It does not yet make publication durable.
Confirm == /\ phase = "challenge"
           /\ LET echo == cut # "dead 1" /\ fault # "wrong request" IN
              /\ phase' = IF echo THEN "echo" ELSE "done"
              /\ authorized' = IF echo /\ cut # "dead 3" THEN Result ELSE ""
           /\ UNCHANGED <<op, fault, cut, atCut, voter, reply, leader>>

ReceiveEcho == /\ phase = "echo"
               /\ phase' = IF cut # "dead 3" /\ fault \notin {"old echo", "lost echo"}
                           THEN "matched" ELSE "done"
               /\ (cut = "dead 1" /\ phase' = "matched" /\ authorized = "AB")
                    => PrintT("TCP echo after death")
               /\ UNCHANGED <<op, fault, cut, authorized, atCut, voter, reply, leader>>

\* These markers belong to the original exchange, not the promoted pair.
PersistVoter == /\ phase = "matched"
                /\ phase' = IF cut = "dead 3" THEN "done" ELSE "durable"
                /\ voter' = IF cut = "dead 3" THEN voter ELSE authorized
                /\ UNCHANGED <<op, fault, cut, authorized, atCut, reply, leader>>
Send == /\ phase = "durable"
        /\ phase' = IF cut = "dead 3" THEN "done" ELSE "reply"
        /\ reply' = IF cut = "dead 3" THEN "" ELSE authorized
        /\ UNCHANGED <<op, fault, cut, authorized, atCut, voter, leader>>

\* Only the original waiter can use an exact, already issued reply.
Validate == /\ phase = "reply"
            /\ phase' = IF cut # "dead 1" /\ fault \notin {"lost reply", "wrong reply"}
                        THEN "validated" ELSE "done"
            /\ UNCHANGED <<op, fault, cut, authorized, atCut, voter, reply, leader>>
Mirror == /\ phase = "validated"
          /\ phase' = IF cut = "dead 1" THEN "done" ELSE "mirrored"
          /\ leader' = IF cut = "dead 1" THEN leader ELSE reply
          /\ UNCHANGED <<op, fault, cut, authorized, atCut, voter, reply>>
Respond == /\ phase = "mirrored"
           /\ phase' = IF cut = "dead 1" THEN "done" ELSE "success"
           /\ UNCHANGED <<op, fault, cut, authorized, atCut, voter, reply, leader>>

Next == Promote \/ Request \/ Confirm \/ ReceiveEcho \/ PersistVoter \/ Send
        \/ Validate \/ Mirror \/ Respond
        \/ (phase \in {"done", "success"} /\ UNCHANGED vars)

NoLateDecision == cut # "none" => authorized = atCut
BoundRequest == authorized # "" => fault # "wrong request" /\ authorized = Result
SameExchange == phase = "matched" => authorized = Result /\ fault \notin {"old echo", "lost echo"}
PublishedBeforeReply == reply # "" => voter = reply /\ reply = authorized
ExactReply == phase = "validated" => reply = Result /\ fault \notin {"lost reply", "wrong reply"}
ReadFence == op = "publish" /\ (reply = "" \/ fault \in {"lost reply", "wrong reply"}
                             \/ phase \in {"reply", "validated"}) => leader = "pending"
DurableSuccess == phase = "success" => cut # "dead 1" /\ leader = Result /\ reply = Result

Witnesses == /\ (phase = "reply" /\ cut = "dead 1" /\ atCut = "AB" /\ voter = "AB"
                 /\ leader = "pending") => PrintT("TCP delayed publication")
             /\ (phase = "echo" /\ cut = "dead 3" /\ authorized = "") => PrintT("TCP closed exchange")
             /\ (phase = "success" /\ cut = "none") => PrintT(<<"TCP success", op>>)
=============================================================================
