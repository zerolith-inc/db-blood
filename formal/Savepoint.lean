-- Newest first. Each boundary carries the entire private state, including
-- both the pending session value and any transaction-local override.
namespace Savepoint

variable {α : Type}

def find (key : String) : List (String × α) → Option (α × List (String × α))
  | [] => none
  | (name, state) :: rest =>
    if name = key then some (state, rest) else find key rest

-- RELEASE keeps the current state and removes the target and all newer
-- entries. Older entries may have the same name.
theorem nearest (key : String) (state : α) (newer older : List (String × α))
    (h : ∀ p ∈ newer, p.1 ≠ key) :
    find key (newer ++ (key, state) :: older) = some (state, older) := by
  induction newer with
  | nil => simp [find]
  | cons p ps ih =>
    rcases p with ⟨name, value⟩
    simp only [List.forall_mem_cons] at h
    simp [find, show name ≠ key from h.1, ih h.2]

-- ROLLBACK TO restores the selected state and reinstalls that boundary.
def rollback (key : String) (stack : List (String × α)) :=
  (find key stack).map fun (state, rest) => (state, (key, state) :: rest)

theorem repeatable (key : String) (stack : List (String × α)) :
    (rollback key stack).bind (fun result => rollback key result.2) = rollback key stack := by
  unfold rollback
  cases find key stack with
  | none => rfl
  | some result => simp [find]

end Savepoint

#print axioms Savepoint.nearest
#print axioms Savepoint.repeatable
