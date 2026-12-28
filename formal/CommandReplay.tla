------------------------- MODULE CommandReplay -------------------------
EXTENDS TLC

\* One CLI journal entry for branch drop or TTL. The caller has already
\* resolved "trial" to A. Its name may be reused once, even before sync.
\* RequestRecovery checks the server decision. Here delivery only determines
\* whether a later request show can find a result. All sends lose their reply.
\* format describes the directory observed at preparation, never a caller
\* option. A foreign record can coexist with an otherwise exact match.
Command(args) ==
    [format |-> "ZCJ2", db |-> 1, principal |-> 1, request |-> 1,
     name |-> "trial", args |-> args]
Bind(cmd, id) == [cmd |-> cmd, target |-> id]
Empty == Bind(Command("none"), "none")

\* original, input and cause are test observations, never the client's journal.
VARIABLES original, owner, phase, draft, disk, cause, delivered, input
vars == <<original, owner, phase, draft, disk, cause, delivered, input>>
Init ==
    /\ original \in {Command("drop"), Command("ttl 10")}
    /\ owner = "A" /\ phase = "resolved" /\ draft = Bind(original, owner)
    /\ disk = Empty /\ delivered = FALSE /\ cause = <<>> /\ input = Empty

Reuse ==
    /\ owner = "A" /\ owner' = "B"
    /\ UNCHANGED <<original, phase, draft, disk, cause, delivered, input>>

Persist ==
    /\ phase = "resolved" /\ disk' = draft /\ phase' = "ready"
    /\ UNCHANGED <<original, owner, draft, cause, delivered, input>>

Send ==
    /\ phase = "ready" /\ phase' = "sent"
    /\ UNCHANGED <<original, owner, draft, disk, cause, delivered, input>>

\* Restart loses volatile state before or after sync, or during send.
\* Delivery without a reply and loss before delivery are distinct schedules.
Interrupt ==
    /\ phase \in {"resolved", "ready", "sent"}
    /\ \E loss \in (CASE phase = "sent" -> {"lost request", "lost response"}
                      [] phase = "ready" -> {"after sync"}
                      [] OTHER -> {"before sync"}) :
          /\ cause' = <<loss, owner>>
          /\ delivered' = (delivered \/ loss = "lost response")
    /\ phase' = "retry" /\ draft' = Empty
    /\ UNCHANGED <<original, owner, disk, input>>

LoseRecord ==
    /\ phase = "retry" /\ disk # Empty /\ disk' = Empty
    /\ UNCHANGED <<original, owner, phase, draft, cause, delivered, input>>

\* Try to recover this entry by name. An unrelated request can start its
\* own entry, but cannot borrow this one, even with the same local IDs.
Resume(cmd) ==
    LET saved == disk.cmd
        matches == /\ disk # Empty
                   /\ cmd.format = "ZCJ2" /\ saved.db = cmd.db
                   /\ saved.principal = cmd.principal /\ saved.request = cmd.request
                   /\ saved.name = cmd.name /\ saved.args = cmd.args
    IN /\ phase = "retry"
       /\ phase' = IF matches THEN "ready" ELSE "refused"
       /\ draft' = IF matches THEN disk ELSE Empty
       /\ UNCHANGED <<original, owner, disk, cause, delivered>>

\* Without a journal the caller can supply the full original request by ID,
\* or query its outcome. An unknown lookup never authorizes a new resolution.
Supply(cmd, id) ==
    /\ phase = "retry" /\ disk = Empty
    /\ phase' = "resolved" /\ draft' = Bind(cmd, id)
    /\ UNCHANGED <<original, owner, disk, cause, delivered>>
Lookup ==
    /\ phase = "retry" /\ disk = Empty
    /\ phase' = IF delivered THEN "found" ELSE "unknown"
    /\ UNCHANGED <<original, owner, draft, disk, cause, delivered>>

Inputs == {original, [original EXCEPT !.format = "mixed"], [original EXCEPT !.format = "ZCJ1"], [original EXCEPT !.db = 2],
           [original EXCEPT !.principal = 2], [original EXCEPT !.request = 2],
           [original EXCEPT !.name = "other"], [original EXCEPT !.args = "ttl 20"]}
Next == Reuse \/ Persist \/ Send \/ Interrupt \/ LoseRecord
        \/ (\E cmd \in Inputs : input' = Bind(cmd, "name") /\ Resume(cmd))
        \/ (input' = Bind(original, "A") /\ Supply(original, "A"))
        \/ (input' = Bind(original, "show") /\ Lookup)
        \/ (phase \in {"refused", "found", "unknown"} /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars

\* Check the pre-send disk, not a record made durable in the send step.
BeforeSend == [][phase' = "sent" /\ phase # "sent" =>
    disk.target = "A" /\ disk.cmd = original /\ draft' = disk]_vars
Journal == disk = Empty \/ (disk.target = "A" /\ disk.cmd = original)
CanSend == phase = "ready" => ENABLED (Next /\ phase' = "sent")
Survives == [][phase # "retry" /\ phase' = "retry" => disk' = disk]_vars
\* Decide from the caller's original input, independently of the key
\* comparisons in Resume. Missing data must fail even before name reuse.
ByName == [][phase = "retry" /\ phase' # "retry" /\ input'.target = "name" =>
    /\ phase' = IF disk # Empty /\ input'.cmd = original THEN "ready" ELSE "refused"
    /\ disk' = disk]_vars
Outcome == [][phase = "retry" /\ phase' # "retry" /\ input'.target = "show" =>
    phase' = IF delivered THEN "found" ELSE "unknown"]_vars

\* Require interruption on A followed by replacement and a name retry.
Cases == [][
    /\ (phase = "retry" /\ phase' = "ready" /\ owner = "B" /\ original.args = "drop"
        /\ cause[2] = "A") => PrintT(cause[1])
    /\ (phase = "retry" /\ phase' = "refused" /\ disk # Empty /\ original.args = "ttl 10")
        => /\ (input'.cmd.db = 2 => PrintT("other database"))
           /\ (input'.cmd.args = "ttl 20" => PrintT("other arguments"))
    /\ (phase = "retry" /\ owner = "B" /\ disk = Empty /\ cause = <<"lost response", "A">>)
        => /\ (phase' = "refused" /\ input'.cmd = original => PrintT("missing record"))
           /\ (phase' = "found" => PrintT("outcome found"))
    /\ (phase = "ready" /\ phase' = "sent" /\ owner = "B" /\ input.target = "A"
        /\ cause = <<"lost response", "A">>)
        => PrintT("original ID")
    /\ (phase = "retry" /\ cause = <<"before sync", "A">> /\ phase' = "refused"
        /\ input'.cmd = original) => PrintT("before sync")
    /\ (phase = "retry" /\ cause = <<"lost request", "A">> /\ phase' = "unknown")
        => PrintT("outcome unknown")
]_vars
========================================================================
