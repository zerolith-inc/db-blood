-- Pure SQL predicates only. Evaluation order, errors and coercions are outside this model.
inductive Truth where
  | yes | no | unknown
  deriving DecidableEq, Repr

namespace Truth

def neg : Truth → Truth
  | yes => no
  | no => yes
  | unknown => unknown

def conj : Truth → Truth → Truth
  | yes, x => x
  | no, _ => no
  | unknown, no => no
  | unknown, _ => unknown

def disj : Truth → Truth → Truth
  | yes, _ => yes
  | no, x => x
  | unknown, yes => yes
  | unknown, _ => unknown

def passes (p : Truth) : Bool := decide (p = yes)
def acceptsCheck (p : Truth) : Bool := decide (p ≠ no)

theorem doubleNegation (a : Truth) : a.neg.neg = a := by cases a <;> rfl
theorem deMorgan (a b : Truth) : (a.disj b).neg = a.neg.conj b.neg := by
  cases a <;> cases b <;> rfl

theorem filterAnd (a b : Truth) : (a.conj b).passes = (a.passes && b.passes) := by
  cases a <;> cases b <;> rfl

theorem checkVsWhere (a : Truth) : a.acceptsCheck = (!a.neg.passes) := by
  cases a <;> rfl

def someTrue (xs : List Truth) := xs.foldr disj no
def allTrue (xs : List Truth) := xs.foldr conj yes

-- Includes the empty input. A NULL array is a distinct SQL value, not a list.
theorem negatedAny (xs : List Truth) : (someTrue xs).neg = allTrue (xs.map neg) := by
  induction xs with
  | nil => rfl
  | cons a tail ih =>
    change (a.disj (someTrue tail)).neg = a.neg.conj (allTrue (tail.map neg))
    rw [deMorgan, ih]

theorem anyPasses (xs : List Truth) : (someTrue xs).passes = xs.any passes := by
  induction xs with
  | nil => rfl
  | cons a tail ih =>
    change (a.disj (someTrue tail)).passes = (a.passes || tail.any passes)
    rw [← ih]
    cases a <;> cases someTrue tail <;> rfl

def field : Truth → String
  | yes => "t"
  | no => "f"
  | unknown => "u"

end Truth

def main : IO Unit := do
  let values := [Truth.yes, Truth.no, Truth.unknown]
  for a in values do
    for b in values do
      IO.println s!"{a.field}\t{b.field}\t{a.neg.field}\t{(a.conj b).field}\t{(a.disj b).field}\t{a.passes}\t{a.acceptsCheck}"
