/-
  ArbPartition.lean — Domain 1 Formal Verification:
  Arbitrage Partition Completeness & Settlement Soundness

  Pure Lean 4 (`Init` only — ZERO Mathlib imports, ZERO `sorry`, ZERO custom axioms).
  Models the exact semantics extracted from:
    - `surebet/arbitrage.py` (required_outcomes, full_win, leg_interval, covers,
      axis_dim, _line_pairs, _axis_covers, _cross_ot, _cross_dnb, calc_stakes,
      _leg_payouts, allocation_presentation)
    - `surebet/settlement.py` (settlement_status, risk_lines, market_families)
    - `surebet/settlement_rules.py` (tipos_ah, worst_profit, assess)
    - `surebet/settlement_profiles.py` (pair_status, compatibility_table)
    - `surebet/settlement_tiers.py` (settlement_tiers)

  All arithmetic uses exact integer / exact rational (`Q := Int × Nat` with `den > 0`)
  representations so every proof holds without floating-point approximation.
-/

namespace ArbPartition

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

private theorem int_mul_le_of_nonneg_left {a b c : Int} (ha : 0 ≤ a) (hbc : b ≤ c) :
    a * b ≤ a * c := by
  have h : 0 ≤ a * (c - b) := int_mul_nonneg ha (by omega)
  rw [Int.mul_sub] at h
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

def sub (x y : Q) : Q :=
  ⟨x.num * (y.den : Int) - y.num * (x.den : Int), x.den * y.den,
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

theorem validOdds_pos {o : Q} (ho : o.isValidOdds) : 0 < o.num := by
  unfold isValidOdds at ho
  have hd : 0 < (o.den : Int) := by have := o.den_pos; omega
  omega

theorem sub_pos_iff (x y : Q) : (sub x y).isPos ↔ lt y x := by
  unfold isPos sub lt; dsimp only
  constructor <;> intro h <;> omega

theorem sub_neg_iff (x y : Q) : (sub x y).num < 0 ↔ lt x y := by
  unfold sub lt; dsimp only
  constructor <;> intro h <;> omega

theorem sub_zero_iff (x y : Q) : (sub x y).num = 0 ↔ eqv x y := by
  unfold sub eqv; dsimp only
  constructor <;> intro h <;> omega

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
    rw [h4, h5]
    omega
  exact int_lt_of_mul_lt_right hy h6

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
  unfold isNonneg add at *; dsimp only
  have hxd : 0 ≤ (x.den : Int) := by have := x.den_pos; omega
  have hyd : 0 ≤ (y.den : Int) := by have := y.den_pos; omega
  have h1 : 0 ≤ x.num * (y.den : Int) := int_mul_nonneg hx hyd
  have h2 : 0 ≤ y.num * (x.den : Int) := int_mul_nonneg hy hxd
  omega

theorem le_of_eqv {x y : Q} (h : eqv x y) : le x y := by
  unfold eqv le at *; omega

theorem eqv_symm {x y : Q} (h : eqv x y) : eqv y x := by
  unfold eqv at *; omega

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

end Q

/-! ## 3. Exact Arbitrage Conditions & Canonical Equal-Payout Stakes -/

/-- Exact 2-way arbitrage inequality: `1 / o₁ + 1 / o₂ < 1`. -/
def arbCond2 (o₁ o₂ : Q) : Prop :=
  (o₁.den : Int) * o₂.num + (o₂.den : Int) * o₁.num < o₁.num * o₂.num

/-- Exact 3-way arbitrage inequality: `1 / o₁ + 1 / o₂ + 1 / o₃ < 1`. -/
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

/-- Canonical 2-way equal-payout stakes `s₁ = o₁.den * o₂.num`, `s₂ = o₂.den * o₁.num`. -/
def eqStake2_1 (o₁ o₂ : Q) : Q := Q.ofInt ((o₁.den : Int) * o₂.num)
def eqStake2_2 (o₁ o₂ : Q) : Q := Q.ofInt ((o₂.den : Int) * o₁.num)

/-- Canonical 3-way equal-payout stakes. -/
def eqStake3_1 (o₁ o₂ o₃ : Q) : Q := Q.ofInt ((o₁.den : Int) * o₂.num * o₃.num)
def eqStake3_2 (o₁ o₂ o₃ : Q) : Q := Q.ofInt ((o₂.den : Int) * o₁.num * o₃.num)
def eqStake3_3 (o₁ o₂ o₃ : Q) : Q := Q.ofInt ((o₃.den : Int) * o₁.num * o₂.num)

private theorem eqStake2_1_pos {o₁ o₂ : Q} (h₂ : o₂.isValidOdds) :
    (eqStake2_1 o₁ o₂).isPos := by
  unfold eqStake2_1 Q.ofInt Q.isPos
  exact int_mul_pos (by have := o₁.den_pos; omega) (Q.validOdds_pos h₂)

private theorem eqStake2_2_pos {o₁ o₂ : Q} (h₁ : o₁.isValidOdds) :
    (eqStake2_2 o₁ o₂).isPos := by
  unfold eqStake2_2 Q.ofInt Q.isPos
  exact int_mul_pos (by have := o₂.den_pos; omega) (Q.validOdds_pos h₁)

private theorem eqStake2_payout1_gt_total {o₁ o₂ : Q}
    (harb : arbCond2 o₁ o₂) :
    Q.lt (Q.add (eqStake2_1 o₁ o₂) (eqStake2_2 o₁ o₂))
         (Q.mul (eqStake2_1 o₁ o₂) o₁) := by
  unfold Q.lt Q.add Q.mul eqStake2_1 eqStake2_2 Q.ofInt arbCond2 at *
  have hd : 0 < (o₁.den : Int) := by have := o₁.den_pos; omega
  change ((o₁.den : Int) * o₂.num * 1 + (o₂.den : Int) * o₁.num * 1) * (1 * (o₁.den : Int)) <
    ((o₁.den : Int) * o₂.num * o₁.num) * (1 * 1)
  simp only [Int.mul_one, Int.one_mul]
  have h1 : (o₁.den : Int) * o₂.num * o₁.num = o₁.num * o₂.num * (o₁.den : Int) := by
    rw [Int.mul_comm (o₁.den : Int) o₂.num,
        Int.mul_assoc o₂.num (o₁.den : Int) o₁.num,
        Int.mul_comm (o₁.den : Int) o₁.num,
        ← Int.mul_assoc o₂.num o₁.num (o₁.den : Int),
        Int.mul_comm o₂.num o₁.num]
  rw [h1]
  exact int_mul_lt_of_pos_right harb hd

private theorem eqStake2_payout2_gt_total {o₁ o₂ : Q}
    (harb : arbCond2 o₁ o₂) :
    Q.lt (Q.add (eqStake2_1 o₁ o₂) (eqStake2_2 o₁ o₂))
         (Q.mul (eqStake2_2 o₁ o₂) o₂) := by
  unfold Q.lt Q.add Q.mul eqStake2_1 eqStake2_2 Q.ofInt arbCond2 at *
  have hd : 0 < (o₂.den : Int) := by have := o₂.den_pos; omega
  change ((o₁.den : Int) * o₂.num * 1 + (o₂.den : Int) * o₁.num * 1) * (1 * (o₂.den : Int)) <
    ((o₂.den : Int) * o₁.num * o₂.num) * (1 * 1)
  simp only [Int.mul_one, Int.one_mul]
  have h1 : (o₂.den : Int) * o₁.num * o₂.num = o₁.num * o₂.num * (o₂.den : Int) := by
    rw [Int.mul_comm (o₂.den : Int) o₁.num,
        Int.mul_assoc o₁.num (o₂.den : Int) o₂.num,
        Int.mul_comm (o₂.den : Int) o₂.num,
        ← Int.mul_assoc o₁.num o₂.num (o₂.den : Int)]
  rw [h1]
  exact int_mul_lt_of_pos_right harb hd

/-- Theorem 1: Exact 2-way arbitrage equivalence `1/o₁ + 1/o₂ < 1 ↔ ∃ s₁, s₂ > 0` with
    strictly positive net profit on both outcomes. -/
theorem arb_iff_2way (o₁ o₂ : Q) (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) :
    arbCond2 o₁ o₂ ↔
      ∃ s₁ s₂ : Q, s₁.isPos ∧ s₂.isPos ∧
        Q.lt (Q.add s₁ s₂) (Q.mul s₁ o₁) ∧
        Q.lt (Q.add s₁ s₂) (Q.mul s₂ o₂) := by
  constructor
  · intro harb
    exact ⟨eqStake2_1 o₁ o₂, eqStake2_2 o₁ o₂,
           eqStake2_1_pos h₂, eqStake2_2_pos h₁,
           eqStake2_payout1_gt_total harb, eqStake2_payout2_gt_total harb⟩
  · intro h
    have ⟨s₁, s₂, hs₁, hs₂, hp₁, hp₂⟩ := h
    unfold arbCond2 Q.lt Q.add Q.mul Q.isPos at *
    have h1d : 0 < (s₁.den : Int) := by have := s₁.den_pos; omega
    have h2d : 0 < (s₂.den : Int) := by have := s₂.den_pos; omega
    have ho₁ : 0 < o₁.num := Q.validOdds_pos h₁
    have ho₂ : 0 < o₂.num := Q.validOdds_pos h₂
    let A : Int := s₁.num * (s₂.den : Int)
    let B : Int := s₂.num * (s₁.den : Int)
    have hApos : 0 < A := int_mul_pos hs₁ h2d
    have hBpos : 0 < B := int_mul_pos hs₂ h1d
    have h1_scaled : (A + B) * (o₁.den : Int) < A * o₁.num := by
      have hp1' : (A + B) * ((s₁.den : Int) * (o₁.den : Int)) <
          (s₁.num * o₁.num) * ((s₁.den : Int) * (s₂.den : Int)) := hp₁
      have hl : (A + B) * ((s₁.den : Int) * (o₁.den : Int)) =
          ((A + B) * (o₁.den : Int)) * (s₁.den : Int) := by
        rw [Int.mul_comm (s₁.den : Int) (o₁.den : Int), ← Int.mul_assoc]
      have hr : (s₁.num * o₁.num) * ((s₁.den : Int) * (s₂.den : Int)) =
          (A * o₁.num) * (s₁.den : Int) := by
        change (s₁.num * o₁.num) * ((s₁.den : Int) * (s₂.den : Int)) =
          (s₁.num * (s₂.den : Int) * o₁.num) * (s₁.den : Int)
        rw [Int.mul_comm (s₁.den : Int) (s₂.den : Int), ← Int.mul_assoc,
            Int.mul_assoc s₁.num o₁.num (s₂.den : Int),
            Int.mul_comm o₁.num (s₂.den : Int), ← Int.mul_assoc s₁.num]
      rw [hl, hr] at hp1'
      exact int_lt_of_mul_lt_right h1d hp1'
    have h2_scaled : (A + B) * (o₂.den : Int) < B * o₂.num := by
      have hp2' : (A + B) * ((s₂.den : Int) * (o₂.den : Int)) <
          (s₂.num * o₂.num) * ((s₁.den : Int) * (s₂.den : Int)) := hp₂
      have hl : (A + B) * ((s₂.den : Int) * (o₂.den : Int)) =
          ((A + B) * (o₂.den : Int)) * (s₂.den : Int) := by
        rw [Int.mul_comm (s₂.den : Int) (o₂.den : Int), ← Int.mul_assoc]
      have hr : (s₂.num * o₂.num) * ((s₁.den : Int) * (s₂.den : Int)) =
          (B * o₂.num) * (s₂.den : Int) := by
        change (s₂.num * o₂.num) * ((s₁.den : Int) * (s₂.den : Int)) =
          (s₂.num * (s₁.den : Int) * o₂.num) * (s₂.den : Int)
        rw [← Int.mul_assoc, Int.mul_assoc s₂.num o₂.num (s₁.den : Int),
            Int.mul_comm o₂.num (s₁.den : Int), ← Int.mul_assoc s₂.num]
      rw [hl, hr] at hp2'
      exact int_lt_of_mul_lt_right h2d hp2'
    have m1 : (A + B) * (o₁.den : Int) * o₂.num < A * o₁.num * o₂.num :=
      int_mul_lt_of_pos_right h1_scaled ho₂
    have m2 : (A + B) * (o₂.den : Int) * o₁.num < B * o₂.num * o₁.num :=
      int_mul_lt_of_pos_right h2_scaled ho₁
    have hsum : (A + B) * ((o₁.den : Int) * o₂.num + (o₂.den : Int) * o₁.num) <
        (A + B) * (o₁.num * o₂.num) := by
      have hl : (A + B) * ((o₁.den : Int) * o₂.num + (o₂.den : Int) * o₁.num) =
          (A + B) * (o₁.den : Int) * o₂.num + (A + B) * (o₂.den : Int) * o₁.num := by
        rw [Int.mul_add, ← Int.mul_assoc, ← Int.mul_assoc]
      have hr : (A + B) * (o₁.num * o₂.num) = A * o₁.num * o₂.num + B * o₂.num * o₁.num := by
        rw [Int.add_mul, ← Int.mul_assoc A, Int.mul_comm o₁.num o₂.num, ← Int.mul_assoc B]
      rw [hl, hr]
      omega
    have hAB : 0 < A + B := by omega
    have hcomm : ((o₁.den : Int) * o₂.num + (o₂.den : Int) * o₁.num) * (A + B) <
        (o₁.num * o₂.num) * (A + B) := by
      rw [Int.mul_comm _ (A + B), Int.mul_comm (o₁.num * o₂.num) (A + B)]
      exact hsum
    exact int_lt_of_mul_lt_right hAB hcomm

private theorem eqStake3_payouts {o₁ o₂ o₃ : Q}
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (h₃ : o₃.isValidOdds)
    (harb : arbCond3 o₁ o₂ o₃) :
    let s₁ := eqStake3_1 o₁ o₂ o₃
    let s₂ := eqStake3_2 o₁ o₂ o₃
    let s₃ := eqStake3_3 o₁ o₂ o₃
    let tot := Q.add (Q.add s₁ s₂) s₃
    s₁.isPos ∧ s₂.isPos ∧ s₃.isPos ∧
    Q.lt tot (Q.mul s₁ o₁) ∧ Q.lt tot (Q.mul s₂ o₂) ∧ Q.lt tot (Q.mul s₃ o₃) := by
  have ho₁ : 0 < o₁.num := Q.validOdds_pos h₁
  have ho₂ : 0 < o₂.num := Q.validOdds_pos h₂
  have ho₃ : 0 < o₃.num := Q.validOdds_pos h₃
  have hd₁ : 0 < (o₁.den : Int) := by have := o₁.den_pos; omega
  have hd₂ : 0 < (o₂.den : Int) := by have := o₂.den_pos; omega
  have hd₃ : 0 < (o₃.den : Int) := by have := o₃.den_pos; omega
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_⟩
  · unfold eqStake3_1 Q.ofInt Q.isPos
    exact int_mul_pos (int_mul_pos hd₁ ho₂) ho₃
  · unfold eqStake3_2 Q.ofInt Q.isPos
    exact int_mul_pos (int_mul_pos hd₂ ho₁) ho₃
  · unfold eqStake3_3 Q.ofInt Q.isPos
    exact int_mul_pos (int_mul_pos hd₃ ho₁) ho₂
  · unfold Q.lt Q.add Q.mul eqStake3_1 eqStake3_2 eqStake3_3 Q.ofInt arbCond3 at *
    change (((o₁.den : Int) * o₂.num * o₃.num * 1 + (o₂.den : Int) * o₁.num * o₃.num * 1) * 1 +
            (o₃.den : Int) * o₁.num * o₂.num * (1 * 1)) * (1 * (o₁.den : Int)) <
           ((o₁.den : Int) * o₂.num * o₃.num * o₁.num) * (1 * 1 * 1)
    simp only [Int.mul_one, Int.one_mul]
    have h1 : (o₁.den : Int) * o₂.num * o₃.num * o₁.num =
        o₁.num * o₂.num * o₃.num * (o₁.den : Int) := by
      rw [Int.mul_comm (o₁.den : Int) o₂.num,
          Int.mul_assoc o₂.num (o₁.den : Int) o₃.num,
          Int.mul_assoc o₂.num ((o₁.den : Int) * o₃.num) o₁.num,
          Int.mul_assoc (o₁.den : Int) o₃.num o₁.num,
          Int.mul_comm (o₁.den : Int) (o₃.num * o₁.num),
          ← Int.mul_assoc o₂.num (o₃.num * o₁.num) (o₁.den : Int),
          Int.mul_comm o₃.num o₁.num,
          ← Int.mul_assoc o₂.num o₁.num o₃.num,
          Int.mul_comm o₂.num o₁.num]
    rw [h1]
    exact int_mul_lt_of_pos_right harb hd₁
  · unfold Q.lt Q.add Q.mul eqStake3_1 eqStake3_2 eqStake3_3 Q.ofInt arbCond3 at *
    change (((o₁.den : Int) * o₂.num * o₃.num * 1 + (o₂.den : Int) * o₁.num * o₃.num * 1) * 1 +
            (o₃.den : Int) * o₁.num * o₂.num * (1 * 1)) * (1 * (o₂.den : Int)) <
           ((o₂.den : Int) * o₁.num * o₃.num * o₂.num) * (1 * 1 * 1)
    simp only [Int.mul_one, Int.one_mul]
    have h2 : (o₂.den : Int) * o₁.num * o₃.num * o₂.num =
        o₁.num * o₂.num * o₃.num * (o₂.den : Int) := by
      rw [Int.mul_comm (o₂.den : Int) o₁.num,
          Int.mul_assoc o₁.num (o₂.den : Int) o₃.num,
          Int.mul_assoc o₁.num ((o₂.den : Int) * o₃.num) o₂.num,
          Int.mul_assoc (o₂.den : Int) o₃.num o₂.num,
          Int.mul_comm (o₂.den : Int) (o₃.num * o₂.num),
          ← Int.mul_assoc o₁.num (o₃.num * o₂.num) (o₂.den : Int),
          Int.mul_comm o₃.num o₂.num,
          ← Int.mul_assoc o₁.num o₂.num o₃.num]
    rw [h2]
    exact int_mul_lt_of_pos_right harb hd₂
  · unfold Q.lt Q.add Q.mul eqStake3_1 eqStake3_2 eqStake3_3 Q.ofInt arbCond3 at *
    change (((o₁.den : Int) * o₂.num * o₃.num * 1 + (o₂.den : Int) * o₁.num * o₃.num * 1) * 1 +
            (o₃.den : Int) * o₁.num * o₂.num * (1 * 1)) * (1 * (o₃.den : Int)) <
           ((o₃.den : Int) * o₁.num * o₂.num * o₃.num) * (1 * 1 * 1)
    simp only [Int.mul_one, Int.one_mul]
    have h3 : (o₃.den : Int) * o₁.num * o₂.num * o₃.num =
        o₁.num * o₂.num * o₃.num * (o₃.den : Int) := by
      rw [Int.mul_comm (o₃.den : Int) o₁.num,
          Int.mul_assoc o₁.num (o₃.den : Int) o₂.num,
          Int.mul_assoc o₁.num ((o₃.den : Int) * o₂.num) o₃.num,
          Int.mul_assoc (o₃.den : Int) o₂.num o₃.num,
          Int.mul_comm (o₃.den : Int) (o₂.num * o₃.num),
          ← Int.mul_assoc o₁.num (o₂.num * o₃.num) (o₃.den : Int),
          ← Int.mul_assoc o₁.num o₂.num o₃.num]
    rw [h3]
    exact int_mul_lt_of_pos_right harb hd₃

/-- Theorem 2: Exact 3-way arbitrage equivalence `1/o₁ + 1/o₂ + 1/o₃ < 1 ↔ ∃ s₁, s₂, s₃ > 0`
    with strictly positive net profit on all 3 outcomes. -/
theorem arb_iff_3way (o₁ o₂ o₃ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (h₃ : o₃.isValidOdds) :
    arbCond3 o₁ o₂ o₃ ↔
      ∃ s₁ s₂ s₃ : Q, s₁.isPos ∧ s₂.isPos ∧ s₃.isPos ∧
        Q.lt (Q.add (Q.add s₁ s₂) s₃) (Q.mul s₁ o₁) ∧
        Q.lt (Q.add (Q.add s₁ s₂) s₃) (Q.mul s₂ o₂) ∧
        Q.lt (Q.add (Q.add s₁ s₂) s₃) (Q.mul s₃ o₃) := by
  constructor
  · intro harb
    exact ⟨eqStake3_1 o₁ o₂ o₃, eqStake3_2 o₁ o₂ o₃, eqStake3_3 o₁ o₂ o₃,
           eqStake3_payouts h₁ h₂ h₃ harb⟩
  · intro h
    have ⟨s₁, s₂, s₃, hs₁, hs₂, hs₃, hp₁, hp₂, hp₃⟩ := h
    unfold arbCond3 Q.lt Q.add Q.mul Q.isPos at *
    have h1d : 0 < (s₁.den : Int) := by have := s₁.den_pos; omega
    have h2d : 0 < (s₂.den : Int) := by have := s₂.den_pos; omega
    have h3d : 0 < (s₃.den : Int) := by have := s₃.den_pos; omega
    have ho₁ : 0 < o₁.num := Q.validOdds_pos h₁
    have ho₂ : 0 < o₂.num := Q.validOdds_pos h₂
    have ho₃ : 0 < o₃.num := Q.validOdds_pos h₃
    let A : Int := s₁.num * (s₂.den : Int) * (s₃.den : Int)
    let B : Int := s₂.num * (s₁.den : Int) * (s₃.den : Int)
    let C : Int := s₃.num * (s₁.den : Int) * (s₂.den : Int)
    have hA : 0 < A := int_mul_pos (int_mul_pos hs₁ h2d) h3d
    have hB : 0 < B := int_mul_pos (int_mul_pos hs₂ h1d) h3d
    have hC : 0 < C := int_mul_pos (int_mul_pos hs₃ h1d) h2d
    have htot_eq : (s₁.num * (s₂.den : Int) + s₂.num * (s₁.den : Int)) * (s₃.den : Int) +
        s₃.num * ((s₁.den : Int) * (s₂.den : Int)) = A + B + C := by
      rw [Int.add_mul, ← Int.mul_assoc s₃.num]
    have h1_sc : (A + B + C) * (o₁.den : Int) < A * o₁.num := by
      have hp1' : ((A + B + C) * (o₁.den : Int)) * (s₁.den : Int) <
          (A * o₁.num) * (s₁.den : Int) := by
        have hraw : ((s₁.num * (s₂.den : Int) + s₂.num * (s₁.den : Int)) * (s₃.den : Int) +
            s₃.num * ((s₁.den : Int) * (s₂.den : Int))) * ((s₁.den : Int) * (o₁.den : Int)) <
            (s₁.num * o₁.num) * (((s₁.den : Int) * (s₂.den : Int)) * (s₃.den : Int)) := hp₁
        rw [htot_eq] at hraw
        have hl : (A + B + C) * ((s₁.den : Int) * (o₁.den : Int)) =
            ((A + B + C) * (o₁.den : Int)) * (s₁.den : Int) := by
          rw [Int.mul_comm (s₁.den : Int) (o₁.den : Int), ← Int.mul_assoc]
        have hr : (s₁.num * o₁.num) * (((s₁.den : Int) * (s₂.den : Int)) * (s₃.den : Int)) =
            (A * o₁.num) * (s₁.den : Int) := by
          change (s₁.num * o₁.num) * (((s₁.den : Int) * (s₂.den : Int)) * (s₃.den : Int)) =
            (s₁.num * (s₂.den : Int) * (s₃.den : Int) * o₁.num) * (s₁.den : Int)
          rw [Int.mul_comm (s₁.den : Int) (s₂.den : Int),
              Int.mul_assoc (s₂.den : Int) (s₁.den : Int) (s₃.den : Int),
              Int.mul_comm (s₁.den : Int) (s₃.den : Int),
              ← Int.mul_assoc (s₂.den : Int) (s₃.den : Int) (s₁.den : Int),
              ← Int.mul_assoc (s₁.num * o₁.num) ((s₂.den : Int) * (s₃.den : Int)) (s₁.den : Int),
              Int.mul_assoc s₁.num o₁.num ((s₂.den : Int) * (s₃.den : Int)),
              Int.mul_comm o₁.num ((s₂.den : Int) * (s₃.den : Int)),
              ← Int.mul_assoc s₁.num ((s₂.den : Int) * (s₃.den : Int)) o₁.num,
              ← Int.mul_assoc s₁.num (s₂.den : Int) (s₃.den : Int)]
        rw [hl, hr] at hraw
        exact hraw
      exact int_lt_of_mul_lt_right h1d hp1'
    have h2_sc : (A + B + C) * (o₂.den : Int) < B * o₂.num := by
      have hp2' : ((A + B + C) * (o₂.den : Int)) * (s₂.den : Int) <
          (B * o₂.num) * (s₂.den : Int) := by
        have hraw : ((s₁.num * (s₂.den : Int) + s₂.num * (s₁.den : Int)) * (s₃.den : Int) +
            s₃.num * ((s₁.den : Int) * (s₂.den : Int))) * ((s₂.den : Int) * (o₂.den : Int)) <
            (s₂.num * o₂.num) * (((s₁.den : Int) * (s₂.den : Int)) * (s₃.den : Int)) := hp₂
        rw [htot_eq] at hraw
        have hl : (A + B + C) * ((s₂.den : Int) * (o₂.den : Int)) =
            ((A + B + C) * (o₂.den : Int)) * (s₂.den : Int) := by
          rw [Int.mul_comm (s₂.den : Int) (o₂.den : Int), ← Int.mul_assoc]
        have hr : (s₂.num * o₂.num) * (((s₁.den : Int) * (s₂.den : Int)) * (s₃.den : Int)) =
            (B * o₂.num) * (s₂.den : Int) := by
          change (s₂.num * o₂.num) * (((s₁.den : Int) * (s₂.den : Int)) * (s₃.den : Int)) =
            (s₂.num * (s₁.den : Int) * (s₃.den : Int) * o₂.num) * (s₂.den : Int)
          rw [Int.mul_assoc (s₁.den : Int) (s₂.den : Int) (s₃.den : Int),
              Int.mul_comm (s₂.den : Int) (s₃.den : Int),
              ← Int.mul_assoc (s₁.den : Int) (s₃.den : Int) (s₂.den : Int),
              ← Int.mul_assoc (s₂.num * o₂.num) ((s₁.den : Int) * (s₃.den : Int)) (s₂.den : Int),
              Int.mul_assoc s₂.num o₂.num ((s₁.den : Int) * (s₃.den : Int)),
              Int.mul_comm o₂.num ((s₁.den : Int) * (s₃.den : Int)),
              ← Int.mul_assoc s₂.num ((s₁.den : Int) * (s₃.den : Int)) o₂.num,
              ← Int.mul_assoc s₂.num (s₁.den : Int) (s₃.den : Int)]
        rw [hl, hr] at hraw
        exact hraw
      exact int_lt_of_mul_lt_right h2d hp2'
    have h3_sc : (A + B + C) * (o₃.den : Int) < C * o₃.num := by
      have hp3' : ((A + B + C) * (o₃.den : Int)) * (s₃.den : Int) <
          (C * o₃.num) * (s₃.den : Int) := by
        have hraw : ((s₁.num * (s₂.den : Int) + s₂.num * (s₁.den : Int)) * (s₃.den : Int) +
            s₃.num * ((s₁.den : Int) * (s₂.den : Int))) * ((s₃.den : Int) * (o₃.den : Int)) <
            (s₃.num * o₃.num) * (((s₁.den : Int) * (s₂.den : Int)) * (s₃.den : Int)) := hp₃
        rw [htot_eq] at hraw
        have hl : (A + B + C) * ((s₃.den : Int) * (o₃.den : Int)) =
            ((A + B + C) * (o₃.den : Int)) * (s₃.den : Int) := by
          rw [Int.mul_comm (s₃.den : Int) (o₃.den : Int), ← Int.mul_assoc]
        have hr : (s₃.num * o₃.num) * (((s₁.den : Int) * (s₂.den : Int)) * (s₃.den : Int)) =
            (C * o₃.num) * (s₃.den : Int) := by
          change (s₃.num * o₃.num) * (((s₁.den : Int) * (s₂.den : Int)) * (s₃.den : Int)) =
            (s₃.num * (s₁.den : Int) * (s₂.den : Int) * o₃.num) * (s₃.den : Int)
          rw [← Int.mul_assoc (s₃.num * o₃.num) ((s₁.den : Int) * (s₂.den : Int)) (s₃.den : Int),
              Int.mul_assoc s₃.num o₃.num ((s₁.den : Int) * (s₂.den : Int)),
              Int.mul_comm o₃.num ((s₁.den : Int) * (s₂.den : Int)),
              ← Int.mul_assoc s₃.num ((s₁.den : Int) * (s₂.den : Int)) o₃.num,
              ← Int.mul_assoc s₃.num (s₁.den : Int) (s₂.den : Int)]
        rw [hl, hr] at hraw
        exact hraw
      exact int_lt_of_mul_lt_right h3d hp3'
    let S : Int := A + B + C
    have hS : 0 < S := by omega
    have m1 : S * (o₁.den : Int) * (o₂.num * o₃.num) < A * o₁.num * (o₂.num * o₃.num) :=
      int_mul_lt_of_pos_right h1_sc (int_mul_pos ho₂ ho₃)
    have m2 : S * (o₂.den : Int) * (o₁.num * o₃.num) < B * o₂.num * (o₁.num * o₃.num) :=
      int_mul_lt_of_pos_right h2_sc (int_mul_pos ho₁ ho₃)
    have m3 : S * (o₃.den : Int) * (o₁.num * o₂.num) < C * o₃.num * (o₁.num * o₂.num) :=
      int_mul_lt_of_pos_right h3_sc (int_mul_pos ho₁ ho₂)
    have hL : S * ((o₁.den : Int) * o₂.num * o₃.num + (o₂.den : Int) * o₁.num * o₃.num +
                   (o₃.den : Int) * o₁.num * o₂.num) =
        S * (o₁.den : Int) * (o₂.num * o₃.num) +
        S * (o₂.den : Int) * (o₁.num * o₃.num) +
        S * (o₃.den : Int) * (o₁.num * o₂.num) := by
      rw [Int.mul_add, Int.mul_add,
          Int.mul_assoc (o₁.den : Int) o₂.num o₃.num,
          Int.mul_assoc (o₂.den : Int) o₁.num o₃.num,
          Int.mul_assoc (o₃.den : Int) o₁.num o₂.num,
          ← Int.mul_assoc S, ← Int.mul_assoc S, ← Int.mul_assoc S]
    have hR : S * (o₁.num * o₂.num * o₃.num) =
        A * o₁.num * (o₂.num * o₃.num) +
        B * o₂.num * (o₁.num * o₃.num) +
        C * o₃.num * (o₁.num * o₂.num) := by
      change (A + B + C) * (o₁.num * o₂.num * o₃.num) = _
      rw [Int.add_mul, Int.add_mul]
      have r1 : A * (o₁.num * o₂.num * o₃.num) = A * o₁.num * (o₂.num * o₃.num) := by
        rw [Int.mul_assoc o₁.num o₂.num o₃.num, ← Int.mul_assoc A]
      have r2 : B * (o₁.num * o₂.num * o₃.num) = B * o₂.num * (o₁.num * o₃.num) := by
        rw [Int.mul_comm o₁.num o₂.num, Int.mul_assoc o₂.num o₁.num o₃.num, ← Int.mul_assoc B]
      have r3 : C * (o₁.num * o₂.num * o₃.num) = C * o₃.num * (o₁.num * o₂.num) := by
        rw [Int.mul_comm (o₁.num * o₂.num) o₃.num, ← Int.mul_assoc C]
      rw [r1, r2, r3]
    have hsum : ((o₁.den : Int) * o₂.num * o₃.num + (o₂.den : Int) * o₁.num * o₃.num +
                 (o₃.den : Int) * o₁.num * o₂.num) * S < (o₁.num * o₂.num * o₃.num) * S := by
      rw [Int.mul_comm _ S, Int.mul_comm (o₁.num * o₂.num * o₃.num) S, hL, hR]
      omega
    exact int_lt_of_mul_lt_right hS hsum

/-! ## 4. Match Scorelines & Exact Settlement Semantics -/

/-- Complete match scoreline:
    - `homeGoals`, `awayGoals`: regulation-time goals/points (≥ 0)
    - `overtime`: whether overtime/shootout occurred
    - `otHomeWin`: when `overtime = true`, true iff home won OT/shootout -/
structure Scoreline where
  homeGoals : Nat
  awayGoals : Nat
  overtime  : Bool
  otHomeWin : Bool
deriving DecidableEq, Repr

namespace Scoreline

def totalGoals (s : Scoreline) : Int :=
  (s.homeGoals : Int) + (s.awayGoals : Int)

def goalDiff (s : Scoreline) : Int :=
  (s.homeGoals : Int) - (s.awayGoals : Int)

/-- In OT-resolved sports (hockey/basketball 2-way OT winner), tied regulation goes to OT. -/
def validOT (s : Scoreline) : Prop :=
  s.homeGoals = s.awayGoals → s.overtime = true

/-- Home wins final match result (regulation win, or tied regulation + OT win). -/
def homeWinsOT (s : Scoreline) : Bool :=
  if s.awayGoals < s.homeGoals then true
  else if s.homeGoals = s.awayGoals then s.overtime && s.otHomeWin
  else false

/-- Away wins final match result (regulation win, or tied regulation + OT win). -/
def awayWinsOT (s : Scoreline) : Bool :=
  if s.homeGoals < s.awayGoals then true
  else if s.homeGoals = s.awayGoals then s.overtime && !s.otHomeWin
  else false

end Scoreline

/-! ### 4.1 Outcome Payoff Multipliers (Exact Rationals) -/

/-- 1X2 regulation outcome multiplier. -/
inductive Out1X2 | home | draw | away deriving DecidableEq, Repr

def mult1X2 (out : Out1X2) (s : Scoreline) (o : Q) : Q :=
  match out with
  | .home => if s.goalDiff > 0 then o else Q.zero
  | .draw => if s.goalDiff = 0 then o else Q.zero
  | .away => if s.goalDiff < 0 then o else Q.zero

/-- 2-way Moneyline / OT winner outcome multiplier. -/
inductive Side | home | away deriving DecidableEq, Repr

def multMoneylineOT (side : Side) (s : Scoreline) (o : Q) : Q :=
  match side with
  | .home => if s.homeWinsOT = true then o else Q.zero
  | .away => if s.awayWinsOT = true then o else Q.zero

/-- BTTS (Both Teams To Score) outcome multiplier. -/
inductive OutBTTS | yes | no deriving DecidableEq, Repr

def multBTTS (out : OutBTTS) (s : Scoreline) (o : Q) : Q :=
  match out with
  | .yes => if s.homeGoals > 0 ∧ s.awayGoals > 0 then o else Q.zero
  | .no  => if ¬ (s.homeGoals > 0 ∧ s.awayGoals > 0) then o else Q.zero

/-- Double Chance regulation outcome multiplier (`1X`, `X2`, `12`). -/
inductive OutDC | oneX | xTwo | oneTwo deriving DecidableEq, Repr

def multDC (out : OutDC) (s : Scoreline) (o : Q) : Q :=
  match out with
  | .oneX   => if s.goalDiff ≥ 0 then o else Q.zero
  | .xTwo   => if s.goalDiff ≤ 0 then o else Q.zero
  | .oneTwo => if s.goalDiff ≠ 0 then o else Q.zero

/-- Draw No Bet (void/push = `1.0x` on draw in regulation). -/
def multDNB (side : Side) (s : Scoreline) (o : Q) : Q :=
  if s.goalDiff = 0 then Q.one
  else match side with
       | .home => if s.goalDiff > 0 then o else Q.zero
       | .away => if s.goalDiff < 0 then o else Q.zero

/-- European Handicap (3-way) with integer handicap `h : Int` on home team.
    Matches `surebet/arbitrage.py:76` (`_EH`): `d = goalDiff + h`. -/
def multEH (h : Int) (out : Out1X2) (s : Scoreline) (o : Q) : Q :=
  match out with
  | .home => if s.goalDiff + h > 0 then o else Q.zero
  | .draw => if s.goalDiff + h = 0 then o else Q.zero
  | .away => if s.goalDiff + h < 0 then o else Q.zero

/-- Single-part Asian settlement for scaled margin `m : Int` (`m > 0` win, `m = 0` push, `m < 0` loss). -/
def partMultAsian (m : Int) (o : Q) : Q :=
  if m > 0 then o else if m = 0 then Q.one else Q.zero

/-- Single-part strict (European / zero-on-push) settlement: push returns `0`. -/
def partMultStrict (m : Int) (o : Q) : Q :=
  if m > 0 then o else Q.zero

/-- Line represented in exact quarter-units `q : Int` (actual line = `q / 4`).
    - `q % 2 = 0`: whole (`.0`) or half (`.5`) line → single bet at `q`.
    - `q % 2 ≠ 0`: quarter (`.25` or `.75`) line → 50/50 split into `(q - 1)` and `(q + 1)`.
    Notice `4 * state - q` has exact sign of `state - q/4`. -/
def totalsSign (isOver : Bool) (goals c : Int) : Int :=
  match isOver with
  | true  => 4 * goals - c
  | false => c - 4 * goals

def totalsMultAsian (q : Int) (isOver : Bool) (goals : Int) (o : Q) : Q :=
  if q % 2 = 0 then
    partMultAsian (totalsSign isOver goals q) o
  else
    Q.add (Q.half (partMultAsian (totalsSign isOver goals (q - 1)) o))
          (Q.half (partMultAsian (totalsSign isOver goals (q + 1)) o))

/-- Strict full-win-only Totals multiplier (push & half-win both count as `0`, matching `arbitrage.py:55-68`). -/
def totalsMultStrict (q : Int) (isOver : Bool) (goals : Int) (o : Q) : Q :=
  if q % 2 = 0 then
    partMultStrict (totalsSign isOver goals q) o
  else
    if totalsSign isOver goals (q - 1) > 0 ∧ totalsSign isOver goals (q + 1) > 0 then o else Q.zero

def ahSign (side : Side) (diff c : Int) : Int :=
  match side with
  | .home => 4 * diff + c
  | .away => -(4 * diff + c)

/-- Exact Asian Handicap multiplier for home-side line `q / 4` (quarter-units `q : Int`).
    Home wins part `c` iff `4 * diff + c > 0`; away wins part `c` iff `4 * diff + c < 0`. -/
def ahMultAsian (q : Int) (side : Side) (diff : Int) (o : Q) : Q :=
  if q % 2 = 0 then
    partMultAsian (ahSign side diff q) o
  else
    Q.add (Q.half (partMultAsian (ahSign side diff (q - 1)) o))
          (Q.half (partMultAsian (ahSign side diff (q + 1)) o))

/-- Strict full-win-only AH multiplier (matching `arbitrage.py:55-73`). -/
def ahMultStrict (q : Int) (side : Side) (diff : Int) (o : Q) : Q :=
  if q % 2 = 0 then
    partMultStrict (ahSign side diff q) o
  else
    if ahSign side diff (q - 1) > 0 ∧ ahSign side diff (q + 1) > 0 then o else Q.zero

/-- `surebet/arbitrage.py:66-72` exact full-win integer threshold bounds in quarter-units `q`. -/
def maxPartQ (q : Int) : Int := if q % 2 = 0 then q else q + 1
def minPartQ (q : Int) : Int := if q % 2 = 0 then q else q - 1

def totalsOverFullWinLo (q : Int) : Int := maxPartQ q / 4 + 1
def totalsUnderFullWinHi (q : Int) : Int := (minPartQ q - 1) / 4
def ahHomeFullWinLo (q : Int) : Int := (-minPartQ q) / 4 + 1
def ahAwayFullWinHi (q : Int) : Int := (-maxPartQ q - 1) / 4

private theorem partMultAsian_nonneg (m : Int) {o : Q} (ho : o.isNonneg) :
    (partMultAsian m o).isNonneg := by
  unfold partMultAsian
  split
  · exact ho
  · split
    · unfold Q.one Q.ofInt Q.isNonneg; dsimp only; omega
    · unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega

private theorem totalsMultAsian_nonneg (q : Int) (isOver : Bool) (g : Int) {o : Q}
    (ho : o.isNonneg) : (totalsMultAsian q isOver g o).isNonneg := by
  unfold totalsMultAsian
  split
  · exact partMultAsian_nonneg _ ho
  · exact Q.add_nonneg (Q.half_nonneg (partMultAsian_nonneg _ ho))
                       (Q.half_nonneg (partMultAsian_nonneg _ ho))

private theorem ahMultAsian_nonneg (q : Int) (side : Side) (d : Int) {o : Q}
    (ho : o.isNonneg) : (ahMultAsian q side d o).isNonneg := by
  unfold ahMultAsian
  split
  · exact partMultAsian_nonneg _ ho
  · exact Q.add_nonneg (Q.half_nonneg (partMultAsian_nonneg _ ho))
                       (Q.half_nonneg (partMultAsian_nonneg _ ho))

private theorem totalsMultStrict_nonneg (q : Int) (isOver : Bool) (g : Int) {o : Q}
    (ho : o.isNonneg) : (totalsMultStrict q isOver g o).isNonneg := by
  unfold totalsMultStrict partMultStrict
  split
  · split
    · exact ho
    · unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega
  · split
    · exact ho
    · unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega

private theorem ahMultStrict_nonneg (q : Int) (side : Side) (d : Int) {o : Q}
    (ho : o.isNonneg) : (ahMultStrict q side d o).isNonneg := by
  unfold ahMultStrict partMultStrict
  split
  · split
    · exact ho
    · unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega
  · split
    · exact ho
    · unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega

private theorem totals_over_full_win (q g : Int) (o : Q) (hg : totalsOverFullWinLo q ≤ g) :
    totalsMultStrict q true g o = o ∧ Q.eqv (totalsMultAsian q true g o) o := by
  unfold totalsOverFullWinLo maxPartQ at hg
  unfold totalsMultStrict totalsMultAsian partMultStrict partMultAsian totalsSign
  dsimp only
  by_cases heven : q % 2 = 0
  · rw [if_pos heven] at hg
    rw [if_pos heven, if_pos heven]
    have hgt : 4 * g - q > 0 := by omega
    rw [if_pos hgt, if_pos hgt]
    exact ⟨rfl, rfl⟩
  · rw [if_neg heven] at hg
    rw [if_neg heven, if_neg heven]
    have h1 : 4 * g - (q - 1) > 0 := by omega
    have h2 : 4 * g - (q + 1) > 0 := by omega
    rw [if_pos ⟨h1, h2⟩, if_pos h1, if_pos h2]
    exact ⟨rfl, Q.half_add_half_eqv o⟩

private theorem totals_under_full_win (q g : Int) (o : Q) (hg : g ≤ totalsUnderFullWinHi q) :
    totalsMultStrict q false g o = o ∧ Q.eqv (totalsMultAsian q false g o) o := by
  unfold totalsUnderFullWinHi minPartQ at hg
  unfold totalsMultStrict totalsMultAsian partMultStrict partMultAsian totalsSign
  dsimp only
  by_cases heven : q % 2 = 0
  · rw [if_pos heven] at hg
    rw [if_pos heven, if_pos heven]
    have hgt : q - 4 * g > 0 := by omega
    rw [if_pos hgt, if_pos hgt]
    exact ⟨rfl, rfl⟩
  · rw [if_neg heven] at hg
    rw [if_neg heven, if_neg heven]
    have h1 : (q - 1) - 4 * g > 0 := by omega
    have h2 : (q + 1) - 4 * g > 0 := by omega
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

private theorem isNonneg_of_isPos {x : Q} (hx : x.isPos) : x.isNonneg := by
  unfold Q.isPos Q.isNonneg at *; omega

private theorem lt_of_lt_eqv {x y z : Q} (hxy : Q.lt x y) (hyz : Q.eqv y z) : Q.lt x z :=
  Q.lt_of_lt_of_le hxy (Q.le_of_eqv hyz)

private theorem mul_eqv_right {s a b : Q} (hab : Q.eqv a b) : Q.eqv (Q.mul s a) (Q.mul s b) := by
  unfold Q.eqv Q.mul at *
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

/-! ## 5. Partition Completeness & Soundness Theorems (All Supported Pairings) -/

/-- Theorem 3: 3-way 1X2 (`home`, `draw`, `away`) covers 100% of scorelines with
    strictly positive net profit when `1/o₁ + 1/o₂ + 1/o₃ < 1`. -/
theorem partition_1x2_complete (o₁ o₂ o₃ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (h₃ : o₃.isValidOdds)
    (harb : arbCond3 o₁ o₂ o₃) :
    let s₁ := eqStake3_1 o₁ o₂ o₃
    let s₂ := eqStake3_2 o₁ o₂ o₃
    let s₃ := eqStake3_3 o₁ o₂ o₃
    let tot := Q.add (Q.add s₁ s₂) s₃
    ∀ s : Scoreline,
      let pay := Q.add (Q.add (Q.mul s₁ (mult1X2 .home s o₁))
                              (Q.mul s₂ (mult1X2 .draw s o₂)))
                       (Q.mul s₃ (mult1X2 .away s o₃))
      Q.lt tot pay := by
  intro s₁ s₂ s₃ tot s
  have ⟨hs₁, hs₂, hs₃, hp₁, hp₂, hp₃⟩ := eqStake3_payouts h₁ h₂ h₃ harb
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have ho₃ : o₃.isNonneg := by have := Q.validOdds_pos h₃; unfold Q.isNonneg; omega
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos hs₁
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos hs₂
  have hs₃n : s₃.isNonneg := isNonneg_of_isPos hs₃
  have hnn1 : (Q.mul s₁ (mult1X2 .home s o₁)).isNonneg := by
    unfold mult1X2; dsimp only; split
    · exact Q.mul_nonneg hs₁n ho₁
    · exact Q.mul_nonneg hs₁n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  have hnn2 : (Q.mul s₂ (mult1X2 .draw s o₂)).isNonneg := by
    unfold mult1X2; dsimp only; split
    · exact Q.mul_nonneg hs₂n ho₂
    · exact Q.mul_nonneg hs₂n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  have hnn3 : (Q.mul s₃ (mult1X2 .away s o₃)).isNonneg := by
    unfold mult1X2; dsimp only; split
    · exact Q.mul_nonneg hs₃n ho₃
    · exact Q.mul_nonneg hs₃n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  by_cases hgt : s.goalDiff > 0
  · have hwin : mult1X2 .home s o₁ = o₁ := by unfold mult1X2; exact if_pos hgt
    dsimp only; rw [hwin]
    exact Q.lt_of_lt_of_le (Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right hnn2))
                           (Q.add_nonneg_le_right hnn3)
  · by_cases heq : s.goalDiff = 0
    · have hwin : mult1X2 .draw s o₂ = o₂ := by unfold mult1X2; exact if_pos heq
      dsimp only; rw [hwin]
      exact Q.lt_of_lt_of_le (Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left hnn1))
                             (Q.add_nonneg_le_right hnn3)
    · have hlt : s.goalDiff < 0 := by omega
      have hwin : mult1X2 .away s o₃ = o₃ := by unfold mult1X2; exact if_pos hlt
      dsimp only; rw [hwin]
      exact Q.lt_of_lt_of_le hp₃ (Q.add_nonneg_le_left (Q.add_nonneg hnn1 hnn2))

/-- Theorem 4: 2-way Moneyline / OT winner covers 100% of OT-resolved scorelines (`s.validOT`)
    with strictly positive net profit when `1/o₁ + 1/o₂ < 1`. -/
theorem partition_moneyline_ot_complete (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline, s.validOT →
      let pay := Q.add (Q.mul s₁ (multMoneylineOT .home s o₁))
                       (Q.mul s₂ (multMoneylineOT .away s o₂))
      Q.lt tot pay := by
  intro s₁ s₂ tot s hvalid
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos (eqStake2_1_pos h₂)
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have hnn1 : (Q.mul s₁ (multMoneylineOT .home s o₁)).isNonneg := by
    unfold multMoneylineOT; dsimp only; split
    · exact Q.mul_nonneg hs₁n ho₁
    · exact Q.mul_nonneg hs₁n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  have hnn2 : (Q.mul s₂ (multMoneylineOT .away s o₂)).isNonneg := by
    unfold multMoneylineOT; dsimp only; split
    · exact Q.mul_nonneg hs₂n ho₂
    · exact Q.mul_nonneg hs₂n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  by_cases hwin : s.homeWinsOT = true
  · have hm : multMoneylineOT .home s o₁ = o₁ := by unfold multMoneylineOT; exact if_pos hwin
    dsimp only; rw [hm]
    exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right hnn2)
  · have haw : s.awayWinsOT = true := by
      unfold Scoreline.homeWinsOT Scoreline.awayWinsOT Scoreline.validOT at *
      cases s with
      | mk hg ag ot otw =>
        dsimp only at *
        by_cases hgt : ag < hg
        · rw [if_pos hgt] at hwin
          exact False.elim (hwin rfl)
        · by_cases hlt : hg < ag
          · exact if_pos hlt
          · have heq : hg = ag := by omega
            have hot : ot = true := hvalid heq
            rw [if_neg hgt, if_pos heq, hot] at hwin
            rw [if_neg hlt, if_pos heq, hot]
            cases otw
            · rfl
            · exact False.elim (hwin rfl)
    have hm : multMoneylineOT .away s o₂ = o₂ := by unfold multMoneylineOT; exact if_pos haw
    dsimp only; rw [hm]
    exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left hnn1)

/-- Theorem 5: BTTS (`yes` / `no`) covers 100% of scorelines with strictly positive net profit. -/
theorem partition_btts_complete (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      let pay := Q.add (Q.mul s₁ (multBTTS .yes s o₁))
                       (Q.mul s₂ (multBTTS .no s o₂))
      Q.lt tot pay := by
  intro s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos (eqStake2_1_pos h₂)
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have hnn1 : (Q.mul s₁ (multBTTS .yes s o₁)).isNonneg := by
    unfold multBTTS; dsimp only; split
    · exact Q.mul_nonneg hs₁n ho₁
    · exact Q.mul_nonneg hs₁n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  have hnn2 : (Q.mul s₂ (multBTTS .no s o₂)).isNonneg := by
    unfold multBTTS; dsimp only; split
    · exact Q.mul_nonneg hs₂n ho₂
    · exact Q.mul_nonneg hs₂n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  by_cases hb : s.homeGoals > 0 ∧ s.awayGoals > 0
  · have hm : multBTTS .yes s o₁ = o₁ := by unfold multBTTS; exact if_pos hb
    dsimp only; rw [hm]
    exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right hnn2)
  · have hm : multBTTS .no s o₂ = o₂ := by unfold multBTTS; exact if_pos hb
    dsimp only; rw [hm]
    exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left hnn1)

/-- Theorem 6: 3-way European Handicap (`eh_h`: `home`, `draw`, `away`) for ANY integer `h : Int`
    covers 100% of scorelines with strictly positive net profit when `1/o₁ + 1/o₂ + 1/o₃ < 1`. -/
theorem partition_eh_complete (h : Int) (o₁ o₂ o₃ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (h₃ : o₃.isValidOdds)
    (harb : arbCond3 o₁ o₂ o₃) :
    let s₁ := eqStake3_1 o₁ o₂ o₃
    let s₂ := eqStake3_2 o₁ o₂ o₃
    let s₃ := eqStake3_3 o₁ o₂ o₃
    let tot := Q.add (Q.add s₁ s₂) s₃
    ∀ s : Scoreline,
      let pay := Q.add (Q.add (Q.mul s₁ (multEH h .home s o₁))
                              (Q.mul s₂ (multEH h .draw s o₂)))
                       (Q.mul s₃ (multEH h .away s o₃))
      Q.lt tot pay := by
  intro s₁ s₂ s₃ tot s
  have ⟨hs₁, hs₂, hs₃, hp₁, hp₂, hp₃⟩ := eqStake3_payouts h₁ h₂ h₃ harb
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have ho₃ : o₃.isNonneg := by have := Q.validOdds_pos h₃; unfold Q.isNonneg; omega
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos hs₁
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos hs₂
  have hs₃n : s₃.isNonneg := isNonneg_of_isPos hs₃
  have hnn1 : (Q.mul s₁ (multEH h .home s o₁)).isNonneg := by
    unfold multEH; dsimp only; split
    · exact Q.mul_nonneg hs₁n ho₁
    · exact Q.mul_nonneg hs₁n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  have hnn2 : (Q.mul s₂ (multEH h .draw s o₂)).isNonneg := by
    unfold multEH; dsimp only; split
    · exact Q.mul_nonneg hs₂n ho₂
    · exact Q.mul_nonneg hs₂n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  have hnn3 : (Q.mul s₃ (multEH h .away s o₃)).isNonneg := by
    unfold multEH; dsimp only; split
    · exact Q.mul_nonneg hs₃n ho₃
    · exact Q.mul_nonneg hs₃n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  by_cases hgt : s.goalDiff + h > 0
  · have hwin : multEH h .home s o₁ = o₁ := by unfold multEH; exact if_pos hgt
    dsimp only; rw [hwin]
    exact Q.lt_of_lt_of_le (Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right hnn2))
                           (Q.add_nonneg_le_right hnn3)
  · by_cases heq : s.goalDiff + h = 0
    · have hwin : multEH h .draw s o₂ = o₂ := by unfold multEH; exact if_pos heq
      dsimp only; rw [hwin]
      exact Q.lt_of_lt_of_le (Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left hnn1))
                             (Q.add_nonneg_le_right hnn3)
    · have hlt : s.goalDiff + h < 0 := by omega
      have hwin : multEH h .away s o₃ = o₃ := by unfold multEH; exact if_pos hlt
      dsimp only; rw [hwin]
      exact Q.lt_of_lt_of_le hp₃ (Q.add_nonneg_le_left (Q.add_nonneg hnn1 hnn2))

/-- Theorem 7: Half-line Totals O/U (`q = 4*k + 2`, i.e., `k + 0.5`) has ZERO pushes
    and covers 100% of scorelines with strictly positive net profit under both Asian and strict settlement. -/
theorem partition_totals_half_complete (k : Int) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let q := 4 * k + 2
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultAsian q true s.totalGoals o₁))
                      (Q.mul s₂ (totalsMultAsian q false s.totalGoals o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultStrict q true s.totalGoals o₁))
                      (Q.mul s₂ (totalsMultStrict q false s.totalGoals o₂))) := by
  intro q s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos (eqStake2_1_pos h₂)
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have hlo : totalsOverFullWinLo q = k + 1 := by
    unfold totalsOverFullWinLo maxPartQ; dsimp only [q]
    have hev : (4 * k + 2) % 2 = 0 := by omega
    rw [if_pos hev]; omega
  have hhi : totalsUnderFullWinHi q = k := by
    unfold totalsUnderFullWinHi minPartQ; dsimp only [q]
    have hev : (4 * k + 2) % 2 = 0 := by omega
    rw [if_pos hev]; omega
  by_cases hg : k + 1 ≤ s.totalGoals
  · have ⟨hst, has⟩ := totals_over_full_win q s.totalGoals o₁ (by omega)
    constructor
    · exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₁ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (totalsMultAsian_nonneg _ _ _ ho₂)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (totalsMultStrict_nonneg _ _ _ ho₂)))
  · have hle : s.totalGoals ≤ totalsUnderFullWinHi q := by omega
    have ⟨hst, has⟩ := totals_under_full_win q s.totalGoals o₂ hle
    constructor
    · exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₂ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (totalsMultAsian_nonneg _ _ _ ho₁)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (totalsMultStrict_nonneg _ _ _ ho₁)))

/-- Theorem 8: Half-line Asian Handicap (`q = 4*k + 2`, i.e., `k + 0.5`) has ZERO pushes
    and covers 100% of scorelines with strictly positive net profit under both Asian and strict settlement. -/
theorem partition_ah_half_complete (k : Int) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let q := 4 * k + 2
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      Q.lt tot (Q.add (Q.mul s₁ (ahMultAsian q .home s.goalDiff o₁))
                      (Q.mul s₂ (ahMultAsian q .away s.goalDiff o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (ahMultStrict q .home s.goalDiff o₁))
                      (Q.mul s₂ (ahMultStrict q .away s.goalDiff o₂))) := by
  intro q s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos (eqStake2_1_pos h₂)
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have hlo : ahHomeFullWinLo q = -k := by
    unfold ahHomeFullWinLo minPartQ; dsimp only [q]
    have hev : (4 * k + 2) % 2 = 0 := by omega
    rw [if_pos hev]; omega
  have hhi : ahAwayFullWinHi q = -k - 1 := by
    unfold ahAwayFullWinHi maxPartQ; dsimp only [q]
    have hev : (4 * k + 2) % 2 = 0 := by omega
    rw [if_pos hev]; omega
  by_cases hd : -k ≤ s.goalDiff
  · have ⟨hst, has⟩ := ah_home_full_win q s.goalDiff o₁ (by omega)
    constructor
    · exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₁ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (ahMultAsian_nonneg _ _ _ ho₂)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (ahMultStrict_nonneg _ _ _ ho₂)))
  · have hle : s.goalDiff ≤ ahAwayFullWinHi q := by omega
    have ⟨hst, has⟩ := ah_away_full_win q s.goalDiff o₂ hle
    constructor
    · exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₂ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (ahMultAsian_nonneg _ _ _ ho₁)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (ahMultStrict_nonneg _ _ _ ho₁)))

/-- Theorem 9: Cross-line Totals pair (`over` at `q₁`, `under` at `q₂` — covering `.0` push,
    `.25`/`.75` split-quarter, and `.5` half lines!) satisfying `arbitrage.py:702`
    (`totalsOverFullWinLo q₁ ≤ totalsUnderFullWinHi q₂ + 1`) guarantees strictly positive
    net profit across 100% of scorelines under BOTH Asian AND strict (push=0) settlement. -/
theorem partition_totals_line_pair_sound (q₁ q₂ : Int) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂)
    (hcover : totalsOverFullWinLo q₁ ≤ totalsUnderFullWinHi q₂ + 1) :
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultAsian q₁ true s.totalGoals o₁))
                      (Q.mul s₂ (totalsMultAsian q₂ false s.totalGoals o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (totalsMultStrict q₁ true s.totalGoals o₁))
                      (Q.mul s₂ (totalsMultStrict q₂ false s.totalGoals o₂))) := by
  intro s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos (eqStake2_1_pos h₂)
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  by_cases hg : totalsOverFullWinLo q₁ ≤ s.totalGoals
  · have ⟨hst, has⟩ := totals_over_full_win q₁ s.totalGoals o₁ hg
    constructor
    · exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₁ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (totalsMultAsian_nonneg _ _ _ ho₂)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (totalsMultStrict_nonneg _ _ _ ho₂)))
  · have hle : s.totalGoals ≤ totalsUnderFullWinHi q₂ := by omega
    have ⟨hst, has⟩ := totals_under_full_win q₂ s.totalGoals o₂ hle
    constructor
    · exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₂ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (totalsMultAsian_nonneg _ _ _ ho₁)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (totalsMultStrict_nonneg _ _ _ ho₁)))

/-- Theorem 10: Cross-line Asian Handicap pair (`home` at `q₁`, `away` at `q₂` — covering `.0` push,
    `.25`/`.75` split-quarter, and `.5` half lines!) satisfying `arbitrage.py:702`
    (`ahHomeFullWinLo q₁ ≤ ahAwayFullWinHi q₂ + 1`) guarantees strictly positive net profit
    across 100% of scorelines under BOTH Asian AND strict (push=0) settlement. -/
theorem partition_ah_line_pair_sound (q₁ q₂ : Int) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂)
    (hcover : ahHomeFullWinLo q₁ ≤ ahAwayFullWinHi q₂ + 1) :
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      Q.lt tot (Q.add (Q.mul s₁ (ahMultAsian q₁ .home s.goalDiff o₁))
                      (Q.mul s₂ (ahMultAsian q₂ .away s.goalDiff o₂))) ∧
      Q.lt tot (Q.add (Q.mul s₁ (ahMultStrict q₁ .home s.goalDiff o₁))
                      (Q.mul s₂ (ahMultStrict q₂ .away s.goalDiff o₂))) := by
  intro s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos (eqStake2_1_pos h₂)
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  by_cases hd : ahHomeFullWinLo q₁ ≤ s.goalDiff
  · have ⟨hst, has⟩ := ah_home_full_win q₁ s.goalDiff o₁ hd
    constructor
    · exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₁ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (ahMultAsian_nonneg _ _ _ ho₂)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (ahMultStrict_nonneg _ _ _ ho₂)))
  · have hle : s.goalDiff ≤ ahAwayFullWinHi q₂ := by omega
    have ⟨hst, has⟩ := ah_away_full_win q₂ s.goalDiff o₂ hle
    constructor
    · exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₂ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (ahMultAsian_nonneg _ _ _ ho₁)))
    · rw [hst]
      exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (ahMultStrict_nonneg _ _ _ ho₁)))

/-- Theorem 11: DNB (`home`, void-on-draw) vs opposite Double Chance (`X2`) covers 100%
    of scorelines with strictly positive net profit, and receives a strict bonus (`+s₁` refund)
    on regulation draw (`arbitrage.py:512, 916-925`). -/
theorem partition_dnb_home_vs_dc_complete (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      let pay := Q.add (Q.mul s₁ (multDNB .home s o₁))
                       (Q.mul s₂ (multDC .xTwo s o₂))
      Q.lt tot pay ∧ (s.goalDiff = 0 → Q.lt (Q.mul s₂ o₂) pay) := by
  intro s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁p : s₁.isPos := eqStake2_1_pos h₂
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos hs₁p
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have hnn1 : (Q.mul s₁ (multDNB .home s o₁)).isNonneg := by
    unfold multDNB; dsimp only; split
    · exact Q.mul_nonneg hs₁n (by unfold Q.one Q.ofInt Q.isNonneg; dsimp only; omega)
    · split
      · exact Q.mul_nonneg hs₁n ho₁
      · exact Q.mul_nonneg hs₁n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  have hnn2 : (Q.mul s₂ (multDC .xTwo s o₂)).isNonneg := by
    unfold multDC; dsimp only; split
    · exact Q.mul_nonneg hs₂n ho₂
    · exact Q.mul_nonneg hs₂n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  constructor
  · by_cases hgt : s.goalDiff > 0
    · have hne : s.goalDiff ≠ 0 := by omega
      have hm : multDNB .home s o₁ = o₁ := by unfold multDNB; dsimp only; rw [if_neg hne, if_pos hgt]
      rw [hm]
      exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right hnn2)
    · have hle : s.goalDiff ≤ 0 := by omega
      have hm : multDC .xTwo s o₂ = o₂ := by unfold multDC; dsimp only; exact if_pos hle
      rw [hm]
      exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left hnn1)
  · intro hdraw
    have hm1 : multDNB .home s o₁ = Q.one := by unfold multDNB; dsimp only; exact if_pos hdraw
    have hm2 : multDC .xTwo s o₂ = o₂ := by unfold multDC; dsimp only; exact if_pos (by omega : s.goalDiff ≤ 0)
    rw [hm1, hm2]
    have hpos : (Q.mul s₁ Q.one).isPos := Q.mul_pos hs₁p (by unfold Q.one Q.ofInt Q.isPos; dsimp only; omega)
    exact Q.add_pos_lt_left hpos

/-- Theorem 12: Mirrored DNB (`away`, void-on-draw) vs Double Chance (`1X`) covers 100%
    of scorelines with strictly positive net profit and draw refund bonus. -/
theorem partition_dnb_away_vs_dc_complete (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      let pay := Q.add (Q.mul s₁ (multDNB .away s o₁))
                       (Q.mul s₂ (multDC .oneX s o₂))
      Q.lt tot pay ∧ (s.goalDiff = 0 → Q.lt (Q.mul s₂ o₂) pay) := by
  intro s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁p : s₁.isPos := eqStake2_1_pos h₂
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos hs₁p
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have hnn1 : (Q.mul s₁ (multDNB .away s o₁)).isNonneg := by
    unfold multDNB; dsimp only; split
    · exact Q.mul_nonneg hs₁n (by unfold Q.one Q.ofInt Q.isNonneg; dsimp only; omega)
    · split
      · exact Q.mul_nonneg hs₁n ho₁
      · exact Q.mul_nonneg hs₁n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  have hnn2 : (Q.mul s₂ (multDC .oneX s o₂)).isNonneg := by
    unfold multDC; dsimp only; split
    · exact Q.mul_nonneg hs₂n ho₂
    · exact Q.mul_nonneg hs₂n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  constructor
  · by_cases hlt : s.goalDiff < 0
    · have hne : s.goalDiff ≠ 0 := by omega
      have hm : multDNB .away s o₁ = o₁ := by unfold multDNB; dsimp only; rw [if_neg hne, if_pos hlt]
      rw [hm]
      exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right hnn2)
    · have hge : s.goalDiff ≥ 0 := by omega
      have hm : multDC .oneX s o₂ = o₂ := by unfold multDC; dsimp only; exact if_pos hge
      rw [hm]
      exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left hnn1)
  · intro hdraw
    have hm1 : multDNB .away s o₁ = Q.one := by unfold multDNB; dsimp only; exact if_pos hdraw
    have hm2 : multDC .oneX s o₂ = o₂ := by unfold multDC; dsimp only; exact if_pos (by omega : s.goalDiff ≥ 0)
    rw [hm1, hm2]
    have hpos : (Q.mul s₁ Q.one).isPos := Q.mul_pos hs₁p (by unfold Q.one Q.ofInt Q.isPos; dsimp only; omega)
    exact Q.add_pos_lt_left hpos

/-- Theorem 13: Hockey `crossot_home` (OT-inclusive `h2h home` + regulation `dc X2`)
    covers 100% of scorelines with strictly positive net profit, and wins BOTH legs
    when regulation draws and home wins OT (`arbitrage.py:235-250, 508, 903-913`). -/
theorem partition_crossot_home_complete (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      let pay := Q.add (Q.mul s₁ (multMoneylineOT .home s o₁))
                       (Q.mul s₂ (multDC .xTwo s o₂))
      Q.lt tot pay ∧
      (s.goalDiff = 0 ∧ s.overtime = true ∧ s.otHomeWin = true →
        pay = Q.add (Q.mul s₁ o₁) (Q.mul s₂ o₂)) := by
  intro s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos (eqStake2_1_pos h₂)
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have hnn1 : (Q.mul s₁ (multMoneylineOT .home s o₁)).isNonneg := by
    unfold multMoneylineOT; dsimp only; split
    · exact Q.mul_nonneg hs₁n ho₁
    · exact Q.mul_nonneg hs₁n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  have hnn2 : (Q.mul s₂ (multDC .xTwo s o₂)).isNonneg := by
    unfold multDC; dsimp only; split
    · exact Q.mul_nonneg hs₂n ho₂
    · exact Q.mul_nonneg hs₂n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  constructor
  · by_cases hgt : s.goalDiff > 0
    · have hml : s.homeWinsOT = true := by
        unfold Scoreline.homeWinsOT Scoreline.goalDiff at *
        exact if_pos (by omega : s.awayGoals < s.homeGoals)
      have hm : multMoneylineOT .home s o₁ = o₁ := by unfold multMoneylineOT; exact if_pos hml
      rw [hm]
      exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right hnn2)
    · have hle : s.goalDiff ≤ 0 := by omega
      have hm : multDC .xTwo s o₂ = o₂ := by unfold multDC; exact if_pos hle
      rw [hm]
      exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left hnn1)
  · intro h
    have ⟨hdraw, hot, hotw⟩ := h
    have hml : s.homeWinsOT = true := by
      unfold Scoreline.homeWinsOT Scoreline.goalDiff at *
      rw [if_neg (by omega : ¬ (s.awayGoals < s.homeGoals)),
          if_pos (by omega : s.homeGoals = s.awayGoals), hot, hotw]
      rfl
    have hm1 : multMoneylineOT .home s o₁ = o₁ := by unfold multMoneylineOT; exact if_pos hml
    have hm2 : multDC .xTwo s o₂ = o₂ := by unfold multDC; exact if_pos (by omega : s.goalDiff ≤ 0)
    rw [hm1, hm2]

/-- Theorem 14: Mirrored hockey `crossot_away` (OT-inclusive `h2h away` + regulation `dc 1X`)
    covers 100% of scorelines with strictly positive net profit and OT double-win bonus. -/
theorem partition_crossot_away_complete (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      let pay := Q.add (Q.mul s₁ (multMoneylineOT .away s o₁))
                       (Q.mul s₂ (multDC .oneX s o₂))
      Q.lt tot pay ∧
      (s.goalDiff = 0 ∧ s.overtime = true ∧ s.otHomeWin = false →
        pay = Q.add (Q.mul s₁ o₁) (Q.mul s₂ o₂)) := by
  intro s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos (eqStake2_1_pos h₂)
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have hnn1 : (Q.mul s₁ (multMoneylineOT .away s o₁)).isNonneg := by
    unfold multMoneylineOT; dsimp only; split
    · exact Q.mul_nonneg hs₁n ho₁
    · exact Q.mul_nonneg hs₁n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  have hnn2 : (Q.mul s₂ (multDC .oneX s o₂)).isNonneg := by
    unfold multDC; dsimp only; split
    · exact Q.mul_nonneg hs₂n ho₂
    · exact Q.mul_nonneg hs₂n (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
  constructor
  · by_cases hlt : s.goalDiff < 0
    · have hml : s.awayWinsOT = true := by
        unfold Scoreline.awayWinsOT Scoreline.goalDiff at *
        exact if_pos (by omega : s.homeGoals < s.awayGoals)
      have hm : multMoneylineOT .away s o₁ = o₁ := by unfold multMoneylineOT; exact if_pos hml
      rw [hm]
      exact Q.lt_of_lt_of_le hp₁ (Q.add_nonneg_le_right hnn2)
    · have hge : s.goalDiff ≥ 0 := by omega
      have hm : multDC .oneX s o₂ = o₂ := by unfold multDC; exact if_pos hge
      rw [hm]
      exact Q.lt_of_lt_of_le hp₂ (Q.add_nonneg_le_left hnn1)
  · intro h
    have ⟨hdraw, hot, hotw⟩ := h
    have hml : s.awayWinsOT = true := by
      unfold Scoreline.awayWinsOT Scoreline.goalDiff at *
      rw [if_neg (by omega : ¬ (s.homeGoals < s.awayGoals)),
          if_pos (by omega : s.homeGoals = s.awayGoals), hot, hotw]
      rfl
    have hm1 : multMoneylineOT .away s o₁ = o₁ := by unfold multMoneylineOT; exact if_pos hml
    have hm2 : multDC .oneX s o₂ = o₂ := by unfold multDC; exact if_pos (by omega : s.goalDiff ≥ 0)
    rw [hm1, hm2]

/-- Theorem 15: Same integer push line (`totals k.0` over + under) under symmetric Asian push:
    at `goals = k` both legs push for exact break-even (`payout = total`, net profit `= 0`),
    while at `goals ≠ k` net profit is strictly positive (`> 0`). This justifies why
    `arbitrage.py:43` excludes integer lines from single-market strict-profit pairing. -/
theorem partition_totals_whole_push_same_line (k : Int) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let q := 4 * k
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      let pay := Q.add (Q.mul s₁ (totalsMultAsian q true s.totalGoals o₁))
                       (Q.mul s₂ (totalsMultAsian q false s.totalGoals o₂))
      (s.totalGoals = k → Q.eqv pay tot) ∧
      (s.totalGoals ≠ k → Q.lt tot pay) := by
  intro q s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos (eqStake2_1_pos h₂)
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have hev : (4 * k) % 2 = 0 := by omega
  constructor
  · intro heq
    have hm1 : totalsMultAsian q true s.totalGoals o₁ = Q.one := by
      dsimp only [q]; unfold totalsMultAsian partMultAsian totalsSign; dsimp only
      rw [if_pos hev, if_neg (by omega : ¬ (4 * s.totalGoals - 4 * k > 0)),
          if_pos (by omega : 4 * s.totalGoals - 4 * k = 0)]
    have hm2 : totalsMultAsian q false s.totalGoals o₂ = Q.one := by
      dsimp only [q]; unfold totalsMultAsian partMultAsian totalsSign; dsimp only
      rw [if_pos hev, if_neg (by omega : ¬ (4 * k - 4 * s.totalGoals > 0)),
          if_pos (by omega : 4 * k - 4 * s.totalGoals = 0)]
    dsimp only [tot, s₁, s₂]; rw [hm1, hm2]
    unfold Q.eqv Q.add Q.mul Q.one eqStake2_1 eqStake2_2 Q.ofInt
    change (((o₁.den : Int) * o₂.num * 1) * 1 + ((o₂.den : Int) * o₁.num * 1) * 1) * 1 =
      ((o₁.den : Int) * o₂.num * 1 + (o₂.den : Int) * o₁.num * 1) * 1
    simp only [Int.mul_one]
  · intro hne
    by_cases hgt : s.totalGoals > k
    · have hlo : totalsOverFullWinLo q ≤ s.totalGoals := by
        unfold totalsOverFullWinLo maxPartQ; dsimp only [q]; rw [if_pos hev]; omega
      have ⟨_, has⟩ := totals_over_full_win q s.totalGoals o₁ hlo
      exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₁ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (totalsMultAsian_nonneg _ _ _ ho₂)))
    · have hhi : s.totalGoals ≤ totalsUnderFullWinHi q := by
        unfold totalsUnderFullWinHi minPartQ; dsimp only [q]; rw [if_pos hev]; omega
      have ⟨_, has⟩ := totals_under_full_win q s.totalGoals o₂ hhi
      exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₂ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (totalsMultAsian_nonneg _ _ _ ho₁)))

/-- Theorem 16: Same integer push line (`ah k.0` home + away) under symmetric Asian push:
    at `goalDiff = -k` both legs push for exact break-even (`payout = total`), and
    at `goalDiff ≠ -k` net profit is strictly positive (`> 0`). -/
theorem partition_ah_whole_push_same_line (k : Int) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let q := 4 * k
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      let pay := Q.add (Q.mul s₁ (ahMultAsian q .home s.goalDiff o₁))
                       (Q.mul s₂ (ahMultAsian q .away s.goalDiff o₂))
      (s.goalDiff = -k → Q.eqv pay tot) ∧
      (s.goalDiff ≠ -k → Q.lt tot pay) := by
  intro q s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos (eqStake2_1_pos h₂)
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have hev : (4 * k) % 2 = 0 := by omega
  constructor
  · intro heq
    have hm1 : ahMultAsian q .home s.goalDiff o₁ = Q.one := by
      dsimp only [q]; unfold ahMultAsian partMultAsian ahSign; dsimp only
      rw [if_pos hev, if_neg (by omega : ¬ (4 * s.goalDiff + 4 * k > 0)),
          if_pos (by omega : 4 * s.goalDiff + 4 * k = 0)]
    have hm2 : ahMultAsian q .away s.goalDiff o₂ = Q.one := by
      dsimp only [q]; unfold ahMultAsian partMultAsian ahSign; dsimp only
      rw [if_pos hev, if_neg (by omega : ¬ (-(4 * s.goalDiff + 4 * k) > 0)),
          if_pos (by omega : -(4 * s.goalDiff + 4 * k) = 0)]
    dsimp only [tot, s₁, s₂]; rw [hm1, hm2]
    unfold Q.eqv Q.add Q.mul Q.one eqStake2_1 eqStake2_2 Q.ofInt
    change (((o₁.den : Int) * o₂.num * 1) * 1 + ((o₂.den : Int) * o₁.num * 1) * 1) * 1 =
      ((o₁.den : Int) * o₂.num * 1 + (o₂.den : Int) * o₁.num * 1) * 1
    simp only [Int.mul_one]
  · intro hne
    by_cases hgt : s.goalDiff > -k
    · have hlo : ahHomeFullWinLo q ≤ s.goalDiff := by
        unfold ahHomeFullWinLo minPartQ; dsimp only [q]; rw [if_pos hev]; omega
      have ⟨_, has⟩ := ah_home_full_win q s.goalDiff o₁ hlo
      exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₁ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (ahMultAsian_nonneg _ _ _ ho₂)))
    · have hhi : s.goalDiff ≤ ahAwayFullWinHi q := by
        unfold ahAwayFullWinHi maxPartQ; dsimp only [q]; rw [if_pos hev]; omega
      have ⟨_, has⟩ := ah_away_full_win q s.goalDiff o₂ hhi
      exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₂ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (ahMultAsian_nonneg _ _ _ ho₁)))

/-- Theorem 17: Same split-quarter AH line (`q = 4*k + 1`, i.e., `k + 0.25`) under symmetric Asian
    settlement yields strictly positive net profit in EVERY scoreline when `1/o₁ + 1/o₂ < 1`.
    At the split boundary `goalDiff = -k`: home gets half-win `(1 + o₁)/2` while away gets
    half-refund `1/2`, so `payout = (s₁*o₁ + s₁ + s₂)/2 > (s₁+s₂ + s₁+s₂)/2 = s₁ + s₂`. -/
theorem partition_ah_quarter_same_line_asian (k : Int) (o₁ o₂ : Q)
    (h₁ : o₁.isValidOdds) (h₂ : o₂.isValidOdds) (harb : arbCond2 o₁ o₂) :
    let q := 4 * k + 1
    let s₁ := eqStake2_1 o₁ o₂
    let s₂ := eqStake2_2 o₁ o₂
    let tot := Q.add s₁ s₂
    ∀ s : Scoreline,
      Q.lt tot (Q.add (Q.mul s₁ (ahMultAsian q .home s.goalDiff o₁))
                      (Q.mul s₂ (ahMultAsian q .away s.goalDiff o₂))) := by
  intro q s₁ s₂ tot s
  have hp₁ := eqStake2_payout1_gt_total harb
  have hp₂ := eqStake2_payout2_gt_total harb
  have hs₁n : s₁.isNonneg := isNonneg_of_isPos (eqStake2_1_pos h₂)
  have hs₂n : s₂.isNonneg := isNonneg_of_isPos (eqStake2_2_pos h₁)
  have ho₁ : o₁.isNonneg := by have := Q.validOdds_pos h₁; unfold Q.isNonneg; omega
  have ho₂ : o₂.isNonneg := by have := Q.validOdds_pos h₂; unfold Q.isNonneg; omega
  have hodd : ¬ ((4 * k + 1) % 2 = 0) := by omega
  by_cases hgt : s.goalDiff > -k
  · have hlo : ahHomeFullWinLo q ≤ s.goalDiff := by
      unfold ahHomeFullWinLo minPartQ; dsimp only [q]; rw [if_neg hodd]; omega
    have ⟨_, has⟩ := ah_home_full_win q s.goalDiff o₁ hlo
    exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₁ (Q.eqv_symm (mul_eqv_right has)))
                           (Q.add_nonneg_le_right (Q.mul_nonneg hs₂n (ahMultAsian_nonneg _ _ _ ho₂)))
  · by_cases hlt : s.goalDiff < -k
    · have hhi : s.goalDiff ≤ ahAwayFullWinHi q := by
        unfold ahAwayFullWinHi maxPartQ; dsimp only [q]; rw [if_neg hodd]; omega
      have ⟨_, has⟩ := ah_away_full_win q s.goalDiff o₂ hhi
      exact Q.lt_of_lt_of_le (lt_of_lt_eqv hp₂ (Q.eqv_symm (mul_eqv_right has)))
                             (Q.add_nonneg_le_left (Q.mul_nonneg hs₁n (ahMultAsian_nonneg _ _ _ ho₁)))
    · have heq : s.goalDiff = -k := by omega
      have hm1 : ahMultAsian q .home s.goalDiff o₁ = Q.add (Q.half Q.one) (Q.half o₁) := by
        dsimp only [q]; unfold ahMultAsian partMultAsian ahSign; dsimp only
        rw [if_neg hodd,
            if_neg (by omega : ¬ (4 * s.goalDiff + (4 * k + 1 - 1) > 0)),
            if_pos (by omega : 4 * s.goalDiff + (4 * k + 1 - 1) = 0),
            if_pos (by omega : 4 * s.goalDiff + (4 * k + 1 + 1) > 0)]
      have hm2 : ahMultAsian q .away s.goalDiff o₂ = Q.add (Q.half Q.one) (Q.half Q.zero) := by
        dsimp only [q]; unfold ahMultAsian partMultAsian ahSign; dsimp only
        rw [if_neg hodd,
            if_neg (by omega : ¬ (-(4 * s.goalDiff + (4 * k + 1 - 1)) > 0)),
            if_pos (by omega : -(4 * s.goalDiff + (4 * k + 1 - 1)) = 0),
            if_neg (by omega : ¬ (-(4 * s.goalDiff + (4 * k + 1 + 1)) > 0)),
            if_neg (by omega : ¬ (-(4 * s.goalDiff + (4 * k + 1 + 1)) = 0))]
      dsimp only [tot, s₁, s₂]; rw [hm1, hm2]
      unfold Q.lt Q.add Q.mul Q.half Q.one Q.zero eqStake2_1 eqStake2_2 Q.ofInt arbCond2 at *
      have hd₁ : 0 < (o₁.den : Int) := by have := o₁.den_pos; omega
      let A : Int := (o₁.den : Int) * o₂.num
      let B : Int := (o₂.den : Int) * o₁.num
      have hkey : (A + B) * (o₁.den : Int) < A * o₁.num := by
        have hmul : A * o₁.num = o₁.num * o₂.num * (o₁.den : Int) := by
          change (o₁.den : Int) * o₂.num * o₁.num = o₁.num * o₂.num * (o₁.den : Int)
          rw [Int.mul_comm (o₁.den : Int) o₂.num,
              Int.mul_assoc o₂.num (o₁.den : Int) o₁.num,
              Int.mul_comm (o₁.den : Int) o₁.num,
              ← Int.mul_assoc o₂.num o₁.num (o₁.den : Int),
              Int.mul_comm o₂.num o₁.num]
        rw [hmul]
        exact int_mul_lt_of_pos_right harb hd₁
      change (A * 1 + B * 1) * ((1 * (2 * 1 * (2 * (o₁.den : Int)))) * (1 * (2 * 1 * (2 * 1)))) <
        ((A * (1 * (2 * (o₁.den : Int)) + o₁.num * (2 * 1))) * (1 * (2 * 1 * (2 * 1))) +
         (B * (1 * (2 * 1) + 0 * (2 * 1))) * (1 * (2 * 1 * (2 * (o₁.den : Int))))) * (1 * 1)
      have hL : (A * 1 + B * 1) * ((1 * (2 * 1 * (2 * (o₁.den : Int)))) * (1 * (2 * 1 * (2 * 1)))) =
          16 * ((A + B) * (o₁.den : Int)) := by
        simp only [Int.mul_one, Int.one_mul]
        have h16 : 2 * (2 * (o₁.den : Int)) * (2 * 2) = 16 * (o₁.den : Int) := by omega
        rw [h16, Int.mul_comm 16 (o₁.den : Int), ← Int.mul_assoc, Int.mul_comm _ 16]
      have hR : ((A * (1 * (2 * (o₁.den : Int)) + o₁.num * (2 * 1))) * (1 * (2 * 1 * (2 * 1))) +
          (B * (1 * (2 * 1) + 0 * (2 * 1))) * (1 * (2 * 1 * (2 * (o₁.den : Int))))) * (1 * 1) =
          8 * ((A + B) * (o₁.den : Int)) + 8 * (A * o₁.num) := by
        simp only [Int.mul_one, Int.one_mul, Int.zero_mul, Int.add_zero]
        rw [Int.mul_add A (2 * (o₁.den : Int)) (o₁.num * 2), Int.add_mul]
        have t1 : A * (2 * (o₁.den : Int)) * (2 * 2) = 8 * (A * (o₁.den : Int)) := by
          have h4 : (2 : Int) * 2 = 4 := by decide
          rw [h4, ← Int.mul_assoc A 2 (o₁.den : Int), Int.mul_comm A 2,
              Int.mul_assoc 2 A (o₁.den : Int),
              Int.mul_comm (2 * (A * (o₁.den : Int))) 4, ← Int.mul_assoc 4 2]
          have h8 : (4 : Int) * 2 = 8 := by decide
          rw [h8]
        have t2 : A * (o₁.num * 2) * (2 * 2) = 8 * (A * o₁.num) := by
          have h4 : (2 : Int) * 2 = 4 := by decide
          rw [h4, ← Int.mul_assoc A o₁.num 2, Int.mul_assoc (A * o₁.num) 2 4]
          have h8 : (2 : Int) * 4 = 8 := by decide
          rw [h8, Int.mul_comm (A * o₁.num) 8]
        have t3 : B * 2 * (2 * (2 * (o₁.den : Int))) = 8 * (B * (o₁.den : Int)) := by
          have h4d : 2 * (2 * (o₁.den : Int)) = 4 * (o₁.den : Int) := by omega
          rw [h4d, Int.mul_assoc B 2 (4 * (o₁.den : Int)), ← Int.mul_assoc 2 4 (o₁.den : Int)]
          have h8 : (2 : Int) * 4 = 8 := by decide
          rw [h8, Int.mul_comm B (8 * (o₁.den : Int)), Int.mul_assoc 8 (o₁.den : Int) B,
              Int.mul_comm (o₁.den : Int) B]
        rw [t1, t2, t3, Int.add_mul A B (o₁.den : Int), Int.mul_add 8]
        omega
      rw [hL, hR]
      omega

/-- Theorem 18: General Axis Interval-Chain Soundness (`surebet/arbitrage.py:97-104, 732-840`).
    If a finite list of legs `(stake_i, odds_i, winPred_i)` covers every state `x : Int` in
    `dom` (at least one leg wins with full payout `stake_i * odds_i > total`) and every
    stake/odds is non-negative, then total payout in EVERY state `x ∈ dom` is strictly
    greater than `total`. -/
structure AxisLeg where
  stake : Q
  odds  : Q
  wins  : Int → Bool

def axisPayout (legs : List AxisLeg) (x : Int) : Q :=
  legs.foldl (fun acc l => Q.add acc (if l.wins x = true then Q.mul l.stake l.odds else Q.zero)) Q.zero

private theorem foldl_add_nonneg (legs : List AxisLeg) (x : Int) (acc : Q)
    (hacc : acc.isNonneg)
    (hnn : ∀ l ∈ legs, l.stake.isNonneg ∧ l.odds.isNonneg) :
    Q.le acc (legs.foldl (fun a l => Q.add a (if l.wins x = true then Q.mul l.stake l.odds else Q.zero)) acc) := by
  induction legs generalizing acc with
  | nil =>
    simp only [List.foldl]
    unfold Q.le; omega
  | cons hd tl ih =>
    simp only [List.foldl]
    have ⟨hs, ho⟩ := hnn hd (List.Mem.head _)
    have hterm : (if hd.wins x = true then Q.mul hd.stake hd.odds else Q.zero).isNonneg := by
      split
      · exact Q.mul_nonneg hs ho
      · unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega
    have hstep : Q.le acc (Q.add acc (if hd.wins x = true then Q.mul hd.stake hd.odds else Q.zero)) :=
      Q.add_nonneg_le_right hterm
    have hnext_nn : (Q.add acc (if hd.wins x = true then Q.mul hd.stake hd.odds else Q.zero)).isNonneg :=
      Q.add_nonneg hacc hterm
    have htl := ih (Q.add acc (if hd.wins x = true then Q.mul hd.stake hd.odds else Q.zero)) hnext_nn
      (fun l hl => hnn l (List.Mem.tail _ hl))
    unfold Q.le at hstep htl ⊢
    have h1d : 0 < (acc.den : Int) := by have := acc.den_pos; omega
    let mid := Q.add acc (if hd.wins x = true then Q.mul hd.stake hd.odds else Q.zero)
    let fin := tl.foldl (fun a l => Q.add a (if l.wins x = true then Q.mul l.stake l.odds else Q.zero)) mid
    have hmd : 0 < (mid.den : Int) := by have := mid.den_pos; omega
    have hfd : 0 < (fin.den : Int) := by have := fin.den_pos; omega
    have hstep' : acc.num * (mid.den : Int) ≤ mid.num * (acc.den : Int) := hstep
    have htl' : mid.num * (fin.den : Int) ≤ fin.num * (mid.den : Int) := htl
    have m1 : acc.num * (mid.den : Int) * (fin.den : Int) ≤ mid.num * (acc.den : Int) * (fin.den : Int) :=
      int_mul_le_of_nonneg_right hstep' (by omega)
    have m2 : mid.num * (fin.den : Int) * (acc.den : Int) ≤ fin.num * (mid.den : Int) * (acc.den : Int) :=
      int_mul_le_of_nonneg_right htl' (by omega)
    have eq1 : mid.num * (acc.den : Int) * (fin.den : Int) = mid.num * (fin.den : Int) * (acc.den : Int) := by
      rw [Int.mul_assoc, Int.mul_comm (acc.den : Int) (fin.den : Int), ← Int.mul_assoc]
    have eq2 : acc.num * (fin.den : Int) * (mid.den : Int) = acc.num * (mid.den : Int) * (fin.den : Int) := by
      rw [Int.mul_assoc, Int.mul_comm (fin.den : Int) (mid.den : Int), ← Int.mul_assoc]
    have eq3 : fin.num * (acc.den : Int) * (mid.den : Int) = fin.num * (mid.den : Int) * (acc.den : Int) := by
      rw [Int.mul_assoc, Int.mul_comm (acc.den : Int) (mid.den : Int), ← Int.mul_assoc]
    have hcomb : acc.num * (fin.den : Int) * (mid.den : Int) ≤ fin.num * (acc.den : Int) * (mid.den : Int) := by
      rw [eq2, eq3]; omega
    have hnot : ¬ (fin.num * (acc.den : Int) < acc.num * (fin.den : Int)) := by
      intro hlt
      have := int_mul_lt_of_pos_right hlt hmd
      omega
    change acc.num * (fin.den : Int) ≤ fin.num * (acc.den : Int)
    omega

private theorem foldl_ge_member (legs : List AxisLeg) (x : Int) (acc : Q) (tot : Q)
    (hacc : acc.isNonneg)
    (hnn : ∀ l ∈ legs, l.stake.isNonneg ∧ l.odds.isNonneg)
    (hwin : ∃ l ∈ legs, l.wins x = true ∧ Q.lt tot (Q.mul l.stake l.odds)) :
    Q.lt tot (legs.foldl (fun a l => Q.add a (if l.wins x = true then Q.mul l.stake l.odds else Q.zero)) acc) := by
  induction legs generalizing acc with
  | nil =>
    match hwin with
    | ⟨_, hl, _⟩ => cases hl
  | cons hd tl ih =>
    simp only [List.foldl]
    have ⟨hs, ho⟩ := hnn hd (List.Mem.head _)
    have hterm_nn : (if hd.wins x = true then Q.mul hd.stake hd.odds else Q.zero).isNonneg := by
      split
      · exact Q.mul_nonneg hs ho
      · unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega
    have hnext_nn : (Q.add acc (if hd.wins x = true then Q.mul hd.stake hd.odds else Q.zero)).isNonneg :=
      Q.add_nonneg hacc hterm_nn
    match hwin with
    | ⟨l, hl, hlw, hlt⟩ =>
      cases hl with
      | head =>
        rw [if_pos hlw]
        have h1 : Q.lt tot (Q.add acc (Q.mul hd.stake hd.odds)) :=
          Q.lt_of_lt_of_le hlt (Q.add_nonneg_le_left hacc)
        have h2 := foldl_add_nonneg tl x (Q.add acc (Q.mul hd.stake hd.odds))
          (Q.add_nonneg hacc (Q.mul_nonneg hs ho))
          (fun m hm => hnn m (List.Mem.tail _ hm))
        exact Q.lt_of_lt_of_le h1 h2
      | tail _ hmem =>
        exact ih (Q.add acc (if hd.wins x = true then Q.mul hd.stake hd.odds else Q.zero))
          hnext_nn
          (fun m hm => hnn m (List.Mem.tail _ hm))
          ⟨l, hmem, hlw, hlt⟩

theorem partition_axis_cover_sound (legs : List AxisLeg) (tot : Q) (dom : Int → Prop)
    (hnn : ∀ l ∈ legs, l.stake.isNonneg ∧ l.odds.isNonneg)
    (hlegs_prof : ∀ l ∈ legs, Q.lt tot (Q.mul l.stake l.odds))
    (hcover : ∀ x : Int, dom x → ∃ l ∈ legs, l.wins x = true) :
    ∀ x : Int, dom x → Q.lt tot (axisPayout legs x) := by
  intro x hdom
  match hcover x hdom with
  | ⟨l, hl, hlw⟩ =>
    exact foldl_ge_member legs x Q.zero tot
      (by unfold Q.zero Q.ofInt Q.isNonneg; dsimp only; omega)
      hnn ⟨l, hl, hlw, hlegs_prof l hl⟩

/-! ## 6. Two-Tier & Three-State Settlement Compatibility Lattice -/

/-- Three-state settlement compatibility (`surebet/settlement.py:23`). -/
inductive SettlementStatus | verified | unverified | incompatible
deriving DecidableEq, Repr

def SettlementStatus.isIncompatible : SettlementStatus → Bool
  | .incompatible => true
  | _             => false

/-- Version-independent list existential predicate (pure `Init`, no stdlib version dependency). -/
def listAny {α : Type} : List α → (α → Bool) → Bool
  | [], _     => false
  | a :: l, p => p a || listAny l p

private theorem listAny_of_mem {α : Type} {p : α → Bool} {l : List α} {a : α}
    (ha : a ∈ l) (hp : p a = true) : listAny l p = true := by
  induction l with
  | nil => cases ha
  | cons hd tl ih =>
    cases ha with
    | head =>
      unfold listAny; rw [hp]; rfl
    | tail _ hmem =>
      unfold listAny; rw [ih hmem]; cases p hd <;> rfl

/-- Monotonicity-preserving aggregation of pairwise settlement compatibility over a set of
    participating bookmaker families `fams`:
    - If ANY pair `(a, b)` in `fams` is `incompatible`, the whole combination MUST be `incompatible`
      (fixes the 3-bookmaker bypass in `surebet/settlement.py:108-113`).
    - `verified` requires explicit approval AND EVERY participating bookmaker having a complete
      non-conflicting profile (fixes the missing-profile bypass in `surebet/settlement_profiles.py:181`). -/
def aggregatePairwise (pairStatus : Nat → Nat → SettlementStatus)
    (explicitFull : SettlementStatus) (fams : List Nat) : SettlementStatus :=
  let hasIncompat := listAny fams (fun a => listAny fams (fun b =>
    if a = b then false else (pairStatus a b).isIncompatible))
  if explicitFull.isIncompatible || hasIncompat then .incompatible
  else explicitFull

/-- Theorem 19: Settlement incompatibility monotonicity — if any two distinct participating
    bookmakers `(a, c)` have `pairStatus a c = incompatible`, then `aggregatePairwise` MUST
    return `incompatible` regardless of any third bookmaker `b` or `explicitFull`. -/
theorem settlement_incompatibility_monotone
    (pairStatus : Nat → Nat → SettlementStatus) (explicitFull : SettlementStatus)
    (fams : List Nat) (a c : Nat)
    (ha : a ∈ fams) (hc : c ∈ fams) (hne : a ≠ c)
    (hinc : pairStatus a c = .incompatible) :
    aggregatePairwise pairStatus explicitFull fams = .incompatible := by
  unfold aggregatePairwise
  dsimp only
  have hinner : listAny fams (fun b => if a = b then false else (pairStatus a b).isIncompatible) = true := by
    apply listAny_of_mem hc
    dsimp only
    rw [if_neg hne, hinc]
    rfl
  have houter : listAny fams (fun x => listAny fams (fun b =>
      if x = b then false else (pairStatus x b).isIncompatible)) = true :=
    listAny_of_mem ha hinner
  rw [houter]
  cases explicitFull <;> rfl

/-- Profile-based derivation matching fixed `surebet/settlement_profiles.py:pair_status`. -/
def deriveProfileStatus (hasProfile : Nat → Bool) (factorVal : Nat → Option Nat)
    (approved : Bool) (fams : List Nat) : SettlementStatus :=
  let hasConflict := listAny fams (fun a => listAny fams (fun b =>
    match factorVal a, factorVal b with
    | some va, some vb => if va = vb then false else true
    | _, _ => false))
  if hasConflict then .incompatible
  else if listAny fams (fun a => !hasProfile a || (factorVal a).isNone) then .unverified
  else if approved then .verified
  else .unverified

/-- Theorem 20: Missing bookmaker profile soundness — if ANY participating bookmaker `b ∈ fams`
    lacks a profile (`hasProfile b = false`), `deriveProfileStatus` NEVER returns `verified`,
    even when `approved = true` and all other bookmakers agree. -/
theorem settlement_missing_profile_never_verified
    (hasProfile : Nat → Bool) (factorVal : Nat → Option Nat)
    (approved : Bool) (fams : List Nat) (b : Nat)
    (hb : b ∈ fams) (hmiss : hasProfile b = false) :
    deriveProfileStatus hasProfile factorVal approved fams ≠ .verified := by
  unfold deriveProfileStatus
  dsimp only
  split
  · intro h; cases h
  · have hany : listAny fams (fun a => !hasProfile a || (factorVal a).isNone) = true := by
      apply listAny_of_mem hb
      dsimp only
      rw [hmiss]
      rfl
    rw [if_pos hany]
    intro h; cases h

/-! ## 7. Explicit Counterexample Theorems (False Arbitrage / Negative Worst-Case Profit) -/

private def mkQ (n : Int) (d : Nat) (h : 0 < d := by omega) : Q := ⟨n, d, h⟩

/-- Counterexample 1 (Push/Void Asymmetry):
    `totals_2.0` at odds `2.2 / 2.2` (`1/2.2 + 1/2.2 = 10/11 < 1`), stakes `50 / 50` (total `100`):
    Book A settles push (`goals = 2`) as refund (`1.0x`), while Book B settles push as loss (`0x`).
    At scoreline `(1, 1)` (`totalGoals = 2`), payout is `50 * 1 + 50 * 0 = 50 < 100` (net `-50` loss). -/
theorem counterexample_push_void_asymmetry :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : Scoreline := ⟨1, 1, false, false⟩
    let pay := Q.add (Q.mul s₁ (totalsMultAsian 8 true sc.totalGoals o₁))
                     (Q.mul s₂ (totalsMultStrict 8 false sc.totalGoals o₂))
    arbCond2 o₁ o₂ ∧ Q.lt pay tot := by
  decide

/-- Counterexample 2 (EH vs AH Confusion):
    Book A offers European Handicap `eh_-1.0 home` at `2.6` (`d = goalDiff - 1 > 0` wins; `d = 0` LOSES).
    Book B offers Asian Handicap `ah_-1.0 away` at `2.6` (`d = 0` PUSHES, returns `1.0x` stake).
    Despite `1/2.6 + 1/2.6 = 10/13 < 1`, at scoreline `(1, 0)` (`goalDiff = 1`):
    EH home pays `0`, AH away pushes `50`, total payout `50 < 100` (`-50` net loss). -/
theorem counterexample_eh_vs_ah_confusion :
    let o₁ := mkQ 26 10
    let o₂ := mkQ 26 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : Scoreline := ⟨1, 0, false, false⟩
    let pay := Q.add (Q.mul s₁ (multEH (-1) .home sc o₁))
                     (Q.mul s₂ (ahMultAsian (-4) .away sc.goalDiff o₂))
    arbCond2 o₁ o₂ ∧ Q.lt pay tot := by
  decide

/-- Counterexample 3 (Regulation vs Overtime Mismatch):
    Book A offers regulation-only `h2h_regtime home` at `2.2` (loses on regulation tie).
    Book B offers OT-inclusive `h2h away` at `2.2` (loses if home wins OT).
    Despite `1/2.2 + 1/2.2 = 10/11 < 1`, at scoreline `(2, 2, overtime=true, otHomeWin=true)`:
    BOTH legs pay `0` → total payout `0 < 100` (`-100%` total loss). -/
theorem counterexample_regulation_vs_ot_mismatch :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : Scoreline := ⟨2, 2, true, true⟩
    let pay := Q.add (Q.mul s₁ (mult1X2 .home sc o₁))
                     (Q.mul s₂ (multMoneylineOT .away sc o₂))
    arbCond2 o₁ o₂ ∧ Q.lt pay tot := by
  decide

/-- Counterexample 4 (Missing Draw Outcome in Soccer 1X2):
    Pairing soccer `h2h home` (`2.2`) + `h2h away` (`2.2`) while omitting `draw`
    (the bug when `_leg_payouts` accepted 2-way `h2h` with `sport=None`):
    at draw `(1, 1)`, BOTH legs pay `0` → total payout `0 < 100` (`-100%` total loss). -/
theorem counterexample_missing_draw_soccer_h2h :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : Scoreline := ⟨1, 1, false, false⟩
    let pay := Q.add (Q.mul s₁ (mult1X2 .home sc o₁))
                     (Q.mul s₂ (mult1X2 .away sc o₂))
    arbCond2 o₁ o₂ ∧ Q.lt pay tot := by
  decide

/-- Counterexample 5 (Cross-Market Totals Line Misalignment: Over 2.5 vs Under 2.0):
    `totalsOverFullWinLo 10 = 3 > totalsUnderFullWinHi 8 + 1 = 2`.
    At scoreline `(1, 1)` (`totalGoals = 2`): Over 2.5 loses (`0`), Under 2.0 pushes (`50`),
    so total payout `50 < 100` (`-50` net loss) despite `1/2.2 + 1/2.2 < 1`. -/
theorem counterexample_totals_line_misalignment :
    let o₁ := mkQ 22 10
    let o₂ := mkQ 22 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : Scoreline := ⟨1, 1, false, false⟩
    let pay := Q.add (Q.mul s₁ (totalsMultAsian 10 true sc.totalGoals o₁))
                     (Q.mul s₂ (totalsMultAsian 8 false sc.totalGoals o₂))
    arbCond2 o₁ o₂ ∧ ¬ (totalsOverFullWinLo 10 ≤ totalsUnderFullWinHi 8 + 1) ∧ Q.lt pay tot := by
  decide

/-- Counterexample 6 (Cross-Market AH Line Gap: Home -1.5 vs Away +0.5 = `ah_-0.5 away`):
    `ahHomeFullWinLo (-6) = 2 > ahAwayFullWinHi (-2) + 1 = 1`.
    At scoreline `(1, 0)` (`goalDiff = 1`): Home -1.5 loses (`0`) and Away +0.5 (`ah_-0.5 away`)
    loses (`0`) → total payout `0 < 100` (`-100%` total loss) despite `1/2.6 + 1/2.6 < 1`. -/
theorem counterexample_ah_line_gap :
    let o₁ := mkQ 26 10
    let o₂ := mkQ 26 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : Scoreline := ⟨1, 0, false, false⟩
    let pay := Q.add (Q.mul s₁ (ahMultAsian (-6) .home sc.goalDiff o₁))
                     (Q.mul s₂ (ahMultAsian (-2) .away sc.goalDiff o₂))
    arbCond2 o₁ o₂ ∧ ¬ (ahHomeFullWinLo (-6) ≤ ahAwayFullWinHi (-2) + 1) ∧ Q.lt pay tot := by
  decide

/-- Counterexample 7 (Quarter-Line AH Gap: Home -0.75 vs Away +0.25 = `ah_-0.25 away`):
    `ahHomeFullWinLo (-3) = 2 > ahAwayFullWinHi (-1) + 1 = 0`.
    At scoreline `(1, 0)` (`goalDiff = 1`): Home -0.75 half-wins (`(1 + 2.1)/2 * 50 = 77.5`),
    Away +0.25 (`ah_-0.25 away`) loses (`0`) → total payout `77.5 < 100` (`-22.5` loss). -/
theorem counterexample_quarter_line_gap :
    let o₁ := mkQ 21 10
    let o₂ := mkQ 21 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : Scoreline := ⟨1, 0, false, false⟩
    let pay := Q.add (Q.mul s₁ (ahMultAsian (-3) .home sc.goalDiff o₁))
                     (Q.mul s₂ (ahMultAsian (-1) .away sc.goalDiff o₂))
    arbCond2 o₁ o₂ ∧ ¬ (ahHomeFullWinLo (-3) ≤ ahAwayFullWinHi (-1) + 1) ∧ Q.lt pay tot := by
  decide

/-- Counterexample 8 (Tipos Literal Rulebook čl. 11/8/d on `ah_-0.5 home`, `settlement_rules.py:147-163`):
    Under literal čl. 11/8/d, `d = goalDiff - 0.5 = +0.5` pays `(1 + o₁) / 2` instead of `o₁`.
    Against Fortuna `ah_-0.5 away` at `2.1 / 2.1`, stakes `50 / 50`, at scoreline `(1, 0)`:
    payout is `50 * (1 + 2.1) / 2 + 0 = 77.5 < 100` (`-22.5%` net loss). -/
def tiposAhHomeLiteral (q : Int) (diff : Int) (o : Q) : Q :=
  let d4 := 4 * diff + q
  if d4 ≥ 3 then o
  else if d4 = 2 then Q.half (Q.add Q.one o)
  else if d4 = 0 then Q.one
  else if d4 = -1 then Q.half Q.one
  else Q.zero

theorem counterexample_tipos_ah_literal_clause :
    let o₁ := mkQ 21 10
    let o₂ := mkQ 21 10
    let s₁ := Q.ofInt 50
    let s₂ := Q.ofInt 50
    let tot := Q.add s₁ s₂
    let sc : Scoreline := ⟨1, 0, false, false⟩
    let pay := Q.add (Q.mul s₁ (tiposAhHomeLiteral (-2) sc.goalDiff o₁))
                     (Q.mul s₂ (ahMultAsian (-2) .away sc.goalDiff o₂))
    arbCond2 o₁ o₂ ∧ Q.lt pay tot := by
  decide

/-- Counterexample 9 (Exact Rational Break-Even Cliff vs Float Inflation):
    At odds `13.5` (`27/2`) and `1.08` (`27/25`), exact `1/o₁ + 1/o₂ = 2/27 + 25/27 = 1`
    (NOT an arbitrage: `¬ arbCond2`), and exact stakes `[0.14, 1.75]` (`total = 1.89`) yield
    EXACT `0` net profit — proving float `1/13.5 + 1/1.08 < 1` is a pure IEEE-754 artifact. -/
theorem counterexample_exact_breakeven_cliff :
    let o₁ := mkQ 27 2
    let o₂ := mkQ 27 25
    let s₁ := mkQ 14 100
    let s₂ := mkQ 175 100
    let tot := Q.add s₁ s₂
    ¬ arbCond2 o₁ o₂ ∧ Q.eqv (Q.mul s₁ o₁) tot ∧ Q.eqv (Q.mul s₂ o₂) tot := by
  decide

/-! ## 8. Axiom Audit (`#print axioms` for EVERY public theorem) -/

#print axioms Q.validOdds_pos
#print axioms Q.sub_pos_iff
#print axioms Q.sub_neg_iff
#print axioms Q.sub_zero_iff
#print axioms Q.lt_of_lt_of_le
#print axioms Q.add_nonneg_le_right
#print axioms Q.add_nonneg_le_left
#print axioms Q.add_pos_lt_left
#print axioms Q.mul_nonneg
#print axioms Q.mul_pos
#print axioms Q.half_nonneg
#print axioms Q.add_nonneg
#print axioms Q.le_of_eqv
#print axioms Q.eqv_symm
#print axioms Q.half_add_half_eqv
#print axioms arb_iff_2way
#print axioms arb_iff_3way
#print axioms partition_1x2_complete
#print axioms partition_moneyline_ot_complete
#print axioms partition_btts_complete
#print axioms partition_eh_complete
#print axioms partition_totals_half_complete
#print axioms partition_ah_half_complete
#print axioms partition_totals_line_pair_sound
#print axioms partition_ah_line_pair_sound
#print axioms partition_dnb_home_vs_dc_complete
#print axioms partition_dnb_away_vs_dc_complete
#print axioms partition_crossot_home_complete
#print axioms partition_crossot_away_complete
#print axioms partition_totals_whole_push_same_line
#print axioms partition_ah_whole_push_same_line
#print axioms partition_ah_quarter_same_line_asian
#print axioms partition_axis_cover_sound
#print axioms settlement_incompatibility_monotone
#print axioms settlement_missing_profile_never_verified
#print axioms counterexample_push_void_asymmetry
#print axioms counterexample_eh_vs_ah_confusion
#print axioms counterexample_regulation_vs_ot_mismatch
#print axioms counterexample_missing_draw_soccer_h2h
#print axioms counterexample_totals_line_misalignment
#print axioms counterexample_ah_line_gap
#print axioms counterexample_quarter_line_gap
#print axioms counterexample_tipos_ah_literal_clause
#print axioms counterexample_exact_breakeven_cliff

/-- Settlement dimension only; identity and freshness are separate requirements. -/
def r21SettlementAllowed (allowUnverified : Bool) : SettlementStatus → Bool
  | .verified => true
  | .unverified => allowUnverified
  | .incompatible => false

/-- An override cannot make a pairwise incompatibility admissible. -/
theorem r21_incompatible_never_overridden
    (pairStatus : Nat → Nat → SettlementStatus) (explicitFull : SettlementStatus)
    (fams : List Nat) (a c : Nat) (allowUnverified : Bool)
    (ha : a ∈ fams) (hc : c ∈ fams) (hne : a ≠ c)
    (hinc : pairStatus a c = .incompatible) :
    r21SettlementAllowed allowUnverified (aggregatePairwise pairStatus explicitFull fams) = false := by
  rw [settlement_incompatibility_monotone pairStatus explicitFull fams a c ha hc hne hinc]
  rfl

#print axioms r21_incompatible_never_overridden

end ArbPartition
