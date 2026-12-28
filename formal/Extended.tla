---------------------------- MODULE Extended ----------------------------
\* One connection, one Boolean row, an implicit cycle or BEGIN at its start.
\* Savepoints, intermediate transaction boundaries and COPY are out of scope.
VARIABLES block, discard, committed, staged, event
vars == <<block, discard, committed, staged, event>>

Init == /\ block = "idle" /\ discard = FALSE
        /\ committed = FALSE /\ staged = FALSE /\ event = "start"

Begin == /\ block = "idle" /\ ~discard
         /\ block' = "explicit" /\ event' = "begin"
         /\ UNCHANGED <<discard, committed, staged>>

Write == /\ ~discard /\ block # "failed"
         /\ block' = IF block = "idle" THEN "implicit" ELSE block
         /\ staged' = ~staged /\ event' = "write"
         /\ UNCHANGED <<discard, committed>>

\* A flushed command may be followed by a Simple Query in BEGIN.
\* Neither its ReadyForQuery nor an empty Parse consumes the staged row.
Preserve == /\ ~discard /\ block \in {"explicit", "implicit"}
            /\ \/ event' \in {"flush", "emptyParse"}
               \/ block = "explicit" /\ event' = "simpleSet"
            /\ UNCHANGED <<block, discard, committed, staged>>

Error == /\ ~discard
         /\ block' = IF block \in {"explicit", "failed"} THEN "failed" ELSE "implicit"
         /\ discard' = TRUE /\ event' = "error"
         /\ UNCHANGED <<committed, staged>>

Skip == /\ discard /\ event' = "ignored"
        /\ UNCHANGED <<block, discard, committed, staged>>

Sync == /\ event' = "sync" /\ discard' = FALSE
        /\ IF block = "implicit"
           THEN /\ block' = "idle"
                /\ committed' = IF discard THEN committed ELSE staged
                /\ staged' = committed'
           ELSE UNCHANGED <<block, committed, staged>>

\* A deferred constraint can first fail at the implicit commit inside Sync.
DeferredFailure == /\ block = "implicit" /\ ~discard
                   /\ event' = "sync_error" /\ block' = "idle"
                   /\ staged' = committed /\ UNCHANGED <<committed, discard>>

Finish == /\ ~discard /\ block \in {"explicit", "failed"}
          /\ event' \in {"commit", "rollback"}
          /\ committed' = IF event' = "commit" /\ block = "explicit"
                          THEN staged ELSE committed
          /\ staged' = committed' /\ block' = "idle"
          /\ UNCHANGED discard

Next == Begin \/ Write \/ Preserve \/ Error \/ Skip \/ Sync \/ DeferredFailure \/ Finish
Spec == Init /\ [][Next]_vars

DiscardUntilSync == [][discard /\ event' # "sync" =>
                       UNCHANGED <<block, discard, committed, staged>>]_vars
PublishOnlyOnSuccess == [][committed' # committed =>
                            /\ ~discard /\ committed' = staged
                            /\ \/ block = "explicit" /\ event' = "commit"
                               \/ block = "implicit" /\ event' = "sync"]_vars
SyncBoundary == [][event' = "sync" =>
                    /\ discard' = FALSE
                    /\ block' = (IF block = "implicit" THEN "idle" ELSE block)
                    /\ (block = "implicit" /\ ~discard => committed' = staged)]_vars
FailedSync == [][event' = "sync_error" =>
                 block' = "idle" /\ ~discard' /\ committed' = committed]_vars
PendingWrite == [][event' \in {"flush", "emptyParse", "simpleSet"} =>
                     UNCHANGED <<block, discard, committed, staged>>]_vars
IdleIsClean == block = "idle" => ~discard /\ committed = staged
=========================================================================
