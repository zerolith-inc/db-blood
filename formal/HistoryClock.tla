------------------------ MODULE HistoryClock ------------------------
EXTENDS Naturals, TLC
\* One committed position at 2, a one-tick inclusive history window,
\* and one branch with an optional deadline at 3. The dispatch token
\* comes from an earlier admission, possibly ahead of a corrected clock.
\* ExpiryFloor covers sync failure. A History step includes durable sync.
VARIABLES floor, disk, token, bounded, past, reply, reopened
vars == <<floor, disk, token, bounded, past, reply, reopened>>
Init == /\ floor = 2 /\ disk = 2 /\ token = 0 /\ bounded = FALSE
        /\ past = FALSE /\ reply = "" /\ reopened = FALSE
Max(a,b) == IF a > b THEN a ELSE b
History(t) ==
    /\ floor' = Max(t, floor) /\ disk' = floor'
    /\ past' = (past \/ t = 4)
    /\ reply' = IF floor' <= 3 THEN "available" ELSE "expired"
    /\ UNCHANGED <<token, bounded, reopened>>
Admit(t) ==
    /\ ~bounded /\ token' = t /\ reply' = ""
    /\ UNCHANGED <<bounded, floor, disk, past, reopened>>
SetTTL ==
    /\ ~bounded /\ floor = 2 /\ bounded' = TRUE /\ reply' = ""
    /\ UNCHANGED <<floor, disk, token, past, reopened>>
Dispatch ==
    /\ token # 0 /\ bounded
    /\ reply' = IF Max(token, floor) < 3 THEN "started" ELSE "refused"
    /\ floor' = IF token >= 3 THEN Max(floor, token) ELSE floor
    /\ disk' = floor' /\ past' = (past \/ token = 4)
    /\ UNCHANGED <<token, bounded, reopened>>
Restart ==
    /\ floor' = disk /\ token' = 0 /\ reopened' = TRUE /\ reply' = ""
    /\ UNCHANGED <<disk, bounded, past>>
Next == Restart \/ Dispatch \/ SetTTL \/ (\E t \in 2..4 : History(t) \/ Admit(t))
Spec == Init /\ [][Next]_vars
Retained == reply \in {"available","expired"} => (reply = "expired") = past
Checked == reply \in {"started","refused"} => (reply = "started") = (token = 2 /\ floor = 2)
Recorded == reply = "refused" => disk >= token
Durable == floor = disk
Cases ==
    /\ (reply = "refused" /\ token = 4 /\ floor = 4) => PrintT("late admission")
    /\ (reply = "started") => PrintT("before ttl")
    /\ (reply = "available" /\ floor = 3) => PrintT("inclusive")
    /\ (reply = "expired" /\ reopened) => PrintT("retired history")
=====================================================================
