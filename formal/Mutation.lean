-- Already typed, non-null POST fields. JSON grammar and u64 bounds are
-- checked at the Blood entry point. Only PATCH accepts an explicit null.
namespace Mutation

inductive Cut where
  | head
  | version (v : Nat)
  | time (t : Nat)

inductive Source where
  | branch (id : Nat) (cut : Cut)
  | snapshot (id : Nat)

abbrev Fields := Option Nat × Option Nat × Option Nat × Option Nat

def source : Fields → Option Source
  | (some b, none, none, none) => some (.branch b .head)
  | (some b, none, some v, none) => some (.branch b (.version v))
  | (some b, none, none, some t) => some (.branch b (.time t))
  | (none, some s, none, none) => some (.snapshot s)
  | _ => none

def fields : Source → Fields
  | .branch b .head => (some b, none, none, none)
  | .branch b (.version v) => (some b, none, some v, none)
  | .branch b (.time t) => (some b, none, none, some t)
  | .snapshot s => (none, some s, none, none)

-- No two accepted sets of selectors collapse into the same retry payload.
theorem recoverSource (f : Fields) (s : Source) :
    source f = some s ↔ fields s = f := by
  constructor
  · intro h
    unfold source at h
    split at h <;> cases h <;> rfl
  · rintro rfl
    cases s with
    | branch _ cut => cases cut <;> rfl
    | snapshot => rfl

-- Outer none means absent or rejected, inner none means explicit clear.
def patch : Option (Option Nat) → Option (Option Nat)
  | some none => some none
  | some (some (n + 1)) => some (some (n + 1))
  | _ => none

theorem recoverPatch (f : Option (Option Nat)) (ttl : Option Nat) :
    patch f = some ttl ↔ f = some ttl ∧ ttl ≠ some 0 := by
  constructor
  · intro h
    unfold patch at h
    split at h <;> cases h <;> exact ⟨rfl, by simp⟩
  · rintro ⟨rfl, h⟩
    cases ttl with
    | none => rfl
    | some n => cases n <;> simp_all [patch]

end Mutation
