-- One key’s in-memory history, in ascending commit order. tools/index-lookup
-- checks the two manually translated definitions against the Blood toolchain.
namespace IndexLookup

abbrev Word := BitVec 64

-- Blood 0.0.25 std.slice.partition_point, including @overflow(wrap).
def step (base size : Nat) (accepted : Bool) : Nat × Nat :=
  let b := BitVec.ofNat 64 base
  let n := BitVec.ofNat 64 size
  let half := n >>> 1
  let go : Word := if accepted then 1 else 0
  let mask := 0 - go
  ((b + ((half + 1) &&& mask)).toNat, (half - (go &&& ((n ^^^ 1) &&& 1))).toNat)

theorem step_eq (base size : Nat) (accepted : Bool)
    (pos : 0 < size) (fits : base + size < 2 ^ 64) :
    step base size accepted = if accepted then
      (base + size / 2 + 1, size - size / 2 - 1) else (base, size / 2) := by
  have hb : base % 2 ^ 64 = base := Nat.mod_eq_of_lt (by omega)
  have hn : size % 2 ^ 64 = size := Nat.mod_eq_of_lt (by omega)
  have parity := Nat.xor_mod_two_eq_one (a := size) (b := 1)
  cases accepted
  · simp [step, BitVec.toNat_ofNat, hb, hn, Nat.shiftRight_eq_div_pow]
  · simp only [step, ite_true, show (0 - 1 : Word) = BitVec.allOnes 64 by decide,
      BitVec.and_allOnes, BitVec.toNat_add, BitVec.toNat_sub, BitVec.toNat_ushiftRight,
      BitVec.toNat_ofNat, BitVec.toNat_xor, BitVec.toNat_and, Nat.shiftRight_eq_div_pow,
      hb, hn]
    simp [Nat.and_comm 1, Nat.and_one_is_mod]
    omega

structure Revision where
  version : UInt64
  value : Option (List UInt8)
  deriving DecidableEq

def accepted (cut : UInt64) (r : Revision) := decide (r.version ≤ cut)

-- The bounds imply that the midpoint fits in a u64 before indexing.
-- Each iteration shrinks the interval while retaining the partition point.
def partitionPoint (xs : List Revision) (cut : UInt64) (base size : Nat)
    (bounds : base + size ≤ xs.length) (fits : xs.length < 2 ^ 64) : Fin (xs.length + 1) :=
  if pos : 0 < size then
    let mid := base + size / 2
    have safe : mid < xs.length := by unfold mid; omega
    let go := accepted cut xs[mid]
    let next := step base size go
    partitionPoint xs cut next.1 next.2 (by
      unfold next
      rw [step_eq _ _ _ pos (by omega)]
      split <;> simp <;> omega) fits
  else ⟨base, by omega⟩
termination_by size
decreasing_by
  rw [step_eq _ _ _ pos (by omega)]
  split <;> simp <;> omega

def Sorted (xs : List Revision) := xs.Pairwise (fun a b => a.version ≤ b.version)

-- The reference scans every revision, then takes the last qualifying row.
def eligible (xs : List Revision) (cut : UInt64) := xs.filter (accepted cut)

theorem prefix_eq (xs : List Revision) (cut : UInt64) (sorted : Sorted xs) :
    xs.take (eligible xs cut).length = eligible xs cut ∧
    ∀ i (hi : i < xs.length), accepted cut xs[i] ↔ i < (eligible xs cut).length := by
  induction xs with
  | nil => simp [eligible]
  | cons x xs ih =>
    obtain ⟨head, tail⟩ := List.pairwise_cons.mp sorted
    obtain ⟨eq, test⟩ := ih tail
    by_cases hx : x.version ≤ cut
    · simp only [eligible, List.filter_cons_of_pos (show accepted cut x by simp [accepted, hx]),
        List.length_cons, List.take_succ_cons, List.cons.injEq, true_and]
      refine ⟨eq, ?_⟩
      intro i hi
      cases i with
      | zero => simp [accepted, hx]
      | succ i => simpa [eligible] using test i (by omega)
    · have empty : eligible (x :: xs) cut = [] := by
        apply List.filter_eq_nil_iff.mpr
        intro r hr
        simp only [accepted, decide_eq_true_eq]
        rcases List.mem_cons.mp hr with rfl | hr
        · exact hx
        · exact fun le => hx (UInt64.le_trans (head r hr) le)
      rw [empty]
      simp only [List.length_nil, List.take_zero, true_and, Nat.not_lt_zero, iff_false]
      intro i hi
      exact List.filter_eq_nil_iff.mp empty _ (List.getElem_mem hi)

theorem partition_eq (xs : List Revision) (cut : UInt64) (base size : Nat) (sorted : Sorted xs)
    (bounds : base + size ≤ xs.length) (fits : xs.length < 2 ^ 64)
    (lo : base ≤ (eligible xs cut).length)
    (hi : (eligible xs cut).length ≤ base + size) :
    (partitionPoint xs cut base size bounds fits).val = (eligible xs cut).length := by
  induction base, size, bounds using partitionPoint.induct xs cut fits with
  | case1 base size bounds pos mid safe go next ih =>
    rw [partitionPoint, dite_eq_left pos]
    have test : go ↔ mid < (eligible xs cut).length := (prefix_eq xs cut sorted).2 _ safe
    apply ih <;> unfold next <;> rw [step_eq _ _ _ pos (by omega)] <;>
      simp only [test] <;> split <;> simp <;> omega
  | case2 base size bounds done =>
    rw [partitionPoint, dite_eq_right done]
    dsimp only
    omega

-- Keep the winning revision until the last projection. A tombstone is
-- distinguishable from an empty history even though both return none.
def winner (xs : List Revision) (cut : UInt64) (fits : xs.length < 2 ^ 64) :=
  let stop := partitionPoint xs cut 0 xs.length (by omega) fits
  if zero : stop.val = 0 then none
  else
    have safe : stop.val - 1 < xs.length := by omega
    some xs[stop.val - 1]

theorem winner_eq (xs : List Revision) (cut : UInt64) (fits : xs.length < 2 ^ 64)
    (sorted : Sorted xs) :
    winner xs cut fits = (eligible xs cut).getLast? := by
  have len : (eligible xs cut).length ≤ xs.length := List.length_filter_le _ _
  have e := partition_eq xs cut 0 xs.length sorted (by omega) fits (Nat.zero_le _) (by omega)
  unfold winner
  dsimp only
  split <;> rename_i h
  · rw [e] at h
    simp [List.length_eq_zero_iff.mp h]
  rw [← List.getElem?_eq_getElem, e]
  have prefix' := (prefix_eq xs cut sorted).1
  rw [List.getLast?_eq_getElem?]
  conv => rhs; lhs; rw [← prefix']
  rw [List.getElem?_take]
  split <;> first | rfl | omega

def visible (xs : List Revision) (cut : UInt64) (fits : xs.length < 2 ^ 64) :=
  (winner xs cut fits).bind Revision.value

theorem visible_eq (xs : List Revision) (cut : UInt64) (fits : xs.length < 2 ^ 64)
    (sorted : Sorted xs) :
    visible xs cut fits = (eligible xs cut).getLast?.bind Revision.value := by
  rw [visible, winner_eq xs cut fits sorted]

theorem deletion_masks (xs : List Revision) (cut version : UInt64)
    (fits : xs.length < 2 ^ 64) (sorted : Sorted xs)
    (deleted : (eligible xs cut).getLast? = some ⟨version, none⟩) :
    visible xs cut fits = none := by
  rw [visible_eq xs cut fits sorted, deleted]
  rfl

end IndexLookup

#print axioms IndexLookup.visible_eq
