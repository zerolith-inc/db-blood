-------------------------- MODULE PortalError --------------------------
\* One explicit transaction and one unnamed portal. A recovery command
\* represents either ROLLBACK or COMMIT (also rolls back in E).
\* Extended checks publication. Here we observe the portal left at each
\* failure boundary and probe it through repeated Sync in the failed block.
VARIABLES tx, portal, discard, action, reply
vars == <<tx, portal, discard, action, reply>>
Init == /\ tx = "T" /\ portal = "absent" /\ discard = FALSE
        /\ action = "begin" /\ reply = "T"

BindEnd == /\ tx # "I" /\ ~discard /\ action' = "bindEnd"
           /\ portal' = "end" /\ reply' = "bound"
           /\ UNCHANGED <<tx, discard>>

BindRows == /\ tx = "T" /\ ~discard /\ action' = "bindRows"
            /\ portal' = "rows" /\ reply' = "bound"
            /\ UNCHANGED <<tx, discard>>

\* Simple Query reports failed ReadyForQuery directly. Its temporary
\* portal only replaces the previous descriptor after analysis.
SimpleFailure == /\ tx = "T" /\ ~discard /\ tx' = "E" /\ discard' = FALSE
                 /\ action' \in {"simpleAnalysis", "simpleInsert"}
                 /\ reply' = "E"
                 /\ portal' = IF action' = "simpleInsert" \/ portal = "end"
                              THEN "command" ELSE portal

\* A Parse or lookup error leaves the descriptor. A planning failure
\* follows replacement but precedes the command tag. A read-only locking
\* SELECT fails during Bind after the tag but before row setup. Formats are checked
\* after the row descriptor exists. Execute errors follow successful Bind.
Fail == /\ ~discard /\ tx # "I"
        /\ action' \in IF tx = "T" THEN {"parse", "lookup", "plan", "formats",
                                         "lockStart", "executeRows", "executeCommand"}
                       ELSE {"parse", "lookup"}
        /\ tx' = "E" /\ discard' = TRUE /\ reply' = "error"
        /\ portal' = CASE action' = "plan" -> "empty"
                        [] action' \in {"formats", "executeRows"} -> "rows"
                        [] action' \in {"lockStart", "executeCommand"} -> "command"
                        [] OTHER -> IF tx = "T" /\ portal = "end" THEN "command" ELSE portal

Skip == /\ discard /\ action' = "ignored" /\ reply' = "none"
        /\ UNCHANGED <<tx, portal, discard>>
Sync == /\ action' = "sync" /\ reply' = tx /\ discard' = FALSE
        /\ UNCHANGED <<tx, portal>>

Probe == /\ tx = "E" /\ ~discard /\ action' \in {"describe", "execute"}
         /\ reply' = CASE portal = "absent" -> "34000"
                       [] portal = "rows" -> "25P02"
                       [] action' = "describe" -> "NoData"
                       [] portal = "empty" -> "EmptyQueryResponse"
                       [] portal = "end" -> "ROLLBACK"
                       [] OTHER -> "25P02"
         /\ discard' = (reply' \in {"34000", "25P02"})
         /\ IF reply' = "ROLLBACK"
            THEN /\ tx' = "I" /\ portal' = "absent"
            ELSE UNCHANGED <<tx, portal>>

Next == BindEnd \/ BindRows \/ SimpleFailure \/ Fail \/ Skip \/ Sync \/ Probe
Spec == Init /\ [][Next]_vars

Recovery == [][/\ (tx = "T" /\ tx' = "E" => portal' # "end")
               /\ (tx = "E" /\ portal # "end" /\ portal' = "end" => action' = "bindEnd")
               /\ (tx = "E" /\ action' = "execute" =>
                    (tx' = "I") <=> (portal = "end"))
               /\ (tx = "E" /\ portal = "end" /\ action' # "execute" => portal' = "end")
               /\ (discard \/ action' = "sync" => UNCHANGED <<tx, portal>>)]_vars
SimpleBoundary == [][/\ (action' = "simpleAnalysis" =>
                           portal' = IF portal = "end" THEN "command" ELSE portal)
                     /\ (action' = "simpleInsert" => portal' = "command")
                     /\ (action' \in {"simpleAnalysis", "simpleInsert"} =>
                           tx' = "E" /\ ~discard')]_vars
FailureStage == [][/\ (action' \in {"parse", "lookup"} /\ portal = "end" /\ tx = "T" =>
                         portal' = "command")
                   /\ (action' = "plan" => portal' = "empty")
                   /\ (action' \in {"formats", "executeRows"} => portal' = "rows")
                   /\ (action' \in {"lockStart", "executeCommand"} => portal' = "command")
                   /\ (action' = "execute" /\ portal \in {"command", "rows"} => reply' = "25P02")
                   /\ (action' = "execute" /\ portal = "empty" => reply' = "EmptyQueryResponse")
                   /\ (action' = "describe" /\ portal # "absent" =>
                         reply' = IF portal = "rows" THEN "25P02" ELSE "NoData")]_vars
========================================================================
