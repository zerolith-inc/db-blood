--------------------------- MODULE Retention ---------------------------
\* Parent A is stored in a shared run. A child masks A in durable WAL.
\* An inherited read after restart must still find that deletion.
VARIABLES child, grandchild, wal, image
vars == <<child, grandchild, wal, image>>
Init == /\ child = "live"
        /\ grandchild = "absent"
        /\ wal = TRUE
        /\ image = "absent"
Pinned == child = "live" \/ grandchild = "live"

Fork == /\ child = "live" /\ grandchild = "absent"
        /\ grandchild' = "live"
        /\ UNCHANGED <<child, wal, image>>
DropChild == /\ child = "live"
             /\ child' = "dropped"
             /\ UNCHANGED <<grandchild, wal, image>>
DropGrandchild == /\ grandchild = "live"
                  /\ grandchild' = "dropped"
                  /\ UNCHANGED <<child, wal, image>>
Upload == /\ wal /\ image = "absent"
          /\ image' = "staged"
          /\ UNCHANGED <<child, grandchild, wal>>
Publish == /\ image = "staged"
           /\ image' = "published"
           /\ UNCHANGED <<child, grandchild, wal>>
Crash == /\ image = "staged"
         /\ image' = "absent"
         /\ UNCHANGED <<child, grandchild, wal>>
Trim == /\ wal /\ (~Pinned \/ image = "published")
        /\ wal' = FALSE
        /\ UNCHANGED <<child, grandchild, image>>
Collect == /\ ~Pinned /\ image = "published"
           /\ image' = "absent"
           /\ UNCHANGED <<child, grandchild, wal>>
Done == /\ ~Pinned /\ ~wal /\ image = "absent"
        /\ UNCHANGED vars

Next == Fork \/ DropChild \/ DropGrandchild \/ Upload \/ Publish \/ Crash \/ Trim \/ Collect \/ Done
Spec == Init /\ [][Next]_vars
ReadAfterRestart == IF wal \/ image = "published" THEN "deleted" ELSE "A"
NoResurrection == Pinned => ReadAfterRestart = "deleted"
========================================================================
