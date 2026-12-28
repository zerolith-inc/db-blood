------------------------- MODULE BranchExpiry -------------------------
EXTENDS Naturals, Sequences, TLC

\* One name, initially A, reusable once as B. All pending operations target
\* A by ID. Time 1..4 spans both sides of the initial deadline 2 and of
\* the extended deadline 3. Zero means no deadline. A's metadata survives
\* retirement for stale requests. AuthorityRetry covers failover and grants.
VARIABLES now, owner, deadline, receipt, replay, attempts, drops,
          reader, write, descendant, cut
vars == <<now, owner, deadline, receipt, replay, attempts, drops,
          reader, write, descendant, cut>>

Init == /\ now = 1 /\ owner = "A" /\ deadline = 2
        /\ receipt = <<>> /\ replay = <<>> /\ attempts = <<>> /\ drops = 0
        /\ reader = "ready" /\ write = "pending"
        /\ descendant \in BOOLEAN /\ cut = TRUE

Tick == /\ now < 4 /\ now' = now + 1
        /\ UNCHANGED <<owner, deadline, receipt, replay, attempts, drops,
                       reader, write, descendant, cut>>

\* One PATCH with a lost reply, then one identical retry by the administrator.
Live == owner = "A" /\ (deadline = 0 \/ now < deadline)
Patch(op) ==
    /\ receipt = <<>>
    /\ deadline' = IF Live THEN (IF op = "clear" THEN 0 ELSE now + 2) ELSE deadline
    /\ receipt' = <<op, now, Live, deadline'>>
    /\ UNCHANGED <<now, owner, replay, attempts, drops, reader, write, descendant, cut>>
Retry ==
    /\ receipt # <<>> /\ replay = <<>>
    /\ replay' = receipt /\ deadline' = deadline
    /\ UNCHANGED <<now, owner, receipt, attempts, drops, reader, write, descendant, cut>>

\* Both contenders may run, including a stale cleanup after name reuse.
Retire(cause) ==
    /\ \A i \in DOMAIN attempts : attempts[i][1] # cause
    /\ attempts' = Append(attempts, <<cause, now>>)
    /\ owner' = IF owner = "A" THEN "free" ELSE owner
    /\ drops' = IF owner = "A" THEN drops + 1 ELSE drops
    /\ UNCHANGED <<now, deadline, receipt, replay, reader, write, descendant, cut>>
Expire == deadline # 0 /\ now >= deadline /\ Retire("expiry")
Reuse == /\ owner = "free" /\ owner' = "B"
         /\ UNCHANGED <<now, deadline, receipt, replay, attempts, drops,
                        reader, write, descendant, cut>>

\* A queued fetch and a separate pending write. Finish returns one pinned
\* batch and allows another dispatch. A descendant can outlive both.
Fetch == /\ reader \in {"ready", "A"}
         /\ reader' = IF Live THEN "running" ELSE "denied"
         /\ UNCHANGED <<now, owner, deadline, receipt, replay, attempts, drops,
                        write, descendant, cut>>
Finish == /\ reader = "running" /\ reader' = IF cut THEN "A" ELSE "missing"
          /\ UNCHANGED <<now, owner, deadline, receipt, replay, attempts, drops,
                         write, descendant, cut>>
Commit == /\ write = "pending"
          /\ write' = IF Live THEN "committed" ELSE "denied"
          /\ UNCHANGED <<now, owner, deadline, receipt, replay, attempts, drops,
                         reader, descendant, cut>>
Collect == /\ owner # "A" /\ cut /\ reader # "running" /\ ~descendant
           /\ cut' = FALSE
           /\ UNCHANGED <<now, owner, deadline, receipt, replay, attempts, drops,
                          reader, write, descendant>>

Next == Tick \/ Patch("clear") \/ Patch("extend") \/ Retry
        \/ Retire("delete") \/ Expire \/ Reuse \/ Fetch \/ Finish \/ Commit \/ Collect
        \/ (now = 4 /\ UNCHANGED vars)
\* No cleanup latency bound. Once due, the expiry worker eventually runs.
Spec == Init /\ [][Next]_vars /\ WF_vars(Expire)

\* Check accepted and refused operations against the pre-state, even
\* when the name still resolves to A during delayed cleanup.
Allowed == attempts = <<>> /\ ~(deadline > 0 /\ now >= deadline)
\* PatchBoundary handles the first request, ReplayStable checks the retry.
StableDeadline == [][receipt = receipt' /\ replay = replay' => deadline = deadline']_vars
\* A decision must still be available at and after expiry, including
\* the second retirement attempt targeting a name that has been reused.
NotTried(cause) == \A i \in DOMAIN attempts : attempts[i][1] # cause
MustDecide == /\ (write = "pending" => ENABLED (Next /\ Commit /\ write' # write))
              /\ (reader \in {"ready", "A"} => ENABLED (Next /\ Fetch /\ reader' # reader))
              /\ (receipt # <<>> /\ replay = <<>> => ENABLED (Next /\ Retry /\ replay' # replay))
              /\ (NotTried("delete") => ENABLED (Next /\ Retire("delete") /\ attempts' # attempts))
              /\ (NotTried("expiry") /\ deadline # 0 /\ now >= deadline => ENABLED (Next /\ Expire /\ attempts' # attempts))
              /\ (receipt = <<>> => \A op \in {"clear","extend"} : ENABLED (Next /\ Patch(op) /\ receipt' # <<>> /\ receipt'[1] = op))
PatchBoundary == [][receipt # receipt' =>
    /\ receipt'[2] = now /\ receipt'[3] = Allowed /\ receipt'[4] = deadline'
    /\ deadline' = CASE ~Allowed -> deadline
                     [] receipt'[1] = "extend" -> now + 2
                     [] OTHER -> 0]_vars
ReplayStable == [][replay # replay' =>
    replay' = receipt /\ UNCHANGED <<owner, deadline, receipt, drops>>]_vars
FetchBoundary == [][reader # reader' /\ reader \in {"ready", "A"} =>
    reader' = IF Allowed THEN "running" ELSE "denied"]_vars
WriteBoundary == [][write # write' =>
    write' = IF Allowed THEN "committed" ELSE "denied"]_vars
Pinned == /\ (descendant \/ reader = "running" \/ owner = "A") => cut
          /\ reader = "running" => ENABLED (Next /\ Finish)
PinnedResult == [][reader = "running" /\ reader' # reader => reader' = "A"]_vars
OneRetirement == /\ drops = IF attempts = <<>> THEN 0 ELSE 1
                 /\ (owner = "A") = (drops = 0)
                 /\ \A i \in DOMAIN attempts : attempts[i][1] = "expiry" =>
                       deadline # 0 /\ attempts[i][2] >= deadline
FreshIdentity == [][(owner = "B" \/ (owner = "free" /\ owner' # owner)) => owner' = "B"]_vars
Retires == (owner = "A" /\ deadline # 0 /\ now >= deadline) ~> (drops = 1)

\* Print the actual transition, so e.g. a fetch completed before reuse
\* cannot stand in for completion of a pinned batch after reuse.
Quiet == reader = "ready" /\ write = "pending" /\ ~descendant /\ owner = "A"
Cases == [][
    /\ (Quiet /\ receipt' # receipt /\ now <= 3) => PrintT(receipt')
    /\ (Quiet /\ now = 3 /\ replay' # replay /\ replay' = <<"extend", 1, TRUE, 3>>)
        => PrintT("retry at expiry")
    /\ (Quiet /\ now = 2 /\ deadline = 3 /\ replay = <<>> /\ reader' = "running")
        => PrintT("extended")
    /\ (Quiet /\ now = 4 /\ deadline = 0 /\ replay = <<>> /\ reader' = "running")
        => PrintT("cleared")
    /\ (now = 2 /\ receipt = <<>> /\ owner = "A" /\ ~descendant
        /\ reader = "denied" /\ write = "pending" /\ write' = "denied")
        => PrintT("pending cleanup")
    /\ (now = 2 /\ receipt = <<>> /\ owner = "B" /\ Len(attempts) = 2
        /\ attempts[1][2] = 2 /\ descendant /\ write = "denied"
        /\ reader = "running" /\ reader' = "A") => PrintT(attempts)
    /\ (now = 2 /\ receipt = <<>> /\ owner = "B" /\ attempts = <<<<"expiry", 2>>>>
        /\ ~descendant /\ write = "pending" /\ reader = "A" /\ reader' = "denied" /\ cut)
        => PrintT("next fetch refused")
    /\ (now = 2 /\ receipt = <<>> /\ owner = "free" /\ attempts = <<<<"expiry", 2>>>>
        /\ ~descendant /\ write = "pending" /\ reader = "A" /\ cut /\ ~cut')
        => PrintT("released cut")
]_vars
========================================================================
