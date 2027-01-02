/-
  WholeEuroAlloc.lean — Formal Verification of Domains 2 & 3
  (Exact Stake Allocation, Whole-Euro & Tick-Step Rounding, Reduced/Capped Stake
   & Live Odds-Move Recalculation, Impossibility/Storno Trigger, Minimax Hedge)

  Self-contained pure Lean 4 (`Init` only — ZERO Mathlib imports, ZERO `sorry`,
  ZERO `admit`, ZERO custom axioms). All arithmetic uses exact `Nat` / `Int`
  cross-multiplied rational representations and exact Euclidean division.
-/

namespace WholeEuroAlloc

-- ============================================================================
-- Section 0: Core Types and Pure-Init Arithmetic Primitives
-- ============================================================================

/-- Valid decimal odds `o = num / den > 1` represented as an exact rational pair. -/
structure ValidOdds where
  num : Nat
  den : Nat
  den_pos : 0 < den
  gt_one : den < num

/-- Exact positive rational stake `num / den` (for rational equivalence theorems). -/
structure PosRat where
  num : Nat
  den : Nat
  num_pos : 0 < num
  den_pos : 0 < den

/-- Minimum of two natural numbers. -/
def nmin (a b : Nat) : Nat := if a ≤ b then a else b

/-- Maximum of two natural numbers. -/
def nmax (a b : Nat) : Nat := if a ≤ b then b else a

/-- Clamp a natural number `x` to `[lo, hi]`. -/
def clampNat (x lo hi : Nat) : Nat := nmin hi (nmax lo x)

/-- Minimum of two signed integers (worst-case net payout in minor units). -/
def worst2 (a b : Int) : Int := if a ≤ b then a else b

/-- Maximum of two signed integers. -/
def best2 (a b : Int) : Int := if a ≤ b then b else a

/-- Minimum of three signed integers (3-way worst-case net payout). -/
def worst3 (a b c : Int) : Int := worst2 a (worst2 b c)

/-- Bookmaker minor-unit (cent) floored payout `floor(s * num / den)`. -/
def floorPayout (o : ValidOdds) (s : Nat) : Nat := (s * o.num) / o.den

/-- Exact ceiling division `ceil(a / d)` for `d > 0` (`0` when `a = 0`). -/
def ceilDiv (a d : Nat) : Nat := (a + d - 1) / d

-- Self-contained `Nat` order/multiplication/division lemmas (pure `Init` only).

private theorem nat_mul_pos {a b : Nat} (ha : 0 < a) (hb : 0 < b) : 0 < a * b := by
  cases a with
  | zero => omega
  | succ m =>
    cases b with
    | zero => omega
    | succ k =>
      rw [Nat.mul_succ]
      omega

private theorem nat_mul_le_mul_right {a b : Nat} (c : Nat) (h : a ≤ b) : a * c ≤ b * c := by
  induction c with
  | zero => simp [Nat.mul_zero]
  | succ k ih =>
    rw [Nat.mul_succ, Nat.mul_succ]
    omega

private theorem nat_mul_le_mul_left (c : Nat) {a b : Nat} (h : a ≤ b) : c * a ≤ c * b := by
  rw [Nat.mul_comm c a, Nat.mul_comm c b]
  exact nat_mul_le_mul_right c h

private theorem nat_mul_lt_mul_right {a b c : Nat} (h : a < b) (hc : 0 < c) : a * c < b * c := by
  induction c with
  | zero => omega
  | succ k ih =>
    cases k with
    | zero =>
      rw [Nat.mul_one, Nat.mul_one]
      exact h
    | succ m =>
      have h1 : a * (m + 1) < b * (m + 1) := ih (by omega)
      rw [Nat.mul_succ a (m + 1), Nat.mul_succ b (m + 1)]
      omega

private theorem nat_mul_lt_mul_left {a b c : Nat} (h : a < b) (hc : 0 < c) : c * a < c * b := by
  rw [Nat.mul_comm c a, Nat.mul_comm c b]
  exact nat_mul_lt_mul_right h hc

private theorem nat_lt_of_mul_lt_mul_right {a b c : Nat} (h : a * c < b * c) : a < b := by
  by_cases hab : a < b
  · exact hab
  · have hba : b ≤ a := by omega
    have hmul : b * c ≤ a * c := nat_mul_le_mul_right c hba
    omega

private theorem nat_lt_of_mul_lt_mul_left {a b c : Nat} (h : c * a < c * b) : a < b := by
  rw [Nat.mul_comm c a, Nat.mul_comm c b] at h
  exact nat_lt_of_mul_lt_mul_right h

private theorem nat_le_of_mul_le_mul_right {a b c : Nat} (h : a * c ≤ b * c) (hc : 0 < c) : a ≤ b := by
  by_cases hab : a ≤ b
  · exact hab
  · have hba : b < a := by omega
    have hmul : b * c < a * c := nat_mul_lt_mul_right hba hc
    omega

private theorem nat_sub_mul_add {a b : Nat} (c : Nat) (h : b ≤ a) : (a - b) * c + b * c = a * c := by
  have h1 : (a - b) + b = a := by omega
  calc (a - b) * c + b * c
      = ((a - b) + b) * c := (Nat.add_mul (a - b) b c).symm
    _ = a * c := by rw [h1]

private theorem nat_mul_sub_add (c : Nat) {a b : Nat} (h : b ≤ a) : c * (a - b) + c * b = c * a := by
  have h1 : (a - b) + b = a := by omega
  calc c * (a - b) + c * b
      = c * ((a - b) + b) := (Nat.mul_add c (a - b) b).symm
    _ = c * a := by rw [h1]

private theorem nat_floor_div_le (a : Nat) {d : Nat} (_hd : 0 < d) : (a / d) * d ≤ a := by
  have hdm : d * (a / d) + a % d = a := Nat.div_add_mod a d
  rw [Nat.mul_comm d (a / d)] at hdm
  omega

private theorem nat_lt_floor_div_succ (a : Nat) {d : Nat} (hd : 0 < d) : a < (a / d + 1) * d := by
  have hdm : d * (a / d) + a % d = a := Nat.div_add_mod a d
  have hml : a % d < d := Nat.mod_lt a hd
  rw [Nat.mul_comm d (a / d)] at hdm
  rw [Nat.add_mul, Nat.one_mul]
  omega

private theorem nat_le_div_iff {k a d : Nat} (hd : 0 < d) : k ≤ a / d ↔ k * d ≤ a := by
  constructor
  · intro hk
    have h1 : k * d ≤ (a / d) * d := nat_mul_le_mul_right d hk
    have h2 : (a / d) * d ≤ a := nat_floor_div_le a hd
    omega
  · intro hmul
    by_cases hk : k ≤ a / d
    · exact hk
    · have h1 : a / d + 1 ≤ k := by omega
      have h2 : (a / d + 1) * d ≤ k * d := nat_mul_le_mul_right d h1
      have h3 : a < (a / d + 1) * d := nat_lt_floor_div_succ a hd
      omega

private theorem nat_div_lt_iff {a d k : Nat} (hd : 0 < d) : a / d < k ↔ a < k * d := by
  constructor
  · intro hlt
    have h1 : a / d + 1 ≤ k := by omega
    have h2 : (a / d + 1) * d ≤ k * d := nat_mul_le_mul_right d h1
    have h3 : a < (a / d + 1) * d := nat_lt_floor_div_succ a hd
    omega
  · intro hlt
    by_cases h : a / d < k
    · exact h
    · have h1 : k ≤ a / d := by omega
      have h2 : k * d ≤ a := (nat_le_div_iff hd).mp h1
      omega

private theorem nat_div_le_div_of_mul_le {a d1 b d2 : Nat}
    (hd1 : 0 < d1) (hd2 : 0 < d2) (h : a * d2 ≤ b * d1) : a / d1 ≤ b / d2 := by
  apply (nat_le_div_iff hd2).mpr
  apply nat_le_of_mul_le_mul_right _ hd1
  have h1 : (a / d1) * d1 ≤ a := nat_floor_div_le a hd1
  have h2 : ((a / d1) * d1) * d2 ≤ a * d2 := nat_mul_le_mul_right d2 h1
  have hcomm : (a / d1) * d2 * d1 = (a / d1) * d1 * d2 := by
    rw [Nat.mul_assoc (a / d1) d2 d1, Nat.mul_comm d2 d1, ← Nat.mul_assoc]
  omega

private theorem nat_ceil_div_le_iff {a d k : Nat} (hd : 0 < d) : ceilDiv a d ≤ k ↔ a ≤ k * d := by
  unfold ceilDiv
  constructor
  · intro h
    by_cases ha : a = 0
    · subst ha; omega
    · have hlt : (a + d - 1) / d < k + 1 := by omega
      have hmul : a + d - 1 < (k + 1) * d := (nat_div_lt_iff hd).mp hlt
      rw [Nat.add_mul, Nat.one_mul] at hmul
      omega
  · intro h
    by_cases ha : a = 0
    · subst ha
      have hlt : (0 + d - 1) / d < 1 := (nat_div_lt_iff hd).mpr (by rw [Nat.one_mul]; omega)
      omega
    · have hlt : a + d - 1 < (k + 1) * d := by
        rw [Nat.add_mul, Nat.one_mul]
        omega
      have hdiv : (a + d - 1) / d < k + 1 := (nat_div_lt_iff hd).mpr hlt
      omega

private theorem nat_ceil_div_ge (a : Nat) {d : Nat} (hd : 0 < d) : a ≤ ceilDiv a d * d :=
  (nat_ceil_div_le_iff hd).mp (Nat.le_refl _)

private theorem nat_ceil_div_le_floor_succ (a : Nat) {d : Nat} (hd : 0 < d) :
    ceilDiv a d ≤ a / d + 1 := by
  apply (nat_ceil_div_le_iff hd).mpr
  have h := nat_lt_floor_div_succ a hd
  omega

private theorem nat_floor_le_ceil_div (a : Nat) {d : Nat} (hd : 0 < d) :
    a / d ≤ ceilDiv a d := by
  have h1 : (a / d) * d ≤ a := nat_floor_div_le a hd
  have h2 : a ≤ ceilDiv a d * d := nat_ceil_div_ge a hd
  exact nat_le_of_mul_le_mul_right (by omega) hd

private theorem worst2_le_left (a b : Int) : worst2 a b ≤ a := by
  unfold worst2
  by_cases h : a ≤ b
  · rw [if_pos h]; omega
  · rw [if_neg h]; omega

private theorem worst2_le_right (a b : Int) : worst2 a b ≤ b := by
  unfold worst2
  by_cases h : a ≤ b
  · rw [if_pos h]; omega
  · rw [if_neg h]; omega

private theorem worst2_eq_left {a b : Int} (h : a ≤ b) : worst2 a b = a := by
  unfold worst2
  rw [if_pos h]

private theorem worst2_eq_right {a b : Int} (h : b ≤ a) : worst2 a b = b := by
  unfold worst2
  by_cases hab : a ≤ b
  · rw [if_pos hab]; omega
  · rw [if_neg hab]

private theorem best2_ge_left (a b : Int) : a ≤ best2 a b := by
  unfold best2
  by_cases h : a ≤ b
  · rw [if_pos h]; omega
  · rw [if_neg h]; omega

private theorem best2_ge_right (a b : Int) : b ≤ best2 a b := by
  unfold best2
  by_cases h : a ≤ b
  · rw [if_pos h]; omega
  · rw [if_neg h]; omega


-- ============================================================================
-- Section 1: Exact Rational Arbitrage Inequality (2-Way & 3-Way Markets)
-- ============================================================================

/-- Exact cross-multiplied 2-way arbitrage condition: `1/o1 + 1/o2 < 1`. -/
def arb2 (o1 o2 : ValidOdds) : Prop :=
  o1.den * o2.num + o2.den * o1.num < o1.num * o2.num

/-- Exact cross-multiplied 3-way arbitrage condition: `1/o1 + 1/o2 + 1/o3 < 1`. -/
def arb3 (o1 o2 o3 : ValidOdds) : Prop :=
  o1.den * o2.num * o3.num + o1.num * o2.den * o3.num + o1.num * o2.num * o3.den
    < o1.num * o2.num * o3.num

/-- Exact strict profitability of positive stake pair `(s1, s2)` on 2-way odds `(o1, o2)`. -/
def profitable2 (o1 o2 : ValidOdds) (s1 s2 : Nat) : Prop :=
  (s1 + s2) * o1.den < s1 * o1.num ∧ (s1 + s2) * o2.den < s2 * o2.num

/-- Exact strict profitability of positive stake triple `(s1, s2, s3)` on 3-way odds. -/
def profitable3 (o1 o2 o3 : ValidOdds) (s1 s2 s3 : Nat) : Prop :=
  (s1 + s2 + s3) * o1.den < s1 * o1.num ∧
  (s1 + s2 + s3) * o2.den < s2 * o2.num ∧
  (s1 + s2 + s3) * o3.den < s3 * o3.num

/-- Exact strict profitability of rational stake pair `(r1, r2)` on 2-way odds `(o1, o2)`. -/
def profitableRat2 (o1 o2 : ValidOdds) (r1 r2 : PosRat) : Prop :=
  profitable2 o1 o2 (r1.num * r2.den) (r2.num * r1.den)

/-- Exact strict profitability of rational stake triple `(r1, r2, r3)` on 3-way odds. -/
def profitableRat3 (o1 o2 o3 : ValidOdds) (r1 r2 r3 : PosRat) : Prop :=
  profitable3 o1 o2 o3 (r1.num * r2.den * r3.den) (r2.num * r1.den * r3.den) (r3.num * r1.den * r2.den)

/-- Algebraic equivalence: `1/o1 + 1/o2 < 1 ↔ (o1 - 1) * (o2 - 1) > 1`. -/
theorem arb2_iff_excess_prod (o1 o2 : ValidOdds) :
    arb2 o1 o2 ↔ o1.den * o2.den < (o1.num - o1.den) * (o2.num - o2.den) := by
  unfold arb2
  have h1 : o1.den ≤ o1.num := by have := o1.gt_one; omega
  have h2 : o2.den ≤ o2.num := by have := o2.gt_one; omega
  have hexp1 : (o1.num - o1.den) * (o2.num - o2.den) + (o1.num - o1.den) * o2.den
      = (o1.num - o1.den) * o2.num := nat_mul_sub_add (o1.num - o1.den) h2
  have hexp2 : (o1.num - o1.den) * o2.num + o1.den * o2.num
      = o1.num * o2.num := nat_sub_mul_add o2.num h1
  have hexp3 : (o1.num - o1.den) * o2.den + o1.den * o2.den
      = o1.num * o2.den := nat_sub_mul_add o2.den h1
  have hcomm : o2.den * o1.num = o1.num * o2.den := Nat.mul_comm o2.den o1.num
  constructor
  · intro h; omega
  · intro h; omega

/-- Fundamental 2-Way Arbitrage Theorem:
    `1/o1 + 1/o2 < 1` if and only if there exists a strictly profitable positive stake vector. -/
theorem arb2_iff_exists_profitable_stakes (o1 o2 : ValidOdds) :
    arb2 o1 o2 ↔ ∃ s1 s2 : Nat, 0 < s1 ∧ 0 < s2 ∧ profitable2 o1 o2 s1 s2 := by
  constructor
  · intro harb
    unfold arb2 at harb
    have ho1_pos : 0 < o1.num := by have := o1.den_pos; have := o1.gt_one; omega
    have ho2_pos : 0 < o2.num := by have := o2.den_pos; have := o2.gt_one; omega
    refine ⟨o1.den * o2.num, o2.den * o1.num,
            nat_mul_pos o1.den_pos ho2_pos, nat_mul_pos o2.den_pos ho1_pos, ?_, ?_⟩
    · have h1 := nat_mul_lt_mul_right harb o1.den_pos
      have hcomm : o1.num * o2.num * o1.den = o1.den * o2.num * o1.num := by
        calc o1.num * o2.num * o1.den
            = o1.den * (o1.num * o2.num) := Nat.mul_comm _ o1.den
          _ = o1.den * (o2.num * o1.num) := by rw [Nat.mul_comm o1.num o2.num]
          _ = o1.den * o2.num * o1.num := (Nat.mul_assoc o1.den o2.num o1.num).symm
      omega
    · have h2 := nat_mul_lt_mul_right harb o2.den_pos
      have hcomm : o1.num * o2.num * o2.den = o2.den * o1.num * o2.num := by
        calc o1.num * o2.num * o2.den
            = o2.den * (o1.num * o2.num) := Nat.mul_comm _ o2.den
          _ = o2.den * o1.num * o2.num := (Nat.mul_assoc o2.den o1.num o2.num).symm
      omega
  · intro h
    have ⟨s1, s2, _hs1, _hs2, hprof⟩ := h
    unfold profitable2 at hprof
    have ⟨hp1, hp2⟩ := hprof
    unfold arb2
    have ho1_pos : 0 < o1.num := by have := o1.den_pos; have := o1.gt_one; omega
    have ho2_pos : 0 < o2.num := by have := o2.den_pos; have := o2.gt_one; omega
    have h1 : (s1 + s2) * o1.den * o2.num < s1 * o1.num * o2.num :=
      nat_mul_lt_mul_right hp1 ho2_pos
    have h2 : (s1 + s2) * o2.den * o1.num < s2 * o2.num * o1.num :=
      nat_mul_lt_mul_right hp2 ho1_pos
    have hsum : (s1 + s2) * (o1.den * o2.num + o2.den * o1.num)
        < (s1 + s2) * (o1.num * o2.num) := by
      have hl : (s1 + s2) * (o1.den * o2.num + o2.den * o1.num)
          = (s1 + s2) * o1.den * o2.num + (s1 + s2) * o2.den * o1.num := by
        rw [Nat.mul_add, ← Nat.mul_assoc, ← Nat.mul_assoc]
      have hr : (s1 + s2) * (o1.num * o2.num)
          = s1 * o1.num * o2.num + s2 * o2.num * o1.num := by
        calc (s1 + s2) * (o1.num * o2.num)
            = s1 * (o1.num * o2.num) + s2 * (o1.num * o2.num) := Nat.add_mul s1 s2 _
          _ = s1 * o1.num * o2.num + s2 * (o2.num * o1.num) := by
              rw [← Nat.mul_assoc s1 o1.num o2.num, Nat.mul_comm o1.num o2.num]
          _ = s1 * o1.num * o2.num + s2 * o2.num * o1.num := by
              rw [← Nat.mul_assoc s2 o2.num o1.num]
      omega
    exact nat_lt_of_mul_lt_mul_left hsum

/-- Rational 2-Way Arbitrage Equivalence:
    `1/o1 + 1/o2 < 1` iff there exists a strictly profitable positive rational stake vector. -/
theorem arb2_iff_exists_profitable_rat_stakes (o1 o2 : ValidOdds) :
    arb2 o1 o2 ↔ ∃ r1 r2 : PosRat, profitableRat2 o1 o2 r1 r2 := by
  constructor
  · intro harb
    have ⟨s1, s2, hs1, hs2, hprof⟩ := (arb2_iff_exists_profitable_stakes o1 o2).mp harb
    refine ⟨⟨s1, 1, hs1, by omega⟩, ⟨s2, 1, hs2, by omega⟩, ?_⟩
    simp only [profitableRat2, Nat.mul_one]
    exact hprof
  · intro h
    have ⟨r1, r2, hprof⟩ := h
    unfold profitableRat2 at hprof
    exact (arb2_iff_exists_profitable_stakes o1 o2).mpr
      ⟨r1.num * r2.den, r2.num * r1.den,
       nat_mul_pos r1.num_pos r2.den_pos, nat_mul_pos r2.num_pos r1.den_pos, hprof⟩

/-- Fundamental 3-Way Arbitrage Theorem:
    `1/o1 + 1/o2 + 1/o3 < 1` if and only if there exists a strictly profitable positive stake triple. -/
theorem arb3_iff_exists_profitable_stakes (o1 o2 o3 : ValidOdds) :
    arb3 o1 o2 o3 ↔ ∃ s1 s2 s3 : Nat, 0 < s1 ∧ 0 < s2 ∧ 0 < s3 ∧ profitable3 o1 o2 o3 s1 s2 s3 := by
  have ho1_pos : 0 < o1.num := by have := o1.den_pos; have := o1.gt_one; omega
  have ho2_pos : 0 < o2.num := by have := o2.den_pos; have := o2.gt_one; omega
  have ho3_pos : 0 < o3.num := by have := o3.den_pos; have := o3.gt_one; omega
  constructor
  · intro harb
    unfold arb3 at harb
    let s1 := o1.den * o2.num * o3.num
    let s2 := o1.num * o2.den * o3.num
    let s3 := o1.num * o2.num * o3.den
    have hs1 : 0 < s1 := nat_mul_pos (nat_mul_pos o1.den_pos ho2_pos) ho3_pos
    have hs2 : 0 < s2 := nat_mul_pos (nat_mul_pos ho1_pos o2.den_pos) ho3_pos
    have hs3 : 0 < s3 := nat_mul_pos (nat_mul_pos ho1_pos ho2_pos) o3.den_pos
    refine ⟨s1, s2, s3, hs1, hs2, hs3, ?_, ?_, ?_⟩
    · have h1 := nat_mul_lt_mul_right harb o1.den_pos
      have heq : o1.num * o2.num * o3.num * o1.den = s1 * o1.num := by
        dsimp [s1]
        calc o1.num * o2.num * o3.num * o1.den
            = o1.den * (o1.num * o2.num * o3.num) := Nat.mul_comm _ o1.den
          _ = o1.den * (o1.num * (o2.num * o3.num)) := by rw [Nat.mul_assoc o1.num o2.num o3.num]
          _ = o1.den * ((o2.num * o3.num) * o1.num) := by rw [Nat.mul_comm o1.num (o2.num * o3.num)]
          _ = (o1.den * (o2.num * o3.num)) * o1.num := (Nat.mul_assoc _ _ _).symm
          _ = o1.den * o2.num * o3.num * o1.num := by rw [← Nat.mul_assoc o1.den o2.num o3.num]
      rw [heq] at h1
      exact h1
    · have h2 := nat_mul_lt_mul_right harb o2.den_pos
      have heq : o1.num * o2.num * o3.num * o2.den = s2 * o2.num := by
        dsimp [s2]
        calc o1.num * o2.num * o3.num * o2.den
            = o1.num * o2.num * (o3.num * o2.den) := Nat.mul_assoc _ _ _
          _ = o1.num * (o2.num * (o3.num * o2.den)) := Nat.mul_assoc _ _ _
          _ = o1.num * ((o2.den * o3.num) * o2.num) := by
              rw [Nat.mul_comm o2.num (o3.num * o2.den), Nat.mul_comm o3.num o2.den]
          _ = (o1.num * (o2.den * o3.num)) * o2.num := (Nat.mul_assoc _ _ _).symm
          _ = o1.num * o2.den * o3.num * o2.num := by rw [← Nat.mul_assoc o1.num o2.den o3.num]
      rw [heq] at h2
      exact h2
    · have h3 := nat_mul_lt_mul_right harb o3.den_pos
      have heq : o1.num * o2.num * o3.num * o3.den = s3 * o3.num := by
        dsimp [s3]
        calc o1.num * o2.num * o3.num * o3.den
            = (o1.num * o2.num) * (o3.num * o3.den) := Nat.mul_assoc _ _ _
          _ = (o1.num * o2.num) * (o3.den * o3.num) := by rw [Nat.mul_comm o3.num o3.den]
          _ = o1.num * o2.num * o3.den * o3.num := (Nat.mul_assoc _ _ _).symm
      rw [heq] at h3
      exact h3
  · intro h
    have ⟨s1, s2, s3, _hs1, _hs2, _hs3, hprof⟩ := h
    unfold profitable3 at hprof
    have ⟨hp1, hp2, hp3⟩ := hprof
    unfold arb3
    let S := s1 + s2 + s3
    have h1 : S * o1.den * (o2.num * o3.num) < s1 * o1.num * (o2.num * o3.num) :=
      nat_mul_lt_mul_right hp1 (nat_mul_pos ho2_pos ho3_pos)
    have h2 : S * o2.den * (o1.num * o3.num) < s2 * o2.num * (o1.num * o3.num) :=
      nat_mul_lt_mul_right hp2 (nat_mul_pos ho1_pos ho3_pos)
    have h3 : S * o3.den * (o1.num * o2.num) < s3 * o3.num * (o1.num * o2.num) :=
      nat_mul_lt_mul_right hp3 (nat_mul_pos ho1_pos ho2_pos)
    have hl1 : S * (o1.den * o2.num * o3.num) = S * o1.den * (o2.num * o3.num) := by
      rw [Nat.mul_assoc o1.den o2.num o3.num, ← Nat.mul_assoc S o1.den]
    have hl2 : S * (o1.num * o2.den * o3.num) = S * o2.den * (o1.num * o3.num) := by
      calc S * (o1.num * o2.den * o3.num)
          = S * (o2.den * o1.num * o3.num) := by rw [Nat.mul_comm o1.num o2.den]
        _ = S * (o2.den * (o1.num * o3.num)) := by rw [Nat.mul_assoc o2.den o1.num o3.num]
        _ = S * o2.den * (o1.num * o3.num) := (Nat.mul_assoc S o2.den _).symm
    have hl3 : S * (o1.num * o2.num * o3.den) = S * o3.den * (o1.num * o2.num) := by
      calc S * (o1.num * o2.num * o3.den)
          = S * (o3.den * (o1.num * o2.num)) := by rw [Nat.mul_comm (o1.num * o2.num) o3.den]
        _ = S * o3.den * (o1.num * o2.num) := (Nat.mul_assoc S o3.den _).symm
    have hr1 : s1 * (o1.num * o2.num * o3.num) = s1 * o1.num * (o2.num * o3.num) := by
      rw [Nat.mul_assoc o1.num o2.num o3.num, ← Nat.mul_assoc s1 o1.num]
    have hr2 : s2 * (o1.num * o2.num * o3.num) = s2 * o2.num * (o1.num * o3.num) := by
      calc s2 * (o1.num * o2.num * o3.num)
          = s2 * (o2.num * o1.num * o3.num) := by rw [Nat.mul_comm o1.num o2.num]
        _ = s2 * (o2.num * (o1.num * o3.num)) := by rw [Nat.mul_assoc o2.num o1.num o3.num]
        _ = s2 * o2.num * (o1.num * o3.num) := (Nat.mul_assoc s2 o2.num _).symm
    have hr3 : s3 * (o1.num * o2.num * o3.num) = s3 * o3.num * (o1.num * o2.num) := by
      calc s3 * (o1.num * o2.num * o3.num)
          = s3 * (o3.num * (o1.num * o2.num)) := by rw [Nat.mul_comm (o1.num * o2.num) o3.num]
        _ = s3 * o3.num * (o1.num * o2.num) := (Nat.mul_assoc s3 o3.num _).symm
    have hsum : S * (o1.den * o2.num * o3.num + o1.num * o2.den * o3.num + o1.num * o2.num * o3.den)
        < S * (o1.num * o2.num * o3.num) := by
      have hL : S * (o1.den * o2.num * o3.num + o1.num * o2.den * o3.num + o1.num * o2.num * o3.den)
          = S * (o1.den * o2.num * o3.num) + S * (o1.num * o2.den * o3.num) + S * (o1.num * o2.num * o3.den) := by
        rw [Nat.mul_add, Nat.mul_add]
      have hR : S * (o1.num * o2.num * o3.num)
          = s1 * (o1.num * o2.num * o3.num) + s2 * (o1.num * o2.num * o3.num) + s3 * (o1.num * o2.num * o3.num) := by
        dsimp [S]
        rw [Nat.add_mul, Nat.add_mul]
      omega
    exact nat_lt_of_mul_lt_mul_left hsum

/-- Rational 3-Way Arbitrage Equivalence:
    `1/o1 + 1/o2 + 1/o3 < 1` iff there exists a strictly profitable positive rational stake triple. -/
theorem arb3_iff_exists_profitable_rat_stakes (o1 o2 o3 : ValidOdds) :
    arb3 o1 o2 o3 ↔ ∃ r1 r2 r3 : PosRat, profitableRat3 o1 o2 o3 r1 r2 r3 := by
  constructor
  · intro harb
    have ⟨s1, s2, s3, hs1, hs2, hs3, hprof⟩ := (arb3_iff_exists_profitable_stakes o1 o2 o3).mp harb
    refine ⟨⟨s1, 1, hs1, by omega⟩, ⟨s2, 1, hs2, by omega⟩, ⟨s3, 1, hs3, by omega⟩, ?_⟩
    simp only [profitableRat3, Nat.mul_one]
    exact hprof
  · intro h
    have ⟨r1, r2, r3, hprof⟩ := h
    unfold profitableRat3 at hprof
    exact (arb3_iff_exists_profitable_stakes o1 o2 o3).mpr
      ⟨r1.num * r2.den * r3.den, r2.num * r1.den * r3.den, r3.num * r1.den * r2.den,
       nat_mul_pos (nat_mul_pos r1.num_pos r2.den_pos) r3.den_pos,
       nat_mul_pos (nat_mul_pos r2.num_pos r1.den_pos) r3.den_pos,
       nat_mul_pos (nat_mul_pos r3.num_pos r1.den_pos) r2.den_pos, hprof⟩


-- ============================================================================
-- Section 2: Discrete Tick-Step / Whole-Euro Soundness, Counterexamples,
--            and Payout-Sweep Optimality (`allocation.py:_solve_grid`)
-- ============================================================================

/-- Exact necessary & sufficient condition for a 2-way tick-step stake vector
    `(k1 * step1, k2 * step2)` to guarantee at least `z` minor units of
    bookmaker cent-floored profit (`min(floor(s_i * o_i)) - (s1 + s2) ≥ z`). -/
theorem tick_vector_floor_profit2_iff (o1 o2 : ValidOdds) (step1 step2 k1 k2 z : Nat) :
    ((k1 * step1 + k2 * step2 + z) ≤ floorPayout o1 (k1 * step1) ∧
     (k1 * step1 + k2 * step2 + z) ≤ floorPayout o2 (k2 * step2)) ↔
    ((k1 * step1 + k2 * step2 + z) * o1.den ≤ k1 * step1 * o1.num ∧
     (k1 * step1 + k2 * step2 + z) * o2.den ≤ k2 * step2 * o2.num) := by
  unfold floorPayout
  rw [nat_le_div_iff o1.den_pos, nat_le_div_iff o2.den_pos]

/-- Exact necessary & sufficient condition for a 3-way tick-step stake vector
    to guarantee at least `z` minor units of bookmaker cent-floored profit. -/
theorem tick_vector_floor_profit3_iff (o1 o2 o3 : ValidOdds)
    (step1 step2 step3 k1 k2 k3 z : Nat) :
    ((k1 * step1 + k2 * step2 + k3 * step3 + z) ≤ floorPayout o1 (k1 * step1) ∧
     (k1 * step1 + k2 * step2 + k3 * step3 + z) ≤ floorPayout o2 (k2 * step2) ∧
     (k1 * step1 + k2 * step2 + k3 * step3 + z) ≤ floorPayout o3 (k3 * step3)) ↔
    ((k1 * step1 + k2 * step2 + k3 * step3 + z) * o1.den ≤ k1 * step1 * o1.num ∧
     (k1 * step1 + k2 * step2 + k3 * step3 + z) * o2.den ≤ k2 * step2 * o2.num ∧
     (k1 * step1 + k2 * step2 + k3 * step3 + z) * o3.den ≤ k3 * step3 * o3.num) := by
  unfold floorPayout
  rw [nat_le_div_iff o1.den_pos, nat_le_div_iff o2.den_pos, nat_le_div_iff o3.den_pos]

/-- Exact necessary & sufficient condition for a whole-euro (`step = 100`) pair `(e1, e2)`
    to be strictly profitable after bookmaker cent flooring (profit ≥ 1 cent). -/
theorem whole_euro_strict_floor_profit2_iff (o1 o2 : ValidOdds) (e1 e2 : Nat) :
    (100 * e1 + 100 * e2 + 1 ≤ floorPayout o1 (100 * e1) ∧
     100 * e1 + 100 * e2 + 1 ≤ floorPayout o2 (100 * e2)) ↔
    ((100 * e1 + 100 * e2 + 1) * o1.den ≤ 100 * e1 * o1.num ∧
     (100 * e1 + 100 * e2 + 1) * o2.den ≤ 100 * e2 * o2.num) := by
  unfold floorPayout
  rw [nat_le_div_iff o1.den_pos, nat_le_div_iff o2.den_pos]

/-- Counterexample 1 (Sub-cent illusion — `telegram_calc.stakes_text` bug):
    At odds `2.0001 / 2.0001` and stakes `50 € / 50 €`, the continuous market is a
    genuine arb (`1/o1 + 1/o2 < 1`) and raw unfloored payout is `100.005 € > 100 €`,
    yet bookmaker cent-floored payout is exactly `10000` cents (`0` cents profit!). -/
theorem counterexample_subcent_raw_profit_zero_floor :
    let o : ValidOdds := ⟨20001, 10000, by omega, by omega⟩
    arb2 o o ∧
    profitable2 o o 5000 5000 ∧
    floorPayout o 5000 = 10000 ∧
    (floorPayout o 5000 : Int) - ((5000 + 5000 : Nat) : Int) = 0 := by
  intro o
  dsimp only [o, arb2, profitable2, floorPayout]
  decide

/-- Counterexample 2 (Naive floor/ceil rounding on capped leg destroys valid arb):
    At odds `1.52 / 3.10` (genuine `+2.0%` arb), if Leg 1 is capped at `15 €` (`1500` cents),
    BOTH naive whole-euro hedges around equalized stake `7.35 €` — floor `7 €` and ceil `8 €` —
    produce strictly NEGATIVE worst-case payout (`-30` cents and `-20` cents),
    even though `(14 €, 7 €)` achieves `+28` cents guaranteed profit within `25 €` budget. -/
theorem counterexample_naive_floor_ceil_destroys_arb :
    let o1 : ValidOdds := ⟨152, 100, by omega, by omega⟩
    let o2 : ValidOdds := ⟨310, 100, by omega, by omega⟩
    arb2 o1 o2 ∧
    worst2 ((floorPayout o1 1500 : Int) - 2200) ((floorPayout o2 700 : Int) - 2200) = -30 ∧
    worst2 ((floorPayout o1 1500 : Int) - 2300) ((floorPayout o2 800 : Int) - 2300) = -20 ∧
    worst2 ((floorPayout o1 1400 : Int) - 2100) ((floorPayout o2 700 : Int) - 2100) = 28 := by
  intro o1 o2
  dsimp only [o1, o2, arb2, worst2, floorPayout]
  decide

/-- Counterexample 3 (Nearest-euro rounding on odd budget destroys valid arb):
    At odds `2.01 / 2.01` (`+0.5%` continuous arb) with budget `3 €` (`300` cents),
    continuous equal stakes `(1.50 €, 1.50 €)` are profitable, yet EVERY positive
    whole-euro partition summing to `3 €` (`(1 €, 2 €)` and `(2 €, 1 €)`) has
    worst-case net `-99` cents (`-0.99 €` guaranteed loss). -/
theorem counterexample_odd_budget_whole_euro_loss :
    let o : ValidOdds := ⟨201, 100, by omega, by omega⟩
    arb2 o o ∧
    ∀ e1 e2 : Nat, 0 < e1 → 0 < e2 → e1 + e2 = 3 →
      worst2 ((floorPayout o (100 * e1) : Int) - 300) ((floorPayout o (100 * e2) : Int) - 300) = -99 := by
  intro o
  refine ⟨by dsimp only [o, arb2]; decide, ?_⟩
  intro e1 e2 h1 h2 hsum
  have hcases : (e1 = 1 ∧ e2 = 2) ∨ (e1 = 2 ∧ e2 = 1) := by omega
  cases hcases with
  | inl h =>
    have ⟨he1, he2⟩ := h
    subst he1; subst he2
    dsimp only [o, worst2, floorPayout]; decide
  | inr h =>
    have ⟨he1, he2⟩ := h
    subst he1; subst he2
    dsimp only [o, worst2, floorPayout]; decide

/-- Minimum grid-aligned stake achieving floored payout `≥ P` (matches `allocation.py:406-407`). -/
def minStakeForPayout (o : ValidOdds) (step smin P : Nat) : Nat :=
  nmax smin (ceilDiv (P * o.den) (o.num * step) * step)

/-- Optimality / Dominance Theorem for `allocation.py:_solve_grid`:
    For ANY feasible grid stake `(s1, s2)` with `s1 = k1 * step1 ≥ min1`,
    `s2 = k2 * step2 ≥ min2`, and minimum floored payout `P = nmin (floorPayout o1 s1) (floorPayout o2 s2)`,
    the payout-sweep candidate `(s1', s2') = (minStakeForPayout o1 step1 min1 P, minStakeForPayout o2 step2 min2 P)`
    satisfies:
      1. `s1' ≤ s1` and `s2' ≤ s2` (so budget `s1' + s2' ≤ s1 + s2` and caps are preserved),
      2. `P ≤ floorPayout o1 s1'` and `P ≤ floorPayout o2 s2'` (so guaranteed profit `z' ≥ z` and ROI `≥`),
      3. `nmin s1' s2' ≤ nmin s1 s2` (unforced partial-loss bound `total - max` is preserved). -/
theorem solve_grid_dominance (o1 o2 : ValidOdds)
    (step1 step2 min1 min2 k1 k2 : Nat)
    (hstep1 : 0 < step1) (hstep2 : 0 < step2)
    (hmin1 : min1 ≤ k1 * step1) (hmin2 : min2 ≤ k2 * step2) :
    let s1 := k1 * step1
    let s2 := k2 * step2
    let P := nmin (floorPayout o1 s1) (floorPayout o2 s2)
    let s1' := minStakeForPayout o1 step1 min1 P
    let s2' := minStakeForPayout o2 step2 min2 P
    s1' ≤ s1 ∧ s2' ≤ s2 ∧ s1' + s2' ≤ s1 + s2 ∧
    P ≤ floorPayout o1 s1' ∧ P ≤ floorPayout o2 s2' ∧
    nmin s1' s2' ≤ nmin s1 s2 := by
  intro s1 s2 P s1' s2'
  have ho1_pos : 0 < o1.num := by have := o1.den_pos; have := o1.gt_one; omega
  have ho2_pos : 0 < o2.num := by have := o2.den_pos; have := o2.gt_one; omega
  have hd1 : 0 < o1.num * step1 := nat_mul_pos ho1_pos hstep1
  have hd2 : 0 < o2.num * step2 := nat_mul_pos ho2_pos hstep2
  have hP1 : P ≤ floorPayout o1 s1 := by
    dsimp [P, nmin]; by_cases h : floorPayout o1 s1 ≤ floorPayout o2 s2
    · rw [if_pos h]; omega
    · rw [if_neg h]; omega
  have hP2 : P ≤ floorPayout o2 s2 := by
    dsimp [P, nmin]; by_cases h : floorPayout o1 s1 ≤ floorPayout o2 s2
    · rw [if_pos h]; omega
    · rw [if_neg h]; omega
  have hP1_mul : P * o1.den ≤ k1 * (o1.num * step1) := by
    have hm : P * o1.den ≤ s1 * o1.num := (nat_le_div_iff o1.den_pos).mp hP1
    have hcomm : s1 * o1.num = k1 * (o1.num * step1) := by
      dsimp [s1]
      rw [Nat.mul_assoc, Nat.mul_comm step1 o1.num]
    omega
  have hP2_mul : P * o2.den ≤ k2 * (o2.num * step2) := by
    have hm : P * o2.den ≤ s2 * o2.num := (nat_le_div_iff o2.den_pos).mp hP2
    have hcomm : s2 * o2.num = k2 * (o2.num * step2) := by
      dsimp [s2]
      rw [Nat.mul_assoc, Nat.mul_comm step2 o2.num]
    omega
  have hc1 : ceilDiv (P * o1.den) (o1.num * step1) ≤ k1 := (nat_ceil_div_le_iff hd1).mpr hP1_mul
  have hc2 : ceilDiv (P * o2.den) (o2.num * step2) ≤ k2 := (nat_ceil_div_le_iff hd2).mpr hP2_mul
  have hs1'_le : s1' ≤ s1 := by
    have hmul : ceilDiv (P * o1.den) (o1.num * step1) * step1 ≤ k1 * step1 :=
      nat_mul_le_mul_right step1 hc1
    dsimp [s1', minStakeForPayout, nmax]
    by_cases h : min1 ≤ ceilDiv (P * o1.den) (o1.num * step1) * step1
    · rw [if_pos h]; exact hmul
    · rw [if_neg h]; exact hmin1
  have hs2'_le : s2' ≤ s2 := by
    have hmul : ceilDiv (P * o2.den) (o2.num * step2) * step2 ≤ k2 * step2 :=
      nat_mul_le_mul_right step2 hc2
    dsimp [s2', minStakeForPayout, nmax]
    by_cases h : min2 ≤ ceilDiv (P * o2.den) (o2.num * step2) * step2
    · rw [if_pos h]; exact hmul
    · rw [if_neg h]; exact hmin2
  have hpay1 : P ≤ floorPayout o1 s1' := by
    apply (nat_le_div_iff o1.den_pos).mpr
    have hge_c : ceilDiv (P * o1.den) (o1.num * step1) * step1 ≤ s1' := by
      dsimp [s1', minStakeForPayout, nmax]
      by_cases h : min1 ≤ ceilDiv (P * o1.den) (o1.num * step1) * step1
      · rw [if_pos h]; omega
      · rw [if_neg h]; omega
    have hge_mul : ceilDiv (P * o1.den) (o1.num * step1) * step1 * o1.num ≤ s1' * o1.num :=
      nat_mul_le_mul_right o1.num hge_c
    have hceil := nat_ceil_div_ge (P * o1.den) hd1
    have hcomm : ceilDiv (P * o1.den) (o1.num * step1) * (o1.num * step1)
        = ceilDiv (P * o1.den) (o1.num * step1) * step1 * o1.num := by
      rw [Nat.mul_comm o1.num step1, ← Nat.mul_assoc]
    omega
  have hpay2 : P ≤ floorPayout o2 s2' := by
    apply (nat_le_div_iff o2.den_pos).mpr
    have hge_c : ceilDiv (P * o2.den) (o2.num * step2) * step2 ≤ s2' := by
      dsimp [s2', minStakeForPayout, nmax]
      by_cases h : min2 ≤ ceilDiv (P * o2.den) (o2.num * step2) * step2
      · rw [if_pos h]; omega
      · rw [if_neg h]; omega
    have hge_mul : ceilDiv (P * o2.den) (o2.num * step2) * step2 * o2.num ≤ s2' * o2.num :=
      nat_mul_le_mul_right o2.num hge_c
    have hceil := nat_ceil_div_ge (P * o2.den) hd2
    have hcomm : ceilDiv (P * o2.den) (o2.num * step2) * (o2.num * step2)
        = ceilDiv (P * o2.den) (o2.num * step2) * step2 * o2.num := by
      rw [Nat.mul_comm o2.num step2, ← Nat.mul_assoc]
    omega
  have hpart : nmin s1' s2' ≤ nmin s1 s2 := by
    dsimp [nmin]
    by_cases h1 : s1' ≤ s2' <;> by_cases h2 : s1 ≤ s2
    · rw [if_pos h1, if_pos h2]; omega
    · rw [if_pos h1, if_neg h2]; omega
    · rw [if_neg h1, if_pos h2]; omega
    · rw [if_neg h1, if_neg h2]; omega
  exact ⟨hs1'_le, hs2'_le, by omega, hpay1, hpay2, hpart⟩


-- ============================================================================
-- Section 3: Closed-Form Whole-Euro Interval for Fixed/Capped Leg 1 & Odds Move
-- ============================================================================

/-- Minimum strictly profitable whole-euro stake `e` for Leg 2 given Leg 1 fixed at `s1` cents
    and Leg 2 live odds `o2'`: `floor(s1 / (100 * (o2' - 1))) + 1`. -/
def minProfitableEuro (s1 : Nat) (o2' : ValidOdds) : Nat :=
  (s1 * o2'.den) / (100 * (o2'.num - o2'.den)) + 1

/-- Maximum strictly profitable whole-euro stake `e` for Leg 2 given Leg 1 fixed at `s1` cents
    at accepted odds `o1`: `floor((s1 * (o1 - 1) - 1/o1.den) / 100)` in exact integers. -/
def maxProfitableEuro (s1 : Nat) (o1 : ValidOdds) : Nat :=
  (s1 * (o1.num - o1.den) - 1) / (100 * o1.den)

/-- Exact closed-form rational inequality for Leg 1 fixed at `s1` cents (integer euros
    like `400` OR fractional cents like `413`) and whole-euro Leg 2 stake `s2 = 100 * e`:
    `s1 * o1 > s1 + 100*e ∧ 100*e * o2' > s1 + 100*e ↔ s1 / (o2' - 1) < 100*e < s1 * (o1 - 1)`. -/
theorem fixed_leg1_profitable_whole_euro_iff (o1 o2' : ValidOdds) (s1 e : Nat) :
    profitable2 o1 o2' s1 (100 * e) ↔
    (s1 * o2'.den < (100 * e) * (o2'.num - o2'.den) ∧
     (100 * e) * o1.den < s1 * (o1.num - o1.den)) := by
  unfold profitable2
  have h1 : o1.den ≤ o1.num := by have := o1.gt_one; omega
  have h2 : o2'.den ≤ o2'.num := by have := o2'.gt_one; omega
  have ha1 : s1 * (o1.num - o1.den) + s1 * o1.den = s1 * o1.num := nat_mul_sub_add s1 h1
  have ha2 : (100 * e) * (o2'.num - o2'.den) + (100 * e) * o2'.den = (100 * e) * o2'.num :=
    nat_mul_sub_add (100 * e) h2
  have hd1 : (s1 + 100 * e) * o1.den = s1 * o1.den + (100 * e) * o1.den :=
    Nat.add_mul s1 (100 * e) o1.den
  have hd2 : (s1 + 100 * e) * o2'.den = s1 * o2'.den + (100 * e) * o2'.den :=
    Nat.add_mul s1 (100 * e) o2'.den
  constructor
  · intro h
    have ⟨hA, hB⟩ := h
    exact ⟨by omega, by omega⟩
  · intro h
    have ⟨hA, hB⟩ := h
    exact ⟨by omega, by omega⟩

/-- Exact closed-form integer interval of profitable whole-euro stakes `e ∈ ℤ₊`:
    `profitable2 o1 o2' s1 (100 * e) ↔ minProfitableEuro s1 o2' ≤ e ∧ e ≤ maxProfitableEuro s1 o1`.
    Notice `1 ≤ e` is automatically enforced since `minProfitableEuro s1 o2' ≥ 1`. -/
theorem fixed_leg1_profitable_integer_bounds (o1 o2' : ValidOdds) (s1 e : Nat) :
    profitable2 o1 o2' s1 (100 * e) ↔
    (minProfitableEuro s1 o2' ≤ e ∧ e ≤ maxProfitableEuro s1 o1) := by
  rw [fixed_leg1_profitable_whole_euro_iff]
  unfold minProfitableEuro maxProfitableEuro
  have hD1 : 0 < 100 * o1.den := by have := o1.den_pos; omega
  have hD2 : 0 < 100 * (o2'.num - o2'.den) := by have := o2'.gt_one; omega
  have hcomm1 : (100 * e) * o1.den = e * (100 * o1.den) := by
    rw [Nat.mul_comm 100 e, Nat.mul_assoc]
  have hcomm2 : (100 * e) * (o2'.num - o2'.den) = e * (100 * (o2'.num - o2'.den)) := by
    rw [Nat.mul_comm 100 e, Nat.mul_assoc]
  constructor
  · intro h
    have ⟨hlo, hhi⟩ := h
    rw [hcomm2] at hlo
    rw [hcomm1] at hhi
    have hlo_div : (s1 * o2'.den) / (100 * (o2'.num - o2'.den)) < e :=
      (nat_div_lt_iff hD2).mpr hlo
    have hA_pos : 0 < s1 * (o1.num - o1.den) := by omega
    have hhi_le : e * (100 * o1.den) ≤ s1 * (o1.num - o1.den) - 1 := by omega
    have hhi_div : e ≤ (s1 * (o1.num - o1.den) - 1) / (100 * o1.den) :=
      (nat_le_div_iff hD1).mpr hhi_le
    exact ⟨by omega, hhi_div⟩
  · intro h
    have ⟨hlo, hhi⟩ := h
    have hlo_lt : (s1 * o2'.den) / (100 * (o2'.num - o2'.den)) < e := by omega
    have hlo_mul : s1 * o2'.den < e * (100 * (o2'.num - o2'.den)) :=
      (nat_div_lt_iff hD2).mp hlo_lt
    have he_pos : 1 ≤ e := Nat.succ_le_of_lt (Nat.lt_of_le_of_lt (Nat.zero_le _) hlo_lt)
    have hA_pos : 0 < s1 * (o1.num - o1.den) := by
      by_cases hA : s1 * (o1.num - o1.den) = 0
      · rw [hA] at hhi
        have hz : (0 - 1) / (100 * o1.den) = 0 := by
          have : (0 - 1) / (100 * o1.den) < 1 :=
            (nat_div_lt_iff hD1).mpr (by rw [Nat.one_mul]; omega)
          omega
        omega
      · omega
    have hhi_mul : e * (100 * o1.den) ≤ s1 * (o1.num - o1.den) - 1 :=
      (nat_le_div_iff hD1).mp hhi
    rw [hcomm2, hcomm1]
    exact ⟨by omega, by omega⟩

/-- Exact minimum whole-euro Leg 2 stake for ≥ 1 cent bookmaker-floored profit. -/
def minFloorEuro (s1 : Nat) (o2' : ValidOdds) : Nat :=
  ceilDiv ((s1 + 1) * o2'.den) (100 * (o2'.num - o2'.den))

/-- Exact maximum whole-euro Leg 2 stake for ≥ 1 cent bookmaker-floored profit. -/
def maxFloorEuro (s1 : Nat) (o1 : ValidOdds) : Nat :=
  (floorPayout o1 s1 - s1 - 1) / 100

/-- Exact closed-form integer interval for ≥ 1 cent bookmaker cent-floored profit
    given Leg 1 fixed at `s1` cents and whole-euro Leg 2 stake `100 * e`. -/
theorem fixed_leg1_floor_cent_profitable_bounds (o1 o2' : ValidOdds) (s1 e : Nat) :
    (s1 + 100 * e + 1 ≤ floorPayout o1 s1 ∧
     s1 + 100 * e + 1 ≤ floorPayout o2' (100 * e)) ↔
    (minFloorEuro s1 o2' ≤ e ∧ e ≤ maxFloorEuro s1 o1) := by
  unfold minFloorEuro maxFloorEuro floorPayout
  have hD2 : 0 < 100 * (o2'.num - o2'.den) := by have := o2'.gt_one; omega
  have h2 : o2'.den ≤ o2'.num := by have := o2'.gt_one; omega
  have ha2 : (100 * e) * (o2'.num - o2'.den) + (100 * e) * o2'.den = (100 * e) * o2'.num :=
    nat_mul_sub_add (100 * e) h2
  have hd2 : (s1 + 100 * e + 1) * o2'.den = (s1 + 1) * o2'.den + (100 * e) * o2'.den := by
    have hrw : s1 + 100 * e + 1 = (s1 + 1) + 100 * e := by omega
    rw [hrw, Nat.add_mul]
  have hcomm2 : (100 * e) * (o2'.num - o2'.den) = e * (100 * (o2'.num - o2'.den)) := by
    rw [Nat.mul_comm 100 e, Nat.mul_assoc]
  have hmin_pos : 1 ≤ ceilDiv ((s1 + 1) * o2'.den) (100 * (o2'.num - o2'.den)) := by
    have hnum_pos : 0 < (s1 + 1) * o2'.den := nat_mul_pos (by omega) o2'.den_pos
    have hge := nat_ceil_div_ge ((s1 + 1) * o2'.den) hD2
    cases h : ceilDiv ((s1 + 1) * o2'.den) (100 * (o2'.num - o2'.den)) with
    | zero => rw [h, Nat.zero_mul] at hge; omega
    | succ k => omega
  rw [nat_le_div_iff o2'.den_pos]
  constructor
  · intro h
    have ⟨h1, h2'⟩ := h
    have hlo_mul : (s1 + 1) * o2'.den ≤ e * (100 * (o2'.num - o2'.den)) := by omega
    have hlo : ceilDiv ((s1 + 1) * o2'.den) (100 * (o2'.num - o2'.den)) ≤ e :=
      (nat_ceil_div_le_iff hD2).mpr hlo_mul
    have hhi : e ≤ ((s1 * o1.num) / o1.den - s1 - 1) / 100 := by omega
    exact ⟨hlo, hhi⟩
  · intro h
    have ⟨hlo, hhi⟩ := h
    have hlo_mul : (s1 + 1) * o2'.den ≤ e * (100 * (o2'.num - o2'.den)) :=
      (nat_ceil_div_le_iff hD2).mp hlo
    have h2' : (s1 + 100 * e + 1) * o2'.den ≤ (100 * e) * o2'.num := by omega
    have he_pos : 1 ≤ e := by omega
    have h1 : s1 + 100 * e + 1 ≤ (s1 * o1.num) / o1.den := by omega
    exact ⟨h1, h2'⟩

/-- Leg 2 interval after applying both cent caps from `_account_bounds`.
    `none` represents a missing or invalid cap; it never grants an allowance. -/
def cappedFloorEuro (o1 o2 : ValidOdds) (s1 e : Nat) (stakeMax maxMinor : Option Nat) : Prop :=
  match stakeMax, maxMinor with
  | some a, some b => minFloorEuro s1 o2 ≤ e ∧ e ≤ min (maxFloorEuro s1 o1) (min a b / 100)
  | _, _ => False

/-- The capped interval is equivalent to evidence for both limits in cents
    and at least one full cent of net payout in each outcome. -/
theorem fixed_leg1_capped_floor_cent_iff (o1 o2 : ValidOdds) (s1 e : Nat)
    (stakeMax maxMinor : Option Nat) :
    cappedFloorEuro o1 o2 s1 e stakeMax maxMinor ↔
    (∃ a b, stakeMax = some a ∧ maxMinor = some b ∧ 100 * e ≤ a ∧ 100 * e ≤ b) ∧
    (s1 + 100 * e + 1 ≤ floorPayout o1 s1 ∧
     s1 + 100 * e + 1 ≤ floorPayout o2 (100 * e)) := by
  rw [fixed_leg1_floor_cent_profitable_bounds]
  cases stakeMax <;> cases maxMinor <;> simp [cappedFloorEuro]
  omega

/-- Exact Impossibility / Storno-Trigger Theorem (unbounded cap):
    No profitable whole-euro Leg 2 stake exists (forcing storno/abort) if and only if
    `maxProfitableEuro s1 o1 < minProfitableEuro s1 o2'`. -/
theorem fixed_leg1_no_profitable_euro_iff_storno (o1 o2' : ValidOdds) (s1 : Nat) :
    (¬ ∃ e : Nat, profitable2 o1 o2' s1 (100 * e)) ↔
    maxProfitableEuro s1 o1 < minProfitableEuro s1 o2' := by
  constructor
  · intro hno
    by_cases hlt : maxProfitableEuro s1 o1 < minProfitableEuro s1 o2'
    · exact hlt
    · exfalso
      apply hno
      refine ⟨minProfitableEuro s1 o2', (fixed_leg1_profitable_integer_bounds o1 o2' s1 _).mpr ⟨by omega, by omega⟩⟩
  · intro hlt hex
    have ⟨e, he⟩ := hex
    have hb := (fixed_leg1_profitable_integer_bounds o1 o2' s1 e).mp he
    omega

/-- Exact Capped Impossibility / Storno-Trigger Theorem:
    With Leg 2 capped at `e ≤ maxE` whole euros (from `min(legCapEuros, floor((totalCapCents - s1)/100))`),
    no profitable whole-euro hedge exists iff `nmin maxE (maxProfitableEuro s1 o1) < minProfitableEuro s1 o2'`. -/
theorem fixed_leg1_capped_no_profitable_euro_iff_storno (o1 o2' : ValidOdds) (s1 maxE : Nat) :
    (¬ ∃ e : Nat, e ≤ maxE ∧ profitable2 o1 o2' s1 (100 * e)) ↔
    nmin maxE (maxProfitableEuro s1 o1) < minProfitableEuro s1 o2' := by
  constructor
  · intro hno
    by_cases hlt : nmin maxE (maxProfitableEuro s1 o1) < minProfitableEuro s1 o2'
    · exact hlt
    · exfalso
      apply hno
      have hle_max : minProfitableEuro s1 o2' ≤ maxE := by
        dsimp [nmin] at hlt
        by_cases h : maxE ≤ maxProfitableEuro s1 o1
        · rw [if_pos h] at hlt; omega
        · rw [if_neg h] at hlt; omega
      have hle_hi : minProfitableEuro s1 o2' ≤ maxProfitableEuro s1 o1 := by
        dsimp [nmin] at hlt
        by_cases h : maxE ≤ maxProfitableEuro s1 o1
        · rw [if_pos h] at hlt; omega
        · rw [if_neg h] at hlt; omega
      exact ⟨minProfitableEuro s1 o2', hle_max,
             (fixed_leg1_profitable_integer_bounds o1 o2' s1 _).mpr ⟨by omega, hle_hi⟩⟩
  · intro hlt hex
    have ⟨e, hcap, he⟩ := hex
    have hb := (fixed_leg1_profitable_integer_bounds o1 o2' s1 e).mp he
    dsimp [nmin] at hlt
    by_cases h : maxE ≤ maxProfitableEuro s1 o1
    · rw [if_pos h] at hlt; omega
    · rw [if_neg h] at hlt; omega


-- ============================================================================
-- Section 4: Exact Minimax Loss-Minimizing Whole-Euro Hedge (No-Storno Fallback)
-- ============================================================================

/-- Signed cent-floored net PnL if Leg 1 wins (Leg 1 fixed at `s1` cents, Leg 2 at `e` euros). -/
def leg1FloorNet (s1 : Nat) (o1 : ValidOdds) (e : Nat) : Int :=
  (floorPayout o1 s1 : Int) - ((s1 + 100 * e : Nat) : Int)

/-- Signed cent-floored net PnL if Leg 2 wins (Leg 1 fixed at `s1` cents, Leg 2 at `e` euros). -/
def leg2FloorNet (s1 : Nat) (o2' : ValidOdds) (e : Nat) : Int :=
  (floorPayout o2' (100 * e) : Int) - ((s1 + 100 * e : Nat) : Int)

/-- Worst-case cent-floored net PnL over both outcomes. -/
def worstFloorNet (s1 : Nat) (o1 o2' : ValidOdds) (e : Nat) : Int :=
  worst2 (leg1FloorNet s1 o1 e) (leg2FloorNet s1 o2' e)

/-- Exact floor of equalized-payout whole-euro stake `floor(s1 * o1 / (100 * o2'))`. -/
def equalizedEuroFloor (s1 : Nat) (o1 o2' : ValidOdds) : Nat :=
  (s1 * o1.num * o2'.den) / (100 * o1.den * o2'.num)

/-- Exact ceiling of equalized-payout whole-euro stake `ceil(s1 * o1 / (100 * o2'))`. -/
def equalizedEuroCeil (s1 : Nat) (o1 o2' : ValidOdds) : Nat :=
  ceilDiv (s1 * o1.num * o2'.den) (100 * o1.den * o2'.num)

/-- Optimal minimax whole-euro hedge in `[1, maxE]` choosing the better of clamped floor/ceil. -/
def minimaxEuro (s1 : Nat) (o1 o2' : ValidOdds) (maxE : Nat) : Nat :=
  let cLo := clampNat (equalizedEuroFloor s1 o1 o2') 1 maxE
  let cHi := clampNat (equalizedEuroCeil s1 o1 o2') 1 maxE
  if worstFloorNet s1 o1 o2' cHi ≤ worstFloorNet s1 o1 o2' cLo then cLo else cHi

/-- Leg 1 net PnL is antitone (strictly decreasing by 100 cents per euro) in `e`. -/
theorem leg1FloorNet_antitone (s1 : Nat) (o1 : ValidOdds) {e1 e2 : Nat} (h : e1 ≤ e2) :
    leg1FloorNet s1 o1 e2 ≤ leg1FloorNet s1 o1 e1 := by
  unfold leg1FloorNet
  omega

/-- Leg 2 net PnL is monotone non-decreasing in `e` (since `o2' > 1`). -/
theorem leg2FloorNet_monotone (s1 : Nat) (o2' : ValidOdds) {e1 e2 : Nat} (h : e1 ≤ e2) :
    leg2FloorNet s1 o2' e1 ≤ leg2FloorNet s1 o2' e2 := by
  unfold leg2FloorNet floorPayout
  let k := e2 - e1
  have he2 : e2 = e1 + k := by omega
  have hnat : ((100 * e1) * o2'.num) / o2'.den + 100 * k ≤ ((100 * e2) * o2'.num) / o2'.den := by
    apply (nat_le_div_iff o2'.den_pos).mpr
    have h1 : (((100 * e1) * o2'.num) / o2'.den) * o2'.den ≤ (100 * e1) * o2'.num :=
      nat_floor_div_le _ o2'.den_pos
    have h2 : (100 * k) * o2'.den ≤ (100 * k) * o2'.num :=
      nat_mul_le_mul_left (100 * k) (by have := o2'.gt_one; omega)
    have hl : (((100 * e1) * o2'.num) / o2'.den + 100 * k) * o2'.den
        = (((100 * e1) * o2'.num) / o2'.den) * o2'.den + (100 * k) * o2'.den :=
      Nat.add_mul _ _ _
    have hr : (100 * e2) * o2'.num = (100 * e1) * o2'.num + (100 * k) * o2'.num := by
      rw [he2, Nat.mul_add, Nat.add_mul]
    omega
  omega

/-- For any `e ≤ equalizedEuroFloor`, Leg 2 is the bottleneck: `worstFloorNet = leg2FloorNet`. -/
private theorem worstFloorNet_eq_leg2_of_le_floor (s1 : Nat) (o1 o2' : ValidOdds) {e : Nat}
    (he : e ≤ equalizedEuroFloor s1 o1 o2') :
    worstFloorNet s1 o1 o2' e = leg2FloorNet s1 o2' e := by
  unfold worstFloorNet
  apply worst2_eq_right
  unfold leg1FloorNet leg2FloorNet floorPayout
  have ho2_pos : 0 < o2'.num := by have := o2'.den_pos; have := o2'.gt_one; omega
  have hD : 0 < 100 * o1.den * o2'.num := nat_mul_pos (by have := o1.den_pos; omega) ho2_pos
  have hmul : e * (100 * o1.den * o2'.num) ≤ s1 * o1.num * o2'.den :=
    (nat_le_div_iff hD).mp he
  have hcross : (100 * e * o2'.num) * o1.den ≤ (s1 * o1.num) * o2'.den := by
    have heq : (100 * e * o2'.num) * o1.den = e * (100 * o1.den * o2'.num) := by
      calc (100 * e * o2'.num) * o1.den
          = (e * 100 * o2'.num) * o1.den := by rw [Nat.mul_comm 100 e]
        _ = (e * 100) * (o2'.num * o1.den) := Nat.mul_assoc (e * 100) o2'.num o1.den
        _ = e * (100 * (o2'.num * o1.den)) := Nat.mul_assoc e 100 (o2'.num * o1.den)
        _ = e * (100 * (o1.den * o2'.num)) := by rw [Nat.mul_comm o2'.num o1.den]
        _ = e * (100 * o1.den * o2'.num) := by rw [← Nat.mul_assoc 100 o1.den o2'.num]
    omega
  have hdiv : (100 * e * o2'.num) / o2'.den ≤ (s1 * o1.num) / o1.den :=
    nat_div_le_div_of_mul_le o2'.den_pos o1.den_pos hcross
  omega

/-- For any `e ≥ equalizedEuroCeil`, Leg 1 is the bottleneck: `worstFloorNet = leg1FloorNet`. -/
private theorem worstFloorNet_eq_leg1_of_ge_ceil (s1 : Nat) (o1 o2' : ValidOdds) {e : Nat}
    (he : equalizedEuroCeil s1 o1 o2' ≤ e) :
    worstFloorNet s1 o1 o2' e = leg1FloorNet s1 o1 e := by
  unfold worstFloorNet
  apply worst2_eq_left
  unfold leg1FloorNet leg2FloorNet floorPayout
  have ho2_pos : 0 < o2'.num := by have := o2'.den_pos; have := o2'.gt_one; omega
  have hD : 0 < 100 * o1.den * o2'.num := nat_mul_pos (by have := o1.den_pos; omega) ho2_pos
  have hmul : s1 * o1.num * o2'.den ≤ e * (100 * o1.den * o2'.num) :=
    (nat_ceil_div_le_iff hD).mp he
  have hcross : (s1 * o1.num) * o2'.den ≤ (100 * e * o2'.num) * o1.den := by
    have heq : (100 * e * o2'.num) * o1.den = e * (100 * o1.den * o2'.num) := by
      calc (100 * e * o2'.num) * o1.den
          = (e * 100 * o2'.num) * o1.den := by rw [Nat.mul_comm 100 e]
        _ = (e * 100) * (o2'.num * o1.den) := Nat.mul_assoc (e * 100) o2'.num o1.den
        _ = e * (100 * (o2'.num * o1.den)) := Nat.mul_assoc e 100 (o2'.num * o1.den)
        _ = e * (100 * (o1.den * o2'.num)) := by rw [Nat.mul_comm o2'.num o1.den]
        _ = e * (100 * o1.den * o2'.num) := by rw [← Nat.mul_assoc 100 o1.den o2'.num]
    omega
  have hdiv : (s1 * o1.num) / o1.den ≤ (100 * e * o2'.num) / o2'.den :=
    nat_div_le_div_of_mul_le o1.den_pos o2'.den_pos hcross
  omega

/-- Unconstrained Minimax Optimality Theorem:
    Over ALL non-negative integers `e : Nat`, the worst-case cent-floored net PnL is
    maximized at either `equalizedEuroFloor` or `equalizedEuroCeil`. -/
theorem minimax_unconstrained_floor_or_ceil (s1 : Nat) (o1 o2' : ValidOdds) (e : Nat) :
    worstFloorNet s1 o1 o2' e ≤
    best2 (worstFloorNet s1 o1 o2' (equalizedEuroFloor s1 o1 o2'))
          (worstFloorNet s1 o1 o2' (equalizedEuroCeil s1 o1 o2')) := by
  have ho2_pos : 0 < o2'.num := by have := o2'.den_pos; have := o2'.gt_one; omega
  have hD : 0 < 100 * o1.den * o2'.num := nat_mul_pos (by have := o1.den_pos; omega) ho2_pos
  have hgap : equalizedEuroCeil s1 o1 o2' ≤ equalizedEuroFloor s1 o1 o2' + 1 :=
    nat_ceil_div_le_floor_succ _ hD
  by_cases hle : e ≤ equalizedEuroFloor s1 o1 o2'
  · have h1 := worstFloorNet_eq_leg2_of_le_floor s1 o1 o2' hle
    have h2 := worstFloorNet_eq_leg2_of_le_floor s1 o1 o2' (Nat.le_refl _)
    have hm := leg2FloorNet_monotone s1 o2' hle
    have hb := best2_ge_left (worstFloorNet s1 o1 o2' (equalizedEuroFloor s1 o1 o2'))
                             (worstFloorNet s1 o1 o2' (equalizedEuroCeil s1 o1 o2'))
    omega
  · have hge : equalizedEuroCeil s1 o1 o2' ≤ e := by omega
    have h1 := worstFloorNet_eq_leg1_of_ge_ceil s1 o1 o2' hge
    have h2 := worstFloorNet_eq_leg1_of_ge_ceil s1 o1 o2' (Nat.le_refl _)
    have hm := leg1FloorNet_antitone s1 o1 hge
    have hb := best2_ge_right (worstFloorNet s1 o1 o2' (equalizedEuroFloor s1 o1 o2'))
                              (worstFloorNet s1 o1 o2' (equalizedEuroCeil s1 o1 o2'))
    omega

/-- Global Capped Minimax Optimality Theorem (certifies `execution.js:bestCounterpart`):
    For ANY cap `1 ≤ maxE` and ANY admissible whole-euro hedge `1 ≤ e ≤ maxE`:
      1. `1 ≤ minimaxEuro s1 o1 o2' maxE ≤ maxE` (respects whole-euro lower & cap bounds),
      2. `worstFloorNet s1 o1 o2' e ≤ worstFloorNet s1 o1 o2' (minimaxEuro s1 o1 o2' maxE)`
         (globally maximizes worst-case net PnL / minimizes worst-case loss when storno is unavailable). -/
theorem minimax_capped_global_optimal (s1 : Nat) (o1 o2' : ValidOdds) {maxE : Nat} (hmax : 1 ≤ maxE) :
    let eStar := minimaxEuro s1 o1 o2' maxE
    (1 ≤ eStar ∧ eStar ≤ maxE) ∧
    ∀ e : Nat, 1 ≤ e → e ≤ maxE →
      worstFloorNet s1 o1 o2' e ≤ worstFloorNet s1 o1 o2' eStar := by
  dsimp only
  have ho2_pos : 0 < o2'.num := by have := o2'.den_pos; have := o2'.gt_one; omega
  have hD : 0 < 100 * o1.den * o2'.num := nat_mul_pos (by have := o1.den_pos; omega) ho2_pos
  let ef := equalizedEuroFloor s1 o1 o2'
  let ec := equalizedEuroCeil s1 o1 o2'
  have hef_le_ec : ef ≤ ec := nat_floor_le_ceil_div _ hD
  have hgap : ec ≤ ef + 1 := nat_ceil_div_le_floor_succ _ hD
  let cLo := clampNat ef 1 maxE
  let cHi := clampNat ec 1 maxE
  have hcLo_bounds : 1 ≤ cLo ∧ cLo ≤ maxE := by
    dsimp [cLo, clampNat, nmin, nmax]
    by_cases h1 : 1 ≤ ef
    · rw [if_pos h1]
      by_cases h2 : maxE ≤ ef
      · rw [if_pos h2]; omega
      · rw [if_neg h2]; omega
    · rw [if_neg h1]
      by_cases h2 : maxE ≤ 1
      · rw [if_pos h2]; omega
      · rw [if_neg h2]; omega
  have hcHi_bounds : 1 ≤ cHi ∧ cHi ≤ maxE := by
    dsimp [cHi, clampNat, nmin, nmax]
    by_cases h1 : 1 ≤ ec
    · rw [if_pos h1]
      by_cases h2 : maxE ≤ ec
      · rw [if_pos h2]; omega
      · rw [if_neg h2]; omega
    · rw [if_neg h1]
      by_cases h2 : maxE ≤ 1
      · rw [if_pos h2]; omega
      · rw [if_neg h2]; omega
  have hstar_ge : ∀ x : Int, x ≤ best2 (worstFloorNet s1 o1 o2' cLo) (worstFloorNet s1 o1 o2' cHi) →
      x ≤ worstFloorNet s1 o1 o2' (minimaxEuro s1 o1 o2' maxE) := by
    intro x hx
    dsimp [minimaxEuro, best2, cLo, cHi, ef, ec] at hx ⊢
    by_cases hcmp : worstFloorNet s1 o1 o2' (clampNat (equalizedEuroCeil s1 o1 o2') 1 maxE) ≤
                    worstFloorNet s1 o1 o2' (clampNat (equalizedEuroFloor s1 o1 o2') 1 maxE)
    · rw [if_pos hcmp]
      by_cases h2 : worstFloorNet s1 o1 o2' (clampNat (equalizedEuroFloor s1 o1 o2') 1 maxE) ≤
                    worstFloorNet s1 o1 o2' (clampNat (equalizedEuroCeil s1 o1 o2') 1 maxE)
      · rw [if_pos h2] at hx; omega
      · rw [if_neg h2] at hx; omega
    · rw [if_neg hcmp]
      have hle : worstFloorNet s1 o1 o2' (clampNat (equalizedEuroFloor s1 o1 o2') 1 maxE) ≤
                 worstFloorNet s1 o1 o2' (clampNat (equalizedEuroCeil s1 o1 o2') 1 maxE) := by omega
      rw [if_pos hle] at hx; omega
  constructor
  · dsimp [minimaxEuro]
    by_cases hcmp : worstFloorNet s1 o1 o2' cHi ≤ worstFloorNet s1 o1 o2' cLo
    · dsimp [cLo, cHi, ef, ec] at hcmp ⊢
      rw [if_pos hcmp]; exact hcLo_bounds
    · dsimp [cLo, cHi, ef, ec] at hcmp ⊢
      rw [if_neg hcmp]; exact hcHi_bounds
  · intro e he1 he2
    apply hstar_ge
    by_cases hlow : ef < 1
    · -- Peak lies ≤ 1, so ec ≤ 1 and cHi = 1; all admissible e ≥ 1 ≥ ec
      have hec_le1 : ec ≤ 1 := by omega
      have hcHi_eq : cHi = 1 := by
        dsimp [cHi, clampNat, nmin, nmax]
        by_cases h1 : 1 ≤ ec
        · rw [if_pos h1]
          by_cases h2 : maxE ≤ ec
          · rw [if_pos h2]; omega
          · rw [if_neg h2]; omega
        · rw [if_neg h1]
          by_cases h2 : maxE ≤ 1
          · rw [if_pos h2]; omega
          · rw [if_neg h2]
      have hge_e : ec ≤ e := by omega
      have hge_1 : ec ≤ cHi := by omega
      have hw_e := worstFloorNet_eq_leg1_of_ge_ceil s1 o1 o2' hge_e
      have hw_c := worstFloorNet_eq_leg1_of_ge_ceil s1 o1 o2' hge_1
      have hm := leg1FloorNet_antitone s1 o1 (by omega : cHi ≤ e)
      have hb := best2_ge_right (worstFloorNet s1 o1 o2' cLo) (worstFloorNet s1 o1 o2' cHi)
      omega
    · by_cases hhigh : maxE < ec
      · -- Peak lies ≥ maxE, so maxE ≤ ef and cLo = maxE; all admissible e ≤ maxE ≤ ef
        have hmax_le_ef : maxE ≤ ef := by omega
        have hcLo_eq : cLo = maxE := by
          dsimp [cLo, clampNat, nmin, nmax]
          rw [if_pos (by omega : 1 ≤ ef), if_pos hmax_le_ef]
        have hle_e : e ≤ ef := by omega
        have hle_c : cLo ≤ ef := by omega
        have hw_e := worstFloorNet_eq_leg2_of_le_floor s1 o1 o2' hle_e
        have hw_c := worstFloorNet_eq_leg2_of_le_floor s1 o1 o2' hle_c
        have hm := leg2FloorNet_monotone s1 o2' (by omega : e ≤ cLo)
        have hb := best2_ge_left (worstFloorNet s1 o1 o2' cLo) (worstFloorNet s1 o1 o2' cHi)
        omega
      · -- Both ef and ec lie inside [1, maxE], so cLo = ef and cHi = ec
        have hcLo_eq : cLo = ef := by
          dsimp [cLo, clampNat, nmin, nmax]
          rw [if_pos (by omega : 1 ≤ ef)]
          by_cases h2 : maxE ≤ ef
          · rw [if_pos h2]; omega
          · rw [if_neg h2]
        have hcHi_eq : cHi = ec := by
          dsimp [cHi, clampNat, nmin, nmax]
          rw [if_pos (by omega : 1 ≤ ec)]
          by_cases h2 : maxE ≤ ec
          · rw [if_pos h2]; omega
          · rw [if_neg h2]
        rw [hcLo_eq, hcHi_eq]
        exact minimax_unconstrained_floor_or_ceil s1 o1 o2' e

/-- Concrete Fractional-Cents & Odds-Move Cliff Theorem (`4.13 €` accepted on Leg 1 @ `2.00`):
    - Before move (`o2 = 2.10`): `e = 4` (`4 €`) is the UNIQUE profitable whole euro (`+13` cents).
    - After drop (`o2' = 1.90`): `minProfitableEuro = 5 > maxProfitableEuro = 4`, so NO profitable
      whole euro exists (forces storno!), AND if storno is unavailable, the unique minimax
      loss-minimizing whole euro in `[1, 15]` is `e* = 4` (`-53` cents vs `-87` cents at `e = 5`). -/
theorem example_413_odds_move_storno_and_minimax :
    let o1  : ValidOdds := ⟨200, 100, by omega, by omega⟩
    let o2  : ValidOdds := ⟨210, 100, by omega, by omega⟩
    let o2' : ValidOdds := ⟨190, 100, by omega, by omega⟩
    (minProfitableEuro 413 o2 = 4 ∧ maxProfitableEuro 413 o1 = 4 ∧
     worstFloorNet 413 o1 o2 4 = 13) ∧
    (minProfitableEuro 413 o2' = 5 ∧ maxProfitableEuro 413 o1 = 4 ∧
     ¬ ∃ e : Nat, profitable2 o1 o2' 413 (100 * e)) ∧
    (minimaxEuro 413 o1 o2' 15 = 4 ∧
     worstFloorNet 413 o1 o2' 4 = -53 ∧
     worstFloorNet 413 o1 o2' 5 = -87) := by
  intro o1 o2 o2'
  refine ⟨by dsimp only [o1, o2, minProfitableEuro, maxProfitableEuro, worstFloorNet, worst2,
                         leg1FloorNet, leg2FloorNet, floorPayout]; decide,
          ⟨by dsimp only [o2', minProfitableEuro],
           by dsimp only [o1, maxProfitableEuro],
           (fixed_leg1_no_profitable_euro_iff_storno o1 o2' 413).mpr
             (by dsimp only [o1, o2', minProfitableEuro, maxProfitableEuro]; decide)⟩,
          by dsimp only [o1, o2', minimaxEuro, clampNat, nmin, nmax, equalizedEuroFloor,
                         equalizedEuroCeil, ceilDiv, worstFloorNet, worst2,
                         leg1FloorNet, leg2FloorNet, floorPayout]; decide⟩

/-- Concrete Counterexample Certifying `execution.js` Bug #1 (`floorCent` `1e-6` epsilon):
    Leg 1 fixed at `1.00 €` (`100` cents) @ `3.01`, Leg 2 live odds `2.009999995` (`401999999/200000000`):
    - At `e = 1`: exact cent-floored worst net is `0` cents (NOT profitable!).
    - At `e = 2`: exact cent-floored worst net is `+1` cent (ONLY profitable whole euro!).
    - Therefore `minimaxEuro 100 o1 o2' 15 = 2` (baseline `execution.js` falsely picked `1`!). -/
theorem counterexample_execution_js_epsilon_suboptimal :
    let o1  : ValidOdds := ⟨301, 100, by omega, by omega⟩
    let o2' : ValidOdds := ⟨401999999, 200000000, by omega, by omega⟩
    worstFloorNet 100 o1 o2' 1 = 0 ∧
    worstFloorNet 100 o1 o2' 2 = 1 ∧
    minFloorEuro 100 o2' = 2 ∧
    maxFloorEuro 100 o1 = 2 ∧
    minimaxEuro 100 o1 o2' 15 = 2 := by
  intro o1 o2'
  dsimp only [o1, o2', worstFloorNet, worst2, leg1FloorNet, leg2FloorNet, floorPayout,
              minFloorEuro, maxFloorEuro, ceilDiv, minimaxEuro, clampNat, nmin, nmax,
              equalizedEuroFloor, equalizedEuroCeil]
  decide

/-- Exact lower endpoint for the second leg at an arbitrary target of z cents.
    Using it instead of the equal-payout tie-break minimizes total stake at
    fixed first stake and target. Reducing the second stake preserves leg 1. -/
theorem r21_leg2_minimum_at_target (o : ValidOdds) (s1 e z : Nat) :
    (s1 + 100 * e + z ≤ floorPayout o (100 * e)) ↔
    (ceilDiv ((s1 + z) * o.den) (100 * (o.num - o.den)) ≤ e) := by
  unfold floorPayout
  have hd : 0 < 100 * (o.num - o.den) := by have := o.gt_one; omega
  have hle : o.den ≤ o.num := by have := o.gt_one; omega
  have hnum : (100 * e) * (o.num - o.den) + (100 * e) * o.den = (100 * e) * o.num :=
    nat_mul_sub_add (100 * e) hle
  have hden : (s1 + 100 * e + z) * o.den = (s1 + z) * o.den + (100 * e) * o.den := by
    have hr : s1 + 100 * e + z = (s1 + z) + 100 * e := by omega
    rw [hr, Nat.add_mul]
  have hcomm : (100 * e) * (o.num - o.den) = e * (100 * (o.num - o.den)) := by
    rw [Nat.mul_comm 100 e, Nat.mul_assoc]
  rw [nat_le_div_iff o.den_pos, nat_ceil_div_le_iff hd]
  omega

/-- R21: a whole-euro certificate is sufficient only after both integer
    floor inequalities, not merely when continuous implied ROI is positive. -/
theorem r21_pair_floor_safety (o1 o2 : ValidOdds) (e1 e2 : Nat)
    (hcap : e1 + e2 ≤ 15)
    (h1 : (100 * e1 + 100 * e2 + 1) * o1.den ≤ 100 * e1 * o1.num)
    (h2 : (100 * e1 + 100 * e2 + 1) * o2.den ≤ 100 * e2 * o2.num) :
    100 * e1 + 100 * e2 ≤ 1500 ∧
    100 * e1 + 100 * e2 + 1 ≤ floorPayout o1 (100 * e1) ∧
    100 * e1 + 100 * e2 + 1 ≤ floorPayout o2 (100 * e2) := by
  exact ⟨by omega, (whole_euro_strict_floor_profit2_iff o1 o2 e1 e2).mpr ⟨h1, h2⟩⟩

/-! LIVE pilot only: keep the full first fill at its accepted price. The
    caller supplies the remaining whole-euro ceiling after all caps. -/
def pilotEligible (s : Nat) (a b : ValidOdds) (bp e : Nat) : Bool :=
  let net := worstFloorNet s a b e
  decide (0 < e ∧ 0 < net ∧ (↑(bp * (s + 100 * e)) : Int) ≤ net * 10000)

def pilotBetter (s : Nat) (a b : ValidOdds) (i j : Nat) : Bool :=
  let x := worstFloorNet s a b i
  let y := worstFloorNet s a b j
  let lhs := x * ↑(s + 100 * j)
  let rhs := y * ↑(s + 100 * i)
  decide (rhs < lhs ∨ (lhs = rhs ∧ y < x))

/-- Ascending scan as in `fixed_hedge_cents`; zero signals no permissible stake. -/
def pilotHedge (s : Nat) (a b : ValidOdds) (bp : Nat) : Nat → Nat
  | 0 => 0
  | n + 1 =>
    let prev := pilotHedge s a b bp n
    if pilotEligible s a b bp (n + 1) && (prev == 0 || pilotBetter s a b (n + 1) prev)
    then n + 1 else prev

theorem pilot_hedge_bounds (s : Nat) (a b : ValidOdds) (bp cap : Nat) :
    pilotHedge s a b bp cap ≤ cap ∧
    (pilotHedge s a b bp cap ≠ 0 → pilotEligible s a b bp (pilotHedge s a b bp cap) = true) ∧
    (∀ e, 0 < e → e ≤ cap → pilotEligible s a b bp e = true → pilotHedge s a b bp cap ≠ 0) := by
  induction cap with
  | zero =>
    simp only [pilotHedge]
    exact ⟨by omega, by intro h; contradiction, by intros; omega⟩
  | succ n ih =>
    simp only [pilotHedge]
    split
    · rename_i h
      exact ⟨by omega, fun _ => ((Bool.and_eq_true _ _).mp h).1, by intros; omega⟩
    · rename_i h
      refine ⟨by omega, ih.2.1, ?_⟩
      intro e pos bound good empty
      by_cases last : e = n + 1
      · subst e
        simp [empty, good] at h
      · exact ih.2.2 e pos (by omega) good empty

/-- If the approved stake remains eligible and strictly first in the pilot
    ranking for this fill, every scan at the same prices and cap returns it. -/
theorem pilot_hedge_stable (s : Nat) (a b : ValidOdds) (bp cap e : Nat)
    (pos : 0 < e) (bound : e ≤ cap) (good : pilotEligible s a b bp e = true)
    (best : ∀ j, 0 < j → j ≤ cap → j ≠ e → pilotEligible s a b bp j = true →
      pilotBetter s a b e j = true ∧ pilotBetter s a b j e = false) :
    pilotHedge s a b bp cap = e := by
  induction cap with
  | zero => omega
  | succ n ih =>
    rw [pilotHedge]
    by_cases last : e = n + 1
    · subst e
      have prev := pilot_hedge_bounds s a b bp n
      by_cases empty : pilotHedge s a b bp n = 0
      · simp [empty, good]
      · have win := (best _ (Nat.pos_of_ne_zero empty) (by omega) (by omega) (prev.2.1 empty)).1
        simp [good, win]
    · have kept := ih (by omega) (fun j hj lim => best j hj (by omega))
      by_cases ok : pilotEligible s a b bp (n + 1) = true
      · have lose := (best (n + 1) (by omega) (by omega) (by omega) ok).2
        simp [kept, lose, Nat.ne_of_gt pos]
      · simp [kept, ok]

/-- 3.04 / 1.69: 7 cents on five euros qualifies; 8 on six does not. -/
theorem pilot_floor_vs_minimax :
    let a : ValidOdds := ⟨304, 100, by decide, by decide⟩
    let b : ValidOdds := ⟨169, 100, by decide, by decide⟩
    pilotHedge 200 a b 140 4 = 3 ∧ pilotHedge 200 a b 141 4 = 0 ∧
    minimaxEuro 200 a b 4 = 4 ∧ worstFloorNet 200 a b 3 = 7 ∧ worstFloorNet 200 a b 4 = 8 := by
  decide

/-! L7: credit and refund are disjoint. Fees are total costs still to
    deduct in this outcome. The historical 15-euro and gross results above
    remain independent of this certificate. -/
def liveNet (credit refund fee total : Nat) : Int :=
  (credit : Int) + ↑refund - ↑fee - ↑total

def liveFloor (net : Int) (total bp : Nat) : Prop :=
  0 < net ∧ (↑(bp * total) : Int) ≤ net * 10000

theorem live_worst_iff (x y : Int) (total bp : Nat) :
    liveFloor (worst2 x y) total bp ↔ liveFloor x total bp ∧ liveFloor y total bp := by
  unfold liveFloor worst2
  split <;> omega

theorem live_refund_veto (refund fee total bp : Nat) (h : refund ≤ total) :
    ¬ liveFloor (liveNet 0 refund fee total) total bp := by
  unfold liveFloor liveNet
  omega

def livePairNet (a b : ValidOdds) (i j f g : Nat) : Int :=
  let total := 100 * i + 100 * j
  worst2 (liveNet (floorPayout a (100 * i)) 0 f total)
         (liveNet (floorPayout b (100 * j)) 0 g total)

def liveKnownFloor (a b : ValidOdds) (i j bp : Nat) (costs : Option (Nat × Nat)) : Bool :=
  match costs with
  | none => false
  | some (f, g) =>
    let net := livePairNet a b i j f g
    decide (0 < net ∧ (↑(bp * (100 * i + 100 * j)) : Int) ≤ net * 10000)

theorem live_missing_cost_veto (a b : ValidOdds) (i j bp : Nat) :
    liveKnownFloor a b i j bp none = false := by rfl

theorem live_pair_iff (a b : ValidOdds) (i j bp f g : Nat) :
    liveKnownFloor a b i j bp (some (f, g)) = true ↔
      liveFloor (liveNet (floorPayout a (100 * i)) 0 f (100 * i + 100 * j)) (100 * i + 100 * j) bp ∧
      liveFloor (liveNet (floorPayout b (100 * j)) 0 g (100 * i + 100 * j)) (100 * i + 100 * j) bp := by
  rw [← live_worst_iff]
  simp [liveKnownFloor, livePairNet, liveFloor]

def liveEuros : Nat → List Nat
  | 0 => []
  | n + 1 => (n + 1) :: liveEuros n

private theorem mem_liveEuros (i cap : Nat) :
    i ∈ liveEuros cap ↔ 0 < i ∧ i ≤ cap := by
  induction cap with
  | zero =>
    change i ∈ ([] : List Nat) ↔ 0 < i ∧ i ≤ 0
    constructor
    · intro h; cases h
    · intro h
      exact False.elim (Nat.lt_irrefl 0 (Nat.lt_of_lt_of_le h.1 h.2))
  | succ n ih =>
    rw [liveEuros, List.mem_cons, ih]
    omega

/-- Whole-euro domain. The gate can also reject additional settlement
    outcomes. Set both left bounds to the accepted stake for repricing. -/
def liveGrid (cap lo hi ro rh : Nat) (gate : Nat → Nat → Bool) : List (Nat × Nat) :=
  ((liveEuros cap).flatMap fun i => (liveEuros cap).map fun j => (i, j)).filter fun p =>
    decide (cap ≤ 45 ∧ p.1 + p.2 ≤ cap ∧ lo ≤ p.1 ∧ p.1 ≤ hi ∧
            ro ≤ p.2 ∧ p.2 ≤ rh ∧ gate p.1 p.2 = true)

/-- No skipped candidate, including ties and nonuniform tariffs; an empty
    grid therefore rules out every permissible pair, also for a fixed fill. -/
theorem live_grid_complete (cap lo hi ro rh i j : Nat) (gate : Nat → Nat → Bool) :
    (i, j) ∈ liveGrid cap lo hi ro rh gate ↔
    0 < i ∧ 0 < j ∧ cap ≤ 45 ∧ i + j ≤ cap ∧ lo ≤ i ∧ i ≤ hi ∧
    ro ≤ j ∧ j ≤ rh ∧ gate i j = true := by
  unfold liveGrid
  rw [List.mem_filter, decide_eq_true_eq]
  constructor
  · intro h
    cases List.mem_flatMap.mp h.1 with
    | intro u hu =>
      cases List.mem_map.mp hu.2 with
      | intro v hv =>
        have eq : (u, v) = (i, j) := hv.2
        have hi := ((mem_liveEuros _ _).mp hu.1).1
        have hj := ((mem_liveEuros _ _).mp hv.1).1
        cases eq
        exact ⟨hi, hj, h.2⟩
  · intro h
    have bound : i + j ≤ cap := h.2.2.2.1
    have hi := (mem_liveEuros i cap).mpr ⟨h.1, by omega⟩
    have hj := (mem_liveEuros j cap).mpr ⟨h.2.1, by omega⟩
    exact ⟨List.mem_flatMap.mpr ⟨i, hi, List.mem_map.mpr ⟨j, hj, rfl⟩⟩, h.2.2⟩

theorem live_cent_cliff :
    let a : ValidOdds := ⟨202, 100, by decide, by decide⟩
    liveKnownFloor a a 1 1 100 (some (0, 0)) = true ∧
    liveKnownFloor a a 1 1 100 (some (1, 0)) = false ∧
    livePairNet a a 1 1 0 2 = 0 := by
  decide

/-! Pilot v2 supplementary limits: fixed ceilings (25 EUR total, 24 EUR per leg,
    3 tickets per bookmaker/day, 25 EUR attempt loss, 1000 EUR daily loss,
    100 bp = 1% net ROI floor). Stored owner policy may only narrow these. -/

structure PilotV2Limits where
  totalCents : Nat
  legCents : Nat
  dailyTickets : Nat
  attemptLossCents : Nat
  dailyLossCents : Nat
  minRoiBp : Nat
  deriving Repr, DecidableEq

def pilotV2HardLimits : PilotV2Limits :=
  { totalCents := 2500
    legCents := 2400
    dailyTickets := 3
    attemptLossCents := 2500
    dailyLossCents := 100000
    minRoiBp := 100 }

def pilotV2NarrowLimits (policyMaxEur policyDaily policyMinRoiBp : Nat) : PilotV2Limits :=
  let total := min (policyMaxEur * 100) 2500
  { totalCents := total
    legCents := if total ≤ 100 then 0 else min 2400 (total - 100)
    dailyTickets := min 3 policyDaily
    attemptLossCents := 2500
    dailyLossCents := 100000
    minRoiBp := max policyMinRoiBp 100 }

def pilotV2StakesValid (lim : PilotV2Limits) (e1 e2 : Nat) (costs : Option (Nat × Nat)) : Bool :=
  match costs with
  | none => false
  | some (c1, c2) =>
      decide (1 ≤ e1 ∧ 1 ≤ e2 ∧
        100 * e1 ≤ lim.legCents ∧ 100 * e2 ≤ lim.legCents ∧
        100 * e1 + 100 * e2 ≤ lim.totalCents ∧
        100 * e1 + 100 * e2 + c1 + c2 ≤ lim.attemptLossCents)

def pilotV2NetAdmissible (lim : PilotV2Limits) (a b : ValidOdds) (e1 e2 : Nat)
    (costs : Option (Nat × Nat)) : Bool :=
  pilotV2StakesValid lim e1 e2 costs &&
    liveKnownFloor a b e1 e2 (max lim.minRoiBp 100) (costs.map fun c => (c.1 + c.2, c.1 + c.2))

theorem pilotV2_policy_only_narrows (policyMaxEur policyDaily policyMinRoiBp : Nat) :
    let l := pilotV2NarrowLimits policyMaxEur policyDaily policyMinRoiBp
    l.totalCents ≤ 2500 ∧
    l.legCents ≤ 2400 ∧
    l.dailyTickets ≤ 3 ∧
    l.attemptLossCents = 2500 ∧
    l.dailyLossCents = 100000 ∧
    100 ≤ l.minRoiBp ∧
    (l.totalCents < 200 → ∀ e1 e2 costs, pilotV2StakesValid l e1 e2 costs = false) := by
  dsimp only [pilotV2NarrowLimits]
  refine ⟨by omega, ?_, by omega, rfl, rfl, by omega, ?_⟩
  · split <;> omega
  · intro hlt e1 e2 costs
    cases costs with
    | none => rfl
    | some c =>
      simp only [pilotV2StakesValid, decide_eq_false_iff_not]
      intro hok
      omega

theorem pilotV2_stakes_bounds (pMax pDaily pBp e1 e2 : Nat) (costs : Option (Nat × Nat))
    (h : pilotV2StakesValid (pilotV2NarrowLimits pMax pDaily pBp) e1 e2 costs = true) :
    1 ≤ e1 ∧ e1 ≤ 24 ∧ 1 ≤ e2 ∧ e2 ≤ 24 ∧ e1 + e2 ≤ 25 ∧
    ∃ c1 c2, costs = some (c1, c2) ∧ 100 * e1 + 100 * e2 + c1 + c2 ≤ 2500 := by
  cases costs with
  | none => cases h
  | some c =>
    cases c with
    | mk c1 c2 =>
      simp only [pilotV2StakesValid, pilotV2NarrowLimits, decide_eq_true_eq] at h
      have ⟨he1, he2, hl1, hl2, htot, hloss⟩ := h
      have hleg : (if min (pMax * 100) 2500 ≤ 100 then 0 else min 2400 (min (pMax * 100) 2500 - 100)) ≤ 2400 := by
        split <;> omega
      exact ⟨he1, by omega, he2, by omega, by omega, c1, c2, rfl, hloss⟩

theorem pilotV2_net_roi_floor_exact (pMax pDaily pBp : Nat) (a b : ValidOdds) (e1 e2 : Nat)
    (costs : Option (Nat × Nat))
    (h : pilotV2NetAdmissible (pilotV2NarrowLimits pMax pDaily pBp) a b e1 e2 costs = true) :
    1 ≤ e1 ∧ e1 ≤ 24 ∧ 1 ≤ e2 ∧ e2 ≤ 24 ∧ e1 + e2 ≤ 25 ∧
    ∃ c1 c2, costs = some (c1, c2) ∧ 100 * e1 + 100 * e2 + c1 + c2 ≤ 2500 ∧
      liveFloor (liveNet (floorPayout a (100 * e1)) 0 (c1 + c2) (100 * e1 + 100 * e2))
        (100 * e1 + 100 * e2) (max pBp 100) ∧
      liveFloor (liveNet (floorPayout b (100 * e2)) 0 (c1 + c2) (100 * e1 + 100 * e2))
        (100 * e1 + 100 * e2) (max pBp 100) := by
  simp only [pilotV2NetAdmissible, Bool.and_eq_true] at h
  have ⟨he1, he1m, he2, he2m, hsum, c1, c2, hcosts, hloss⟩ :=
    pilotV2_stakes_bounds pMax pDaily pBp e1 e2 costs h.1
  have hfloor := h.2
  rw [hcosts] at hfloor
  simp only [Option.map] at hfloor
  have hbp : max (pilotV2NarrowLimits pMax pDaily pBp).minRoiBp 100 = max pBp 100 := by
    dsimp only [pilotV2NarrowLimits]; omega
  rw [hbp] at hfloor
  have ⟨hf1, hf2⟩ := (live_pair_iff a b e1 e2 (max pBp 100) (c1 + c2) (c1 + c2)).mp hfloor
  exact ⟨he1, he1m, he2, he2m, hsum, c1, c2, hcosts, hloss, hf1, hf2⟩

theorem pilotV2_missing_costs_always_vetoed (lim : PilotV2Limits) (a b : ValidOdds) (e1 e2 : Nat) :
    pilotV2StakesValid lim e1 e2 none = false ∧
    pilotV2NetAdmissible lim a b e1 e2 none = false := by
  simp [pilotV2StakesValid, pilotV2NetAdmissible]

theorem pilotV2_attempt_loss_and_roi_boundary_witness :
    let o202 : ValidOdds := ⟨202, 100, by decide, by decide⟩
    let o211 : ValidOdds := ⟨211, 100, by decide, by decide⟩
    let o210 : ValidOdds := ⟨210, 100, by decide, by decide⟩
    let o195 : ValidOdds := ⟨195, 100, by decide, by decide⟩
    pilotV2StakesValid pilotV2HardLimits 24 1 (some (0, 0)) = true ∧
    pilotV2StakesValid pilotV2HardLimits 25 1 (some (0, 0)) = false ∧
    pilotV2StakesValid pilotV2HardLimits 13 13 (some (0, 0)) = false ∧
    pilotV2StakesValid pilotV2HardLimits 12 13 (some (1, 0)) = false ∧
    pilotV2StakesValid pilotV2HardLimits 12 12 (some (60, 40)) = true ∧
    pilotV2NetAdmissible pilotV2HardLimits o202 o202 1 1 (some (0, 0)) = true ∧
    pilotV2NetAdmissible pilotV2HardLimits o202 o202 1 1 (some (1, 0)) = false ∧
    pilotV2NetAdmissible pilotV2HardLimits o211 o195 12 13 (some (0, 0)) = true ∧
    pilotV2NetAdmissible pilotV2HardLimits o210 o195 12 13 (some (0, 0)) = false := by
  decide

end WholeEuroAlloc

-- ============================================================================
-- Axiom Verification (every public theorem uses standard Lean 4 core axioms only)
-- ============================================================================
#print axioms WholeEuroAlloc.arb2_iff_excess_prod
#print axioms WholeEuroAlloc.arb2_iff_exists_profitable_stakes
#print axioms WholeEuroAlloc.arb2_iff_exists_profitable_rat_stakes
#print axioms WholeEuroAlloc.arb3_iff_exists_profitable_stakes
#print axioms WholeEuroAlloc.arb3_iff_exists_profitable_rat_stakes
#print axioms WholeEuroAlloc.tick_vector_floor_profit2_iff
#print axioms WholeEuroAlloc.tick_vector_floor_profit3_iff
#print axioms WholeEuroAlloc.whole_euro_strict_floor_profit2_iff
#print axioms WholeEuroAlloc.counterexample_subcent_raw_profit_zero_floor
#print axioms WholeEuroAlloc.counterexample_naive_floor_ceil_destroys_arb
#print axioms WholeEuroAlloc.counterexample_odd_budget_whole_euro_loss
#print axioms WholeEuroAlloc.solve_grid_dominance
#print axioms WholeEuroAlloc.fixed_leg1_profitable_whole_euro_iff
#print axioms WholeEuroAlloc.fixed_leg1_profitable_integer_bounds
#print axioms WholeEuroAlloc.fixed_leg1_floor_cent_profitable_bounds
#print axioms WholeEuroAlloc.fixed_leg1_capped_floor_cent_iff
#print axioms WholeEuroAlloc.fixed_leg1_no_profitable_euro_iff_storno
#print axioms WholeEuroAlloc.fixed_leg1_capped_no_profitable_euro_iff_storno
#print axioms WholeEuroAlloc.leg1FloorNet_antitone
#print axioms WholeEuroAlloc.leg2FloorNet_monotone
#print axioms WholeEuroAlloc.minimax_unconstrained_floor_or_ceil
#print axioms WholeEuroAlloc.minimax_capped_global_optimal
#print axioms WholeEuroAlloc.example_413_odds_move_storno_and_minimax
#print axioms WholeEuroAlloc.counterexample_execution_js_epsilon_suboptimal
#print axioms WholeEuroAlloc.r21_leg2_minimum_at_target
#print axioms WholeEuroAlloc.r21_pair_floor_safety
#print axioms WholeEuroAlloc.pilot_hedge_bounds
#print axioms WholeEuroAlloc.pilot_hedge_stable
#print axioms WholeEuroAlloc.pilot_floor_vs_minimax
#print axioms WholeEuroAlloc.live_worst_iff
#print axioms WholeEuroAlloc.live_refund_veto
#print axioms WholeEuroAlloc.live_missing_cost_veto
#print axioms WholeEuroAlloc.live_pair_iff
#print axioms WholeEuroAlloc.live_grid_complete
#print axioms WholeEuroAlloc.live_cent_cliff
#print axioms WholeEuroAlloc.pilotV2_policy_only_narrows
#print axioms WholeEuroAlloc.pilotV2_stakes_bounds
#print axioms WholeEuroAlloc.pilotV2_net_roi_floor_exact
#print axioms WholeEuroAlloc.pilotV2_missing_costs_always_vetoed
#print axioms WholeEuroAlloc.pilotV2_attempt_loss_and_roi_boundary_witness
