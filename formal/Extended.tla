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

\* Parse, Bind and Describe may open a transaction without executing.
\* Replacing a portal cannot undo a previous Execute.
Analyze == /\ ~discard /\ block # "failed"
           /\ block' = IF block = "idle" THEN "analysis" ELSE block
           /\ event' = "analyze" /\ UNCHANGED <<discard, committed, staged>>

\* A read Execute establishes the same boundary as a write.
Read == /\ ~discard /\ block = "analysis"
        /\ block' = "implicit" /\ event' = "read"
        /\ UNCHANGED <<discard, committed, staged>>

\* Model an empty Simple Query. Check actual INSERT publication on the wire.
Simple == /\ ~discard /\ block \in {"analysis", "implicit"}
          /\ discard' = (block = "implicit")
          /\ block' = IF discard' THEN "implicit" ELSE "idle"
          /\ event' = "simple" /\ UNCHANGED <<committed, staged>>

Write == /\ ~discard /\ block # "failed"
         /\ block' = IF block \in {"idle", "analysis"} THEN "implicit" ELSE block
         /\ staged' = ~staged /\ event' = "write"
         /\ UNCHANGED <<discard, committed>>

\* A flushed command may be followed by a Simple Query in BEGIN.
\* Neither its ReadyForQuery nor an empty Parse consumes the staged row.
Preserve == /\ ~discard /\ block \in {"explicit", "implicit", "analysis"}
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
        /\ IF block \in {"analysis", "implicit"}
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

Next == Analyze \/ Read \/ Simple \/ Begin \/ Write \/ Preserve \/ Error \/ Skip \/ Sync \/ DeferredFailure \/ Finish
Spec == Init /\ [][Next]_vars

DiscardUntilSync == [][discard /\ event' # "sync" =>
                       UNCHANGED <<block, discard, committed, staged>>]_vars
PublishOnlyOnSuccess == [][committed' # committed =>
                            /\ ~discard /\ committed' = staged
                            /\ \/ block = "explicit" /\ event' = "commit"
                               \/ block = "implicit" /\ event' = "sync"]_vars
SyncBoundary == [][event' = "sync" =>
                    /\ discard' = FALSE
                    /\ block' = (IF block \in {"analysis", "implicit"} THEN "idle" ELSE block)
                    /\ (block = "implicit" /\ ~discard => committed' = staged)]_vars
FailedSync == [][event' = "sync_error" =>
                 block' = "idle" /\ ~discard' /\ committed' = committed]_vars
PendingWrite == [][event' \in {"flush", "emptyParse", "simpleSet"} =>
                     UNCHANGED <<block, discard, committed, staged>>]_vars
SimpleBoundary == [][event' = "simple" =>
                      IF block = "analysis" THEN block' = "idle" /\ ~discard'
                      ELSE discard' /\ block' = "implicit"]_vars
IdleIsClean == block \in {"idle", "analysis"} => ~discard /\ committed = staged
=========================================================================
