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
\* After disk loss visible holds the requested cut until installation.
\* A pending PUT of 2 can still finish during the dependency GETs for 1.
LoseDisk == /\ phase \in {"ack", "retry", "caught"} /\ phase' = "fetch"
            /\ visible' = remote /\ UNCHANGED <<disk, remote, crash>>
LatePut == /\ phase = "fetch" /\ ~crash /\ remote = 1 /\ remote' = 2
           /\ UNCHANGED <<phase, disk, visible, crash>>
Recheck == /\ phase = "fetch"
           /\ phase' = IF visible = remote \/ Fault = "stale" THEN "restored" ELSE "refused"
           /\ visible' = IF Fault = "surplus" THEN disk ELSE visible
           /\ UNCHANGED <<disk, remote, crash>>
Next == Commit \/ Finish \/ Retry \/ LoseDisk \/ LatePut \/ Recheck
        \/ (phase \in {"restored", "refused"} /\ UNCHANGED vars)
Boundary == /\ (phase = "restored" => visible = remote)
            /\ (phase = "refused" => visible # remote)
            /\ (phase \in {"held", "ack", "retry", "caught"} =>
                /\ visible = disk
                /\ remote = CASE phase = "caught" -> 3
                              [] phase = "retry" /\ ~crash -> 2
                              [] OTHER -> 1)
Cases == /\ (phase # "restored" \/ PrintT(<<"restored", crash, visible>>))
         /\ (phase # "refused" \/ PrintT(<<"refused", visible, remote>>))
=======================================================================
