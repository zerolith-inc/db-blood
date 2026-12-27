------------------------- MODULE RecoveryOrder -------------------------
EXTENDS Naturals, Sequences

\* Two local transactions: row 1, row 2, commit A, row 3, row 4, commit B.
\* wal counts intact frames. synced counts complete batches with confirmed
\* sync (a history variable, not a post-crash on-disk boundary detector).
\* A crash ends this workload. Only recovery and further crashes follow.
VARIABLES phase, wal, synced, image, sent, received
vars == <<phase, wal, synced, image, sent, received>>
Applied == Len(image) \div 2
Complete == wal \div 3
Serving == phase \in {"live", "ready"}

Init == /\ phase = "live" /\ wal = 0 /\ synced = 0
        /\ image = <<>> /\ sent = {} /\ received = {}

WriteFrame == /\ phase = "live" /\ wal < 6
              /\ wal' = wal + 1
              /\ UNCHANGED <<phase, synced, image, sent, received>>

Sync == /\ phase = "live" /\ synced < Complete
        /\ synced' = Complete
        /\ UNCHANGED <<phase, wal, image, sent, received>>

\* The image is private while replaying. Append effects to detect duplicates.
ApplyBatch == /\ Applied < synced
              /\ image' = image \o <<Len(image) + 1, Len(image) + 2>>
              /\ UNCHANGED <<phase, wal, synced, sent, received>>

Reply == /\ phase = "live"
         /\ \E i \in (1..Applied) \ sent :
              /\ sent' = sent \cup {i}
              /\ received' \in {received, received \cup {i}}
         /\ UNCHANGED <<phase, wal, synced, image>>

\* Unsynced frames may survive in any contiguous prefix. Volatile state
\* disappears even on a crash halfway through a previous recovery.
Crash == /\ phase' = "scan"
         /\ wal' \in (3 * synced)..wal
         /\ image' = <<>>
         /\ UNCHANGED <<synced, sent, received>>

\* All retained frames here are intact and in order. Discard an incomplete
\* batch, then confirm durability of every surviving local commit record.
Resync == /\ phase = "scan" /\ phase' = "redo"
          /\ wal' = 3 * Complete /\ synced' = Complete
          /\ UNCHANGED <<image, sent, received>>

Resume == /\ phase = "redo" /\ Applied = synced
          /\ phase' = "ready"
          /\ UNCHANGED <<wal, synced, image, sent, received>>

Recover == Resync \/ (phase = "redo" /\ ApplyBatch) \/ Resume
Next == WriteFrame \/ Sync \/ (phase = "live" /\ ApplyBatch) \/ Reply \/ Crash \/ Recover
Spec == Init /\ [][Next]_vars /\ WF_vars(Recover)

WholePrefix == /\ image \in {<<>>, <<1, 2>>, <<1, 2, 3, 4>>}
               /\ Applied <= synced /\ 3 * synced <= wal
               /\ received \subseteq sent /\ sent \subseteq 1..synced
               /\ Serving => sent \subseteq 1..Applied
               /\ phase = "ready" => 3 * Applied = wal

\* Compare against the actual pre-crash write boundary, including a
\* second crash during recovery. A full unwritten batch also looks whole.
CrashPrefix == [][ phase' = "scan" =>
                    /\ synced' = synced
                    /\ 3 * synced <= wal' /\ wal' <= wal ]_vars
Order == [][ /\ synced' >= synced
             /\ (phase = "scan" /\ phase' = "redo" =>
                   /\ wal' = 3 * synced'
                   /\ wal' <= wal /\ wal < wal' + 3)
             /\ (phase' # "scan" => Applied' >= Applied)
             /\ (Applied' > Applied => Applied' <= synced)
             /\ (sent' # sent => Serving /\ sent' \subseteq 1..Applied)
             /\ sent \subseteq sent' /\ received \subseteq received' ]_vars

\* With recovery steps scheduled, a new crash can interrupt replay.
Progress == /\ (phase = "scan" ~> phase = "redo")
            /\ (phase = "redo" ~> phase \in {"scan", "ready"})
========================================================================
