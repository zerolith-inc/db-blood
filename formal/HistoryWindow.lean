-- UTC elapsed seconds on one existing branch, with complete committed history.
namespace HistoryWindow

def defaultSeconds : Nat := 24 * 60 * 60

def ordinary (now span atTime : Nat) : Prop :=
  span > 0 ∧ now - span ≤ atTime ∧ atTime ≤ now

theorem elapsed (now span t : Nat) :
    ordinary now span t ↔ span > 0 ∧ t ≤ now ∧ now - t ≤ span := by
  unfold ordinary
  omega

theorem boundary (t : Nat) :
    ordinary (t + 86400) defaultSeconds t ∧
    ¬ ordinary (t + 86401) defaultSeconds t := by
  unfold ordinary defaultSeconds
  omega

theorem noFuture (now span t : Nat) (h : now < t) : ¬ ordinary now span t := by
  unfold ordinary
  omega

theorem disabled (now t : Nat) : ¬ ordinary now 0 t := by
  unfold ordinary
  omega

-- Commit times may tie. Version numbers break ties in publication order.
structure Cut where
  time : Nat
  version : Nat

def latest (history : Cut → Prop) (t : Nat) (c : Cut) : Prop :=
  history c ∧ c.time ≤ t ∧ ∀ d, history d → d.time ≤ t →
    d.time < c.time ∨ (d.time = c.time ∧ d.version ≤ c.version)

-- Retain the winner at the lower bound, all newer commits and independent
-- roots. An arbitrary root cannot change the answer inside the window.
def trimmed (history pinned : Cut → Prop) (lo : Nat) (c : Cut) : Prop :=
  history c ∧ (lo ≤ c.time ∨ latest history lo c ∨ pinned c)

theorem preserve (history pinned : Cut → Prop) (now span t : Nat) (c : Cut)
    (allowed : ordinary now span t) (winner : latest history t c) :
    latest (trimmed history pinned (now - span)) t c := by
  obtain ⟨hc, ht, maximal⟩ := winner
  refine ⟨⟨hc, ?_⟩, ht, fun d hd hdt => maximal d hd.1 hdt⟩
  by_cases newer : now - span ≤ c.time
  · exact Or.inl newer
  · exact Or.inr (Or.inl ⟨hc, Nat.le_of_not_ge newer,
      fun d hd hdl => maximal d hd (Nat.le_trans hdl allowed.2.1)⟩)

-- Removing every commit older than the bound loses this unchanged value.
example : ordinary 86402 defaultSeconds 2 ∧
    ¬ (86402 - defaultSeconds ≤ (1 : Nat)) := by
  unfold ordinary defaultSeconds
  omega

end HistoryWindow

#print axioms HistoryWindow.preserve
