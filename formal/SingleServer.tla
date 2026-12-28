------------------------- MODULE SingleServer --------------------------
EXTENDS Naturals, TLC
\* One selected SQL transaction, a second pinned for upload and a third
\* committed during that PUT. The worker can crash or finish and catch up.
CONSTANT Fault
VARIABLES phase, disk, remote, visible, crash
vars == <<phase, disk, remote, visible, crash>>
Init == /\ phase = "held" /\ disk = 2 /\ remote = 1
        /\ visible = disk /\ crash \in BOOLEAN
Commit == /\ phase = "held" /\ phase' = "ack"
          /\ disk' = 3 /\ visible' = 3
          /\ remote' = IF Fault = "early" THEN 3 ELSE remote
          /\ UNCHANGED crash
Finish == /\ phase = "ack" /\ phase' = "retry"
          /\ remote' = IF crash THEN remote ELSE 2
          /\ visible' = IF crash /\ Fault = "rewind" THEN remote ELSE disk
          /\ UNCHANGED <<crash, disk>>
Retry == /\ phase = "retry" /\ phase' = "caught"
         /\ remote' = IF Fault = "drop" THEN remote ELSE disk
         /\ UNCHANGED <<disk, visible, crash>>
LoseDisk == /\ phase \in {"ack", "retry", "caught"} /\ phase' = "restored"
            /\ visible' = IF Fault = "surplus" THEN disk ELSE remote
            /\ UNCHANGED <<disk, remote, crash>>
Next == Commit \/ Finish \/ Retry \/ LoseDisk \/ (phase = "restored" /\ UNCHANGED vars)
Boundary == /\ visible = IF phase = "restored" THEN remote ELSE disk
            /\ remote = CASE phase = "caught" -> 3
                          [] phase = "retry" /\ ~crash -> 2
                          [] phase = "restored" -> remote
                          [] OTHER -> 1
Cases == phase # "restored" \/ PrintT(<<"restored", crash, visible>>)
=======================================================================
