-- One logical primary key, newest first. No delta falls through to the ancestor.
-- A present row may carry NULL. A winning tombstone masks all older rows.
namespace RetainedIndex

structure Change where
  version : Nat
  row : Option (Option Nat)
  deriving DecidableEq

def winner (cut : Nat) (xs : List Change) := xs.find? fun x => x.version ≤ cut
def readAt (base : Option (Option Nat)) (cut : Nat) (xs : List Change) :=
  match winner cut xs with
  | none => base
  | some x => x.row

def retained (cuts : List Nat) (xs : List Change) (x : Change) : Bool :=
  cuts.any fun c => decide (winner c xs = some x)

def compact (cuts : List Nat) (xs : List Change) := xs.filter (retained cuts xs)

-- Removing the tombstone would resurrect the inherited row.
example : readAt (some (some 7)) 2 [⟨2, none⟩] ≠ readAt (some (some 7)) 2 [] := by decide
example : readAt none 2 [⟨2, some none⟩] ≠ readAt none 2 [⟨2, none⟩] := by decide

theorem keep_first (xs : List Change) (cut : Nat) (keep : Change → Bool)
    (h : ∀ x, winner cut xs = some x → keep x = true) :
    winner cut (xs.filter keep) = winner cut xs := by
  induction xs with
  | nil => rfl
  | cons x tail ih =>
    by_cases visible : x.version ≤ cut
    · have kept := h x (by simp [winner, visible])
      simp [winner, kept, visible]
    · have rest := ih (by simpa [winner, visible] using h)
      cases k : keep x <;> simpa [winner, visible, k] using rest

theorem stable (cuts : List Nat) (xs : List Change) (cut : Nat) (h : cut ∈ cuts) :
    winner cut (compact cuts xs) = winner cut xs := by
  apply keep_first
  intro x hx
  exact List.any_eq_true.mpr ⟨cut, h, by simp [hx]⟩

-- A rebuild indexes each visible primary key once, retaining SQL NULL.
-- Equality of the list preserves multiplicity, not just set membership.
def postings (keys : List Nat) (lookup : Nat → Option (Option Nat)) (v : Option Nat) :=
  keys.filter (fun id => decide (lookup id = some v))

theorem rebuilt (keys cuts : List Nat) (base : Nat → Option (Option Nat))
    (runs : Nat → List Change) (cut : Nat) (h : cut ∈ cuts) (v : Option Nat) :
    postings keys (fun i => readAt (base i) cut (compact cuts (runs i))) v =
    postings keys (fun i => readAt (base i) cut (runs i)) v := by
  apply congrArg (fun f => postings keys f v)
  funext i
  simp [readAt, stable cuts _ cut h]

end RetainedIndex

#print axioms RetainedIndex.rebuilt
