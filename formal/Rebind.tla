----------------------------- MODULE Rebind -----------------------------
\* One SELECT *, a single implicit unit at a time, one external ADD COLUMN.
\* Only Bind failures; discard until Sync is checked separately in Extended.
VARIABLES width, prepared, portal, event
vars == <<width, prepared, portal, event>>
Init == /\ width = 2 /\ prepared = 0 /\ portal = 0 /\ event = "idle"

Parse == /\ event # "error" /\ event' = "parse"
         /\ prepared' = width /\ UNCHANGED <<width, portal>>
Bind == /\ event # "error"
        /\ IF prepared = width
           THEN /\ portal' = width /\ event' = "bound"
           ELSE /\ portal' = 0 /\ event' = "error"
        /\ UNCHANGED <<width, prepared>>
Sync == /\ event' = "idle" /\ portal' = 0
        /\ UNCHANGED <<prepared, width>>
SimpleQuery == /\ event = "idle" /\ prepared' = 0
               /\ UNCHANGED <<width, portal, event>>
AddColumn == /\ event = "idle" /\ width = 2 /\ width' = 3
             /\ UNCHANGED <<prepared, portal, event>>

Next == Parse \/ Bind \/ Sync \/ SimpleQuery \/ AddColumn
Spec == Init /\ [][Next]_vars
NoStalePortal == /\ portal = 0 \/ portal = width
                 /\ event = "idle" => portal = 0
Lifetime == [][event # "idle" /\ event' = "idle" => prepared' = prepared]_vars
Revalidate == [][event' \in {"bound", "error"} =>
                  /\ (event' = "bound" <=> prepared = width)
                  /\ (event' = "bound" => portal' = prepared)
                  /\ prepared' = prepared]_vars
=========================================================================
