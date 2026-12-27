-- A reference codec for one fixed comparison schema. All suffixes are arbitrary.
namespace KeyOrder

abbrev Byte := Fin 256
abbrev Bytes := List Byte
abbrev Small := {x : Int // -32768 ≤ x ∧ x < 32768}

-- Minimal failures of unframed concatenation and raw byte comparison.
example : (([], [0]) : Bytes × Bytes) ≠ ([0], []) ∧
    ([] ++ [0] : Bytes) = [0] ++ [] := by decide
example : (-1 : Int) < 0 ∧ ¬ ([255, 255] : Bytes) < [0, 0] := by decide
example : ([] : Bytes) < [0] ∧ ¬ ([255] : Bytes) < [] := by decide

def orient (desc : Bool) (b : Byte) : Byte :=
  if desc then ⟨255 - b.val, by omega⟩ else b

@[simp] theorem orient_twice (d : Bool) (b : Byte) : orient d (orient d b) = b := by
  cases d <;> apply Fin.ext <;> simp [orient] <;> omega

def int2 (d : Bool) (x : Small) : Bytes :=
  let n := (x.val + 32768).toNat
  [orient d ⟨n / 256, by omega⟩, orient d ⟨n % 256, by omega⟩]

def readInt2 (d : Bool) : Bytes → Option (Small × Bytes)
  | a :: b :: rest =>
    let n := (orient d a).val * 256 + (orient d b).val
    some (⟨(n : Int) - 32768, by omega⟩, rest)
  | _ => none

theorem int2_roundtrip (d : Bool) (x : Small) (s : Bytes) :
    readInt2 d (int2 d x ++ s) = some (x, s) := by
  simp [int2, readInt2, Subtype.ext_iff]
  omega

-- The tie rule is just as important as strict order for composite keys.
def Ordered {α : Type} (encode : α → Bytes) (before : α → α → Prop) : Prop :=
  ∀ x y s t, encode x ++ s < encode y ++ t ↔ before x y ∨ x = y ∧ s < t

theorem int2_order (d : Bool) :
    Ordered (int2 d) (fun x y => if d then y.val < x.val else x.val < y.val) := by
  intro x y s t
  by_cases h : s < t <;> cases d <;>
    simp [h, int2, orient, List.cons_lt_cons_iff, Fin.lt_def, Fin.ext_iff, Subtype.ext_iff] <;>
    omega

def binary (d : Bool) : Bytes → Bytes
  | [] => [orient d 0]
  | b :: bs => orient d 1 :: orient d b :: binary d bs

def readBinary (d : Bool) : Bytes → Option (Bytes × Bytes)
  | [] => none
  | tag :: bs =>
    if tag = orient d 0 then some ([], bs)
    else if tag = orient d 1 then
      match bs with
      | [] => none
      | b :: rest => (readBinary d rest).map fun (xs, s) => (orient d b :: xs, s)
    else none

theorem binary_roundtrip (d : Bool) (bs s : Bytes) :
    readBinary d (binary d bs ++ s) = some (bs, s) := by
  have h : orient d 1 ≠ orient d 0 := by cases d <;> decide
  induction bs with
  | nil => rw [binary, List.singleton_append, readBinary.eq_def]; simp
  | cons b bs ih => simp [binary, readBinary, h, ih]

theorem binary_order (d : Bool) :
    Ordered (binary d) (fun x y => if d then y < x else x < y) := by
  intro x y s t
  induction x generalizing y with
  | nil =>
    cases y <;> cases d <;> simp +decide [binary, orient, List.cons_lt_cons_iff]
  | cons a xs ih =>
    cases y with
    | nil =>
      cases d <;> simp +decide [binary, orient, List.cons_lt_cons_iff]
    | cons b ys =>
      simp only [binary, List.cons_append, List.cons_lt_cons_self, List.cons_lt_cons_iff,
        ih, List.cons.injEq]
      have lt : 255 - a.val < 255 - b.val ↔ b.val < a.val := by omega
      have eq : 255 - a.val = 255 - b.val ↔ b.val = a.val := by omega
      cases d <;> simp [orient, Fin.lt_def, Fin.ext_iff, lt, eq, and_or_left, or_assoc,
        and_assoc, eq_comm]

def nullTag (first : Bool) : Byte := if first then 0 else 2

def field {α : Type} (first : Bool) (encode : α → Bytes) : Option α → Bytes
  | none => [nullTag first]
  | some x => 1 :: encode x

def readField {α : Type} (first : Bool) (decode : Bytes → Option (α × Bytes)) :
    Bytes → Option (Option α × Bytes)
  | [] => none
  | tag :: rest =>
    if tag = nullTag first then some (none, rest)
    else if tag = 1 then (decode rest).map fun (x, s) => (some x, s)
    else none

theorem field_roundtrip {α : Type} {encode : α → Bytes} {decode : Bytes → Option (α × Bytes)}
    (roundtrip : ∀ x s, decode (encode x ++ s) = some (x, s))
    (first : Bool) (x : Option α) (s : Bytes) :
    readField first decode (field first encode x ++ s) = some (x, s) := by
  have h : (1 : Byte) ≠ nullTag first := by cases first <;> decide
  cases x <;> simp [field, readField, h, roundtrip]

def nullable {α : Type} (first : Bool) (before : α → α → Prop) : Option α → Option α → Prop
  | none, none => False
  | none, some _ => first = true
  | some _, none => first = false
  | some x, some y => before x y

theorem field_order {α : Type} {encode : α → Bytes} {before : α → α → Prop}
    (ordered : Ordered encode before) (first : Bool) :
    Ordered (field first encode) (nullable first before) := by
  intro x y s t
  cases x <;> cases y <;> cases first <;>
    simp +decide [field, nullable, nullTag, List.cons_lt_cons_iff, ordered _ _ _ _]

-- The second definition can choose a different direction and NULL order.
theorem pair_order {α β : Type} {ea : α → Bytes} {eb : β → Bytes}
    {ra : α → α → Prop} {rb : β → β → Prop} (ha : Ordered ea ra) (hb : Ordered eb rb) :
    Ordered (fun p : α × β => ea p.1 ++ eb p.2)
      (fun p q => ra p.1 q.1 ∨ p.1 = q.1 ∧ rb p.2 q.2) := by
  rintro ⟨x, y⟩ ⟨u, v⟩ s t
  simp [List.append_assoc, ha _ _ _ _, hb _ _ _ _, and_or_left, and_assoc, or_assoc]

-- Equality of complete byte strings implies the same value and the same suffix.
theorem no_collision {α : Type} {encode : α → Bytes} {decode : Bytes → Option (α × Bytes)}
    (roundtrip : ∀ x s, decode (encode x ++ s) = some (x, s))
    (x y : α) (s t : Bytes) :
    encode x ++ s = encode y ++ t ↔ x = y ∧ s = t := by
  constructor
  · intro h
    simpa [roundtrip] using congrArg decode h
  · rintro ⟨rfl, rfl⟩
    rfl

-- Fixed inputs make the reference representation reviewable independently of the laws.
example : int2 false ⟨-32768, by decide⟩ = [0, 0] := by decide
example : int2 false ⟨-1, by decide⟩ = [127, 255] := by decide
example : int2 false ⟨0, by decide⟩ = [128, 0] := by decide
example : int2 false ⟨32767, by decide⟩ = [255, 255] := by decide
example : binary false [0, 255] = [1, 0, 1, 255, 0] := by decide
example : field false (int2 false) (some ⟨0, by decide⟩) ++
    field true (binary true) (some [0]) = [1, 128, 0, 1, 254, 255, 255] := by decide
example : field false (binary false) (some []) ++ field false (binary false) (some [0]) <
    field false (binary false) (some [0]) ++ field false (binary false) (some []) := by decide
example : readInt2 false [128] = none := by decide
example : readBinary false [1, 0] = none := by decide
example : readBinary true [253] = none := by decide
example : readField false (readBinary false) [0] = none := by decide

end KeyOrder

#print axioms KeyOrder.pair_order
