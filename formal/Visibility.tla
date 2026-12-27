-------------------------- MODULE Visibility --------------------------
VARIABLES parent, base, delta
vars == <<parent, base, delta>>

\* Strings keep the finite domain disjoint from the operation names.
Bytes == {"0", "255"}
Values == Bytes \cup {"none"}
Visible == CASE delta = "inherit" -> base
             [] delta = "delete" -> "none"
             [] OTHER -> delta

Init == /\ parent \in Values
        /\ base = "unforked"
        /\ delta = "inherit"

Fork == /\ base = "unforked"
        /\ base' = parent
        /\ UNCHANGED <<parent, delta>>

ParentWrite == /\ parent' \in Values \ {parent}
               /\ UNCHANGED <<base, delta>>

ChildWrite == /\ delta' \in (Bytes \cup {"delete"}) \ {delta}
              /\ UNCHANGED <<parent, base>>

Next == Fork \/ (base # "unforked" /\ (ParentWrite \/ ChildWrite))
Spec == Init /\ [][Next]_vars

ForkCapturesParent == [][(base = "unforked" /\ base' # base) => Visible' = parent]_vars
ParentIsolation == [][parent' # parent => Visible' = Visible]_vars
DeleteHidesBase == delta = "delete" => Visible = "none"
PutShadowsBase == delta \in Bytes => Visible = delta
=======================================================================
