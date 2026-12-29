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

namespace PortableView

-- The projection starts at an already resolved committed cut. Prove that
-- rebuilding a lookup from the exported rows needs no private postings.
structure Row where
  locator : Nat
  key : String
  deriving DecidableEq

structure Cut where
  rows : List Row
  high : Nat
  privateKeys : List String
  postings : String → List Row

def project (v : Cut) := (v.rows, v.high)

def lookup (image : List Row × Nat) (k : String) :=
  image.1.filter fun r => r.key == k

theorem independent (v : Cut) (extra : List String) (idx : String → List Row) :
    project { v with privateKeys := extra, postings := idx } = project v := rfl

theorem rebuilt (v : Cut) (k : String) (r : Row) :
    r ∈ lookup (project v) k ↔ r ∈ v.rows ∧ r.key = k := by
  simp [project, lookup]

-- Both durable counters use one-based tickets. The SQL OID for ticket
-- n is 16383+n. Even a deleted row or aborted shared reservation counts.
def next (high limit : Nat) := if high < limit then some (high + 1) else none

theorem fresh (v : Cut) (limit used ticket : Nat) (old : used ≤ v.high)
    (allocated : next (project v).2 limit = some ticket) :
    used < ticket ∧ ticket ≤ limit := by
  simp only [next, project] at allocated
  by_cases h : v.high < limit <;> simp [h] at allocated
  omega

example : next 3 10 = some 4 ∧ next 2 10 ≠ some 4 ∧ next 10 10 = none := by decide

end PortableView
