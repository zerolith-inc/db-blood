-- Branches only. A scope is immutable even when deletion protection changes.
-- Paths are local to a scope. Neither paths nor storage ancestry confer rights.
namespace BranchScope

structure Scope where
  database : Nat
  root : Nat
  deriving DecidableEq

structure Key where
  scope : Scope
  id : Nat
  deriving DecidableEq

structure Branch where
  key : Key
  path : String
  masked : Bool

def lookup (scope : Scope) (path : String) (catalog : List Branch) :=
  catalog.find? fun b => decide (b.key.scope = scope ∧ b.path = path)

-- Includes misses and name collisions, at any position in the catalog.
theorem otherScopes (scope : Scope) (path : String) (left extra right : List Branch)
    (outside : ∀ b ∈ extra, b.key.scope ≠ scope) :
    lookup scope path (left ++ extra ++ right) = lookup scope path (left ++ right) := by
  have miss : lookup scope path extra = none := by
    apply List.find?_eq_none.mpr
    intro b hb
    simp [outside b hb]
  unfold lookup at *
  simp only [List.find?_append, miss, Option.or_none]

-- Current grants for this operation are supplied after authentication.
def recheck (grants : List Key) (pinned : Key) (live : Branch) : Bool :=
  decide (pinned = live.key ∧ pinned ∈ grants)

theorem staleSession (grants : List Key) (pinned : Key) (replacement : Branch)
    (fresh : replacement.key ≠ pinned) :
    recheck grants pinned replacement = false := by
  simp [recheck, Ne.symm fresh]

-- Only the identity and origin conditions of approval. Checks, common base,
-- head versions and serialization remain separate obligations.
def reviewScope (grants : List Key) (source target : Key) (s t : Branch) : Bool :=
  recheck grants source s && recheck grants target t &&
    decide (s.key.scope = t.key.scope ∧ s.key ≠ t.key) && !s.masked && !t.masked

theorem approvedPair (grants : List Key) (source target : Key) (s t : Branch)
    (ok : reviewScope grants source target s t = true) :
    source = s.key ∧ target = t.key ∧ source.scope = target.scope ∧ source ≠ target ∧
    source ∈ grants ∧ target ∈ grants ∧ s.masked = false ∧ t.masked = false := by
  simp [reviewScope, recheck] at ok
  grind

private def a : Branch := ⟨⟨⟨1, 1⟩, 3⟩, "staging", false⟩
private def b : Branch := ⟨⟨⟨1, 2⟩, 4⟩, "staging", false⟩
private def prod : Branch := ⟨⟨⟨1, 1⟩, 1⟩, "production", false⟩

example : (lookup a.key.scope "staging" [b, a]).map Branch.key = some a.key := by decide
example : reviewScope [a.key, prod.key] a.key prod.key a prod = true := by decide

end BranchScope
