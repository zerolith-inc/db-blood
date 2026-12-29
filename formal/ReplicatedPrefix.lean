-- One promised pair. Accepted logs from a single epoch have a unique
-- proposer and must be comparable. Different epochs need no such premise.
namespace ReplicatedPrefix

structure Vote (α : Type) where
  epoch : Nat
  log : List α

variable {α : Type}

def choose (a b : Vote α) : List α :=
  if a.epoch = b.epoch then
    if a.log.length ≥ b.log.length then a.log else b.log
  else if a.epoch > b.epoch then a.log else b.log

theorem newer (a b : Vote α) (h : a.epoch < b.epoch) :
    choose a b = b.log ∧ choose b a = b.log := by
  simp [choose, Nat.ne_of_lt h, (Nat.ne_of_lt h).symm, h, Nat.not_lt.mpr (Nat.le_of_lt h)]

theorem comparable (a b : Vote α) (same : a.epoch = b.epoch)
    (ordered : a.log <+: b.log ∨ b.log <+: a.log) :
    a.log <+: choose a b ∧ b.log <+: choose a b := by
  simp only [choose, same, ite_true]
  split
  · rename_i h
    rcases ordered with p | p
    · have eq := p.eq_of_length (Nat.le_antisymm p.length_le h)
      simp [eq]
    · exact ⟨List.prefix_refl _, p⟩
  · rename_i h
    rcases ordered with p | p
    · exact ⟨p, List.prefix_refl _⟩
    · exact False.elim (h p.length_le)

theorem equalLengthConflict (a b : List α) (size : a.length = b.length)
    (different : a ≠ b) : ¬ a <+: b := fun p => different (p.eq_of_length size)

end ReplicatedPrefix

#print axioms ReplicatedPrefix.newer
#print axioms ReplicatedPrefix.comparable
#print axioms ReplicatedPrefix.equalLengthConflict
