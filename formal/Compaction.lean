-- Logical paths in branches/compact.blood, newest first. Assume the protected
-- cuts are already chosen, including both ends of a fork and the common base.
-- This models trimming between them, not root discovery, disk I/O or recovery.
namespace Compaction

abbrev Bytes := List UInt8
abbrev Run := List (Bytes × Option Bytes)

structure Span where
  kept : Run
  older : List Run

-- A run has at most one edit per key. Mark deletions as seen too.
def trim (seen : Bytes → Bool) : List Run → List Run
  | [] => []
  | r :: rs =>
    let fresh := r.filter (fun row => !seen row.1)
    let tail := trim (fun k => seen k || (r.lookup k).isSome) rs
    if fresh.isEmpty then tail else fresh :: tail

def compact (s : Span) : Span :=
  ⟨s.kept, trim (fun k => (s.kept.lookup k).isSome) s.older⟩

-- The outer none means inheritance. Some none is a winning tombstone.
def overlay (path : List Span) (key : Bytes) : Option (Option Bytes) :=
  (path.flatMap fun s => s.kept ++ s.older.flatten).lookup key

def read (path : List Span) (key : Bytes) := (overlay path key).join

-- The fully shadowed run disappears. Removing the other run too would
-- resurrect the inherited empty value for key 1.
private def child : Span := ⟨[([2], some [8])], [[([2], some [7])], [([1], none)]]⟩
private def parent : Span := ⟨[([1], some [])], []⟩
example : (compact child).older = [[([1], none)]] := by decide
example : read [compact child, parent] [1] = none := by decide
example : read [⟨child.kept, []⟩, parent] [1] = some [] := by decide

private theorem fresh_lookup (seen : Bytes → Bool) (r : Run) (k : Bytes)
    (h : seen k = false) :
    (r.filter fun row => !seen row.1).lookup k = r.lookup k := by
  induction r with
  | nil => rfl
  | cons row rs ih =>
    obtain ⟨key, value⟩ := row
    by_cases eq : k = key
    · subst key
      simp [h]
    · have miss : (k == key) = false := beq_eq_false_iff_ne.mpr eq
      cases hs : seen key <;> simp [hs, miss, ih, List.lookup_cons]

private theorem trim_lookup (seen : Bytes → Bool) (rs : List Run) (k : Bytes)
    (h : seen k = false) :
    (trim seen rs).flatten.lookup k = rs.flatten.lookup k := by
  induction rs generalizing seen with
  | nil => rfl
  | cons r rs ih =>
    have flat (a : Run) (b : List Run) :
        (if a.isEmpty then b else a :: b).flatten = a ++ b.flatten := by
      cases a <;> simp
    simp only [trim, flat, List.flatten_cons, List.lookup_append, fresh_lookup seen r k h]
    cases hr : r.lookup k with
    | some v => rfl
    | none => exact ih _ (by simp [h, hr])

theorem overlay_preserved (path : List Span) (k : Bytes) :
    overlay (path.map compact) k = overlay path k := by
  induction path with
  | nil => rfl
  | cons s path ih =>
    unfold overlay at *
    simp only [List.map_cons, List.flatMap_cons, compact, List.lookup_append, ih]
    cases h : s.kept.lookup k with
    | some v => rfl
    | none => rw [trim_lookup _ _ _ (by simp [h])]

theorem read_preserved (path : List Span) (k : Bytes) :
    read (path.map compact) k = read path k := by
  simp [read, overlay_preserved]

-- Net edits per key, with reversions omitted. Each side ends immediately
-- before the protected common cut. The shared path starts at that cut.
def net (before : Option Bytes) (after : Option (Option Bytes)) :=
  match after with
  | none => none
  | some v => if before = v then none else some (before, v)

def diff (base left right : List Span) (k : Bytes) :=
  let before := read base k
  (net before (overlay left k), net before (overlay right k))

theorem diff_preserved (base left right : List Span) (k : Bytes) :
    diff (base.map compact) (left.map compact) (right.map compact) k =
      diff base left right k := by
  simp [diff, read_preserved, overlay_preserved]

end Compaction

#print axioms Compaction.diff_preserved
