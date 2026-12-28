--------------------------- MODULE Returning ---------------------------
EXTENDS Naturals
\* One bound three-row INSERT, one implicit cycle. Each Execute may ask
\* for zero (drain) through four rows. Close discards only unread output.
VARIABLES state, position, staged, published, count, event
vars == <<state, position, staged, published, count, event>>

Init == /\ state = "bound" /\ position = 0 /\ staged = 0
        /\ published = 0 /\ count = 0 /\ event = "bind"

Fetch(n) ==
    LET left == 3 - position
        capped == n # 0 /\ n <= left
    IN  /\ state \in {"bound", "open"}
        /\ state' = "open"
        /\ count' = IF capped THEN n ELSE left
        /\ position' = position + count'
        /\ staged' = 3
        /\ event' = IF capped THEN "suspend" ELSE "complete"
        /\ UNCHANGED published

Close == /\ state \in {"bound", "open"} /\ state' = "closed"
         /\ event' = "close" /\ staged' = staged
         /\ UNCHANGED <<position, published, count>>

\* A rejected first execution (late duplicate) or a later failing command.
Error == /\ state \in {"bound", "open", "closed"}
         /\ state' = "failed" /\ event' = "error" /\ staged' = 0
         /\ UNCHANGED <<position, published, count>>

Sync == /\ state # "done" /\ state' = "done" /\ event' = "sync"
        /\ published' = staged /\ staged' = 0
        /\ UNCHANGED <<position, count>>

Next == (\E n \in 0..4 : Fetch(n)) \/ Close \/ Error \/ Sync
        \/ (state = "done" /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars

PrivateUntilSync == [][event' # "sync" => UNCHANGED published]_vars
WholeBatch == state = "open" => staged = 3
KeepWrites == [][event' = "close" => UNCHANGED staged]_vars
Completion == [][event' = "complete" => count' = 3 - position /\ position' = 3]_vars
AtomicSync == [][event' = "sync" => published' = (IF position > 0 /\ state # "failed" THEN 3 ELSE 0)]_vars
========================================================================
