/-
  ExecutionStateMachine.lean
  ==========================
  Self-contained Lean 4 formal verification of the Phase B 16-State Execution
  State Machine, R16 Storno Ordering Selector, Dual-Proof Refund Guard,
  Uncertain-State No-Retry Discipline, and Crash-Safe Journal Idempotency.

  Pure Lean 4 core (`Init` only — ZERO external imports, ZERO `sorry`,
  ZERO `admit`, ZERO custom axioms).

  Exact code correspondence (`31c16774`, `origin/feat/phase-b-execution`):
    - `surebet/execution/journal.py`
        * `ExecutionState` (lines 58-76, exact 16 states)
        * `TERMINAL_STATES` (lines 79-86, exact 4 terminal states)
        * `UNCERTAIN_STATES` (lines 88-94, exact 3 uncertain states)
        * `SUBMITTING_TO_UNCERTAIN` (lines 96-100)
        * `ALLOWED_TRANSITIONS` (lines 102-174, exact 34 directed edges)
        * `ALLOWED_CANCELLATION_EVIDENCE_TYPES` / `ALLOWED_LEDGER_REFUND_SOURCES` (lines 176-194)
        * `ExecutionJournal.record_transition`, `_lookup_idempotency`, `replay_if_committed`,
          `verify_execution_integrity`, `recover_execution` (lines 466-1043)
    - `surebet/execution/state_machine.py`
        * `CancellationProof`, `LedgerRefundConfirmation`, `BalanceDeltaObservation`,
          `ProviderOutcomeProof`, `_is_balance_delta_label` (lines 383-535)
        * `ExecutionStateMachine` guarded transitions, `_assert_not_uncertain_for_submit`,
          `retry_leg1`/`retry_leg2`/`retry_storno`, `_resolve_dual_storno_proofs`,
          `record_cancellation_proof`, `record_ledger_refund_confirmation`,
          `confirm_storno`, `reconcile_storno`, `escalate_to_manual` (lines 767-2955)
    - `surebet/execution/storno.py`
        * `STORNO_MATRIX`, `StornoRule.is_verified_online_cancellable`,
          `select_leg_order`, `evaluate_storno_window` (lines 15-475)
    - `surebet/execution/adapter.py` & `surebet/execution/replay.py`
        * `DualProofCancellationEvidence.validate_complete`, `verify_run_invariants`
-/

namespace Surebet.ExecutionStateMachine

/-! ## 1. Exact 16-State Execution Machine & Transition Relation -/

/-- Exact 16 states of Phase B `ExecutionState` (`surebet/execution/journal.py:58-76`). -/
inductive ExecState where
  | planned
  | leg1Submitting
  | leg1Confirmed
  | leg1Capped
  | leg1Rejected
  | leg1Uncertain
  | leg2Recalc
  | leg2Submitting
  | leg2Uncertain
  | leg2RejectedStornoNeeded
  | hedged
  | stornoSubmitting
  | stornoConfirmed
  | stornoUncertain
  | aborted
  | manualInterventionRequired
  deriving Repr, DecidableEq

/-- Exhaustive enumeration of all 16 states. -/
def allExecStates : List ExecState :=
  [ .planned,
    .leg1Submitting,
    .leg1Confirmed,
    .leg1Capped,
    .leg1Rejected,
    .leg1Uncertain,
    .leg2Recalc,
    .leg2Submitting,
    .leg2Uncertain,
    .leg2RejectedStornoNeeded,
    .hedged,
    .stornoSubmitting,
    .stornoConfirmed,
    .stornoUncertain,
    .aborted,
    .manualInterventionRequired ]

/-- Self-contained list membership predicate (independent of `List.Mem` version changes). -/
inductive ListMem {α : Type} (x : α) : List α → Prop where
  | head (xs : List α) : ListMem x (x :: xs)
  | tail (y : α) {xs : List α} : ListMem x xs → ListMem x (y :: xs)

/-- Exact `TERMINAL_STATES` (`journal.py:79-86`). -/
def isTerminal : ExecState → Bool
  | .hedged => true
  | .stornoConfirmed => true
  | .aborted => true
  | .manualInterventionRequired => true
  | _ => false

/-- Exact `UNCERTAIN_STATES` (`journal.py:88-94`). -/
def isUncertain : ExecState → Bool
  | .leg1Uncertain => true
  | .leg2Uncertain => true
  | .stornoUncertain => true
  | _ => false

/-- Exact keys of `SUBMITTING_TO_UNCERTAIN` (`journal.py:96-100`). -/
def isSubmitting : ExecState → Bool
  | .leg1Submitting => true
  | .leg2Submitting => true
  | .stornoSubmitting => true
  | _ => false

/-- Exact crash-recovery map `SUBMITTING_TO_UNCERTAIN` (`journal.py:96-100`). -/
def submittingToUncertain : ExecState → Option ExecState
  | .leg1Submitting => some .leg1Uncertain
  | .leg2Submitting => some .leg2Uncertain
  | .stornoSubmitting => some .stornoUncertain
  | _ => none

/-- Exact `ALLOWED_TRANSITIONS` relation (all 34 directed edges in `journal.py:102-174`). -/
def allowedTransition : ExecState → ExecState → Bool
  | .planned, .leg1Submitting => true
  | .planned, .aborted => true
  | .leg1Submitting, .leg1Confirmed => true
  | .leg1Submitting, .leg1Capped => true
  | .leg1Submitting, .leg1Rejected => true
  | .leg1Submitting, .leg1Uncertain => true
  | .leg1Confirmed, .leg2Recalc => true
  | .leg1Confirmed, .leg2RejectedStornoNeeded => true
  | .leg1Confirmed, .manualInterventionRequired => true
  | .leg1Capped, .leg2Recalc => true
  | .leg1Capped, .leg2RejectedStornoNeeded => true
  | .leg1Capped, .manualInterventionRequired => true
  | .leg1Rejected, .aborted => true
  | .leg1Uncertain, .leg1Confirmed => true
  | .leg1Uncertain, .leg1Capped => true
  | .leg1Uncertain, .leg1Rejected => true
  | .leg1Uncertain, .manualInterventionRequired => true
  | .leg2Recalc, .leg2Submitting => true
  | .leg2Recalc, .leg2RejectedStornoNeeded => true
  | .leg2Recalc, .manualInterventionRequired => true
  | .leg2Submitting, .hedged => true
  | .leg2Submitting, .leg2Uncertain => true
  | .leg2Submitting, .leg2RejectedStornoNeeded => true
  | .leg2Submitting, .manualInterventionRequired => true
  | .leg2Uncertain, .hedged => true
  | .leg2Uncertain, .leg2RejectedStornoNeeded => true
  | .leg2Uncertain, .manualInterventionRequired => true
  | .leg2RejectedStornoNeeded, .stornoSubmitting => true
  | .leg2RejectedStornoNeeded, .manualInterventionRequired => true
  | .stornoSubmitting, .stornoConfirmed => true
  | .stornoSubmitting, .stornoUncertain => true
  | .stornoSubmitting, .manualInterventionRequired => true
  | .stornoUncertain, .stornoConfirmed => true
  | .stornoUncertain, .manualInterventionRequired => true
  | _, _ => false

/-- Count of outgoing edges from state `s` across `allExecStates`. -/
def outDegree (s : ExecState) : Nat :=
  (allExecStates.filter (fun s' => allowedTransition s s')).length

/-- Total directed edge count in `allowedTransition`. -/
def totalAllowedEdges : Nat :=
  allExecStates.foldl (fun acc s => acc + outDegree s) 0

/-- Exact 16 states, 4 terminal states, 3 uncertain states, 3 submitting states, and 34 edges. -/
theorem state_machine_cardinality :
    allExecStates.length = 16 ∧
    (allExecStates.filter isTerminal).length = 4 ∧
    (allExecStates.filter isUncertain).length = 3 ∧
    (allExecStates.filter isSubmitting).length = 3 ∧
    totalAllowedEdges = 34 := by
  decide

/-- Every `ExecState` value belongs to `allExecStates`. -/
theorem allExecStates_complete (s : ExecState) : ListMem s allExecStates := by
  cases s
  · exact .head _
  · exact .tail _ (.head _)
  · exact .tail _ (.tail _ (.head _))
  · exact .tail _ (.tail _ (.tail _ (.head _)))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.head _))))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _)))))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _))))))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _)))))))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _))))))))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _)))))))))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _))))))))))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _)))))))))))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _))))))))))))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _)))))))))))))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _))))))))))))))
  · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _)))))))))))))))

/-! ## 2. R16 Storno Matrix & Deterministic Leg Ordering -/

/-- Canonical bookmakers in R16 `STORNO_MATRIX` plus arbitrary unknown bookmaker IDs
    (`surebet/execution/storno.py:15-265`). -/
inductive Bookmaker where
  | fortunaSK
  | nikeSK
  | tipos
  | tipsportSK
  | monacoBetSK
  | synottip
  | stake
  | unknown (id : Nat)
  deriving Repr, DecidableEq

/-- Online storno verification status (`storno.py:54`). -/
inductive OnlineStornoStatus where
  | verified
  | unavailable
  | unverified
  deriving Repr, DecidableEq

/-- Exact R16 bookmaker storno rule (`storno.py:48-73`). -/
structure StornoRule where
  rank : Nat
  online : OnlineStornoStatus
  windowSeconds : Option Nat
  minWindowSeconds : Option Nat
  onlineConditional : Bool
  phoneOnly : Bool
  jurisdictionBlocked : Bool
  deriving Repr, DecidableEq

/-- Exact `StornoRule.is_verified_online_cancellable` predicate (`storno.py:66-72`). -/
def StornoRule.isVerifiedOnlineCancellable (r : StornoRule) : Bool :=
  (r.online == .verified) && !r.phoneOnly && !r.jurisdictionBlocked && decide (r.rank ≤ 4)

/-- Exact `STORNO_MATRIX` + rank-99 unverified fallback (`storno.py:75-265`). -/
def stornoRule : Bookmaker → StornoRule
  | .fortunaSK =>
      { rank := 1, online := .verified, windowSeconds := some 600, minWindowSeconds := none,
        onlineConditional := false, phoneOnly := false, jurisdictionBlocked := false }
  | .nikeSK =>
      { rank := 2, online := .verified, windowSeconds := some 300, minWindowSeconds := none,
        onlineConditional := false, phoneOnly := false, jurisdictionBlocked := false }
  | .tipos =>
      { rank := 3, online := .verified, windowSeconds := some 60, minWindowSeconds := none,
        onlineConditional := false, phoneOnly := false, jurisdictionBlocked := false }
  | .tipsportSK =>
      { rank := 4, online := .verified, windowSeconds := none, minWindowSeconds := some 30,
        onlineConditional := true, phoneOnly := false, jurisdictionBlocked := false }
  | .monacoBetSK =>
      { rank := 4, online := .verified, windowSeconds := none, minWindowSeconds := some 30,
        onlineConditional := true, phoneOnly := false, jurisdictionBlocked := false }
  | .synottip =>
      { rank := 5, online := .unavailable, windowSeconds := none, minWindowSeconds := none,
        onlineConditional := false, phoneOnly := true, jurisdictionBlocked := false }
  | .stake =>
      { rank := 6, online := .unavailable, windowSeconds := none, minWindowSeconds := none,
        onlineConditional := false, phoneOnly := false, jurisdictionBlocked := true }
  | .unknown _ =>
      { rank := 99, online := .unverified, windowSeconds := none, minWindowSeconds := none,
        onlineConditional := false, phoneOnly := false, jurisdictionBlocked := false }

/-- Exact alphabetical tie-break order on canonical bookmaker names matching `storno.py:352`:
    `"FortunaSK" < "MonacoBetSK" < "NikeSK" < "Stake" < "Synottip" < "Tipos" < "TipsportSK"`. -/
def bookmakerLexKey : Bookmaker → Nat
  | .fortunaSK => 0
  | .monacoBetSK => 1
  | .nikeSK => 2
  | .stake => 3
  | .synottip => 4
  | .tipos => 5
  | .tipsportSK => 6
  | .unknown id => 100 + id

/-- Leg metadata consumed by `select_leg_order` (`storno.py:302-375`). -/
structure LegSpec where
  book : Bookmaker
  stornoVerified : Bool
  stornoActivated : Bool
  isLive : Bool
  originalIndex : Nat
  deriving Repr, DecidableEq

/-- Exact per-leg `verified_online` predicate (`storno.py:328-333`). -/
def legVerifiedOnline (l : LegSpec) : Bool :=
  (stornoRule l.book).isVerifiedOnlineCancellable &&
    l.stornoVerified && l.stornoActivated && !l.isLive

/-- Exact `effective_rank` calculation (`storno.py:335-341`). -/
def legEffectiveRank (l : LegSpec) : Nat :=
  if !l.stornoVerified || l.isLive then
    99
  else if (stornoRule l.book).isVerifiedOnlineCancellable && !l.stornoActivated then
    50
  else
    (stornoRule l.book).rank

/-- Exact `priority_group` (`0` for verified online-cancellable, `1` otherwise; `storno.py:345`). -/
def legPriorityGroup (l : LegSpec) : Nat :=
  if legVerifiedOnline l then 0 else 1

/-- Exact `sort_rank` (`storno.py:346`). -/
def legSortRank (l : LegSpec) : Nat :=
  if legPriorityGroup l = 1 ∧ legEffectiveRank l = 50 then
    (stornoRule l.book).rank
  else
    legEffectiveRank l

/-- Strict total-preorder comparison matching Python's lexicographic key
    `(priority_group, sort_rank, canonical_bookmaker, original_index)` (`storno.py:349`). -/
def legLe (a b : LegSpec) : Bool :=
  if legPriorityGroup a < legPriorityGroup b then true
  else if legPriorityGroup b < legPriorityGroup a then false
  else if legSortRank a < legSortRank b then true
  else if legSortRank b < legSortRank a then false
  else if bookmakerLexKey a.book < bookmakerLexKey b.book then true
  else if bookmakerLexKey b.book < bookmakerLexKey a.book then false
  else decide (a.originalIndex ≤ b.originalIndex)

/-- Deterministic 2-leg storno selector (`select_leg_order` specialized to 2-leg executions). -/
def selectLegOrderPair (l1 l2 : LegSpec) : LegSpec × LegSpec :=
  if legLe l1 l2 then (l1, l2) else (l2, l1)

/-- Stable insertion helper for arbitrary-length leg lists. -/
def insertLeg (x : LegSpec) : List LegSpec → List LegSpec
  | [] => [x]
  | y :: ys => if legLe x y then x :: y :: ys else y :: insertLeg x ys

/-- Deterministic multi-leg storno selector (`select_leg_order` for arbitrary leg lists). -/
def selectLegOrderList : List LegSpec → List LegSpec
  | [] => []
  | x :: xs => insertLeg x (selectLegOrderList xs)

/-- Exact classification of `VERIFIED_ONLINE_CANCELLABLE` in `STORNO_MATRIX` (`storno.py:25-27`). -/
theorem storno_matrix_verified_classification (uid : Nat) :
    (stornoRule .fortunaSK).isVerifiedOnlineCancellable = true ∧
    (stornoRule .nikeSK).isVerifiedOnlineCancellable = true ∧
    (stornoRule .tipos).isVerifiedOnlineCancellable = true ∧
    (stornoRule .tipsportSK).isVerifiedOnlineCancellable = true ∧
    (stornoRule .monacoBetSK).isVerifiedOnlineCancellable = true ∧
    (stornoRule .synottip).isVerifiedOnlineCancellable = false ∧
    (stornoRule .stake).isVerifiedOnlineCancellable = false ∧
    (stornoRule (.unknown uid)).isVerifiedOnlineCancellable = false := by
  refine ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩

/-- Any verified online-cancellable leg strictly precedes any non-cancellable leg under `legLe`. -/
theorem legLe_verified_before_nonverified (v n : LegSpec)
    (hv : legVerifiedOnline v = true) (hn : legVerifiedOnline n = false) :
    legLe v n = true ∧ legLe n v = false := by
  simp [legLe, legPriorityGroup, hv, hn]

/-- **Storno Ordering Invariant (2-Leg Pair)**:
    Whenever at least one leg in a 2-leg opportunity is verified online-cancellable,
    Leg 1 selected by `selectLegOrderPair` is ALWAYS verified online-cancellable. -/
theorem storno_ordering_pair_invariant (l1 l2 : LegSpec)
    (hex : legVerifiedOnline l1 = true ∨ legVerifiedOnline l2 = true) :
    legVerifiedOnline (selectLegOrderPair l1 l2).1 = true := by
  unfold selectLegOrderPair
  cases h1 : legVerifiedOnline l1 <;> cases h2 : legVerifiedOnline l2
  · cases hex with
    | inl hl => rw [h1] at hl; cases hl
    | inr hr => rw [h2] at hr; cases hr
  · have hcmp := (legLe_verified_before_nonverified l2 l1 h2 h1).2
    simp [hcmp, h2]
  · have hcmp := (legLe_verified_before_nonverified l1 l2 h1 h2).1
    simp [hcmp, h1]
  · split <;> assumption

/-- **Non-Cancellable Leg Never Placed First (Both Permutations)**:
    If leg `nonCanc` is NOT verified online-cancellable and paired leg `canc` IS verified
    online-cancellable, then `canc` is selected as Leg 1 in BOTH input orders `(nonCanc, canc)`
    and `(canc, nonCanc)` — `nonCanc` is NEVER placed first. -/
theorem storno_non_cancellable_never_first (nonCanc canc : LegSpec)
    (hnon : legVerifiedOnline nonCanc = false) (hcanc : legVerifiedOnline canc = true) :
    (selectLegOrderPair nonCanc canc).1 = canc ∧
    (selectLegOrderPair canc nonCanc).1 = canc := by
  have ⟨hcv, hnv⟩ := legLe_verified_before_nonverified canc nonCanc hcanc hnon
  simp [selectLegOrderPair, hcv, hnv]

/-- Concrete R16 corollary: `Synottip`, `Stake`, or any `unknown` bookmaker is NEVER placed
    first when paired with an active prematch verified online-cancellable leg
    (`FortunaSK`, `NikeSK`, `Tipos`, `TipsportSK`, `MonacoBetSK`). -/
theorem storno_synottip_stake_unknown_never_first
    (badBook goodBook : Bookmaker) (idx1 idx2 : Nat)
    (hbad : (stornoRule badBook).isVerifiedOnlineCancellable = false)
    (hgood : (stornoRule goodBook).isVerifiedOnlineCancellable = true)
    (sv sa live : Bool) :
    let badLeg : LegSpec := ⟨badBook, sv, sa, live, idx1⟩
    let goodLeg : LegSpec := ⟨goodBook, true, true, false, idx2⟩
    (selectLegOrderPair badLeg goodLeg).1 = goodLeg ∧
    (selectLegOrderPair goodLeg badLeg).1 = goodLeg := by
  dsimp only
  have hnon : legVerifiedOnline ⟨badBook, sv, sa, live, idx1⟩ = false := by
    simp [legVerifiedOnline, hbad]
  have hcanc : legVerifiedOnline ⟨goodBook, true, true, false, idx2⟩ = true := by
    simp [legVerifiedOnline, hgood]
  exact storno_non_cancellable_never_first _ _ hnon hcanc

/-- Priority-group monotonicity helper for `insertLeg`. -/
private theorem insertLeg_head_verified (x : LegSpec) (ys : List LegSpec)
    (h : legVerifiedOnline x = true ∨ ∃ y rest, ys = y :: rest ∧ legVerifiedOnline y = true) :
    ∃ z zs, insertLeg x ys = z :: zs ∧ legVerifiedOnline z = true := by
  cases ys with
  | nil =>
    cases h with
    | inl hx => exact ⟨x, [], rfl, hx⟩
    | inr hy =>
      cases hy with
      | intro y hy' =>
        cases hy' with
        | intro rest hr => cases hr.1
  | cons y rest =>
    dsimp only [insertLeg]
    cases hx : legVerifiedOnline x <;> cases hy : legVerifiedOnline y
    · cases h with
      | inl h1 => rw [hx] at h1; cases h1
      | inr h2 =>
        cases h2 with
        | intro y0 h2' =>
          cases h2' with
          | intro r0 h2'' =>
            cases h2''.1
            rw [hy] at h2''
            cases h2''.2
    · have hcmp := (legLe_verified_before_nonverified y x hy hx).2
      simp only [hcmp]
      exact ⟨y, insertLeg x rest, rfl, hy⟩
    · have hcmp := (legLe_verified_before_nonverified x y hx hy).1
      simp only [hcmp]
      exact ⟨x, y :: rest, rfl, hx⟩
    · split
      · exact ⟨x, y :: rest, rfl, hx⟩
      · exact ⟨y, insertLeg x rest, rfl, hy⟩

/-- **Generalized Multi-Leg Storno Ordering Invariant**:
    For ANY list of legs containing at least one verified online-cancellable leg,
    the head (Leg 1) of `selectLegOrderList legs` is ALWAYS verified online-cancellable. -/
theorem storno_ordering_list_invariant (legs : List LegSpec) (v : LegSpec)
    (hmem : ListMem v legs) (hv : legVerifiedOnline v = true) :
    ∃ leg1 rest, selectLegOrderList legs = leg1 :: rest ∧ legVerifiedOnline leg1 = true := by
  induction hmem with
  | head xs =>
    dsimp only [selectLegOrderList]
    exact insertLeg_head_verified v (selectLegOrderList xs) (Or.inl hv)
  | tail y _ ih =>
    dsimp only [selectLegOrderList]
    exact insertLeg_head_verified y (selectLegOrderList _) (Or.inr ih)

/-- **Rank-Order & Tie-Break Exactness on Verified Pairs**:
    Among verified online-cancellable legs, `FortunaSK(1) < NikeSK(2) < Tipos(3) < MonacoBetSK(4) < TipsportSK(4)`. -/
theorem storno_verified_rank_chain :
    let mk (b : Bookmaker) (i : Nat) : LegSpec := ⟨b, true, true, false, i⟩
    (selectLegOrderPair (mk .nikeSK 0) (mk .fortunaSK 1)).1.book = .fortunaSK ∧
    (selectLegOrderPair (mk .tipos 0) (mk .nikeSK 1)).1.book = .nikeSK ∧
    (selectLegOrderPair (mk .tipsportSK 0) (mk .tipos 1)).1.book = .tipos ∧
    (selectLegOrderPair (mk .tipsportSK 0) (mk .monacoBetSK 1)).1.book = .monacoBetSK := by
  decide

/-- Exact integer-second model of `evaluate_storno_window` (`storno.py:407-475`). -/
def stornoWindowEligible
    (book : Bookmaker) (acceptedAt nowTs : Nat)
    (eventStartAt : Option Nat) (isLive : Bool) (stornoActivated : Bool)
    (ticketDeadlineAt : Option Nat) (safetyMargin : Nat) : Bool :=
  let rule := stornoRule book
  if isLive || rule.jurisdictionBlocked || rule.phoneOnly ||
      !(rule.online == .verified) || !stornoActivated then
    false
  else if nowTs < acceptedAt then
    false
  else
    let baseDeadline? : Option Nat :=
      match ticketDeadlineAt with
      | some d => some d
      | none =>
          match rule.windowSeconds with
          | some w => some (acceptedAt + w)
          | none =>
              match rule.minWindowSeconds with
              | some mw => some (acceptedAt + mw)
              | none => none
    match baseDeadline? with
    | none => false
    | some baseDeadline =>
        match eventStartAt with
        | some startTs =>
            if startTs ≤ nowTs then false
            else
              let effDeadline := if startTs < baseDeadline then startTs else baseDeadline
              decide (nowTs + safetyMargin ≤ effDeadline)
        | none =>
            decide (nowTs + safetyMargin ≤ baseDeadline)

/-- `evaluate_storno_window` strictly rejects live legs, non-cancellable bookmakers,
    deactivated storno, started events, and expired deadlines. -/
theorem storno_window_fail_closed
    (book : Bookmaker) (acceptedAt nowTs safetyMargin : Nat)
    (eventStartAt ticketDeadlineAt : Option Nat) (isLive stornoActivated : Bool) :
    (isLive = true →
      stornoWindowEligible book acceptedAt nowTs eventStartAt isLive stornoActivated ticketDeadlineAt safetyMargin = false) ∧
    ((stornoRule book).isVerifiedOnlineCancellable = false →
      stornoWindowEligible book acceptedAt nowTs eventStartAt isLive stornoActivated ticketDeadlineAt safetyMargin = false) ∧
    (stornoActivated = false →
      stornoWindowEligible book acceptedAt nowTs eventStartAt isLive stornoActivated ticketDeadlineAt safetyMargin = false) := by
  refine ⟨?_, ?_, ?_⟩
  · intro h; simp [stornoWindowEligible, h]
  · intro h
    cases book <;> simp [stornoRule, StornoRule.isVerifiedOnlineCancellable] at h <;>
      simp [stornoWindowEligible, stornoRule]
  · intro h; simp [stornoWindowEligible, h]

/-! ## 3. Dual-Proof Refund Guard & Guarded 16-State Runtime Machine -/

/-- Exact allowlisted cancellation evidence types (`journal.py:176-184`) plus spoof/unknown classes. -/
inductive CancelEvidenceType where
  | providerCancellationReceipt
  | providerTicketCancelled
  | providerStornoReceipt
  | providerApiCancellation
  | operatorVerifiedCancellationReceipt
  | balanceDeltaSpoof
  | unrecognized
  deriving Repr, DecidableEq

def CancelEvidenceType.isAllowlisted : CancelEvidenceType → Bool
  | .providerCancellationReceipt => true
  | .providerTicketCancelled => true
  | .providerStornoReceipt => true
  | .providerApiCancellation => true
  | .operatorVerifiedCancellationReceipt => true
  | .balanceDeltaSpoof => false
  | .unrecognized => false

/-- Exact allowlisted ledger refund sources (`journal.py:186-194`) plus spoof/unknown classes. -/
inductive LedgerRefundSource where
  | ledgerPayment
  | ledgerCredit
  | ledgerRefund
  | accountStatementCredit
  | bankOrWalletLedgerEntry
  | balanceDeltaSpoof
  | unrecognized
  deriving Repr, DecidableEq

def LedgerRefundSource.isAllowlisted : LedgerRefundSource → Bool
  | .ledgerPayment => true
  | .ledgerCredit => true
  | .ledgerRefund => true
  | .accountStatementCredit => true
  | .bankOrWalletLedgerEntry => true
  | .balanceDeltaSpoof => false
  | .unrecognized => false

/-- Settlement currency (`state_machine.py:483` enforces `"EUR"`). -/
inductive Currency where
  | eur
  | nonEur
  deriving Repr, DecidableEq

/-- Explicit provider ticket cancellation proof (`state_machine.py:430-458`). -/
structure CancelProof where
  ticketId : Nat
  book : Bookmaker
  cancelRef : Nat
  cancelledAt : Nat
  evidenceType : CancelEvidenceType
  deriving Repr, DecidableEq

/-- Independent accounting ledger credit confirmation (`state_machine.py:461-495`). -/
structure LedgerRefund where
  ticketId : Nat
  book : Bookmaker
  ledgerEntryId : Nat
  refundedCents : Nat
  confirmedAt : Nat
  currency : Currency
  source : LedgerRefundSource
  deriving Repr, DecidableEq

/-- Account balance delta signal alone — explicitly insufficient (`state_machine.py:498-505`). -/
structure BalanceDeltaSignal where
  book : Bookmaker
  deltaCents : Int
  observedAt : Nat
  ticketId : Option Nat
  deriving Repr, DecidableEq

/-- Guarded runtime state of one 2-leg execution (`ExecutionStateMachine`, `state_machine.py:767-921`). -/
structure ExecMachine where
  state : ExecState
  leg1Book : Bookmaker
  leg2Book : Bookmaker
  plannedLeg1Cents : Nat
  leg1TicketId : Nat
  leg1AcceptedCents : Nat
  leg1AcceptedAt : Nat
  leg2RecalcCents : Nat
  leg1SubmitCount : Nat
  leg2SubmitCount : Nat
  stornoSubmitCount : Nat
  cancelProof : Option CancelProof
  ledgerRefund : Option LedgerRefund
  deriving Repr, DecidableEq

/-- Initial `PLANNED` execution created by `ExecutionStateMachine.plan` (`state_machine.py:817-947`). -/
def ExecMachine.init (l1 l2 : LegSpec) (plannedLeg1Cents : Nat) : ExecMachine :=
  let ordered := selectLegOrderPair l1 l2
  { state := .planned
    leg1Book := ordered.1.book
    leg2Book := ordered.2.book
    plannedLeg1Cents := plannedLeg1Cents
    leg1TicketId := 0
    leg1AcceptedCents := 0
    leg1AcceptedAt := 0
    leg2RecalcCents := 0
    leg1SubmitCount := 0
    leg2SubmitCount := 0
    stornoSubmitCount := 0
    cancelProof := none
    ledgerRefund := none }

/-- Exact `_validate_cancellation_proof` guard (`state_machine.py:441-458, 2465-2485`). -/
def validCancelProofFor (m : ExecMachine) (cp : CancelProof) : Bool :=
  decide (cp.ticketId = m.leg1TicketId) &&
  decide (0 < cp.ticketId) &&
  (cp.book == m.leg1Book) &&
  decide (0 < cp.cancelRef) &&
  decide (m.leg1AcceptedAt ≤ cp.cancelledAt) &&
  cp.evidenceType.isAllowlisted

/-- Exact `_validate_ledger_refund` guard (`state_machine.py:474-495, 2498-2525`). -/
def validLedgerRefundFor (m : ExecMachine) (lr : LedgerRefund) : Bool :=
  decide (lr.ticketId = m.leg1TicketId) &&
  decide (0 < lr.ticketId) &&
  (lr.book == m.leg1Book) &&
  decide (0 < lr.ledgerEntryId) &&
  decide (lr.refundedCents = m.leg1AcceptedCents) &&
  decide (0 < lr.refundedCents) &&
  decide (m.leg1AcceptedAt ≤ lr.confirmedAt) &&
  (lr.currency == .eur) &&
  lr.source.isAllowlisted

/-- Exact `_resolve_dual_storno_proofs` guard (`state_machine.py:2660-2714`).
    Resolves supplied or previously recorded proofs, enforces non-conflict with stored proofs,
    validates BOTH independently, and requires `cp.cancelRef ≠ lr.ledgerEntryId`.
    `balanceDelta` is accepted only as an ignored parameter — it NEVER substitutes for either proof. -/
def resolveDualProofs (m : ExecMachine)
    (cpOpt : Option CancelProof) (lrOpt : Option LedgerRefund)
    (_bd : Option BalanceDeltaSignal) : Option (CancelProof × LedgerRefund) :=
  let resolvedCp? : Option CancelProof :=
    match cpOpt, m.cancelProof with
    | some cp, some stored => if cp = stored then some cp else none
    | some cp, none => some cp
    | none, some stored => some stored
    | none, none => none
  let resolvedLr? : Option LedgerRefund :=
    match lrOpt, m.ledgerRefund with
    | some lr, some stored => if lr = stored then some lr else none
    | some lr, none => some lr
    | none, some stored => some stored
    | none, none => none
  match resolvedCp?, resolvedLr? with
  | some cp, some lr =>
      if validCancelProofFor m cp && validLedgerRefundFor m lr &&
          decide (cp.cancelRef ≠ lr.ledgerEntryId) then
        some (cp, lr)
      else
        none
  | _, _ => none

/-- Complete event set corresponding 1-to-1 with every method on `ExecutionStateMachine`
    (`state_machine.py:1042-2955`). -/
inductive ExecEvent where
  | abort
  | beginLeg1Submit (policyAllowed : Bool) (worstNetPos : Bool)
  | retryLeg1
  | retryLeg2
  | retryStorno
  | confirmLeg1 (ticketId : Nat) (acceptedAt : Nat)
  | capLeg1 (ticketId : Nat) (acceptedCents : Nat) (acceptedAt : Nat)
  | rejectLeg1
  | markLeg1Uncertain
  | reconcileLeg1Confirmed (hasProviderProof : Bool) (ticketId : Nat) (acceptedAt : Nat)
  | reconcileLeg1Capped (hasProviderProof : Bool) (ticketId : Nat) (acceptedCents : Nat) (acceptedAt : Nat)
  | reconcileLeg1Rejected (hasProviderProof : Bool)
  | reconcileLeg1Manual
  | failLeg2Prepare
  | enterLeg2Recalc (recalcCents : Nat) (unavailStorno : Bool)
  | beginLeg2Submit (gatePassed : Bool)
  | confirmLeg2 (hedgedOk : Bool)
  | rejectLeg2
  | markLeg2Uncertain
  | reconcileLeg2Confirmed (hasProviderProof : Bool) (hedgedOk : Bool)
  | reconcileLeg2Rejected (hasProviderProof : Bool)
  | reconcileLeg2Manual
  | beginStorno (windowEligible : Bool)
  | recordCancelProof (cp : CancelProof)
  | recordLedgerRefund (lr : LedgerRefund)
  | confirmStorno (cp : Option CancelProof) (lr : Option LedgerRefund) (bd : Option BalanceDeltaSignal)
  | markStornoUncertain
  | reconcileStornoConfirm (cp : Option CancelProof) (lr : Option LedgerRefund) (bd : Option BalanceDeltaSignal)
  | reconcileStornoManual
  | escalateToManual
  deriving Repr, DecidableEq

/-- Exact `escalate_to_manual` allowed source states (`state_machine.py:2914-2924`). -/
def canEscalateToManual : ExecState → Bool
  | .leg1Confirmed => true
  | .leg1Capped => true
  | .leg1Uncertain => true
  | .leg2Recalc => true
  | .leg2Submitting => true
  | .leg2Uncertain => true
  | .leg2RejectedStornoNeeded => true
  | .stornoSubmitting => true
  | .stornoUncertain => true
  | _ => false

/-- Exact single-step guarded transition function matching `ExecutionStateMachine`
    (`state_machine.py:1042-2955`). Returns `none` iff the method raises an error. -/
def execStep (m : ExecMachine) (ev : ExecEvent) : Option ExecMachine :=
  match ev with
  | .abort =>
      match m.state with
      | .planned | .leg1Rejected => some { m with state := .aborted }
      | _ => none
  | .beginLeg1Submit policyAllowed worstNetPos =>
      match m.state with
      | .planned =>
          if policyAllowed && worstNetPos then
            some { m with state := .leg1Submitting, leg1SubmitCount := m.leg1SubmitCount + 1 }
          else
            some { m with state := .aborted }
      | _ => none
  | .retryLeg1 => none
  | .retryLeg2 => none
  | .retryStorno => none
  | .confirmLeg1 ticketId acceptedAt =>
      match m.state with
      | .leg1Submitting =>
          if 0 < ticketId ∧ 0 < m.plannedLeg1Cents then
            some { m with
              state := .leg1Confirmed
              leg1TicketId := ticketId
              leg1AcceptedCents := m.plannedLeg1Cents
              leg1AcceptedAt := acceptedAt }
          else none
      | _ => none
  | .capLeg1 ticketId acceptedCents acceptedAt =>
      match m.state with
      | .leg1Submitting =>
          if 0 < ticketId ∧ 0 < acceptedCents ∧ acceptedCents < m.plannedLeg1Cents then
            some { m with
              state := .leg1Capped
              leg1TicketId := ticketId
              leg1AcceptedCents := acceptedCents
              leg1AcceptedAt := acceptedAt }
          else none
      | _ => none
  | .rejectLeg1 =>
      match m.state with
      | .leg1Submitting => some { m with state := .leg1Rejected }
      | _ => none
  | .markLeg1Uncertain =>
      match m.state with
      | .leg1Submitting => some { m with state := .leg1Uncertain }
      | _ => none
  | .reconcileLeg1Confirmed hasProviderProof ticketId acceptedAt =>
      match m.state with
      | .leg1Uncertain =>
          if hasProviderProof && decide (0 < ticketId) && decide (0 < m.plannedLeg1Cents) then
            some { m with
              state := .leg1Confirmed
              leg1TicketId := ticketId
              leg1AcceptedCents := m.plannedLeg1Cents
              leg1AcceptedAt := acceptedAt }
          else none
      | _ => none
  | .reconcileLeg1Capped hasProviderProof ticketId acceptedCents acceptedAt =>
      match m.state with
      | .leg1Uncertain =>
          if hasProviderProof && decide (0 < ticketId) && decide (0 < acceptedCents) &&
              decide (acceptedCents < m.plannedLeg1Cents) then
            some { m with
              state := .leg1Capped
              leg1TicketId := ticketId
              leg1AcceptedCents := acceptedCents
              leg1AcceptedAt := acceptedAt }
          else none
      | _ => none
  | .reconcileLeg1Rejected hasProviderProof =>
      match m.state with
      | .leg1Uncertain =>
          if hasProviderProof then some { m with state := .leg1Rejected } else none
      | _ => none
  | .reconcileLeg1Manual =>
      match m.state with
      | .leg1Uncertain => some { m with state := .manualInterventionRequired }
      | _ => none
  | .failLeg2Prepare =>
      match m.state with
      | .leg1Confirmed | .leg1Capped | .leg2Recalc =>
          some { m with state := .leg2RejectedStornoNeeded }
      | _ => none
  | .enterLeg2Recalc recalcCents unavailStorno =>
      match m.state with
      | .leg1Confirmed | .leg1Capped =>
          if unavailStorno then
            some { m with state := .leg2RejectedStornoNeeded }
          else
            some { m with state := .leg2Recalc, leg2RecalcCents := recalcCents }
      | _ => none
  | .beginLeg2Submit gatePassed =>
      match m.state with
      | .leg2Recalc =>
          if gatePassed then
            some { m with state := .leg2Submitting, leg2SubmitCount := m.leg2SubmitCount + 1 }
          else
            some { m with state := .leg2RejectedStornoNeeded }
      | _ => none
  | .confirmLeg2 hedgedOk =>
      match m.state with
      | .leg2Submitting =>
          some { m with state := if hedgedOk then .hedged else .manualInterventionRequired }
      | _ => none
  | .rejectLeg2 =>
      match m.state with
      | .leg2Submitting => some { m with state := .leg2RejectedStornoNeeded }
      | _ => none
  | .markLeg2Uncertain =>
      match m.state with
      | .leg2Submitting => some { m with state := .leg2Uncertain }
      | _ => none
  | .reconcileLeg2Confirmed hasProviderProof hedgedOk =>
      match m.state with
      | .leg2Uncertain =>
          if hasProviderProof then
            some { m with state := if hedgedOk then .hedged else .manualInterventionRequired }
          else none
      | _ => none
  | .reconcileLeg2Rejected hasProviderProof =>
      match m.state with
      | .leg2Uncertain =>
          if hasProviderProof then some { m with state := .leg2RejectedStornoNeeded } else none
      | _ => none
  | .reconcileLeg2Manual =>
      match m.state with
      | .leg2Uncertain => some { m with state := .manualInterventionRequired }
      | _ => none
  | .beginStorno windowEligible =>
      match m.state with
      | .leg2RejectedStornoNeeded =>
          if windowEligible then
            some { m with state := .stornoSubmitting, stornoSubmitCount := m.stornoSubmitCount + 1 }
          else
            some { m with state := .manualInterventionRequired }
      | _ => none
  | .recordCancelProof cp =>
      match m.state with
      | .stornoSubmitting | .stornoUncertain =>
          if validCancelProofFor m cp then
            let noConflict :=
              match m.cancelProof with
              | none => true
              | some existing => decide (existing = cp)
            let distinctLedger :=
              match m.ledgerRefund with
              | none => true
              | some lr => decide (cp.cancelRef ≠ lr.ledgerEntryId)
            if noConflict && distinctLedger then
              some { m with cancelProof := some cp }
            else none
          else none
      | _ => none
  | .recordLedgerRefund lr =>
      match m.state with
      | .stornoSubmitting | .stornoUncertain =>
          if validLedgerRefundFor m lr then
            let noConflict :=
              match m.ledgerRefund with
              | none => true
              | some existing => decide (existing = lr)
            let distinctCancel :=
              match m.cancelProof with
              | none => true
              | some cp => decide (cp.cancelRef ≠ lr.ledgerEntryId)
            if noConflict && distinctCancel then
              some { m with ledgerRefund := some lr }
            else none
          else none
      | _ => none
  | .confirmStorno cpOpt lrOpt bd =>
      match m.state with
      | .stornoSubmitting =>
          match resolveDualProofs m cpOpt lrOpt bd with
          | some (cp, lr) =>
              some { m with
                state := .stornoConfirmed
                cancelProof := some cp
                ledgerRefund := some lr }
          | none => none
      | _ => none
  | .markStornoUncertain =>
      match m.state with
      | .stornoSubmitting => some { m with state := .stornoUncertain }
      | _ => none
  | .reconcileStornoConfirm cpOpt lrOpt bd =>
      match m.state with
      | .stornoUncertain =>
          match resolveDualProofs m cpOpt lrOpt bd with
          | some (cp, lr) =>
              some { m with
                state := .stornoConfirmed
                cancelProof := some cp
                ledgerRefund := some lr }
          | none => none
      | _ => none
  | .reconcileStornoManual =>
      match m.state with
      | .stornoUncertain => some { m with state := .manualInterventionRequired }
      | _ => none
  | .escalateToManual =>
      if canEscalateToManual m.state then
        some { m with state := .manualInterventionRequired }
      else none

/-- Multi-step execution of a list of guarded events. -/
def runExecTrace (m : ExecMachine) : List ExecEvent → Option ExecMachine
  | [] => some m
  | ev :: rest =>
      match execStep m ev with
      | none => none
      | some m' => runExecTrace m' rest

/-- Exact `verify_execution_integrity` transition-legality predicate (`journal.py:886-904`):
    every accepted `execStep` either traverses an edge in `allowedTransition` OR performs a
    same-state proof-recording step inside `STORNO_SUBMITTING` / `STORNO_UNCERTAIN`. -/
theorem execStep_respects_allowedTransition (m m' : ExecMachine) (ev : ExecEvent)
    (hstep : execStep m ev = some m') :
    allowedTransition m.state m'.state = true ∨
    (m'.state = m.state ∧
      (m.state = .stornoSubmitting ∨ m.state = .stornoUncertain) ∧
      ((∃ cp, ev = .recordCancelProof cp) ∨ (∃ lr, ev = .recordLedgerRefund lr))) := by
  cases ev with
  | abort =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      · subst hstep; exact Or.inl rfl
      · subst hstep; exact Or.inl rfl
  | beginLeg1Submit p w =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases p <;> cases w <;> simp at hstep <;> subst hstep <;> exact Or.inl rfl
  | retryLeg1 => simp [execStep] at hstep
  | retryLeg2 => simp [execStep] at hstep
  | retryStorno => simp [execStep] at hstep
  | confirmLeg1 tid accAt =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; exact Or.inl rfl
  | capLeg1 tid accC accAt =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; exact Or.inl rfl
  | rejectLeg1 =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      subst hstep; exact Or.inl rfl
  | markLeg1Uncertain =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      subst hstep; exact Or.inl rfl
  | reconcileLeg1Confirmed hp tid accAt =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; exact Or.inl rfl
  | reconcileLeg1Capped hp tid accC accAt =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; exact Or.inl rfl
  | reconcileLeg1Rejected hp =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; exact Or.inl rfl
  | reconcileLeg1Manual =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      subst hstep; exact Or.inl rfl
  | failLeg2Prepare =>
      cases hs : m.state <;> simp [execStep, hs] at hstep <;> subst hstep <;> exact Or.inl rfl
  | enterLeg2Recalc rc unav =>
      cases hs : m.state <;> simp [execStep, hs] at hstep <;>
        (cases unav <;> simp at hstep <;> subst hstep <;> exact Or.inl rfl)
  | beginLeg2Submit gp =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases gp <;> simp at hstep <;> subst hstep <;> exact Or.inl rfl
  | confirmLeg2 hok =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hok <;> simp at hstep <;> subst hstep <;> exact Or.inl rfl
  | rejectLeg2 =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      subst hstep; exact Or.inl rfl
  | markLeg2Uncertain =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      subst hstep; exact Or.inl rfl
  | reconcileLeg2Confirmed hp hok =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with
      | intro _ hm =>
        cases hok <;> simp at hm <;> subst hm <;> exact Or.inl rfl
  | reconcileLeg2Rejected hp =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; exact Or.inl rfl
  | reconcileLeg2Manual =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      subst hstep; exact Or.inl rfl
  | beginStorno we =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases we <;> simp at hstep <;> subst hstep <;> exact Or.inl rfl
  | recordCancelProof cp =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      · cases hstep with
        | intro _ h2 =>
          cases h2 with
          | intro _ hm =>
            subst hm
            exact Or.inr ⟨rfl, Or.inl rfl, Or.inl ⟨cp, rfl⟩⟩
      · cases hstep with
        | intro _ h2 =>
          cases h2 with
          | intro _ hm =>
            subst hm
            exact Or.inr ⟨rfl, Or.inr rfl, Or.inl ⟨cp, rfl⟩⟩
  | recordLedgerRefund lr =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      · cases hstep with
        | intro _ h2 =>
          cases h2 with
          | intro _ hm =>
            subst hm
            exact Or.inr ⟨rfl, Or.inl rfl, Or.inr ⟨lr, rfl⟩⟩
      · cases hstep with
        | intro _ h2 =>
          cases h2 with
          | intro _ hm =>
            subst hm
            exact Or.inr ⟨rfl, Or.inr rfl, Or.inr ⟨lr, rfl⟩⟩
  | confirmStorno cpOpt lrOpt bd =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hres : resolveDualProofs m cpOpt lrOpt bd with
      | none => simp [hres] at hstep
      | some pair =>
        simp [hres] at hstep
        subst hstep
        exact Or.inl rfl
  | markStornoUncertain =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      subst hstep; exact Or.inl rfl
  | reconcileStornoConfirm cpOpt lrOpt bd =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hres : resolveDualProofs m cpOpt lrOpt bd with
      | none => simp [hres] at hstep
      | some pair =>
        simp [hres] at hstep
        subst hstep
        exact Or.inl rfl
  | reconcileStornoManual =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      subst hstep; exact Or.inl rfl
  | escalateToManual =>
      cases hs : m.state <;> simp [execStep, canEscalateToManual, hs] at hstep <;>
        subst hstep <;> exact Or.inl rfl

/-! ## 4. Deadlock-Freedom, Well-Founded Rank, Acyclicity & Terminal Reachability -/

/-- Exact topological well-founded rank measure `stateRank : ExecState → Nat` (0..10).
    Strictly decreases along EVERY edge in `allowedTransition` and equals `0` iff terminal. -/
def stateRank : ExecState → Nat
  | .planned => 10
  | .leg1Submitting => 9
  | .leg1Uncertain => 8
  | .leg1Confirmed => 7
  | .leg1Capped => 7
  | .leg2Recalc => 6
  | .leg2Submitting => 5
  | .leg2Uncertain => 4
  | .leg2RejectedStornoNeeded => 3
  | .stornoSubmitting => 2
  | .stornoUncertain => 1
  | .leg1Rejected => 1
  | .hedged => 0
  | .stornoConfirmed => 0
  | .aborted => 0
  | .manualInterventionRequired => 0

theorem stateRank_le_ten (s : ExecState) : stateRank s ≤ 10 := by
  cases s <;> decide

theorem stateRank_zero_iff_terminal (s : ExecState) :
    stateRank s = 0 ↔ isTerminal s = true := by
  cases s <;> decide

/-- **Strict Monotonicity of `stateRank`**: every allowed state transition strictly decreases `stateRank`. -/
theorem allowedTransition_strictly_decreases_rank (s s' : ExecState)
    (h : allowedTransition s s' = true) :
    stateRank s' < stateRank s := by
  revert h
  cases s <;> cases s' <;> decide

theorem allowedTransition_irrefl (s : ExecState) : allowedTransition s s = false := by
  cases s <;> rfl

/-- Terminal states have zero outgoing transitions in `allowedTransition`. -/
theorem no_transition_from_terminal (s s' : ExecState) (ht : isTerminal s = true) :
    allowedTransition s s' = false := by
  revert ht
  cases s <;> cases s' <;> decide

/-- Terminal states are strictly absorbing under EVERY guarded `ExecEvent`. -/
theorem execStep_terminal_none (m : ExecMachine) (ev : ExecEvent)
    (ht : isTerminal m.state = true) :
    execStep m ev = none := by
  cases ev <;> cases hs : m.state <;> simp [isTerminal, hs] at ht <;>
    simp [execStep, canEscalateToManual, hs]

/-- Transitive closure (`≥ 1` steps) of `allowedTransition`. -/
inductive ReachablePlus : ExecState → ExecState → Prop where
  | single {a b : ExecState} (h : allowedTransition a b = true) : ReachablePlus a b
  | step {a b c : ExecState} (hab : allowedTransition a b = true) (hbc : ReachablePlus b c) :
      ReachablePlus a c

/-- Every non-empty path in `allowedTransition` strictly decreases `stateRank`. -/
theorem reachablePlus_strictly_decreases_rank {a b : ExecState} (hr : ReachablePlus a b) :
    stateRank b < stateRank a := by
  induction hr with
  | single h => exact allowedTransition_strictly_decreases_rank _ _ h
  | step hab _ ih =>
    have h1 := allowedTransition_strictly_decreases_rank _ _ hab
    omega

/-- **Global Acyclicity Theorem**: NO state can reach itself in 1 or more transitions. -/
theorem allowedTransition_acyclic (s : ExecState) : ¬ ReachablePlus s s := by
  intro h
  have hlt := reachablePlus_strictly_decreases_rank h
  omega

/-- Valid state path starting from `s` where each edge lies in `allowedTransition`. -/
inductive ValidStatePath : ExecState → List ExecState → Prop where
  | nil (s : ExecState) : ValidStatePath s []
  | cons {s s' : ExecState} {rest : List ExecState}
      (hedge : allowedTransition s s' = true) (hrest : ValidStatePath s' rest) :
      ValidStatePath s (s' :: rest)

/-- Final state of a path starting from `s`. -/
def pathEnd (s : ExecState) : List ExecState → ExecState
  | [] => s
  | s' :: rest => pathEnd s' rest

/-- **Well-Founded Bounded Path Length Theorem**:
    Every valid state transition path from `s` has length `≤ stateRank s - stateRank (pathEnd s path) ≤ 10`. -/
theorem validStatePath_length_le_rank_diff {s : ExecState} {path : List ExecState}
    (hp : ValidStatePath s path) :
    path.length + stateRank (pathEnd s path) ≤ stateRank s := by
  induction hp with
  | nil s0 => simp [pathEnd]
  | cons hedge _ ih =>
    have hdec := allowedTransition_strictly_decreases_rank _ _ hedge
    simp only [List.length_cons, pathEnd]
    omega

/-- Every valid transition path has length at most 10 (cannot diverge / loop forever). -/
theorem validStatePath_length_le_ten {s : ExecState} {path : List ExecState}
    (hp : ValidStatePath s path) :
    path.length ≤ 10 := by
  have h1 := validStatePath_length_le_rank_diff hp
  have h2 := stateRank_le_ten s
  omega

/-- **Every Maximal Path Terminates**: if a valid path starting from `s` takes `stateRank s` steps,
    it MUST land in a terminal state. -/
theorem validStatePath_max_length_is_terminal {s : ExecState} {path : List ExecState}
    (hp : ValidStatePath s path) (hlen : path.length = stateRank s) :
    isTerminal (pathEnd s path) = true := by
  have h1 := validStatePath_length_le_rank_diff hp
  have h0 : stateRank (pathEnd s path) = 0 := by omega
  exact (stateRank_zero_iff_terminal (pathEnd s path)).mp h0

/-- **Sharpness Witness**: the worst-case 10-step recovery/storno lifecycle is valid and
    reaches terminal `STORNO_CONFIRMED` in exactly 10 transitions. -/
theorem longest_path_exact_ten_steps :
    let path : List ExecState :=
      [ .leg1Submitting, .leg1Uncertain, .leg1Confirmed, .leg2Recalc,
        .leg2Submitting, .leg2Uncertain, .leg2RejectedStornoNeeded,
        .stornoSubmitting, .stornoUncertain, .stornoConfirmed ]
    ValidStatePath .planned path ∧ path.length = 10 ∧ isTerminal (pathEnd .planned path) = true := by
  refine ⟨?_, rfl, rfl⟩
  exact ValidStatePath.cons rfl (ValidStatePath.cons rfl (ValidStatePath.cons rfl
    (ValidStatePath.cons rfl (ValidStatePath.cons rfl (ValidStatePath.cons rfl
    (ValidStatePath.cons rfl (ValidStatePath.cons rfl (ValidStatePath.cons rfl
    (ValidStatePath.cons rfl (ValidStatePath.nil _))))))))))

/-- **Deadlock-Freedom (Abstract Transition Graph)**:
    Every non-terminal state has at least one valid outgoing transition. -/
theorem deadlock_free_abstract (s : ExecState) (hnt : isTerminal s = false) :
    ∃ s', allowedTransition s s' = true := by
  cases s
  · exact ⟨.aborted, rfl⟩
  · exact ⟨.leg1Rejected, rfl⟩
  · exact ⟨.manualInterventionRequired, rfl⟩
  · exact ⟨.manualInterventionRequired, rfl⟩
  · exact ⟨.aborted, rfl⟩
  · exact ⟨.manualInterventionRequired, rfl⟩
  · exact ⟨.manualInterventionRequired, rfl⟩
  · exact ⟨.manualInterventionRequired, rfl⟩
  · exact ⟨.manualInterventionRequired, rfl⟩
  · exact ⟨.manualInterventionRequired, rfl⟩
  · cases hnt
  · exact ⟨.manualInterventionRequired, rfl⟩
  · cases hnt
  · exact ⟨.manualInterventionRequired, rfl⟩
  · cases hnt
  · cases hnt

/-- **Deadlock-Freedom (Guarded Runtime Machine)**:
    From EVERY non-terminal `ExecMachine` state (regardless of runtime field values),
    there exists a concrete guarded `ExecEvent` that succeeds and strictly advances the state. -/
theorem deadlock_free_machine (m : ExecMachine) (hnt : isTerminal m.state = false) :
    ∃ ev m', execStep m ev = some m' ∧ allowedTransition m.state m'.state = true := by
  cases m with
  | mk st _ _ _ _ _ _ _ _ _ _ _ _ =>
    cases st
    · exact ⟨.abort, _, rfl, rfl⟩
    · exact ⟨.markLeg1Uncertain, _, rfl, rfl⟩
    · exact ⟨.escalateToManual, _, rfl, rfl⟩
    · exact ⟨.escalateToManual, _, rfl, rfl⟩
    · exact ⟨.abort, _, rfl, rfl⟩
    · exact ⟨.escalateToManual, _, rfl, rfl⟩
    · exact ⟨.escalateToManual, _, rfl, rfl⟩
    · exact ⟨.escalateToManual, _, rfl, rfl⟩
    · exact ⟨.escalateToManual, _, rfl, rfl⟩
    · exact ⟨.escalateToManual, _, rfl, rfl⟩
    · cases hnt
    · exact ⟨.escalateToManual, _, rfl, rfl⟩
    · cases hnt
    · exact ⟨.escalateToManual, _, rfl, rfl⟩
    · cases hnt
    · cases hnt

/-- **Bounded Terminal Reachability (Abstract Graph)**:
    Every one of the 16 states reaches a terminal state within at most 2 transitions. -/
theorem terminal_reachable_within_two_steps (s : ExecState) :
    ∃ path, ValidStatePath s path ∧ path.length ≤ 2 ∧ isTerminal (pathEnd s path) = true := by
  cases s
  · exact ⟨[.aborted], ValidStatePath.cons rfl (ValidStatePath.nil _), by decide, rfl⟩
  · exact ⟨[.leg1Rejected, .aborted],
      ValidStatePath.cons rfl (ValidStatePath.cons rfl (ValidStatePath.nil _)), by decide, rfl⟩
  · exact ⟨[.manualInterventionRequired], ValidStatePath.cons rfl (ValidStatePath.nil _), by decide, rfl⟩
  · exact ⟨[.manualInterventionRequired], ValidStatePath.cons rfl (ValidStatePath.nil _), by decide, rfl⟩
  · exact ⟨[.aborted], ValidStatePath.cons rfl (ValidStatePath.nil _), by decide, rfl⟩
  · exact ⟨[.manualInterventionRequired], ValidStatePath.cons rfl (ValidStatePath.nil _), by decide, rfl⟩
  · exact ⟨[.manualInterventionRequired], ValidStatePath.cons rfl (ValidStatePath.nil _), by decide, rfl⟩
  · exact ⟨[.manualInterventionRequired], ValidStatePath.cons rfl (ValidStatePath.nil _), by decide, rfl⟩
  · exact ⟨[.manualInterventionRequired], ValidStatePath.cons rfl (ValidStatePath.nil _), by decide, rfl⟩
  · exact ⟨[.manualInterventionRequired], ValidStatePath.cons rfl (ValidStatePath.nil _), by decide, rfl⟩
  · exact ⟨[], ValidStatePath.nil _, by decide, rfl⟩
  · exact ⟨[.manualInterventionRequired], ValidStatePath.cons rfl (ValidStatePath.nil _), by decide, rfl⟩
  · exact ⟨[], ValidStatePath.nil _, by decide, rfl⟩
  · exact ⟨[.manualInterventionRequired], ValidStatePath.cons rfl (ValidStatePath.nil _), by decide, rfl⟩
  · exact ⟨[], ValidStatePath.nil _, by decide, rfl⟩
  · exact ⟨[], ValidStatePath.nil _, by decide, rfl⟩

/-- **Bounded Terminal Reachability (Guarded Runtime Machine)**:
    Every `ExecMachine` configuration reaches a terminal state via at most 2 concrete guarded events. -/
theorem machine_reaches_terminal_within_two_events (m : ExecMachine) :
    ∃ evs m', runExecTrace m evs = some m' ∧ evs.length ≤ 2 ∧ isTerminal m'.state = true := by
  cases m with
  | mk st _ _ _ _ _ _ _ _ _ _ _ _ =>
    cases st
    · exact ⟨[.abort], _, rfl, by decide, rfl⟩
    · exact ⟨[.markLeg1Uncertain, .escalateToManual], _, rfl, by decide, rfl⟩
    · exact ⟨[.escalateToManual], _, rfl, by decide, rfl⟩
    · exact ⟨[.escalateToManual], _, rfl, by decide, rfl⟩
    · exact ⟨[.abort], _, rfl, by decide, rfl⟩
    · exact ⟨[.escalateToManual], _, rfl, by decide, rfl⟩
    · exact ⟨[.escalateToManual], _, rfl, by decide, rfl⟩
    · exact ⟨[.escalateToManual], _, rfl, by decide, rfl⟩
    · exact ⟨[.escalateToManual], _, rfl, by decide, rfl⟩
    · exact ⟨[.escalateToManual], _, rfl, by decide, rfl⟩
    · exact ⟨[], _, rfl, by decide, rfl⟩
    · exact ⟨[.escalateToManual], _, rfl, by decide, rfl⟩
    · exact ⟨[], _, rfl, by decide, rfl⟩
    · exact ⟨[.escalateToManual], _, rfl, by decide, rfl⟩
    · exact ⟨[], _, rfl, by decide, rfl⟩
    · exact ⟨[], _, rfl, by decide, rfl⟩

/-- Proof-augmented well-founded measure (`≤ 12`) incorporating unrecorded storno proofs. -/
def machineMeasure (m : ExecMachine) : Nat :=
  stateRank m.state + (if m.cancelProof.isNone then 1 else 0) + (if m.ledgerRefund.isNone then 1 else 0)

/-- Recording a new proof or advancing state strictly decreases `machineMeasure`. -/
theorem machineMeasure_decreases_on_progress (m m' : ExecMachine) (ev : ExecEvent)
    (hstep : execStep m ev = some m')
    (hprog : m'.state ≠ m.state ∨ m'.cancelProof ≠ m.cancelProof ∨ m'.ledgerRefund ≠ m.ledgerRefund) :
    machineMeasure m' < machineMeasure m := by
  have hpres_cp : m.cancelProof.isNone = false → m'.cancelProof.isNone = false := by
    intro hne
    cases ev <;> cases hs : m.state <;> simp [execStep, canEscalateToManual, hs] at hstep
    all_goals
      try (subst hstep; exact hne)
      try (cases hstep with | intro _ hm => subst hm; exact hne)
      try (cases hstep with | intro _ h2 => cases h2 with | intro _ hm => subst hm; exact hne)
    case beginLeg1Submit p w =>
      cases p <;> cases w <;> simp at hstep <;> subst hstep <;> exact hne
    case enterLeg2Recalc rc unav =>
      cases unav <;> simp at hstep <;> subst hstep <;> exact hne
    case enterLeg2Recalc rc unav =>
      cases unav <;> simp at hstep <;> subst hstep <;> exact hne
    case beginLeg2Submit gp =>
      cases gp <;> simp at hstep <;> subst hstep <;> exact hne
    case beginStorno we =>
      cases we <;> simp at hstep <;> subst hstep <;> exact hne
    case recordCancelProof cp =>
      cases hstep with | intro _ h2 => cases h2 with | intro _ hm => subst hm; rfl
    case recordCancelProof cp =>
      cases hstep with | intro _ h2 => cases h2 with | intro _ hm => subst hm; rfl
    case confirmStorno cpOpt lrOpt bd =>
      cases hres : resolveDualProofs m cpOpt lrOpt bd with
      | none => simp [hres] at hstep
      | some pair => simp [hres] at hstep; subst hstep; rfl
    case reconcileStornoConfirm cpOpt lrOpt bd =>
      cases hres : resolveDualProofs m cpOpt lrOpt bd with
      | none => simp [hres] at hstep
      | some pair => simp [hres] at hstep; subst hstep; rfl
  have hpres_lr : m.ledgerRefund.isNone = false → m'.ledgerRefund.isNone = false := by
    intro hne
    cases ev <;> cases hs : m.state <;> simp [execStep, canEscalateToManual, hs] at hstep
    all_goals
      try (subst hstep; exact hne)
      try (cases hstep with | intro _ hm => subst hm; exact hne)
      try (cases hstep with | intro _ h2 => cases h2 with | intro _ hm => subst hm; exact hne)
    case beginLeg1Submit p w =>
      cases p <;> cases w <;> simp at hstep <;> subst hstep <;> exact hne
    case enterLeg2Recalc rc unav =>
      cases unav <;> simp at hstep <;> subst hstep <;> exact hne
    case enterLeg2Recalc rc unav =>
      cases unav <;> simp at hstep <;> subst hstep <;> exact hne
    case beginLeg2Submit gp =>
      cases gp <;> simp at hstep <;> subst hstep <;> exact hne
    case beginStorno we =>
      cases we <;> simp at hstep <;> subst hstep <;> exact hne
    case recordLedgerRefund lr =>
      cases hstep with | intro _ h2 => cases h2 with | intro _ hm => subst hm; rfl
    case recordLedgerRefund lr =>
      cases hstep with | intro _ h2 => cases h2 with | intro _ hm => subst hm; rfl
    case confirmStorno cpOpt lrOpt bd =>
      cases hres : resolveDualProofs m cpOpt lrOpt bd with
      | none => simp [hres] at hstep
      | some pair => simp [hres] at hstep; subst hstep; rfl
    case reconcileStornoConfirm cpOpt lrOpt bd =>
      cases hres : resolveDualProofs m cpOpt lrOpt bd with
      | none => simp [hres] at hstep
      | some pair => simp [hres] at hstep; subst hstep; rfl
  have hcp_le : (if m'.cancelProof.isNone then 1 else 0) ≤ (if m.cancelProof.isNone then 1 else 0) := by
    cases hm : m.cancelProof.isNone
    · rw [hpres_cp hm]; simp
    · cases m'.cancelProof.isNone <;> simp
  have hlr_le : (if m'.ledgerRefund.isNone then 1 else 0) ≤ (if m.ledgerRefund.isNone then 1 else 0) := by
    cases hm : m.ledgerRefund.isNone
    · rw [hpres_lr hm]; simp
    · cases m'.ledgerRefund.isNone <;> simp
  cases execStep_respects_allowedTransition m m' ev hstep with
  | inl hall =>
    have hdec := allowedTransition_strictly_decreases_rank m.state m'.state hall
    unfold machineMeasure
    omega
  | inr hself =>
    have ⟨hseq, _, hev⟩ := hself
    cases hev with
    | inl hcp =>
      cases hcp with
      | intro cp heq =>
        subst heq
        cases hprog with
        | inl hne => exact absurd hseq hne
        | inr hrest =>
          cases hs : m.state <;> simp [execStep, hs] at hstep
          all_goals
            cases hstep with
            | intro _ h2 =>
              cases h2 with
              | intro hcond hm =>
                subst hm
                cases hrest with
                | inl hcpne =>
                  cases hmc : m.cancelProof with
                  | none =>
                    unfold machineMeasure
                    simp [hs, hmc]
                  | some existing =>
                    simp [hmc] at hcond
                    have heqcp : existing = cp := hcond.1
                    subst heqcp
                    simp [hmc] at hcpne
                | inr hlrne => exact absurd rfl hlrne
    | inr hlr =>
      cases hlr with
      | intro lr heq =>
        subst heq
        cases hprog with
        | inl hne => exact absurd hseq hne
        | inr hrest =>
          cases hs : m.state <;> simp [execStep, hs] at hstep
          all_goals
            cases hstep with
            | intro _ h2 =>
              cases h2 with
              | intro hcond hm =>
                subst hm
                cases hrest with
                | inl hcpne => exact absurd rfl hcpne
                | inr hlrne =>
                  cases hml : m.ledgerRefund with
                  | none =>
                    unfold machineMeasure
                    simp [hs, hml]
                  | some existing =>
                    simp [hml] at hcond
                    have heqlr : existing = lr := hcond.1
                    subst heqlr
                    simp [hml] at hlrne

/-! ## 5. Dual-Proof Refund Invariant (`STORNO_CONFIRMED`) -/

/-- **Balance Delta Alone Can NEVER Confirm Storno**:
    If either `cancelProof` or `ledgerRefund` is not already recorded in `m`, supplying a
    `BalanceDeltaSignal` alone NEVER resolves dual proofs and NEVER transitions to `STORNO_CONFIRMED`
    via `confirmStorno` or `reconcileStornoConfirm`. -/
theorem balance_delta_alone_cannot_confirm_storno (m : ExecMachine) (bd : BalanceDeltaSignal)
    (hmiss : m.cancelProof = none ∨ m.ledgerRefund = none) :
    resolveDualProofs m none none (some bd) = none ∧
    execStep m (.confirmStorno none none (some bd)) = none ∧
    execStep m (.reconcileStornoConfirm none none (some bd)) = none := by
  have hres : resolveDualProofs m none none (some bd) = none := by
    cases hmiss with
    | inl hc => simp [resolveDualProofs, hc]
    | inr hl => cases m.cancelProof <;> simp [resolveDualProofs, hl]
  refine ⟨hres, ?_, ?_⟩
  · cases hs : m.state <;> simp [execStep, hs, hres]
  · cases hs : m.state <;> simp [execStep, hs, hres]

/-- **Single Proof + Balance Delta Can NEVER Confirm Storno**:
    - `CancellationProof` + `BalanceDeltaSignal` without `LedgerRefund` ALWAYS fails.
    - `LedgerRefund` + `BalanceDeltaSignal` without `CancellationProof` ALWAYS fails. -/
theorem single_proof_plus_balance_delta_insufficient (m : ExecMachine)
    (cp : CancelProof) (lr : LedgerRefund) (bd : BalanceDeltaSignal) :
    (m.ledgerRefund = none →
      execStep m (.confirmStorno (some cp) none (some bd)) = none ∧
      execStep m (.reconcileStornoConfirm (some cp) none (some bd)) = none) ∧
    (m.cancelProof = none →
      execStep m (.confirmStorno none (some lr) (some bd)) = none ∧
      execStep m (.reconcileStornoConfirm none (some lr) (some bd)) = none) := by
  constructor
  · intro hnl
    have hres : resolveDualProofs m (some cp) none (some bd) = none := by
      cases m.cancelProof <;> simp [resolveDualProofs, hnl]
    constructor <;> (cases hs : m.state <;> simp [execStep, hs, hres])
  · intro hnc
    have hres : resolveDualProofs m none (some lr) (some bd) = none := by
      simp [resolveDualProofs, hnc]
    constructor <;> (cases hs : m.state <;> simp [execStep, hs, hres])

/-- **Spoofed Balance-Delta Evidence Type / Source Strictly Rejected**:
    Neither a `CancelProof` carrying `balanceDeltaSpoof`/`unrecognized` nor a `LedgerRefund`
    carrying `balanceDeltaSpoof`/`unrecognized` can ever pass validation or confirm storno. -/
theorem spoofed_balance_delta_proof_rejected (m : ExecMachine)
    (cp : CancelProof) (lr : LedgerRefund) (bd : Option BalanceDeltaSignal) :
    (cp.evidenceType.isAllowlisted = false →
      validCancelProofFor m cp = false ∧
      resolveDualProofs m (some cp) (some lr) bd = none) ∧
    (lr.source.isAllowlisted = false →
      validLedgerRefundFor m lr = false ∧
      resolveDualProofs m (some cp) (some lr) bd = none) := by
  constructor
  · intro hbad
    have hv : validCancelProofFor m cp = false := by
      simp [validCancelProofFor, hbad]
    refine ⟨hv, ?_⟩
    unfold resolveDualProofs
    cases hmc : m.cancelProof with
    | none =>
      cases hml : m.ledgerRefund with
      | none => simp [hv]
      | some sl => by_cases h2 : lr = sl <;> simp [h2, hv]
    | some sc =>
      cases hml : m.ledgerRefund with
      | none =>
        by_cases h1 : cp = sc
        · subst h1; simp [hv]
        · simp [h1]
      | some sl =>
        by_cases h1 : cp = sc
        · subst h1; by_cases h2 : lr = sl <;> simp [h2, hv]
        · simp [h1]
  · intro hbad
    have hv : validLedgerRefundFor m lr = false := by
      simp [validLedgerRefundFor, hbad]
    refine ⟨hv, ?_⟩
    unfold resolveDualProofs
    cases hmc : m.cancelProof with
    | none =>
      cases hml : m.ledgerRefund with
      | none => simp [hv]
      | some sl =>
        by_cases h2 : lr = sl
        · subst h2; simp [hv]
        · simp [h2]
    | some sc =>
      cases hml : m.ledgerRefund with
      | none =>
        by_cases h1 : cp = sc
        · subst h1; simp [hv]
        · simp [h1]
      | some sl =>
        by_cases h1 : cp = sc
        · subst h1
          by_cases h2 : lr = sl
          · subst h2; simp [hv]
          · simp [h2]
        · simp [h1]

/-- **Recycled Proof Reference Strictly Rejected**:
    A cancellation receipt and ledger refund sharing the same reference ID (`cp.cancelRef = lr.ledgerEntryId`)
    are NOT independent and can NEVER confirm storno. -/
theorem recycled_proof_reference_rejected (m : ExecMachine)
    (cp : CancelProof) (lr : LedgerRefund) (bd : Option BalanceDeltaSignal)
    (hsame : cp.cancelRef = lr.ledgerEntryId) :
    resolveDualProofs m (some cp) (some lr) bd = none := by
  unfold resolveDualProofs
  cases hmc : m.cancelProof with
  | none =>
    cases hml : m.ledgerRefund with
    | none => simp [hsame]
    | some sl =>
      by_cases h2 : lr = sl
      · subst h2; simp [hsame]
      · simp [h2]
  | some sc =>
    cases hml : m.ledgerRefund with
    | none =>
      by_cases h1 : cp = sc
      · subst h1; simp [hsame]
      · simp [h1]
    | some sl =>
      by_cases h1 : cp = sc
      · subst h1
        by_cases h2 : lr = sl
        · subst h2; simp [hsame]
        · simp [h2]
      · simp [h1]

/-- **Amount / Currency / Ticket / Bookmaker / Timestamp Mismatches Strictly Rejected**. -/
theorem mismatched_refund_fields_rejected (m : ExecMachine) (cp : CancelProof) (lr : LedgerRefund) :
    (lr.refundedCents ≠ m.leg1AcceptedCents → validLedgerRefundFor m lr = false) ∧
    (lr.currency ≠ .eur → validLedgerRefundFor m lr = false) ∧
    (lr.ticketId ≠ m.leg1TicketId → validLedgerRefundFor m lr = false) ∧
    (cp.ticketId ≠ m.leg1TicketId → validCancelProofFor m cp = false) ∧
    (cp.book ≠ m.leg1Book → validCancelProofFor m cp = false) ∧
    (lr.book ≠ m.leg1Book → validLedgerRefundFor m lr = false) ∧
    (cp.cancelledAt < m.leg1AcceptedAt → validCancelProofFor m cp = false) ∧
    (lr.confirmedAt < m.leg1AcceptedAt → validLedgerRefundFor m lr = false) := by
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_, ?_, ?_⟩
  · intro h; simp [validLedgerRefundFor, h]
  · intro h; cases hc : lr.currency <;> simp [hc] at h <;> simp [validLedgerRefundFor, hc]
  · intro h; simp [validLedgerRefundFor, h]
  · intro h; simp [validCancelProofFor, h]
  · intro h; simp [validCancelProofFor, h]
  · intro h; simp [validLedgerRefundFor, h]
  · intro h
    have hnot : ¬ (m.leg1AcceptedAt ≤ cp.cancelledAt) := by omega
    simp [validCancelProofFor, hnot]
  · intro h
    have hnot : ¬ (m.leg1AcceptedAt ≤ lr.confirmedAt) := by omega
    simp [validLedgerRefundFor, hnot]

/-- Recording only one proof (`recordCancelProof` or `recordLedgerRefund`) NEVER transitions
    to `STORNO_CONFIRMED`. -/
theorem record_single_proof_never_reaches_stornoConfirmed (m m' : ExecMachine)
    (cp : CancelProof) (lr : LedgerRefund) :
    (execStep m (.recordCancelProof cp) = some m' → m'.state ≠ .stornoConfirmed) ∧
    (execStep m (.recordLedgerRefund lr) = some m' → m'.state ≠ .stornoConfirmed) := by
  constructor
  · intro hstep
    cases hs : m.state <;> simp [execStep, hs] at hstep
    · cases hstep with | intro _ h2 => cases h2 with | intro _ hm => subst hm; simp [hs]
    · cases hstep with | intro _ h2 => cases h2 with | intro _ hm => subst hm; simp [hs]
  · intro hstep
    cases hs : m.state <;> simp [execStep, hs] at hstep
    · cases hstep with | intro _ h2 => cases h2 with | intro _ hm => subst hm; simp [hs]
    · cases hstep with | intro _ h2 => cases h2 with | intro _ hm => subst hm; simp [hs]

/-- Helper: extracting valid independent dual proofs from `resolveDualProofs = some (cp, lr)`. -/
private theorem resolveDualProofs_sound (m : ExecMachine)
    (cpOpt : Option CancelProof) (lrOpt : Option LedgerRefund) (bd : Option BalanceDeltaSignal)
    (cp : CancelProof) (lr : LedgerRefund)
    (hres : resolveDualProofs m cpOpt lrOpt bd = some (cp, lr)) :
    validCancelProofFor m cp = true ∧
    validLedgerRefundFor m lr = true ∧
    cp.cancelRef ≠ lr.ledgerEntryId := by
  unfold resolveDualProofs at hres
  dsimp only at hres
  split at hres
  · rename_i cp0 lr0 _ _
    split at hres
    · rename_i hcond
      simp only [Option.some.injEq, Prod.mk.injEq] at hres
      cases hres with
      | intro h1 h2 =>
        subst h1; subst h2
        simp only [Bool.and_eq_true, decide_eq_true_eq] at hcond
        exact ⟨hcond.1.1, hcond.1.2, hcond.2⟩
    · cases hres
  · cases hres

/-- Dual-proof invariant on `ExecMachine`: whenever `state = stornoConfirmed`, BOTH independent
    valid proofs are durably attached to the execution. -/
def ExecMachine.dualProofInv (m : ExecMachine) : Prop :=
  m.state = .stornoConfirmed →
    ∃ cp lr,
      m.cancelProof = some cp ∧
      m.ledgerRefund = some lr ∧
      validCancelProofFor m cp = true ∧
      validLedgerRefundFor m lr = true ∧
      cp.cancelRef ≠ lr.ledgerEntryId

/-- **Single-Step Dual-Proof Necessity Theorem**:
    ANY single guarded transition entering `STORNO_CONFIRMED` MUST originate from
    `STORNO_SUBMITTING` or `STORNO_UNCERTAIN` and MUST establish BOTH independent valid proofs. -/
theorem step_entering_stornoConfirmed_has_dual_proofs (m m' : ExecMachine) (ev : ExecEvent)
    (hstep : execStep m ev = some m') (hconf : m'.state = .stornoConfirmed) :
    (m.state = .stornoSubmitting ∨ m.state = .stornoUncertain) ∧
    ∃ cp lr,
      m'.cancelProof = some cp ∧
      m'.ledgerRefund = some lr ∧
      validCancelProofFor m' cp = true ∧
      validLedgerRefundFor m' lr = true ∧
      cp.cancelRef ≠ lr.ledgerEntryId := by
  cases ev with
  | confirmStorno cpOpt lrOpt bd =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hres : resolveDualProofs m cpOpt lrOpt bd with
      | none => simp [hres] at hstep
      | some pair =>
        cases pair with
        | mk cp lr =>
          simp [hres] at hstep
          subst hstep
          have ⟨hvc, hvl, hne⟩ := resolveDualProofs_sound m cpOpt lrOpt bd cp lr hres
          simp only [validCancelProofFor, validLedgerRefundFor] at hvc hvl ⊢
          exact ⟨by simp [hs], cp, lr, rfl, rfl, hvc, hvl, hne⟩
  | reconcileStornoConfirm cpOpt lrOpt bd =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hres : resolveDualProofs m cpOpt lrOpt bd with
      | none => simp [hres] at hstep
      | some pair =>
        cases pair with
        | mk cp lr =>
          simp [hres] at hstep
          subst hstep
          have ⟨hvc, hvl, hne⟩ := resolveDualProofs_sound m cpOpt lrOpt bd cp lr hres
          simp only [validCancelProofFor, validLedgerRefundFor] at hvc hvl ⊢
          exact ⟨by simp [hs], cp, lr, rfl, rfl, hvc, hvl, hne⟩
  | abort =>
      cases hs : m.state <;> simp [execStep, hs] at hstep <;> subst hstep <;> cases hconf
  | beginLeg1Submit p w =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases p <;> cases w <;> simp at hstep <;> subst hstep <;> cases hconf
  | retryLeg1 => simp [execStep] at hstep
  | retryLeg2 => simp [execStep] at hstep
  | retryStorno => simp [execStep] at hstep
  | confirmLeg1 tid accAt =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; cases hconf
  | capLeg1 tid accC accAt =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; cases hconf
  | rejectLeg1 =>
      cases hs : m.state <;> simp [execStep, hs] at hstep; subst hstep; cases hconf
  | markLeg1Uncertain =>
      cases hs : m.state <;> simp [execStep, hs] at hstep; subst hstep; cases hconf
  | reconcileLeg1Confirmed hp tid accAt =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; cases hconf
  | reconcileLeg1Capped hp tid accC accAt =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; cases hconf
  | reconcileLeg1Rejected hp =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; cases hconf
  | reconcileLeg1Manual =>
      cases hs : m.state <;> simp [execStep, hs] at hstep; subst hstep; cases hconf
  | failLeg2Prepare =>
      cases hs : m.state <;> simp [execStep, hs] at hstep <;> subst hstep <;> cases hconf
  | enterLeg2Recalc rc unav =>
      cases hs : m.state <;> simp [execStep, hs] at hstep <;>
        (cases unav <;> simp at hstep <;> subst hstep <;> cases hconf)
  | beginLeg2Submit gp =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases gp <;> simp at hstep <;> subst hstep <;> cases hconf
  | confirmLeg2 hok =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hok <;> simp at hstep <;> subst hstep <;> cases hconf
  | rejectLeg2 =>
      cases hs : m.state <;> simp [execStep, hs] at hstep; subst hstep; cases hconf
  | markLeg2Uncertain =>
      cases hs : m.state <;> simp [execStep, hs] at hstep; subst hstep; cases hconf
  | reconcileLeg2Confirmed hp hok =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => cases hok <;> simp at hm <;> subst hm <;> cases hconf
  | reconcileLeg2Rejected hp =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases hstep with | intro _ hm => subst hm; cases hconf
  | reconcileLeg2Manual =>
      cases hs : m.state <;> simp [execStep, hs] at hstep; subst hstep; cases hconf
  | beginStorno we =>
      cases hs : m.state <;> simp [execStep, hs] at hstep
      cases we <;> simp at hstep <;> subst hstep <;> cases hconf
  | recordCancelProof cp =>
      exact absurd hconf ((record_single_proof_never_reaches_stornoConfirmed m m' cp
        ⟨0, .fortunaSK, 0, 0, 0, .eur, .unrecognized⟩).1 hstep)
  | recordLedgerRefund lr =>
      exact absurd hconf ((record_single_proof_never_reaches_stornoConfirmed m m'
        ⟨0, .fortunaSK, 0, 0, .unrecognized⟩ lr).2 hstep)
  | markStornoUncertain =>
      cases hs : m.state <;> simp [execStep, hs] at hstep; subst hstep; cases hconf
  | reconcileStornoManual =>
      cases hs : m.state <;> simp [execStep, hs] at hstep; subst hstep; cases hconf
  | escalateToManual =>
      cases hs : m.state <;> simp [execStep, canEscalateToManual, hs] at hstep <;>
        subst hstep <;> cases hconf

/-- **Multi-Step Dual-Proof Trace Invariant**:
    Starting from `ExecMachine.init`, NO sequence of guarded events can EVER reach
    `STORNO_CONFIRMED` without both independent valid proofs durably verified. -/
theorem trace_preserves_dualProofInv (m m' : ExecMachine) (evs : List ExecEvent)
    (hinv : m.dualProofInv) (hrun : runExecTrace m evs = some m') :
    m'.dualProofInv := by
  induction evs generalizing m with
  | nil =>
    simp only [runExecTrace, Option.some.injEq] at hrun
    subst hrun
    exact hinv
  | cons ev rest ih =>
    simp only [runExecTrace] at hrun
    cases hstep : execStep m ev with
    | none => simp [hstep] at hrun
    | some m1 =>
      simp only [hstep] at hrun
      have hinv1 : m1.dualProofInv := by
        intro hconf
        exact (step_entering_stornoConfirmed_has_dual_proofs m m1 ev hstep hconf).2
      exact ih m1 hinv1 hrun

theorem init_dualProofInv (l1 l2 : LegSpec) (plannedCents : Nat) :
    (ExecMachine.init l1 l2 plannedCents).dualProofInv := by
  intro h
  simp [ExecMachine.init] at h

/-! ## 6. Strict No-Retry Invariant from `LEG1_UNCERTAIN` & `LEG2_UNCERTAIN` -/

/-- Explicit retry events (`retry_leg1`, `retry_leg2`, `retry_storno`) are ALWAYS forbidden. -/
theorem retry_events_always_forbidden (m : ExecMachine) :
    execStep m .retryLeg1 = none ∧
    execStep m .retryLeg2 = none ∧
    execStep m .retryStorno = none := by
  refine ⟨rfl, rfl, rfl⟩

/-- **Uncertain States Reject ALL Submit & Retry Events**:
    From `LEG1_UNCERTAIN`, `LEG2_UNCERTAIN`, or `STORNO_UNCERTAIN`, EVERY submit/re-place
    event and EVERY explicit retry event is strictly rejected (`= none`). -/
theorem uncertain_states_reject_all_submits_and_retries (m : ExecMachine)
    (hunc : isUncertain m.state = true)
    (policyAllowed worstNetPos gatePassed windowEligible : Bool) :
    execStep m (.beginLeg1Submit policyAllowed worstNetPos) = none ∧
    execStep m (.beginLeg2Submit gatePassed) = none ∧
    execStep m (.beginStorno windowEligible) = none ∧
    execStep m .retryLeg1 = none ∧
    execStep m .retryLeg2 = none ∧
    execStep m .retryStorno = none := by
  cases hs : m.state <;> simp [isUncertain, hs] at hunc <;> simp [execStep, hs]

/-- **Strict No-Retry & No-Backtrack from `LEG1_UNCERTAIN`** (single-step AND multi-step):
    From `LEG1_UNCERTAIN`:
    1. Only `{LEG1_CONFIRMED, LEG1_CAPPED, LEG1_REJECTED, MANUAL_INTERVENTION_REQUIRED}` are valid
       single-step targets.
    2. Neither `PLANNED`, `LEG1_SUBMITTING`, nor `LEG1_UNCERTAIN` can EVER be reached in ANY
       number of transitions (`≥ 1`). -/
theorem leg1_uncertain_no_retry_or_backtrack :
    (∀ s', allowedTransition .leg1Uncertain s' = true ↔
      s' = .leg1Confirmed ∨ s' = .leg1Capped ∨ s' = .leg1Rejected ∨ s' = .manualInterventionRequired) ∧
    ¬ ReachablePlus .leg1Uncertain .planned ∧
    ¬ ReachablePlus .leg1Uncertain .leg1Submitting ∧
    ¬ ReachablePlus .leg1Uncertain .leg1Uncertain := by
  refine ⟨?_, ?_, ?_, ?_⟩
  · intro s'; cases s' <;> decide
  · intro h; have hlt := reachablePlus_strictly_decreases_rank h; simp [stateRank] at hlt
  · intro h; have hlt := reachablePlus_strictly_decreases_rank h; simp [stateRank] at hlt
  · exact allowedTransition_acyclic .leg1Uncertain

/-- **Strict No-Retry & No-Backtrack from `LEG2_UNCERTAIN`** (single-step AND multi-step):
    From `LEG2_UNCERTAIN`:
    1. Only `{HEDGED, LEG2_REJECTED_STORNO_NEEDED, MANUAL_INTERVENTION_REQUIRED}` are valid
       single-step targets.
    2. NONE of `PLANNED`, `LEG1_SUBMITTING`, `LEG1_CONFIRMED`, `LEG1_CAPPED`, `LEG1_UNCERTAIN`,
       `LEG2_RECALC`, `LEG2_SUBMITTING`, or `LEG2_UNCERTAIN` can EVER be reached in ANY number
       of transitions (`≥ 1`). -/
theorem leg2_uncertain_no_retry_or_backtrack :
    (∀ s', allowedTransition .leg2Uncertain s' = true ↔
      s' = .hedged ∨ s' = .leg2RejectedStornoNeeded ∨ s' = .manualInterventionRequired) ∧
    ¬ ReachablePlus .leg2Uncertain .planned ∧
    ¬ ReachablePlus .leg2Uncertain .leg1Submitting ∧
    ¬ ReachablePlus .leg2Uncertain .leg1Confirmed ∧
    ¬ ReachablePlus .leg2Uncertain .leg1Capped ∧
    ¬ ReachablePlus .leg2Uncertain .leg1Uncertain ∧
    ¬ ReachablePlus .leg2Uncertain .leg2Recalc ∧
    ¬ ReachablePlus .leg2Uncertain .leg2Submitting ∧
    ¬ ReachablePlus .leg2Uncertain .leg2Uncertain := by
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_, ?_, ?_, ?_⟩
  · intro s'; cases s' <;> decide
  · intro h; have hlt := reachablePlus_strictly_decreases_rank h; simp [stateRank] at hlt
  · intro h; have hlt := reachablePlus_strictly_decreases_rank h; simp [stateRank] at hlt
  · intro h; have hlt := reachablePlus_strictly_decreases_rank h; simp [stateRank] at hlt
  · intro h; have hlt := reachablePlus_strictly_decreases_rank h; simp [stateRank] at hlt
  · intro h; have hlt := reachablePlus_strictly_decreases_rank h; simp [stateRank] at hlt
  · intro h; have hlt := reachablePlus_strictly_decreases_rank h; simp [stateRank] at hlt
  · intro h; have hlt := reachablePlus_strictly_decreases_rank h; simp [stateRank] at hlt
  · exact allowedTransition_acyclic .leg2Uncertain

/-- **Strict No-Retry & No-Backtrack from `STORNO_UNCERTAIN`**:
    Only terminal `{STORNO_CONFIRMED, MANUAL_INTERVENTION_REQUIRED}` are reachable from `STORNO_UNCERTAIN`;
    returning to `STORNO_SUBMITTING` or `LEG2_REJECTED_STORNO_NEEDED` is impossible in any number of steps. -/
theorem storno_uncertain_no_retry_or_backtrack :
    (∀ s', allowedTransition .stornoUncertain s' = true ↔
      s' = .stornoConfirmed ∨ s' = .manualInterventionRequired) ∧
    ¬ ReachablePlus .stornoUncertain .stornoSubmitting ∧
    ¬ ReachablePlus .stornoUncertain .leg2RejectedStornoNeeded ∧
    ¬ ReachablePlus .stornoUncertain .stornoUncertain := by
  refine ⟨?_, ?_, ?_, ?_⟩
  · intro s'; cases s' <;> decide
  · intro h; have hlt := reachablePlus_strictly_decreases_rank h; simp [stateRank] at hlt
  · intro h; have hlt := reachablePlus_strictly_decreases_rank h; simp [stateRank] at hlt
  · exact allowedTransition_acyclic .stornoUncertain

/-- Reconciling `LEG1_UNCERTAIN` or `LEG2_UNCERTAIN` to a non-manual outcome strictly requires
    a definitive `ProviderOutcomeProof` (`hasProviderProof = true`). -/
theorem uncertain_reconcile_requires_provider_proof (m : ExecMachine)
    (tid accC accAt : Nat) (hok : Bool) :
    execStep m (.reconcileLeg1Confirmed false tid accAt) = none ∧
    execStep m (.reconcileLeg1Capped false tid accC accAt) = none ∧
    execStep m (.reconcileLeg1Rejected false) = none ∧
    execStep m (.reconcileLeg2Confirmed false hok) = none ∧
    execStep m (.reconcileLeg2Rejected false) = none := by
  refine ⟨?_, ?_, ?_, ?_, ?_⟩ <;> (cases hs : m.state <;> simp [execStep, hs])

/-- Phase submit-count invariant capturing SQLite `UNIQUE (execution_id, phase)` on `intents`:
    each phase (`LEG1`, `LEG2`, `STORNO`) is submitted at most once, and submit counts match
    the current lifecycle stage (zero before entering that stage, at most 1 thereafter). -/
def ExecMachine.submitCountInv (m : ExecMachine) : Prop :=
  m.leg1SubmitCount ≤ (if stateRank m.state ≤ 9 then 1 else 0) ∧
  m.leg2SubmitCount ≤ (if stateRank m.state ≤ 5 then 1 else 0) ∧
  m.stornoSubmitCount ≤ (if stateRank m.state ≤ 2 then 1 else 0)

theorem init_submitCountInv (l1 l2 : LegSpec) (plannedCents : Nat) :
    (ExecMachine.init l1 l2 plannedCents).submitCountInv := by
  simp [ExecMachine.init, ExecMachine.submitCountInv, stateRank]

theorem step_preserves_submitCountInv (m m' : ExecMachine) (ev : ExecEvent)
    (hinv : m.submitCountInv) (hstep : execStep m ev = some m') :
    m'.submitCountInv := by
  unfold ExecMachine.submitCountInv at hinv ⊢
  cases ev <;> cases hs : m.state <;> simp [execStep, canEscalateToManual, hs] at hstep
  all_goals
    try (subst hstep; simp [stateRank, hs] at hinv ⊢; omega)
    try (cases hstep with | intro _ hm => subst hm; simp [stateRank, hs] at hinv ⊢; omega)
    try (cases hstep with | intro _ h2 => cases h2 with | intro _ hm => subst hm; simp [stateRank, hs] at hinv ⊢; omega)
  case beginLeg1Submit p w =>
    cases p <;> cases w <;> simp at hstep <;> subst hstep <;> simp [stateRank, hs] at hinv ⊢ <;> omega
  case enterLeg2Recalc rc unav =>
    cases unav <;> simp at hstep <;> subst hstep <;> simp [stateRank, hs] at hinv ⊢ <;> omega
  case enterLeg2Recalc rc unav =>
    cases unav <;> simp at hstep <;> subst hstep <;> simp [stateRank, hs] at hinv ⊢ <;> omega
  case beginLeg2Submit gp =>
    cases gp <;> simp at hstep <;> subst hstep <;> simp [stateRank, hs] at hinv ⊢ <;> omega
  case confirmLeg2 hok =>
    cases hok <;> simp at hstep <;> subst hstep <;> simp [stateRank, hs] at hinv ⊢ <;> omega
  case reconcileLeg2Confirmed hp hok =>
    cases hstep with
    | intro _ hm => cases hok <;> simp at hm <;> subst hm <;> simp [stateRank, hs] at hinv ⊢ <;> omega
  case beginStorno we =>
    cases we <;> simp at hstep <;> subst hstep <;> simp [stateRank, hs] at hinv ⊢ <;> omega
  case confirmStorno cpOpt lrOpt bd =>
    cases hres : resolveDualProofs m cpOpt lrOpt bd with
    | none => simp [hres] at hstep
    | some pair => simp [hres] at hstep; subst hstep; simp [stateRank, hs] at hinv ⊢; omega
  case reconcileStornoConfirm cpOpt lrOpt bd =>
    cases hres : resolveDualProofs m cpOpt lrOpt bd with
    | none => simp [hres] at hstep
    | some pair => simp [hres] at hstep; subst hstep; simp [stateRank, hs] at hinv ⊢; omega

/-- **Zero Double-Placement Theorem (Multi-Step Trace Induction)**:
    Across EVERY valid trace from `ExecMachine.init`, Leg 1, Leg 2, and Storno are each
    submitted AT MOST ONCE (`≤ 1`). -/
theorem trace_at_most_one_submit_per_phase (m m' : ExecMachine) (evs : List ExecEvent)
    (hinv : m.submitCountInv) (hrun : runExecTrace m evs = some m') :
    m'.submitCountInv ∧
    m'.leg1SubmitCount ≤ 1 ∧ m'.leg2SubmitCount ≤ 1 ∧ m'.stornoSubmitCount ≤ 1 := by
  have hfin : m'.submitCountInv := by
    induction evs generalizing m with
    | nil =>
      simp only [runExecTrace, Option.some.injEq] at hrun
      subst hrun
      exact hinv
    | cons ev rest ih =>
      simp only [runExecTrace] at hrun
      cases hstep : execStep m ev with
      | none => simp [hstep] at hrun
      | some m1 =>
        simp only [hstep] at hrun
        exact ih m1 (step_preserves_submitCountInv m m1 ev hinv hstep) hrun
  refine ⟨hfin, ?_, ?_, ?_⟩
  · have h := hfin.1; split at h <;> omega
  · have h := hfin.2.1; split at h <;> omega
  · have h := hfin.2.2; split at h <;> omega

/-! ## 7. Crash / Restart Journal Idempotency & Replay Model -/

/-- Append-only journal entry (`journal_entries` table in `journal.py:345-357`). -/
structure JournalEntryRecord where
  cmdId : Nat
  payloadHash : Nat
  fromState : ExecState
  toState : ExecState
  isSubmitIntent : Bool
  deriving Repr, DecidableEq

/-- Durable SQLite WAL journal state for one execution (`journal.py:390-748`). -/
structure JournalState where
  machine : ExecMachine
  entries : List JournalEntryRecord
  deriving Repr, DecidableEq

/-- Deterministic command invocation submitted to the durable journal. -/
structure JournalCmd where
  cmdId : Nat
  payloadHash : Nat
  ev : ExecEvent
  deriving Repr, DecidableEq

/-- Result of a journaled command (`TransitionOutcome` / `IdempotencyConflictError` / guard error). -/
inductive CommandResult where
  | committed (state : ExecState) (externalSubmitAllowed : Bool)
  | replayed (recordedState : ExecState)
  | conflict
  | rejected
  deriving Repr, DecidableEq

/-- Exact `external_submit_allowed` flag: `true` ONLY on fresh transition into a `*_SUBMITTING` state
    (`state_machine.py:1206, 2031, 2463`). Replayed commands ALWAYS yield `externalSubmitAllowed = false`. -/
def CommandResult.externalSubmitAllowed : CommandResult → Bool
  | .committed _ allow => allow
  | .replayed _ => false
  | .conflict => false
  | .rejected => false

/-- Lookup committed `command_id` in the append-only journal (`_lookup_idempotency`, `journal.py:466-507`). -/
def lookupCmdId (cmdId : Nat) : List JournalEntryRecord → Option JournalEntryRecord
  | [] => none
  | e :: rest => if e.cmdId = cmdId then some e else lookupCmdId cmdId rest

theorem lookupCmdId_cons_self (e : JournalEntryRecord) (rest : List JournalEntryRecord) :
    lookupCmdId e.cmdId (e :: rest) = some e := by
  simp [lookupCmdId]

theorem lookupCmdId_cons_of_some (cmdId : Nat) (e hd : JournalEntryRecord)
    (rest : List JournalEntryRecord) (h : lookupCmdId cmdId rest = some e)
    (hne : hd.cmdId ≠ cmdId) :
    lookupCmdId cmdId (hd :: rest) = some e := by
  simp [lookupCmdId, hne, h]

/-- Initial durable journal state right after `PLAN` commits (`ExecutionStateMachine.plan`). -/
def JournalState.init (l1 l2 : LegSpec) (plannedCents : Nat) : JournalState where
  machine := ExecMachine.init l1 l2 plannedCents
  entries := []

/-- Atomic transactional command execution mirroring `ExecutionJournal.record_transition`
    + `replay_if_committed` (`journal.py:582-748`).
    - Duplicate `cmdId` with same `payloadHash`: strict no-op, `.replayed`, `externalSubmitAllowed = false`.
    - Duplicate `cmdId` with different `payloadHash`: strict no-op, `.conflict`.
    - Fresh `cmdId` failing state/guard check: transaction rolls back, strict no-op, `.rejected`.
    - Fresh `cmdId` passing guards: atomically updates `machine` and appends entry. -/
def applyCommand (j : JournalState) (cmd : JournalCmd) : JournalState × CommandResult :=
  match lookupCmdId cmd.cmdId j.entries with
  | some existing =>
      if existing.payloadHash = cmd.payloadHash then
        (j, .replayed existing.toState)
      else
        (j, .conflict)
  | none =>
      match execStep j.machine cmd.ev with
      | none => (j, .rejected)
      | some m' =>
          let isSub := isSubmitting m'.state && !(j.machine.state == m'.state)
          let entry : JournalEntryRecord :=
            { cmdId := cmd.cmdId
              payloadHash := cmd.payloadHash
              fromState := j.machine.state
              toState := m'.state
              isSubmitIntent := isSub }
          ({ machine := m', entries := entry :: j.entries }, .committed m'.state isSub)

/-- Exact crash-recovery function mirroring `recover_execution` (`journal.py:978-1043`).
    Converts any in-flight `*_SUBMITTING` state to `*_UNCERTAIN` with a deterministic
    recovery record; strictly a NO-OP on all other 13 states (including terminals and uncertains). -/
def recoverJournal (j : JournalState) (recoveryCmdId : Nat) : JournalState :=
  match submittingToUncertain j.machine.state with
  | none => j
  | some unc =>
      let m' := { j.machine with state := unc }
      let entry : JournalEntryRecord :=
        { cmdId := recoveryCmdId
          payloadHash := 0
          fromState := j.machine.state
          toState := unc
          isSubmitIntent := false }
      { machine := m', entries := entry :: j.entries }

/-- Repeat `applyCommand` `n` times with the same command. -/
def replayCmdN (n : Nat) (j : JournalState) (cmd : JournalCmd) : JournalState :=
  match n with
  | 0 => j
  | k + 1 => replayCmdN k (applyCommand j cmd).1 cmd

/-- Apply a list of commands sequentially against a journal. -/
def runJournalCmds (j : JournalState) : List JournalCmd → JournalState
  | [] => j
  | c :: rest => runJournalCmds (applyCommand j c).1 rest

/-- Interleaved operations of normal commands and crash recoveries. -/
inductive JournalOp where
  | cmd (c : JournalCmd)
  | recover (recoveryCmdId : Nat)
  deriving Repr, DecidableEq

def applyJournalOp (j : JournalState) : JournalOp → JournalState
  | .cmd c => (applyCommand j c).1
  | .recover rid => recoverJournal j rid

def runJournalOps (j : JournalState) : List JournalOp → JournalState
  | [] => j
  | op :: rest => runJournalOps (applyJournalOp j op) rest

/-- **Committed Command Replay Is a Strict No-Op** (matching payload hash):
    leaves `JournalState` identical and ALWAYS yields `externalSubmitAllowed = false`. -/
theorem applyCommand_replay_unchanged (j : JournalState) (cmd : JournalCmd)
    (e : JournalEntryRecord)
    (hseen : lookupCmdId cmd.cmdId j.entries = some e)
    (hsame : e.payloadHash = cmd.payloadHash) :
    applyCommand j cmd = (j, .replayed e.toState) ∧
    (applyCommand j cmd).2.externalSubmitAllowed = false := by
  simp [applyCommand, hseen, hsame, CommandResult.externalSubmitAllowed]

/-- **Conflicting Command Replay Is a Strict No-Op** (`IdempotencyConflictError`). -/
theorem applyCommand_conflict_unchanged (j : JournalState) (cmd : JournalCmd)
    (e : JournalEntryRecord)
    (hseen : lookupCmdId cmd.cmdId j.entries = some e)
    (hdiff : e.payloadHash ≠ cmd.payloadHash) :
    applyCommand j cmd = (j, .conflict) ∧
    (applyCommand j cmd).2.externalSubmitAllowed = false := by
  simp [applyCommand, hseen, hdiff, CommandResult.externalSubmitAllowed]

/-- **Single-Command Idempotency Theorem**:
    Applying any command `cmd` twice yields the exact same `JournalState` as applying it once,
    and the second invocation NEVER permits external submission (`externalSubmitAllowed = false`). -/
theorem applyCommand_twice_idempotent (j : JournalState) (cmd : JournalCmd) :
    let r1 := applyCommand j cmd
    let r2 := applyCommand r1.1 cmd
    r2.1 = r1.1 ∧ r2.2.externalSubmitAllowed = false := by
  dsimp only
  unfold applyCommand
  cases hlook : lookupCmdId cmd.cmdId j.entries with
  | some existing =>
    by_cases heq : existing.payloadHash = cmd.payloadHash <;>
      simp [hlook, heq, CommandResult.externalSubmitAllowed]
  | none =>
    cases hstep : execStep j.machine cmd.ev with
    | none =>
      simp [hlook, hstep, CommandResult.externalSubmitAllowed]
    | some m' =>
      dsimp only
      simp [lookupCmdId, CommandResult.externalSubmitAllowed]

/-- **k-Fold Command Replay Idempotency** (by induction on `n`):
    replaying a committed `cmd` any `n` additional times leaves `JournalState` strictly unchanged. -/
theorem applyCommand_replayN_idempotent (n : Nat) (j : JournalState) (cmd : JournalCmd)
    (e : JournalEntryRecord) (hseen : lookupCmdId cmd.cmdId j.entries = some e) :
    replayCmdN n j cmd = j := by
  induction n with
  | zero => rfl
  | succ k ih =>
    simp only [replayCmdN]
    have h1 : (applyCommand j cmd).1 = j := by
      unfold applyCommand
      rw [hseen]
      by_cases heq : e.payloadHash = cmd.payloadHash <;> simp [heq]
    rw [h1]
    exact ih

/-- **Crash Recovery Idempotency Theorem** (`recover(recover(j)) = recover(j)`):
    running `recover_execution` repeatedly after any crash is strictly idempotent. -/
theorem recoverJournal_idempotent (j : JournalState) (rid1 rid2 : Nat) :
    recoverJournal (recoverJournal j rid1) rid2 = recoverJournal j rid1 := by
  unfold recoverJournal
  cases hs : j.machine.state <;> simp [submittingToUncertain, hs]

/-- **Crash Recovery Never Exits Terminal States**:
    for any terminal state (`HEDGED`, `STORNO_CONFIRMED`, `ABORTED`, `MANUAL_INTERVENTION_REQUIRED`),
    `recoverJournal` is the identity function. -/
theorem recoverJournal_preserves_terminal (j : JournalState) (rid : Nat)
    (ht : isTerminal j.machine.state = true) :
    recoverJournal j rid = j := by
  cases hs : j.machine.state <;> simp [isTerminal, hs] at ht <;>
    simp [recoverJournal, submittingToUncertain, hs]

/-- **Crash Recovery Maps In-Flight Submits to Uncertain Without Double-Placing**:
    `*_SUBMITTING` maps strictly to `*_UNCERTAIN` with all submit counters strictly unchanged. -/
theorem recoverJournal_submitting_to_uncertain_no_double_place (j : JournalState) (rid : Nat)
    (hsub : isSubmitting j.machine.state = true) :
    let j' := recoverJournal j rid
    isUncertain j'.machine.state = true ∧
    j'.machine.leg1SubmitCount = j.machine.leg1SubmitCount ∧
    j'.machine.leg2SubmitCount = j.machine.leg2SubmitCount ∧
    j'.machine.stornoSubmitCount = j.machine.stornoSubmitCount := by
  cases hs : j.machine.state <;> simp [isSubmitting, hs] at hsub <;>
    simp [recoverJournal, submittingToUncertain, isUncertain, hs]

/-- **Terminal States Are Permanently Absorbing Under Arbitrary Commands & Recoveries**:
    Once an execution reaches ANY terminal state, NO sequence of commands (replayed, fresh,
    conflicting, or malformed) and NO crash recoveries can EVER change `j.machine.state`. -/
theorem terminal_absorbing_under_any_ops (j : JournalState) (ops : List JournalOp)
    (ht : isTerminal j.machine.state = true) :
    (runJournalOps j ops).machine.state = j.machine.state := by
  induction ops generalizing j with
  | nil => rfl
  | cons op rest ih =>
    simp only [runJournalOps]
    have hstep_eq : (applyJournalOp j op).machine.state = j.machine.state := by
      cases op with
      | recover rid =>
        simp only [applyJournalOp]
        rw [recoverJournal_preserves_terminal j rid ht]
      | cmd c =>
        simp only [applyJournalOp, applyCommand]
        cases lookupCmdId c.cmdId j.entries with
        | some existing =>
          by_cases heq : existing.payloadHash = c.payloadHash <;> simp [heq]
        | none =>
          rw [execStep_terminal_none j.machine c.ev ht]
    have ht' : isTerminal (applyJournalOp j op).machine.state = true := by
      rw [hstep_eq]; exact ht
    rw [ih (applyJournalOp j op) ht', hstep_eq]

/-- **After-Commit Crash + Recovery + Replay Never Double-Places**:
    When a fresh submit command `cmd` commits (yielding `externalSubmitAllowed = true`),
    and the process crashes immediately after commit, recovers via `recoverJournal` (with
    distinct `recoveryCmdId ≠ cmd.cmdId`), and replays `cmd`:
    1. Recovery lands in an `*_UNCERTAIN` state.
    2. Replaying `cmd` is a strict no-op on the recovered journal and yields
       `externalSubmitAllowed = false` (ZERO double-placement!).
    3. Any fresh retry or submit command with a new `cmdId2` is strictly `.rejected`. -/
theorem crash_after_commit_recover_replay_no_double_place
    (j j1 : JournalState) (cmd : JournalCmd) (s1 : ExecState) (rid : Nat)
    (hfresh : applyCommand j cmd = (j1, .committed s1 true))
    (hrid_ne : rid ≠ cmd.cmdId) :
    let jRec := recoverJournal j1 rid
    isUncertain jRec.machine.state = true ∧
    applyCommand jRec cmd = (jRec, .replayed s1) ∧
    (applyCommand jRec cmd).2.externalSubmitAllowed = false ∧
    jRec.machine.leg1SubmitCount = j1.machine.leg1SubmitCount ∧
    jRec.machine.leg2SubmitCount = j1.machine.leg2SubmitCount ∧
    jRec.machine.stornoSubmitCount = j1.machine.stornoSubmitCount := by
  unfold applyCommand at hfresh
  cases hlook : lookupCmdId cmd.cmdId j.entries with
  | some existing =>
    simp only [hlook] at hfresh
    split at hfresh <;> cases hfresh
  | none =>
    simp only [hlook] at hfresh
    cases hstep : execStep j.machine cmd.ev with
    | none => simp [hstep] at hfresh
    | some m' =>
      simp only [hstep, Prod.mk.injEq, CommandResult.committed.injEq] at hfresh
      have ⟨hj1, hs1, hsub_true⟩ := hfresh
      subst hj1; subst hs1
      have hsub : isSubmitting m'.state = true := by
        simp only [Bool.and_eq_true] at hsub_true
        exact hsub_true.1
      let entry : JournalEntryRecord :=
        { cmdId := cmd.cmdId, payloadHash := cmd.payloadHash,
          fromState := j.machine.state, toState := m'.state,
          isSubmitIntent := isSubmitting m'.state && !(j.machine.state == m'.state) }
      have hrec_props := recoverJournal_submitting_to_uncertain_no_double_place
        { machine := m', entries := entry :: j.entries }
        rid hsub
      dsimp only
      refine ⟨hrec_props.1, ?_, ?_, hrec_props.2.1, hrec_props.2.2.1, hrec_props.2.2.2⟩
      · cases hs : m'.state <;> simp [isSubmitting, hs] at hsub <;>
          simp [recoverJournal, submittingToUncertain, applyCommand, lookupCmdId, hs, hrid_ne]
      · cases hs : m'.state <;> simp [isSubmitting, hs] at hsub <;>
          simp [recoverJournal, submittingToUncertain, applyCommand, lookupCmdId, hs, hrid_ne,
            CommandResult.externalSubmitAllowed]

/-- Repeat `recoverJournal` `n` times. -/
def recoverJournalN (n : Nat) (j : JournalState) (rid : Nat) : JournalState :=
  match n with
  | 0 => j
  | k + 1 => recoverJournalN k (recoverJournal j rid) rid

/-- **n-Fold Crash Recovery Idempotency**:
    Running `recover_execution` any `n + 1` times produces the exact same journal as running it once. -/
theorem recoverJournal_n_idempotent (n : Nat) (j : JournalState) (rid : Nat) :
    recoverJournalN (n + 1) j rid = recoverJournal j rid := by
  induction n with
  | zero => rfl
  | succ k ih =>
    simp only [recoverJournalN] at ih ⊢
    rw [recoverJournal_idempotent j rid rid]
    exact ih

/-- **Append-Only Journal Lookup Persistence**:
    Once a command ID is recorded in `j.entries`, NO subsequent command or crash recovery
    can ever erase it from the append-only journal. -/
theorem journal_ops_preserve_committed_lookup (j : JournalState) (ops : List JournalOp)
    (cmdId : Nat) (e : JournalEntryRecord)
    (hseen : lookupCmdId cmdId j.entries = some e) :
    ∃ e', lookupCmdId cmdId (runJournalOps j ops).entries = some e' := by
  induction ops generalizing j e with
  | nil => exact ⟨e, hseen⟩
  | cons op rest ih =>
    simp only [runJournalOps]
    have hstep : ∃ e1, lookupCmdId cmdId (applyJournalOp j op).entries = some e1 := by
      cases op with
      | recover rid =>
        simp only [applyJournalOp, recoverJournal]
        cases submittingToUncertain j.machine.state with
        | none => exact ⟨e, hseen⟩
        | some unc =>
          by_cases hrid : rid = cmdId
          · subst hrid
            exact ⟨_, lookupCmdId_cons_self _ j.entries⟩
          · exact ⟨e, lookupCmdId_cons_of_some cmdId e _ j.entries hseen hrid⟩
      | cmd c =>
        simp only [applyJournalOp, applyCommand]
        cases lookupCmdId c.cmdId j.entries with
        | some existing =>
          by_cases heq : existing.payloadHash = c.payloadHash
          · simp [heq]; exact ⟨e, hseen⟩
          · simp [heq]; exact ⟨e, hseen⟩
        | none =>
          cases execStep j.machine c.ev with
          | none => exact ⟨e, hseen⟩
          | some m' =>
            by_cases hcid : c.cmdId = cmdId
            · subst hcid
              exact ⟨_, lookupCmdId_cons_self _ j.entries⟩
            · exact ⟨e, lookupCmdId_cons_of_some cmdId e _ j.entries hseen hcid⟩
    have ⟨e1, he1⟩ := hstep
    exact ih (applyJournalOp j op) e1 he1

/-- Inductive witness that every command in a prefix trace committed (not rejected). -/
inductive AllCommitted : JournalState → List JournalCmd → Prop where
  | nil (j : JournalState) : AllCommitted j []
  | cons (j : JournalState) (c : JournalCmd) (rest : List JournalCmd)
      (hcomm : (applyCommand j c).2 ≠ .rejected)
      (hrest : AllCommitted (applyCommand j c).1 rest) :
      AllCommitted j (c :: rest)

/-- **Committed-Log Replay Invariance**:
    Replaying ANY sequence of already-committed commands (in any order, duplicated any number
    of times, even with mutated payloads) against `j` leaves `j` strictly unchanged. -/
theorem replay_committed_cmds_noop (j : JournalState) (replays : List JournalCmd)
    (hall : ∀ c, ListMem c replays → ∃ e, lookupCmdId c.cmdId j.entries = some e) :
    runJournalCmds j replays = j := by
  induction replays with
  | nil => rfl
  | cons c rest ih =>
    simp only [runJournalCmds]
    have ⟨e, he⟩ := hall c (.head rest)
    have h1 : (applyCommand j c).1 = j := by
      unfold applyCommand
      rw [he]
      by_cases heq : e.payloadHash = c.payloadHash <;> simp [heq]
    rw [h1]
    apply ih
    intro c' hc'
    exact hall c' (.tail c hc')

/-- **Crash-Prefix Replay Idempotency Theorem**:
    If a command prefix `prefixCmds` executed and committed from `j0`, and ANY further
    sequence of commands and crash recoveries `tailOps` subsequently ran producing `jFinal`,
    then replaying `prefixCmds` on top of `jFinal` is a strict NO-OP (`runJournalCmds jFinal prefixCmds = jFinal`). -/
theorem replay_prefix_of_committed_trace_noop (j0 : JournalState)
    (prefixCmds : List JournalCmd) (tailOps : List JournalOp)
    (hcomm : AllCommitted j0 prefixCmds) :
    let jFinal := runJournalOps (runJournalCmds j0 prefixCmds) tailOps
    runJournalCmds jFinal prefixCmds = jFinal := by
  have hall : ∀ c, ListMem c prefixCmds →
      ∃ e, lookupCmdId c.cmdId (runJournalOps (runJournalCmds j0 prefixCmds) tailOps).entries = some e := by
    have hpref : ∀ c, ListMem c prefixCmds →
        ∃ e, lookupCmdId c.cmdId (runJournalCmds j0 prefixCmds).entries = some e := by
      induction hcomm with
      | nil j =>
        intro c hmem; cases hmem
      | cons j c rest hne hrest ih =>
        intro c' hmem
        cases hmem with
        | head _ =>
          have h1 : ∃ e1, lookupCmdId c.cmdId (applyCommand j c).1.entries = some e1 := by
            unfold applyCommand at hne ⊢
            cases hlook : lookupCmdId c.cmdId j.entries with
            | some existing =>
              by_cases heq : existing.payloadHash = c.payloadHash
              · simp [hlook, heq]
              · simp [hlook, heq]
            | none =>
              simp only [hlook] at hne ⊢
              cases hst : execStep j.machine c.ev with
              | none => simp [hst] at hne
              | some m' =>
                dsimp only
                exact ⟨_, lookupCmdId_cons_self _ j.entries⟩
          have ⟨e1, he1⟩ := h1
          have hops : runJournalCmds (applyCommand j c).1 rest =
              runJournalOps (applyCommand j c).1 (rest.map JournalOp.cmd) := by
            suffices ∀ j' (cs : List JournalCmd), runJournalCmds j' cs = runJournalOps j' (cs.map JournalOp.cmd) from
              this (applyCommand j c).1 rest
            intro j' cs
            induction cs generalizing j' with
            | nil => rfl
            | cons x xs ihcs => exact ihcs (applyCommand j' x).1
          simp only [runJournalCmds]
          rw [hops]
          exact journal_ops_preserve_committed_lookup (applyCommand j c).1 (rest.map JournalOp.cmd) c.cmdId e1 he1
        | tail _ hmem' =>
          simp only [runJournalCmds]
          exact ih c' hmem'
    intro c hmem
    have ⟨e0, he0⟩ := hpref c hmem
    exact journal_ops_preserve_committed_lookup (runJournalCmds j0 prefixCmds) tailOps c.cmdId e0 he0
  exact replay_committed_cmds_noop _ prefixCmds hall

/-- Combined global safety invariant preserved across arbitrary interleaved commands AND crash recoveries. -/
def JournalState.safetyInv (j : JournalState) : Prop :=
  j.machine.dualProofInv ∧ j.machine.submitCountInv

theorem journal_init_safetyInv (l1 l2 : LegSpec) (plannedCents : Nat) :
    (JournalState.init l1 l2 plannedCents).safetyInv :=
  ⟨init_dualProofInv l1 l2 plannedCents, init_submitCountInv l1 l2 plannedCents⟩

theorem recoverJournal_preserves_safetyInv (j : JournalState) (rid : Nat)
    (hinv : j.safetyInv) :
    (recoverJournal j rid).safetyInv := by
  have ⟨hd, hs⟩ := hinv
  unfold JournalState.safetyInv recoverJournal
  cases hst : j.machine.state <;> simp only [submittingToUncertain, hst]
  all_goals first
    | exact ⟨hd, hs⟩
    | (constructor
       · intro hc; cases hc
       · unfold ExecMachine.submitCountInv at hs ⊢
         simp [stateRank, hst] at hs ⊢
         omega)

theorem applyJournalOp_preserves_safetyInv (j : JournalState) (op : JournalOp)
    (hinv : j.safetyInv) :
    (applyJournalOp j op).safetyInv := by
  cases op with
  | recover rid => exact recoverJournal_preserves_safetyInv j rid hinv
  | cmd c =>
    simp only [applyJournalOp, applyCommand]
    cases lookupCmdId c.cmdId j.entries with
    | some existing =>
      by_cases heq : existing.payloadHash = c.payloadHash <;> simp [heq, hinv]
    | none =>
      cases hstep : execStep j.machine c.ev with
      | none => exact hinv
      | some m' =>
        refine ⟨?_, step_preserves_submitCountInv j.machine m' c.ev hinv.2 hstep⟩
        intro hconf
        exact (step_entering_stornoConfirmed_has_dual_proofs j.machine m' c.ev hstep hconf).2

/-- **Master End-to-End Crash/Restart Safety Theorem**:
    Starting from `JournalState.init`, across ANY arbitrary sequence of commands, duplicate
    replays, conflicts, rejected transitions, and mid-flight crash recoveries:
    1. Dual-proof refund invariant holds (`STORNO_CONFIRMED` implies both independent valid proofs).
    2. Each submit phase (`LEG1`, `LEG2`, `STORNO`) executes AT MOST ONCE (`≤ 1`, zero double-place). -/
theorem journal_ops_preserve_global_safety (l1 l2 : LegSpec) (plannedCents : Nat)
    (ops : List JournalOp) :
    let jFinal := runJournalOps (JournalState.init l1 l2 plannedCents) ops
    jFinal.machine.dualProofInv ∧
    jFinal.machine.leg1SubmitCount ≤ 1 ∧
    jFinal.machine.leg2SubmitCount ≤ 1 ∧
    jFinal.machine.stornoSubmitCount ≤ 1 := by
  have hinv : (runJournalOps (JournalState.init l1 l2 plannedCents) ops).safetyInv := by
    suffices ∀ j, j.safetyInv → (runJournalOps j ops).safetyInv from
      this (JournalState.init l1 l2 plannedCents) (journal_init_safetyInv l1 l2 plannedCents)
    induction ops with
    | nil => intro j hj; exact hj
    | cons op rest ih =>
      intro j hj
      exact ih (applyJournalOp j op) (applyJournalOp_preserves_safetyInv j op hj)
  dsimp only
  refine ⟨hinv.1, ?_, ?_, ?_⟩
  · have h := hinv.2.1; split at h <;> omega
  · have h := hinv.2.2.1; split at h <;> omega
  · have h := hinv.2.2.2; split at h <;> omega

/-- One local day only. A true input requests a charge for a counted
    attempt; a saturated counter refuses it. No model of civil-time resets. -/
def r21CountNext (used : Nat) (charged : Bool) : Nat :=
  if charged = true ∧ used < 3 then used + 1 else used

theorem r21_count_monotone (used : Nat) (charged : Bool) (h : used ≤ 3) :
    used ≤ r21CountNext used charged ∧ r21CountNext used charged ≤ 3 := by
  unfold r21CountNext
  split
  · rename_i hstep
    exact ⟨Nat.le_succ used, hstep.2⟩
  · exact ⟨Nat.le_refl used, h⟩

def runR21Charges (used : Nat) : List Bool → Nat
  | [] => used
  | charged :: rest => runR21Charges (r21CountNext used charged) rest

/-- Monotonicity and the cap hold for every finite trace in one day. -/
theorem r21_day_trace_bounded (charges : List Bool) (used : Nat) (h : used ≤ 3) :
    used ≤ runR21Charges used charges ∧ runR21Charges used charges ≤ 3 := by
  induction charges generalizing used with
  | nil => exact ⟨Nat.le_refl used, h⟩
  | cons charged rest ih =>
    have hs := r21_count_monotone used charged h
    have hr := ih (r21CountNext used charged) hs.2
    exact ⟨Nat.le_trans hs.1 hr.1, hr.2⟩

/-- Combine journal replay/recovery and the immediate no-retry rule.
    This is about the final reachable state, not the database implementation. -/
theorem r21_journal_uncertain_guard (l1 l2 : LegSpec) (plannedCents : Nat)
    (ops : List JournalOp) (policyAllowed worstNetPos gatePassed windowEligible : Bool) :
    let m := (runJournalOps (JournalState.init l1 l2 plannedCents) ops).machine
    m.dualProofInv ∧
    (isUncertain m.state = true →
      execStep m (.beginLeg1Submit policyAllowed worstNetPos) = none ∧
      execStep m (.beginLeg2Submit gatePassed) = none ∧
      execStep m (.beginStorno windowEligible) = none ∧
      execStep m .retryLeg1 = none ∧
      execStep m .retryLeg2 = none ∧
      execStep m .retryStorno = none) := by
  dsimp only
  exact ⟨(journal_ops_preserve_global_safety l1 l2 plannedCents ops).1,
    fun h => uncertain_states_reject_all_submits_and_retries _ h
      policyAllowed worstNetPos gatePassed windowEligible⟩

end Surebet.ExecutionStateMachine

/-! ## Axiom Verification (`#print axioms` for every public theorem) -/

#print axioms Surebet.ExecutionStateMachine.state_machine_cardinality
#print axioms Surebet.ExecutionStateMachine.allExecStates_complete
#print axioms Surebet.ExecutionStateMachine.storno_matrix_verified_classification
#print axioms Surebet.ExecutionStateMachine.legLe_verified_before_nonverified
#print axioms Surebet.ExecutionStateMachine.storno_ordering_pair_invariant
#print axioms Surebet.ExecutionStateMachine.storno_non_cancellable_never_first
#print axioms Surebet.ExecutionStateMachine.storno_synottip_stake_unknown_never_first
#print axioms Surebet.ExecutionStateMachine.storno_ordering_list_invariant
#print axioms Surebet.ExecutionStateMachine.storno_verified_rank_chain
#print axioms Surebet.ExecutionStateMachine.storno_window_fail_closed
#print axioms Surebet.ExecutionStateMachine.execStep_respects_allowedTransition
#print axioms Surebet.ExecutionStateMachine.stateRank_le_ten
#print axioms Surebet.ExecutionStateMachine.stateRank_zero_iff_terminal
#print axioms Surebet.ExecutionStateMachine.allowedTransition_strictly_decreases_rank
#print axioms Surebet.ExecutionStateMachine.allowedTransition_irrefl
#print axioms Surebet.ExecutionStateMachine.no_transition_from_terminal
#print axioms Surebet.ExecutionStateMachine.execStep_terminal_none
#print axioms Surebet.ExecutionStateMachine.reachablePlus_strictly_decreases_rank
#print axioms Surebet.ExecutionStateMachine.allowedTransition_acyclic
#print axioms Surebet.ExecutionStateMachine.validStatePath_length_le_rank_diff
#print axioms Surebet.ExecutionStateMachine.validStatePath_length_le_ten
#print axioms Surebet.ExecutionStateMachine.validStatePath_max_length_is_terminal
#print axioms Surebet.ExecutionStateMachine.longest_path_exact_ten_steps
#print axioms Surebet.ExecutionStateMachine.deadlock_free_abstract
#print axioms Surebet.ExecutionStateMachine.deadlock_free_machine
#print axioms Surebet.ExecutionStateMachine.terminal_reachable_within_two_steps
#print axioms Surebet.ExecutionStateMachine.machine_reaches_terminal_within_two_events
#print axioms Surebet.ExecutionStateMachine.machineMeasure_decreases_on_progress
#print axioms Surebet.ExecutionStateMachine.balance_delta_alone_cannot_confirm_storno
#print axioms Surebet.ExecutionStateMachine.single_proof_plus_balance_delta_insufficient
#print axioms Surebet.ExecutionStateMachine.spoofed_balance_delta_proof_rejected
#print axioms Surebet.ExecutionStateMachine.recycled_proof_reference_rejected
#print axioms Surebet.ExecutionStateMachine.mismatched_refund_fields_rejected
#print axioms Surebet.ExecutionStateMachine.record_single_proof_never_reaches_stornoConfirmed
#print axioms Surebet.ExecutionStateMachine.step_entering_stornoConfirmed_has_dual_proofs
#print axioms Surebet.ExecutionStateMachine.trace_preserves_dualProofInv
#print axioms Surebet.ExecutionStateMachine.init_dualProofInv
#print axioms Surebet.ExecutionStateMachine.retry_events_always_forbidden
#print axioms Surebet.ExecutionStateMachine.uncertain_states_reject_all_submits_and_retries
#print axioms Surebet.ExecutionStateMachine.leg1_uncertain_no_retry_or_backtrack
#print axioms Surebet.ExecutionStateMachine.leg2_uncertain_no_retry_or_backtrack
#print axioms Surebet.ExecutionStateMachine.storno_uncertain_no_retry_or_backtrack
#print axioms Surebet.ExecutionStateMachine.uncertain_reconcile_requires_provider_proof
#print axioms Surebet.ExecutionStateMachine.init_submitCountInv
#print axioms Surebet.ExecutionStateMachine.step_preserves_submitCountInv
#print axioms Surebet.ExecutionStateMachine.trace_at_most_one_submit_per_phase
#print axioms Surebet.ExecutionStateMachine.lookupCmdId_cons_self
#print axioms Surebet.ExecutionStateMachine.lookupCmdId_cons_of_some
#print axioms Surebet.ExecutionStateMachine.applyCommand_replay_unchanged
#print axioms Surebet.ExecutionStateMachine.applyCommand_conflict_unchanged
#print axioms Surebet.ExecutionStateMachine.applyCommand_twice_idempotent
#print axioms Surebet.ExecutionStateMachine.applyCommand_replayN_idempotent
#print axioms Surebet.ExecutionStateMachine.recoverJournal_idempotent
#print axioms Surebet.ExecutionStateMachine.recoverJournal_n_idempotent
#print axioms Surebet.ExecutionStateMachine.recoverJournal_preserves_terminal
#print axioms Surebet.ExecutionStateMachine.recoverJournal_submitting_to_uncertain_no_double_place
#print axioms Surebet.ExecutionStateMachine.terminal_absorbing_under_any_ops
#print axioms Surebet.ExecutionStateMachine.crash_after_commit_recover_replay_no_double_place
#print axioms Surebet.ExecutionStateMachine.journal_ops_preserve_committed_lookup
#print axioms Surebet.ExecutionStateMachine.replay_prefix_of_committed_trace_noop
#print axioms Surebet.ExecutionStateMachine.replay_committed_cmds_noop
#print axioms Surebet.ExecutionStateMachine.journal_init_safetyInv
#print axioms Surebet.ExecutionStateMachine.recoverJournal_preserves_safetyInv
#print axioms Surebet.ExecutionStateMachine.applyJournalOp_preserves_safetyInv
#print axioms Surebet.ExecutionStateMachine.journal_ops_preserve_global_safety
#print axioms Surebet.ExecutionStateMachine.r21_count_monotone
#print axioms Surebet.ExecutionStateMachine.r21_day_trace_bounded
#print axioms Surebet.ExecutionStateMachine.r21_journal_uncertain_guard
