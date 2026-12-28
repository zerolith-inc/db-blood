-- Pointwise replay at one stable primary key or one normalized bag row.
-- The catalog supplies append-only schema widths. Sorting, key encoding and
-- the choice of a common ancestor are outside this model.
namespace RowDiff

abbrev Row := List (Option Nat)

def extend (added : Nat) (row : Row) : Row := row ++ List.replicate added none

-- A missing row and a row containing SQL NULL are different values.
def edit {α : Type} [DecidableEq α] (project : α → α) (old new : α) :=
  if project old = new then none else some (old, new)

def forward {α : Type} (project : α → α) (old : α) (change : Option (α × α)) :=
  (change.map Prod.snd).getD (project old)

def backward {α : Type} (truncate : α → α) (new : α) (change : Option (α × α)) :=
  (change.map Prod.fst).getD (truncate new)

theorem keyed (width added : Nat) (old new : Option Row)
    (valid : ∀ r ∈ old, r.length = width) :
    let project := Option.map (extend added)
    let change := edit project old new
    forward project old change = new ∧
      backward (Option.map (List.take width)) new change = old := by
  dsimp only
  unfold edit
  split
  · subst new
    cases old with
    | none => exact ⟨rfl, rfl⟩
    | some row =>
      have size := valid row rfl
      simp [forward, backward, extend, ← size]
  · exact ⟨rfl, rfl⟩

-- At every full row in the new schema compare counts including zero.
-- The old bag is projected before counting. Distinct rows cannot coalesce.
theorem injective (a b : Row) (added : Nat) (same : extend added a = extend added b) :
    a = b := List.append_cancel_right same

theorem multiplicity (old new : Nat) :
    let change := edit id old new
    forward id old change = new ∧ backward id new change = old := by
  dsimp only
  unfold edit
  split
  · subst new
    exact ⟨rfl, rfl⟩
  · exact ⟨rfl, rfl⟩

end RowDiff

#print axioms RowDiff.keyed
#print axioms RowDiff.injective
#print axioms RowDiff.multiplicity
