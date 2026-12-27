----------------------------- MODULE Quorum -----------------------------
EXTENDS Naturals, Sequences, FiniteSets
Nodes == {1, 2, 3}
Epochs == {1, 2}
Old == <<"A", "B">>
None == <<"none">>
Prefix(x, y) == Len(x) <= Len(y) /\ SubSeq(y, 1, Len(x)) = x

\* The two leaders have IDs 1 and 2 respectively. Peers outside group
\* are isolated. Delayed epoch-1 WAL traffic can still arrive anywhere.
VARIABLES group, wal, promised, adopted, installed, shown, output
vars == <<group, wal, promised, adopted, installed, shown, output>>
Init == /\ group = Nodes /\ wal = [i \in Nodes |-> <<>>]
        /\ promised = {} /\ adopted = None /\ installed = {}
        /\ shown = << <<>>, None >> /\ output = <<>>

Network == /\ group' \in {{}, {1, 2}, {1, 3}, {2, 3}, Nodes} \ {group}
           /\ UNCHANGED <<wal, promised, adopted, installed, shown, output>>

\* A and B already proposed in that order. Each delivery syncs one
\* complete entry. The old leader need not learn of the election.
OldSync(i) ==
    /\ i \notin promised /\ Len(wal[i]) < 2
    /\ wal' = [wal EXCEPT ![i] = SubSeq(Old, 1, Len(@) + 1)]
    /\ UNCHANGED <<group, promised, adopted, installed, shown, output>>

\* Promise on the candidate, then gather one more durable promise
\* and its accepted log. Only one prior proposer exists in this model.
Stand == /\ promised = {} /\ promised' = {2}
         /\ UNCHANGED <<group, wal, adopted, installed, shown, output>>
Elect(i) ==
    /\ promised = {2} /\ {2, i} \subseteq group /\ i # 2
    /\ promised' = {2, i}
    /\ adopted' = IF Len(wal[2]) >= Len(wal[i]) THEN wal[2] ELSE wal[i]
    /\ UNCHANGED <<group, wal, installed, shown, output>>

\* Re-propose the recovered sequence with a current-epoch barrier.
\* Installation includes a promise, truncating any conflicting suffix.
Install(i) ==
    /\ adopted # None /\ {2, i} \subseteq group /\ i \notin installed
    /\ promised' = promised \cup {i} /\ installed' = installed \cup {i}
    /\ wal' = [wal EXCEPT ![i] = adopted]
    /\ UNCHANGED <<group, adopted, shown, output>>

NewSync(i) ==
    /\ shown[2] # None /\ {2, i} \subseteq group
    /\ i \in installed /\ wal[i] = adopted
    /\ wal' = [wal EXCEPT ![i] = Append(@, "C")]
    /\ UNCHANGED <<group, promised, adopted, installed, shown, output>>

\* One new round per operation. The leader counts its own durable
\* state once. Publication also requires matching synchronized entries.
Peers(e) == group \cap (IF e = 1 THEN Nodes \ promised ELSE installed)
Round(e) == e \in Peers(e) /\ Cardinality(Peers(e)) >= 2
Publish(e, p) ==
    /\ Round(e) /\ (shown[e] = None \/ Len(shown[e]) < Len(p))
    /\ Prefix(p, wal[e])
    /\ \E i \in Peers(e) \ {e} : Prefix(p, wal[i])
    /\ shown' = [shown EXCEPT ![e] = p]
    /\ UNCHANGED <<group, wal, promised, adopted, installed, output>>

\* Record an authorization event, not delivery. Clear allows identical
\* events to be observed separately even across a network change.
Serve(e) ==
    /\ shown[e] # None /\ Round(e)
    /\ \/ output' = <<"read", e, shown[e]>>
       \/ /\ IF e = 1 THEN shown[e] # <<>> ELSE shown[e] # adopted
          /\ output' = <<"ack", e, shown[e]>>
    /\ UNCHANGED <<group, wal, promised, adopted, installed, shown>>
Clear == /\ output # <<>> /\ output' = <<>>
         /\ UNCHANGED <<group, wal, promised, adopted, installed, shown>>

Advance == \/ \E i \in Nodes : Elect(i) \/ Install(i) \/ NewSync(i)
           \/ /\ adopted # None
              /\ Publish(2, IF shown[2] = None THEN adopted ELSE Append(adopted, "C"))
Next == \/ Network \/ Stand \/ Advance \/ Clear
        \/ \E i \in Nodes : OldSync(i)
        \/ \E n \in 1..2 : Publish(1, SubSeq(Old, 1, n))
        \/ \E e \in Epochs : Serve(e)
Spec == Init /\ [][Next]_vars /\ WF_vars(Advance)

\* Oracle: enumerate distinct disk pairs, independent of who voted,
\* which members can communicate, or what either leader believes.
Pairs == {{1, 2}, {1, 3}, {2, 3}}
OnTwo(p) == \E q \in Pairs : \A i \in q : Prefix(p, wal[i])
LiveHead == IF shown[2] = None THEN shown[1] ELSE shown[2]
PrefixSafety ==
    /\ OnTwo(LiveHead)
    /\ (adopted # None => Prefix(shown[1], adopted))
    /\ (shown[2] # None => Prefix(adopted, shown[2]))
    /\ \A i \in installed : Prefix(adopted, wal[i])

\* At election, even a never-published agreement must be inherited.
\* Every disk majority prefix must remain represented on a majority.
Histories == {<<"A">>, Old, <<"C">>, <<"A", "C">>, Append(Old, "C")}
\* With one prior proposer, the two voters' pre-election logs are
\* comparable. A duplicate from merging them can still preserve every
\* agreed prefix. Check provenance separately from that lower bound.
ElectionSource == [][
    IF adopted = None
    THEN adopted' # None =>
         /\ promised' \in Pairs /\ 2 \in promised'
         /\ \E i \in promised' : adopted' = wal[i]
    ELSE adopted' = adopted
]_vars
LegalHistories == /\ LiveHead \in Histories \cup {<<>>}
                  /\ \A i \in Nodes : wal[i] \in Histories \cup {<<>>}
Preserve == [][ /\ Prefix(LiveHead, LiveHead')
                /\ \A p \in Histories : OnTwo(p) =>
                     /\ OnTwo(p)'
                     /\ (adopted = None /\ adopted' # None => Prefix(p, adopted')) ]_vars

Authorized(e) == \E q \in Pairs :
                    /\ e \in q /\ q \subseteq group
                    /\ IF e = 1 THEN q \cap promised = {}
                          ELSE q \subseteq installed /\ q \subseteq promised
Fencing == [][ /\ promised \subseteq promised'
               /\ \A i \in promised : wal'[i] # wal[i] =>
                    /\ i \in installed'
                    /\ wal'[i] \in {adopted', Append(adopted', "C")}
               /\ \A e \in Epochs : shown'[e] # shown[e] =>
                    /\ Authorized(e) /\ OnTwo(shown'[e]) ]_vars
Responses == [][ (output' # output /\ output' # <<>>) =>
                    LET e == output'[2] IN
                        /\ Authorized(e) /\ output'[3] = LiveHead
                        /\ output'[3] = shown[e]
                        /\ (output'[1] = "ack" =>
                              /\ LiveHead # <<>> /\ OnTwo(LiveHead)
                              /\ (e = 2 => LiveHead = Append(adopted, "C"))) ]_vars

\* Once the candidate has stood and a fixed pair including it stays
\* connected, that pair must catch up even after publication by a different pair.
Progress == \A i \in {1, 3} :
    (<>[](2 \in promised /\ {2, i} \subseteq group)) =>
        <>[](shown[2] # None /\ shown[2] = Append(adopted, "C")
             /\ i \in installed /\ wal[i] = shown[2] /\ Round(2))
========================================================================
