-- A single text-format DataRow field followed by arbitrary bytes.
-- The outer message length, column count and UTF-8 validation are separate.
namespace DataRow

abbrev Bytes := List (Fin 256)
abbrev Payload := { bs : Bytes // bs.length < 2147483648 }

def word (n : Nat) : Bytes :=
  [⟨n / 16777216 % 256, by omega⟩, ⟨n / 65536 % 256, by omega⟩,
   ⟨n / 256 % 256, by omega⟩, ⟨n % 256, by omega⟩]

def field : Option Payload → Bytes
  | none => word 4294967295
  | some bs => word bs.val.length ++ bs.val

def readPayload (n : Nat) (rest : Bytes) : Option (Option Bytes × Bytes) :=
  if n = 4294967295 then some (none, rest)
  else if n < 2147483648 ∧ n ≤ rest.length then some (some (rest.take n), rest.drop n)
  else none

def readField : Bytes → Option (Option Bytes × Bytes)
  | a :: b :: c :: d :: rest =>
    readPayload (a.val * 16777216 + b.val * 65536 + c.val * 256 + d.val) rest
  | _ => none

theorem split_word (n : Nat) (bound : n < 4294967296) (tail : Bytes) :
    readField (word n ++ tail) = readPayload n tail := by
  have h : n / 16777216 % 256 * 16777216 + n / 65536 % 256 * 65536 +
      n / 256 % 256 * 256 + n % 256 = n := by omega
  simp [word, readField, h]

theorem roundtrip (x : Option Payload) (tail : Bytes) :
    readField (field x ++ tail) = some (x.map Subtype.val, tail) := by
  cases x with
  | none =>
    rw [field, split_word _ (by decide)]
    simp [readPayload]
  | some x =>
    have bound := x.property
    have ne : x.val.length ≠ 4294967295 := by omega
    rw [field, List.append_assoc, split_word _ (by omega)]
    simp [readPayload, ne, bound]

example : field none = [255, 255, 255, 255] := by decide
example : field (some ⟨[], by decide⟩) = [0, 0, 0, 0] := by decide
example : readField [128, 0, 0, 0] = none := by decide
example : readField [0, 0, 0, 1] = none := by decide

end DataRow

#print axioms DataRow.roundtrip

namespace ReturningSize

-- The PostgreSQL StringInfo stores the body and a trailing NUL. The
-- protocol length includes four more bytes. The type byte is separate.
theorem frameFits (body : Nat) (accepted : body < 1073741823) :
    body + 4 ≤ 2147483647 := by omega

-- INSERT INTO t VALUES('<n ASCII bytes>') RETURNING v,v,... (1664 v's).
-- ZCR2 frames variable fields by length. The branch edit has heap and counter entries.
example : let n := 1310720
          let query := n + 3362 + 5
          let wal := (60 + 8 + 8) + 33 + (8 + 6 + 8) + (8 + 14 + 18 + n)
          query ≤ 1073741822 ∧ wal = 1310891 ∧ wal ≤ 1073741824 ∧ n ≤ 2147483647 ∧
          1664 * (4 + n) > 1073741823 ∧ 6 + 1664 * (4 + n) > 2147483647 := by decide

end ReturningSize
