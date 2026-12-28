---------------------- MODULE ProtectedAdmission ----------------------
EXTENDS TLC

\* One foreground slot. A and B can submit again after every finish.
\* One eligible work request, one optional cancellation of that waiter
\* and one optional recovery. Admission.tla covers expiry and resumption.
A == {"A1", "A2"}
B == {"B"}
Sessions == A \cup B
Branch(s) == IF s \in A THEN A ELSE IF s \in B THEN B ELSE {}

VARIABLES queued, active, last, work, recovery
vars == <<queued, active, last, work, recovery>>
Init == /\ queued = {} /\ active = "" /\ last = ""
        /\ work = "waiting" /\ recovery = "idle"

Arrive == /\ \E s \in Sessions \ (queued \cup {active}) : queued' = queued \cup {s}
          /\ UNCHANGED <<active, last, work, recovery>>

\* Prefer a different branch, even when the previous winner has a
\* second session waiting. Either branch may take the first grant.
StartProtected ==
    /\ active = ""
    /\ \E s \in queued :
        /\ Branch(s) # Branch(last) \/ queued \subseteq Branch(last)
        /\ active' = s /\ last' = s /\ queued' = queued \ {s}
    /\ UNCHANGED <<work, recovery>>

StartWork == /\ queued = {} /\ active = "" /\ work = "waiting"
             /\ active' = "work" /\ work' = "running"
             /\ UNCHANGED <<queued, last, recovery>>
Finish == /\ active # "" /\ active' = ""
          /\ work' = IF active = "work" THEN "done" ELSE work
          /\ UNCHANGED <<queued, last, recovery>>

RequestCancellation == /\ work = "waiting" /\ work' = "cancelling"
                       /\ UNCHANGED <<queued, active, last, recovery>>
Cancel == /\ work = "cancelling" /\ work' = "cancelled"
          /\ UNCHANGED <<queued, active, last, recovery>>
RequestRecovery == /\ recovery = "idle" /\ recovery' = "waiting"
                   /\ UNCHANGED <<queued, active, last, work>>
Recover == /\ recovery = "waiting" /\ recovery' = "done"
           /\ UNCHANGED <<queued, active, last, work>>

Foreground == StartProtected \/ StartWork \/ Finish
Next == Arrive \/ RequestCancellation \/ RequestRecovery \/ Foreground \/ Cancel \/ Recover
\* Assume service, never fairness for a particular branch or session.
Spec == Init /\ [][Next]_vars /\ WF_vars(Foreground) /\ WF_vars(Cancel \/ Recover)

Reserve ==
    /\ (recovery = "waiting" => ENABLED Recover)
    /\ (work = "cancelling" => ENABLED Cancel)
    /\ (active = "" /\ queued = {} /\ work = "waiting" => ENABLED StartWork)

Priority == [][
    /\ (active # "" => active' \in {active, ""})
    /\ (active = "" /\ active' = "work" => queued = {} /\ work = "waiting")
]_vars
FairShare == [][
    IF active = "" /\ active' \in Sessions THEN
        /\ active' \in queued /\ last' = active'
        /\ (last \in A /\ "B" \in queued => active' \in B)
        /\ (last \in B /\ queued \cap A # {} => active' \in A)
    ELSE UNCHANGED last
]_vars

Progress ==
    /\ (active # "" ~> active = "")
    /\ (\A b \in {A, B} : (queued \cap b # {} /\ active \notin b) ~> active \in b)
    /\ (work = "cancelling" ~> work = "cancelled")
    /\ (recovery = "waiting" ~> recovery = "done")
    /\ (<>[](queued = {}) => <>(work \in {"done", "cancelled"}))

Cases == [][
    /\ (queued = Sessions /\ work = "waiting" /\ last # "" /\ active' \in Sessions)
        => PrintT(<<last, active'>>)
    /\ (last # "" /\ active = "" /\ active' = "work") => PrintT("spare work")
    /\ (active # "" /\ recovery = "waiting" /\ recovery' = "done") => PrintT("busy recovery")
    /\ (active # "" /\ work = "cancelling" /\ work' = "cancelled") => PrintT("busy cancellation")
]_vars
=======================================================================
