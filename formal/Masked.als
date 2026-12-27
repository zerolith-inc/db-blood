module Masked

// parent is provenance, reads is a direct data dependency. A fresh mask
// retains privileged provenance but starts a new readable lineage.
abstract sig View {
  parent: lone View,
  reads: lone View
}
one sig Main extends View {}
sig Mask, Fork, Snapshot, Restore extends View {}
sig Marked in View {}

fact Lineage {
  no Main.parent
  no Main.reads
  Main not in Marked
  all v: View - Main | one v.parent and v not in v.^parent
  Mask.parent in Main + Mask + Fork + Restore
  Snapshot.parent in Main + Mask + Fork + Restore
  Fork.parent in Main + Mask + Fork + Restore
  Restore.parent in Snapshot
  no Mask.reads
  Mask in Marked
  all v: Fork + Snapshot + Restore | {
    v.reads = v.parent
    v in Marked iff v.parent in Marked
  }
}

fun eligible: set View { (Fork + Restore) - Marked }
assert Isolation {
  all v: View | some (v.*parent & Mask) implies {
    no (v.*reads & (View - Marked))
    v not in eligible
  }
}

// A faulty rule that checks only the immediate parent accepts restored copies.
pred BrokenRule {
  some v: Restore | v.parent not in Mask and some (v.^parent & Mask)
}
pred Witness {
  some v: Fork | v.parent in Restore and v.parent.parent.parent in Mask
  some eligible
}
run Witness for 6 expect 1
run BrokenRule for 6 expect 1
check Isolation for 7 expect 0
