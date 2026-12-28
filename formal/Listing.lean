-- One database and namespace, after deadline observation. Permission is
-- supplied by the caller. The model proves selection, not grant evaluation.
namespace Listing

structure Root where
  id : Nat
  name : String
  cut : Nat

def visible (roots : List Root) (allowed : Option (List Nat)) : List Root :=
  match allowed with
  | none => roots
  | some ids => roots.filter fun r => ids.contains r.id

theorem administrator (roots : List Root) : visible roots none = roots := rfl

theorem empty (roots : List Root) : visible roots (some []) = [] := by
  simp [visible]

theorem exact_roots (roots : List Root) (ids : List Nat) (r : Root) :
    r ∈ visible roots (some ids) ↔ r ∈ roots ∧ r.id ∈ ids := by
  simp [visible]

theorem ordered (roots : List Root) (allowed : Option (List Nat))
    (h : roots.Pairwise fun a b => a.id < b.id) :
    (visible roots allowed).Pairwise fun a b => a.id < b.id := by
  cases allowed with
  | none => exact h
  | some ids => exact h.sublist (List.filter_sublist ..)

theorem same_permissions (roots : List Root) (xs ys : List Nat)
    (same : ∀ id, id ∈ xs ↔ id ∈ ys) :
    visible roots (some xs) = visible roots (some ys) := by
  have eq : (fun r : Root => xs.contains r.id) = (fun r : Root => ys.contains r.id) := by
    funext r
    apply Bool.eq_iff_iff.mpr
    simp [same]
  simp only [visible, eq]

end Listing
