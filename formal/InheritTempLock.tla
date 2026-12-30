------------------------- MODULE InheritTempLock -------------------------
EXTENDS TLC

\* Two sessions, one shared parent, a permanent child and one temporary
\* child per session. Each session runs one statement and then commits.
\* Parent AccessShare and ShareUpdateExclusive coexist. TRUNCATE needs
\* AccessExclusive. ALTER locks the shared child until commit.
CONSTANTS LeakTemp, SkipWait, RefreshTree
S == {"a", "b"}
Other(i) == IF i = "a" THEN "b" ELSE "a"
DDL == {"attach", "detach"}
VARIABLES op, phase, attached, discovered, locked, rows
vars == <<op, phase, attached, discovered, locked, rows>>
Init == /\ op \in [S -> {"select", "truncate", "direct", "attach", "detach"}]
        /\ phase = [i \in S |-> "start"]
        /\ attached \in BOOLEAN
        /\ discovered = [i \in S |-> {}]
        /\ locked = [i \in S |-> {}]
        /\ rows = S
Tree(i) == (IF LeakTemp THEN S ELSE {i}) \cup (IF attached THEN {"child"} ELSE {})
Active(i) == phase[i] \in {"scan", "held"}
Parent(i) == Active(i) /\ op[i] # "direct"
Begin(i,j) ==
    /\ phase[i] = "start"
    /\ op[i] = "direct" \/ ~Parent(j) \/ SkipWait
       \/ (op[i] # "truncate" /\ op[j] # "truncate" /\ ~(op[i] = "attach" /\ op[j] = "attach"))
    /\ phase' = [phase EXCEPT ![i] = "scan"]
    /\ discovered' = [discovered EXCEPT ![i] =
        CASE op[i] = "direct" -> {i}
          [] op[i] \in DDL -> {"child"}
          [] OTHER -> Tree(i)]
    /\ UNCHANGED <<op, attached, locked, rows>>

Acquire(i,j) ==
    LET targets == IF RefreshTree /\ op[i] = "select" THEN Tree(i) ELSE discovered[i]
    IN /\ phase[i] = "scan"
       /\ locked[j] \cap targets = {} \/ (op[i] = "select" /\ op[j] = "select")
       /\ locked' = [locked EXCEPT ![i] = targets]
       /\ phase' = [phase EXCEPT ![i] = "held"]
       /\ rows' = IF op[i] = "truncate" THEN rows \ targets ELSE rows
       /\ UNCHANGED <<op, attached, discovered>>

Finish(i) == /\ phase[i] = "held"
             /\ attached' = IF op[i] \in DDL THEN op[i] = "attach" ELSE attached
             /\ phase' = [phase EXCEPT ![i] = "done"]
             /\ locked' = [locked EXCEPT ![i] = {}]
             /\ UNCHANGED <<op, discovered, rows>>
Next == (\E i \in S : Begin(i,Other(i)) \/ Acquire(i,Other(i)) \/ Finish(i))
        \/ (phase = [i \in S |-> "done"] /\ UNCHANGED vars)
Spec == Init /\ [][Next]_vars
Private == \A i \in S : Other(i) \notin locked[i] /\ (op[i] # "truncate" => i \in rows)
Exclusive == \A i \in S : (Parent(i) /\ op[i] = "truncate") => ~Parent(Other(i))
Stable == \A i \in S : phase[i] = "held" => locked[i] = discovered[i]
Witness == /\ (phase["a"] = "held" /\ phase["b"] = "held" /\ op["a"] = "truncate" /\ op["b"] = "direct")
              => PrintT("private read during truncate")
           /\ (phase["a"] = "held" /\ phase["b"] = "done" /\ op["a"] = "select" /\ op["b"] = "detach"
              /\ "child" \in locked["a"] /\ ~attached) => PrintT("detached after discovery")
=========================================================================
