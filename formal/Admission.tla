---------------------------- MODULE Admission ----------------------------
EXTENDS Naturals

\* One shared foreground slot, one main request, two one-row fetches on
\* the same portal and an independent recovery request. Loss is permanent
\* for this identity. "queued" includes requests already on the wire.
VARIABLES main, agent, rows, valid, recovery
vars == <<main, agent, rows, valid, recovery>>

Init == /\ main = "idle" /\ agent = "queued" /\ rows = 0
        /\ valid = TRUE /\ recovery = "idle"

RequestMain == /\ main = "idle" /\ main' = "waiting"
               /\ UNCHANGED <<agent, rows, valid, recovery>>
StartMain == /\ main = "waiting" /\ agent # "active"
             /\ main' = "active"
             /\ UNCHANGED <<agent, rows, valid, recovery>>
FinishMain == /\ main = "active" /\ main' = "done"
              /\ UNCHANGED <<agent, rows, valid, recovery>>

StartFetch == /\ agent = "queued" /\ valid
              /\ main \notin {"waiting", "active"}
              /\ agent' = "active"
              /\ UNCHANGED <<main, rows, valid, recovery>>
FinishFetch == /\ agent = "active" /\ rows' = rows + 1
               /\ agent' = IF rows = 0 THEN "suspended" ELSE "done"
               /\ UNCHANGED <<main, valid, recovery>>
Resume == /\ agent = "suspended" /\ agent' = "queued"
          /\ UNCHANGED <<main, rows, valid, recovery>>
Deny == /\ agent = "queued" /\ ~valid /\ agent' = "denied"
        /\ UNCHANGED <<main, rows, valid, recovery>>
Expire == /\ valid /\ valid' = FALSE
          /\ UNCHANGED <<main, agent, rows, recovery>>

RequestRecovery == /\ recovery = "idle" /\ recovery' = "waiting"
                   /\ UNCHANGED <<main, agent, rows, valid>>
Recover == /\ recovery = "waiting" /\ recovery' = "done"
           /\ UNCHANGED <<main, agent, rows, valid>>

\* Arrival, resumption and expiry are optional. Only service is fair.
Service == StartMain \/ FinishMain \/ StartFetch \/ FinishFetch \/ Deny \/ Recover
Next == RequestMain \/ RequestRecovery \/ Resume \/ Expire \/ Service
        \/ (/\ main = "done" /\ recovery = "done"
            /\ agent \in {"done", "denied"} /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars /\ WF_vars(Service)

Capacity == /\ ~(main = "active" /\ agent = "active")
            /\ (recovery = "waiting" => ENABLED Recover)
            /\ (agent = "queued" /\ valid /\ main \in {"idle", "done"}
                => ENABLED StartFetch)
\* Denial in this model is solely an authorization outcome, never a queue policy.
Denial == agent = "denied" => ~valid
Dispatch == [][(agent # "active" /\ agent' = "active")
               => (valid /\ main \notin {"waiting", "active"})]_vars
Output == [][(rows' # rows) => (agent = "active" /\ rows' = rows + 1
                               /\ agent' # "active")]_vars
Completion == \A n \in 0..1 : (agent = "active" /\ rows = n) ~> (rows = n + 1)
Progress == /\ (main = "waiting" ~> main = "done")
            /\ (recovery = "waiting" ~> recovery = "done")
            /\ (agent = "queued" ~> agent \in {"active", "denied"})
            /\ ((agent = "queued" /\ ~valid) ~> agent = "denied")
=============================================================================
