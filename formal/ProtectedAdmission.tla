---------------------- MODULE ProtectedAdmission ----------------------
EXTENDS TLC

\* One foreground slot. A and B can submit again after every finish.
\* One eligible work request, one optional cancellation of that waiter
\* and one optional recovery. Admission.tla covers expiry and resumption.
\* A's historical reader shares its source's turn. The lock waiter is
\* either another work session with a deadline or B awaiting an implicit
\* commit at Sync. The eligible work request may expire before it starts.
A == {"A1", "A2", "history:A"}
B == {"B"}
Sessions == A \cup B
Branch(s) == IF s \in A THEN A ELSE IF s \in B THEN B ELSE {}

VARIABLES queued, active, last, work, recovery, waiter
vars == <<queued, active, last, work, recovery, waiter>>
Init == /\ queued = {} /\ active = "" /\ last = ""
        /\ work = "waiting" /\ recovery = "idle" /\ waiter \in {"blocked", "held"}

Arrive == /\ \E s \in Sessions \ (queued \cup {active}) :
                 /\ s \notin B \/ waiter # "held"
                 /\ queued' = queued \cup {s}
          /\ UNCHANGED <<active, last, work, recovery, waiter>>

\* Prefer a different branch, even when the previous winner has a
\* second session waiting. Either branch may take the first grant.
StartProtected ==
    /\ active = ""
    /\ \E s \in queued :
        /\ Branch(s) # Branch(last) \/ queued \subseteq Branch(last)
        /\ active' = s /\ last' = s /\ queued' = queued \ {s}
    /\ UNCHANGED <<work, recovery, waiter>>

StartWork == /\ queued = {} /\ active = "" /\ work = "waiting"
             /\ active' = "work" /\ work' = "running"
             /\ UNCHANGED <<queued, last, recovery, waiter>>
Finish == /\ active # "" /\ active' = ""
          /\ work' = IF active = "work" THEN "done" ELSE work
          /\ UNCHANGED <<queued, last, recovery, waiter>>

RequestCancellation == /\ work = "waiting" /\ work' = "cancelling"
                       /\ UNCHANGED <<queued, active, last, recovery, waiter>>
Cancel == /\ work = "cancelling" /\ work' = "cancelled"
          /\ UNCHANGED <<queued, active, last, recovery, waiter>>
RequestRecovery == /\ recovery = "idle" /\ recovery' = "waiting"
                   /\ UNCHANGED <<queued, active, last, work, waiter>>
Recover == /\ recovery = "waiting" /\ recovery' = "done"
           /\ UNCHANGED <<queued, active, last, work, waiter>>

Sync == /\ waiter = "held" /\ waiter' = "released" /\ queued' = queued \cup B
        /\ UNCHANGED <<active, last, work, recovery>>
ExpireWork == /\ work = "waiting" /\ work' = "expired"
              /\ UNCHANGED <<queued, active, last, recovery, waiter>>
DenyWork == /\ work = "expired" /\ work' = "denied"
            /\ UNCHANGED <<queued, active, last, recovery, waiter>>

Foreground == StartProtected \/ StartWork \/ Finish
Expire == /\ waiter = "blocked" /\ waiter' = "expired" /\ UNCHANGED <<queued, active, last, work, recovery>>
Deny == /\ waiter = "expired" /\ waiter' = "denied" /\ UNCHANGED <<queued, active, last, work, recovery>>
Reserved == Cancel \/ Recover \/ Deny \/ DenyWork
Next == Arrive \/ RequestCancellation \/ RequestRecovery \/ Foreground \/ Reserved \/ Expire \/ ExpireWork \/ Sync
\* Assume service, never fairness for a particular branch or session.
Spec == Init /\ [][Next]_vars /\ WF_vars(Foreground) /\ WF_vars(Reserved)

Reserve ==
    /\ (waiter = "held" => ENABLED Sync)
    /\ (work = "expired" => ENABLED DenyWork)
    /\ (waiter = "expired" => ENABLED Deny)
    /\ (recovery = "waiting" => ENABLED Recover)
    /\ (work = "cancelling" => ENABLED Cancel)
    /\ (active = "" /\ queued = {} /\ work = "waiting" => ENABLED StartWork)

Priority == [][
    /\ (waiter = "held" /\ waiter' = "released" => B \subseteq queued')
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
    /\ (work = "expired" ~> work = "denied")
    /\ (waiter = "expired" ~> waiter = "denied")
    /\ (active # "" ~> active = "")
    /\ (\A b \in {A, B} : (queued \cap b # {} /\ active \notin b) ~> active \in b)
    /\ (work = "cancelling" ~> work = "cancelled")
    /\ (recovery = "waiting" ~> recovery = "done")
    /\ (<>[](queued = {}) => <>(work \in {"done", "cancelled", "denied"}))

Cases == [][
    /\ (queued # {} /\ active \in A /\ waiter = "held" /\ waiter' = "released") => PrintT("busy Sync")
    /\ (queued # {} /\ active \in Sessions /\ work = "expired" /\ work' = "denied") => PrintT("queued expiry")
    /\ (queued # {} /\ active \in Sessions /\ waiter = "expired" /\ waiter' = "denied") => PrintT("busy expiry")
    /\ (queued = Sessions /\ work = "waiting" /\ last # "" /\ active' \in Sessions)
        => PrintT(<<last, active'>>)
    /\ (last # "" /\ active = "" /\ active' = "work") => PrintT("spare work")
    /\ (active # "" /\ recovery = "waiting" /\ recovery' = "done") => PrintT("busy recovery")
    /\ (active # "" /\ work = "cancelling" /\ work' = "cancelled") => PrintT("busy cancellation")
]_vars
=======================================================================
