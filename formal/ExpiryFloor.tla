------------------------- MODULE ExpiryFloor -------------------------
EXTENDS Naturals, Sequences, TLC

\* One branch due at 2 and an unbounded main branch share a clock.
\* Check admission only (including TTL changes and read-only commit).
\* BranchExpiry covers the subsequent edits, pinned readers and cleanup.
\* Time 0 is absent. Each fresh dispatch may roll back to 1, even after
\* restart. Two independent publications can bracket the floor record.
Timed == {"read", "extend", "clear", "commit", "main"}
Inputs == (Timed \X (1..3)) \cup {<<"read", 0>>, <<"main", 0>>}
Image(t, v) == [floor |-> t, version |-> v]
Initial == Image(1, 0)
VARIABLES live, root, wal, stage, op, now, interrupted
vars == <<live, root, wal, stage, op, now, interrupted>>

Init == /\ live = Initial /\ root = Initial /\ wal = <<>>
        /\ stage = "idle" /\ op = "" /\ now = 0 /\ interrupted = ""

\* Frames carry an authoritative time and a logical version increment.
\* A crash may lose an unsynced proposal or retain it (Sync then Restart).
\* RecoveryOrder separately checks physical frame boundaries.
Apply(s, frame) == Image(frame[1], s.version + frame[2])
RECURSIVE Replay(_, _)
Replay(s, log) == IF log = <<>> THEN s ELSE Replay(Apply(s, Head(log)), Tail(log))
AppendFrame(frame) ==
    /\ wal' = Append(wal, frame) /\ live' = Apply(live, frame)
    /\ UNCHANGED root

Free == stage \in {"idle", "allowed", "denied"}
Start(input) ==
    /\ Free /\ op' = input[1] /\ now' = input[2] /\ stage' = "checking"
    /\ interrupted' = IF stage = "idle" THEN interrupted ELSE ""
    /\ UNCHANGED <<live, root, wal>>

Crossing == live.floor < 2 /\ now >= 2
Sync ==
    /\ stage = "checking" /\ Crossing
    /\ AppendFrame(<<now, 0>>) /\ stage' = "synced"
    /\ UNCHANGED <<op, now, interrupted>>

\* No clock is needed for main. Its dispatch can still observe expiry
\* elsewhere. An untrusted clock cannot authorize a new expiring read.
Allowed == op = "main" \/ (now # 0 /\ now < 2 /\ live.floor < 2)
Respond ==
    /\ stage \in {"checking", "synced"} /\ ~Crossing
    /\ stage' = IF Allowed THEN "allowed" ELSE "denied"
    /\ UNCHANGED <<live, root, wal, op, now, interrupted>>

\* Publish at the current lower bound, so no later timestamp masks a
\* lost floor. Both a normal commit and a checkpoint consume a version.
Publish ==
    /\ Free /\ live.version < 2
    /\ \/ AppendFrame(<<live.floor, 1>>)
       \/ /\ root' = Image(live.floor, live.version + 1)
          /\ live' = root' /\ wal' = <<>>
    /\ stage' = "idle" /\ op' = "" /\ now' = 0 /\ interrupted' = ""

\* Witness only the first dispatch following an interrupted deadline read.
Restart ==
    /\ live' = Replay(root, wal)
    /\ interrupted' = IF op = "read" /\ now = 2 THEN stage ELSE ""
    /\ stage' = "idle" /\ op' = "" /\ now' = 0
    /\ UNCHANGED <<root, wal>>

Next == (\E input \in Inputs : Start(input)) \/ Sync \/ Respond \/ Publish \/ Restart
Spec == Init /\ [][Next]_vars

\* No action may lower the clock or change a version outside publication.
\* Check a durable image independently of the volatile authorization test.
Preserve == [][
    /\ live'.floor = IF stage' = "synced" THEN now ELSE live.floor
    /\ (stage' = "synced" => stage = "checking" /\ live.floor = 1 /\ now >= 2)
    /\ live'.version = IF Publish THEN live.version + 1 ELSE live.version
]_vars
Durable == live = Replay(root, wal)
BeforeReply == stage \in {"allowed", "denied"} /\ now >= 2 => live.floor >= 2
Boundary == stage \in {"allowed", "denied"} =>
    (stage = "allowed") = (op = "main" \/ (now = 1 /\ live.floor = 1))

\* In particular a denied operation cannot disappear from Next.
MustDecide ==
    /\ (Free => \A input \in Inputs :
           ENABLED (Next /\ stage' = "checking" /\ <<op', now'>> = input))
    /\ (~Free => IF now >= 2 /\ live.floor = 1
                 THEN ENABLED (Next /\ Sync /\ stage' = "synced")
                 ELSE ENABLED (Next /\ Respond /\ stage' \in {"allowed", "denied"}))
    /\ ENABLED (Next /\ Restart /\ stage' = "idle")

Cases ==
    /\ (live = Initial /\ interrupted = "" /\ stage = "allowed" /\ op = "read")
       => PrintT("before deadline")
    /\ (live = Initial /\ interrupted = "" /\ stage = "denied" /\ now = 0)
       => PrintT("untimed refused")
    /\ (live = Initial /\ interrupted = "checking" /\ stage = "allowed" /\ op = "read")
       => PrintT("lost before sync")
    /\ (live = Image(2, 0) /\ interrupted = "synced" /\ stage = "denied" /\ now = 1 /\ op = "read")
       => PrintT("lost reply")
    /\ (live = Image(2, 0) /\ interrupted = "denied" /\ stage = "denied" /\ now = 1)
       => PrintT(<<"rollback", op>>)
    /\ (live = Image(2, 0) /\ interrupted = "" /\ stage = "synced")
       => PrintT(<<"synced", op>>)
    /\ (live = Image(3, 2) /\ root = Image(3, 1) /\ interrupted = "denied"
        /\ stage = "denied" /\ op = "read" /\ now = 1)
       => PrintT("checkpoint and commit")
========================================================================
