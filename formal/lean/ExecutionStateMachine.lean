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
        * `ALLOWED_TRANSITIONS` (35 directed edges)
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

/-- Exact `ALLOWED_TRANSITIONS` relation (all 35 directed edges in `journal.py`). -/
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
  | .leg1Rejected, .manualInterventionRequired => true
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

/-- The 35th edge quarantines legacy Leg 1 rejections with no bound evidence. -/
theorem state_machine_cardinality :
    allExecStates.length = 16 ∧
    (allExecStates.filter isTerminal).length = 4 ∧
    (allExecStates.filter isUncertain).length = 3 ∧
    (allExecStates.filter isSubmitting).length = 3 ∧
    totalAllowedEdges = 35 := by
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

/-! ## 8. R34b-R35 6-SK Capability Contract & SYNOTtip Leg-2-Only Invariant -/

/-- Exact 6 Slovak bookmakers covered by `LIVE_CAPABILITIES`
    (`surebet/execution/pilot_contracts.py:88-98`). -/
inductive SkBookmaker where
  | fortunaSK
  | nikeSK
  | tipos
  | tipsportSK
  | monacoBetSK
  | synottip
  deriving Repr, DecidableEq

/-- Exhaustive enumeration of all 6 SK bookmakers. -/
def allSkBookmakers : List SkBookmaker :=
  [ .fortunaSK, .nikeSK, .tipos, .tipsportSK, .monacoBetSK, .synottip ]

/-- Embedding of the 6 SK bookmakers into the R16 `Bookmaker` type. -/
def SkBookmaker.toBookmaker : SkBookmaker → Bookmaker
  | .fortunaSK => .fortunaSK
  | .nikeSK => .nikeSK
  | .tipos => .tipos
  | .tipsportSK => .tipsportSK
  | .monacoBetSK => .monacoBetSK
  | .synottip => .synottip

/-- Exact `max_leg_order_role` values in `LIVE_CAPABILITIES`. -/
inductive LegOrderRole where
  | either
  | leg2Only
  deriving Repr, DecidableEq

/-- Exact Lean mirror of `LiveCapability` (`pilot_contracts.py:79-85`). -/
structure SkLiveCapability where
  onlineCancelSupported : Bool
  cancelWindowSec : Option Nat
  cancelConditional : Bool
  liveAdapterUnlocked : Bool
  maxLegOrderRole : LegOrderRole
  deriving Repr, DecidableEq

/-- Exact `LIVE_CAPABILITIES` snapshot (`pilot_contracts.py:88-98`).
    Conditional books (`tipsportSK`, `monacoBetSK`) carry `cancelWindowSec = none`
    and `cancelConditional = true` (minimum window 30s in `STORNO_MATRIX`). -/
def skLiveCapability : SkBookmaker → SkLiveCapability
  | .fortunaSK =>
      { onlineCancelSupported := true
        cancelWindowSec := some 600
        cancelConditional := false
        liveAdapterUnlocked := true
        maxLegOrderRole := .either }
  | .nikeSK =>
      { onlineCancelSupported := true
        cancelWindowSec := some 300
        cancelConditional := false
        liveAdapterUnlocked := true
        maxLegOrderRole := .either }
  | .tipos =>
      { onlineCancelSupported := true
        cancelWindowSec := some 60
        cancelConditional := false
        liveAdapterUnlocked := true
        maxLegOrderRole := .either }
  | .tipsportSK =>
      { onlineCancelSupported := true
        cancelWindowSec := none
        cancelConditional := true
        liveAdapterUnlocked := true
        maxLegOrderRole := .either }
  | .monacoBetSK =>
      { onlineCancelSupported := true
        cancelWindowSec := none
        cancelConditional := true
        liveAdapterUnlocked := true
        maxLegOrderRole := .either }
  | .synottip =>
      { onlineCancelSupported := false
        cancelWindowSec := none
        cancelConditional := false
        liveAdapterUnlocked := true
        maxLegOrderRole := .leg2Only }

/-- R16 bookmaker rank on the 6 SK books (`storno.py:75-235`). -/
def skBookRank : SkBookmaker → Nat
  | .fortunaSK => 1
  | .nikeSK => 2
  | .tipos => 3
  | .monacoBetSK => 4
  | .tipsportSK => 4
  | .synottip => 5

/-- Alphabetical tie-break key matching `select_leg_order` (`storno.py:352`):
    `"FortunaSK" < "MonacoBetSK" < "NikeSK" < "Synottip" < "Tipos" < "TipsportSK"`. -/
def skBookLexKey : SkBookmaker → Nat
  | .fortunaSK => 0
  | .monacoBetSK => 1
  | .nikeSK => 2
  | .synottip => 3
  | .tipos => 4
  | .tipsportSK => 5

/-- Leg candidate input for `planLiveLegs` (`pilot_engine.py:1697-1715`). -/
structure SkLegCandidate where
  bookmaker : SkBookmaker
  isLive : Bool
  stornoVerified : Bool
  stornoActivated : Bool
  eventStartTs : Nat
  ticketDeadlineTs : Option Nat
  deriving Repr, DecidableEq

/-- Effective storno deadline computed by `plan_live_legs` + `evaluate_storno_window`
    (`storno.py:450-470`, `pilot_engine.py:1711-1712`). Uses `ticketDeadlineTs` if `some`,
    else `nowTs + windowSec` if `cancelWindowSec = some w`, else `nowTs + 30` for
    conditional books; capped at `eventStartTs`. -/
def effectiveCancelDeadline (c : SkLegCandidate) (nowTs : Nat) : Option Nat :=
  let cap := skLiveCapability c.bookmaker
  if !cap.onlineCancelSupported then
    none
  else
    let base? : Option Nat :=
      match c.ticketDeadlineTs with
      | some d => some d
      | none =>
          match cap.cancelWindowSec with
          | some w => some (nowTs + w)
          | none => if cap.cancelConditional then some (nowTs + 30) else none
    match base? with
    | none => none
    | some base => some (if c.eventStartTs < base then c.eventStartTs else base)

/-- Exact cancel-protection check mirroring `plan_live_legs` + `evaluate_storno_window`
    with strictly positive remaining seconds (`nowTs < effectiveDeadline`). -/
def legCancelProtectionValid (c : SkLegCandidate) (nowTs : Nat) : Bool :=
  let cap := skLiveCapability c.bookmaker
  if !cap.onlineCancelSupported || c.isLive || !c.stornoVerified || !c.stornoActivated then
    false
  else if !(nowTs < c.eventStartTs) then
    false
  else
    match effectiveCancelDeadline c nowTs with
    | none => false
    | some eff => decide (nowTs < eff)

/-- Resolve the Leg 1 storno deadline after acceptance, mirroring
    `_resolve_leg1_storno_deadline` (`pilot_engine.py:1727-1764`).
    Fixed-window books use the earlier of the ticket deadline and
    `acceptedAt + cancelWindowSec`; conditional books use their ticket
    deadline or an activated 30-second window. Event start caps the result. -/
def resolveLeg1StornoDeadline (c : SkLegCandidate) (acceptedAt : Nat)
    (stornoActivated : Option Bool) : Option Nat :=
  let cap := skLiveCapability c.bookmaker
  if !cap.onlineCancelSupported then
    none
  else
    let base? : Option Nat :=
      match cap.cancelWindowSec with
      | some w =>
          let fixed := acceptedAt + w
          some (match c.ticketDeadlineTs with
                | some ticket => min ticket fixed
                | none => fixed)
      | none =>
          match c.ticketDeadlineTs with
          | some ticket => some ticket
          | none =>
              if cap.cancelConditional && (stornoActivated == some true) &&
                  acceptedAt < c.eventStartTs then
                some (acceptedAt + 30)
              else
                none
    match base? with
    | none => none
    | some base => some (if c.eventStartTs < base then c.eventStartTs else base)

/-- Resolve ticket terms before applying a plan/preparation upper bound. -/
def resolveLeg1SubmitDeadline (c : SkLegCandidate) (acceptedAt : Nat)
    (submitDeadlineTs : Option Nat) (stornoActivated : Option Bool) : Option Nat :=
  let ticket := resolveLeg1StornoDeadline { c with ticketDeadlineTs := submitDeadlineTs } acceptedAt stornoActivated
  match c.ticketDeadlineTs with
  | some prior => ticket.map (min prior)
  | none => ticket

theorem conditional_no_ticket_limit (c : SkLegCandidate) (accepted d : Nat)
    (activation : Option Bool) (conditional : (skLiveCapability c.bookmaker).cancelWindowSec = none)
    (resolved : resolveLeg1SubmitDeadline c accepted none activation = some d) :
    activation = some true ∧ d ≤ accepted + 30 ∧ d ≤ c.eventStartTs ∧
      (∀ p, c.ticketDeadlineTs = some p → d ≤ p) := by
  cases hp : c.ticketDeadlineTs <;>
    simp [resolveLeg1SubmitDeadline, resolveLeg1StornoDeadline, conditional, hp] at resolved ⊢ <;>
    split at resolved <;> simp_all <;> split at resolved
  all_goals
    first
    | omega
    | have ⟨_, _, _⟩ := resolved
      omega

/-- Cancel protection at Leg 2 submission using the final acceptance timestamp
    and the deadline resolved from bookmaker acceptance. Only effective `some true`
    activation authorizes Leg 2; missing activation fails closed. -/
def legCancelProtectionValidResolved (c : SkLegCandidate) (finalAcceptedAt nowTs resolvedDeadline : Nat)
    (stornoActivated : Option Bool) : Bool :=
  let cap := skLiveCapability c.bookmaker
  if !cap.onlineCancelSupported || c.isLive || !c.stornoVerified || !c.stornoActivated ||
      !(stornoActivated == some true) then
    false
  else if nowTs < finalAcceptedAt then
    false
  else if !(nowTs < c.eventStartTs) then
    false
  else
    decide (nowTs < resolvedDeadline)

/-- Protected-first predicate for SK leg candidates. -/
def skLegVerifiedOnline (c : SkLegCandidate) : Bool :=
  (skLiveCapability c.bookmaker).onlineCancelSupported &&
    c.stornoVerified && c.stornoActivated && !c.isLive

/-- Effective rank for SK leg candidates (`storno.py:335-341`). -/
def skLegEffectiveRank (c : SkLegCandidate) : Nat :=
  if !c.stornoVerified || c.isLive then
    99
  else if (skLiveCapability c.bookmaker).onlineCancelSupported && !c.stornoActivated then
    50
  else
    skBookRank c.bookmaker

/-- Priority group (`0` for verified online-cancellable, `1` otherwise). -/
def skLegPriorityGroup (c : SkLegCandidate) : Nat :=
  if skLegVerifiedOnline c then 0 else 1

/-- Sort rank matching `storno.py:346`. -/
def skLegSortRank (c : SkLegCandidate) : Nat :=
  if skLegPriorityGroup c = 1 ∧ skLegEffectiveRank c = 50 then
    skBookRank c.bookmaker
  else
    skLegEffectiveRank c

/-- Total preorder matching R16 `select_leg_order` (`monacoBetSK` before `tipsportSK`). -/
def skLegLe (a b : SkLegCandidate) : Bool :=
  if skLegPriorityGroup a < skLegPriorityGroup b then true
  else if skLegPriorityGroup b < skLegPriorityGroup a then false
  else if skLegSortRank a < skLegSortRank b then true
  else if skLegSortRank b < skLegSortRank a then false
  else if skBookLexKey a.bookmaker < skBookLexKey b.bookmaker then true
  else if skBookLexKey b.bookmaker < skBookLexKey a.bookmaker then false
  else true

/-- Exact Lean mirror of `plan_live_legs` (`pilot_engine.py:1697-1715`). -/
def planLiveLegs (a b : SkLegCandidate) (nowTs : Nat) : Option (SkLegCandidate × SkLegCandidate) :=
  if a.bookmaker == b.bookmaker then none
  else if a.isLive || b.isLive then none
  else if !(nowTs < a.eventStartTs) || !(nowTs < b.eventStartTs) then none
  else
    let pair := if skLegLe a b then (a, b) else (b, a)
    let first := pair.1
    let second := pair.2
    if legCancelProtectionValid first nowTs then
      some (first, second)
    else if legCancelProtectionValid second nowTs then
      some (second, first)
    else
      none

/-- Phases of the reachable LIVE two-leg execution trace model. -/
inductive LiveTwoLegPhase where
  | idle
  | planned
  | prepared
  | leg1Submitting
  | leg1Confirmed
  | leg2Submitting
  | hedged
  | abortedOrHalted
  deriving Repr, DecidableEq

/-- State of the reachable LIVE two-leg execution trace model. -/
structure LiveTwoLegState where
  phase : LiveTwoLegPhase
  leg1 : Option SkLegCandidate
  leg2 : Option SkLegCandidate
  nowTs : Nat
  stornoAvailable : Bool
  leg1SubmitBook : Option SkBookmaker
  leg1ResolverAcceptedAtTs : Option Nat
  leg1SubmittedAtTs : Option Nat
  leg1StornoActivated : Option Bool
  leg1ResolvedDeadlineTs : Option Nat
  deriving Repr, DecidableEq

/-- Initial state before planning a LIVE two-leg pair. -/
def LiveTwoLegState.init (nowTs : Nat) : LiveTwoLegState :=
  { phase := .idle
    leg1 := none
    leg2 := none
    nowTs := nowTs
    stornoAvailable := false
    leg1SubmitBook := none
    leg1ResolverAcceptedAtTs := none
    leg1SubmittedAtTs := none
    leg1StornoActivated := none
    leg1ResolvedDeadlineTs := none }

/-- Operations in the reachable LIVE two-leg trace model. -/
inductive LiveTwoLegOp where
  | planPair (a b : SkLegCandidate)
  | prepareComplete (stornoAvailable : Bool) (ticketDeadlineTs : Option Nat)
  | advanceClock (newTs : Nat)
  | beginLiveLeg1
  | confirmLeg1 (acceptedAt : Nat) (submitDeadlineTs : Option Nat) (submitStornoActivated : Option Bool)
  | beginLiveLeg2
  | confirmLeg2
  | abortOrHalt
  deriving Repr, DecidableEq

/-- Final Leg 1 acceptance used by the final barrier: the later of bookmaker
    acceptance and local submit time (`pilot_engine.py:4532`). -/
def leg1FinalAcceptedAt (s : LiveTwoLegState) : Option Nat :=
  match s.leg1ResolverAcceptedAtTs, s.leg1SubmittedAtTs with
  | some acceptedAt, some submittedAt => some (max acceptedAt submittedAt)
  | _, _ => none

/-- Leg 1 protection for the Leg 2 barrier. Missing acceptance, submit time,
    resolved deadline, or effective activation is fail-closed. -/
def leg1ProtectedForLeg2 (s : LiveTwoLegState) : Bool :=
  match s.leg1, leg1FinalAcceptedAt s, s.leg1ResolvedDeadlineTs, s.leg1StornoActivated with
  | some l1, some finalAcceptedAt, some resolvedDeadline, activation =>
      s.stornoAvailable &&
        legCancelProtectionValidResolved l1 finalAcceptedAt s.nowTs resolvedDeadline activation
  | _, _, _, _ => false

/-- A preparation can be revoked, never restored by a fill. Conditional
    protection additionally needs an explicit positive receipt. -/
def fillActivation (leg : Option SkLegCandidate) (prepared reported : Option Bool) : Option Bool :=
  let conditional := leg.any (fun c => (skLiveCapability c.bookmaker).cancelConditional)
  some (prepared == some true &&
    (reported == some true || (reported == none && !conditional)))

theorem fill_activation_requires_evidence (c : SkLegCandidate) (prepared reported : Option Bool) :
    fillActivation (some c) prepared reported = some true ↔
      prepared = some true ∧ (reported = some true ∨
        (reported = none ∧ (skLiveCapability c.bookmaker).cancelConditional = false)) := by
  simp [fillActivation]

/-- Single-step transition mirroring `plan_live_legs` + `prepareComplete` +
    the Leg 1/Leg 2 pre-submit protection re-checks (`pilot_engine.py:3747, 5083`). -/
def liveTwoLegStep (s : LiveTwoLegState) (op : LiveTwoLegOp) : LiveTwoLegState :=
  match op with
  | .planPair a b =>
      match s.phase with
      | .idle =>
          match planLiveLegs a b s.nowTs with
          | some (l1, l2) =>
              { s with
                phase := .planned
                leg1 := some l1
                leg2 := some l2
                stornoAvailable := false
                leg1SubmitBook := none
                leg1ResolverAcceptedAtTs := none
                leg1SubmittedAtTs := none
                leg1StornoActivated := none
                leg1ResolvedDeadlineTs := none }
          | none => s
      | _ => s
  | .prepareComplete stornoAvail td =>
      match s.phase, s.leg1 with
      | .planned, some l1 =>
          let deadline :=
            match l1.ticketDeadlineTs, td with
            | some current, some updated => some (min current updated)
            | some current, none => some current
            | none, updated => updated
          { s with
            phase := .prepared
            leg1 := some { l1 with ticketDeadlineTs := deadline }
            stornoAvailable := stornoAvail
            leg1StornoActivated := some stornoAvail }
      | _, _ => s
  | .advanceClock newTs =>
      if s.nowTs ≤ newTs then { s with nowTs := newTs } else s
  | .beginLiveLeg1 =>
      match s.phase, s.leg1 with
      | .prepared, some l1 =>
          let cap := skLiveCapability l1.bookmaker
          if cap.onlineCancelSupported && cap.liveAdapterUnlocked &&
              s.stornoAvailable && legCancelProtectionValid l1 s.nowTs then
            { s with
              phase := .leg1Submitting
              leg1SubmitBook := some l1.bookmaker
              leg1SubmittedAtTs := some s.nowTs }
          else
            { s with phase := .abortedOrHalted }
      | _, _ => s
  | .confirmLeg1 acceptedAt submitDeadlineTs submitStornoActivated =>
      match s.phase, s.leg1SubmittedAtTs with
      | .leg1Submitting, some submittedAt =>
          let finalAcceptedAt := max acceptedAt submittedAt
          let effectiveActivation := fillActivation s.leg1 s.leg1StornoActivated submitStornoActivated
          { s with
            phase := .leg1Confirmed
            nowTs := max s.nowTs finalAcceptedAt
            leg1ResolverAcceptedAtTs := some acceptedAt
            leg1StornoActivated := effectiveActivation
            leg1ResolvedDeadlineTs :=
              s.leg1.bind (fun l1 =>
                resolveLeg1SubmitDeadline l1 acceptedAt submitDeadlineTs effectiveActivation) }
      | _, _ => s
  | .beginLiveLeg2 =>
      match s.phase, s.leg2 with
      | .leg1Confirmed, some l2 =>
          if (skLiveCapability l2.bookmaker).liveAdapterUnlocked && leg1ProtectedForLeg2 s then
            { s with phase := .leg2Submitting }
          else
            { s with phase := .abortedOrHalted }
      | _, _ => s
  | .confirmLeg2 =>
      match s.phase with
      | .leg2Submitting => { s with phase := .hedged }
      | _ => s
  | .abortOrHalt =>
      match s.phase with
      | .hedged => s
      | _ => { s with phase := .abortedOrHalted }

/-- Execute a list of LIVE two-leg trace operations. -/
def runLiveTwoLegOps (s : LiveTwoLegState) : List LiveTwoLegOp → LiveTwoLegState
  | [] => s
  | op :: rest => runLiveTwoLegOps (liveTwoLegStep s op) rest

/-- Exact 6-SK capability contract matching `LIVE_CAPABILITIES` and `STORNO_MATRIX`. -/
theorem skLiveCapability_contract_exact :
    allSkBookmakers.length = 6 ∧
    (∀ b : SkBookmaker, ListMem b allSkBookmakers) ∧
    skLiveCapability .fortunaSK = ⟨true, some 600, false, true, .either⟩ ∧
    skLiveCapability .nikeSK = ⟨true, some 300, false, true, .either⟩ ∧
    skLiveCapability .tipos = ⟨true, some 60, false, true, .either⟩ ∧
    skLiveCapability .tipsportSK = ⟨true, none, true, true, .either⟩ ∧
    skLiveCapability .monacoBetSK = ⟨true, none, true, true, .either⟩ ∧
    skLiveCapability .synottip = ⟨false, none, false, true, .leg2Only⟩ ∧
    (∀ b : SkBookmaker,
      let cap := skLiveCapability b
      let r := stornoRule b.toBookmaker
      cap.onlineCancelSupported = r.isVerifiedOnlineCancellable ∧
      cap.cancelWindowSec = (if r.isVerifiedOnlineCancellable then r.windowSeconds else none) ∧
      cap.cancelConditional = r.onlineConditional ∧
      cap.maxLegOrderRole = (if r.isVerifiedOnlineCancellable then .either else .leg2Only) ∧
      skBookRank b = r.rank) := by
  refine ⟨rfl, ?_, rfl, rfl, rfl, rfl, rfl, rfl, ?_⟩
  · intro b
    cases b
    · exact .head _
    · exact .tail _ (.head _)
    · exact .tail _ (.tail _ (.head _))
    · exact .tail _ (.tail _ (.tail _ (.head _)))
    · exact .tail _ (.tail _ (.tail _ (.tail _ (.head _))))
    · exact .tail _ (.tail _ (.tail _ (.tail _ (.tail _ (.head _)))))
  · intro b
    cases b <;> refine ⟨rfl, rfl, rfl, rfl, rfl⟩

/-- `SYNOTtip` is the ONLY non-cancellable and `leg2Only` bookmaker among the 6 SK books. -/
theorem skLiveCapability_synottip_only_non_cancellable (b : SkBookmaker) :
    ((skLiveCapability b).onlineCancelSupported = false ↔ b = .synottip) ∧
    ((skLiveCapability b).maxLegOrderRole = .leg2Only ↔ b = .synottip) := by
  cases b <;> decide

/-- Unlocking submit never grants a non-cancellable bookmaker the first leg. -/
theorem skLiveCapability_unlocked_subset_cancellable (b : SkBookmaker) :
    ((skLiveCapability b).onlineCancelSupported = true →
      (skLiveCapability b).maxLegOrderRole = .either) ∧
    (skLiveCapability b).liveAdapterUnlocked = true := by
  cases b <;> decide

/-- Helper: an expired ticket deadline (`d ≤ nowTs`) forces `legCancelProtectionValid = false`. -/
private theorem legCancelProtectionValid_false_of_expired_deadline
    (c : SkLegCandidate) (nowTs d : Nat)
    (htd : c.ticketDeadlineTs = some d) (hd : d ≤ nowTs) :
    legCancelProtectionValid c nowTs = false := by
  unfold legCancelProtectionValid effectiveCancelDeadline
  cases hc : (skLiveCapability c.bookmaker).onlineCancelSupported <;> simp [hc, htd]
  intro _ _ _ _
  split <;> omega

/-- Helper: extract ordering and protection witness from `planLiveLegs = some (l1, l2)`. -/
private theorem planLiveLegs_cases (a b l1 l2 : SkLegCandidate) (nowTs : Nat)
    (hplan : planLiveLegs a b nowTs = some (l1, l2)) :
    legCancelProtectionValid l1 nowTs = true ∧ ((l1 = a ∧ l2 = b) ∨ (l1 = b ∧ l2 = a)) := by
  unfold planLiveLegs at hplan
  dsimp only at hplan
  split at hplan
  · cases hplan
  · split at hplan
    · cases hplan
    · split at hplan
      · cases hplan
      · cases hle : skLegLe a b
        · simp only [hle, Bool.false_eq_true, ↓reduceIte] at hplan
          cases hp1 : legCancelProtectionValid b nowTs
          · simp only [hp1, Bool.false_eq_true, ↓reduceIte] at hplan
            cases hp2 : legCancelProtectionValid a nowTs
            · simp only [hp2, Bool.false_eq_true, ↓reduceIte] at hplan
              cases hplan
            · simp only [hp2, ↓reduceIte, Option.some.injEq, Prod.mk.injEq] at hplan
              exact ⟨hplan.1 ▸ hp2, Or.inl ⟨hplan.1.symm, hplan.2.symm⟩⟩
          · simp only [hp1, ↓reduceIte, Option.some.injEq, Prod.mk.injEq] at hplan
            exact ⟨hplan.1 ▸ hp1, Or.inr ⟨hplan.1.symm, hplan.2.symm⟩⟩
        · simp only [hle, ↓reduceIte] at hplan
          cases hp1 : legCancelProtectionValid a nowTs
          · simp only [hp1, Bool.false_eq_true, ↓reduceIte] at hplan
            cases hp2 : legCancelProtectionValid b nowTs
            · simp only [hp2, Bool.false_eq_true, ↓reduceIte] at hplan
              cases hplan
            · simp only [hp2, ↓reduceIte, Option.some.injEq, Prod.mk.injEq] at hplan
              exact ⟨hplan.1 ▸ hp2, Or.inr ⟨hplan.1.symm, hplan.2.symm⟩⟩
          · simp only [hp1, ↓reduceIte, Option.some.injEq, Prod.mk.injEq] at hplan
            exact ⟨hplan.1 ▸ hp1, Or.inl ⟨hplan.1.symm, hplan.2.symm⟩⟩

/-- `planLiveLegs` NEVER places `SYNOTtip` as Leg 1; Leg 1 is always online-cancellable
    and has valid cancel protection at `nowTs`. -/
theorem planLiveLegs_never_synottip_leg1 (a b l1 l2 : SkLegCandidate) (nowTs : Nat)
    (hplan : planLiveLegs a b nowTs = some (l1, l2)) :
    l1.bookmaker ≠ .synottip ∧
    (skLiveCapability l1.bookmaker).onlineCancelSupported = true ∧
    legCancelProtectionValid l1 nowTs = true := by
  have hprot := (planLiveLegs_cases a b l1 l2 nowTs hplan).1
  have hcap : (skLiveCapability l1.bookmaker).onlineCancelSupported = true := by
    unfold legCancelProtectionValid at hprot
    cases hc : (skLiveCapability l1.bookmaker).onlineCancelSupported with
    | false => simp [hc] at hprot
    | true => rfl
  have hne : l1.bookmaker ≠ .synottip := by
    intro heq
    rw [heq] at hcap
    cases hcap
  exact ⟨hne, hcap, hprot⟩

/-- Whenever `SYNOTtip` is one of the two legs in a successful `planLiveLegs` call,
    `SYNOTtip` is ALWAYS placed as Leg 2 and Leg 1 is never `SYNOTtip`. -/
theorem planLiveLegs_synottip_always_leg2 (a b l1 l2 : SkLegCandidate) (nowTs : Nat)
    (hplan : planLiveLegs a b nowTs = some (l1, l2))
    (hsyn : a.bookmaker = .synottip ∨ b.bookmaker = .synottip) :
    l2.bookmaker = .synottip ∧ l1.bookmaker ≠ .synottip := by
  have hne1 := (planLiveLegs_never_synottip_leg1 a b l1 l2 nowTs hplan).1
  have hswap := (planLiveLegs_cases a b l1 l2 nowTs hplan).2
  cases hswap with
  | inl hab =>
    cases hab with
    | intro h1 h2 =>
      subst h1; subst h2
      cases hsyn with
      | inl ha => exact absurd ha hne1
      | inr hb => exact ⟨hb, hne1⟩
  | inr hba =>
    cases hba with
    | intro h1 h2 =>
      subst h1; subst h2
      cases hsyn with
      | inl ha => exact ⟨ha, hne1⟩
      | inr hb => exact absurd hb hne1

/-- `planLiveLegs` rejects pairs with no protected leg, expired event start, expired
    ticket deadline, live legs, or duplicate bookmakers. -/
theorem planLiveLegs_rejects_unprotected_or_expired (a b : SkLegCandidate) (nowTs : Nat) :
    (legCancelProtectionValid a nowTs = false → legCancelProtectionValid b nowTs = false →
      planLiveLegs a b nowTs = none) ∧
    ((a.eventStartTs ≤ nowTs ∨ b.eventStartTs ≤ nowTs) →
      planLiveLegs a b nowTs = none) ∧
    ((∃ d1 d2, a.ticketDeadlineTs = some d1 ∧ d1 ≤ nowTs ∧
               b.ticketDeadlineTs = some d2 ∧ d2 ≤ nowTs) →
      planLiveLegs a b nowTs = none) ∧
    ((a.isLive = true ∨ b.isLive = true) →
      planLiveLegs a b nowTs = none) ∧
    (a.bookmaker = b.bookmaker →
      planLiveLegs a b nowTs = none) := by
  have hunprot : legCancelProtectionValid a nowTs = false →
      legCancelProtectionValid b nowTs = false →
      planLiveLegs a b nowTs = none := by
    intro ha hb
    unfold planLiveLegs
    dsimp only
    split
    · rfl
    · split
      · rfl
      · split
        · rfl
        · cases hle : skLegLe a b <;> simp [hle, ha, hb]
  refine ⟨hunprot, ?_, ?_, ?_, ?_⟩
  · intro hst
    unfold planLiveLegs
    dsimp only
    split
    · rfl
    · split
      · rfl
      · cases hst with
        | inl h1 =>
          have hn : ¬ (nowTs < a.eventStartTs) := by omega
          simp [hn]
        | inr h2 =>
          have hn : ¬ (nowTs < b.eventStartTs) := by omega
          simp [hn]
  · intro hexp
    cases hexp with
    | intro d1 hrest =>
      cases hrest with
      | intro d2 h =>
        have ⟨ha_td, hd1, hb_td, hd2⟩ := h
        exact hunprot
          (legCancelProtectionValid_false_of_expired_deadline a nowTs d1 ha_td hd1)
          (legCancelProtectionValid_false_of_expired_deadline b nowTs d2 hb_td hd2)
  · intro hlive
    unfold planLiveLegs
    dsimp only
    split
    · rfl
    · cases hlive with
      | inl h1 => simp [h1]
      | inr h2 => simp [h2]
  · intro heq
    simp [planLiveLegs, heq]

/-- Positive witness: `FortunaSK` + `NikeSK` with valid prematch storno protection
    reaches `.hedged` with `leg1SubmitBook = some .fortunaSK`, and `monacoBetSK` precedes
    `tipsportSK` on the R16 rank-4 tie-break. -/
theorem liveTwoLeg_reachable_witness_hedged :
    let fLeg : SkLegCandidate := ⟨.fortunaSK, false, true, true, 2000, none⟩
    let nLeg : SkLegCandidate := ⟨.nikeSK, false, true, true, 2000, none⟩
    let mLeg : SkLegCandidate := ⟨.monacoBetSK, false, true, true, 2000, none⟩
    let tLeg : SkLegCandidate := ⟨.tipsportSK, false, true, true, 2000, none⟩
    let sFinal := runLiveTwoLegOps (LiveTwoLegState.init 1000)
      [ .planPair nLeg fLeg,
        .prepareComplete true (some 1600),
        .advanceClock 1010,
        .beginLiveLeg1,
        .confirmLeg1 1010 none none,
        .beginLiveLeg2,
        .confirmLeg2 ]
    sFinal.phase = .hedged ∧
    sFinal.leg1SubmitBook = some .fortunaSK ∧
    (planLiveLegs tLeg mLeg 1000).map (fun p => p.1.bookmaker) = some .monacoBetSK := by
  decide

/-- Reachability invariant for `LiveTwoLegState`. -/
private def liveTwoLegInv (s : LiveTwoLegState) : Prop :=
  (∀ l1, s.leg1 = some l1 →
    l1.bookmaker ≠ .synottip ∧
    (skLiveCapability l1.bookmaker).onlineCancelSupported = true) ∧
  (∀ b, s.leg1SubmitBook = some b →
    b ≠ .synottip ∧
    (skLiveCapability b).onlineCancelSupported = true ∧
    (skLiveCapability b).liveAdapterUnlocked = true ∧
    (skLiveCapability b).maxLegOrderRole = .either)

private theorem liveTwoLegStep_preserves_inv (s : LiveTwoLegState) (op : LiveTwoLegOp)
    (hinv : liveTwoLegInv s) :
    liveTwoLegInv (liveTwoLegStep s op) := by
  cases op with
  | planPair a b =>
    simp only [liveTwoLegStep]
    cases hs : s.phase with
    | idle =>
      cases hp : planLiveLegs a b s.nowTs with
      | none => exact hinv
      | some pair =>
        cases pair with
        | mk l1 l2 =>
          have ⟨hne, hcap, _⟩ := planLiveLegs_never_synottip_leg1 a b l1 l2 s.nowTs hp
          refine ⟨?_, ?_⟩
          · intro l h; simp only [Option.some.injEq] at h; subst h; exact ⟨hne, hcap⟩
          · intro _ h; cases h
    | planned | prepared | leg1Submitting | leg1Confirmed | leg2Submitting | hedged | abortedOrHalted =>
      exact hinv
  | prepareComplete sa td =>
    simp only [liveTwoLegStep]
    cases hs : s.phase <;> cases hl : s.leg1
    all_goals first
      | exact hinv
      | (rename_i l1
         have ⟨hne, hcap⟩ := hinv.1 l1 hl
         refine ⟨?_, hinv.2⟩
         intro l h; simp only [Option.some.injEq] at h; subst h; exact ⟨hne, hcap⟩)
  | advanceClock newTs =>
    simp only [liveTwoLegStep]
    split
    · exact hinv
    · exact hinv
  | beginLiveLeg1 =>
    simp only [liveTwoLegStep]
    cases hs : s.phase <;> cases hl : s.leg1
    all_goals first
      | exact hinv
      | (rename_i l1
         dsimp only
         split
         · rename_i hcond
           simp only [Bool.and_eq_true] at hcond
           have hcap : (skLiveCapability l1.bookmaker).onlineCancelSupported = true := hcond.1.1.1
           have hunl : (skLiveCapability l1.bookmaker).liveAdapterUnlocked = true := hcond.1.1.2
           have hrole : (skLiveCapability l1.bookmaker).maxLegOrderRole = .either :=
             (skLiveCapability_unlocked_subset_cancellable l1.bookmaker).1 hcap
           have hne : l1.bookmaker ≠ .synottip := by
             intro heq; rw [heq] at hcap; cases hcap
           refine ⟨?_, ?_⟩
           · intro l h; simp only [Option.some.injEq] at h; subst h; exact ⟨hne, hcap⟩
           · intro b hb; simp only [Option.some.injEq] at hb; subst hb
             exact ⟨hne, hcap, hunl, hrole⟩
         · exact ⟨(fun l h => hinv.1 l (by rw [hl]; exact h)), hinv.2⟩)
  | confirmLeg1 acceptedAt submitDeadlineTs submitStornoActivated =>
    simp only [liveTwoLegStep]
    cases s.phase <;> cases s.leg1SubmittedAtTs <;> exact hinv
  | beginLiveLeg2 =>
    simp only [liveTwoLegStep]
    cases s.phase <;> cases s.leg2
    all_goals first
      | exact hinv
      | (dsimp only; split <;> exact hinv)
  | confirmLeg2 =>
    simp only [liveTwoLegStep]
    cases s.phase <;> exact hinv
  | abortOrHalt =>
    simp only [liveTwoLegStep]
    cases s.phase <;> exact hinv

/-- Along ANY reachable LIVE two-leg trace starting from `LiveTwoLegState.init now0`,
    neither the planned Leg 1 nor any submitted Leg 1 is ever `SYNOTtip` or non-cancellable;
    every submitted Leg 1 is online-cancellable, unlocked, and `either`-role. -/
theorem liveTwoLeg_trace_never_non_cancellable_leg1 (now0 : Nat) (ops : List LiveTwoLegOp) :
    let sf := runLiveTwoLegOps (LiveTwoLegState.init now0) ops
    (∀ l1, sf.leg1 = some l1 →
      l1.bookmaker ≠ .synottip ∧
      (skLiveCapability l1.bookmaker).onlineCancelSupported = true) ∧
    (∀ b, sf.leg1SubmitBook = some b →
      b ≠ .synottip ∧
      (skLiveCapability b).onlineCancelSupported = true ∧
      (skLiveCapability b).liveAdapterUnlocked = true ∧
      (skLiveCapability b).maxLegOrderRole = .either) := by
  suffices ∀ s, liveTwoLegInv s → liveTwoLegInv (runLiveTwoLegOps s ops) from
    this (LiveTwoLegState.init now0) ⟨(by intro _ h; cases h), (by intro _ h; cases h)⟩
  induction ops with
  | nil => intro s hs; exact hs
  | cons op rest ih =>
    intro s hs
    exact ih (liveTwoLegStep s op) (liveTwoLegStep_preserves_inv s op hs)

/-- If Leg 1 storno protection is unavailable or expired (ticket deadline or event start
    reached at monotonic `newTs`), advancing the clock and running `beginLiveLeg1`
    blocks submission and transitions to `.abortedOrHalted`. -/
theorem liveTwoLeg_expired_protection_blocks_submit (s : LiveTwoLegState)
    (l1 : SkLegCandidate) (newTs : Nat)
    (hph : s.phase = .prepared)
    (hl1 : s.leg1 = some l1)
    (hsub0 : s.leg1SubmitBook = none)
    (hmono : s.nowTs ≤ newTs)
    (hbad : s.stornoAvailable = false ∨
            (∃ d, l1.ticketDeadlineTs = some d ∧ d ≤ newTs) ∨
            l1.eventStartTs ≤ newTs) :
    let sAfter := runLiveTwoLegOps s [.advanceClock newTs, .beginLiveLeg1]
    sAfter.phase = .abortedOrHalted ∧ sAfter.leg1SubmitBook = none := by
  dsimp only [runLiveTwoLegOps, liveTwoLegStep]
  simp only [hmono, ↓reduceIte, hph, hl1]
  have hcond_false :
      ((skLiveCapability l1.bookmaker).onlineCancelSupported &&
        (skLiveCapability l1.bookmaker).liveAdapterUnlocked &&
        s.stornoAvailable &&
        legCancelProtectionValid l1 newTs) = false := by
    cases hbad with
    | inl hsa => simp [hsa]
    | inr hrest =>
      cases hrest with
      | inl htd =>
        cases htd with
        | intro d hd =>
          have hprot := legCancelProtectionValid_false_of_expired_deadline l1 newTs d hd.1 hd.2
          simp [hprot]
      | inr hst =>
        have hprot : legCancelProtectionValid l1 newTs = false := by
          unfold legCancelProtectionValid
          have hn : ¬ (newTs < l1.eventStartTs) := by omega
          simp [hn]
        simp [hprot]
  simp only [hcond_false, Bool.false_eq_true, ↓reduceIte]
  exact ⟨trivial, hsub0⟩

/-! ## 9. Strict LIVE Isolation from `allow_unverified_pilot` -/

/-- Operating mode of the pilot engine. -/
inductive PilotOpMode where
  | off
  | dryRun
  | live
  | halted
  deriving Repr, DecidableEq

/-- Identity verification verdicts entering `PilotGate.evaluate`
    (`pilot_engine.py:187-192, 1349-1370, 1525-1538`). -/
inductive IdentityVerdict where
  | verified
  | unverified
  | diagnostic
  | provisional
  | conflict
  | mismatch
  | expired
  deriving Repr, DecidableEq

/-- Hard identity blocks — never overridable in any mode. -/
def IdentityVerdict.isHardBlock : IdentityVerdict → Bool
  | .conflict => true
  | .mismatch => true
  | .expired => true
  | _ => false

/-- Settlement verification verdicts entering `PilotGate.evaluate`
    (`pilot_engine.py:1460-1476, 1560-1568`). -/
inductive SettlementVerdict where
  | verified
  | unverified
  | incompatible
  deriving Repr, DecidableEq

/-- Effective `dry_run` flag passed to `PilotGate.evaluate`
    (`pilot_engine.py:2705`: `is_dry_run and not master_env_live_allowed`). -/
def effectiveGateDryRun (mode : PilotOpMode) (phaseBLiveEnv : Bool) : Bool :=
  (mode == .dryRun) && !phaseBLiveEnv

/-- True when either identity or settlement is not verified. -/
def isUnverifiedAttempt (idv : IdentityVerdict) (setv : SettlementVerdict) : Bool :=
  (idv != .verified) || (setv != .verified)

/-- Exact Lean model of the identity/settlement/mode portion of `PilotGate.evaluate`
    (`pilot_engine.py:1249-1252, 1349-1568, 2695-2707`). -/
def pilotGateAccepts
    (mode : PilotOpMode) (phaseBLiveEnv allowUnverifiedPilot dryAllMatched : Bool)
    (idv : IdentityVerdict) (setv : SettlementVerdict) (otherGuardsOk : Bool) : Bool :=
  let effDry := effectiveGateDryRun mode phaseBLiveEnv
  if !otherGuardsOk then false
  else if mode == .off || mode == .halted then false
  else if dryAllMatched && !effDry then false
  else if idv.isHardBlock then false
  else
    let idOk :=
      match idv with
      | .verified => true
      | .unverified | .diagnostic | .provisional =>
          effDry && (allowUnverifiedPilot || dryAllMatched)
      | .conflict | .mismatch | .expired => false
    let setOk :=
      match setv with
      | .verified => true
      | .unverified => effDry && (allowUnverifiedPilot || dryAllMatched)
      | .incompatible => effDry && dryAllMatched
    idOk && setOk

/-- Exact Lean model of `_policy_blocks` at the synchronized pre-submit barrier
    (`pilot_engine.py:3631-3653`). -/
def policyBarrierBlocks
    (mode : PilotOpMode) (phaseBLiveEnv allowUnverifiedPilot dryAllMatched : Bool)
    (usedUnverifiedOverride : Bool) : Bool :=
  let effDry := effectiveGateDryRun mode phaseBLiveEnv
  if mode == .off || mode == .halted then true
  else if !effDry && usedUnverifiedOverride then true
  else if usedUnverifiedOverride && !allowUnverifiedPilot && !(effDry && dryAllMatched) then true
  else false

/-- State for the reachable LIVE-isolation trace model. -/
structure PilotIsolationState where
  mode : PilotOpMode
  phaseBLiveEnv : Bool
  allowUnverifiedPilot : Bool
  dryAllMatched : Bool
  gatePassed : Bool
  gateUsedUnverified : Bool
  liveAcceptedUnverified : Bool
  submittedUnverifiedInLive : Bool
  submittedVerifiedInLive : Bool
  deriving Repr, DecidableEq

/-- Initial state before any attempt. -/
def PilotIsolationState.init (mode : PilotOpMode) (phaseBLiveEnv : Bool) : PilotIsolationState :=
  { mode := mode
    phaseBLiveEnv := phaseBLiveEnv
    allowUnverifiedPilot := false
    dryAllMatched := false
    gatePassed := false
    gateUsedUnverified := false
    liveAcceptedUnverified := false
    submittedUnverifiedInLive := false
    submittedVerifiedInLive := false }

/-- Operations in the reachable LIVE-isolation trace model.
    Notably, `setMode` and `setPhaseBLiveEnv` deliberately leave pending `gatePassed`
    and `gateUsedUnverified` intact to prove `policyBarrierBlocks` independently blocks
    stale DRY-RUN approvals from crossing into LIVE. -/
inductive PilotIsolationOp where
  | toggleAllowUnverified (v : Bool)
  | setDryAllMatched (v : Bool)
  | setMode (m : PilotOpMode)
  | setPhaseBLiveEnv (v : Bool)
  | attemptOpportunity (idv : IdentityVerdict) (setv : SettlementVerdict) (otherGuardsOk : Bool)
  | passBarrierAndSubmit
  deriving Repr, DecidableEq

/-- Single-step transition of the LIVE-isolation trace model. -/
def pilotIsolationStep (s : PilotIsolationState) (op : PilotIsolationOp) : PilotIsolationState :=
  match op with
  | .toggleAllowUnverified v =>
      { s with allowUnverifiedPilot := v }
  | .setDryAllMatched v =>
      { s with dryAllMatched := v }
  | .setMode m =>
      { s with mode := m }
  | .setPhaseBLiveEnv v =>
      { s with phaseBLiveEnv := v }
  | .attemptOpportunity idv setv otherGuardsOk =>
      if pilotGateAccepts s.mode s.phaseBLiveEnv s.allowUnverifiedPilot s.dryAllMatched
          idv setv otherGuardsOk then
        let unv := isUnverifiedAttempt idv setv
        let isLiveEff := !effectiveGateDryRun s.mode s.phaseBLiveEnv
        { s with
          gatePassed := true
          gateUsedUnverified := unv
          liveAcceptedUnverified := s.liveAcceptedUnverified || (isLiveEff && unv) }
      else
        { s with gatePassed := false, gateUsedUnverified := false }
  | .passBarrierAndSubmit =>
      if s.gatePassed &&
          !policyBarrierBlocks s.mode s.phaseBLiveEnv s.allowUnverifiedPilot
            s.dryAllMatched s.gateUsedUnverified then
        let isLiveEff := !effectiveGateDryRun s.mode s.phaseBLiveEnv
        if isLiveEff && s.gateUsedUnverified then
          { s with submittedUnverifiedInLive := true, gatePassed := false }
        else if isLiveEff && !s.gateUsedUnverified then
          { s with submittedVerifiedInLive := true, gatePassed := false }
        else
          { s with gatePassed := false }
      else
        { s with gatePassed := false }

/-- Execute a list of LIVE-isolation trace operations. -/
def runPilotIsolationOps (s : PilotIsolationState) : List PilotIsolationOp → PilotIsolationState
  | [] => s
  | op :: rest => runPilotIsolationOps (pilotIsolationStep s op) rest

/-- Positive DRY-RUN witness: with `phaseBLiveEnv = false` and `allowUnverifiedPilot = true`,
    diagnostic/unverified opportunities pass both `pilotGateAccepts` and `policyBarrierBlocks`. -/
theorem dryRun_unverified_override_witness :
    pilotGateAccepts .dryRun false true false .diagnostic .unverified true = true ∧
    pilotGateAccepts .dryRun false true false .unverified .unverified true = true ∧
    policyBarrierBlocks .dryRun false true false true = false := by
  decide

/-- Positive LIVE witness: a verified opportunity passes both gate and barrier and reaches
    `submittedVerifiedInLive = true` with `submittedUnverifiedInLive = false`. -/
theorem live_verified_opportunity_witness :
    pilotGateAccepts .live true true false .verified .verified true = true ∧
    pilotGateAccepts .live false false false .verified .verified true = true ∧
    policyBarrierBlocks .live true false false false = false ∧
    let sf := runPilotIsolationOps (PilotIsolationState.init .live true)
      [ .attemptOpportunity .verified .verified true, .passBarrierAndSubmit ]
    sf.submittedVerifiedInLive = true ∧ sf.submittedUnverifiedInLive = false := by
  decide

/-- In `mode = .live`, ANY non-verified identity verdict is rejected regardless of
    `phaseBLiveEnv`, `allowUnverifiedPilot`, `dryAllMatched`, settlement, or other guards. -/
theorem live_mode_rejects_unverified_identity
    (phaseBLiveEnv allowUnverifiedPilot dryAllMatched otherGuardsOk : Bool)
    (idv : IdentityVerdict) (setv : SettlementVerdict)
    (hunv : idv ≠ .verified) :
    pilotGateAccepts .live phaseBLiveEnv allowUnverifiedPilot dryAllMatched
      idv setv otherGuardsOk = false := by
  cases phaseBLiveEnv <;> cases allowUnverifiedPilot <;> cases dryAllMatched <;>
    cases otherGuardsOk <;> cases idv <;> cases setv <;>
    first | exact absurd rfl hunv | rfl

/-- In `mode = .live`, ANY non-verified settlement verdict is rejected regardless of
    `phaseBLiveEnv`, `allowUnverifiedPilot`, `dryAllMatched`, identity, or other guards. -/
theorem live_mode_rejects_unverified_settlement
    (phaseBLiveEnv allowUnverifiedPilot dryAllMatched otherGuardsOk : Bool)
    (idv : IdentityVerdict) (setv : SettlementVerdict)
    (hunv : setv ≠ .verified) :
    pilotGateAccepts .live phaseBLiveEnv allowUnverifiedPilot dryAllMatched
      idv setv otherGuardsOk = false := by
  cases phaseBLiveEnv <;> cases allowUnverifiedPilot <;> cases dryAllMatched <;>
    cases otherGuardsOk <;> cases idv <;> cases setv <;>
    first | exact absurd rfl hunv | rfl

/-- When `phaseBLiveEnv = true`, ANY non-verified identity or settlement is rejected
    in EVERY mode (`off`, `dryRun`, `live`, `halted`). -/
theorem phaseB_live_env_rejects_unverified_any_mode
    (mode : PilotOpMode) (allowUnverifiedPilot dryAllMatched otherGuardsOk : Bool)
    (idv : IdentityVerdict) (setv : SettlementVerdict)
    (hunv : idv ≠ .verified ∨ setv ≠ .verified) :
    pilotGateAccepts mode true allowUnverifiedPilot dryAllMatched
      idv setv otherGuardsOk = false := by
  cases mode <;> cases allowUnverifiedPilot <;> cases dryAllMatched <;>
    cases otherGuardsOk <;> cases idv <;> cases setv <;>
    first
      | rfl
      | (cases hunv with | inl h => exact absurd rfl h | inr h => exact absurd rfl h)

/-- Whenever `mode = .live` or `phaseBLiveEnv = true`, `pilotGateAccepts` is completely
    independent of `allowUnverifiedPilot`. -/
theorem live_or_env_independent_of_allowUnverifiedPilot
    (mode : PilotOpMode) (phaseBLiveEnv a1 a2 dryAllMatched otherGuardsOk : Bool)
    (idv : IdentityVerdict) (setv : SettlementVerdict)
    (hlive : mode = .live ∨ phaseBLiveEnv = true) :
    pilotGateAccepts mode phaseBLiveEnv a1 dryAllMatched idv setv otherGuardsOk =
    pilotGateAccepts mode phaseBLiveEnv a2 dryAllMatched idv setv otherGuardsOk := by
  cases hlive with
  | inl hm =>
    subst hm
    unfold pilotGateAccepts effectiveGateDryRun
    cases phaseBLiveEnv <;> cases dryAllMatched <;> cases otherGuardsOk <;>
      cases idv <;> cases setv <;> rfl
  | inr he =>
    subst he
    unfold pilotGateAccepts effectiveGateDryRun
    cases mode <;> cases dryAllMatched <;> cases otherGuardsOk <;>
      cases idv <;> cases setv <;> rfl

/-- Hard identity blocks (`conflict`, `mismatch`, `expired`) are rejected in ALL modes
    regardless of `phaseBLiveEnv`, `allowUnverifiedPilot`, or `dryAllMatched`. -/
theorem hard_identity_conflict_rejected_all_modes
    (mode : PilotOpMode) (phaseBLiveEnv allowUnverifiedPilot dryAllMatched otherGuardsOk : Bool)
    (idv : IdentityVerdict) (setv : SettlementVerdict)
    (hhard : idv = .conflict ∨ idv = .mismatch ∨ idv = .expired) :
    pilotGateAccepts mode phaseBLiveEnv allowUnverifiedPilot dryAllMatched
      idv setv otherGuardsOk = false := by
  cases mode <;> cases phaseBLiveEnv <;> cases allowUnverifiedPilot <;>
    cases dryAllMatched <;> cases otherGuardsOk <;> cases setv <;>
    cases hhard with
    | inl h => subst h; rfl
    | inr hrest => cases hrest with | inl h => subst h; rfl | inr h => subst h; rfl

private theorem pilotIsolationStep_preserves_inv (s : PilotIsolationState) (op : PilotIsolationOp)
    (hacc : s.liveAcceptedUnverified = false)
    (hsub : s.submittedUnverifiedInLive = false) :
    (pilotIsolationStep s op).liveAcceptedUnverified = false ∧
    (pilotIsolationStep s op).submittedUnverifiedInLive = false := by
  cases op with
  | toggleAllowUnverified _ => exact ⟨hacc, hsub⟩
  | setDryAllMatched _ => exact ⟨hacc, hsub⟩
  | setMode _ => exact ⟨hacc, hsub⟩
  | setPhaseBLiveEnv _ => exact ⟨hacc, hsub⟩
  | attemptOpportunity idv setv ok =>
    simp only [pilotIsolationStep]
    split
    · rename_i hgate
      have hno : (!effectiveGateDryRun s.mode s.phaseBLiveEnv &&
          isUnverifiedAttempt idv setv) = false := by
        cases hmode : s.mode <;> cases henv : s.phaseBLiveEnv <;>
          cases idv <;> cases setv <;>
          simp [pilotGateAccepts, effectiveGateDryRun, isUnverifiedAttempt,
            IdentityVerdict.isHardBlock, hmode, henv] at hgate ⊢
      simp [hacc, hsub, hno]
    · exact ⟨hacc, hsub⟩
  | passBarrierAndSubmit =>
    simp only [pilotIsolationStep]
    split
    · rename_i hpass
      simp only [Bool.and_eq_true, Bool.not_eq_true'] at hpass
      have hbar := hpass.2
      have hno : (!effectiveGateDryRun s.mode s.phaseBLiveEnv && s.gateUsedUnverified) = false := by
        cases hmode : s.mode <;> cases henv : s.phaseBLiveEnv <;>
          cases hallow : s.allowUnverifiedPilot <;> cases hd : s.dryAllMatched <;>
          cases hunv : s.gateUsedUnverified <;>
          simp [policyBarrierBlocks, effectiveGateDryRun, hmode, henv, hallow, hd, hunv] at hbar ⊢
      split
      · rename_i hbad
        simp [hno] at hbad
      · split <;> exact ⟨hacc, hsub⟩
    · exact ⟨hacc, hsub⟩

/-- Along ANY trace of mode switches, `phaseBLiveEnv` flips, `allowUnverifiedPilot`
    toggles, opportunity attempts, and barrier checks (even without clearing stale
    `gatePassed`), an unverified opportunity is NEVER accepted or submitted in LIVE. -/
theorem live_isolation_trace_never_accepts_unverified
    (mode0 : PilotOpMode) (env0 : Bool) (ops : List PilotIsolationOp) :
    let sf := runPilotIsolationOps (PilotIsolationState.init mode0 env0) ops
    sf.liveAcceptedUnverified = false ∧ sf.submittedUnverifiedInLive = false := by
  suffices ∀ s, s.liveAcceptedUnverified = false → s.submittedUnverifiedInLive = false →
      (runPilotIsolationOps s ops).liveAcceptedUnverified = false ∧
      (runPilotIsolationOps s ops).submittedUnverifiedInLive = false from
    this (PilotIsolationState.init mode0 env0) rfl rfl
  induction ops with
  | nil => intro s h1 h2; exact ⟨h1, h2⟩
  | cons op rest ih =>
    intro s h1 h2
    have hstep := pilotIsolationStep_preserves_inv s op h1 h2
    exact ih (pilotIsolationStep s op) hstep.1 hstep.2

/-! ## 10. Ownership-Verified Betslip Clearing (P1-5 Safety) -/

/-- Mode under which betslip clearing runs (`clear_prepared_leg` vs `clear_owned_leg`). -/
inductive BetslipClearMode where
  | dryRun
  | live
  deriving Repr, DecidableEq

/-- Ownership tag for each leg currently present on a browser betslip. -/
inductive SlipLegOwner where
  | owned (key : Nat)
  | foreign (key : Nat)
  | ambiguous
  deriving Repr, DecidableEq

/-- True iff a slip leg is foreign or ambiguous (must never be removed). -/
def isForeignOrAmbiguous : SlipLegOwner → Bool
  | .foreign _ => true
  | .ambiguous => true
  | .owned _ => false

/-- Ownership proof supplied to `clearBetslipStep` (`adapters/base.py:4904-4929`).
    `preparedLeg` is the current attempt's identity proof. `durableDryMark` models
    `_LegMark` left by an earlier DRY-RUN attempt (`phaseb-exec-broker:3160-3169,
    3679-3688`) and is strictly forbidden in `live` mode. -/
inductive ClearProof where
  | noProof
  | preparedLeg (key : Nat) (labelsOk : Bool) (identityValid : Bool) (statusSafe : Bool)
  | durableDryMark (key : Nat) (labelsOk : Bool) (fromOtherAttempt : Bool)
  deriving Repr, DecidableEq

/-- Slot lifecycle (`active` vs retired/quarantined via `retire_slot`). -/
inductive SlotLifecycle where
  | active
  | retiredQuarantined
  deriving Repr, DecidableEq

/-- Model of one managed browser betslip slot (`phaseb-exec-broker:2269-2299`). -/
structure BetslipSlot where
  lifecycle : SlotLifecycle
  legs : List SlipLegOwner
  betslipClean : Bool
  sessionHealthy : Bool
  cdpAlive : Bool
  safeRemoveControl : Bool
  deriving Repr, DecidableEq

/-- Proof-authorization check mirroring `clear_prepared_leg` and `clear_owned_leg`
    (`adapters/base.py:4904-4968`). `preparedLeg` proves the current attempt's identity;
    `durableDryMark` is accepted ONLY in `dryRun` for a different attempt's durable mark. -/
def proofAuthorizesKey (mode : BetslipClearMode) (proof : ClearProof) (k : Nat) : Bool :=
  match proof with
  | .noProof => false
  | .preparedLeg pk labelsOk identityValid statusSafe =>
      decide (pk = k) && labelsOk && identityValid && statusSafe
  | .durableDryMark pk labelsOk fromOtherAttempt =>
      (mode == .dryRun) && decide (pk = k) && labelsOk && fromOtherAttempt

/-- Exact single-step ownership-verified betslip clear (`adapters/base.py:4939-4972`,
    `phaseb-exec-broker:2269-2299`). -/
def clearBetslipStep (mode : BetslipClearMode) (slot : BetslipSlot) (proof : ClearProof) :
    BetslipSlot × Bool :=
  if slot.lifecycle == .retiredQuarantined || !slot.cdpAlive then
    (slot, false)
  else
    match slot.legs with
    | [] => ({ slot with betslipClean := true }, true)
    | [.owned k] =>
        if slot.sessionHealthy && slot.safeRemoveControl && proofAuthorizesKey mode proof k then
          ({ slot with legs := [], betslipClean := true }, true)
        else
          ({ slot with lifecycle := .retiredQuarantined, betslipClean := false }, false)
    | _ =>
        ({ slot with lifecycle := .retiredQuarantined, betslipClean := false }, false)

/-- Trace operations over a managed browser betslip slot. -/
inductive ClearTraceOp where
  | prepareOwned (key : Nat)
  | injectForeign (key : Nat)
  | injectForeignBesideOwned (ownedKey foreignKey : Nat)
  | injectAmbiguous
  | runClear (mode : BetslipClearMode) (proof : ClearProof)
  | finishAttemptClear (mode : BetslipClearMode) (proof : ClearProof)
  | cdpDrop
  deriving Repr, DecidableEq

/-- Single-step transition for the betslip clear trace model. -/
def applyClearTraceOp (slot : BetslipSlot) (op : ClearTraceOp) : BetslipSlot :=
  match op with
  | .prepareOwned k =>
      if slot.lifecycle == .active && slot.cdpAlive then
        { slot with legs := slot.legs ++ [.owned k], betslipClean := false }
      else
        slot
  | .injectForeign k =>
      { slot with legs := slot.legs ++ [.foreign k], betslipClean := false }
  | .injectForeignBesideOwned ok fk =>
      { slot with legs := slot.legs ++ [.owned ok, .foreign fk], betslipClean := false }
  | .injectAmbiguous =>
      { slot with legs := slot.legs ++ [.ambiguous], betslipClean := false }
  | .runClear mode proof =>
      (clearBetslipStep mode slot proof).1
  | .finishAttemptClear mode proof =>
      let r := clearBetslipStep mode slot proof
      if r.2 then r.1
      else if slot.lifecycle == .active && slot.cdpAlive then
        { r.1 with lifecycle := .retiredQuarantined, betslipClean := false }
      else
        r.1
  | .cdpDrop =>
      { slot with cdpAlive := false, betslipClean := false }

/-- Execute a sequence of betslip clear trace operations. -/
def runClearTrace (slot : BetslipSlot) : List ClearTraceOp → BetslipSlot
  | [] => slot
  | op :: rest => runClearTrace (applyClearTraceOp slot op) rest

private theorem listMem_append_left {α : Type} {x : α} {xs ys : List α}
    (h : ListMem x xs) : ListMem x (xs ++ ys) := by
  induction h with
  | head rest => exact .head (rest ++ ys)
  | tail y _ ih => exact .tail y ih

private theorem clearBetslipStep_preserves_non_owned
    (mode : BetslipClearMode) (slot : BetslipSlot) (proof : ClearProof)
    (x : SlipLegOwner) (hno : isForeignOrAmbiguous x = true)
    (hmem : ListMem x slot.legs) :
    (clearBetslipStep mode slot proof).2 = false ∧
    (clearBetslipStep mode slot proof).1.legs = slot.legs ∧
    ListMem x (clearBetslipStep mode slot proof).1.legs := by
  unfold clearBetslipStep
  split
  · exact ⟨rfl, rfl, hmem⟩
  · cases hl : slot.legs with
    | nil =>
      rw [hl] at hmem
      cases hmem
    | cons y rest =>
      cases y with
      | owned k =>
        cases rest with
        | nil =>
          rw [hl] at hmem
          cases hmem with
          | head _ => cases hno
          | tail _ h2 => cases h2
        | cons z zs =>
          simp only [hl] at hmem ⊢
          exact ⟨trivial, trivial, hmem⟩
      | foreign fk =>
        simp only [hl] at hmem ⊢
        exact ⟨trivial, trivial, hmem⟩
      | ambiguous =>
        simp only [hl] at hmem ⊢
        exact ⟨trivial, trivial, hmem⟩

private theorem clearBetslipStep_filter_eq
    (mode : BetslipClearMode) (slot : BetslipSlot) (proof : ClearProof) :
    (clearBetslipStep mode slot proof).1.legs.filter isForeignOrAmbiguous =
    slot.legs.filter isForeignOrAmbiguous := by
  unfold clearBetslipStep
  split
  · rfl
  · cases hl : slot.legs with
    | nil => rfl
    | cons y rest =>
      cases y with
      | owned k =>
        cases rest with
        | nil =>
          dsimp only
          split <;> rfl
        | cons z zs => rfl
      | foreign fk => rfl
      | ambiguous => rfl

/-- Positive witness: a single owned leg with valid proof is cleanly removed in both
    `live` (via `preparedLeg`) and `dryRun` (via `preparedLeg` and another attempt's
    `durableDryMark`). -/
theorem clear_owned_single_leg_witness_dry_and_live :
    let slot : BetslipSlot := ⟨.active, [.owned 42], false, true, true, true⟩
    let rLive := clearBetslipStep .live slot (.preparedLeg 42 true true true)
    let rDryPrep := clearBetslipStep .dryRun slot (.preparedLeg 42 true true true)
    let rDryMark := clearBetslipStep .dryRun slot (.durableDryMark 42 true true)
    rLive.2 = true ∧ rLive.1.legs = [] ∧ rLive.1.betslipClean = true ∧
    rDryPrep.2 = true ∧ rDryPrep.1.legs = [] ∧ rDryPrep.1.betslipClean = true ∧
    rDryMark.2 = true ∧ rDryMark.1.legs = [] ∧ rDryMark.1.betslipClean = true := by
  decide

/-- `clearBetslipStep` NEVER deletes a foreign leg (whether alone or alongside other legs). -/
theorem clear_never_deletes_foreign_leg
    (mode : BetslipClearMode) (slot : BetslipSlot) (proof : ClearProof) (fk : Nat)
    (hmem : ListMem (.foreign fk) slot.legs) :
    (clearBetslipStep mode slot proof).2 = false ∧
    (clearBetslipStep mode slot proof).1.legs = slot.legs ∧
    ListMem (.foreign fk) (clearBetslipStep mode slot proof).1.legs :=
  clearBetslipStep_preserves_non_owned mode slot proof (.foreign fk) rfl hmem

/-- `clearBetslipStep` NEVER deletes an ambiguous leg. -/
theorem clear_never_deletes_ambiguous_leg
    (mode : BetslipClearMode) (slot : BetslipSlot) (proof : ClearProof)
    (hmem : ListMem .ambiguous slot.legs) :
    (clearBetslipStep mode slot proof).2 = false ∧
    (clearBetslipStep mode slot proof).1.legs = slot.legs ∧
    ListMem .ambiguous (clearBetslipStep mode slot proof).1.legs :=
  clearBetslipStep_preserves_non_owned mode slot proof .ambiguous rfl hmem

/-- Even with a single owned leg, missing/invalid proof, unhealthy session, or unsafe
    remove control leaves the betslip intact, returns `false`, and quarantines the slot. -/
theorem clear_unproven_leaves_betslip_intact_and_quarantines
    (mode : BetslipClearMode) (slot : BetslipSlot) (proof : ClearProof) (k : Nat)
    (hact : slot.lifecycle = .active)
    (hcdp : slot.cdpAlive = true)
    (hleg : slot.legs = [.owned k])
    (hbad : slot.sessionHealthy = false ∨ slot.safeRemoveControl = false ∨
            proofAuthorizesKey mode proof k = false) :
    clearBetslipStep mode slot proof =
      ({ slot with lifecycle := .retiredQuarantined, betslipClean := false }, false) := by
  unfold clearBetslipStep
  simp only [hact, hcdp, hleg]
  cases hbad with
  | inl hh => simp [hh]
  | inr hrest =>
    cases hrest with
    | inl hc => simp [hc]
    | inr hp => simp [hp]

/-- Any multi-leg betslip (`legs.length ≥ 2`) is NEVER cleared; every leg stays intact
    and an active CDP-alive slot is quarantined. -/
theorem clear_multi_leg_never_deletes_any_leg
    (mode : BetslipClearMode) (slot : BetslipSlot) (proof : ClearProof)
    (hmulti : 2 ≤ slot.legs.length) :
    (clearBetslipStep mode slot proof).2 = false ∧
    (clearBetslipStep mode slot proof).1.legs = slot.legs ∧
    (slot.lifecycle = .active → slot.cdpAlive = true →
      (clearBetslipStep mode slot proof).1.lifecycle = .retiredQuarantined ∧
      (clearBetslipStep mode slot proof).1.betslipClean = false) := by
  unfold clearBetslipStep
  cases hl : slot.legs with
  | nil => rw [hl] at hmulti; simp at hmulti
  | cons x rest =>
    cases rest with
    | nil => rw [hl] at hmulti; simp at hmulti
    | cons y ys =>
      cases x <;>
        (cases hlc : slot.lifecycle <;> cases hcdp : slot.cdpAlive <;>
          simp [hlc, hcdp, hl])

/-- A `durableDryMark` proof is strictly rejected in `live` mode and quarantines
    any active CDP-alive non-empty slot while leaving all legs intact. -/
theorem live_clear_rejects_durable_dry_mark
    (slot : BetslipSlot) (pk k : Nat) (labelsOk fromOtherAttempt : Bool) :
    proofAuthorizesKey .live (.durableDryMark pk labelsOk fromOtherAttempt) k = false ∧
    (slot.legs ≠ [] →
      (clearBetslipStep .live slot (.durableDryMark pk labelsOk fromOtherAttempt)).2 = false ∧
      (clearBetslipStep .live slot (.durableDryMark pk labelsOk fromOtherAttempt)).1.legs = slot.legs ∧
      (slot.lifecycle = .active → slot.cdpAlive = true →
        (clearBetslipStep .live slot (.durableDryMark pk labelsOk fromOtherAttempt)).1.lifecycle =
          .retiredQuarantined ∧
        (clearBetslipStep .live slot (.durableDryMark pk labelsOk fromOtherAttempt)).1.betslipClean =
          false)) := by
  have hp : ∀ key, proofAuthorizesKey .live (.durableDryMark pk labelsOk fromOtherAttempt) key = false := by
    intro key; simp [proofAuthorizesKey]
  refine ⟨hp k, ?_⟩
  intro hne
  unfold clearBetslipStep
  cases hl : slot.legs with
  | nil => exact absurd hl hne
  | cons x rest =>
    cases x with
    | owned ok =>
      cases rest with
      | nil =>
        cases hlc : slot.lifecycle <;> cases hcdp : slot.cdpAlive <;>
          simp [hlc, hcdp, hl, hp ok]
      | cons y ys =>
        cases hlc : slot.lifecycle <;> cases hcdp : slot.cdpAlive <;>
          simp [hlc, hcdp, hl]
    | foreign fk =>
      cases hlc : slot.lifecycle <;> cases hcdp : slot.cdpAlive <;>
        simp [hlc, hcdp, hl]
    | ambiguous =>
      cases hlc : slot.lifecycle <;> cases hcdp : slot.cdpAlive <;>
        simp [hlc, hcdp, hl]

private theorem list_filter_append_length_ge (xs ys : List SlipLegOwner) :
    (xs.filter isForeignOrAmbiguous).length ≤ ((xs ++ ys).filter isForeignOrAmbiguous).length := by
  induction xs with
  | nil => simp
  | cons x rest ih =>
    simp only [List.cons_append, List.filter_cons]
    cases hx : isForeignOrAmbiguous x <;> simp [hx] <;> omega

/-- Across ANY trace of preparations, foreign/ambiguous injections (alone or beside owned
    legs), clear attempts, finish cleanups, and CDP drops, EVERY foreign and ambiguous leg
    is preserved and their count never decreases. -/
theorem clear_trace_preserves_all_foreign_and_ambiguous_legs
    (slot : BetslipSlot) (ops : List ClearTraceOp) :
    (∀ x, isForeignOrAmbiguous x = true →
      ListMem x slot.legs → ListMem x (runClearTrace slot ops).legs) ∧
    (slot.legs.filter isForeignOrAmbiguous).length ≤
      ((runClearTrace slot ops).legs.filter isForeignOrAmbiguous).length := by
  induction ops generalizing slot with
  | nil => exact ⟨fun _ _ hm => hm, Nat.le_refl _⟩
  | cons op rest ih =>
    simp only [runClearTrace]
    have hstep_mem : ∀ x, isForeignOrAmbiguous x = true →
        ListMem x slot.legs → ListMem x (applyClearTraceOp slot op).legs := by
      intro x hno hmem
      cases op with
      | prepareOwned k =>
        dsimp only [applyClearTraceOp]
        split
        · exact listMem_append_left hmem
        · exact hmem
      | injectForeign k =>
        exact listMem_append_left hmem
      | injectForeignBesideOwned ok fk =>
        exact listMem_append_left hmem
      | injectAmbiguous =>
        exact listMem_append_left hmem
      | runClear mode proof =>
        exact (clearBetslipStep_preserves_non_owned mode slot proof x hno hmem).2.2
      | finishAttemptClear mode proof =>
        dsimp only [applyClearTraceOp]
        have hp := clearBetslipStep_preserves_non_owned mode slot proof x hno hmem
        simp only [hp.1, Bool.false_eq_true, ↓reduceIte]
        split
        · exact hp.2.2
        · exact hp.2.2
      | cdpDrop =>
        exact hmem
    have hstep_len : (slot.legs.filter isForeignOrAmbiguous).length ≤
        ((applyClearTraceOp slot op).legs.filter isForeignOrAmbiguous).length := by
      cases op with
      | prepareOwned k =>
        dsimp only [applyClearTraceOp]
        split
        · exact list_filter_append_length_ge slot.legs [.owned k]
        · exact Nat.le_refl _
      | injectForeign k =>
        exact list_filter_append_length_ge slot.legs [.foreign k]
      | injectForeignBesideOwned ok fk =>
        exact list_filter_append_length_ge slot.legs [.owned ok, .foreign fk]
      | injectAmbiguous =>
        exact list_filter_append_length_ge slot.legs [.ambiguous]
      | runClear mode proof =>
        dsimp only [applyClearTraceOp]
        rw [clearBetslipStep_filter_eq]
        exact Nat.le_refl _
      | finishAttemptClear mode proof =>
        dsimp only [applyClearTraceOp]
        split
        · rw [clearBetslipStep_filter_eq]
          exact Nat.le_refl _
        · split
          · dsimp only
            rw [clearBetslipStep_filter_eq]
            exact Nat.le_refl _
          · rw [clearBetslipStep_filter_eq]
            exact Nat.le_refl _
      | cdpDrop =>
        exact Nat.le_refl _
    have hrest := ih (applyClearTraceOp slot op)
    exact ⟨fun x hno hm => hrest.1 x hno (hstep_mem x hno hm), Nat.le_trans hstep_len hrest.2⟩

/-- `prepareComplete` keeps the earliest known ticket deadline, including when the
    preparation result has no deadline (`pilot_engine.py:3746-3748`). -/
theorem prepareComplete_preserves_earliest_deadline :
    let fLeg : SkLegCandidate := ⟨.fortunaSK, false, true, true, 2000, some 1500⟩
    let nLeg : SkLegCandidate := ⟨.nikeSK, false, true, true, 2000, none⟩
    let sNone := runLiveTwoLegOps (LiveTwoLegState.init 1000)
      [.planPair fLeg nLeg, .prepareComplete true none]
    let sLater := runLiveTwoLegOps (LiveTwoLegState.init 1000)
      [.planPair fLeg nLeg, .prepareComplete true (some 1700)]
    let sEarlier := runLiveTwoLegOps (LiveTwoLegState.init 1000)
      [.planPair fLeg nLeg, .prepareComplete true (some 1400)]
    (sNone.leg1.bind (fun l => l.ticketDeadlineTs)) = some 1500 ∧
    (sLater.leg1.bind (fun l => l.ticketDeadlineTs)) = some 1500 ∧
    (sEarlier.leg1.bind (fun l => l.ticketDeadlineTs)) = some 1400 := by
  decide

/-- Leg 2 submission re-checks Leg 1's protection at the current clock against
    the deadline anchored at Leg 1 acceptance (`pilot_engine.py:5083-5089`). -/
theorem beginLiveLeg2_rechecks_leg1_protection :
    let l1 : SkLegCandidate := ⟨.fortunaSK, false, true, true, 2000, some 1500⟩
    let l2 : SkLegCandidate := ⟨.nikeSK, false, true, true, 2000, none⟩
    let expired : LiveTwoLegState :=
      { phase := .leg1Confirmed
        leg1 := some l1
        leg2 := some l2
        nowTs := 1500
        stornoAvailable := true
        leg1SubmitBook := some .fortunaSK
        leg1ResolverAcceptedAtTs := some 1000
        leg1SubmittedAtTs := some 1000
        leg1StornoActivated := some true
        leg1ResolvedDeadlineTs := some 1500 }
    let valid := { expired with nowTs := 1499 }
    (liveTwoLegStep expired .beginLiveLeg2).phase = .abortedOrHalted ∧
    (liveTwoLegStep valid .beginLiveLeg2).phase = .leg2Submitting := by
  decide

/-- Without a ticket deadline, Leg 2 uses the deadline resolved at Leg 1 acceptance,
    not a fresh window recomputed from the later Leg 2 clock (`storno.py:460-466`). -/
theorem beginLiveLeg2_uses_fixed_acceptance_anchor :
    let fLeg : SkLegCandidate := ⟨.fortunaSK, false, true, true, 5000, none⟩
    let nLeg : SkLegCandidate := ⟨.nikeSK, false, true, true, 5000, none⟩
    let runTo (newTs : Nat) :=
      runLiveTwoLegOps (LiveTwoLegState.init 1000)
        [.planPair fLeg nLeg, .prepareComplete true none,
         .beginLiveLeg1, .confirmLeg1 1000 none none, .advanceClock newTs, .beginLiveLeg2]
    (runTo 1600).phase = .abortedOrHalted ∧
    (runTo 1599).phase = .leg2Submitting := by
  decide

/-- After Leg 1 acceptance, a fixed-window book uses the earlier of its ticket
    deadline and `acceptedAt + cancelWindowSec` (`pilot_engine.py:1727-1764`). -/
theorem beginLiveLeg2_uses_resolved_fixed_window_deadline :
    let fLeg : SkLegCandidate := ⟨.fortunaSK, false, true, true, 5000, some 1800⟩
    let nLeg : SkLegCandidate := ⟨.nikeSK, false, true, true, 5000, none⟩
    let runTo (newTs : Nat) :=
      runLiveTwoLegOps (LiveTwoLegState.init 1000)
        [.planPair fLeg nLeg, .prepareComplete true none,
         .beginLiveLeg1, .confirmLeg1 1000 none none, .advanceClock newTs, .beginLiveLeg2]
    (runTo 1700).phase = .abortedOrHalted ∧
    (runTo 1599).phase = .leg2Submitting := by
  decide

/-- Resolver acceptance and final acceptance are distinct under clock skew:
    the resolver uses bookmaker A, while the final barrier uses max A S. -/
theorem beginLiveLeg2_separates_resolver_and_final_acceptance :
    let fLeg : SkLegCandidate := ⟨.fortunaSK, false, true, true, 5000, none⟩
    let nLeg : SkLegCandidate := ⟨.nikeSK, false, true, true, 5000, none⟩
    let runTo (newTs : Nat) :=
      runLiveTwoLegOps (LiveTwoLegState.init 1000)
        [.planPair fLeg nLeg, .prepareComplete true none,
         .advanceClock 1100, .beginLiveLeg1, .confirmLeg1 1000 none none,
         .advanceClock newTs, .beginLiveLeg2]
    (runTo 1650).leg1ResolverAcceptedAtTs = some 1000 ∧
    (runTo 1650).leg1SubmittedAtTs = some 1100 ∧
    (runTo 1650).leg1ResolvedDeadlineTs = some 1600 ∧
    leg1FinalAcceptedAt (runTo 1650) = some 1100 ∧
    (runTo 1650).phase = .abortedOrHalted ∧
    (runTo 1599).phase = .leg2Submitting := by
  decide

/-- Submit response deadlines shorten the prepared deadline before resolution. -/
theorem beginLiveLeg2_uses_submit_deadline :
    let fLeg : SkLegCandidate := ⟨.fortunaSK, false, true, true, 5000, none⟩
    let nLeg : SkLegCandidate := ⟨.nikeSK, false, true, true, 5000, none⟩
    let runWith (prepared : Option Nat) (newTs : Nat) :=
      runLiveTwoLegOps (LiveTwoLegState.init 1000)
        [.planPair fLeg nLeg, .prepareComplete true prepared,
         .beginLiveLeg1, .confirmLeg1 1000 (some 1100) none,
         .advanceClock newTs, .beginLiveLeg2]
    (runWith none 1100).leg1ResolvedDeadlineTs = some 1100 ∧
    (runWith (some 1500) 1100).leg1ResolvedDeadlineTs = some 1100 ∧
    (runWith none 1100).phase = .abortedOrHalted ∧
    (runWith none 1099).phase = .leg2Submitting := by
  decide

/-- Conditional resolution uses the effective submit activation, including None. -/
theorem resolveLeg1StornoDeadline_models_conditional_activation :
    let c : SkLegCandidate := ⟨.tipsportSK, false, true, true, 5000, none⟩
    resolveLeg1StornoDeadline c 1000 none = none ∧
    resolveLeg1StornoDeadline c 1000 (some false) = none ∧
    resolveLeg1StornoDeadline c 1000 (some true) = some 1030 := by
  decide

/-- A negative submit activation report revokes prepared protection. -/
theorem confirmLeg1_applies_submit_activation :
    let fLeg : SkLegCandidate := ⟨.fortunaSK, false, true, true, 5000, none⟩
    let nLeg : SkLegCandidate := ⟨.nikeSK, false, true, true, 5000, none⟩
    let s := runLiveTwoLegOps (LiveTwoLegState.init 1000)
      [.planPair fLeg nLeg, .prepareComplete true none,
       .beginLiveLeg1, .confirmLeg1 1000 none (some false)]
    s.leg1StornoActivated = some false ∧
    (liveTwoLegStep s .beginLiveLeg2).phase = .abortedOrHalted := by
  decide

/-- A durable DRY mark authorizes recovery only for a different attempt; the current
    attempt must use its prepared identity, and LIVE always rejects the durable mark. -/
theorem durable_dry_mark_requires_other_attempt :
    proofAuthorizesKey .dryRun (.durableDryMark 42 true false) 42 = false ∧
    proofAuthorizesKey .dryRun (.durableDryMark 42 true true) 42 = true ∧
    proofAuthorizesKey .live (.durableDryMark 42 true true) 42 = false := by
  decide

/-- OFF and HALTED remain closed even for an otherwise verified opportunity. -/
theorem off_halted_remain_rejected :
    pilotGateAccepts .off false false false .verified .verified true = false ∧
    pilotGateAccepts .halted false false false .verified .verified true = false ∧
    policyBarrierBlocks .off false false false false = true ∧
    policyBarrierBlocks .halted false false false false = true := by
  decide

/-! ## Protected hedge: planning is independent of permission to execute. -/

/-- Time-aware planning only, with both starts present. A protected Fortuna/Niké
    leg precedes Tipos. A reverse plan requires protection on Tipos itself and
    failure of the preferred leg. No pair is returned when both fail. -/
theorem tipos_plan_exact (f t : SkLegCandidate) (now : Nat)
    (book : f.bookmaker = .fortunaSK ∨ f.bookmaker = .nikeSK) (tip : t.bookmaker = .tipos)
    (pf : f.isLive = false) (pt : t.isLive = false)
    (sf : now < f.eventStartTs) (st : now < t.eventStartTs) :
    let order := if legCancelProtectionValid f now then some (f, t)
                 else if legCancelProtectionValid t now then some (t, f) else none
    planLiveLegs f t now = order ∧ planLiveLegs t f now = order := by
  have ne : f.bookmaker ≠ t.bookmaker := by cases book <;> simp_all
  have prefer : legCancelProtectionValid f now = true →
      skLegLe f t = true ∧ skLegLe t f = false := by
    intro h
    have hv : f.stornoVerified = true ∧ f.stornoActivated = true := by
      cases v : f.stornoVerified <;> cases a : f.stornoActivated <;>
        simp_all [legCancelProtectionValid]
    cases book <;> cases v : t.stornoVerified <;> cases a : t.stornoActivated <;>
      simp_all [skLegLe, skLegPriorityGroup, skLegVerifiedOnline, skLegSortRank,
        skLegEffectiveRank, skLiveCapability, skBookRank]
  cases h : legCancelProtectionValid f now with
  | true =>
    have ⟨ft, tf⟩ := prefer h
    simp [planLiveLegs, ne, Ne.symm ne, pf, pt, sf, st, ft, tf, h]
  | false =>
    cases ft : skLegLe f t <;> cases tf : skLegLe t f <;>
      simp [planLiveLegs, ne, Ne.symm ne, pf, pt, sf, st, ft, tf, h]

/-- Failure of time protection alone need not change R16 ranking. The pilot
    checks that ranking again before execution; the planner does not grant a
    fallback submit. The caller's HALT is outside `liveTwoLegStep`. -/
theorem tipos_expired_order_mismatch (f t : SkLegCandidate) (now : Nat)
    (book : f.bookmaker = .fortunaSK ∨ f.bookmaker = .nikeSK) (tip : t.bookmaker = .tipos)
    (pf : f.isLive = false) (pt : t.isLive = false)
    (sf : now < f.eventStartTs) (st : now < t.eventStartTs)
    (verified : f.stornoVerified = true) (active : f.stornoActivated = true)
    (expired : legCancelProtectionValid f now = false)
    (valid : legCancelProtectionValid t now = true) :
    planLiveLegs f t now = some (t, f) ∧ planLiveLegs t f now = some (t, f) ∧
      skLegLe t f = false := by
  have order := tipos_plan_exact f t now book tip pf pt sf st
  simp [expired, valid] at order
  refine ⟨order.1, order.2, ?_⟩
  cases book <;> cases v : t.stornoVerified <;> cases a : t.stornoActivated <;>
    simp_all [skLegLe, skLegPriorityGroup, skLegVerifiedOnline, skLegSortRank,
      skLegEffectiveRank, skLiveCapability, skBookRank]

/-- The hard window starts at acceptance. Neither a later receipt nor a later
    local submit time can extend it, the event, or either ticket deadline. -/
theorem fixed_protection_limits (c : SkLegCandidate) (accepted submitted now w d : Nat)
    (receipt : Option Nat) (activation : Option Bool)
    (fixed : (skLiveCapability c.bookmaker).cancelWindowSec = some w)
    (resolved : resolveLeg1SubmitDeadline c accepted receipt activation = some d)
    (valid : legCancelProtectionValidResolved c (max accepted submitted) now d activation = true) :
    c.stornoVerified = true ∧ c.stornoActivated = true ∧ activation = some true ∧
    accepted ≤ now ∧ submitted ≤ now ∧ now < c.eventStartTs ∧ now < accepted + w ∧
    (∀ p, c.ticketDeadlineTs = some p → now < p) ∧ (∀ r, receipt = some r → now < r) := by
  dsimp only [legCancelProtectionValidResolved] at valid
  split at valid
  · contradiction
  rename_i h
  simp at h
  split at valid
  · contradiction
  split at valid
  · contradiction
  rename_i hstart
  simp at hstart
  have hd : now < d := of_decide_eq_true valid
  have ⟨⟨⟨⟨cap, _⟩, hv⟩, ha⟩, active⟩ := h
  refine ⟨hv, ha, active, by omega, by omega, hstart, ?_⟩
  cases hp : c.ticketDeadlineTs <;> cases receipt <;>
    simp [resolveLeg1SubmitDeadline, resolveLeg1StornoDeadline, cap, fixed, hp] at resolved ⊢ <;>
    split at resolved <;> omega

/-- The live trace itself must carry the fill through confirmation and clock
    advancement. A successful second submit requires the prepared and receipt
    deadlines, activation and the raw acceptance cap. `c` already incorporates
    preparation. SQLite recovery and the later cancellation path are separate. -/
theorem live_fill_limits_leg2 (s : LiveTwoLegState) (c : SkLegCandidate)
    (raw submitted now w : Nat) (receipt : Option Nat) (activation : Option Bool)
    (phase : s.phase = .leg1Submitting) (first : s.leg1 = some c)
    (sent : s.leg1SubmittedAtTs = some submitted)
    (fixed : (skLiveCapability c.bookmaker).cancelWindowSec = some w)
    (time : max s.nowTs (max raw submitted) ≤ now)
    (intent : (runLiveTwoLegOps s [.confirmLeg1 raw receipt activation,
      .advanceClock now, .beginLiveLeg2]).phase = .leg2Submitting) :
    s.stornoAvailable = true ∧ activation ≠ some false ∧
    raw ≤ now ∧ submitted ≤ now ∧ now < c.eventStartTs ∧ now < raw + w ∧
    (∀ p, c.ticketDeadlineTs = some p → now < p) ∧ (∀ r, receipt = some r → now < r) := by
  have barrier (g : LiveTwoLegState) (confirmed : g.phase = .leg1Confirmed)
      (step : (liveTwoLegStep g .beginLiveLeg2).phase = .leg2Submitting) :
      leg1ProtectedForLeg2 g = true := by
    cases h : g.leg2 <;> simp only [liveTwoLegStep, confirmed, h] at step
    · contradiction
    split at step
    · rename_i checks
      exact (Bool.and_eq_true _ _ |>.mp checks).2
    · contradiction
  let g := liveTwoLegStep (liveTwoLegStep s (.confirmLeg1 raw receipt activation)) (.advanceClock now)
  have prot := barrier g (by simp [g, liveTwoLegStep, phase, sent, time]) intent
  simp only [g, liveTwoLegStep, phase, first, sent, if_pos time, leg1ProtectedForLeg2,
    leg1FinalAcceptedAt, Option.bind] at prot
  let active := fillActivation (some c) s.leg1StornoActivated activation
  cases hd : resolveLeg1SubmitDeadline c raw receipt active with
  | none => simp [active] at hd; simp [hd] at prot
  | some d =>
    dsimp only [active] at hd
    rw [hd] at prot
    have ⟨avail, valid⟩ := (Bool.and_eq_true _ _).mp prot
    have ⟨_, _, enabled, limits⟩ :=
      fixed_protection_limits c raw submitted now w d receipt active fixed hd valid
    refine ⟨avail, ?_, limits⟩
    intro revoked
    simp [active, fillActivation, revoked] at enabled

/-- At exactly 60 seconds the raw Tipos window with zero margin includes
    the endpoint. No receipt, however late, can authorize an intent there. -/
theorem tipos_at_sixty (c : SkLegCandidate) (a s d : Nat) (receipt : Option Nat)
    (activation : Option Bool) (book : c.bookmaker = .tipos)
    (resolved : resolveLeg1SubmitDeadline c a receipt activation = some d) :
    stornoWindowEligible .tipos a (a + 60) none false true none 0 = true ∧
    legCancelProtectionValidResolved c (max a s) (a + 60) d activation = false := by
  constructor
  · simp [stornoWindowEligible, stornoRule]
  · apply Bool.eq_false_iff.mpr
    intro valid
    have ⟨_, _, _, _, _, _, bound, _⟩ :=
      fixed_protection_limits c a s (a + 60) 60 d receipt activation
        (by rw [book]; rfl) resolved valid
    exact Nat.lt_irrefl _ bound

/-- A key is present only for a complete native fixture/market/selection/outcome
    tuple. Bookmaker is part of the key; price is deliberately not. -/
structure NativeSelection where
  bookmaker : SkBookmaker
  fixture : Nat
  market : Nat
  selection : Nat
  outcome : Nat
  deriving DecidableEq

def sameSelection (planned fresh : Option NativeSelection) : Bool :=
  match planned, fresh with
  | some p, some q => decide (p = q)
  | _, _ => false

/-- An absent key is not a match, including when both keys are absent. -/
theorem submit_selection_exact (planned observed : Option NativeSelection) :
    sameSelection planned observed = true ↔
      ∃ key, planned = some key ∧ observed = some key := by
  cases planned <;> cases observed <;> simp [sameSelection, eq_comm]

def ambiguousSubmit (m : ExecMachine) : Option ExecMachine :=
  match m.state with
  | .leg1Submitting => (execStep m .markLeg1Uncertain).bind (execStep · .reconcileLeg1Manual)
  | .leg2Submitting => (execStep m .markLeg2Uncertain).bind (execStep · .reconcileLeg2Manual)
  | _ => none

/-- Pilot refinement for an alleged fill, cap or refusal. An unbound
    response takes the uncertain/manual path before any further intent. -/
def applySubmitReceipt (m : ExecMachine) (planned observed : Option NativeSelection)
    (fill : ExecEvent) : Option ExecMachine :=
  if sameSelection planned observed then execStep m fill
  else ambiguousSubmit m

theorem wrong_submit_receipt_manual (m : ExecMachine) (planned observed : Option NativeSelection)
    (fill : ExecEvent) (phase : m.state = .leg1Submitting ∨ m.state = .leg2Submitting)
    (bad : planned = none ∨ planned ≠ observed) :
    applySubmitReceipt m planned observed fill = some { m with state := .manualInterventionRequired } := by
  have mismatch : sameSelection planned observed = false := by
    cases planned <;> cases observed <;> simp_all [sameSelection]
  cases phase <;> simp_all [applySubmitReceipt, ambiguousSubmit, execStep]

/-- The response parser supplies a list of distinct visible receipts. No
    ordering of two or more tickets can select a rejection or an acceptance. -/
def applyVisibleReceipts (m : ExecMachine) (planned : Option NativeSelection)
    (rows : List (Option NativeSelection × ExecEvent)) : Option ExecMachine :=
  match rows with
  | [(key, ev)] => applySubmitReceipt m planned key ev
  | _ => ambiguousSubmit m

theorem multiple_receipts_manual (m : ExecMachine) (planned : Option NativeSelection)
    (a b : Option NativeSelection × ExecEvent) (rest : List (Option NativeSelection × ExecEvent))
    (phase : m.state = .leg1Submitting ∨ m.state = .leg2Submitting) :
    applyVisibleReceipts m planned (a :: b :: rest) =
      some { m with state := .manualInterventionRequired } := by
  cases phase <;> simp_all [applyVisibleReceipts, ambiguousSubmit, execStep]

/- The existing event algebra abstracts provider checks. This refinement
   takes the independently observed ticket and terms and derives the event
   from one structured proof. `price` denotes an exact normalized price. -/
structure SubmissionTerms where
  ticket : Nat
  accepted : Nat
  cents : Nat
  price : Nat
  deriving DecidableEq

inductive ProviderKind where
  | fill | rejection | other
  deriving DecidableEq

structure ProviderAnswer where
  kind : ProviderKind
  intent : Nat
  selection : Option NativeSelection
  observed : Nat
  terms : Option SubmissionTerms

structure PendingOrder where
  intent : Nat
  selection : Option NativeSelection
  submitted : Nat

/-- A fill may omit the provider intent. A different explicit intent cannot
    identify this order, even if a previous bet used the same selection. -/
def applyFillReceipt (m : ExecMachine) (p : PendingOrder) (observed : Option NativeSelection)
    (reported : Option Nat) (fill : ExecEvent) : Option ExecMachine :=
  if reported = none ∨ reported = some p.intent then applySubmitReceipt m p.selection observed fill
  else ambiguousSubmit m

theorem fill_requires_consistent_intent (m : ExecMachine) (p : PendingOrder)
    (observed : Option NativeSelection) (reported : Option Nat) (fill : ExecEvent)
    (phase : m.state = .leg1Submitting ∨ m.state = .leg2Submitting)
    (done : applyFillReceipt m p observed reported fill ≠ some { m with state := .manualInterventionRequired }) :
    (reported = none ∨ reported = some p.intent) ∧
      ∃ key, p.selection = some key ∧ observed = some key := by
  have manual : ambiguousSubmit m = some { m with state := .manualInterventionRequired } := by
    cases phase <;> simp_all [ambiguousSubmit, execStep]
  unfold applyFillReceipt at done
  split at done
  · rename_i consistent
    refine ⟨consistent, (submit_selection_exact _ _).mp ?_⟩
    cases h : sameSelection p.selection observed with
    | true => rfl
    | false => simp [applySubmitReceipt, h, manual] at done
  · exact False.elim (done manual)

def boundAnswer (p : PendingOrder) (r : ProviderAnswer) (now : Nat) : Bool :=
  sameSelection p.selection r.selection &&
    decide (r.intent = p.intent ∧ p.submitted ≤ r.observed ∧ r.observed ≤ now)

/-- The parser supplies only explicit acknowledgements, with any ticket or
    financial terms excluding a clean refusal. Times here are in seconds.
    At the broker the lower bound is the press; the pilot uses dispatch. -/
def directRefusal (m : ExecMachine) (p : PendingOrder) (now : Nat)
    (rows : List ProviderAnswer) : Option ExecMachine :=
  match rows with
  | [r] =>
    if boundAnswer p r now = true ∧ r.kind = .rejection ∧ r.terms = none ∧
        0 < p.submitted ∧ now < p.submitted + 15 then
      execStep m (if m.state = .leg1Submitting then .rejectLeg1 else .rejectLeg2)
    else ambiguousSubmit m
  | _ => ambiguousSubmit m

theorem direct_refusal_requires_single_bound_answer (m : ExecMachine) (p : PendingOrder) (now : Nat)
    (rows : List ProviderAnswer)
    (phase : m.state = .leg1Submitting ∨ m.state = .leg2Submitting)
    (done : directRefusal m p now rows ≠ some { m with state := .manualInterventionRequired }) :
    ∃ r key, rows = [r] ∧ p.selection = some key ∧ r.selection = some key ∧
      r.kind = .rejection ∧ r.intent = p.intent ∧ r.terms = none ∧
      0 < p.submitted ∧ p.submitted ≤ r.observed ∧ r.observed ≤ now ∧ now < p.submitted + 15 := by
  have manual : ambiguousSubmit m = some { m with state := .manualInterventionRequired } := by
    cases phase <;> simp_all [ambiguousSubmit, execStep]
  cases rows with
  | nil => exact False.elim (done manual)
  | cons r tail =>
    cases tail with
    | cons => exact False.elim (done manual)
    | nil =>
      simp only [directRefusal] at done
      split at done
      · rename_i valid
        simp only [boundAnswer, Bool.and_eq_true, submit_selection_exact, decide_eq_true_eq] at valid
        have ⟨⟨⟨key, hp, hr⟩, hi, lo, upper⟩, kind, terms, positive, timely⟩ := valid
        exact ⟨r, key, rfl, hp, hr, kind, hi, terms, positive, lo, upper, timely⟩
      · exact False.elim (done manual)

/-- Both rejection paths and Leg 2 acceptance. Leg 1 acceptance is handled
    separately below because only its receipt can establish cancellation terms. -/
def reconcileSubmission (m : ExecMachine) (p : PendingOrder) (now : Nat)
    (answer : Option ProviderAnswer) (terms : Option SubmissionTerms) (hedged : Bool) : Option ExecMachine :=
  match m.state with
  | .leg1Uncertain | .leg2Uncertain =>
    let manual := if m.state = .leg1Uncertain then execStep m .reconcileLeg1Manual
                  else execStep m .reconcileLeg2Manual
    match answer with
    | none => manual
    | some r =>
      if boundAnswer p r now then
        match terms with
        | none =>
          if r.kind = .rejection ∧ r.terms = none then
            if m.state = .leg1Uncertain then execStep m (.reconcileLeg1Rejected true)
            else execStep m (.reconcileLeg2Rejected true)
          else manual
        | some t =>
          if m.state = .leg2Uncertain ∧ r.kind = .fill ∧ r.terms = some t ∧
              p.submitted ≤ t.accepted ∧ t.accepted ≤ r.observed then
            execStep m (.reconcileLeg2Confirmed true hedged)
          else manual
      else manual
  | _ => none

theorem reconciled_hedge_requires_bound_fill (m : ExecMachine) (p : PendingOrder) (now : Nat)
    (answer : Option ProviderAnswer) (t : SubmissionTerms) (hedged : Bool)
    (phase : m.state = .leg2Uncertain)
    (done : reconcileSubmission m p now answer (some t) hedged = some { m with state := .hedged }) :
    ∃ r key, answer = some r ∧ p.selection = some key ∧ r.selection = some key ∧
      r.kind = .fill ∧ r.intent = p.intent ∧ r.terms = some t ∧
      p.submitted ≤ t.accepted ∧ t.accepted ≤ r.observed ∧ r.observed ≤ now ∧ hedged = true := by
  cases answer with
  | none => simp [reconcileSubmission, phase, execStep] at done
  | some r =>
    simp only [reconcileSubmission, phase] at done
    cases hb : boundAnswer p r now with
    | false => simp [hb, execStep, phase] at done
    | true =>
      simp only [boundAnswer, Bool.and_eq_true, submit_selection_exact, decide_eq_true_eq] at hb
      have ⟨⟨k, kp, kr⟩, hi, _, upper⟩ := hb
      by_cases good : r.kind = .fill ∧ r.terms = some t ∧ p.submitted ≤ t.accepted ∧ t.accepted ≤ r.observed
      · refine ⟨r, k, rfl, kp, kr, good.1, hi, good.2.1, good.2.2.1, good.2.2.2, upper, ?_⟩
        cases hedged <;> simp_all [execStep]
      · simp [good, execStep, phase] at done

theorem reconciled_rejection_requires_bound_refusal (m : ExecMachine) (p : PendingOrder) (now : Nat)
    (answer : Option ProviderAnswer) (hedged : Bool)
    (phase : m.state = .leg1Uncertain ∨ m.state = .leg2Uncertain)
    (done : reconcileSubmission m p now answer none hedged ≠
        some { m with state := .manualInterventionRequired }) :
    ∃ r key, answer = some r ∧ p.selection = some key ∧ r.selection = some key ∧
      r.kind = .rejection ∧ r.intent = p.intent ∧ r.terms = none ∧
      p.submitted ≤ r.observed ∧ r.observed ≤ now := by
  cases answer with
  | none => cases phase <;> simp_all [reconcileSubmission, execStep]
  | some r =>
    have bound : boundAnswer p r now = true := by
      cases hb : boundAnswer p r now <;> cases phase <;> simp_all [reconcileSubmission, execStep]
    have refusal : r.kind = .rejection ∧ r.terms = none := by
      by_cases h : r.kind = .rejection ∧ r.terms = none
      · exact h
      · cases phase <;> simp_all [reconcileSubmission, execStep]
    simp only [boundAnswer, Bool.and_eq_true, submit_selection_exact, decide_eq_true_eq] at bound
    have ⟨⟨k, kp, kr⟩, hi, lo, upper⟩ := bound
    exact ⟨r, k, rfl, kp, kr, refusal.1, hi, refusal.2, lo, upper⟩

/-- The caller has validated the provider response kind and ticket ID.
    All fields below come from that same query, never from preparation. -/
structure Leg1Receipt where
  intent : Nat
  selection : Option NativeSelection
  accepted : Nat
  observed : Nat
  activated : Bool
  deadline : Nat

/-- `prior` aggregates earlier plan, preparation and caller bounds; `window`
    is the fixed book window or the conservative conditional limit. -/
def recoveredProtection (planned : Option NativeSelection) (intent accepted queried prior kickoff window : Nat)
    (stillActive : Bool) (receipt : Option Leg1Receipt) : Option Nat :=
  match receipt with
  | none => none
  | some r =>
    if stillActive && r.activated && sameSelection planned r.selection &&
        decide (r.intent = intent ∧ r.accepted = accepted ∧ accepted ≤ r.observed ∧ r.observed ≤ queried) then
      some (min prior (min r.deadline (min kickoff (accepted + window))))
    else none

/-- No query-time reset. Every enabled intent has original, bound, positive
    evidence and is strictly inside *all* the independently imposed bounds. -/
theorem recovered_intent_limits (planned : Option NativeSelection)
    (intent accepted queried prior kickoff window now d : Nat) (active : Bool)
    (receipt : Option Leg1Receipt)
    (bound : recoveredProtection planned intent accepted queried prior kickoff window active receipt = some d)
    (openNow : now < d) :
    active = true ∧ now < prior ∧ now < kickoff ∧ now < accepted + window ∧
      ∃ r key, receipt = some r ∧ planned = some key ∧ r.selection = some key ∧
        r.intent = intent ∧ r.accepted = accepted ∧ accepted ≤ r.observed ∧ r.observed ≤ queried ∧
        r.activated = true ∧ now < r.deadline := by
  cases receipt with
  | none => contradiction
  | some r =>
    simp only [recoveredProtection] at bound
    split at bound
    · rename_i ok
      simp only [Bool.and_eq_true, decide_eq_true_eq, submit_selection_exact] at ok
      have ⟨⟨⟨ha, hr⟩, key, hp, hs⟩, hi, ht, hlo, hhi⟩ := ok
      cases bound
      exact ⟨ha, by omega, by omega, by omega, r, key, rfl, hp, hs, hi, ht, hlo, hhi, hr, by omega⟩
    · contradiction

def recoveredGate (limit : Option Nat) (queried now hint : Nat) (otherChecks : Bool) : Bool :=
  limit.any (fun t => decide (queried ≤ now ∧ now < min t hint)) && otherChecks

/-- Missing protection blocks both paths, including early preparation failure
    where no hedge gate ran. A later hint can only narrow the durable window. -/
theorem missing_protection_no_intents (m : ExecMachine) (now hint : Nat) (otherChecks : Bool) :
    let gate := fun d : Option Nat => recoveredGate d now now hint otherChecks
    (m.state = .leg2Recalc →
      execStep m (.beginLeg2Submit (gate none)) = some { m with state := .leg2RejectedStornoNeeded }) ∧
    (m.state = .leg2RejectedStornoNeeded →
      execStep m (.beginStorno (gate none)) = some { m with state := .manualInterventionRequired }) := by
  constructor <;> intro phase <;> simp [execStep, phase, recoveredGate]

/-- At the time of this step, the original receipt bounds the intent and
    the clock cannot precede the query. Later recorded expiry is handled below. -/
theorem recovered_step_requires_receipt (m m' : ExecMachine) (planned : Option NativeSelection)
    (intent accepted queried prior kickoff window now hint : Nat) (active other : Bool)
    (receipt : Option Leg1Receipt)
    (step :
      let gate := recoveredGate
        (recoveredProtection planned intent accepted queried prior kickoff window active receipt) queried now hint other
      (m.state = .leg2Recalc ∧ execStep m (.beginLeg2Submit gate) = some m' ∧ m'.state = .leg2Submitting) ∨
      (m.state = .leg2RejectedStornoNeeded ∧ execStep m (.beginStorno gate) = some m' ∧
        m'.state = .stornoSubmitting)) :
    queried ≤ now ∧ now < hint ∧ active = true ∧ now < prior ∧ now < kickoff ∧ now < accepted + window ∧
      ∃ r key, receipt = some r ∧ planned = some key ∧ r.selection = some key ∧
        r.intent = intent ∧ r.accepted = accepted ∧ accepted ≤ r.observed ∧ r.observed ≤ queried ∧
        r.activated = true ∧ now < r.deadline := by
  let limit := recoveredProtection planned intent accepted queried prior kickoff window active receipt
  have passed : recoveredGate limit queried now hint other = true := by
    cases denied : recoveredGate limit queried now hint other with
    | true => rfl
    | false =>
      dsimp only [limit] at denied
      cases step with
      | inl hedge =>
        have ⟨phase, next, dest⟩ := hedge
        simp [execStep, phase, denied] at next
        subst m'
        contradiction
      | inr cancel =>
        have ⟨phase, next, dest⟩ := cancel
        simp [execStep, phase, denied] at next
        subst m'
        contradiction
  cases h : limit with
  | none => simp [recoveredGate, h] at passed
  | some d =>
    simp [recoveredGate, h] at passed
    exact ⟨passed.1.1, by omega, recovered_intent_limits planned intent accepted queried prior kickoff
      window now d active receipt h (by omega)⟩

/-- Check the transmitted deadline again before both the trigger and the
    confirmation. A slower wall clock cannot add time to the original budget. -/
def cancelPressAllowed (limit : Option Nat) (queried dispatched wall elapsed hint : Nat) : Bool :=
  recoveredGate limit queried (max wall (dispatched + elapsed)) hint
    (decide (queried ≤ dispatched ∧ dispatched ≤ wall))

theorem recovered_cancel_press_limits (planned : Option NativeSelection)
    (intent accepted queried prior kickoff window dispatched wall elapsed hint : Nat)
    (active : Bool) (receipt : Option Leg1Receipt)
    (allowed : cancelPressAllowed
      (recoveredProtection planned intent accepted queried prior kickoff window active receipt)
      queried dispatched wall elapsed hint = true) :
    let t := max wall (dispatched + elapsed)
    queried ≤ dispatched ∧ dispatched ≤ wall ∧ t < hint ∧ active = true ∧
      t < prior ∧ t < kickoff ∧ t < accepted + window ∧
      ∃ r key, receipt = some r ∧ planned = some key ∧ r.selection = some key ∧
        r.intent = intent ∧ r.accepted = accepted ∧ accepted ≤ r.observed ∧ r.observed ≤ queried ∧
        r.activated = true ∧ t < r.deadline := by
  cases h : recoveredProtection planned intent accepted queried prior kickoff window active receipt with
  | none => simp [cancelPressAllowed, recoveredGate, h] at allowed
  | some d =>
    simp only [cancelPressAllowed, recoveredGate, h, Option.any, Bool.and_eq_true, decide_eq_true_eq] at allowed
    exact ⟨allowed.2.1, allowed.2.2, by omega,
      recovered_intent_limits planned intent accepted queried prior kickoff window
        (max wall (dispatched + elapsed)) d active receipt h (by omega)⟩

/-- `recorded` is the maximum durable timestamp over the execution's journal,
    not just its newest entry. Expiry is also latched for a tighter earlier hint. -/
def stornoAfterRejection (m : ExecMachine) (recorded now limit : Nat)
    (expiryRecorded : Bool) : Option ExecMachine :=
  execStep m (.beginStorno (!expiryRecorded && decide (recorded ≤ now ∧ now < limit)))

theorem recorded_expiry_never_reopens (m : ExecMachine) (recorded now limit : Nat)
    (expired : Bool) (phase : m.state = .leg2RejectedStornoNeeded)
    (closed : expired = true ∨ limit ≤ recorded ∨ now < recorded) :
    stornoAfterRejection m recorded now limit expired =
      some { m with state := .manualInterventionRequired } := by
  have deny : (!expired && decide (recorded ≤ now ∧ now < limit)) = false := by
    cases expired <;> simp_all <;> omega
  unfold stornoAfterRejection
  rw [deny]
  simp [execStep, phase]

/-- Even a fresh replacement quote cannot authorize a hedge after a recorded
    expiry. The rejection appends its time without erasing any previous time. -/
def hedgeAfterRecalc (m : ExecMachine) (recorded now limit : Nat) (otherChecks : Bool) :=
  execStep m (.beginLeg2Submit (otherChecks && decide (recorded ≤ now ∧ now < limit)))

theorem recorded_expiry_blocks_hedge_and_storno (m : ExecMachine)
    (recorded now limit later : Nat) (otherChecks : Bool)
    (phase : m.state = .leg2Recalc) (closed : limit ≤ recorded) :
    hedgeAfterRecalc m recorded now limit otherChecks =
      some { m with state := .leg2RejectedStornoNeeded } ∧
    (hedgeAfterRecalc m recorded now limit otherChecks).bind
      (fun r => stornoAfterRejection r (max recorded now) later limit false) =
      some { m with state := .manualInterventionRequired } := by
  have deny : decide (recorded ≤ now ∧ now < limit) = false := by simp; omega
  have blocked : hedgeAfterRecalc m recorded now limit otherChecks =
      some { m with state := .leg2RejectedStornoNeeded } := by
    simp [hedgeAfterRecalc, deny, execStep, phase]
  refine ⟨blocked, ?_⟩
  rw [blocked]
  exact recorded_expiry_never_reopens { m with state := .leg2RejectedStornoNeeded }
    (max recorded now) later limit false rfl (Or.inr (Or.inl (by omega)))

theorem rollback_blocks_first_submit (m : ExecMachine) (recorded now : Nat)
    (policy positive : Bool) (phase : m.state = .planned) (rollback : now < recorded) :
    execStep m (.beginLeg1Submit (policy && decide (recorded ≤ now)) positive) =
      some { m with state := .aborted } := by
  simp [execStep, phase, Nat.not_le.mpr rollback]

/-- On reload of a reconciled refusal, only the matching durable marker
    permits a clean abort or evaluation of a cancellation. -/
def finishReconciledRefusal (m : ExecMachine) (intent : Nat) (marker : Option Nat)
    (recorded now limit : Nat) (expired : Bool) : Option ExecMachine :=
  if marker = some intent then
    if m.state = .leg1Rejected then execStep m .abort
    else stornoAfterRejection m recorded now limit expired
  else if allowedTransition m.state .manualInterventionRequired then
    some { m with state := .manualInterventionRequired }
  else none

theorem unbound_refusal_manual_after_reload (m : ExecMachine) (intent : Nat) (marker : Option Nat)
    (recorded now limit : Nat) (expired : Bool)
    (phase : m.state = .leg1Rejected ∨ m.state = .leg2RejectedStornoNeeded)
    (missing : marker ≠ some intent) :
    finishReconciledRefusal m intent marker recorded now limit expired =
      some { m with state := .manualInterventionRequired } := by
  have allowed : allowedTransition m.state .manualInterventionRequired = true := by
    cases phase with
    | inl h => rw [h]; rfl
    | inr h => rw [h]; rfl
  unfold finishReconciledRefusal
  rw [if_neg missing, if_pos allowed]

/-- Caller refinement of `gatePassed`. It assumes the caller supplies the
    planned and fresh keys; `execStep` has no native IDs or recalc quote. -/
theorem hedge_identity_fail_closed (m : ExecMachine) (planned fresh : Option NativeSelection)
    (otherChecks : Bool) (phase : m.state = .leg2Recalc)
    (bad : planned = none ∨ planned ≠ fresh) :
    execStep m (.beginLeg2Submit (sameSelection planned fresh && otherChecks)) =
      some { m with state := .leg2RejectedStornoNeeded } := by
  cases planned <;> cases fresh <;> simp_all [execStep, sameSelection]

/-- The last LIVE price check has a strict 15-second boundary, requires a
    post-fill observation, and cannot override either account or protection. -/
def finalHedgeChecks (left right protectedNow : Bool) (accepted confirmed now kickoff : Nat) : Bool :=
  left && right && protectedNow &&
    decide (0 < accepted ∧ accepted ≤ confirmed ∧ confirmed ≤ now ∧ now < min (confirmed + 15) kickoff)

theorem final_hedge_prerequisites (left right protectedNow : Bool) (accepted confirmed now kickoff : Nat) :
    finalHedgeChecks left right protectedNow accepted confirmed now kickoff = true ↔
      left = true ∧ right = true ∧ protectedNow = true ∧ 0 < accepted ∧ accepted ≤ confirmed ∧
      confirmed ≤ now ∧ now - confirmed < 15 ∧ now < kickoff := by
  simp [finalHedgeChecks, and_assoc]
  omega

/-- Caller refinement of `gatePassed` at recalc. Here `m.leg1AcceptedAt` is the
    resolver input. The caller uses the later of that and submit for freshness
    (the Python journal records this later time). `execStep` alone does not
    derive the check, persist receipt fields or prove SQLite recovery. -/
theorem protected_hedge_intent (m m' : ExecMachine) (c : SkLegCandidate)
    (planned fresh : Option NativeSelection) (left right otherChecks : Bool)
    (submitted confirmed now kickoff w d : Nat) (receipt : Option Nat) (activation : Option Bool)
    (fixed : (skLiveCapability c.bookmaker).cancelWindowSec = some w)
    (resolved : resolveLeg1SubmitDeadline c m.leg1AcceptedAt receipt activation = some d)
    (phase : m.state = .leg2Recalc)
    (step : execStep m (.beginLeg2Submit (sameSelection planned fresh && otherChecks &&
      finalHedgeChecks left right
        (legCancelProtectionValidResolved c (max m.leg1AcceptedAt submitted) now d activation)
        (max m.leg1AcceptedAt submitted) confirmed now kickoff)) = some m')
    (intent : m'.state = .leg2Submitting) :
    (∃ k, planned = some k ∧ fresh = some k) ∧ left = true ∧ right = true ∧ otherChecks = true ∧
    m.leg1AcceptedAt ≤ confirmed ∧ submitted ≤ confirmed ∧ confirmed ≤ now ∧
    now - confirmed < 15 ∧ now < kickoff ∧ now < c.eventStartTs ∧
    activation = some true ∧ now < m.leg1AcceptedAt + w ∧
    (∀ p, c.ticketDeadlineTs = some p → now < p) ∧ (∀ r, receipt = some r → now < r) := by
  simp only [execStep, phase] at step
  split at step
  · rename_i checks
    simp only [Bool.and_eq_true, final_hedge_prerequisites] at checks
    have ⟨⟨same, other⟩, l, r, valid, _, observed, age, bound, start⟩ := checks
    have ⟨_, _, active, _, _, firstStart, hard, plan, received⟩ :=
      fixed_protection_limits c _ submitted now w d receipt activation fixed resolved valid
    refine ⟨?_, l, r, other, by omega, by omega, age, bound, start, firstStart, active, hard, plan, received⟩
    cases planned <;> cases fresh <;> simp_all [sameSelection]
  · cases step
    contradiction

/-- Pilot refinement of the final gate: the accepted first amount is fixed;
    a change since preparation cannot authorize another second-leg stake. -/
theorem pilot_hedge_stake_binding (m : ExecMachine) (prepared checked : Nat) (otherChecks : Bool)
    (phase : m.state = .leg2Recalc) :
    let gate := otherChecks && decide (m.leg1AcceptedCents = m.plannedLeg1Cents ∧
      0 < checked ∧ checked = m.leg2RecalcCents ∧ prepared = checked)
    execStep m (.beginLeg2Submit gate) =
      some { m with state := .leg2Submitting, leg2SubmitCount := m.leg2SubmitCount + 1 } ↔
      otherChecks = true ∧ m.leg1AcceptedCents = m.plannedLeg1Cents ∧
      0 < checked ∧ checked = m.leg2RecalcCents ∧ prepared = checked := by
  simp only [execStep, phase, Bool.and_eq_true, decide_eq_true_eq]
  split <;> simp_all
  · omega
  · assumption

/-- The supervised pilot supplies a manual-only reversal gate for Tipos
    (`is_dry_only_pair`). The generic `execStep` accepts a caller-supplied
    Boolean and does not impose this pilot policy on direct journal users. -/
theorem tipos_manual_reversal (m : ExecMachine) (windowOpen : Bool)
    (phase : m.state = .leg2RejectedStornoNeeded)
    (tip : m.leg1Book = .tipos ∨ m.leg2Book = .tipos) :
    let pilot := fun b : Bookmaker => b == .fortunaSK || b == .nikeSK
    execStep m (.beginStorno (windowOpen && pilot m.leg1Book && pilot m.leg2Book)) =
      some { m with state := .manualInterventionRequired } := by
  cases tip <;> simp_all [execStep]

/-- Both reconciliation and direct confirmation bind timing and amount to the
    accepted parent, including when either proof was stored before restart. -/
theorem storno_confirmed_refund_timing (m m' : ExecMachine) (ev : ExecEvent)
    (step : execStep m ev = some m') (done : m'.state = .stornoConfirmed) :
    ∃ cp lr, m'.cancelProof = some cp ∧ m'.ledgerRefund = some lr ∧
      cp.ticketId = m'.leg1TicketId ∧ lr.ticketId = m'.leg1TicketId ∧
      cp.cancelRef ≠ lr.ledgerEntryId ∧ lr.refundedCents = m'.leg1AcceptedCents ∧
      m'.leg1AcceptedAt ≤ cp.cancelledAt ∧ m'.leg1AcceptedAt ≤ lr.confirmedAt := by
  have ⟨_, cp, lr, hc, hl, vc, vl, distinct⟩ :=
    step_entering_stornoConfirmed_has_dual_proofs m m' ev step done
  simp only [validCancelProofFor, validLedgerRefundFor, Bool.and_eq_true, decide_eq_true_eq,
    and_assoc] at vc vl
  exact ⟨cp, lr, hc, hl, vc.1, vl.1, distinct, vl.2.2.2.2.1, vc.2.2.2.2.1, vl.2.2.2.2.2.2.1⟩

/-! Physical dispatch refinement (milliseconds). `execStep` authorizes an
    intent; this second transition consumes it. Native keys and approved cents
    travel together in execution order. The caller supplies the SQL/RPC proof,
    current account/STOP state and durable ledger veto. No DOM authenticity,
    transport delivery or storage durability is inferred from this model. -/

structure PressPlan where
  reservation : Nat
  policy : Nat
  first : NativeSelection
  second : NativeSelection
  firstIntent : Nat
  secondIntent : Nat
  firstCents : Nat
  secondCents : Nat
  deriving DecidableEq

/-- A unique explicit answer and independently observed terms for the pressed
    order. Overfill is a fact, even though it cannot authorize the next leg. -/
structure PressReceipt where
  order : PendingOrder
  second : Bool
  presses : Nat
  answer : ProviderAnswer
  terms : SubmissionTerms
  providerAt : Nat
  activated : Bool
  ticketUntil : Nat

def receiptBinds (p : PressPlan) (second : Bool) (r : PressReceipt) (now : Nat) : Bool :=
  decide (r.second = second ∧ r.presses = 1 ∧
    r.order.selection = some (if second then p.second else p.first) ∧
    r.answer.selection = r.order.selection ∧ r.answer.intent = r.order.intent ∧
    r.answer.kind = .fill ∧ r.answer.terms = some r.terms ∧
    0 < r.terms.ticket ∧ 0 < r.terms.cents ∧ 1 < r.terms.price ∧
    0 < r.order.submitted ∧ r.order.submitted ≤ r.terms.accepted ∧
    r.terms.accepted ≤ r.providerAt ∧ r.providerAt ≤ r.answer.observed ∧ r.answer.observed ≤ now ∧
    r.order.intent = (if second then p.secondIntent else p.firstIntent))

def observedFill (p : PressPlan) (second : Bool) (rows : List PressReceipt) (now : Nat) :
    Option (Nat × Bool) :=
  match rows with
  | [r] =>
    if receiptBinds p second r now then
      some (r.terms.cents, decide ((if second then p.secondCents else p.firstCents) < r.terms.cents))
    else none
  | _ => none

theorem physical_fill_bound_both_legs (p : PressPlan) (second : Bool)
    (rows : List PressReceipt) (now actual : Nat) (incident : Bool)
    (h : observedFill p second rows now = some (actual, incident)) :
    ∃ r, rows = [r] ∧ receiptBinds p second r now = true ∧
      r.answer.terms = some r.terms ∧ actual = r.terms.cents ∧
      incident = decide ((if second then p.secondCents else p.firstCents) < actual) := by
  cases rows with
  | nil => simp [observedFill] at h
  | cons r rest =>
    cases rest with
    | cons => simp [observedFill] at h
    | nil =>
      simp only [observedFill] at h
      split at h
      · rename_i bound
        have terms := bound
        simp only [receiptBinds, decide_eq_true_eq] at terms
        simp only [Option.some.injEq, Prod.mk.injEq] at h
        exact ⟨r, rfl, bound, terms.2.2.2.2.2.2.1, h.1.symm, by rw [← h.1]; exact h.2.symm⟩
      · contradiction

structure PressLimits where
  plan : Nat
  preparation : Nat
  priorStorno : Nat
  start1 : Nat
  start2 : Nat
  other : Nat  -- minimum of publication, prices, identity and other binding limits
  window : Nat
  reserve : Nat
  confirmed2 : Nat

def firstPressEnd (d : PressLimits) : Nat :=
  min d.plan (min d.preparation (min d.start1 (min d.start2 d.other)))

def protectionEnd (d : PressLimits) (r : PressReceipt) : Nat :=
  min d.plan (min d.preparation (min d.priorStorno
    (min r.ticketUntil (min (r.terms.accepted + d.window) d.start1))))

def secondPressEnd (d : PressLimits) (r : PressReceipt) : Nat :=
  min (protectionEnd d r - d.reserve) (min d.start2 (min (d.confirmed2 + 15000) d.other))

/-- Wall and local elapsed times at binding, authorization, return from proof
    and final dispatch. Each sample can only shorten the monotonic deadline. -/
structure PressSample where
  journalMax : Nat
  boundWall : Nat
  boundMono : Nat
  authWall : Nat
  authMono : Nat
  proofWall : Nat
  proofMono : Nat
  wall : Nat
  mono : Nat
  authorized : Bool
  stopped : Bool
  alreadyPressed : Bool
  generation : Nat
  resolved : Nat
  incident : Bool
  exposureKnown : Bool

def pressOpen (s : PressSample) (limit : Nat) : Bool :=
  decide (s.authorized = true ∧ s.stopped = false ∧ s.alreadyPressed = false ∧
    s.generation = s.resolved ∧ s.incident = false ∧ s.exposureKnown = true ∧
    (0 < s.journalMax ∧ s.journalMax ≤ s.boundWall) ∧ s.journalMax ≤ s.authWall ∧
    s.boundWall ≤ s.authWall ∧ s.authWall ≤ s.proofWall ∧ s.proofWall ≤ s.wall ∧
    s.boundMono ≤ s.authMono ∧ s.authMono ≤ s.proofMono ∧ s.proofMono ≤ s.mono ∧
    s.wall < limit ∧ s.mono < s.authMono + 500 ∧
    s.boundWall + (s.mono - s.boundMono) < limit ∧
    s.authWall + (s.mono - s.authMono) < limit ∧ s.proofWall + (s.mono - s.proofMono) < limit)

/-- Wall time catching up at authorization cannot repair a backdated binding. -/
theorem physical_binding_journal (s : PressSample) (limit : Nat)
    (h : pressOpen s limit = true) : s.journalMax ≤ s.boundWall := by
  simp only [pressOpen, decide_eq_true_eq] at h
  exact h.2.2.2.2.2.2.1.2

theorem physical_clock_and_stop (s : PressSample) (limit : Nat) (h : pressOpen s limit = true) :
    s.stopped = false ∧ s.alreadyPressed = false ∧ s.generation = s.resolved ∧
    s.incident = false ∧ s.exposureKnown = true ∧ s.journalMax ≤ s.wall ∧ s.wall < limit ∧
    s.mono < s.authMono + 500 ∧ s.boundWall + (s.mono - s.boundMono) < limit ∧
    s.authWall + (s.mono - s.authMono) < limit ∧ s.proofWall + (s.mono - s.proofMono) < limit := by
  simp only [pressOpen, decide_eq_true_eq] at h
  have ⟨_, stop, single, gen, inc, known, _, journal, _, auth, proof, _, _, _,
    wall, half, initial, started, checked⟩ := h
  exact ⟨stop, single, gen, inc, known, by omega, wall, half, initial, started, checked⟩

/-- A generic answer cannot mint Leg 1 protection. Only the single bound
    receipt with the actual journaled terms can enable a second press. -/
def pressLimit (m : ExecMachine) (p : PressPlan) (d : PressLimits)
    (rows : List PressReceipt) (now : Nat) : Option Nat :=
  match m.state, rows with
  | .leg1Submitting, [] => some (firstPressEnd d)
  | .leg2Submitting, [r] =>
    if receiptBinds p false r now = true ∧ r.activated = true ∧
       r.terms.ticket = m.leg1TicketId ∧ r.terms.accepted = m.leg1AcceptedAt ∧
       r.terms.cents = m.leg1AcceptedCents ∧ r.terms.cents = p.firstCents ∧
       p.secondCents = m.leg2RecalcCents ∧ 0 < d.window ∧ 0 < d.reserve ∧
       r.terms.accepted ≤ d.confirmed2 ∧ d.confirmed2 ≤ now then
      some (secondPressEnd d r)
    else none
  | _, _ => none

def physicalPress (m : ExecMachine) (planned fresh : PressPlan) (d : PressLimits)
    (rows : List PressReceipt) (s : PressSample) : Option PressSample :=
  if planned = fresh ∧ planned.firstCents = m.plannedLeg1Cents ∧
     0 < planned.firstCents ∧ 0 < planned.secondCents ∧
     (m.state = .leg2Submitting → d.confirmed2 ≤ s.boundWall) then
    match pressLimit m planned d rows s.wall with
    | some limit => if pressOpen s limit then some { s with alreadyPressed := true } else none
    | none => none
  else none

theorem physical_dispatch_once (m : ExecMachine) (p q : PressPlan) (d : PressLimits)
    (rows : List PressReceipt) (s t : PressSample)
    (h : physicalPress m p q d rows s = some t) :
    p = q ∧ p.firstCents = m.plannedLeg1Cents ∧ t.alreadyPressed = true ∧
    ∃ limit, pressLimit m p d rows s.wall = some limit ∧ pressOpen s limit = true := by
  unfold physicalPress at h
  split at h
  · rename_i bound
    cases hl : pressLimit m p d rows s.wall with
    | none => simp [hl] at h
    | some limit =>
      cases ho : pressOpen s limit with
      | false => simp [hl, ho] at h
      | true =>
        simp [hl, ho] at h
        subst t
        exact ⟨bound.1, bound.2.1, rfl, limit, by simp [hl], ho⟩
  · contradiction

theorem first_physical_press_bounds (m : ExecMachine) (p q : PressPlan) (d : PressLimits)
    (rows : List PressReceipt) (s t : PressSample) (phase : m.state = .leg1Submitting)
    (h : physicalPress m p q d rows s = some t) :
    s.wall < d.plan ∧ s.wall < d.preparation ∧ s.wall < d.start1 ∧
    s.wall < d.start2 ∧ s.wall < d.other := by
  have ⟨_, _, _, limit, found, clock⟩ := physical_dispatch_once m p q d rows s t h
  have timely := (physical_clock_and_stop s limit clock).2.2.2.2.2.2.1
  cases rows with
  | cons => simp [pressLimit, phase] at found
  | nil =>
    simp [pressLimit, phase, firstPressEnd] at found
    omega

theorem second_physical_press_bounds (m : ExecMachine) (p q : PressPlan) (d : PressLimits)
    (rows : List PressReceipt) (s t : PressSample) (phase : m.state = .leg2Submitting)
    (h : physicalPress m p q d rows s = some t) :
    ∃ r, rows = [r] ∧ receiptBinds p false r s.wall = true ∧ r.activated = true ∧
      r.terms.cents = m.leg1AcceptedCents ∧ r.terms.cents = p.firstCents ∧
      p.secondCents = m.leg2RecalcCents ∧ 0 < d.reserve ∧
      r.terms.accepted ≤ d.confirmed2 ∧ d.confirmed2 ≤ s.wall ∧
      s.wall + d.reserve < protectionEnd d r ∧ s.wall < d.start2 ∧
      s.wall < d.confirmed2 + 15000 ∧ s.wall < d.other := by
  have ⟨_, _, _, limit, found, clock⟩ := physical_dispatch_once m p q d rows s t h
  have timely := (physical_clock_and_stop s limit clock).2.2.2.2.2.2.1
  cases rows with
  | nil => simp [pressLimit, phase] at found
  | cons r rest =>
    cases rest with
    | cons => simp [pressLimit, phase] at found
    | nil =>
      simp only [pressLimit, phase] at found
      split at found
      · rename_i ok
        have ⟨bound, active, _, _, actual, full, hedge, _, reserve, fresh, seen⟩ := ok
        cases found
        unfold secondPressEnd at timely
        exact ⟨r, rfl, bound, active, actual, full, hedge, reserve, fresh, seen,
          by omega, by omega, by omega, by omega⟩
      · contradiction

/-- A bound excess moves the uncertain intent to manual handling on either
    leg. The amount is evidence; the receipt grants no new protection. -/
def externalEscalation (m : ExecMachine) (p : PressPlan) (second : Bool)
    (rows : List PressReceipt) (now : Nat) : Option (ExecMachine × Nat) :=
  if m.state = (if second then .leg2Uncertain else .leg1Uncertain) then
    match observedFill p second rows now with
    | some (actual, true) => some ({ m with state := .manualInterventionRequired }, actual)
    | _ => none
  else none

theorem external_escalation_exact_and_terminal (m t : ExecMachine) (p : PressPlan) (second : Bool)
    (rows : List PressReceipt) (now actual : Nat) (d : PressLimits) (s : PressSample)
    (h : externalEscalation m p second rows now = some (t, actual)) :
    observedFill p second rows now = some (actual, true) ∧
    t.state = .manualInterventionRequired ∧ physicalPress t p p d rows s = none := by
  unfold externalEscalation at h
  by_cases phase : m.state = (if second then .leg2Uncertain else .leg1Uncertain)
  · rw [if_pos phase] at h
    cases e : observedFill p second rows now with
    | none => simp [e] at h
    | some value =>
      cases value with
      | mk amount flag =>
        cases flag with
        | false => simp [e] at h
        | true =>
          simp only [e, Option.some.injEq, Prod.mk.injEq] at h
          rw [← h.1, ← h.2]
          simp [physicalPress, pressLimit]
  · rw [if_neg phase] at h
    contradiction

/-! ## 11. Pilot v2 Supplementary Proofs: Pre-Revalidation, 5s Reserve, One-Attempt Auth & DRY Isolation -/

/-- Revalidation status values observed at Lane A dispatch for `pilot_policy/v2`. -/
inductive V2RevalStatus where
  | detected
  | refreshing
  | estimated
  | confirmed
  | invalidated
  deriving Repr, DecidableEq

/-- Lane A candidate entering `pilot_policy/v2` before waiting for revalidation. -/
structure PilotV2Candidate where
  identityScore : Nat
  identityVerified : Bool
  revalStatus : V2RevalStatus
  hardConflict : Bool
  identityValidUntil : Option Nat
  start1 : Nat
  start2 : Nat
  quoteConfirmedAt : Option Nat
  profitBp : Nat
  leg1Book : SkBookmaker
  leg2Book : SkBookmaker
  deriving Repr, DecidableEq

/-- Pilot v2 admission predicate: identity score ≥ 60, no hard conflict, not invalidated,
    kickoff still strictly in the future, no quote-age gate (clock-ahead still blocked),
    profit ≥ 100 bp, distinct books, online-cancellable Leg 1. -/
def pilotV2CandidateAdmits (c : PilotV2Candidate) (now : Nat) : Bool :=
  decide (60 ≤ c.identityScore ∧ c.identityScore ≤ 100) &&
  !c.hardConflict &&
  (c.revalStatus != .invalidated) &&
  decide (now < c.start1 ∧ now < c.start2) &&
  (match c.identityValidUntil with | none => true | some u => decide (now < u)) &&
  (match c.quoteConfirmedAt with | none => true | some q => decide (q ≤ now)) &&
  decide (100 ≤ c.profitBp) &&
  (c.leg1Book != c.leg2Book) &&
  (skLiveCapability c.leg1Book).onlineCancelSupported

theorem pilotV2_admits_without_revalidation_witness :
    let base : PilotV2Candidate :=
      { identityScore := 60
        identityVerified := false
        revalStatus := .detected
        hardConflict := false
        identityValidUntil := none
        start1 := 1006
        start2 := 1006
        quoteConfirmedAt := none
        profitBp := 100
        leg1Book := .fortunaSK
        leg2Book := .nikeSK }
    pilotV2CandidateAdmits base 1000 = true ∧
    pilotV2CandidateAdmits { base with revalStatus := .refreshing, quoteConfirmedAt := some 1 } 1000 = true ∧
    pilotV2CandidateAdmits { base with identityScore := 59 } 1000 = false ∧
    pilotV2CandidateAdmits { base with revalStatus := .invalidated } 1000 = false ∧
    pilotV2CandidateAdmits { base with hardConflict := true } 1000 = false := by
  decide

theorem pilotV2_score_ge_60_and_no_conflict (c : PilotV2Candidate) (now : Nat)
    (h : pilotV2CandidateAdmits c now = true) :
    60 ≤ c.identityScore ∧ c.identityScore ≤ 100 ∧ c.hardConflict = false ∧
    c.revalStatus ≠ .invalidated ∧ now < c.start1 ∧ now < c.start2 ∧
    (∀ u, c.identityValidUntil = some u → now < u) ∧
    100 ≤ c.profitBp ∧ c.leg1Book ≠ .synottip ∧ c.leg1Book ≠ c.leg2Book := by
  unfold pilotV2CandidateAdmits at h
  simp only [Bool.and_eq_true, Bool.not_eq_true', decide_eq_true_eq, bne_iff_ne] at h
  have ⟨⟨⟨⟨⟨⟨⟨⟨hscore, hconf⟩, hrev⟩, hst⟩, hid⟩, _⟩, hprof⟩, hdiff⟩, hcap⟩ := h
  refine ⟨hscore.1, hscore.2, hconf, hrev, hst.1, hst.2, ?_, hprof, ?_, hdiff⟩
  · intro u hu
    rw [hu] at hid
    exact of_decide_eq_true hid
  · intro hsyn
    rw [hsyn] at hcap
    cases hcap

theorem pilotV2_no_quote_age_but_kickoff_and_clock_ahead_apply
    (c : PilotV2Candidate) (now q : Nat) (hq : q ≤ now) :
    pilotV2CandidateAdmits { c with quoteConfirmedAt := none } now =
      pilotV2CandidateAdmits { c with quoteConfirmedAt := some q } now ∧
    (c.start1 ≤ now ∨ c.start2 ≤ now ∨
      (∃ qf, c.quoteConfirmedAt = some qf ∧ now < qf) →
      pilotV2CandidateAdmits c now = false) := by
  constructor
  · simp [pilotV2CandidateAdmits, hq]
  · intro hbad
    unfold pilotV2CandidateAdmits
    cases hbad with
    | inl hs1 =>
      have hn : ¬ (now < c.start1) := by omega
      simp [hn]
    | inr hrest =>
      cases hrest with
      | inl hs2 =>
        have hn : ¬ (now < c.start2) := by omega
        simp [hn]
      | inr hfwd =>
        cases hfwd with
        | intro qf hqpair =>
          have hn : ¬ (qf ≤ now) := by omega
          simp [hqpair.1, hn]

/-! ### 11b. Pilot v2 Deadlines, 5s Storno Reserve & Removal of 15s Post-Fill Age Cap -/

def pilotV2StornoReserveMs : Nat := 5000
def pilotV2StornoReserveSec : Nat := 5

def optMin (a : Nat) : Option Nat → Nat
  | none => a
  | some x => min a x

/-- Binding limits for Pilot v2 press deadlines (milliseconds).
    `optPublication`, `optPrice`, `optIdentity` are optional; `plan`, `prep`,
    `start1`, `start2`, `grantExpiry` and `reserve ≥ 5000` are mandatory.
    There is intentionally NO `confirmed2 + 15000` limit. -/
structure PilotV2PressLimits where
  plan : Nat
  prep : Nat
  priorStorno : Nat
  start1 : Nat
  start2 : Nat
  grantExpiry : Nat
  window : Nat
  reserve : Nat
  confirmed2 : Nat
  optPublication : Option Nat
  optPrice : Option Nat
  optIdentity : Option Nat
  deriving Repr, DecidableEq

def pilotV2ExternalEnd (d : PilotV2PressLimits) : Nat :=
  optMin (optMin (optMin d.grantExpiry d.optPublication) d.optPrice) d.optIdentity

def pilotV2FirstPressEnd (d : PilotV2PressLimits) : Option Nat :=
  if pilotV2StornoReserveMs ≤ d.reserve then
    some (min (min d.plan (min d.prep d.start1) - d.reserve)
              (min d.start2 (pilotV2ExternalEnd d)))
  else none

def pilotV2ProtectionEnd (d : PilotV2PressLimits) (r : PressReceipt) : Nat :=
  min d.plan (min d.prep (min d.priorStorno
    (min r.ticketUntil (min (r.terms.accepted + d.window) d.start1))))

def pilotV2SecondPressEnd (d : PilotV2PressLimits) (r : PressReceipt) : Option Nat :=
  if pilotV2StornoReserveMs ≤ d.reserve then
    some (min (pilotV2ProtectionEnd d r - d.reserve)
              (min d.start2 (pilotV2ExternalEnd d)))
  else none

def pilotV2HedgeChecks (planned fresh : Option NativeSelection)
    (priceUnchanged stornoActivated otherChecks : Bool)
    (recorded accepted confirmed2 now start1 start2 d1 marginSec : Nat) : Bool :=
  sameSelection planned fresh && priceUnchanged && stornoActivated && otherChecks &&
  decide (0 < accepted ∧ accepted ≤ confirmed2 ∧ confirmed2 ≤ now ∧
    recorded ≤ now ∧ now < start1 ∧ now < start2 ∧
    now + max marginSec pilotV2StornoReserveSec < d1)

private theorem optMin_le_left (a : Nat) (b : Option Nat) : optMin a b ≤ a := by
  cases b with
  | none => exact Nat.le_refl a
  | some x => simp [optMin]; omega

private theorem optMin_le_some (a x : Nat) : optMin a (some x) ≤ x := by
  simp [optMin]; omega

theorem pilotV2_first_press_enforces_kickoff_and_5s_reserve
    (d : PilotV2PressLimits) (lim now : Nat)
    (hend : pilotV2FirstPressEnd d = some lim) (hnow : now < lim) :
    5000 ≤ d.reserve ∧
    now + 5000 < d.plan ∧ now + 5000 < d.prep ∧ now + 5000 < d.start1 ∧
    now < d.start2 ∧ now < d.grantExpiry ∧
    (∀ u, d.optIdentity = some u → now < u) := by
  unfold pilotV2FirstPressEnd at hend
  split at hend
  · rename_i hres
    simp only [Option.some.injEq] at hend
    subst lim
    have hext_g : pilotV2ExternalEnd d ≤ d.grantExpiry := by
      unfold pilotV2ExternalEnd
      have h1 := optMin_le_left (optMin (optMin d.grantExpiry d.optPublication) d.optPrice) d.optIdentity
      have h2 := optMin_le_left (optMin d.grantExpiry d.optPublication) d.optPrice
      have h3 := optMin_le_left d.grantExpiry d.optPublication
      omega
    have hext_id : ∀ u, d.optIdentity = some u → pilotV2ExternalEnd d ≤ u := by
      intro u hu
      unfold pilotV2ExternalEnd
      rw [hu]
      exact optMin_le_some _ u
    have hr_val : d.reserve ≥ 5000 := hres
    refine ⟨hr_val, by omega, by omega, by omega, by omega, by omega, ?_⟩
    intro u hu
    have hle := hext_id u hu
    omega
  · cases hend

theorem pilotV2_second_press_no_15s_enforces_reread_kickoff_5s_reserve
    (d : PilotV2PressLimits) (r : PressReceipt) (planned fresh : Option NativeSelection)
    (priceUnchanged otherChecks : Bool) (recorded now margin lim : Nat)
    (hend : pilotV2SecondPressEnd d r = some lim) (hnow : now < lim)
    (hchk : pilotV2HedgeChecks planned fresh priceUnchanged r.activated otherChecks
      recorded r.terms.accepted d.confirmed2 now d.start1 d.start2
      (pilotV2ProtectionEnd d r) margin = true) :
    r.terms.accepted ≤ d.confirmed2 ∧ d.confirmed2 ≤ now ∧ recorded ≤ now ∧
    priceUnchanged = true ∧ (∃ k, planned = some k ∧ fresh = some k) ∧
    r.activated = true ∧
    now + 5000 < pilotV2ProtectionEnd d r ∧
    now + 5000 < d.start1 ∧ now + 5000 < r.ticketUntil ∧
    now + 5000 < r.terms.accepted + d.window ∧
    now < d.start2 ∧ now < d.grantExpiry := by
  unfold pilotV2SecondPressEnd at hend
  split at hend
  · rename_i hres
    simp only [Option.some.injEq] at hend
    subst lim
    have hext_g : pilotV2ExternalEnd d ≤ d.grantExpiry := by
      unfold pilotV2ExternalEnd
      have h1 := optMin_le_left (optMin (optMin d.grantExpiry d.optPublication) d.optPrice) d.optIdentity
      have h2 := optMin_le_left (optMin d.grantExpiry d.optPublication) d.optPrice
      have h3 := optMin_le_left d.grantExpiry d.optPublication
      omega
    simp only [pilotV2HedgeChecks, Bool.and_eq_true, decide_eq_true_eq,
      submit_selection_exact] at hchk
    have ⟨⟨⟨⟨⟨k, hp, hf⟩, hprice⟩, hact⟩, _⟩, _, hacc_le, hconf_le, hrec_le, _, _, _⟩ := hchk
    have hr_val : d.reserve ≥ 5000 := hres
    have h1 : now < pilotV2ProtectionEnd d r - d.reserve := Nat.lt_of_lt_of_le hnow (Nat.min_le_left _ _)
    have h2 : now < min d.start2 (pilotV2ExternalEnd d) := Nat.lt_of_lt_of_le hnow (Nat.min_le_right _ _)
    have hnow_s2 : now < d.start2 := Nat.lt_of_lt_of_le h2 (Nat.min_le_left _ _)
    have hnow_ext : now < pilotV2ExternalEnd d := Nat.lt_of_lt_of_le h2 (Nat.min_le_right _ _)
    have hnow_g : now < d.grantExpiry := Nat.lt_of_lt_of_le hnow_ext hext_g
    have hnow_prot : now + 5000 < pilotV2ProtectionEnd d r := by omega
    have hp_tk : pilotV2ProtectionEnd d r ≤ r.ticketUntil :=
      Nat.le_trans (Nat.min_le_right _ _)
        (Nat.le_trans (Nat.min_le_right _ _)
          (Nat.le_trans (Nat.min_le_right _ _) (Nat.min_le_left _ _)))
    have hp_win : pilotV2ProtectionEnd d r ≤ r.terms.accepted + d.window :=
      Nat.le_trans (Nat.min_le_right _ _)
        (Nat.le_trans (Nat.min_le_right _ _)
          (Nat.le_trans (Nat.min_le_right _ _)
            (Nat.le_trans (Nat.min_le_right _ _) (Nat.min_le_left _ _))))
    have hp_s1 : pilotV2ProtectionEnd d r ≤ d.start1 :=
      Nat.le_trans (Nat.min_le_right _ _)
        (Nat.le_trans (Nat.min_le_right _ _)
          (Nat.le_trans (Nat.min_le_right _ _)
            (Nat.le_trans (Nat.min_le_right _ _) (Nat.min_le_right _ _))))
    exact ⟨hacc_le, hconf_le, hrec_le, hprice, ⟨k, hp, hf⟩, hact,
      hnow_prot, Nat.lt_of_lt_of_le hnow_prot hp_s1,
      Nat.lt_of_lt_of_le hnow_prot hp_tk, Nat.lt_of_lt_of_le hnow_prot hp_win,
      hnow_s2, hnow_g⟩
  · cases hend

theorem pilotV2_no_15s_cap_but_reread_and_reserve_witness :
    let key : NativeSelection := ⟨.fortunaSK, 1, 1, 1, 1⟩
    let r : PressReceipt :=
      { order := ⟨1, some key, 100000⟩
        second := false
        presses := 1
        answer := ⟨.fill, 1, some key, 100000, some ⟨7, 100000, 1200, 210⟩⟩
        terms := ⟨7, 100000, 1200, 210⟩
        providerAt := 100000
        activated := true
        ticketUntil := 260000 }
    let d : PilotV2PressLimits :=
      { plan := 300000
        prep := 290000
        priorStorno := 250000
        start1 := 300000
        start2 := 300000
        grantExpiry := 300000
        window := 600000
        reserve := 5000
        confirmed2 := 105000
        optPublication := none
        optPrice := none
        optIdentity := none }
    pilotV2SecondPressEnd d r = some 245000 ∧
    130000 < 245000 ∧
    pilotV2HedgeChecks (some key) (some key) true true true 129 100 105 130 300 300 250 0 = true ∧
    finalHedgeChecks true true true 100 105 130 300 = false ∧
    pilotV2HedgeChecks (some key) (some key) true true true 129 100 99 130 300 300 250 0 = false ∧
    pilotV2HedgeChecks (some key) (some key) false true true 129 100 105 130 300 300 250 0 = false ∧
    pilotV2HedgeChecks (some key) (some key) true true true 129 100 105 130 300 130 250 0 = false ∧
    pilotV2HedgeChecks (some key) (some key) true true true 129 100 105 130 300 300 135 0 = false ∧
    130 < 135 := by
  refine ⟨rfl, by decide, ?_, ?_, ?_, ?_, ?_, ?_, by decide⟩ <;>
    (simp [pilotV2HedgeChecks, sameSelection, finalHedgeChecks, pilotV2StornoReserveSec]; try decide)

/-! ### 11c. Pilot v2 One-Attempt Authorization, DRY Isolation & Broker Preflight Gate -/

inductive PilotPolicyVer where
  | legacyV1
  | pilotV2
  deriving Repr, DecidableEq

inductive PlanSchema where
  | unversionedV1
  | versionedV2
  deriving Repr, DecidableEq

structure PilotV2AuthGrant where
  attemptId : Nat
  oppHash : Nat
  binding : Nat
  leg1Cents : Nat
  leg2Cents : Nat
  costCents : Nat
  issuedAt : Nat
  expiresAt : Nat
  start1 : Nat
  start2 : Nat
  optIdentityUntil : Option Nat
  score : Nat
  hardConflict : Bool
  netRoiOk : Bool
  deriving Repr, DecidableEq

def authorizePilotV2Grant (mode : PilotOpMode) (envLive allowUnverified : Bool)
    (ver : PilotPolicyVer) (schema : PlanSchema) (g : PilotV2AuthGrant)
    (now tariffExp : Nat) : Option PilotV2AuthGrant :=
  if mode == .live && envLive && !allowUnverified &&
      ver == .pilotV2 && schema == .versionedV2 &&
      decide (60 ≤ g.score ∧ g.score ≤ 100) && !g.hardConflict && g.netRoiOk &&
      decide (100 ≤ g.leg1Cents ∧ g.leg1Cents ≤ 2400 ∧
        100 ≤ g.leg2Cents ∧ g.leg2Cents ≤ 2400 ∧
        g.leg1Cents + g.leg2Cents + g.costCents ≤ 2500 ∧
        g.issuedAt ≤ now ∧ now < g.expiresAt ∧
        g.expiresAt ≤ min (g.issuedAt + 120)
          (min tariffExp (optMin (min g.start1 g.start2) g.optIdentityUntil))) then
    some g
  else none

def legacyMicroAcceptsSchema (schema : PlanSchema) : Bool :=
  schema == .unversionedV1

def pilotV2AcceptsSchema (schema : PlanSchema) : Bool :=
  schema == .versionedV2

/-- Effective permission for this request. A committed owner expires at the drain
deadline. Neither the owner nor the automatic guard can override emergency STOP. -/
def pilotV2GuardAllows (running emergency isStart : Bool) (owner : Option Nat) (req : Nat) : Bool :=
  !emergency && (running || (!isStart && decide (owner = some req)))

theorem pilotV2_guard_stopped_iff_committed_continuation
    (emergency isStart : Bool) (owner : Option Nat) (req : Nat) :
    pilotV2GuardAllows false emergency isStart owner req = true ↔
      emergency = false ∧ isStart = false ∧ owner = some req := by
  simp [pilotV2GuardAllows]

theorem pilotV2_emergency_blocks_even_committed
    (running isStart : Bool) (owner : Option Nat) (req : Nat) :
    pilotV2GuardAllows running true isStart owner req = false := by
  simp [pilotV2GuardAllows]

structure PilotV2BrokerGate where
  attemptId : Nat
  closed : Bool
  halted : Bool
  guardClear : Bool  -- pilotV2GuardAllows for the current request
  firstFilled : Bool
  activeGrant : Option PilotV2AuthGrant
  deriving Repr, DecidableEq

/-- Single broker preflight check. Any refusal permanently closes the gate for this attempt. -/
def pilotV2BrokerStep (gate : PilotV2BrokerGate) (mode : PilotOpMode)
    (envLive allowUnverified : Bool) (reqAttemptId reqBinding : Nat)
    (isSubmit isLeg2 claimCurrent pricesNetOk routeClear safetyClear : Bool)
    (now : Nat) : PilotV2BrokerGate × Bool :=
  let deny : PilotV2BrokerGate × Bool := ({ gate with closed := true }, false)
  if gate.closed || gate.halted || !gate.guardClear || !safetyClear ||
      mode != .live || !envLive || allowUnverified || !routeClear || !pricesNetOk then
    deny
  else
    match gate.activeGrant with
    | none => deny
    | some g =>
        let idOk :=
          match g.optIdentityUntil with
          | none => true
          | some u => decide (now < u)
        let grantOk :=
          decide (g.attemptId = gate.attemptId ∧ reqAttemptId = g.attemptId ∧
            reqBinding = g.binding ∧ g.issuedAt ≤ now ∧ now < g.expiresAt ∧
            now < g.start1 ∧ now < g.start2) && idOk
        if !grantOk then deny
        else if isSubmit && ((isLeg2 != gate.firstFilled) || !claimCurrent) then deny
        else (gate, true)

theorem pilotV2_dry_never_authorizes_or_submits
    (gate : PilotV2BrokerGate) (mode : PilotOpMode) (envLive allowUnverified : Bool)
    (ver : PilotPolicyVer) (schema : PlanSchema) (g : PilotV2AuthGrant)
    (reqAid reqBind tariffExp now : Nat)
    (isLeg2 claimCur pricesOk routeOk safetyOk : Bool)
    (hbad : mode ≠ .live ∨ envLive = false ∨ allowUnverified = true) :
    authorizePilotV2Grant mode envLive allowUnverified ver schema g now tariffExp = none ∧
    (pilotV2BrokerStep gate mode envLive allowUnverified reqAid reqBind
      true isLeg2 claimCur pricesOk routeOk safetyOk now).2 = false := by
  cases hbad with
  | inl hm =>
    cases mode <;> simp_all [authorizePilotV2Grant, pilotV2BrokerStep]
  | inr hrest =>
    cases hrest with
    | inl he =>
      subst he
      simp [authorizePilotV2Grant, pilotV2BrokerStep]
    | inr ha =>
      subst ha
      simp [authorizePilotV2Grant, pilotV2BrokerStep]

theorem pilotV2_v1_v2_schemas_disjoint (sc : PlanSchema) :
    ¬ (legacyMicroAcceptsSchema sc = true ∧ pilotV2AcceptsSchema sc = true) := by
  cases sc <;> decide

theorem pilotV2_refusal_permanently_closes_gate
    (gate : PilotV2BrokerGate) (mode : PilotOpMode) (envLive allowUnverified : Bool)
    (reqAid reqBind now : Nat)
    (isSubmit isLeg2 claimCur pricesOk routeOk safetyOk : Bool) :
    ((pilotV2BrokerStep gate mode envLive allowUnverified reqAid reqBind
        isSubmit isLeg2 claimCur pricesOk routeOk safetyOk now).2 = false →
      (pilotV2BrokerStep gate mode envLive allowUnverified reqAid reqBind
        isSubmit isLeg2 claimCur pricesOk routeOk safetyOk now).1.closed = true) ∧
    (gate.closed = true →
      pilotV2BrokerStep gate mode envLive allowUnverified reqAid reqBind
        isSubmit isLeg2 claimCur pricesOk routeOk safetyOk now =
      ({ gate with closed := true }, false)) := by
  constructor
  · intro hfail
    unfold pilotV2BrokerStep at hfail ⊢
    dsimp only at hfail ⊢
    split
    · rfl
    · cases hgr : gate.activeGrant with
      | none => rfl
      | some g =>
        simp only [hgr] at hfail ⊢
        split
        · rfl
        · split
          · rfl
          · rename_i h1 h2 h3
            simp only [if_neg h1, if_neg h2, if_neg h3] at hfail
            cases hfail
  · intro hcl
    simp [pilotV2BrokerStep, hcl]

theorem pilotV2_submit_requires_exact_bound_grant_and_claim
    (gate : PilotV2BrokerGate) (mode : PilotOpMode) (envLive allowUnverified : Bool)
    (reqAid reqBind now : Nat)
    (isLeg2 claimCur pricesOk routeOk safetyOk : Bool)
    (hok : (pilotV2BrokerStep gate mode envLive allowUnverified reqAid reqBind
      true isLeg2 claimCur pricesOk routeOk safetyOk now).2 = true) :
    mode = .live ∧ envLive = true ∧ allowUnverified = false ∧
    gate.halted = false ∧ gate.guardClear = true ∧
    claimCur = true ∧ pricesOk = true ∧ routeOk = true ∧ safetyOk = true ∧
    isLeg2 = gate.firstFilled ∧
    ∃ g, gate.activeGrant = some g ∧ g.attemptId = gate.attemptId ∧
      reqAid = g.attemptId ∧ reqBind = g.binding ∧
      g.issuedAt ≤ now ∧ now < g.expiresAt ∧ now < g.start1 ∧ now < g.start2 ∧
      (∀ u, g.optIdentityUntil = some u → now < u) := by
  unfold pilotV2BrokerStep at hok
  dsimp only at hok
  split at hok
  · cases hok
  · rename_i hok_pre
    have hcl : gate.closed = false := by
      cases h : gate.closed <;> simp_all
    have hh : gate.halted = false := by
      cases h : gate.halted <;> simp_all
    have hg : gate.guardClear = true := by
      cases h : gate.guardClear <;> simp_all
    have hs : safetyOk = true := by
      cases h : safetyOk <;> simp_all
    have hm : mode = .live := by
      cases mode <;> simp_all
    have he : envLive = true := by
      cases h : envLive <;> simp_all
    have ha : allowUnverified = false := by
      cases h : allowUnverified <;> simp_all
    have hr : routeOk = true := by
      cases h : routeOk <;> simp_all
    have hp : pricesOk = true := by
      cases h : pricesOk <;> simp_all
    cases hgr : gate.activeGrant with
    | none => simp [hgr] at hok
    | some g =>
      simp only [hgr] at hok
      split at hok
      · cases hok
      · rename_i hgrant_not_false
        split at hok
        · cases hok
        · rename_i hsub_not_true
          have hgrant_ok :
              (decide (g.attemptId = gate.attemptId ∧ reqAid = g.attemptId ∧
                reqBind = g.binding ∧ g.issuedAt ≤ now ∧ now < g.expiresAt ∧
                now < g.start1 ∧ now < g.start2) &&
              (match g.optIdentityUntil with | none => true | some u => decide (now < u))) = true := by
            cases hgo : (decide (g.attemptId = gate.attemptId ∧ reqAid = g.attemptId ∧
                reqBind = g.binding ∧ g.issuedAt ≤ now ∧ now < g.expiresAt ∧
                now < g.start1 ∧ now < g.start2) &&
              (match g.optIdentityUntil with | none => true | some u => decide (now < u))) <;>
              simp_all
          have ⟨hleg_eq, hcl_eq⟩ : isLeg2 = gate.firstFilled ∧ claimCur = true := by
            cases h1 : isLeg2 <;> cases h2 : gate.firstFilled <;> cases h3 : claimCur <;>
              simp_all
          simp only [Bool.and_eq_true, decide_eq_true_eq] at hgrant_ok
          have ⟨⟨hgaid, hraid, hrb, hiss, hexp, hs1, hs2⟩, hidu⟩ := hgrant_ok
          refine ⟨hm, he, ha, hh, hg, hcl_eq, hp, hr, hs,
            hleg_eq, g, rfl, hgaid, hraid, hrb, hiss, hexp, hs1, hs2, ?_⟩
          intro u hu
          rw [hu] at hidu
          exact of_decide_eq_true hidu

theorem pilotV2_halt_or_guard_loss_blocks_submit
    (gate : PilotV2BrokerGate) (mode : PilotOpMode) (envLive allowUnverified : Bool)
    (reqAid reqBind now : Nat)
    (isSubmit isLeg2 claimCur pricesOk routeOk safetyOk : Bool)
    (hbad : gate.halted = true ∨ gate.guardClear = false ∨ safetyOk = false) :
    pilotV2BrokerStep gate mode envLive allowUnverified reqAid reqBind
      isSubmit isLeg2 claimCur pricesOk routeOk safetyOk now =
    ({ gate with closed := true }, false) := by
  cases hbad with
  | inl hh => simp [pilotV2BrokerStep, hh]
  | inr hrest =>
    cases hrest with
    | inl hg => simp [pilotV2BrokerStep, hg]
    | inr hs => simp [pilotV2BrokerStep, hs]

theorem pilotV2_automatic_stop_preserves_owner_preflight
    (gate : PilotV2BrokerGate) (mode : PilotOpMode) (envLive allowUnverified : Bool)
    (reqBind now : Nat) (isSubmit isLeg2 claimCur pricesOk routeOk safetyOk : Bool) :
    pilotV2BrokerStep {gate with
      guardClear := pilotV2GuardAllows false false false (some gate.attemptId) gate.attemptId}
      mode envLive allowUnverified gate.attemptId reqBind
      isSubmit isLeg2 claimCur pricesOk routeOk safetyOk now =
    pilotV2BrokerStep {gate with guardClear := true} mode envLive allowUnverified gate.attemptId reqBind
      isSubmit isLeg2 claimCur pricesOk routeOk safetyOk now := by
  simp [pilotV2GuardAllows]

end Surebet.ExecutionStateMachine

/-! ## Axiom Verification (`#print axioms` for every public theorem) -/

#print axioms Surebet.ExecutionStateMachine.state_machine_cardinality
#print axioms Surebet.ExecutionStateMachine.physical_fill_bound_both_legs
#print axioms Surebet.ExecutionStateMachine.external_escalation_exact_and_terminal
#print axioms Surebet.ExecutionStateMachine.physical_binding_journal
#print axioms Surebet.ExecutionStateMachine.physical_clock_and_stop
#print axioms Surebet.ExecutionStateMachine.physical_dispatch_once
#print axioms Surebet.ExecutionStateMachine.first_physical_press_bounds
#print axioms Surebet.ExecutionStateMachine.second_physical_press_bounds
#print axioms Surebet.ExecutionStateMachine.fill_activation_requires_evidence
#print axioms Surebet.ExecutionStateMachine.conditional_no_ticket_limit
#print axioms Surebet.ExecutionStateMachine.submit_selection_exact
#print axioms Surebet.ExecutionStateMachine.wrong_submit_receipt_manual
#print axioms Surebet.ExecutionStateMachine.fill_requires_consistent_intent
#print axioms Surebet.ExecutionStateMachine.direct_refusal_requires_single_bound_answer
#print axioms Surebet.ExecutionStateMachine.multiple_receipts_manual
#print axioms Surebet.ExecutionStateMachine.reconciled_hedge_requires_bound_fill
#print axioms Surebet.ExecutionStateMachine.reconciled_rejection_requires_bound_refusal
#print axioms Surebet.ExecutionStateMachine.recorded_expiry_never_reopens
#print axioms Surebet.ExecutionStateMachine.recorded_expiry_blocks_hedge_and_storno
#print axioms Surebet.ExecutionStateMachine.rollback_blocks_first_submit
#print axioms Surebet.ExecutionStateMachine.unbound_refusal_manual_after_reload
#print axioms Surebet.ExecutionStateMachine.recovered_intent_limits
#print axioms Surebet.ExecutionStateMachine.missing_protection_no_intents
#print axioms Surebet.ExecutionStateMachine.recovered_step_requires_receipt
#print axioms Surebet.ExecutionStateMachine.recovered_cancel_press_limits
#print axioms Surebet.ExecutionStateMachine.tipos_plan_exact
#print axioms Surebet.ExecutionStateMachine.tipos_expired_order_mismatch
#print axioms Surebet.ExecutionStateMachine.fixed_protection_limits
#print axioms Surebet.ExecutionStateMachine.live_fill_limits_leg2
#print axioms Surebet.ExecutionStateMachine.tipos_at_sixty
#print axioms Surebet.ExecutionStateMachine.hedge_identity_fail_closed
#print axioms Surebet.ExecutionStateMachine.final_hedge_prerequisites
#print axioms Surebet.ExecutionStateMachine.protected_hedge_intent
#print axioms Surebet.ExecutionStateMachine.pilot_hedge_stake_binding
#print axioms Surebet.ExecutionStateMachine.tipos_manual_reversal
#print axioms Surebet.ExecutionStateMachine.storno_confirmed_refund_timing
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
#print axioms Surebet.ExecutionStateMachine.skLiveCapability_contract_exact
#print axioms Surebet.ExecutionStateMachine.skLiveCapability_synottip_only_non_cancellable
#print axioms Surebet.ExecutionStateMachine.skLiveCapability_unlocked_subset_cancellable
#print axioms Surebet.ExecutionStateMachine.planLiveLegs_never_synottip_leg1
#print axioms Surebet.ExecutionStateMachine.planLiveLegs_synottip_always_leg2
#print axioms Surebet.ExecutionStateMachine.planLiveLegs_rejects_unprotected_or_expired
#print axioms Surebet.ExecutionStateMachine.liveTwoLeg_reachable_witness_hedged
#print axioms Surebet.ExecutionStateMachine.liveTwoLeg_trace_never_non_cancellable_leg1
#print axioms Surebet.ExecutionStateMachine.liveTwoLeg_expired_protection_blocks_submit
#print axioms Surebet.ExecutionStateMachine.dryRun_unverified_override_witness
#print axioms Surebet.ExecutionStateMachine.live_verified_opportunity_witness
#print axioms Surebet.ExecutionStateMachine.live_mode_rejects_unverified_identity
#print axioms Surebet.ExecutionStateMachine.live_mode_rejects_unverified_settlement
#print axioms Surebet.ExecutionStateMachine.phaseB_live_env_rejects_unverified_any_mode
#print axioms Surebet.ExecutionStateMachine.live_or_env_independent_of_allowUnverifiedPilot
#print axioms Surebet.ExecutionStateMachine.hard_identity_conflict_rejected_all_modes
#print axioms Surebet.ExecutionStateMachine.live_isolation_trace_never_accepts_unverified
#print axioms Surebet.ExecutionStateMachine.clear_owned_single_leg_witness_dry_and_live
#print axioms Surebet.ExecutionStateMachine.clear_never_deletes_foreign_leg
#print axioms Surebet.ExecutionStateMachine.clear_never_deletes_ambiguous_leg
#print axioms Surebet.ExecutionStateMachine.clear_unproven_leaves_betslip_intact_and_quarantines
#print axioms Surebet.ExecutionStateMachine.clear_multi_leg_never_deletes_any_leg
#print axioms Surebet.ExecutionStateMachine.live_clear_rejects_durable_dry_mark
#print axioms Surebet.ExecutionStateMachine.clear_trace_preserves_all_foreign_and_ambiguous_legs
#print axioms Surebet.ExecutionStateMachine.prepareComplete_preserves_earliest_deadline
#print axioms Surebet.ExecutionStateMachine.beginLiveLeg2_rechecks_leg1_protection
#print axioms Surebet.ExecutionStateMachine.beginLiveLeg2_uses_fixed_acceptance_anchor
#print axioms Surebet.ExecutionStateMachine.beginLiveLeg2_uses_resolved_fixed_window_deadline
#print axioms Surebet.ExecutionStateMachine.beginLiveLeg2_separates_resolver_and_final_acceptance
#print axioms Surebet.ExecutionStateMachine.beginLiveLeg2_uses_submit_deadline
#print axioms Surebet.ExecutionStateMachine.resolveLeg1StornoDeadline_models_conditional_activation
#print axioms Surebet.ExecutionStateMachine.confirmLeg1_applies_submit_activation
#print axioms Surebet.ExecutionStateMachine.durable_dry_mark_requires_other_attempt
#print axioms Surebet.ExecutionStateMachine.off_halted_remain_rejected
#print axioms Surebet.ExecutionStateMachine.pilotV2_admits_without_revalidation_witness
#print axioms Surebet.ExecutionStateMachine.pilotV2_score_ge_60_and_no_conflict
#print axioms Surebet.ExecutionStateMachine.pilotV2_no_quote_age_but_kickoff_and_clock_ahead_apply
#print axioms Surebet.ExecutionStateMachine.pilotV2_first_press_enforces_kickoff_and_5s_reserve
#print axioms Surebet.ExecutionStateMachine.pilotV2_second_press_no_15s_enforces_reread_kickoff_5s_reserve
#print axioms Surebet.ExecutionStateMachine.pilotV2_no_15s_cap_but_reread_and_reserve_witness
#print axioms Surebet.ExecutionStateMachine.pilotV2_dry_never_authorizes_or_submits
#print axioms Surebet.ExecutionStateMachine.pilotV2_v1_v2_schemas_disjoint
#print axioms Surebet.ExecutionStateMachine.pilotV2_refusal_permanently_closes_gate
#print axioms Surebet.ExecutionStateMachine.pilotV2_submit_requires_exact_bound_grant_and_claim
#print axioms Surebet.ExecutionStateMachine.pilotV2_halt_or_guard_loss_blocks_submit
#print axioms Surebet.ExecutionStateMachine.pilotV2_guard_stopped_iff_committed_continuation
#print axioms Surebet.ExecutionStateMachine.pilotV2_emergency_blocks_even_committed
#print axioms Surebet.ExecutionStateMachine.pilotV2_automatic_stop_preserves_owner_preflight
