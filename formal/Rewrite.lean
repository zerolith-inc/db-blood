-- Finite bags and total, deterministic predicates only. Option Bool represents
-- SQL Boolean with none = UNKNOWN. No claims about errors, order or plan choice.
namespace Rewrite

variable {Row : Type} (p : Row → Option Bool)

def part (v : Option Bool) (rows : List Row) : List Row :=
  rows.filter fun r => p r == v

-- For any projected value, choose weight 1 on its preimage and 0 elsewhere.
-- This counts each duplicate, even when the projected value is NULL.
theorem partition (weight : Row → Nat) (rows : List Row) :
    (rows.map weight).sum =
    ((part p (some true) rows).map weight).sum +
    ((part p (some false) rows).map weight).sum +
    ((part p none rows).map weight).sum := by
  induction rows with
  | nil => rfl
  | cons r rs ih =>
    cases h : p r with
    | none => simp [part, h] at *; omega
    | some b => cases b <;> simp [part, h] at * <;> omega

-- NoREC: WHERE counts just the rows whose projected truth indicator is 1.
theorem projectedCount (rows : List Row) :
    (part p (some true) rows).length =
    (rows.map fun r => if p r == some true then 1 else 0).sum := by
  induction rows with
  | nil => rfl
  | cons r rs ih =>
    cases h : p r with
    | none => simp [part, h] at *; omega
    | some b => cases b <;> simp [part, h] at * <;> omega

end Rewrite
