------------------------- MODULE ForkRecovery -------------------------
EXTENDS Naturals, Sequences

\* A view is <<extra column present, row value, secondary index key>>.
\* A fork record's view denotes the pinned cut, independent of storage.
Old == <<FALSE, 10, 10>>
New == <<TRUE, 11, 11>>
VARIABLES writer, draft, wal, synced, phase, applied, parent, child, ack
vars == <<writer, draft, wal, synced, phase, applied, parent, child, ack>>

Init == /\ writer = "open" /\ draft = Old /\ wal = <<>> /\ synced = 0
        /\ phase = "live" /\ applied = <<>> /\ parent = Old
        /\ child = <<>> /\ ack = {}

AddColumn == /\ writer = "open" /\ writer' = "ddl"
             /\ draft' = [draft EXCEPT ![1] = TRUE]
             /\ UNCHANGED <<wal, synced, phase, applied, parent, child, ack>>
Update == /\ writer = "ddl" /\ writer' = "updated"
          /\ draft' = [draft EXCEPT ![2] = 11, ![3] = 11]
          /\ UNCHANGED <<wal, synced, phase, applied, parent, child, ack>>
Rollback == /\ writer \in {"ddl", "updated"} /\ writer' = "aborted"
            /\ draft' = Old
            /\ UNCHANGED <<wal, synced, phase, applied, parent, child, ack>>

\* Append whole local records. A fork after P in the same sync group
\* inherits P even if P is not yet visible to live readers.
LogParent == /\ writer = "updated" /\ writer' = "logged"
             /\ wal' = Append(wal, [kind |-> "P", view |-> draft])
             /\ UNCHANGED <<draft, synced, phase, applied, parent, child, ack>>
Kinds == [i \in DOMAIN wal |-> wal[i].kind]
Has(kind) == \E i \in DOMAIN wal : Kinds[i] = kind
PriorHead == IF wal = <<>> THEN Old ELSE wal[1].view
LogFork == /\ ~Has("F")
           /\ wal' = Append(wal, [kind |-> "F", view |-> PriorHead])
           /\ UNCHANGED <<writer, draft, synced, phase, applied, parent, child, ack>>
Sync == /\ synced < Len(wal) /\ synced' = Len(wal)
        /\ UNCHANGED <<writer, draft, wal, phase, applied, parent, child, ack>>

\* Install one record atomically, privately during replay.
Apply == /\ Len(applied) < synced
         /\ LET rec == wal[Len(applied) + 1] IN
              /\ applied' = Append(applied, rec.kind)
              /\ parent' = IF rec.kind = "P" THEN rec.view ELSE parent
              /\ child' = IF rec.kind = "F" THEN rec.view ELSE child
         /\ UNCHANGED <<writer, draft, wal, synced, phase, ack>>
Ack == /\ \E i \in (1..Len(applied)) \ ack : ack' = ack \cup {i}
       /\ UNCHANGED <<writer, draft, wal, synced, phase, applied, parent, child>>

Crash == /\ phase' = "scan" /\ writer' = "closed" /\ draft' = Old
         /\ \E keep \in synced..Len(wal) : wal' = SubSeq(wal, 1, keep)
         /\ applied' = <<>> /\ parent' = Old /\ child' = <<>>
         /\ UNCHANGED <<synced, ack>>
Resync == /\ phase = "scan" /\ phase' = "redo" /\ synced' = Len(wal)
          /\ UNCHANGED <<writer, draft, wal, applied, parent, child, ack>>
Resume == /\ phase = "redo" /\ Len(applied) = synced /\ phase' = "ready"
          /\ UNCHANGED <<writer, draft, wal, synced, applied, parent, child, ack>>

Next == \/ phase = "live" /\ (AddColumn \/ Update \/ Rollback \/ LogParent
                               \/ LogFork \/ Sync \/ Ack)
        \/ phase \in {"live", "redo"} /\ Apply
        \/ Crash \/ Resync \/ Resume
Spec == Init /\ [][Next]_vars

\* Enumerate the expected images from the event order alone, without
\* consulting the writer's draft or any logged payload.
ParentBatch == parent = (IF applied \in {<<"P">>, <<"P","F">>, <<"F","P">>}
                         THEN New ELSE Old)
ExpectedChild == CASE applied = <<"P","F">> -> New
                   [] applied \in {<<"F">>, <<"F","P">>} -> Old
                   [] OTHER -> <<>>
LiveCut == phase = "live" => child = ExpectedChild
ReplayCut == phase \in {"redo", "ready"} => child = ExpectedChild
Prefix == /\ Kinds \in {<<>>, <<"F">>, <<"P">>, <<"F","P">>, <<"P","F">>}
          /\ (phase = "live" => (writer = "logged") = Has("P"))
          /\ Len(applied) <= synced /\ synced <= Len(wal)
          /\ applied = SubSeq(Kinds, 1, Len(applied))
          /\ ack \subseteq 1..synced
          /\ phase \in {"live", "ready"} => ack \subseteq 1..Len(applied)
          /\ phase = "ready" => applied = Kinds
Durability == [][ /\ synced' >= synced
                  /\ IF phase' = "scan"
                     THEN /\ Len(wal') >= synced /\ Len(wal') <= Len(wal)
                          /\ wal' = SubSeq(wal, 1, Len(wal'))
                     ELSE /\ Len(wal') >= Len(wal)
                          /\ SubSeq(wal', 1, Len(wal)) = wal
                  /\ ack \subseteq ack'
                  /\ (ack' # ack => phase = "live" /\ ack' \subseteq 1..Len(applied))
                  /\ (phase' # "scan" => Len(applied') >= Len(applied))
                  /\ (Len(applied') > Len(applied) => Len(applied') <= synced)
                ]_vars
========================================================================
