-- A comparable key in a stable schema. none means the row is absent.
namespace Changes
variable {Row : Type} [DecidableEq Row]

inductive Result (α : Type) where
  | accept (value : Option α)
  | conflict
  deriving DecidableEq

def propose (base source target : Option Row) : Result Row :=
  if source = base then .accept target
  else if target = base ∨ source = target then .accept source
  else .conflict

theorem preserveMain (b m : Option Row) : propose b b m = .accept m := by
  simp [propose]

theorem sourceOnly (b s : Option Row) : propose b s b = .accept s := by
  by_cases h : s = b <;> simp [propose, h]

theorem identical (b s : Option Row) : propose b s s = .accept s := by
  simp [propose]

theorem conflictIff (b s m : Option Row) :
    propose b s m = .conflict ↔ s ≠ b ∧ m ≠ b ∧ s ≠ m := by
  unfold propose
  split
  · simp_all
  · split <;> simp_all <;> grind

-- Blind source replacement loses a main-only edit. Delete versus edit conflicts.
example : propose (some 1) (some 1) (some 2) = .accept (some 2) := by decide
example : propose (some 1) none (some 2) = .conflict := by decide

-- Apply independently to each dimension within one atomic reservation.
theorem transfer (spent held n cap : Nat) (within : spent + held ≤ cap) (owns : n ≤ held) :
    spent + n + (held - n) = spent + held ∧ spent + n + (held - n) ≤ cap := by
  omega

theorem release (spent held n cap : Nat) (within : spent + held ≤ cap) (owns : n ≤ held) :
    spent + (held - n) ≤ cap ∧ cap - (spent + (held - n)) = cap - (spent + held) + n := by
  omega

end Changes

#print axioms Changes.transfer
