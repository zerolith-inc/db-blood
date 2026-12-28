------------------------- MODULE BatchExpiry -------------------------
EXTENDS Naturals, TLC

\* One Simple Query on a branch due at 2: SELECT; UPDATE; SELECT.
\* In an already open explicit block append COMMIT to that same message.
\* Each SELECT fetches one pinned batch. UPDATE may wait once and stages
\* one private edit. Only a successful commit makes that edit visible.
\* Time 1..3 may advance before any step. BranchExpiry covers cleanup.
\* ExpiryFloor covers clock rollback.
Start == 1
VARIABLES now, mode, stage, visible
vars == <<now, mode, stage, visible>>
Init == /\ now = Start /\ mode \in {"implicit", "explicit"}
        /\ stage = "first" /\ visible = FALSE

Terminal == stage \in {"denied", "committed"}
Tick == /\ ~Terminal /\ now < 3 /\ now' = now + 1
        /\ UNCHANGED <<mode, stage, visible>>

Live(t) == t < 2
Dispatch(from, to, t) ==
    /\ stage = from
    /\ stage' = IF Live(t) THEN to ELSE "denied"
    /\ UNCHANGED <<now, mode, visible>>

\* The running fetch can finish even when the next dispatch cannot start.
Finish == /\ stage \in {"reading", "rereading"}
          /\ stage' = IF stage = "reading" THEN "update" ELSE mode
          /\ UNCHANGED <<now, mode, visible>>

Commit(kind, t) ==
    /\ stage = kind
    /\ visible' = Live(t)
    /\ stage' = IF visible' THEN "committed" ELSE "denied"
    /\ UNCHANGED <<now, mode>>

Next == Tick \/ Finish
        \/ Dispatch("first", "reading", now)
        \/ (\E path \in {"waiting", "last"} : Dispatch("update", path, now))
        \/ Dispatch("waiting", "last", now)
        \/ Dispatch("last", "rereading", now)
        \/ Commit("implicit", now) \/ Commit("explicit", now)
        \/ (Terminal /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars

\* Check decisions against the actual pre-state, independently of the
\* timestamp supplied by the caller. Refusal stops the remaining suffix.
MustDecide ==
    /\ (~Terminal => ENABLED (Next /\ stage' # stage))
    /\ (stage = "update" /\ now = 1 =>
        \A path \in {"waiting", "last"} : ENABLED (Next /\ stage' = path))
DispatchBoundary == [][stage # stage' /\ stage \in {"first", "update", "last"} =>
    CASE now >= 2 -> stage' = "denied"
      [] stage = "first" -> stage' = "reading"
      [] stage = "update" -> stage' \in {"waiting", "last"}
      [] OTHER -> stage' = "rereading"]_vars
ResumeBoundary == [][stage = "waiting" /\ stage # stage' =>
    stage' = IF now = 1 THEN "last" ELSE "denied"]_vars
PinnedResult == [][stage # stage' =>
    /\ (stage = "reading" => stage' = "update")
    /\ (stage = "rereading" => stage' = mode)]_vars
CommitBoundary == [][stage = mode /\ stage # stage' =>
    stage' = IF now = 1 THEN "committed" ELSE "denied"]_vars
Publication == [][
    /\ visible' = (visible \/ (stage = mode /\ stage' = "committed" /\ now = 1))
    /\ (Terminal => UNCHANGED vars)]_vars

Cases == [][
    /\ (now = 2 /\ stage = "first" /\ stage' = "denied") => PrintT("first denied")
    /\ (now = 2 /\ stage = "reading" /\ stage' = "update") => PrintT("pinned finish")
    /\ (now = 2 /\ stage = "update" /\ stage' = "denied") => PrintT("next denied")
    /\ (now = 2 /\ stage = "waiting" /\ stage' = "denied") => PrintT("resume denied")
    /\ (stage = "waiting" /\ stage' = "last") => PrintT("resumed")
    /\ (now = 2 /\ stage = "last" /\ stage' = "denied") => PrintT("read after edit denied")
    /\ (now <= 2 /\ stage = mode /\ stage # stage') => PrintT(<<mode, stage'>>)
]_vars
========================================================================
