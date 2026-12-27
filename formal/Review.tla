----------------------------- MODULE Review -----------------------------
EXTENDS Naturals
\* One immutable ready report on source and main at version zero. Two
\* concurrent approval IDs may race with edits, expiry and response loss.
VARIABLES source, main, valid, authorized, winner, effects, replies
vars == <<source, main, valid, authorized, winner, effects, replies>>
Ids == {1, 2}
Init == /\ source = 0 /\ main = 0 /\ valid = TRUE /\ authorized = TRUE
        /\ winner = 0 /\ effects = 0 /\ replies = {}

EditSource == /\ source = 0 /\ source' = 1
              /\ UNCHANGED <<main, valid, authorized, winner, effects, replies>>
EditMain == /\ main = 0 /\ main' = 1
            /\ UNCHANGED <<source, valid, authorized, winner, effects, replies>>
Invalidate == /\ valid /\ valid' = FALSE
              /\ UNCHANGED <<source, main, authorized, winner, effects, replies>>
Revoke == /\ authorized /\ authorized' = FALSE
          /\ UNCHANGED <<source, main, valid, winner, effects, replies>>
Approve(id) == /\ source = 0 /\ main = 0 /\ valid /\ authorized /\ winner = 0
               /\ winner' = id /\ effects' = effects + 1 /\ main' = 1
               /\ UNCHANGED <<source, valid, authorized, replies>>
\* Publishing the decision and delivering the reply are distinct events.
Reply(id) == /\ winner = id /\ authorized /\ replies' = replies \cup {id}
             /\ UNCHANGED <<source, main, valid, authorized, winner, effects>>
LoseReply == /\ replies' = {}
             /\ UNCHANGED <<source, main, valid, authorized, winner, effects>>
Next == EditSource \/ EditMain \/ Invalidate \/ Revoke \/ LoseReply
        \/ \E id \in Ids : Approve(id) \/ Reply(id)
Spec == Init /\ [][Next]_vars

Atomic == /\ (winner = 0 <=> effects = 0)
          /\ (winner # 0 => effects = 1 /\ main = 1)
          /\ replies \subseteq ({winner} \cap Ids)
Permitted == /\ (valid /\ authorized /\ source = 0 /\ main = 0 /\ effects = 0
                  => \A id \in Ids : ENABLED Approve(id))
             /\ (winner # 0 => (authorized <=> ENABLED Reply(winner)))
Fresh == [][(effects' # effects) =>
            (valid /\ authorized /\ source = 0 /\ main = 0 /\ winner = 0 /\ winner' \in Ids)]_vars
Stable == [][winner # 0 => winner' = winner /\ effects' = effects]_vars
=========================================================================
