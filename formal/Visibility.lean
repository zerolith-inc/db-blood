inductive Delta where
  | inherit
  | put (value : UInt8)
  | delete

def visible (base : Option UInt8) : Delta → Option UInt8
  | .inherit => base
  | .put value => some value
  | .delete => none

theorem deleteHidesBase (base : Option UInt8) : visible base .delete = none := rfl

theorem overrideIgnoresBase (a b : Option UInt8) (delta : Delta)
    (h : delta ≠ .inherit) : visible a delta = visible b delta := by
  cases delta with
  | inherit => exact False.elim (h rfl)
  | put _ | delete => rfl

private def field : Option UInt8 → String
  | none => "none"
  | some value => toString value

private def operation : Delta → String
  | .inherit => "inherit\tnone"
  | .put value => s!"put\t{value}"
  | .delete => "delete\tnone"

def main : IO Unit := do
  for base in [none, some 0, some 255] do
    for delta in [Delta.inherit, .put 0, .put 255, .delete] do
      IO.println s!"{field base}\t{operation delta}\t{field (visible base delta)}"
