/-
  ArbPartitionR19.lean — R19 Market-Family Partition Completeness &
  Adversarial False-Arbitrage Counterexample Proofs

  Pure Lean 4 (`Init` only — ZERO Mathlib imports, ZERO `sorry`, ZERO custom axioms).
  Extends Domain 1 (`ArbPartition.lean`) for R19 market classification & two-tier
  settlement expansion across:
    - General `n`-way reciprocal-stake arbitrage & exhaustive partition soundness
    - Same-scope pruned combo partitions (`x:h2h&totals`, `x:h2h&totals_0.5`,
      `x:totals_1.5&btts`, `x:1h_h2h&h2h`, general score-projected combos)
    - Odd/Even parity markets (standard `0 = even` across match/period/team scopes)
    - Team totals (`home_totals`, `away_totals`) & cross-line team totals
    - Period-scoped markets (`1h`/`2h`/`q1..q4`/`p1..p3`/`set1..set7`: 1X2, Totals,
      Asian Handicap, BTTS, DNB vs Double Chance with draw refund bonus)
    - Countable non-goal units (corners, cards, shots, tennis games, volleyball
      points/sets) under unified counting rules, Team To Score, Clean Sheet,
      and Double Chance vs single 1X2 complements
    - Combo constituent-family settlement incompatibility propagation
    - 11 exact-rational false-arbitrage counterexamples (including BOTH live bugs
      caught in `surebet/markets.py:147` + `surebet/ingestion/semantics.py:115-125`:
      ice hockey `x:h2h_regtime&totals_0.5&rt_btts` and handball
      `x:1h_totals_0.5&2h_totals_0.5&totals_0.5`, plus Odd/Even zero/OT parity
      flip, card counting 2-vs-3 asymmetry, tennis super-tiebreak game count,
      basketball two-leg draw & Q4/2H OT mismatch, hockey shootout goal, and
      volleyball golden set).

  All arithmetic uses exact integer / exact rational (`Q := Int × Nat`, `den > 0`).
-/

namespace ArbPartitionR19

/-! ## 1. Version-independent `Init`-only `Int` arithmetic helpers -/

private theorem int_mul_pos {a b : Int} (ha : 0 < a) (hb : 0 < b) : 0 < a * b :=
  Int.mul_pos ha hb

private theorem int_mul_nonneg {a b : Int} (ha : 0 ≤ a) (hb : 0 ≤ b) : 0 ≤ a * b :=
  Int.mul_nonneg ha hb

private theorem int_mul_lt_of_pos_right {a b c : Int} (hab : a < b) (hc : 0 < c) :
    a * c < b * c := by
  have h : 0 < (b - a) * c := int_mul_pos (by omega) hc
  rw [Int.sub_mul] at h
  omega

private theorem int_mul_le_of_nonneg_right {a b c : Int} (hab : a ≤ b) (hc : 0 ≤ c) :
    a * c ≤ b * c := by
  have h : 0 ≤ (b - a) * c := int_mul_nonneg (by omega) hc
  rw [Int.sub_mul] at h
  omega

private theorem int_lt_of_mul_lt_right {a b c : Int} (hc : 0 < c) (h : a * c < b * c) :
    a < b := by
  have hcontra : ¬ (b ≤ a) := by
    intro hba
    have hle : b * c ≤ a * c := int_mul_le_of_nonneg_right hba (by omega)
    omega
  omega

/-! ## 2. Exact Rational Numbers `Q` (pure `Init`) -/

/-- Exact rational number `num / den` with strictly positive denominator `den > 0`. -/
structure Q where
  num : Int
  den : Nat
  den_pos : 0 < den
deriving Repr

namespace Q

def ofInt (z : Int) : Q :=
  ⟨z, 1, by omega⟩

def zero : Q := ofInt 0
def one : Q := ofInt 1

def add (x y : Q) : Q :=
  ⟨x.num * (y.den : Int) + y.num * (x.den : Int), x.den * y.den,
    Nat.mul_pos x.den_pos y.den_pos⟩

def mul (x y : Q) : Q :=
  ⟨x.num * y.num, x.den * y.den, Nat.mul_pos x.den_pos y.den_pos⟩

def half (x : Q) : Q :=
  ⟨x.num, 2 * x.den, by have := x.den_pos; omega⟩

/-- Decimal odds are valid iff `o > 1`, i.e., `den < num`. -/
def isValidOdds (o : Q) : Prop :=
  (o.den : Int) < o.num

/-- Strictly positive rational (`x > 0`). -/
def isPos (x : Q) : Prop :=
  0 < x.num

/-- Non-negative rational (`x ≥ 0`). -/
def isNonneg (x : Q) : Prop :=
  0 ≤ x.num

/-- Exact rational strict inequality `x < y`. -/
def lt (x y : Q) : Prop :=
  x.num * (y.den : Int) < y.num * (x.den : Int)

/-- Exact rational non-strict inequality `x ≤ y`. -/
def le (x y : Q) : Prop :=
  x.num * (y.den : Int) ≤ y.num * (x.den : Int)

/-- Exact rational equality `x = y`. -/
def eqv (x y : Q) : Prop :=
  x.num * (y.den : Int) = y.num * (x.den : Int)

instance (x y : Q) : Decidable (lt x y) :=
  inferInstanceAs (Decidable (x.num * (y.den : Int) < y.num * (x.den : Int)))

instance (x y : Q) : Decidable (le x y) :=
  inferInstanceAs (Decidable (x.num * (y.den : Int) ≤ y.num * (x.den : Int)))

instance (x y : Q) : Decidable (eqv x y) :=
  inferInstanceAs (Decidable (x.num * (y.den : Int) = y.num * (x.den : Int)))

/-- Exact reciprocal `1 / o` for positive odds (returns `0` if `o.num ≤ 0`, so total & `Init`-only). -/
def invPos (o : Q) : Q :=
  if h : 0 < o.num then
    ⟨(o.den : Int), o.num.toNat, by omega⟩
  else
    zero

private theorem zero_isNonneg : zero.isNonneg := by
  unfold zero ofInt isNonneg; dsimp only; omega

private theorem one_isNonneg : one.isNonneg := by
  unfold one ofInt isNonneg; dsimp only; omega

private theorem one_isPos : one.isPos := by
  unfold one ofInt isPos; dsimp only; omega

theorem validOdds_pos {o : Q} (ho : o.isValidOdds) : 0 < o.num := by
  unfold isValidOdds at ho
  have hd : 0 < (o.den : Int) := by have := o.den_pos; omega
  omega

theorem isNonneg_of_isPos {x : Q} (hx : x.isPos) : x.isNonneg := by
  unfold isPos isNonneg at *; omega

theorem invPos_isPos {o : Q} (ho : o.isValidOdds) : (invPos o).isPos := by
  have hpos : 0 < o.num := validOdds_pos ho
  have hd : 0 < (o.den : Int) := by have := o.den_pos; omega
  unfold invPos
  rw [dif_pos hpos]
  unfold isPos; dsimp only; exact hd

theorem invPos_mul_eqv_one {o : Q} (ho : o.isValidOdds) : eqv (mul (invPos o) o) one := by
  have hpos : 0 < o.num := validOdds_pos ho
  unfold invPos
  rw [dif_pos hpos]
  unfold eqv mul one ofInt
  dsimp only
  change ((o.den : Int) * o.num) * 1 = 1 * ((o.num.toNat : Int) * (o.den : Int))
  have htn : (o.num.toNat : Int) = o.num := by omega
  rw [htn, Int.mul_one, Int.one_mul, Int.mul_comm]

theorem lt_of_lt_of_le {x y z : Q} (hxy : lt x y) (hyz : le y z) : lt x z := by
  unfold lt le at *
  have hx : 0 < (x.den : Int) := by have := x.den_pos; omega
  have hy : 0 < (y.den : Int) := by have := y.den_pos; omega
  have hz : 0 < (z.den : Int) := by have := z.den_pos; omega
  have h1 : x.num * (y.den : Int) * (z.den : Int) < y.num * (x.den : Int) * (z.den : Int) :=
    int_mul_lt_of_pos_right hxy hz
  have h2 : y.num * (z.den : Int) * (x.den : Int) ≤ z.num * (y.den : Int) * (x.den : Int) :=
    int_mul_le_of_nonneg_right hyz (by omega)
  have h3 : y.num * (x.den : Int) * (z.den : Int) = y.num * (z.den : Int) * (x.den : Int) := by
    rw [Int.mul_assoc, Int.mul_comm (x.den : Int) (z.den : Int), ← Int.mul_assoc]
  have h4 : x.num * (z.den : Int) * (y.den : Int) = x.num * (y.den : Int) * (z.den : Int) := by
    rw [Int.mul_assoc, Int.mul_comm (z.den : Int) (y.den : Int), ← Int.mul_assoc]
  have h5 : z.num * (x.den : Int) * (y.den : Int) = z.num * (y.den : Int) * (x.den : Int) := by
    rw [Int.mul_assoc, Int.mul_comm (x.den : Int) (y.den : Int), ← Int.mul_assoc]
  have h6 : x.num * (z.den : Int) * (y.den : Int) < z.num * (x.den : Int) * (y.den : Int) := by
    rw [h4, h5]; omega
  exact int_lt_of_mul_lt_right hy h6

theorem le_trans {x y z : Q} (hxy : le x y) (hyz : le y z) : le x z := by
  unfold le at *
  have hx : 0 < (x.den : Int) := by have := x.den_pos; omega
  have hy : 0 < (y.den : Int) := by have := y.den_pos; omega
  have hz : 0 < (z.den : Int) := by have := z.den_pos; omega
  have h1 : x.num * (y.den : Int) * (z.den : Int) ≤ y.num * (x.den : Int) * (z.den : Int) :=
    int_mul_le_of_nonneg_right hxy (by omega)
  have h2 : y.num * (z.den : Int) * (x.den : Int) ≤ z.num * (y.den : Int) * (x.den : Int) :=
    int_mul_le_of_nonneg_right hyz (by omega)
  have h3 : y.num * (x.den : Int) * (z.den : Int) = y.num * (z.den : Int) * (x.den : Int) := by
    rw [Int.mul_assoc, Int.mul_comm (x.den : Int) (z.den : Int), ← Int.mul_assoc]
  have h4 : x.num * (z.den : Int) * (y.den : Int) = x.num * (y.den : Int) * (z.den : Int) := by
    rw [Int.mul_assoc, Int.mul_comm (z.den : Int) (y.den : Int), ← Int.mul_assoc]
  have h5 : z.num * (x.den : Int) * (y.den : Int) = z.num * (y.den : Int) * (x.den : Int) := by
    rw [Int.mul_assoc, Int.mul_comm (x.den : Int) (y.den : Int), ← Int.mul_assoc]
  have h6 : x.num * (z.den : Int) * (y.den : Int) ≤ z.num * (x.den : Int) * (y.den : Int) := by
    rw [h4, h5]; omega
  have hnot : ¬ (z.num * (x.den : Int) < x.num * (z.den : Int)) := by
    intro hlt
    have := int_mul_lt_of_pos_right hlt hy
    omega
  omega

theorem le_of_eqv {x y : Q} (h : eqv x y) : le x y := by
  unfold eqv le at *; omega

theorem eqv_symm {x y : Q} (h : eqv x y) : eqv y x := by
  unfold eqv at *; omega

theorem eqv_zero_iff (x : Q) : eqv x zero ↔ x.num = 0 := by
  unfold eqv zero ofInt
  change x.num * 1 = 0 * (x.den : Int) ↔ x.num = 0
  simp only [Int.mul_one, Int.zero_mul]

theorem add_nonneg_le_right {x y : Q} (hy : y.isNonneg) : le x (add x y) := by
  unfold le add isNonneg at *
  have hx : 0 < (x.den : Int) := by have := x.den_pos; omega
  change x.num * ((x.den : Int) * (y.den : Int)) ≤
    (x.num * (y.den : Int) + y.num * (x.den : Int)) * (x.den : Int)
  rw [Int.add_mul]
  have h1 : x.num * ((x.den : Int) * (y.den : Int)) = x.num * (y.den : Int) * (x.den : Int) := by
    rw [Int.mul_comm (x.den : Int) (y.den : Int), ← Int.mul_assoc]
  have h2 : 0 ≤ y.num * (x.den : Int) * (x.den : Int) :=
    int_mul_nonneg (int_mul_nonneg hy (by omega)) (by omega)
  omega

theorem add_nonneg_le_left {x y : Q} (hx : x.isNonneg) : le y (add x y) := by
  unfold le add isNonneg at *
  have hyd : 0 < (y.den : Int) := by have := y.den_pos; omega
  change y.num * ((x.den : Int) * (y.den : Int)) ≤
    (x.num * (y.den : Int) + y.num * (x.den : Int)) * (y.den : Int)
  rw [Int.add_mul]
  have h1 : y.num * ((x.den : Int) * (y.den : Int)) = y.num * (x.den : Int) * (y.den : Int) := by
    rw [← Int.mul_assoc]
  have h2 : 0 ≤ x.num * (y.den : Int) * (y.den : Int) :=
    int_mul_nonneg (int_mul_nonneg hx (by omega)) (by omega)
  omega

theorem add_pos_lt_left {x y : Q} (hx : x.isPos) : lt y (add x y) := by
  unfold lt add isPos at *
  have hy : 0 < (y.den : Int) := by have := y.den_pos; omega
  change y.num * ((x.den : Int) * (y.den : Int)) <
    (x.num * (y.den : Int) + y.num * (x.den : Int)) * (y.den : Int)
  rw [Int.add_mul]
  have h1 : y.num * ((x.den : Int) * (y.den : Int)) = y.num * (x.den : Int) * (y.den : Int) := by
    rw [← Int.mul_assoc]
  have h2 : 0 < x.num * (y.den : Int) * (y.den : Int) :=
    int_mul_pos (int_mul_pos hx hy) hy
  omega

theorem mul_nonneg {x y : Q} (hx : x.isNonneg) (hy : y.isNonneg) : (mul x y).isNonneg := by
  unfold isNonneg mul at *
  exact int_mul_nonneg hx hy

theorem mul_pos {x y : Q} (hx : x.isPos) (hy : y.isPos) : (mul x y).isPos := by
  unfold isPos mul at *
  exact int_mul_pos hx hy

theorem half_nonneg {x : Q} (hx : x.isNonneg) : (half x).isNonneg := hx

theorem add_nonneg {x y : Q} (hx : x.isNonneg) (hy : y.isNonneg) : (add x y).isNonneg := by
  unfold isNonneg add at *
  dsimp only
  have hxd : 0 ≤ (x.den : Int) := by have := x.den_pos; omega
  have hyd : 0 ≤ (y.den : Int) := by have := y.den_pos; omega
  have h1 : 0 ≤ x.num * (y.den : Int) := int_mul_nonneg hx hyd
  have h2 : 0 ≤ y.num * (x.den : Int) := int_mul_nonneg hy hxd
  omega

theorem mul_zero_eqv_zero (s : Q) : eqv (mul s zero) zero := by
  unfold eqv mul zero ofInt
  simp only [Int.mul_zero, Int.zero_mul]

theorem add_zero_eqv_zero {x y : Q} (hx : eqv x zero) (hy : eqv y zero) :
    eqv (add x y) zero := by
  have hx0 : x.num = 0 := (eqv_zero_iff x).mp hx
  have hy0 : y.num = 0 := (eqv_zero_iff y).mp hy
  rw [eqv_zero_iff]
  unfold add; dsimp only
  rw [hx0, hy0]
  simp only [Int.zero_mul, Int.add_zero]

theorem lt_of_eqv_zero_pos {x tot : Q} (hx : eqv x zero) (htot : tot.isPos) : lt x tot := by
  have hx0 : x.num = 0 := (eqv_zero_iff x).mp hx
  unfold lt isPos at *
  rw [hx0, Int.zero_mul]
  have hxd : 0 < (x.den : Int) := by have := x.den_pos; omega
  exact int_mul_pos htot hxd

theorem half_add_half_eqv (x : Q) : eqv (add (half x) (half x)) x := by
  unfold eqv add half
  change (x.num * (2 * (x.den : Int)) + x.num * (2 * (x.den : Int))) * (x.den : Int) =
    x.num * ((2 * (x.den : Int)) * (2 * (x.den : Int)))
  have h1 : x.num * (2 * (x.den : Int)) + x.num * (2 * (x.den : Int)) =
      x.num * (4 * (x.den : Int)) := by
    rw [← Int.mul_add]
    have : 2 * (x.den : Int) + 2 * (x.den : Int) = 4 * (x.den : Int) := by omega
    rw [this]
  rw [h1, Int.mul_assoc]
  have h2 : (2 * (x.den : Int)) * (2 * (x.den : Int)) = 4 * (x.den : Int) * (x.den : Int) := by
    rw [Int.mul_assoc 2 (x.den : Int) (2 * (x.den : Int)),
        ← Int.mul_assoc (x.den : Int) 2 (x.den : Int),
        Int.mul_comm (x.den : Int) 2,
        ← Int.mul_assoc 2 (2 * (x.den : Int)) (x.den : Int),
        ← Int.mul_assoc 2 2 (x.den : Int)]
    have hb : (2 : Int) * 2 = 4 := by decide
    rw [hb]
  rw [h2]

theorem mul_eqv_right {s a b : Q} (hab : eqv a b) : eqv (mul s a) (mul s b) := by
  unfold eqv mul at *
  change (s.num * a.num) * ((s.den : Int) * (b.den : Int)) =
    (s.num * b.num) * ((s.den : Int) * (a.den : Int))
  have h1 : (s.num * a.num) * ((s.den : Int) * (b.den : Int)) =
      (s.num * (s.den : Int)) * (a.num * (b.den : Int)) := by
    rw [Int.mul_assoc s.num a.num ((s.den : Int) * (b.den : Int)),
        ← Int.mul_assoc a.num (s.den : Int) (b.den : Int),
        Int.mul_comm a.num (s.den : Int),
        Int.mul_assoc (s.den : Int) a.num (b.den : Int),
        ← Int.mul_assoc s.num (s.den : Int) (a.num * (b.den : Int))]
  have h2 : (s.num * b.num) * ((s.den : Int) * (a.den : Int)) =
      (s.num * (s.den : Int)) * (b.num * (a.den : Int)) := by
    rw [Int.mul_assoc s.num b.num ((s.den : Int) * (a.den : Int)),
        ← Int.mul_assoc b.num (s.den : Int) (a.den : Int),
        Int.mul_comm b.num (s.den : Int),
        Int.mul_assoc (s.den : Int) b.num (a.den : Int),
        ← Int.mul_assoc s.num (s.den : Int) (b.num * (a.den : Int))]
  rw [h1, h2, hab]

end Q

/-! ## 3. General `n`-Way Arbitrage & Portfolio Partition Framework -/

/-- Exact 2-way arbitrage inequality: `1/o₁ + 1/o₂ < 1`. -/
def arbCond2 (o₁ o₂ : Q) : Prop :=
  (o₁.den : Int) * o₂.num + (o₂.den : Int) * o₁.num < o₁.num * o₂.num

/-- Exact 3-way arbitrage inequality: `1/o₁ + 1/o₂ + 1/o₃ < 1`. -/
def arbCond3 (o₁ o₂ o₃ : Q) : Prop :=
  (o₁.den : Int) * o₂.num * o₃.num +
  (o₂.den : Int) * o₁.num * o₃.num +
  (o₃.den : Int) * o₁.num * o₂.num < o₁.num * o₂.num * o₃.num

instance (o₁ o₂ : Q) : Decidable (arbCond2 o₁ o₂) :=
  inferInstanceAs (Decidable ((o₁.den : Int) * o₂.num + (o₂.den : Int) * o₁.num < o₁.num * o₂.num))

instance (o₁ o₂ o₃ : Q) : Decidable (arbCond3 o₁ o₂ o₃) :=
  inferInstanceAs (Decidable (
    (o₁.den : Int) * o₂.num * o₃.num +
    (o₂.den : Int) * o₁.num * o₃.num +
    (o₃.den : Int) * o₁.num * o₂.num < o₁.num * o₂.num * o₃.num))

/-- Exact rational sum of a list of rationals. -/
def sumQ : List Q → Q
  | []      => Q.zero
  | x :: xs => Q.add x (sumQ xs)

/-- Exact rational reciprocal sum `∑ 1/oᵢ` for any `n`-way market (`n = 2, 3, 4, 6, 9, ...`). -/
def invSum (os : List Q) : Q :=
  sumQ (os.map Q.invPos)

/-- General `n`-way arbitrage condition: `∑ 1/oᵢ < 1`. -/
def arbCondN (os : List Q) : Prop :=
  Q.lt (invSum os) Q.one

instance (os : List Q) : Decidable (arbCondN os) :=
  inferInstanceAs (Decidable (Q.lt (invSum os) Q.one))

/-- A single betting leg over arbitrary outcome space `α`, with exact rational
    stake, odds, and state-dependent payout multiplier `mult : α → Q`. -/
structure OutcomeLeg (α : Type) where
  stake : Q
  odds  : Q
  mult  : α → Q

/-- Total portfolio payout across all legs in state `s : α`. -/
def portfolioPayout {α : Type} : List (OutcomeLeg α) → α → Q
  | [], _      => Q.zero
  | l :: ls, s => Q.add (Q.mul l.stake (l.mult s)) (portfolioPayout ls s)

/-- Total portfolio stake across all legs. -/
def portfolioStake {α : Type} (legs : List (OutcomeLeg α)) : Q :=
  sumQ (legs.map (fun l => l.stake))

/-- Canonical equal-payout (`1.0`) leg constructor from odds & state-predicate (`1 / o` stake). -/
def mkUnitLeg {α : Type} (o : Q) (wins : α → Bool) : OutcomeLeg α :=
  ⟨Q.invPos o, o, fun s => if wins s = true then o else Q.zero⟩

/-- Canonical equal-payout (`1.0`) leg constructor from odds & arbitrary exact multiplier. -/
def mkMultLeg {α : Type} (o : Q) (m : α → Q) : OutcomeLeg α :=
  ⟨Q.invPos o, o, m⟩

private theorem sumQ_nonneg (xs : List Q) (h : ∀ x ∈ xs, x.isNonneg) : (sumQ xs).isNonneg := by
  induction xs with
  | nil => unfold sumQ; exact Q.zero_isNonneg
  | cons hd tl ih =>
    unfold sumQ
    exact Q.add_nonneg (h hd (List.Mem.head _)) (ih (fun y hy => h y (List.Mem.tail _ hy)))

private theorem portfolioPayout_nonneg {α : Type} (legs : List (OutcomeLeg α)) (s : α)
    (hnn : ∀ l ∈ legs, l.stake.isNonneg ∧ (l.mult s).isNonneg) :
    (portfolioPayout legs s).isNonneg := by
  induction legs with
  | nil => unfold portfolioPayout; exact Q.zero_isNonneg
  | cons hd tl ih =>
    unfold portfolioPayout
    have ⟨hs, hm⟩ := hnn hd (List.Mem.head _)
    exact Q.add_nonneg (Q.mul_nonneg hs hm) (ih (fun l hl => hnn l (List.Mem.tail _ hl)))

private theorem map_stake_mkUnitLeg {α : Type} (specs : List (Q × (α → Bool))) :
    (specs.map (fun sp => mkUnitLeg sp.1 sp.2)).map (fun l => l.stake) =
      (specs.map Prod.fst).map Q.invPos := by
  induction specs with
  | nil => rfl
  | cons hd tl ih =>
    simp only [List.map]
    exact congrArg (List.cons hd.1.invPos) ih

private theorem mem_map_general {α β : Type} (f : α → β) (xs : List α) {a : α} (ha : a ∈ xs) :
    f a ∈ xs.map f := by
  induction xs with
  | nil => cases ha
  | cons hd tl ih =>
    cases ha with
    | head => exact List.Mem.head _
    | tail _ htl => exact List.Mem.tail _ (ih htl)

private theorem forall_mem_map {α β : Type} (f : α → β) (P : β → Prop) (xs : List α)
    (h : ∀ x ∈ xs, P (f x)) : ∀ y ∈ xs.map f, P y := by
  induction xs with
  | nil => intro y hy; cases hy
  | cons hd tl ih =>
    intro y hy
    cases hy with
    | head => exact h hd (List.Mem.head _)
    | tail _ htl => exact ih (fun x hx => h x (List.Mem.tail _ hx)) y htl

/-- Theorem 1: General `n`-way Portfolio Partition Soundness.
    If every valid state `s` (`dom s`) has at least one leg `l ∈ legs` whose payout
    `l.stake * l.mult s` strictly exceeds total stake `tot`, and all legs have
    non-negative stakes & multipliers, then total portfolio payout strictly exceeds
    `tot` in EVERY valid state. -/
theorem portfolio_partition_sound {α : Type} (legs : List (OutcomeLeg α)) (tot : Q)
    (dom : α → Prop)
    (hnn : ∀ s : α, dom s → ∀ l ∈ legs, l.stake.isNonneg ∧ (l.mult s).isNonneg)
    (hcov : ∀ s : α, dom s → ∃ l ∈ legs, Q.lt tot (Q.mul l.stake (l.mult s))) :
    ∀ s : α, dom s → Q.lt tot (portfolioPayout legs s) := by
  intro s hdom
  have hmem := hcov s hdom
  have hnn_s := hnn s hdom
  clear dom hdom hnn hcov
  induction legs with
  | nil =>
    match hmem with
    | ⟨_, hl, _⟩ => cases hl
  | cons hd tl ih =>
    unfold portfolioPayout
    have ⟨hs, hm⟩ := hnn_s hd (List.Mem.head _)
    have hhd_nn : (Q.mul hd.stake (hd.mult s)).isNonneg := Q.mul_nonneg hs hm
    have htl_nn : (portfolioPayout tl s).isNonneg :=
      portfolioPayout_nonneg tl s (fun l hl => hnn_s l (List.Mem.tail _ hl))
    match hmem with
    | ⟨l, hl, hlt⟩ =>
      cases hl with
      | head => exact Q.lt_of_lt_of_le hlt (Q.add_nonneg_le_right htl_nn)
      | tail _ htl =>
        have hrec := ih ⟨l, htl, hlt⟩ (fun x hx => hnn_s x (List.Mem.tail _ hx))
        exact Q.lt_of_lt_of_le hrec (Q.add_nonneg_le_left hhd_nn)

/-- Theorem 2: General `n`-way Canonical Reciprocal-Stake Arbitrage Soundness.
    For ANY finite list of `(odds, winPred)` pairs with valid odds (`o > 1`) and
    `invSum os < 1`, if every valid state `s` (`dom s`) satisfies at least one
    leg's `winPred`, then canonical reciprocal stakes `sᵢ = 1 / oᵢ` guarantee
    strictly positive net profit (`portfolioStake < portfolioPayout`) in EVERY
    valid state. Works uniformly for 2-, 3-, 4-, 6-, 9-, 12-, and `n`-way markets! -/
theorem arb_nway_partition_sound {α : Type} (specs : List (Q × (α → Bool)))
    (dom : α → Prop)
    (hvalid : ∀ sp ∈ specs, sp.1.isValidOdds)
    (harb : arbCondN (specs.map Prod.fst))
    (hcov : ∀ s : α, dom s → ∃ sp ∈ specs, sp.2 s = true) :
    let legs := specs.map (fun sp => mkUnitLeg sp.1 sp.2)
    (∀ l ∈ legs, l.stake.isPos) ∧
    (∀ s : α, dom s → Q.lt (portfolioStake legs) (portfolioPayout legs s)) := by
  intro legs
  have hstake_eq : portfolioStake legs = invSum (specs.map Prod.fst) := by
    unfold portfolioStake invSum
    dsimp only [legs]
    rw [map_stake_mkUnitLeg]
  constructor
  · exact forall_mem_map (fun sp => mkUnitLeg sp.1 sp.2) (fun l => l.stake.isPos) specs
      (fun sp hsp => Q.invPos_isPos (hvalid sp hsp))
  · apply portfolio_partition_sound legs (portfolioStake legs) dom
    · intro s _
      exact forall_mem_map (fun sp => mkUnitLeg sp.1 sp.2)
        (fun l => l.stake.isNonneg ∧ (l.mult s).isNonneg) specs (fun sp hsp => by
          have hv := hvalid sp hsp
          constructor
          · exact Q.isNonneg_of_isPos (Q.invPos_isPos hv)
          · unfold mkUnitLeg; dsimp only
            split
            · exact Q.isNonneg_of_isPos (Q.validOdds_pos hv)
            · exact Q.zero_isNonneg)
    · intro s hdom
      match hcov s hdom with
      | ⟨sp, hsp, hwin⟩ =>
        have hmem_leg : mkUnitLeg sp.1 sp.2 ∈ legs :=
          mem_map_general (fun p => mkUnitLeg p.1 p.2) specs hsp
        refine ⟨mkUnitLeg sp.1 sp.2, hmem_leg, ?_⟩
        rw [hstake_eq]
        have hv := hvalid sp hsp
        unfold mkUnitLeg; dsimp only
        rw [if_pos hwin]
        exact Q.lt_of_lt_of_le harb (Q.le_of_eqv (Q.eqv_symm (Q.invPos_mul_eqv_one hv)))

/-- Theorem 3: Missing Reachable State Total-Loss Theorem.
    If a portfolio of legs leaves ANY reachable state `s*` uncovered (every leg
    has `l.mult s* = 0`), then total payout at `s*` is identically `0` — yielding
    `-100%` total stake loss (`payout < tot`) for ANY positive total stake `tot`,
    regardless of how large the nominal arbitrage ROI appears. -/
theorem missing_state_total_loss {α : Type} (legs : List (OutcomeLeg α)) (tot : Q)
    (s : α) (htot : tot.isPos)
    (hmiss : ∀ l ∈ legs, l.mult s = Q.zero) :
    Q.eqv (portfolioPayout legs s) Q.zero ∧ Q.lt (portfolioPayout legs s) tot := by
  have hzero : Q.eqv (portfolioPayout legs s) Q.zero := by
    induction legs with
    | nil => unfold portfolioPayout Q.eqv Q.zero Q.ofInt; rfl
    | cons hd tl ih =>
      unfold portfolioPayout
      have hhd : hd.mult s = Q.zero := hmiss hd (List.Mem.head _)
      rw [hhd]
      exact Q.add_zero_eqv_zero (Q.mul_zero_eqv_zero hd.stake)
        (ih (fun l hl => hmiss l (List.Mem.tail _ hl)))
  exact ⟨hzero, Q.lt_of_eqv_zero_pos hzero htot⟩

/-- Theorem 4: Equivalence of 2-way `arbCond2` and `arbCondN [o₁, o₂]`. -/
theorem arbCond2_iff_arbCondN (o₁ o₂ : Q) (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) :
    arbCond2 o₁ o₂ ↔ arbCondN [o₁, o₂] := by
  have hp₁ : 0 < o₁.num := Q.validOdds_pos h₁
  have hp₂ : 0 < o₂.num := Q.validOdds_pos h₂
  have htn₁ : (o₁.num.toNat : Int) = o₁.num := by omega
  have htn₂ : (o₂.num.toNat : Int) = o₂.num := by omega
  unfold arbCond2 arbCondN invSum
  simp only [List.map, sumQ]
  unfold Q.invPos
  rw [dif_pos hp₁, dif_pos hp₂]
  unfold Q.lt Q.add Q.one Q.zero Q.ofInt
  dsimp only
  change (o₁.den : Int) * o₂.num + (o₂.den : Int) * o₁.num < o₁.num * o₂.num ↔
    ((o₁.den : Int) * ((o₂.num.toNat : Int) * 1) +
      ((o₂.den : Int) * 1 + 0 * (o₂.num.toNat : Int)) * (o₁.num.toNat : Int)) * 1 <
    1 * ((o₁.num.toNat : Int) * ((o₂.num.toNat : Int) * 1))
  rw [htn₁, htn₂]
  simp only [Int.mul_one, Int.one_mul, Int.zero_mul, Int.add_zero]

/-! ## 4. Half-by-Half + Overtime Match Score Model (`MatchScore`) -/

/-- Extended match scoreline separating 1st half, 2nd half, and overtime/shootout:
    - `h1, a1`: 1st-half (or regulation segment 1) goals/points
    - `h2, a2`: 2nd-half (or regulation segment 2) goals/points
    - `otHome, otAway`: overtime / shootout goals/points
    - `overtime`: whether overtime/shootout occurred -/
structure MatchScore where
  h1       : Nat
  a1       : Nat
  h2       : Nat
  a2       : Nat
  otHome   : Nat
  otAway   : Nat
  overtime : Bool
deriving DecidableEq, Repr

namespace MatchScore

def regHome (s : MatchScore) : Nat := s.h1 + s.h2
def regAway (s : MatchScore) : Nat := s.a1 + s.a2
def regTotal (s : MatchScore) : Nat := s.regHome + s.regAway
def regDiff (s : MatchScore) : Int := (s.regHome : Int) - (s.regAway : Int)

def h1Total (s : MatchScore) : Nat := s.h1 + s.a1
def h1Diff (s : MatchScore) : Int := (s.h1 : Int) - (s.a1 : Int)
def h2Total (s : MatchScore) : Nat := s.h2 + s.a2
def h2Diff (s : MatchScore) : Int := (s.h2 : Int) - (s.a2 : Int)

def finalHome (s : MatchScore) : Nat := s.regHome + s.otHome
def finalAway (s : MatchScore) : Nat := s.regAway + s.otAway
def finalTotal (s : MatchScore) : Nat := s.finalHome + s.finalAway
def finalDiff (s : MatchScore) : Int := (s.finalHome : Int) - (s.finalAway : Int)

def homeWinsOT (s : MatchScore) : Bool :=
  if s.regAway < s.regHome then true
  else if s.regHome = s.regAway then s.overtime && (s.otAway < s.otHome)
  else false

def awayWinsOT (s : MatchScore) : Bool :=
  if s.regHome < s.regAway then true
  else if s.regHome = s.regAway then s.overtime && (s.otHome < s.otAway)
  else false

end MatchScore

/-! ### 4.1 Core Outcome Tokens & Exact Quarter-Unit Line Settlement -/

inductive Out1X2 | home | draw | away deriving DecidableEq, Repr
inductive OutOU  | over | under deriving DecidableEq, Repr
inductive OutYN  | yes  | no deriving DecidableEq, Repr
inductive OutDC  | oneX | xTwo | oneTwo deriving DecidableEq, Repr
inductive OutParity | even | odd deriving DecidableEq, Repr
inductive Side   | home | away deriving DecidableEq, Repr

def token1X2 (h a : Nat) : Out1X2 :=
  if h > a then .home else if h < a then .away else .draw

/-- Half-line totals (`k + 0.5`): `over` iff `total > k`, `under` iff `total ≤ k`. -/
def tokenOUHalf (k : Nat) (total : Nat) : OutOU :=
  if total > k then .over else .under

def tokenBTTS (h a : Nat) : OutYN :=
  if h > 0 ∧ a > 0 then .yes else .no

def tokenParity (n : Nat) : OutParity :=
  if n % 2 = 0 then .even else .odd

/-- Exact Asian & Strict single-part multipliers in quarter-units `q : Int` (line = `q / 4`). -/
def partMultAsian (m : Int) (o : Q) : Q :=
  if m > 0 then o else if m = 0 then Q.one else Q.zero

def partMultStrict (m : Int) (o : Q) : Q :=
  if m > 0 then o else Q.zero

def totalsSign (isOver : Bool) (val c : Int) : Int :=
  match isOver with
  | true  => 4 * val - c
  | false => c - 4 * val

def totalsMultAsian (q : Int) (isOver : Bool) (val : Int) (o : Q) : Q :=
  if q % 2 = 0 then
    partMultAsian (totalsSign isOver val q) o
  else
    Q.add (Q.half (partMultAsian (totalsSign isOver val (q - 1)) o))
          (Q.half (partMultAsian (totalsSign isOver val (q + 1)) o))

def totalsMultStrict (q : Int) (isOver : Bool) (val : Int) (o : Q) : Q :=
  if q % 2 = 0 then
    partMultStrict (totalsSign isOver val q) o
  else
    if totalsSign isOver val (q - 1) > 0 ∧ totalsSign isOver val (q + 1) > 0 then o else Q.zero

def ahSign (side : Side) (diff c : Int) : Int :=
  match side with
  | .home => 4 * diff + c
  | .away => -(4 * diff + c)

def ahMultAsian (q : Int) (side : Side) (diff : Int) (o : Q) : Q :=
  if q % 2 = 0 then
    partMultAsian (ahSign side diff q) o
  else
    Q.add (Q.half (partMultAsian (ahSign side diff (q - 1)) o))
          (Q.half (partMultAsian (ahSign side diff (q + 1)) o))

def ahMultStrict (q : Int) (side : Side) (diff : Int) (o : Q) : Q :=
  if q % 2 = 0 then
    partMultStrict (ahSign side diff q) o
  else
    if ahSign side diff (q - 1) > 0 ∧ ahSign side diff (q + 1) > 0 then o else Q.zero

def maxPartQ (q : Int) : Int := if q % 2 = 0 then q else q + 1
def minPartQ (q : Int) : Int := if q % 2 = 0 then q else q - 1

def totalsOverFullWinLo (q : Int) : Int := maxPartQ q / 4 + 1
def totalsUnderFullWinHi (q : Int) : Int := (minPartQ q - 1) / 4
def ahHomeFullWinLo (q : Int) : Int := (-minPartQ q) / 4 + 1
def ahAwayFullWinHi (q : Int) : Int := (-maxPartQ q - 1) / 4

private theorem partMultAsian_nonneg (m : Int) {o : Q} (ho : o.isNonneg) :
    (partMultAsian m o).isNonneg := by
  unfold partMultAsian; split
  · exact ho
  · split
    · exact Q.one_isNonneg
    · exact Q.zero_isNonneg

private theorem totalsMultAsian_nonneg (q : Int) (isOver : Bool) (v : Int) {o : Q}
    (ho : o.isNonneg) : (totalsMultAsian q isOver v o).isNonneg := by
  unfold totalsMultAsian; split
  · exact partMultAsian_nonneg _ ho
  · exact Q.add_nonneg (Q.half_nonneg (partMultAsian_nonneg _ ho))
                       (Q.half_nonneg (partMultAsian_nonneg _ ho))

private theorem totalsMultStrict_nonneg (q : Int) (isOver : Bool) (v : Int) {o : Q}
    (ho : o.isNonneg) : (totalsMultStrict q isOver v o).isNonneg := by
  unfold totalsMultStrict partMultStrict; split
  · split
    · exact ho
    · exact Q.zero_isNonneg
  · split
    · exact ho
    · exact Q.zero_isNonneg

private theorem ahMultAsian_nonneg (q : Int) (side : Side) (d : Int) {o : Q}
    (ho : o.isNonneg) : (ahMultAsian q side d o).isNonneg := by
  unfold ahMultAsian; split
  · exact partMultAsian_nonneg _ ho
  · exact Q.add_nonneg (Q.half_nonneg (partMultAsian_nonneg _ ho))
                       (Q.half_nonneg (partMultAsian_nonneg _ ho))

private theorem ahMultStrict_nonneg (q : Int) (side : Side) (d : Int) {o : Q}
    (ho : o.isNonneg) : (ahMultStrict q side d o).isNonneg := by
  unfold ahMultStrict partMultStrict; split
  · split
    · exact ho
    · exact Q.zero_isNonneg
  · split
    · exact ho
    · exact Q.zero_isNonneg

private theorem totals_over_full_win (q v : Int) (o : Q) (hv : totalsOverFullWinLo q ≤ v) :
    totalsMultStrict q true v o = o ∧ Q.eqv (totalsMultAsian q true v o) o := by
  unfold totalsOverFullWinLo maxPartQ at hv
  unfold totalsMultStrict totalsMultAsian partMultStrict partMultAsian totalsSign
  dsimp only
  by_cases heven : q % 2 = 0
  · rw [if_pos heven] at hv
    rw [if_pos heven, if_pos heven]
    have hgt : 4 * v - q > 0 := by omega
    rw [if_pos hgt, if_pos hgt]
    exact ⟨rfl, rfl⟩
  · rw [if_neg heven] at hv
    rw [if_neg heven, if_neg heven]
    have h1 : 4 * v - (q - 1) > 0 := by omega
    have h2 : 4 * v - (q + 1) > 0 := by omega
    rw [if_pos ⟨h1, h2⟩, if_pos h1, if_pos h2]
    exact ⟨rfl, Q.half_add_half_eqv o⟩

private theorem totals_under_full_win (q v : Int) (o : Q) (hv : v ≤ totalsUnderFullWinHi q) :
    totalsMultStrict q false v o = o ∧ Q.eqv (totalsMultAsian q false v o) o := by
  unfold totalsUnderFullWinHi minPartQ at hv
  unfold totalsMultStrict totalsMultAsian partMultStrict partMultAsian totalsSign
  dsimp only
  by_cases heven : q % 2 = 0
  · rw [if_pos heven] at hv
    rw [if_pos heven, if_pos heven]
    have hgt : q - 4 * v > 0 := by omega
    rw [if_pos hgt, if_pos hgt]
    exact ⟨rfl, rfl⟩
  · rw [if_neg heven] at hv
    rw [if_neg heven, if_neg heven]
    have h1 : (q - 1) - 4 * v > 0 := by omega
    have h2 : (q + 1) - 4 * v > 0 := by omega
    rw [if_pos ⟨h1, h2⟩, if_pos h1, if_pos h2]
    exact ⟨rfl, Q.half_add_half_eqv o⟩

private theorem ah_home_full_win (q d : Int) (o : Q) (hd : ahHomeFullWinLo q ≤ d) :
    ahMultStrict q .home d o = o ∧ Q.eqv (ahMultAsian q .home d o) o := by
  unfold ahHomeFullWinLo minPartQ at hd
  unfold ahMultStrict ahMultAsian partMultStrict partMultAsian ahSign
  dsimp only
  by_cases heven : q % 2 = 0
  · rw [if_pos heven] at hd
    rw [if_pos heven, if_pos heven]
    have hgt : 4 * d + q > 0 := by omega
    rw [if_pos hgt, if_pos hgt]
    exact ⟨rfl, rfl⟩
  · rw [if_neg heven] at hd
    rw [if_neg heven, if_neg heven]
    have h1 : 4 * d + (q - 1) > 0 := by omega
    have h2 : 4 * d + (q + 1) > 0 := by omega
    rw [if_pos ⟨h1, h2⟩, if_pos h1, if_pos h2]
    exact ⟨rfl, Q.half_add_half_eqv o⟩

private theorem ah_away_full_win (q d : Int) (o : Q) (hd : d ≤ ahAwayFullWinHi q) :
    ahMultStrict q .away d o = o ∧ Q.eqv (ahMultAsian q .away d o) o := by
  unfold ahAwayFullWinHi maxPartQ at hd
  unfold ahMultStrict ahMultAsian partMultStrict partMultAsian ahSign
  dsimp only
  by_cases heven : q % 2 = 0
  · rw [if_pos heven] at hd
    rw [if_pos heven, if_pos heven]
    have hgt : -(4 * d + q) > 0 := by omega
    rw [if_pos hgt, if_pos hgt]
    exact ⟨rfl, rfl⟩
  · rw [if_neg heven] at hd
    rw [if_neg heven, if_neg heven]
    have h1 : -(4 * d + (q - 1)) > 0 := by omega
    have h2 : -(4 * d + (q + 1)) > 0 := by omega
    rw [if_pos ⟨h1, h2⟩, if_pos h1, if_pos h2]
    exact ⟨rfl, Q.half_add_half_eqv o⟩

private theorem two_way_canonical_stakes {o₁ o₂ : Q} (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds)
    (harb : arbCond2 o₁ o₂) :
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    s₁.isPos ∧ s₂.isPos ∧ Q.lt tot (Q.mul s₁ o₁) ∧ Q.lt tot (Q.mul s₂ o₂) := by
  have hp₁ : 0 < o₁.num := Q.validOdds_pos h₁
  have hp₂ : 0 < o₂.num := Q.validOdds_pos h₂
  have htn₁ : (o₁.num.toNat : Int) = o₁.num := by omega
  have htn₂ : (o₂.num.toNat : Int) = o₂.num := by omega
  have hlt_one : Q.lt (Q.add (Q.invPos o₁) (Q.invPos o₂)) Q.one := by
    unfold Q.invPos
    rw [dif_pos hp₁, dif_pos hp₂]
    unfold Q.lt Q.add Q.one Q.ofInt
    dsimp only
    change ((o₁.den : Int) * (o₂.num.toNat : Int) + (o₂.den : Int) * (o₁.num.toNat : Int)) * 1 <
      1 * ((o₁.num.toNat : Int) * (o₂.num.toNat : Int))
    rw [htn₁, htn₂]
    simp only [Int.mul_one, Int.one_mul]
    exact harb
  exact ⟨Q.invPos_isPos h₁, Q.invPos_isPos h₂,
         Q.lt_of_lt_of_le hlt_one (Q.le_of_eqv (Q.eqv_symm (Q.invPos_mul_eqv_one h₁))),
         Q.lt_of_lt_of_le hlt_one (Q.le_of_eqv (Q.eqv_symm (Q.invPos_mul_eqv_one h₂)))⟩

private theorem map_combo_fst {τ : Type} [DecidableEq τ] (tok : MatchScore → τ) (outs : List (τ × Q)) :
    (outs.map (fun p => (p.2, fun s => decide (tok s = p.1)))).map Prod.fst = outs.map Prod.snd := by
  induction outs with
  | nil => rfl
  | cons hd tl ih => simp only [List.map]; exact congrArg (List.cons hd.2) ih

private theorem map_combo_legs {τ : Type} [DecidableEq τ] (tok : MatchScore → τ) (outs : List (τ × Q)) :
    (outs.map (fun p => (p.2, fun s => decide (tok s = p.1)))).map (fun sp => mkUnitLeg sp.1 sp.2) =
      outs.map (fun p => mkUnitLeg p.2 (fun s => decide (tok s = p.1))) := by
  induction outs with
  | nil => rfl
  | cons hd tl ih =>
    simp only [List.map]
    exact congrArg (List.cons (mkUnitLeg hd.2 (fun s => decide (tok s = hd.1)))) ih

/-! ## 5. Positive Partition Completeness Theorems (R19 Market Families) -/

/-! ### 5.1 Sound Same-Scope Combo Partitions (`surebet/markets.py:155-169`) -/

/-- Theorem 5: General Same-Scope Combo Pruning Soundness.
    If every valid scoreline `s` (`dom s`) maps under `tok : MatchScore → τ` into the
    pruned outcome list `outs`, and each outcome `t ∈ outs` has valid odds `oddsOf t`
    with `invSum < 1`, then betting reciprocal stakes `1 / oddsOf t` on the pruned
    outcome list guarantees strictly positive net profit on EVERY scoreline in `dom`. -/
theorem partition_combo_pruned_sound {τ : Type} [DecidableEq τ]
    (tok : MatchScore → τ) (outs : List (τ × Q)) (dom : MatchScore → Prop)
    (hvalid : ∀ p ∈ outs, p.2.isValidOdds)
    (harb : arbCondN (outs.map Prod.snd))
    (hreach : ∀ s : MatchScore, dom s → ∃ p ∈ outs, p.1 = tok s) :
    let legs := outs.map (fun p => mkUnitLeg p.2 (fun s => decide (tok s = p.1)))
    (∀ l ∈ legs, l.stake.isPos) ∧
    (∀ s : MatchScore, dom s → Q.lt (portfolioStake legs) (portfolioPayout legs s)) := by
  let specs : List (Q × (MatchScore → Bool)) :=
    outs.map (fun p => (p.2, fun s => decide (tok s = p.1)))
  have hmap_fst : specs.map Prod.fst = outs.map Prod.snd := map_combo_fst tok outs
  have hmap_legs : specs.map (fun sp => mkUnitLeg sp.1 sp.2) =
      outs.map (fun p => mkUnitLeg p.2 (fun s => decide (tok s = p.1))) := map_combo_legs tok outs
  have hval_s : ∀ sp ∈ specs, sp.1.isValidOdds :=
    forall_mem_map (fun p => (p.2, fun s => decide (tok s = p.1))) (fun sp => sp.1.isValidOdds) outs hvalid
  have hcov_s : ∀ s : MatchScore, dom s → ∃ sp ∈ specs, sp.2 s = true := by
    intro s hdom
    match hreach s hdom with
    | ⟨p, hp, heq⟩ =>
      refine ⟨(p.2, fun sc => decide (tok sc = p.1)),
              mem_map_general (fun q => (q.2, fun sc => decide (tok sc = q.1))) outs hp, ?_⟩
      dsimp only
      rw [← heq]
      exact decide_eq_true rfl
  have hres := arb_nway_partition_sound specs dom hval_s (by rw [hmap_fst]; exact harb) hcov_s
  rw [hmap_legs] at hres
  exact hres

/-- Theorem 6: Pruned 4-outcome `x:h2h&totals_0.5` (regulation) is 100% partition-complete.
    When `regTotal = 0`, `regHome = regAway = 0`, so `home+under` and `away+under` are
    impossible; the 4 reachable outcomes (`home+over`, `draw+over`, `draw+under`, `away+over`)
    guarantee strictly positive net profit on EVERY regulation scoreline. -/
theorem partition_combo_h2h_totals05_pruned_complete (oHO oDO oDU oAO : Q)
    (h1 : oHO.isValidOdds) (h2 : oDO.isValidOdds) (h3 : oDU.isValidOdds) (h4 : oAO.isValidOdds)
    (harb : arbCondN [oHO, oDO, oDU, oAO]) :
    let tok := fun s : MatchScore => (token1X2 s.regHome s.regAway, tokenOUHalf 0 s.regTotal)
    let outs : List ((Out1X2 × OutOU) × Q) :=
      [((.home, .over), oHO), ((.draw, .over), oDO), ((.draw, .under), oDU), ((.away, .over), oAO)]
    let legs := outs.map (fun p => mkUnitLeg p.2 (fun s => decide (tok s = p.1)))
    ∀ s : MatchScore, Q.lt (portfolioStake legs) (portfolioPayout legs s) := by
  intro tok outs legs s
  have hmain := partition_combo_pruned_sound tok outs (fun _ => True)
    (by intro p hp; simp only [outs, List.mem_cons, List.not_mem_nil, or_false] at hp
        cases hp with
        | inl h => rw [h]; exact h1
        | inr hp => cases hp with
          | inl h => rw [h]; exact h2
          | inr hp => cases hp with
            | inl h => rw [h]; exact h3
            | inr h => rw [h]; exact h4)
    harb
    (by intro sc _
        unfold tok token1X2 tokenOUHalf MatchScore.regTotal
        by_cases hgt : sc.regHome > sc.regAway
        · refine ⟨((.home, .over), oHO), by simp [outs], ?_⟩
          have htot : sc.regHome + sc.regAway > 0 := by omega
          rw [if_pos hgt, if_pos htot]
        · by_cases hlt : sc.regHome < sc.regAway
          · refine ⟨((.away, .over), oAO), by simp [outs], ?_⟩
            have htot : sc.regHome + sc.regAway > 0 := by omega
            rw [if_neg hgt, if_pos hlt, if_pos htot]
          · by_cases htot : sc.regHome + sc.regAway > 0
            · refine ⟨((.draw, .over), oDO), by simp [outs], ?_⟩
              rw [if_neg hgt, if_neg hlt, if_pos htot]
            · refine ⟨((.draw, .under), oDU), by simp [outs], ?_⟩
              rw [if_neg hgt, if_neg hlt, if_neg htot])
  exact hmain.2 s trivial

/-- Theorem 7: Pruned 3-outcome `x:totals_1.5&btts` (regulation) is 100% partition-complete.
    Since `regHome > 0 ∧ regAway > 0 → regTotal ≥ 2 > 1.5`, `under+yes` is mathematically
    impossible; the 3 outcomes (`over+yes`, `over+no`, `under+no`) cover 100% of scorelines. -/
theorem partition_combo_totals15_btts_pruned_complete (oOY oON oUN : Q)
    (h1 : oOY.isValidOdds) (h2 : oON.isValidOdds) (h3 : oUN.isValidOdds)
    (harb : arbCondN [oOY, oON, oUN]) :
    let tok := fun s : MatchScore => (tokenOUHalf 1 s.regTotal, tokenBTTS s.regHome s.regAway)
    let outs : List ((OutOU × OutYN) × Q) :=
      [((.over, .yes), oOY), ((.over, .no), oON), ((.under, .no), oUN)]
    let legs := outs.map (fun p => mkUnitLeg p.2 (fun s => decide (tok s = p.1)))
    ∀ s : MatchScore, Q.lt (portfolioStake legs) (portfolioPayout legs s) := by
  intro tok outs legs s
  have hmain := partition_combo_pruned_sound tok outs (fun _ => True)
    (by intro p hp; simp only [outs, List.mem_cons, List.not_mem_nil, or_false] at hp
        cases hp with
        | inl h => rw [h]; exact h1
        | inr hp => cases hp with
          | inl h => rw [h]; exact h2
          | inr h => rw [h]; exact h3)
    harb
    (by intro sc _
        unfold tok tokenOUHalf tokenBTTS MatchScore.regTotal
        by_cases hb : sc.regHome > 0 ∧ sc.regAway > 0
        · refine ⟨((.over, .yes), oOY), by simp [outs], ?_⟩
          have htot : sc.regHome + sc.regAway > 1 := by omega
          rw [if_pos htot, if_pos hb]
        · by_cases htot : sc.regHome + sc.regAway > 1
          · refine ⟨((.over, .no), oON), by simp [outs], ?_⟩
            rw [if_pos htot, if_neg hb]
          · refine ⟨((.under, .no), oUN), by simp [outs], ?_⟩
            rw [if_neg htot, if_neg hb])
  exact hmain.2 s trivial

/-- Theorem 8: Full 6-outcome `x:h2h&totals_(k+0.5)` (regulation) for ANY `k : Nat`
    covers 100% of regulation scorelines with strictly positive net profit. -/
theorem partition_combo_h2h_totals_complete (k : Nat) (oHO oHU oDO oDU oAO oAU : Q)
    (h1 : oHO.isValidOdds) (h2 : oHU.isValidOdds) (h3 : oDO.isValidOdds)
    (h4 : oDU.isValidOdds) (h5 : oAO.isValidOdds) (h6 : oAU.isValidOdds)
    (harb : arbCondN [oHO, oHU, oDO, oDU, oAO, oAU]) :
    let tok := fun s : MatchScore => (token1X2 s.regHome s.regAway, tokenOUHalf k s.regTotal)
    let outs : List ((Out1X2 × OutOU) × Q) :=
      [((.home, .over), oHO), ((.home, .under), oHU),
       ((.draw, .over), oDO), ((.draw, .under), oDU),
       ((.away, .over), oAO), ((.away, .under), oAU)]
    let legs := outs.map (fun p => mkUnitLeg p.2 (fun s => decide (tok s = p.1)))
    ∀ s : MatchScore, Q.lt (portfolioStake legs) (portfolioPayout legs s) := by
  intro tok outs legs s
  have hmain := partition_combo_pruned_sound tok outs (fun _ => True)
    (by intro p hp; simp only [outs, List.mem_cons, List.not_mem_nil, or_false] at hp
        cases hp with
        | inl h => rw [h]; exact h1
        | inr hp => cases hp with
          | inl h => rw [h]; exact h2
          | inr hp => cases hp with
            | inl h => rw [h]; exact h3
            | inr hp => cases hp with
              | inl h => rw [h]; exact h4
              | inr hp => cases hp with
                | inl h => rw [h]; exact h5
                | inr h => rw [h]; exact h6)
    harb
    (by intro sc _
        cases h1x : token1X2 sc.regHome sc.regAway <;> cases hou : tokenOUHalf k sc.regTotal
        · exact ⟨((.home, .over), oHO), by simp [outs], by simp [tok, h1x, hou]⟩
        · exact ⟨((.home, .under), oHU), by simp [outs], by simp [tok, h1x, hou]⟩
        · exact ⟨((.draw, .over), oDO), by simp [outs], by simp [tok, h1x, hou]⟩
        · exact ⟨((.draw, .under), oDU), by simp [outs], by simp [tok, h1x, hou]⟩
        · exact ⟨((.away, .over), oAO), by simp [outs], by simp [tok, h1x, hou]⟩
        · exact ⟨((.away, .under), oAU), by simp [outs], by simp [tok, h1x, hou]⟩)
  exact hmain.2 s trivial

/-- Theorem 9: Halftime/Fulltime `x:1h_h2h&h2h` (9 outcomes) covers 100% of
    half-by-half scorelines `(h1, a1, h2, a2)` with strictly positive net profit. -/
theorem partition_combo_htft_complete (oHH oHD oHA oDH oDD oDA oAH oAD oAA : Q)
    (h1 : oHH.isValidOdds) (h2 : oHD.isValidOdds) (h3 : oHA.isValidOdds)
    (h4 : oDH.isValidOdds) (h5 : oDD.isValidOdds) (h6 : oDA.isValidOdds)
    (h7 : oAH.isValidOdds) (h8 : oAD.isValidOdds) (h9 : oAA.isValidOdds)
    (harb : arbCondN [oHH, oHD, oHA, oDH, oDD, oDA, oAH, oAD, oAA]) :
    let tok := fun s : MatchScore => (token1X2 s.h1 s.a1, token1X2 s.regHome s.regAway)
    let outs : List ((Out1X2 × Out1X2) × Q) :=
      [((.home, .home), oHH), ((.home, .draw), oHD), ((.home, .away), oHA),
       ((.draw, .home), oDH), ((.draw, .draw), oDD), ((.draw, .away), oDA),
       ((.away, .home), oAH), ((.away, .draw), oAD), ((.away, .away), oAA)]
    let legs := outs.map (fun p => mkUnitLeg p.2 (fun s => decide (tok s = p.1)))
    ∀ s : MatchScore, Q.lt (portfolioStake legs) (portfolioPayout legs s) := by
  intro tok outs legs s
  have hmain := partition_combo_pruned_sound tok outs (fun _ => True)
    (by intro p hp; simp only [outs, List.mem_cons, List.not_mem_nil, or_false] at hp
        cases hp with
        | inl h => rw [h]; exact h1
        | inr hp => cases hp with
          | inl h => rw [h]; exact h2
          | inr hp => cases hp with
            | inl h => rw [h]; exact h3
            | inr hp => cases hp with
              | inl h => rw [h]; exact h4
              | inr hp => cases hp with
                | inl h => rw [h]; exact h5
                | inr hp => cases hp with
                  | inl h => rw [h]; exact h6
                  | inr hp => cases hp with
                    | inl h => rw [h]; exact h7
                    | inr hp => cases hp with
                      | inl h => rw [h]; exact h8
                      | inr h => rw [h]; exact h9)
    harb
    (by intro sc _
        cases hht : token1X2 sc.h1 sc.a1 <;> cases hft : token1X2 sc.regHome sc.regAway
        · exact ⟨((.home, .home), oHH), by simp [outs], by simp [tok, hht, hft]⟩
        · exact ⟨((.home, .draw), oHD), by simp [outs], by simp [tok, hht, hft]⟩
        · exact ⟨((.home, .away), oHA), by simp [outs], by simp [tok, hht, hft]⟩
        · exact ⟨((.draw, .home), oDH), by simp [outs], by simp [tok, hht, hft]⟩
        · exact ⟨((.draw, .draw), oDD), by simp [outs], by simp [tok, hht, hft]⟩
        · exact ⟨((.draw, .away), oDA), by simp [outs], by simp [tok, hht, hft]⟩
        · exact ⟨((.away, .home), oAH), by simp [outs], by simp [tok, hht, hft]⟩
        · exact ⟨((.away, .draw), oAD), by simp [outs], by simp [tok, hht, hft]⟩
        · exact ⟨((.away, .away), oAA), by simp [outs], by simp [tok, hht, hft]⟩)
  exact hmain.2 s trivial

/-! ### 5.2 Odd / Even Parity Markets -/

/-- Exact Odd/Even multiplier.
    When `zeroIsEven = true` (standard rule), `0` settles as `even`.
    When `zeroIsEven = false` (non-standard zero-void / zero-exclusion rule),
    `0` pushes (`Q.one`) on `even` if `zeroVoid = true`, or loses (`Q.zero`) otherwise. -/
def multOddEven (zeroIsEven : Bool) (zeroVoid : Bool) (out : OutParity) (n : Nat) (o : Q) : Q :=
  if n = 0 ∧ zeroIsEven = false then
    match out with
    | .even => if zeroVoid then Q.one else Q.zero
    | .odd  => Q.zero
  else
    match out with
    | .even => if n % 2 = 0 then o else Q.zero
    | .odd  => if n % 2 = 1 then o else Q.zero

/-- Theorem 10: Odd/Even (`even` / `odd`, standard `0 = even`) covers 100% of
    non-negative counts `n : Nat` (including `n = 0`) with strictly positive net profit
    whenever both legs measure the exact same scope and unit. -/
theorem partition_odd_even_complete (oE oO : Q)
    (hE : oE.isValidOdds) (hO : oO.isValidOdds) (harb : arbCond2 oE oO) :
    let sE := Q.invPos oE
    let sO := Q.invPos oO
    let tot := Q.add sE sO
    ∀ n : Nat,
      Q.lt tot (Q.add (Q.mul sE (multOddEven true false .even n oE))
                      (Q.mul sO (multOddEven true false .odd n oO))) := by
  intro sE sO tot n
  have ⟨hsE, hsO, hpE, hpO⟩ := two_way_canonical_stakes hE hO harb
  have hsEn := Q.isNonneg_of_isPos hsE
  have hsOn := Q.isNonneg_of_isPos hsO
  have hoE := Q.isNonneg_of_isPos (Q.validOdds_pos hE)
  have hoO := Q.isNonneg_of_isPos (Q.validOdds_pos hO)
  have hnnE : (Q.mul sE (multOddEven true false .even n oE)).isNonneg := by
    unfold multOddEven; dsimp only
    rw [if_neg (by intro h; cases h.2)]
    split
    · exact Q.mul_nonneg hsEn hoE
    · exact Q.mul_nonneg hsEn Q.zero_isNonneg
  have hnnO : (Q.mul sO (multOddEven true false .odd n oO)).isNonneg := by
    unfold multOddEven; dsimp only
    rw [if_neg (by intro h; cases h.2)]
    split
    · exact Q.mul_nonneg hsOn hoO
    · exact Q.mul_nonneg hsOn Q.zero_isNonneg
  by_cases hev : n % 2 = 0
  · have hm : multOddEven true false .even n oE = oE := by
      unfold multOddEven; rw [if_neg (by intro h; cases h.2)]; exact if_pos hev
    rw [hm]
    exact Q.lt_of_lt_of_le hpE (Q.add_nonneg_le_right hnnO)
  · have hodd : n % 2 = 1 := by omega
    have hm : multOddEven true false .odd n oO = oO := by
      unfold multOddEven; rw [if_neg (by intro h; cases h.2)]; exact if_pos hodd
    rw [hm]
    exact Q.lt_of_lt_of_le hpO (Q.add_nonneg_le_left hnnE)

/-! ### 5.3 Team Totals, Countable Non-Goal Units & Period-Scoped Markets -/

/-- Theorem 11: Unified Countable-Stat Cross-Line Totals Partition Soundness.
    Covers Team Totals (`home_totals` / `away_totals`), Period Totals (`1h`/`2h`/`p1..p3`/`q1..q4`),
    and non-goal countable units (corners, cards, shots, tennis games, volleyball points/sets)
    for ANY `(q₁, q₂)` satisfying `totalsOverFullWinLo q₁ ≤ totalsUnderFullWinHi q₂ + 1`
    under BOTH Asian AND strict (push=0) settlement! -/
theorem partition_countable_totals_line_pair_sound (q₁ q₂ : Int) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂)
    (hcover : totalsOverFullWinLo q₁ ≤ totalsUnderFullWinHi q₂ + 1) :
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    ∀ stat : Nat,
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultAsian q₁ true (stat : Int) o₁))
                      (Q.mul s₂ (totalsMultAsian q₂ false (stat : Int) o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultStrict q₁ true (stat : Int) o₁))
                      (Q.mul s₂ (totalsMultStrict q₂ false (stat : Int) o₂))) := by
  intro s₁ s₂ tot stat
  have ⟨hs₁, hs₂, hp₁, hp₂⟩ := two_way_canonical_stakes h₁ h₂ harb
  have hs₁n := Q.isNonneg_of_isPos hs₁
  have hs₂n := Q.isNonneg_of_isPos hs₂
  have ho₁ := Q.isNonneg_of_isPos (Q.validOdds_pos h₁)
  have ho₂ := Q.isNonneg_of_isPos (Q.validOdds_pos h₂)
  by_cases hv : totalsOverFullWinLo q₁ ≤ (stat : Int)
  · have ⟨hst, has⟩ := totals_over_full_win q₁ (stat : Int) o₁ hv
    constructor
    · exact Q.lt_of_lt_of_le (Q.lt_of_lt_of_le hp₁ (Q.le_of_eqv (Q.eqv_symm (Q.mul_eqv_right has))))
                             (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (totalsMultAsian_nonneg _ _ _ ho₂)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (totalsMultStrict_nonneg _ _ _ ho₂)))
  · have hle : (stat : Int) ≤ totalsUnderFullWinHi q₂ := by omega
    have ⟨hst, has⟩ := totals_under_full_win q₂ (stat : Int) o₂ hle
    constructor
    · exact Q.lt_of_lt_of_le (Q.lt_of_lt_of_le hp₂ (Q.le_of_eqv (Q.eqv_symm (Q.mul_eqv_right has))))
                             (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (totalsMultAsian_nonneg _ _ _ ho₁)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (totalsMultStrict_nonneg _ _ _ ho₁)))

/-- Theorem 12: Unified Signed-Diff Cross-Line Asian Handicap Partition Soundness.
    Covers period handicaps (`1h_ah`, `p1_ah`, `q1_pts_ah`) and unit handicaps
    (`sets_ah`, `games_ah`, `pts_ah`, `corners_ah`) under a unified counting rule
    for ALL `(q₁, q₂)` with `ahHomeFullWinLo q₁ ≤ ahAwayFullWinHi q₂ + 1`. -/
theorem partition_unit_ah_line_pair_sound (q₁ q₂ : Int) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂)
    (hcover : ahHomeFullWinLo q₁ ≤ ahAwayFullWinHi q₂ + 1) :
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    ∀ hStat aStat : Nat,
      let diff : Int := (hStat : Int) - (aStat : Int)
      Q.lt tot (Q.add (Q.mul s₁ (ahMultAsian q₁ .home diff o₁))
                      (Q.mul s₂ (ahMultAsian q₂ .away diff o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (ahMultStrict q₁ .home diff o₁))
                      (Q.mul s₂ (ahMultStrict q₂ .away diff o₂))) := by
  intro s₁ s₂ tot hStat aStat diff
  have ⟨hs₁, hs₂, hp₁, hp₂⟩ := two_way_canonical_stakes h₁ h₂ harb
  have hs₁n := Q.isNonneg_of_isPos hs₁
  have hs₂n := Q.isNonneg_of_isPos hs₂
  have ho₁ := Q.isNonneg_of_isPos (Q.validOdds_pos h₁)
  have ho₂ := Q.isNonneg_of_isPos (Q.validOdds_pos h₂)
  by_cases hd : ahHomeFullWinLo q₁ ≤ diff
  · have ⟨hst, has⟩ := ah_home_full_win q₁ diff o₁ hd
    constructor
    · exact Q.lt_of_lt_of_le (Q.lt_of_lt_of_le hp₁ (Q.le_of_eqv (Q.eqv_symm (Q.mul_eqv_right has))))
                             (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (ahMultAsian_nonneg _ _ _ ho₂)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (ahMultStrict_nonneg _ _ _ ho₂)))
  · have hle : diff ≤ ahAwayFullWinHi q₂ := by omega
    have ⟨hst, has⟩ := ah_away_full_win q₂ diff o₂ hle
    constructor
    · exact Q.lt_of_lt_of_le (Q.lt_of_lt_of_le hp₂ (Q.le_of_eqv (Q.eqv_symm (Q.mul_eqv_right has))))
                             (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (ahMultAsian_nonneg _ _ _ ho₁)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (ahMultStrict_nonneg _ _ _ ho₁)))

/-- Theorem 13: Team Totals Half-Line Specialization (`home_totals_(k+0.5)` and `away_totals_(k+0.5)`). -/
theorem partition_team_totals_half_complete (side : Side) (k : Nat) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let q : Int := 4 * (k : Int) + 2
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    ∀ s : MatchScore,
      let teamGoals : Nat := match side with | .home => s.regHome | .away => s.regAway
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultAsian q true (teamGoals : Int) o₁))
                      (Q.mul s₂ (totalsMultAsian q false (teamGoals : Int) o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultStrict q true (teamGoals : Int) o₁))
                      (Q.mul s₂ (totalsMultStrict q false (teamGoals : Int) o₂))) := by
  intro q s₁ s₂ tot s teamGoals
  have hcov : totalsOverFullWinLo q ≤ totalsUnderFullWinHi q + 1 := by
    unfold totalsOverFullWinLo totalsUnderFullWinHi maxPartQ minPartQ
    dsimp only [q]
    have hev : (4 * (k : Int) + 2) % 2 = 0 := by omega
    rw [if_pos hev, if_pos hev]; omega
  exact partition_countable_totals_line_pair_sound q q o₁ o₂ h₁ h₂ harb hcov teamGoals

/-- Period-scoped 1X2, DNB, DC, BTTS multipliers over any `(pHome, pAway : Nat)`. -/
def multPeriod1X2 (out : Out1X2) (h a : Nat) (o : Q) : Q :=
  match out with
  | .home => if h > a then o else Q.zero
  | .draw => if h = a then o else Q.zero
  | .away => if h < a then o else Q.zero

def multPeriodDC (out : OutDC) (h a : Nat) (o : Q) : Q :=
  match out with
  | .oneX   => if a ≤ h then o else Q.zero
  | .xTwo   => if h ≤ a then o else Q.zero
  | .oneTwo => if h ≠ a then o else Q.zero

def multPeriodDNB (side : Side) (h a : Nat) (o : Q) : Q :=
  if h = a then Q.one
  else match side with
       | .home => if h > a then o else Q.zero
       | .away => if h < a then o else Q.zero

def multPeriodBTTS (out : OutYN) (h a : Nat) (o : Q) : Q :=
  match out with
  | .yes => if h > 0 ∧ a > 0 then o else Q.zero
  | .no  => if ¬ (h > 0 ∧ a > 0) then o else Q.zero

/-- Theorem 14: Period-Scoped 1X2 (`1h_h2h`, `2h_h2h`, `p1_h2h..p3_h2h`, `q1_h2h..q3_h2h`)
    covers 100% of period scorelines `(h, a)` with strictly positive net profit. -/
theorem partition_period_1x2_complete (o₁ o₂ o₃ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (h₃ : o₃.isValidOdds)
    (harb : arbCondN [o₁, o₂, o₃]) :
    let specs : List (Q × (Nat × Nat → Bool)) :=
      [(o₁, fun p => decide (p.1 > p.2)),
       (o₂, fun p => decide (p.1 = p.2)),
       (o₃, fun p => decide (p.1 < p.2))]
    let legs := specs.map (fun sp => mkUnitLeg sp.1 sp.2)
    ∀ h a : Nat, Q.lt (portfolioStake legs) (portfolioPayout legs (h, a)) := by
  intro specs legs h a
  have hmain := arb_nway_partition_sound specs (fun _ => True)
    (by intro sp hsp; simp only [specs, List.mem_cons, List.not_mem_nil, or_false] at hsp
        cases hsp with
        | inl h => rw [h]; exact h₁
        | inr hsp => cases hsp with
          | inl h => rw [h]; exact h₂
          | inr h => rw [h]; exact h₃)
    harb
    (by intro p _
        by_cases hgt : p.1 > p.2
        · exact ⟨(o₁, fun x => decide (x.1 > x.2)), by simp [specs], decide_eq_true hgt⟩
        · by_cases heq : p.1 = p.2
          · exact ⟨(o₂, fun x => decide (x.1 = x.2)), by simp [specs], decide_eq_true heq⟩
          · have hlt : p.1 < p.2 := by omega
            exact ⟨(o₃, fun x => decide (x.1 < x.2)), by simp [specs], decide_eq_true hlt⟩)
  exact hmain.2 (h, a) trivial

/-- Theorem 15: Period-Scoped DNB vs opposite Double Chance (`1h_dnb + 1h_dc`, `p1_dnb + p1_dc`,
    `q1_dnb + q1_dc`) covers 100% of period scorelines with strictly positive net profit
    AND receives a strict refund bonus (`+s₁`) on period draw. -/
theorem partition_period_dnb_vs_dc_complete (side : Side) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    let dcOut : OutDC := match side with | .home => .xTwo | .away => .oneX
    ∀ h a : Nat,
      let pay := Q.add (Q.mul s₁ (multPeriodDNB side h a o₁))
                       (Q.mul s₂ (multPeriodDC dcOut h a o₂))
      Q.lt tot pay ∧ (h = a → Q.lt (Q.mul s₂ o₂) pay) := by
  intro s₁ s₂ tot dcOut h a
  have ⟨hs₁, hs₂, hp₁, hp₂⟩ := two_way_canonical_stakes h₁ h₂ harb
  have hs₁n := Q.isNonneg_of_isPos hs₁
  have hs₂n := Q.isNonneg_of_isPos hs₂
  have ho₁ := Q.isNonneg_of_isPos (Q.validOdds_pos h₁)
  have ho₂ := Q.isNonneg_of_isPos (Q.validOdds_pos h₂)
  have hnn1 : (Q.mul s₁ (multPeriodDNB side h a o₁)).isNonneg := by
    unfold multPeriodDNB; split
    · exact Q.mul_nonneg hs₁n Q.one_isNonneg
    · cases side <;> dsimp only <;> split
      · exact Q.mul_nonneg hs₁n ho₁
      · exact Q.mul_nonneg hs₁n Q.zero_isNonneg
      · exact Q.mul_nonneg hs₁n ho₁
      · exact Q.mul_nonneg hs₁n Q.zero_isNonneg
  have hnn2 : (Q.mul s₂ (multPeriodDC dcOut h a o₂)).isNonneg := by
    cases side <;> dsimp only [dcOut] <;> unfold multPeriodDC <;> dsimp only <;> split
    · exact Q.mul_nonneg hs₂n ho₂
    · exact Q.mul_nonneg hs₂n Q.zero_isNonneg
    · exact Q.mul_nonneg hs₂n ho₂
    · exact Q.mul_nonneg hs₂n Q.zero_isNonneg
  cases side with
  | home =>
    dsimp only [dcOut]
    constructor
    · by_cases hgt : h > a
      · have hne : h ≠ a := by omega
        have hm : multPeriodDNB .home h a o₁ = o₁ := by
          unfold multPeriodDNB; rw [if_neg hne]; exact if_pos hgt
        rw [hm]; exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right hnn2)
      · have hle : h ≤ a := by omega
        have hm : multPeriodDC .xTwo h a o₂ = o₂ := by unfold multPeriodDC; exact if_pos hle
        rw [hm]; exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left hnn1)
    · intro heq
      have hm1 : multPeriodDNB .home h a o₁ = Q.one := by unfold multPeriodDNB; exact if_pos heq
      have hm2 : multPeriodDC .xTwo h a o₂ = o₂ := by unfold multPeriodDC; exact if_pos (by omega)
      rw [hm1, hm2]
      exact Q.add_pos_lt_left (Q.mul_pos hs₁ Q.one_isPos)
  | away =>
    dsimp only [dcOut]
    constructor
    · by_cases hlt : h < a
      · have hne : h ≠ a := by omega
        have hm : multPeriodDNB .away h a o₁ = o₁ := by
          unfold multPeriodDNB; rw [if_neg hne]; exact if_pos hlt
        rw [hm]; exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right hnn2)
      · have hle : a ≤ h := by omega
        have hm : multPeriodDC .oneX h a o₂ = o₂ := by unfold multPeriodDC; exact if_pos hle
        rw [hm]; exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left hnn1)
    · intro heq
      have hm1 : multPeriodDNB .away h a o₁ = Q.one := by unfold multPeriodDNB; exact if_pos heq
      have hm2 : multPeriodDC .oneX h a o₂ = o₂ := by unfold multPeriodDC; exact if_pos (by omega)
      rw [hm1, hm2]
      exact Q.add_pos_lt_left (Q.mul_pos hs₁ Q.one_isPos)

/-- Theorem 16: Period-Scoped BTTS (`1h_btts`, `2h_btts`, `rt_btts`, `p1_btts`) covers 100%
    of `(h, a)` scorelines with strictly positive net profit. -/
theorem partition_period_btts_complete (oY oN : Q)
    (hY : oY.isValidOdds) (hN : oN.isValidOdds) (harb : arbCond2 oY oN) :
    let sY := Q.invPos oY
    let sN := Q.invPos oN
    let tot := Q.add sY sN
    ∀ h a : Nat,
      Q.lt tot (Q.add (Q.mul sY (multPeriodBTTS .yes h a oY))
                      (Q.mul sN (multPeriodBTTS .no h a oN))) := by
  intro sY sN tot h a
  have ⟨hsY, hsN, hpY, hpN⟩ := two_way_canonical_stakes hY hN harb
  have hsYn := Q.isNonneg_of_isPos hsY
  have hsNn := Q.isNonneg_of_isPos hsN
  have hoY := Q.isNonneg_of_isPos (Q.validOdds_pos hY)
  have hoN := Q.isNonneg_of_isPos (Q.validOdds_pos hN)
  have hnn1 : (Q.mul sY (multPeriodBTTS .yes h a oY)).isNonneg := by
    unfold multPeriodBTTS; dsimp only; split
    · exact Q.mul_nonneg hsYn hoY
    · exact Q.mul_nonneg hsYn Q.zero_isNonneg
  have hnn2 : (Q.mul sN (multPeriodBTTS .no h a oN)).isNonneg := by
    unfold multPeriodBTTS; dsimp only; split
    · exact Q.mul_nonneg hsNn hoN
    · exact Q.mul_nonneg hsNn Q.zero_isNonneg
  by_cases hb : h > 0 ∧ a > 0
  · have hm : multPeriodBTTS .yes h a oY = oY := by unfold multPeriodBTTS; exact if_pos hb
    rw [hm]; exact Q.lt_of_lt_of_le hpY (Q.add_nonneg_le_right hnn2)
  · have hm : multPeriodBTTS .no h a oN = oN := by unfold multPeriodBTTS; exact if_pos hb
    rw [hm]; exact Q.lt_of_lt_of_le hpN (Q.add_nonneg_le_left hnn1)

/-- Theorem 17: Team To Score (`goals > 0` vs `goals = 0`) & Clean Sheet (`oppGoals = 0` vs `oppGoals > 0`)
    cover 100% of scorelines with strictly positive net profit. -/
theorem partition_team_to_score_complete (oY oN : Q)
    (hY : oY.isValidOdds) (hN : oN.isValidOdds) (harb : arbCond2 oY oN) :
    let sY := Q.invPos oY
    let sN := Q.invPos oN
    let tot := Q.add sY sN
    ∀ teamGoals : Nat,
      Q.lt tot (Q.add (Q.mul sY (if teamGoals > 0 then oY else Q.zero))
                      (Q.mul sN (if teamGoals = 0 then oN else Q.zero))) := by
  intro sY sN tot g
  have ⟨hsY, hsN, hpY, hpN⟩ := two_way_canonical_stakes hY hN harb
  have hsYn := Q.isNonneg_of_isPos hsY
  have hsNn := Q.isNonneg_of_isPos hsN
  by_cases hg : g > 0
  · have hne : ¬ (g = 0) := by omega
    rw [if_pos hg, if_neg hne]
    exact Q.lt_of_lt_of_le hpY (Q.add_nonneg_le_right (Q.mul_nonneg hsNn Q.zero_isNonneg))
  · have heq : g = 0 := by omega
    rw [if_neg hg, if_pos heq]
    exact Q.lt_of_lt_of_le hpN (Q.add_nonneg_le_left (Q.mul_nonneg hsYn Q.zero_isNonneg))

/-- Theorem 18: Exact Double Chance vs Complementary 1X2 Single (`1X + away`, `X2 + home`,
    `12 + draw`) covers 100% of regulation scorelines with strictly positive net profit. -/
theorem partition_dc_vs_complement_1x2_complete (dcOut : OutDC) (oDC oS : Q)
    (hDC : oDC.isValidOdds) (hS : oS.isValidOdds) (harb : arbCond2 oDC oS) :
    let sDC := Q.invPos oDC
    let sS := Q.invPos oS
    let tot := Q.add sDC sS
    let comp : Out1X2 := match dcOut with | .oneX => .away | .xTwo => .home | .oneTwo => .draw
    ∀ h a : Nat,
      Q.lt tot (Q.add (Q.mul sDC (multPeriodDC dcOut h a oDC))
                      (Q.mul sS (multPeriod1X2 comp h a oS))) := by
  intro sDC sS tot comp h a
  have ⟨hsDC, hsS, hpDC, hpS⟩ := two_way_canonical_stakes hDC hS harb
  have hsDCn := Q.isNonneg_of_isPos hsDC
  have hsSn := Q.isNonneg_of_isPos hsS
  cases dcOut with
  | oneX =>
    dsimp only [comp]; unfold multPeriodDC multPeriod1X2; dsimp only
    by_cases hle : a ≤ h
    · rw [if_pos hle, if_neg (by omega : ¬ (h < a))]
      exact Q.lt_of_lt_of_le hpDC (Q.add_nonneg_le_right (Q.mul_nonneg hsSn Q.zero_isNonneg))
    · rw [if_neg hle, if_pos (by omega : h < a)]
      exact Q.lt_of_lt_of_le hpS (Q.add_nonneg_le_left (Q.mul_nonneg hsDCn Q.zero_isNonneg))
  | xTwo =>
    dsimp only [comp]; unfold multPeriodDC multPeriod1X2; dsimp only
    by_cases hle : h ≤ a
    · rw [if_pos hle, if_neg (by omega : ¬ (h > a))]
      exact Q.lt_of_lt_of_le hpDC (Q.add_nonneg_le_right (Q.mul_nonneg hsSn Q.zero_isNonneg))
    · rw [if_neg hle, if_pos (by omega : h > a)]
      exact Q.lt_of_lt_of_le hpS (Q.add_nonneg_le_left (Q.mul_nonneg hsDCn Q.zero_isNonneg))
  | oneTwo =>
    dsimp only [comp]; unfold multPeriodDC multPeriod1X2; dsimp only
    by_cases hne : h ≠ a
    · rw [if_pos hne, if_neg (by omega : ¬ (h = a))]
      exact Q.lt_of_lt_of_le hpDC (Q.add_nonneg_le_right (Q.mul_nonneg hsSn Q.zero_isNonneg))
    · rw [if_neg hne, if_pos (by omega : h = a)]
      exact Q.lt_of_lt_of_le hpS (Q.add_nonneg_le_left (Q.mul_nonneg hsDCn Q.zero_isNonneg))

/-! ### 5.4 Combo Constituent-Family Settlement Incompatibility Propagation -/

inductive SettlementStatus | verified | unverified | incompatible
deriving DecidableEq, Repr

def SettlementStatus.isIncompatible : SettlementStatus → Bool
  | .incompatible => true
  | _             => false

def listAny {α : Type} : List α → (α → Bool) → Bool
  | [], _     => false
  | a :: l, p => p a || listAny l p

private theorem listAny_of_mem {α : Type} {p : α → Bool} {l : List α} {a : α}
    (ha : a ∈ l) (hp : p a = true) : listAny l p = true := by
  induction l with
  | nil => cases ha
  | cons hd tl ih =>
    cases ha with
    | head => unfold listAny; rw [hp]; rfl
    | tail _ hmem => unfold listAny; rw [ih hmem]; cases p hd <;> rfl

/-- Sound settlement aggregation for combo / multi-part markets:
    checks pairwise incompatibility across BOTH the combo family AND every constituent
    part family `partFams`, preventing an `incompatible` constituent (e.g., `totals`
    in `x:h2h&totals_2.5`) from being hidden under a collapsed `"combo"` key. -/
def aggregateComboSettlement
    (pairStatus : Nat → Nat → Nat → SettlementStatus)
    (explicitCombo : SettlementStatus)
    (partFams : List Nat) (books : List Nat) : SettlementStatus :=
  let hasPartIncompat := listAny partFams (fun f =>
    listAny books (fun a => listAny books (fun b =>
      if a = b then false else (pairStatus f a b).isIncompatible)))
  if explicitCombo.isIncompatible || hasPartIncompat then .incompatible
  else explicitCombo

/-- Theorem 19: Combo settlement incompatibility propagation — if ANY constituent
    part family `f ∈ partFams` is `incompatible` for ANY distinct bookmaker pair
    `(a, c)` in `books`, then `aggregateComboSettlement` MUST return `incompatible`. -/
theorem combo_settlement_incompatibility_propagates
    (pairStatus : Nat → Nat → Nat → SettlementStatus)
    (explicitCombo : SettlementStatus)
    (partFams books : List Nat) (f a c : Nat)
    (hf : f ∈ partFams) (ha : a ∈ books) (hc : c ∈ books) (hne : a ≠ c)
    (hinc : pairStatus f a c = .incompatible) :
    aggregateComboSettlement pairStatus explicitCombo partFams books = .incompatible := by
  unfold aggregateComboSettlement; dsimp only
  have h1 : listAny books (fun b => if a = b then false else (pairStatus f a b).isIncompatible) = true := by
    apply listAny_of_mem hc; dsimp only; rw [if_neg hne, hinc]; rfl
  have h2 : listAny books (fun x => listAny books (fun b =>
      if x = b then false else (pairStatus f x b).isIncompatible)) = true :=
    listAny_of_mem ha h1
  have h3 : listAny partFams (fun g => listAny books (fun x => listAny books (fun b =>
      if x = b then false else (pairStatus g x b).isIncompatible))) = true :=
    listAny_of_mem hf h2
  rw [h3]
  cases explicitCombo <;> rfl

/-! ### 5.5 Esports `maps` / `map1..5` (BO3 & BO5 Series) -/

/-- Esports map-series score `(homeMaps, awayMaps)` (BO2 / BO3 / BO5). -/
structure MapSeriesScore where
  homeMaps : Nat
  awayMaps : Nat
deriving DecidableEq, Repr

namespace MapSeriesScore

def totalMaps (s : MapSeriesScore) : Nat := s.homeMaps + s.awayMaps
def mapDiff (s : MapSeriesScore) : Int := (s.homeMaps : Int) - (s.awayMaps : Int)

end MapSeriesScore

/-- Valid completed BO3 series: first to 2 maps (`2-0`, `2-1`, `1-2`, `0-2`). -/
def isValidBO3 (s : MapSeriesScore) : Prop :=
  (s.homeMaps = 2 ∧ s.awayMaps ≤ 1) ∨ (s.awayMaps = 2 ∧ s.homeMaps ≤ 1)

instance (s : MapSeriesScore) : Decidable (isValidBO3 s) :=
  inferInstanceAs (Decidable ((s.homeMaps = 2 ∧ s.awayMaps ≤ 1) ∨ (s.awayMaps = 2 ∧ s.homeMaps ≤ 1)))

/-- Valid completed BO5 series: first to 3 maps (`3-0`, `3-1`, `3-2`, `2-3`, `1-3`, `0-3`). -/
def isValidBO5 (s : MapSeriesScore) : Prop :=
  (s.homeMaps = 3 ∧ s.awayMaps ≤ 2) ∨ (s.awayMaps = 3 ∧ s.homeMaps ≤ 2)

instance (s : MapSeriesScore) : Decidable (isValidBO5 s) :=
  inferInstanceAs (Decidable ((s.homeMaps = 3 ∧ s.awayMaps ≤ 2) ∨ (s.awayMaps = 3 ∧ s.homeMaps ≤ 2)))

/-- Theorem 20: Esports BO3 `maps_totals 2.5` (`q = 10`: `under` = 2 maps, `over` = 3 maps)
    covers 100% of valid BO3 series scores with strictly positive net profit under BOTH
    Asian and strict settlement (and `totalMaps ∈ {2, 3}`). -/
theorem partition_esports_bo3_maps_totals25_complete (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let q : Int := 10
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    ∀ s : MapSeriesScore, isValidBO3 s →
      (s.totalMaps = 2 ∨ s.totalMaps = 3) ∧
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultAsian q true (s.totalMaps : Int) o₁))
                      (Q.mul s₂ (totalsMultAsian q false (s.totalMaps : Int) o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultStrict q true (s.totalMaps : Int) o₁))
                      (Q.mul s₂ (totalsMultStrict q false (s.totalMaps : Int) o₂))) := by
  intro q s₁ s₂ tot s hbo3
  have hrange : s.totalMaps = 2 ∨ s.totalMaps = 3 := by
    unfold isValidBO3 MapSeriesScore.totalMaps at *; omega
  have hcov : totalsOverFullWinLo q ≤ totalsUnderFullWinHi q + 1 := by
    unfold totalsOverFullWinLo totalsUnderFullWinHi maxPartQ minPartQ; dsimp only [q]; decide
  have ⟨hA, hS⟩ := partition_countable_totals_line_pair_sound q q o₁ o₂ h₁ h₂ harb hcov s.totalMaps
  exact ⟨hrange, hA, hS⟩

/-- Theorem 21: Esports BO3 `maps_ah -1.5` (`q = -6`) and `maps_ah +1.5` (`q = 6`)
    cover 100% of valid BO3 series scores under BOTH Asian and strict settlement. -/
theorem partition_esports_bo3_maps_ah15_complete (q : Int) (hq : q = -6 ∨ q = 6) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    ∀ s : MapSeriesScore, isValidBO3 s →
      Q.lt tot (Q.add (Q.mul s₁ (ahMultAsian q .home s.mapDiff o₁))
                      (Q.mul s₂ (ahMultAsian q .away s.mapDiff o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (ahMultStrict q .home s.mapDiff o₁))
                      (Q.mul s₂ (ahMultStrict q .away s.mapDiff o₂))) := by
  intro s₁ s₂ tot s _
  have hcov : ahHomeFullWinLo q ≤ ahAwayFullWinHi q + 1 := by
    cases hq with
    | inl h => rw [h]; decide
    | inr h => rw [h]; decide
  exact partition_unit_ah_line_pair_sound q q o₁ o₂ h₁ h₂ harb hcov s.homeMaps s.awayMaps

/-- Theorem 22: Esports BO5 `maps_totals 3.5` (`q = 14`) and `maps_totals 4.5` (`q = 18`)
    cover 100% of valid BO5 series scores under BOTH Asian and strict settlement
    (and `totalMaps ∈ {3, 4, 5}`). -/
theorem partition_esports_bo5_maps_totals_complete (q : Int) (hq : q = 14 ∨ q = 18) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    ∀ s : MapSeriesScore, isValidBO5 s →
      (s.totalMaps = 3 ∨ s.totalMaps = 4 ∨ s.totalMaps = 5) ∧
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultAsian q true (s.totalMaps : Int) o₁))
                      (Q.mul s₂ (totalsMultAsian q false (s.totalMaps : Int) o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultStrict q true (s.totalMaps : Int) o₁))
                      (Q.mul s₂ (totalsMultStrict q false (s.totalMaps : Int) o₂))) := by
  intro s₁ s₂ tot s hbo5
  have hrange : s.totalMaps = 3 ∨ s.totalMaps = 4 ∨ s.totalMaps = 5 := by
    unfold isValidBO5 MapSeriesScore.totalMaps at *; omega
  have hcov : totalsOverFullWinLo q ≤ totalsUnderFullWinHi q + 1 := by
    cases hq with
    | inl h => rw [h]; decide
    | inr h => rw [h]; decide
  have ⟨hA, hS⟩ := partition_countable_totals_line_pair_sound q q o₁ o₂ h₁ h₂ harb hcov s.totalMaps
  exact ⟨hrange, hA, hS⟩

/-- Theorem 23: Esports BO5 `maps_ah` at `-2.5`, `-1.5`, `+1.5`, `+2.5`
    (`q ∈ {-10, -6, 6, 10}`) covers 100% of valid BO5 series scores under BOTH
    Asian and strict settlement. -/
theorem partition_esports_bo5_maps_ah_complete (q : Int)
    (hq : q = -10 ∨ q = -6 ∨ q = 6 ∨ q = 10) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    ∀ s : MapSeriesScore, isValidBO5 s →
      Q.lt tot (Q.add (Q.mul s₁ (ahMultAsian q .home s.mapDiff o₁))
                      (Q.mul s₂ (ahMultAsian q .away s.mapDiff o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (ahMultStrict q .home s.mapDiff o₁))
                      (Q.mul s₂ (ahMultStrict q .away s.mapDiff o₂))) := by
  intro s₁ s₂ tot s _
  have hcov : ahHomeFullWinLo q ≤ ahAwayFullWinHi q + 1 := by
    cases hq with
    | inl h => rw [h]; decide
    | inr hq => cases hq with
      | inl h => rw [h]; decide
      | inr hq => cases hq with
        | inl h => rw [h]; decide
        | inr h => rw [h]; decide
  exact partition_unit_ah_line_pair_sound q q o₁ o₂ h₁ h₂ harb hcov s.homeMaps s.awayMaps

/-- Theorem 24: Esports single-map `map_k` (`k ∈ 1..5`) 2-way winner (`home` vs `away`)
    covers 100% of decisive map outcomes (`hRounds ≠ aRounds`, no draw) with strictly
    positive net profit. -/
theorem partition_esports_mapk_winner_complete (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    ∀ hRounds aRounds : Nat, hRounds ≠ aRounds →
      Q.lt tot (Q.add (Q.mul s₁ (if hRounds > aRounds then o₁ else Q.zero))
                      (Q.mul s₂ (if hRounds < aRounds then o₂ else Q.zero))) := by
  intro s₁ s₂ tot hR aR hne
  have ⟨hs₁, hs₂, hp₁, hp₂⟩ := two_way_canonical_stakes h₁ h₂ harb
  have hs₁n := Q.isNonneg_of_isPos hs₁
  have hs₂n := Q.isNonneg_of_isPos hs₂
  by_cases hgt : hR > aR
  · rw [if_pos hgt, if_neg (by omega : ¬ (hR < aR))]
    exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n Q.zero_isNonneg))
  · have hlt : hR < aR := by omega
    rw [if_neg hgt, if_pos hlt]
    exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n Q.zero_isNonneg))

/-! ### 5.6 Basketball `pts_ah`, `1h_pts_ah`, `q1_pts_ah` (Half-Point & Integer Push) -/

/-- Theorem 25: Basketball period point handicap (`1h_pts_ah` / `q1_pts_ah`):
    (a) Half-point line `q = 4*k + 2` guarantees strictly positive net profit in 100%
        of period scores `(hPts, aPts)` under BOTH Asian and strict settlement.
    (b) Integer line `q = 4*k` under symmetric Asian push gives exact break-even
        (`payout = total`) at `hPts - aPts = -k` and strictly positive profit everywhere else. -/
theorem partition_basketball_period_pts_ah_complete (k : Int) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let qHalf : Int := 4 * k + 2
    let qInt  : Int := 4 * k
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    ∀ hPts aPts : Nat,
      let diff : Int := (hPts : Int) - (aPts : Int)
      (Q.lt tot (Q.add (Q.mul s₁ (ahMultAsian qHalf .home diff o₁))
                       (Q.mul s₂ (ahMultAsian qHalf .away diff o₂))) ∧
       Q.lt tot (Q.add (Q.mul s₁ (ahMultStrict qHalf .home diff o₁))
                       (Q.mul s₂ (ahMultStrict qHalf .away diff o₂)))) ∧
      (diff = -k → Q.eqv (Q.add (Q.mul s₁ (ahMultAsian qInt .home diff o₁))
                                (Q.mul s₂ (ahMultAsian qInt .away diff o₂))) tot) ∧
      (diff ≠ -k → Q.lt tot (Q.add (Q.mul s₁ (ahMultAsian qInt .home diff o₁))
                                   (Q.mul s₂ (ahMultAsian qInt .away diff o₂)))) := by
  intro qHalf qInt s₁ s₂ tot hPts aPts diff
  have ⟨hs₁, hs₂, hp₁, hp₂⟩ := two_way_canonical_stakes h₁ h₂ harb
  have hs₁n := Q.isNonneg_of_isPos hs₁
  have hs₂n := Q.isNonneg_of_isPos hs₂
  have ho₁ := Q.isNonneg_of_isPos (Q.validOdds_pos h₁)
  have ho₂ := Q.isNonneg_of_isPos (Q.validOdds_pos h₂)
  have hcovHalf : ahHomeFullWinLo qHalf ≤ ahAwayFullWinHi qHalf + 1 := by
    unfold ahHomeFullWinLo ahAwayFullWinHi minPartQ maxPartQ
    dsimp only [qHalf]
    have hev : (4 * k + 2) % 2 = 0 := by omega
    rw [if_pos hev, if_pos hev]; omega
  refine ⟨partition_unit_ah_line_pair_sound qHalf qHalf o₁ o₂ h₁ h₂ harb hcovHalf hPts aPts, ?_, ?_⟩
  · intro heq
    have hev : (4 * k) % 2 = 0 := by omega
    have hm1 : ahMultAsian qInt .home diff o₁ = Q.one := by
      dsimp only [qInt]; unfold ahMultAsian partMultAsian ahSign; dsimp only
      rw [if_pos hev, if_neg (by omega : ¬ (4 * diff + 4 * k > 0)),
          if_pos (by omega : 4 * diff + 4 * k = 0)]
    have hm2 : ahMultAsian qInt .away diff o₂ = Q.one := by
      dsimp only [qInt]; unfold ahMultAsian partMultAsian ahSign; dsimp only
      rw [if_pos hev, if_neg (by omega : ¬ (-(4 * diff + 4 * k) > 0)),
          if_pos (by omega : -(4 * diff + 4 * k) = 0)]
    rw [hm1, hm2]
    dsimp only [tot]
    unfold Q.eqv Q.add Q.mul Q.one Q.ofInt
    dsimp only
    change ((s₁.num * 1) * (s₂.den * 1 : Int) + (s₂.num * 1) * (s₁.den * 1 : Int)) * ((s₁.den * s₂.den : Nat) : Int) =
      (s₁.num * (s₂.den : Int) + s₂.num * (s₁.den : Int)) * (((s₁.den * 1) * (s₂.den * 1) : Nat) : Int)
    simp only [Int.mul_one, Nat.mul_one]
  · intro hne
    have hev : (4 * k) % 2 = 0 := by omega
    by_cases hgt : diff > -k
    · have hlo : ahHomeFullWinLo qInt ≤ diff := by
        unfold ahHomeFullWinLo minPartQ; dsimp only [qInt]; rw [if_pos hev]; omega
      have ⟨_, has⟩ := ah_home_full_win qInt diff o₁ hlo
      exact Q.lt_of_lt_of_le (Q.lt_of_lt_of_le hp₁ (Q.le_of_eqv (Q.eqv_symm (Q.mul_eqv_right has))))
                             (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (ahMultAsian_nonneg _ _ _ ho₂)))
    · have hhi : diff ≤ ahAwayFullWinHi qInt := by
        unfold ahAwayFullWinHi maxPartQ; dsimp only [qInt]; rw [if_pos hev]; omega
      have ⟨_, has⟩ := ah_away_full_win qInt diff o₂ hhi
      exact Q.lt_of_lt_of_le (Q.lt_of_lt_of_le hp₂ (Q.le_of_eqv (Q.eqv_symm (Q.mul_eqv_right has))))
                             (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (ahMultAsian_nonneg _ _ _ ho₁)))

/-- Theorem 26: Basketball OT-inclusive `pts_ah` (unified OT scope on `MatchScore.finalDiff`)
    at ANY half-point line `q = 4*k + 2` covers 100% of OT-inclusive scores under BOTH
    Asian and strict settlement. -/
theorem partition_basketball_ot_pts_ah_half_complete (k : Int) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let q : Int := 4 * k + 2
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    ∀ s : MatchScore,
      Q.lt tot (Q.add (Q.mul s₁ (ahMultAsian q .home s.finalDiff o₁))
                      (Q.mul s₂ (ahMultAsian q .away s.finalDiff o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (ahMultStrict q .home s.finalDiff o₁))
                      (Q.mul s₂ (ahMultStrict q .away s.finalDiff o₂))) := by
  intro q s₁ s₂ tot s
  have hcov : ahHomeFullWinLo q ≤ ahAwayFullWinHi q + 1 := by
    unfold ahHomeFullWinLo ahAwayFullWinHi minPartQ maxPartQ
    dsimp only [q]
    have hev : (4 * k + 2) % 2 = 0 := by omega
    rw [if_pos hev, if_pos hev]; omega
  exact partition_unit_ah_line_pair_sound q q o₁ o₂ h₁ h₂ harb hcov s.finalHome s.finalAway

/-! ### 5.7 Soccer `dc` Axis Equivalences & `dc 12` Non-AH Impossibility -/

/-- Theorem 27: Exact pointwise identity `dc 1X ↔ ah +0.5 home` (`q = 2`) across ALL scorelines
    `(h, a)` under BOTH Asian and strict settlement (applies to full match `dc` AND `1h_dc`/`2h_dc`). -/
theorem dc_oneX_equiv_ah_plus_half (h a : Nat) (o : Q) :
    let d : Int := (h : Int) - (a : Int)
    multPeriodDC .oneX h a o = ahMultAsian 2 .home d o ∧
    multPeriodDC .oneX h a o = ahMultStrict 2 .home d o := by
  intro d
  unfold multPeriodDC ahMultAsian ahMultStrict partMultAsian partMultStrict ahSign
  dsimp only
  have hev : (2 : Int) % 2 = 0 := by decide
  rw [if_pos hev, if_pos hev]
  by_cases hle : a ≤ h
  · have hpos : 4 * d + 2 > 0 := by dsimp only [d]; omega
    rw [if_pos hle, if_pos hpos, if_pos hpos]
    exact ⟨rfl, rfl⟩
  · have hneg : ¬ (4 * d + 2 > 0) := by dsimp only [d]; omega
    have hneq : ¬ (4 * d + 2 = 0) := by dsimp only [d]; omega
    rw [if_neg hle, if_neg hneg, if_neg hneq, if_neg hneg]
    exact ⟨rfl, rfl⟩

/-- Theorem 28: Exact pointwise identity `dc X2 ↔ ah -0.5 away` (`q = -2`, i.e., away `+0.5`)
    across ALL scorelines `(h, a)` under BOTH Asian and strict settlement. -/
theorem dc_xTwo_equiv_ah_minus_half_away (h a : Nat) (o : Q) :
    let d : Int := (h : Int) - (a : Int)
    multPeriodDC .xTwo h a o = ahMultAsian (-2) .away d o ∧
    multPeriodDC .xTwo h a o = ahMultStrict (-2) .away d o := by
  intro d
  unfold multPeriodDC ahMultAsian ahMultStrict partMultAsian partMultStrict ahSign
  dsimp only
  have hev : (-2 : Int) % 2 = 0 := by decide
  rw [if_pos hev, if_pos hev]
  by_cases hle : h ≤ a
  · have hpos : -(4 * d + (-2)) > 0 := by dsimp only [d]; omega
    rw [if_pos hle, if_pos hpos, if_pos hpos]
    exact ⟨rfl, rfl⟩
  · have hneg : ¬ (-(4 * d + (-2)) > 0) := by dsimp only [d]; omega
    have hneq : ¬ (-(4 * d + (-2)) = 0) := by dsimp only [d]; omega
    rw [if_neg hle, if_neg hneg, if_neg hneq, if_neg hneg]
    exact ⟨rfl, rfl⟩

private theorem q_add_comm_eqv (x y : Q) : Q.eqv (Q.add x y) (Q.add y x) := by
  unfold Q.eqv Q.add; dsimp only
  have hc1 : x.num * (y.den : Int) + y.num * (x.den : Int) =
      y.num * (x.den : Int) + x.num * (y.den : Int) := Int.add_comm _ _
  have hc2 : y.den * x.den = x.den * y.den := Nat.mul_comm _ _
  rw [hc1, hc2]

private theorem q_lt_of_eqv_lt {a b p : Q} (heq : Q.eqv a b) (hlt : Q.lt b p) : Q.lt a p := by
  unfold Q.eqv Q.lt at *
  have hAd : 0 < (a.den : Int) := by have := a.den_pos; omega
  have hBd : 0 < (b.den : Int) := by have := b.den_pos; omega
  have hm1 : b.num * (p.den : Int) * (a.den : Int) < p.num * (b.den : Int) * (a.den : Int) :=
    int_mul_lt_of_pos_right hlt hAd
  have hl : b.num * (p.den : Int) * (a.den : Int) = (b.num * (a.den : Int)) * (p.den : Int) := by
    rw [Int.mul_assoc, Int.mul_comm (p.den : Int) (a.den : Int), ← Int.mul_assoc]
  have hr1 : a.num * (p.den : Int) * (b.den : Int) = (a.num * (b.den : Int)) * (p.den : Int) := by
    rw [Int.mul_assoc, Int.mul_comm (p.den : Int) (b.den : Int), ← Int.mul_assoc]
  have hr2 : p.num * (a.den : Int) * (b.den : Int) = p.num * (b.den : Int) * (a.den : Int) := by
    rw [Int.mul_assoc, Int.mul_comm (a.den : Int) (b.den : Int), ← Int.mul_assoc]
  have hcomb : a.num * (p.den : Int) * (b.den : Int) < p.num * (a.den : Int) * (b.den : Int) := by
    rw [hr1, hr2, heq, ← hl]; exact hm1
  exact int_lt_of_mul_lt_right hBd hcomb

/-- Theorem 29: Soccer `dc` vs `ah` cross-axis partition soundness (valid for full match `dc`+`ah`
    AND period `1h_dc`+`1h_ah`, `2h_dc`+`2h_ah`):
    - `dc 1X` + `ah_+0.5 away` (`q = 2`) covers 100% of scorelines with strictly positive net profit.
    - `dc X2` + `ah_-0.5 home` (`q = -2`) covers 100% of scorelines with strictly positive net profit. -/
theorem partition_dc_vs_ah_cross_axis_complete (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := Q.invPos o₁
    let s₂ := Q.invPos o₂
    let tot := Q.add s₁ s₂
    ∀ h a : Nat,
      let d : Int := (h : Int) - (a : Int)
      Q.lt tot (Q.add (Q.mul s₁ (multPeriodDC .oneX h a o₁))
                      (Q.mul s₂ (ahMultAsian 2 .away d o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (multPeriodDC .xTwo h a o₁))
                      (Q.mul s₂ (ahMultAsian (-2) .home d o₂))) := by
  intro s₁ s₂ tot h a d
  have h1X := (dc_oneX_equiv_ah_plus_half h a o₁).1
  have hX2 := (dc_xTwo_equiv_ah_minus_half_away h a o₁).1
  have hcov2 : ahHomeFullWinLo 2 ≤ ahAwayFullWinHi 2 + 1 := by decide
  have hcovM2 : ahHomeFullWinLo (-2) ≤ ahAwayFullWinHi (-2) + 1 := by decide
  constructor
  · rw [h1X]
    exact (partition_unit_ah_line_pair_sound 2 2 o₁ o₂ h₁ h₂ harb hcov2 h a).1
  · rw [hX2]
    have harb_swap : arbCond2 o₂ o₁ := by
      unfold arbCond2 at harb ⊢
      have hm : o₁.num * o₂.num = o₂.num * o₁.num := Int.mul_comm _ _
      omega
    have hres := (partition_unit_ah_line_pair_sound (-2) (-2) o₂ o₁ h₂ h₁ harb_swap hcovM2 h a).1
    have hstep1 : Q.lt (Q.add s₂ s₁)
        (Q.add (Q.mul s₁ (ahMultAsian (-2) .away d o₁))
               (Q.mul s₂ (ahMultAsian (-2) .home d o₂))) :=
      Q.lt_of_lt_of_le hres (Q.le_of_eqv (q_add_comm_eqv _ _))
    exact q_lt_of_eqv_lt (q_add_comm_eqv s₁ s₂) hstep1

private theorem q_not_eqv_of_pos_zero {x y : Q} (hx : x.isPos) (hy : y.num = 0) : ¬ Q.eqv x y := by
  intro heq
  unfold Q.eqv Q.isPos at *
  have hyd : 0 < (y.den : Int) := by have := y.den_pos; omega
  have hpos : 0 < x.num * (y.den : Int) := int_mul_pos hx hyd
  rw [hy, Int.zero_mul] at heq
  omega

private theorem q_not_eqv_of_zero_pos {x y : Q} (hx : x.num = 0) (hy : y.isPos) : ¬ Q.eqv x y := by
  intro heq
  exact q_not_eqv_of_pos_zero hy hx (Q.eqv_symm heq)

private theorem q_add_pos {x y : Q} (hx : x.isPos) (hy : y.isPos) : (Q.add x y).isPos := by
  unfold Q.add Q.isPos at *; dsimp only
  have hxd : 0 < (x.den : Int) := by have := x.den_pos; omega
  have hyd : 0 < (y.den : Int) := by have := y.den_pos; omega
  have h1 := int_mul_pos hx hyd
  have h2 := int_mul_pos hy hxd
  omega

private theorem partMultAsian_pos_of_nonneg_m {m : Int} {o : Q} (ho : o.isValidOdds) (hm : 0 ≤ m) :
    (partMultAsian m o).isPos := by
  unfold partMultAsian
  by_cases hgt : m > 0
  · rw [if_pos hgt]; exact Q.validOdds_pos ho
  · rw [if_neg hgt, if_pos (by omega)]; exact Q.one_isPos

private theorem partMultAsian_zero_of_neg_m {m : Int} (o : Q) (hm : m < 0) :
    partMultAsian m o = Q.zero := by
  unfold partMultAsian
  rw [if_neg (by omega), if_neg (by omega)]

/-- Theorem 30: Impossibility of representing Double Chance `12` (`h ≠ a`) as ANY
    Asian Handicap line `ah_q` (whole, half, or quarter `q : Int`, either `home` or `away`),
    under BOTH Asian AND strict settlement!
    Because every `ah` line is monotone in `goalDiff`, whereas `dc 12` wins at both
    `d = -1` and `d = +1` while losing at `d = 0`, no AH line can match `dc 12` — formally
    justifying `surebet/arbitrage.py:83, 90` excluding `12` from margin-axis intervals. -/
theorem dc_oneTwo_not_any_ah_line (q : Int) (side : Side) (o : Q) (ho : o.isValidOdds) :
    (∃ h a : Nat, ¬ Q.eqv (multPeriodDC .oneTwo h a o)
                          (ahMultAsian q side ((h : Int) - (a : Int)) o)) ∧
    (∃ h a : Nat, ¬ Q.eqv (multPeriodDC .oneTwo h a o)
                          (ahMultStrict q side ((h : Int) - (a : Int)) o)) := by
  have hop : o.isPos := Q.validOdds_pos ho
  have hdc01 : multPeriodDC .oneTwo 0 1 o = o := by unfold multPeriodDC; dsimp only; exact if_pos (by omega)
  have hdc10 : multPeriodDC .oneTwo 1 0 o = o := by unfold multPeriodDC; dsimp only; exact if_pos (by omega)
  have hdc00 : multPeriodDC .oneTwo 0 0 o = Q.zero := by unfold multPeriodDC; dsimp only; exact if_neg (by omega)
  cases side with
  | home =>
    constructor
    · by_cases hq : q < 0
      · refine ⟨0, 1, ?_⟩
        rw [hdc01]
        apply q_not_eqv_of_pos_zero hop
        unfold ahMultAsian ahSign; dsimp only
        split
        · rw [partMultAsian_zero_of_neg_m o (by omega)]; rfl
        · rw [partMultAsian_zero_of_neg_m o (by omega), partMultAsian_zero_of_neg_m o (by omega)]
          unfold Q.add Q.half Q.zero Q.ofInt; dsimp only; omega
      · refine ⟨0, 0, ?_⟩
        rw [hdc00]
        apply q_not_eqv_of_zero_pos rfl
        unfold ahMultAsian ahSign; dsimp only
        by_cases hev : q % 2 = 0
        · rw [if_pos hev]; exact partMultAsian_pos_of_nonneg_m ho (by omega)
        · rw [if_neg hev]
          have hq1 : q ≥ 1 := by omega
          exact q_add_pos (partMultAsian_pos_of_nonneg_m ho (by omega))
                          (partMultAsian_pos_of_nonneg_m ho (by omega))
    · by_cases hq : q < 2
      · refine ⟨0, 1, ?_⟩
        rw [hdc01]
        apply q_not_eqv_of_pos_zero hop
        unfold ahMultStrict partMultStrict ahSign; dsimp only
        split
        · rw [if_neg (by omega)]; rfl
        · rw [if_neg (by omega)]; rfl
      · refine ⟨0, 0, ?_⟩
        rw [hdc00]
        apply q_not_eqv_of_zero_pos rfl
        unfold ahMultStrict partMultStrict ahSign; dsimp only
        by_cases hev : q % 2 = 0
        · rw [if_pos hev, if_pos (by omega)]; exact hop
        · rw [if_neg hev, if_pos (by omega)]; exact hop
  | away =>
    constructor
    · by_cases hq : q > 0
      · refine ⟨1, 0, ?_⟩
        rw [hdc10]
        apply q_not_eqv_of_pos_zero hop
        unfold ahMultAsian ahSign; dsimp only
        split
        · rw [partMultAsian_zero_of_neg_m o (by omega)]; rfl
        · rw [partMultAsian_zero_of_neg_m o (by omega), partMultAsian_zero_of_neg_m o (by omega)]
          unfold Q.add Q.half Q.zero Q.ofInt; dsimp only; omega
      · refine ⟨0, 0, ?_⟩
        rw [hdc00]
        apply q_not_eqv_of_zero_pos rfl
        unfold ahMultAsian ahSign; dsimp only
        by_cases hev : q % 2 = 0
        · rw [if_pos hev]; exact partMultAsian_pos_of_nonneg_m ho (by omega)
        · rw [if_neg hev]
          have hq1 : q ≤ -1 := by omega
          exact q_add_pos (partMultAsian_pos_of_nonneg_m ho (by omega))
                          (partMultAsian_pos_of_nonneg_m ho (by omega))
    · by_cases hq : q > -2
      · refine ⟨1, 0, ?_⟩
        rw [hdc10]
        apply q_not_eqv_of_pos_zero hop
        unfold ahMultStrict partMultStrict ahSign; dsimp only
        split
        · rw [if_neg (by omega)]; rfl
        · rw [if_neg (by omega)]; rfl
      · refine ⟨0, 0, ?_⟩
        rw [hdc00]
        apply q_not_eqv_of_zero_pos rfl
        unfold ahMultStrict partMultStrict ahSign; dsimp only
        by_cases hev : q % 2 = 0
        · rw [if_pos hev, if_pos (by omega)]; exact hop
        · rw [if_neg hev, if_pos (by omega)]; exact hop

/-! ## 6. Adversarial False-Arbitrage Counterexample Theorems (Exact Rational `decide`) -/

private def mkQ (n : Int) (d : Nat) (h : 0 < d := by omega) : Q := ⟨n, d, h⟩

/-- Counterexample 1 (LIVE BUG CAUGHT in `surebet/markets.py:147` + `semantics.py:115-125`):
    Ice hockey combo `x:h2h_regtime&totals_0.5&rt_btts` mixes regulation (`h2h_regtime`, `rt_btts`)
    with OT-inclusive (`totals_0.5`). Because `_combo_token` evaluates both `regtime` and `match`
    on the same `(h1+h2, a1+a2)` score, it prunes `draw+over+no` as impossible, leaving 6 legs.
    At odds `6.6` each (`6/6.6 = 10/11 < 1`, ~`+10%` fake arb) and stakes `10` each (`tot = 60`),
    on realistic hockey scoreline `0–0` regulation + `1–0` OT (`⟨0,0,0,0,1,0,true⟩`), the true
    outcome is `(draw, over, no)` → ALL 6 legs pay `0` → **`0 < 60` (`-100%` total loss)!** -/
def hockeyMixedComboTok (s : MatchScore) : Out1X2 × OutOU × OutYN :=
  (token1X2 s.regHome s.regAway, tokenOUHalf 0 s.finalTotal, tokenBTTS s.regHome s.regAway)

theorem counterexample_combo_mixed_regtime_ot_hockey :
    let o := mkQ 66 10
    let st := Q.ofInt 10
    let pruned : List (Out1X2 × OutOU × OutYN) :=
      [(.home, .over, .yes), (.home, .over, .no),
       (.draw, .over, .yes), (.draw, .under, .no),
       (.away, .over, .yes), (.away, .over, .no)]
    let legs := pruned.map (fun t =>
      OutcomeLeg.mk st o (fun s => if hockeyMixedComboTok s = t then o else Q.zero))
    let sc : MatchScore := ⟨0, 0, 0, 0, 1, 0, true⟩
    arbCondN [o, o, o, o, o, o] ∧
    hockeyMixedComboTok sc = (.draw, .over, .no) ∧
    Q.eqv (portfolioPayout legs sc) Q.zero ∧
    Q.lt (portfolioPayout legs sc) (portfolioStake legs) := by
  decide

/-- Counterexample 2 (SECOND LIVE BUG INSTANCE in `surebet/markets.py:147`):
    Handball combo `x:1h_totals_0.5&2h_totals_0.5&totals_0.5` combines regulation halves
    with OT-inclusive match total. `_combo_token` assumes `match = half1 + half2`, pruning
    `under+under+over` and emitting 4 legs.
    At odds `4.4` each (`4/4.4 = 10/11 < 1`), stakes `25` each (`tot = 100`), on handball
    scoreline `0–0` 1H + `0–0` 2H + `1–0` OT (`⟨0,0,0,0,1,0,true⟩`), true outcome is
    `(under, under, over)` → ALL 4 legs pay `0` → **`0 < 100` (`-100%` total loss)!** -/
def handballMixedComboTok (s : MatchScore) : OutOU × OutOU × OutOU :=
  (tokenOUHalf 0 s.h1Total, tokenOUHalf 0 s.h2Total, tokenOUHalf 0 s.finalTotal)

theorem counterexample_combo_handball_halves_vs_ot_totals :
    let o := mkQ 44 10
    let st := Q.ofInt 25
    let pruned : List (OutOU × OutOU × OutOU) :=
      [(.over, .over, .over), (.over, .under, .over),
       (.under, .over, .over), (.under, .under, .under)]
    let legs := pruned.map (fun t =>
      OutcomeLeg.mk st o (fun s => if handballMixedComboTok s = t then o else Q.zero))
    let sc : MatchScore := ⟨0, 0, 0, 0, 1, 0, true⟩
    arbCondN [o, o, o, o] ∧
    handballMixedComboTok sc = (.under, .under, .over) ∧
    Q.eqv (portfolioPayout legs sc) Q.zero ∧
    Q.lt (portfolioPayout legs sc) (portfolioStake legs) := by
  decide

/-- Counterexample 3 (Odd/Even Zero-Void Asymmetry):
    Book A voids `0–0` on `even` (`zeroIsEven = false, zeroVoid = true` → `1.0x`), while
    Book B settles `0–0` as loss on `odd` (`0x`). At odds `2.2 / 2.2`, stakes `50 / 50`,
    scoreline `0–0` pays `50 + 0 = 50 < 100` (`-50%` net loss) despite `arbCond2`. -/
theorem counterexample_odd_even_zero_void_asymmetry :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let pay := Q.add (Q.mul s₁ (multOddEven false true .even 0 o₁))
                     (Q.mul s₂ (multOddEven true false .odd 0 o₂))
    arbCond2 o₁ o₂ ∧ Q.lt pay tot := by
  decide

/-- Counterexample 4 (Odd/Even Regulation vs Overtime Parity Flip):
    Book A offers regulation `odd` at `2.2`; Book B offers OT-inclusive `even` at `2.2`.
    In ANY sudden-death OT game (`2–2` reg + `1–0` OT), regulation total is `4` (EVEN → Book A loses)
    and final OT total is `5` (ODD → Book B loses) → **`0 < 100` (`-100%` total loss)!** -/
theorem counterexample_odd_even_regtime_vs_ot_parity_flip :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : MatchScore := ⟨1, 1, 1, 1, 1, 0, true⟩
    let pay := Q.add (Q.mul s₁ (multOddEven true false .odd sc.regTotal o₁))
                     (Q.mul s₂ (multOddEven true false .even sc.finalTotal o₂))
    arbCond2 o₁ o₂ ∧ Q.eqv pay Q.zero ∧ Q.lt pay tot := by
  decide

/-- Counterexample 5 (Soccer Card-Counting Asymmetry: 2nd-Yellow-Red = 2 cards vs 3 cards):
    Match has 1 plain yellow + 1 player sent off via 2nd yellow (1Y + 2ndY/R).
    Book A (`over 3.5` at `2.2`) caps a player at 2 cards (`1 + 2 = 3 < 3.5` → LOSES).
    Book B (`under 3.5` at `2.2`) counts 2Y + 1R = 3 cards for that player (`1 + 3 = 4 > 3.5` → LOSES).
    Total payout = **`0 < 100` (`-100%` total loss)** despite `arbCond2`. -/
def cardsCapTwo (plainYellows secondYellowReds straightReds : Nat) : Int :=
  (plainYellows + 2 * secondYellowReds + straightReds : Nat)

def cardsUncapped (plainYellows secondYellowReds straightReds : Nat) : Int :=
  (plainYellows + 3 * secondYellowReds + straightReds : Nat)

theorem counterexample_card_counting_asymmetry :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let cA := cardsCapTwo 1 1 0
    let cB := cardsUncapped 1 1 0
    let pay := Q.add (Q.mul s₁ (totalsMultAsian 14 true cA o₁))
                     (Q.mul s₂ (totalsMultAsian 14 false cB o₂))
    arbCond2 o₁ o₂ ∧ Q.eqv pay Q.zero ∧ Q.lt pay tot := by
  decide

/-- Counterexample 6 (Tennis Super-Tiebreak Game-Count Asymmetry, `settlement_tiers.py:127`):
    Match score `6–4, 4–6, [10–8]` (20 standard games + 18-point match super-tiebreak).
    Book A (`over 21.5` at `2.2`) counts the super-tiebreak as 1 game (`21 < 21.5` → LOSES).
    Book B (`under 21.5` at `2.2`) counts super-tiebreak points (`38 > 21.5` → LOSES).
    Total payout = **`0 < 100` (`-100%` total loss)** despite `arbCond2`. -/
theorem counterexample_tennis_super_tiebreak_games_asymmetry :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let gamesSTBAsOne : Int := 10 + 10 + 1
    let gamesSTBAsPts : Int := 10 + 10 + 18
    let pay := Q.add (Q.mul s₁ (totalsMultAsian 86 true gamesSTBAsOne o₁))
                     (Q.mul s₂ (totalsMultAsian 86 false gamesSTBAsPts o₂))
    arbCond2 o₁ o₂ ∧ Q.eqv pay Q.zero ∧ Q.lt pay tot := by
  decide

/-- Counterexample 7 (Basketball Two-Legged Regulation Draw Without OT, `settlement_tiers.py:123`):
    In two-legged basketball knockouts, a match can end `78–78` with `overtime = false`.
    Neither `homeWinsOT` nor `awayWinsOT` holds → 2-way `h2h` pays **`0 < 100` (`-100%` loss)**! -/
theorem counterexample_basketball_two_leg_draw_no_ot :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : MatchScore := ⟨40, 38, 38, 40, 0, 0, false⟩
    let pay := Q.add (Q.mul s₁ (if sc.homeWinsOT then o₁ else Q.zero))
                     (Q.mul s₂ (if sc.awayWinsOT then o₂ else Q.zero))
    arbCond2 o₁ o₂ ∧ Q.eqv pay Q.zero ∧ Q.lt pay tot := by
  decide

/-- Counterexample 8 (Basketball 2H / Q4 Overtime-Inclusion Mismatch, `settlement_tiers.py:124`):
    2nd half ends `44` combined points in regulation, then OT adds `18` points (`62` total).
    Book A (`over 45.5` at `2.2`) excludes OT from 2H/Q4 (`44 < 45.5` → LOSES).
    Book B (`under 45.5` at `2.2`) includes OT in 2H/Q4 (`62 > 45.5` → LOSES).
    Total payout = **`0 < 100` (`-100%` total loss)** despite `arbCond2`. -/
theorem counterexample_basketball_q4_2h_ot_inclusion_mismatch :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : MatchScore := ⟨20, 20, 22, 22, 10, 8, true⟩
    let h2Reg : Int := (sc.h2Total : Int)
    let h2InclOT : Int := (sc.h2Total + sc.otHome + sc.otAway : Int)
    let pay := Q.add (Q.mul s₁ (totalsMultAsian 182 true h2Reg o₁))
                     (Q.mul s₂ (totalsMultAsian 182 false h2InclOT o₂))
    arbCond2 o₁ o₂ ∧ Q.eqv pay Q.zero ∧ Q.lt pay tot := by
  decide

/-- Counterexample 9 (Hockey Shootout Deciding Goal `+1` Asymmetry, `settlement_tiers.py:125`):
    Regulation ends `2–2` (4 goals), OT `0–0`, Home wins shootout.
    Book A (`over 4.5` at `2.2`) excludes the shootout deciding goal (`4 < 4.5` → LOSES).
    Book B (`under 4.5` at `2.2`) counts the shootout deciding goal as `+1` (`5 > 4.5` → LOSES).
    Total payout = **`0 < 100` (`-100%` total loss)** despite `arbCond2`. -/
theorem counterexample_hockey_shootout_goal_asymmetry :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let totalNoSO : Int := 4
    let totalWithSO : Int := 5
    let pay := Q.add (Q.mul s₁ (totalsMultAsian 18 true totalNoSO o₁))
                     (Q.mul s₂ (totalsMultAsian 18 false totalWithSO o₂))
    arbCond2 o₁ o₂ ∧ Q.eqv pay Q.zero ∧ Q.lt pay tot := by
  decide

/-- Counterexample 10 (Volleyball Golden Set Asymmetry, `settlement_tiers.py:126`):
    Match finishes `3–0` (3 sets), followed by a CEV two-leg Golden Set (4th set played).
    Book A (`sets_totals_3.5 over` at `2.2`) excludes Golden Set (`3 < 3.5` → LOSES).
    Book B (`sets_totals_3.5 under` at `2.2`) includes Golden Set (`4 > 3.5` → LOSES).
    Total payout = **`0 < 100` (`-100%` total loss)** despite `arbCond2`. -/
theorem counterexample_volleyball_golden_set_asymmetry :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let setsNoGolden : Int := 3
    let setsWithGolden : Int := 4
    let pay := Q.add (Q.mul s₁ (totalsMultAsian 14 true setsNoGolden o₁))
                     (Q.mul s₂ (totalsMultAsian 14 false setsWithGolden o₂))
    arbCond2 o₁ o₂ ∧ Q.eqv pay Q.zero ∧ Q.lt pay tot := by
  decide

/-- Counterexample 11 (Non-Complementary Double Chance Pairing `h2h home + dc 12` Omits Draw):
    Pairing `h2h home` (`2.2`) with `dc 12` (`2.2`) overlaps on `home` win and leaves `draw`
    completely uncovered: at `1–1`, BOTH legs pay `0` → **`0 < 100` (`-100%` total loss)!** -/
theorem counterexample_h2h_home_vs_dc_12_missing_draw :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let pay := Q.add (Q.mul s₁ (multPeriod1X2 .home 1 1 o₁))
                     (Q.mul s₂ (multPeriodDC .oneTwo 1 1 o₂))
    arbCond2 o₁ o₂ ∧ Q.eqv pay Q.zero ∧ Q.lt pay tot := by
  decide

/-- Counterexample 12 (Esports BO2 Draw `1–1` Misclassified as BO3 / 2-Way `h2h`):
    In BO2 esports group stages, a `1–1` tie (`⟨1, 1⟩`) is neither a valid BO3 score
    nor a win for either team: 2-way `h2h` (`home` at `2.2` + `away` at `2.2`, stakes `50/50`)
    pays **`0 < 100` (`-100%` total loss)!** -/
theorem counterexample_esports_bo2_draw_misclassified_as_bo3 :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : MapSeriesScore := ⟨1, 1⟩
    let pay := Q.add (Q.mul s₁ (if sc.homeMaps > sc.awayMaps then o₁ else Q.zero))
                     (Q.mul s₂ (if sc.homeMaps < sc.awayMaps then o₂ else Q.zero))
    arbCond2 o₁ o₂ ∧ ¬ isValidBO3 sc ∧ Q.eqv pay Q.zero ∧ Q.lt pay tot := by
  decide

/-- Counterexample 13 (Esports BO3 vs BO5 `maps_ah -1.5 / +1.5` Cross-Format Mismatch):
    Book A treats `"Home -1.5"` as a BO3 sweep (`awayMaps = 0`, valid ONLY in BO3),
    while Book B settles `"Away +1.5"` (`ah_-1.5 away`, `diff < 1.5`) on the true BO5 format.
    On valid BO5 score `3–1` (`⟨3, 1⟩`, `mapDiff = +2`, `awayMaps = 1`):
    Book A loses (`awayMaps ≠ 0`) AND Book B loses (`2 - 1.5 > 0`) → **`0 < 100` (`-100%` loss)!** -/
theorem counterexample_esports_bo3_vs_bo5_maps_ah_mismatch :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : MapSeriesScore := ⟨3, 1⟩
    let paySweepBO3 := if sc.homeMaps > sc.awayMaps ∧ sc.awayMaps = 0 then o₁ else Q.zero
    let payBO5Away  := ahMultAsian (-6) .away sc.mapDiff o₂
    let pay := Q.add (Q.mul s₁ paySweepBO3) (Q.mul s₂ payBO5Away)
    arbCond2 o₁ o₂ ∧ isValidBO5 sc ∧ ¬ isValidBO3 sc ∧ Q.eqv pay Q.zero ∧ Q.lt pay tot := by
  decide

/-- Counterexample 14 (Esports Map Rounds Regulation vs OT Mismatch — e.g. CS2 `12–12` -> `16–12`):
    Regulation ends `12–12` (`24` rounds), OT finishes `16–12` (`28` rounds).
    Book A (`rounds_totals_24.5 over` at `2.2`, regulation-only → `24 < 24.5` LOSES).
    Book B (`rounds_totals_24.5 under` at `2.2`, OT-inclusive → `28 > 24.5` LOSES).
    Total payout = **`0 < 100` (`-100%` total loss)** despite `arbCond2`. -/
theorem counterexample_esports_map_rounds_regtime_vs_ot_mismatch :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let roundsReg : Int := 24
    let roundsInclOT : Int := 28
    let pay := Q.add (Q.mul s₁ (totalsMultAsian 98 true roundsReg o₁))
                     (Q.mul s₂ (totalsMultAsian 98 false roundsInclOT o₂))
    arbCond2 o₁ o₂ ∧ Q.eqv pay Q.zero ∧ Q.lt pay tot := by
  decide

/-- Counterexample 15 (Basketball Regulation DNB Paired with OT-Inclusive 2-Way ML):
    Regulation finishes `80–80`, then Away wins OT `84–88` (`⟨40,40,40,40,4,8,true⟩`).
    Book A (`regtime dnb away` at `2.2`): regulation draw → refunds `1.0x` (`50`).
    Book B (`OT-inclusive h2h home` at `2.2`): away won OT → pays `0`.
    Total payout = **`50 < 100` (`-50%` net loss)** despite `arbCond2`! -/
theorem counterexample_basketball_dnb_regtime_vs_ot_ml_mismatch :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : MatchScore := ⟨40, 40, 40, 40, 4, 8, true⟩
    let pay := Q.add (Q.mul s₁ (multPeriodDNB .away sc.regHome sc.regAway o₁))
                     (Q.mul s₂ (if sc.homeWinsOT then o₂ else Q.zero))
    arbCond2 o₁ o₂ ∧ Q.lt pay tot := by
  decide

/-! ## 7. Axiom Audit (`#print axioms` 1-to-1 for EVERY public theorem) -/

#print axioms Q.validOdds_pos
#print axioms Q.isNonneg_of_isPos
#print axioms Q.invPos_isPos
#print axioms Q.invPos_mul_eqv_one
#print axioms Q.lt_of_lt_of_le
#print axioms Q.le_trans
#print axioms Q.le_of_eqv
#print axioms Q.eqv_symm
#print axioms Q.eqv_zero_iff
#print axioms Q.add_nonneg_le_right
#print axioms Q.add_nonneg_le_left
#print axioms Q.add_pos_lt_left
#print axioms Q.mul_nonneg
#print axioms Q.mul_pos
#print axioms Q.half_nonneg
#print axioms Q.add_nonneg
#print axioms Q.mul_zero_eqv_zero
#print axioms Q.add_zero_eqv_zero
#print axioms Q.lt_of_eqv_zero_pos
#print axioms Q.half_add_half_eqv
#print axioms Q.mul_eqv_right
#print axioms portfolio_partition_sound
#print axioms arb_nway_partition_sound
#print axioms missing_state_total_loss
#print axioms arbCond2_iff_arbCondN
#print axioms partition_combo_pruned_sound
#print axioms partition_combo_h2h_totals05_pruned_complete
#print axioms partition_combo_totals15_btts_pruned_complete
#print axioms partition_combo_h2h_totals_complete
#print axioms partition_combo_htft_complete
#print axioms partition_odd_even_complete
#print axioms partition_countable_totals_line_pair_sound
#print axioms partition_unit_ah_line_pair_sound
#print axioms partition_team_totals_half_complete
#print axioms partition_period_1x2_complete
#print axioms partition_period_dnb_vs_dc_complete
#print axioms partition_period_btts_complete
#print axioms partition_team_to_score_complete
#print axioms partition_dc_vs_complement_1x2_complete
#print axioms combo_settlement_incompatibility_propagates
#print axioms partition_esports_bo3_maps_totals25_complete
#print axioms partition_esports_bo3_maps_ah15_complete
#print axioms partition_esports_bo5_maps_totals_complete
#print axioms partition_esports_bo5_maps_ah_complete
#print axioms partition_esports_mapk_winner_complete
#print axioms partition_basketball_period_pts_ah_complete
#print axioms partition_basketball_ot_pts_ah_half_complete
#print axioms dc_oneX_equiv_ah_plus_half
#print axioms dc_xTwo_equiv_ah_minus_half_away
#print axioms partition_dc_vs_ah_cross_axis_complete
#print axioms dc_oneTwo_not_any_ah_line
#print axioms counterexample_combo_mixed_regtime_ot_hockey
#print axioms counterexample_combo_handball_halves_vs_ot_totals
#print axioms counterexample_odd_even_zero_void_asymmetry
#print axioms counterexample_odd_even_regtime_vs_ot_parity_flip
#print axioms counterexample_card_counting_asymmetry
#print axioms counterexample_tennis_super_tiebreak_games_asymmetry
#print axioms counterexample_basketball_two_leg_draw_no_ot
#print axioms counterexample_basketball_q4_2h_ot_inclusion_mismatch
#print axioms counterexample_hockey_shootout_goal_asymmetry
#print axioms counterexample_volleyball_golden_set_asymmetry
#print axioms counterexample_h2h_home_vs_dc_12_missing_draw
#print axioms counterexample_esports_bo2_draw_misclassified_as_bo3
#print axioms counterexample_esports_bo3_vs_bo5_maps_ah_mismatch
#print axioms counterexample_esports_map_rounds_regtime_vs_ot_mismatch
#print axioms counterexample_basketball_dnb_regtime_vs_ot_ml_mismatch

end ArbPartitionR19
