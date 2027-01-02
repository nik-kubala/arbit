/-
  LedgerInvariants.lean
  =====================
  Self-contained Lean 4 formal verification of BetTracker Financial Ledger
  Invariants (Domain 4):
    1. Exact conservation of funds & stake conservation (single-step + trace induction
       + exact reversal algebra for `correct` / storno).
    2. Transition idempotency (command `request_id` log + document-reference replay
       for `cash` / `adjust` / `accept` / `credit`).
    3. Daily limit & daily cap enforcement (including active in-flight holds across
       concurrent operations, partial fills, rejections, voids, and midnight rollover).
    4. Refund, uncertain-state, per-ticket, and non-negative available balance safety.
    5. Same-direction match exposure symmetry & consistency (swapped home/away
       orientation, paired 2-way/3-way arb non-self-blocking, multi-leg same-book
       conflict detection, double-chance `12` unknown classification).

  Pure Lean 4 core (`Init` only — ZERO Mathlib imports, ZERO `sorry`, ZERO custom
  axioms). Monetary values are exact integer minor units (`Int`, e.g. EUR cents).

  Code correspondence (relative to repository root):
    - `surebet/inspector/redesign/bettracker_accounts.py`  (cash, adjust, reconcile, limits)
    - `surebet/inspector/redesign/bettracker_receipts.py`  (accept, reject, unknown, decision, credit, reopen, correct)
    - `surebet/inspector/redesign/bettracker_policy.py`    (daily_limit, daily_cap, active holds, direction, same_event)
    - `surebet/inspector/redesign/bettracker_guided.py`    (risk, _overlap, _quote, _reserve, _step)
    - `surebet/inspector/redesign/bettracker_journal.py`   (balances, verify, Transaction, derive)
    - `surebet/inspector/redesign/bettracker_recovery.py`  (recover, revoke, stop/resume, close)
    - `surebet/inspector/redesign/bettracker_store.py`     (Ledger.apply, BetStore v1)
    - `surebet/inspector/bettracker.py`                    (Coordinator._prove pre-allocator)
-/

namespace Surebet.LedgerInvariants

/-! ## 1. Account Ledger State Machine & Conservation of Funds -/

/-- Exact integer minor-unit accounting state of one BetTracker v2 account
    (mirrors the effective entry sums in `bettracker_accounts._sums` and
    `bettracker_journal.balances`). -/
structure AccountLedger where
  cash : Int
  held : Int
  openCost : Int
  turnover : Int
  settledCost : Int
  realizedPnl : Int
  opening : Int
  deposits : Int
  withdrawals : Int
  adjustments : Int
  reopenDebits : Int
  deriving Repr, DecidableEq

/-- Available (free) balance: `cash - held` (`bettracker_accounts.py:300`). -/
def AccountLedger.available (s : AccountLedger) : Int :=
  s.cash - s.held

/-- Total account capital: `cash + open_cost` (`bettracker_guided.py:89`,
    `bettracker_reports.py:381`). -/
def AccountLedger.capital (s : AccountLedger) : Int :=
  s.cash + s.openCost

/-- Initial state immediately after the mandatory `opening` cash entry. -/
def AccountLedger.init (openAmt : Int) : AccountLedger where
  cash := openAmt
  held := 0
  openCost := 0
  turnover := 0
  settledCost := 0
  realizedPnl := 0
  opening := openAmt
  deposits := 0
  withdrawals := 0
  adjustments := 0
  reopenDebits := 0

/-- **Capital Conservation Invariant**:
    `available + held + open_cost = opening + deposits - withdrawals + adjustments + realized_pnl - reopen_debits`.
    (Since `available = cash - held`, this equivalently states `cash + open_cost = ...`.) -/
def AccountLedger.capitalConserved (s : AccountLedger) : Prop :=
  s.available + s.held + s.openCost =
    s.opening + s.deposits - s.withdrawals + s.adjustments + s.realizedPnl - s.reopenDebits

/-- **Stake Conservation Invariant** (non-settled-basis ledger):
    `open_cost + settled_cost = turnover`. -/
def AccountLedger.stakeConserved (s : AccountLedger) : Prop :=
  s.openCost + s.settledCost = s.turnover

/-- **Non-Negativity Invariants** (`bettracker_journal.balances`, lines 36-45). -/
def AccountLedger.nonNegBalances (s : AccountLedger) : Prop :=
  0 ≤ s.held ∧ 0 ≤ s.openCost ∧ 0 ≤ s.settledCost ∧ 0 ≤ s.turnover ∧ 0 ≤ s.reopenDebits

/-- Combined account accounting invariant. -/
def AccountLedger.valid (s : AccountLedger) : Prop :=
  s.capitalConserved ∧ s.stakeConserved ∧ s.nonNegBalances

/-- Atomic BetTracker v2 financial ledger transitions. -/
inductive LedgerAction where
  | deposit (amount : Int)
  | withdraw (amount : Int)
  | adjust (diff : Int)
  | reserve (amount : Int)
  | accept (holdReleased accepted : Int)
  | reject (holdReleased : Int)
  | notSubmitted (holdReleased : Int)
  | markUnknown (holdDelta : Int)
  | credit (cost gross fee : Int)
  | settleLoss (cost : Int)
  | fullReopenCredit (cost gross fee : Int)
  | fullReopenLoss (cost : Int)
  | partialReopenDebit (debit : Int)
  | resolvePartialReopen (prevDebit cost gross fee : Int)
  | noOp
  deriving Repr, DecidableEq

/-- Transition preconditions enforced by `bettracker_accounts`, `bettracker_guided`,
    and `bettracker_receipts`. -/
def ActionValid (s : AccountLedger) : LedgerAction → Prop
  | .deposit amount => 0 < amount
  | .withdraw amount => 0 < amount
  | .adjust diff => diff ≠ 0
  | .reserve amount => 0 < amount
  | .accept holdReleased accepted =>
      0 ≤ holdReleased ∧ holdReleased ≤ s.held ∧ 0 < accepted
  | .reject holdReleased =>
      0 ≤ holdReleased ∧ holdReleased ≤ s.held
  | .notSubmitted holdReleased =>
      0 ≤ holdReleased ∧ holdReleased ≤ s.held
  | .markUnknown holdDelta => 0 ≤ holdDelta
  | .credit cost gross fee =>
      0 < cost ∧ cost ≤ s.openCost ∧ 0 ≤ fee ∧ fee ≤ gross
  | .settleLoss cost =>
      0 < cost ∧ cost ≤ s.openCost
  | .fullReopenCredit cost gross fee =>
      0 < cost ∧ cost ≤ s.settledCost ∧ 0 ≤ fee ∧ fee ≤ gross
  | .fullReopenLoss cost =>
      0 < cost ∧ cost ≤ s.settledCost
  | .partialReopenDebit debit => 0 ≤ debit
  | .resolvePartialReopen prevDebit cost gross fee =>
      0 ≤ prevDebit ∧ prevDebit ≤ s.reopenDebits ∧
      0 < cost ∧ cost ≤ s.settledCost ∧ 0 ≤ fee ∧ fee ≤ gross
  | .noOp => True

/-- Single-step ledger transition semantics matching `bettracker_accounts.py`,
    `bettracker_guided.py`, and `bettracker_receipts.py`. -/
def step (s : AccountLedger) : LedgerAction → AccountLedger
  | .deposit amount =>
      { s with cash := s.cash + amount, deposits := s.deposits + amount }
  | .withdraw amount =>
      { s with cash := s.cash - amount, withdrawals := s.withdrawals + amount }
  | .adjust diff =>
      { s with cash := s.cash + diff, adjustments := s.adjustments + diff }
  | .reserve amount =>
      { s with held := s.held + amount }
  | .accept holdReleased accepted =>
      { s with
        cash := s.cash - accepted
        held := s.held - holdReleased
        openCost := s.openCost + accepted
        turnover := s.turnover + accepted }
  | .reject holdReleased =>
      { s with held := s.held - holdReleased }
  | .notSubmitted holdReleased =>
      { s with held := s.held - holdReleased }
  | .markUnknown holdDelta =>
      { s with held := s.held + holdDelta }
  | .credit cost gross fee =>
      { s with
        cash := s.cash + (gross - fee)
        openCost := s.openCost - cost
        settledCost := s.settledCost + cost
        realizedPnl := s.realizedPnl + (gross - fee - cost) }
  | .settleLoss cost =>
      { s with
        openCost := s.openCost - cost
        settledCost := s.settledCost + cost
        realizedPnl := s.realizedPnl - cost }
  | .fullReopenCredit cost gross fee =>
      { s with
        cash := s.cash - (gross - fee)
        openCost := s.openCost + cost
        settledCost := s.settledCost - cost
        realizedPnl := s.realizedPnl - (gross - fee - cost) }
  | .fullReopenLoss cost =>
      { s with
        openCost := s.openCost + cost
        settledCost := s.settledCost - cost
        realizedPnl := s.realizedPnl + cost }
  | .partialReopenDebit debit =>
      { s with
        cash := s.cash - debit
        reopenDebits := s.reopenDebits + debit }
  | .resolvePartialReopen prevDebit cost gross fee =>
      { s with
        cash := s.cash + prevDebit - (gross - fee)
        openCost := s.openCost + cost
        settledCost := s.settledCost - cost
        realizedPnl := s.realizedPnl - (gross - fee - cost)
        reopenDebits := s.reopenDebits - prevDebit }
  | .noOp => s

/-- Multi-step execution of a sequence of ledger actions. -/
def runTrace (s : AccountLedger) : List LedgerAction → AccountLedger
  | [] => s
  | a :: rest => runTrace (step s a) rest

/-- Inductive predicate witnessing that every action in a trace satisfies its
    precondition in the state at which it executes. -/
inductive ValidTrace : AccountLedger → List LedgerAction → Prop where
  | nil (s : AccountLedger) : ValidTrace s []
  | cons (s : AccountLedger) (a : LedgerAction) (rest : List LedgerAction)
      (ha : ActionValid s a) (hrest : ValidTrace (step s a) rest) :
      ValidTrace s (a :: rest)

theorem init_valid (openAmt : Int) : (AccountLedger.init openAmt).valid := by
  unfold AccountLedger.valid AccountLedger.capitalConserved AccountLedger.stakeConserved
    AccountLedger.nonNegBalances AccountLedger.available AccountLedger.init
  dsimp only
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_, ?_⟩ <;> omega

theorem step_preserves_capitalConserved (s : AccountLedger) (a : LedgerAction)
    (hcons : s.capitalConserved) : (step s a).capitalConserved := by
  unfold AccountLedger.capitalConserved AccountLedger.available at hcons ⊢
  cases a <;> dsimp only [step] <;> omega

theorem step_preserves_stakeConserved (s : AccountLedger) (a : LedgerAction)
    (hstake : s.stakeConserved) : (step s a).stakeConserved := by
  unfold AccountLedger.stakeConserved at hstake ⊢
  cases a <;> dsimp only [step] <;> omega

theorem step_preserves_nonNegBalances (s : AccountLedger) (a : LedgerAction)
    (hvalid : ActionValid s a) (hnn : s.nonNegBalances) :
    (step s a).nonNegBalances := by
  unfold AccountLedger.nonNegBalances at hnn ⊢
  cases a <;> dsimp only [ActionValid, step] at hvalid ⊢ <;>
    refine ⟨?_, ?_, ?_, ?_, ?_⟩ <;> omega

theorem step_preserves_valid (s : AccountLedger) (a : LedgerAction)
    (hvalid : ActionValid s a) (hs : s.valid) : (step s a).valid := by
  exact ⟨step_preserves_capitalConserved s a hs.1,
         step_preserves_stakeConserved s a hs.2.1,
         step_preserves_nonNegBalances s a hvalid hs.2.2⟩

/-- **Multi-step Conservation Theorem** (by structural induction on `ValidTrace`):
    starting from any valid ledger state, EVERY finite sequence of valid BetTracker
    transitions strictly preserves capital conservation, stake conservation, and
    non-negative balance invariants. -/
theorem trace_preserves_valid (s : AccountLedger) (actions : List LedgerAction)
    (hs : s.valid) (htrace : ValidTrace s actions) :
    (runTrace s actions).valid := by
  induction htrace with
  | nil s0 =>
    exact hs
  | cons s0 a rest ha _ ih =>
    exact ih (step_preserves_valid s0 a ha hs)

theorem init_trace_preserves_valid (openAmt : Int) (actions : List LedgerAction)
    (htrace : ValidTrace (AccountLedger.init openAmt) actions) :
    (runTrace (AccountLedger.init openAmt) actions).valid :=
  trace_preserves_valid (AccountLedger.init openAmt) actions (init_valid openAmt) htrace

/-- Exact additive entry delta modeling `entries` rows and `bettracker_receipts._reversal_event`
    (lines 1176-1189). -/
structure EntryDelta where
  cash : Int
  held : Int
  openCost : Int
  turnover : Int
  settledCost : Int
  realizedPnl : Int
  deposits : Int
  withdrawals : Int
  adjustments : Int
  reopenDebits : Int
  deriving Repr, DecidableEq

def applyDelta (s : AccountLedger) (d : EntryDelta) : AccountLedger where
  cash := s.cash + d.cash
  held := s.held + d.held
  openCost := s.openCost + d.openCost
  turnover := s.turnover + d.turnover
  settledCost := s.settledCost + d.settledCost
  realizedPnl := s.realizedPnl + d.realizedPnl
  opening := s.opening
  deposits := s.deposits + d.deposits
  withdrawals := s.withdrawals + d.withdrawals
  adjustments := s.adjustments + d.adjustments
  reopenDebits := s.reopenDebits + d.reopenDebits

def negateDelta (d : EntryDelta) : EntryDelta where
  cash := -d.cash
  held := -d.held
  openCost := -d.openCost
  turnover := -d.turnover
  settledCost := -d.settledCost
  realizedPnl := -d.realizedPnl
  deposits := -d.deposits
  withdrawals := -d.withdrawals
  adjustments := -d.adjustments
  reopenDebits := -d.reopenDebits

/-- **Exact Reversal Inverse Theorem** (`_reversal_event` in `bettracker_receipts.py:1176`):
    applying an entry delta and then its negated `correction_reversal` restores the
    exact prior `AccountLedger` state with zero residual drift in every column. -/
theorem reverse_entry_exact_inverse (s : AccountLedger) (d : EntryDelta) :
    applyDelta (applyDelta s d) (negateDelta d) = s := by
  cases s
  cases d
  simp only [applyDelta, negateDelta, AccountLedger.mk.injEq]
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_, trivial, ?_, ?_, ?_, ?_⟩ <;> omega

/-- **Correction Replacement Equivalence**: reversing `dOld` and applying `dNew`
    yields the exact same ledger state as having applied `dNew` directly. -/
theorem correct_replaces_cleanly (s : AccountLedger) (dOld dNew : EntryDelta) :
    applyDelta (applyDelta (applyDelta s dOld) (negateDelta dOld)) dNew =
      applyDelta s dNew := by
  rw [reverse_entry_exact_inverse]

/-! ## 2. Transition Idempotency (Command Key & Document Reference) -/

/-- Decidable key membership check over command `request_id` log
    (mirrors `bettracker_views.replay` and `Ledger.apply`). -/
def hasKey (k : Nat) : List Nat → Bool
  | [] => false
  | x :: xs => if x = k then true else hasKey k xs

theorem hasKey_cons_self (k : Nat) (xs : List Nat) : hasKey k (k :: xs) = true := by
  simp [hasKey]

theorem hasKey_cons_of_true (k x : Nat) (xs : List Nat) (h : hasKey k xs = true) :
    hasKey k (x :: xs) = true := by
  simp only [hasKey]
  split
  · rfl
  · exact h

/-- Document-reference table `(reference_id, fact_fingerprint)` mirroring the
    `payments(account, reference)` and `tickets(account, external_id)` idempotency
    guards in `bettracker_accounts.py` (`_cash`, `_adjust`) and `bettracker_receipts.py`
    (`_action_accept`, `_action_credit`). -/
def lookupDocRef (ref : Nat) : List (Nat × Int) → Option Int
  | [] => none
  | (r, fp) :: rest => if r = ref then some fp else lookupDocRef ref rest

theorem lookupDocRef_cons_self (ref : Nat) (fp : Int) (rest : List (Nat × Int)) :
    lookupDocRef ref ((ref, fp) :: rest) = some fp := by
  simp [lookupDocRef]

/-- State combining financial ledger, committed command keys, and document references. -/
structure IdempLedger where
  ledger : AccountLedger
  seenKeys : List Nat
  seenDocs : List (Nat × Int)
  deriving Repr, DecidableEq

/-- Command-level idempotent application (`Ledger.apply` + `replay`).
    Any replay with an already-committed `key` is a strict no-op regardless of
    whether the payload is identical (`duplicate=True`) or mutated (`idempotency_conflict`). -/
def applyIdempotent (st : IdempLedger) (key : Nat) (a : LedgerAction) : IdempLedger :=
  if hasKey key st.seenKeys = true then
    st
  else
    { st with
      ledger := step st.ledger a
      seenKeys := key :: st.seenKeys }

/-- Repeat `applyIdempotent` `n` additional times with the same key. -/
def replayN (n : Nat) (st : IdempLedger) (key : Nat) (a : LedgerAction) : IdempLedger :=
  match n with
  | 0 => st
  | k + 1 => replayN k (applyIdempotent st key a) key a

theorem applyIdempotent_replay_unchanged (st : IdempLedger) (key : Nat) (a : LedgerAction)
    (hseen : hasKey key st.seenKeys = true) :
    applyIdempotent st key a = st := by
  simp [applyIdempotent, hseen]

theorem applyIdempotent_hasKey_after (st : IdempLedger) (key : Nat) (a : LedgerAction) :
    hasKey key (applyIdempotent st key a).seenKeys = true := by
  unfold applyIdempotent
  split
  · rename_i h
    exact h
  · exact hasKey_cons_self key st.seenKeys

/-- **Command Idempotency Theorem**: executing `(key, a1)` followed by ANY replay
    `(key, a2)` (same or mutated payload) produces a state strictly identical to
    executing `(key, a1)` once. -/
theorem applyIdempotent_twice (st : IdempLedger) (key : Nat) (a1 a2 : LedgerAction) :
    applyIdempotent (applyIdempotent st key a1) key a2 = applyIdempotent st key a1 := by
  exact applyIdempotent_replay_unchanged (applyIdempotent st key a1) key a2
    (applyIdempotent_hasKey_after st key a1)

/-- **k-Fold Replay Idempotency Theorem** (by induction on `n`):
    replaying a committed command any finite number `n` of times leaves state unchanged. -/
theorem applyIdempotent_replayN (n : Nat) (st : IdempLedger) (key : Nat) (a : LedgerAction)
    (hseen : hasKey key st.seenKeys = true) :
    replayN n st key a = st := by
  induction n with
  | zero => rfl
  | succ k ih =>
    simp only [replayN]
    rw [applyIdempotent_replay_unchanged st key a hseen]
    exact ih

theorem applyIdempotent_preserves_valid (st : IdempLedger) (key : Nat) (a : LedgerAction)
    (hvalid : ActionValid st.ledger a) (hs : st.ledger.valid) :
    (applyIdempotent st key a).ledger.valid := by
  unfold applyIdempotent
  split
  · exact hs
  · exact step_preserves_valid st.ledger a hvalid hs

/-- Outcome of document-reference deduplication (independent of `request_id`). -/
inductive DocResult where
  | applied
  | duplicate
  | conflict
  deriving Repr, DecidableEq

/-- Document-level idempotency wrapper (`_cash`, `_adjust`, `_action_accept`, `_action_credit`):
    checks `(account, reference)` BEFORE mutating state or rejecting an already-resolved review. -/
def applyByDocRef (st : IdempLedger) (docRef : Nat) (fp : Int) (a : LedgerAction) :
    IdempLedger × DocResult :=
  match lookupDocRef docRef st.seenDocs with
  | some oldFp =>
      if oldFp = fp then (st, .duplicate) else (st, .conflict)
  | none =>
      ({ st with
         ledger := step st.ledger a
         seenDocs := (docRef, fp) :: st.seenDocs }, .applied)

theorem applyByDocRef_same_unchanged (st : IdempLedger) (docRef : Nat) (fp : Int) (a : LedgerAction)
    (h : lookupDocRef docRef st.seenDocs = some fp) :
    applyByDocRef st docRef fp a = (st, .duplicate) := by
  simp [applyByDocRef, h]

theorem applyByDocRef_conflict_unchanged (st : IdempLedger) (docRef : Nat) (fp1 fp2 : Int)
    (a : LedgerAction) (h : lookupDocRef docRef st.seenDocs = some fp1) (hne : fp1 ≠ fp2) :
    applyByDocRef st docRef fp2 a = (st, .conflict) := by
  simp [applyByDocRef, h, hne]

theorem applyByDocRef_twice_same (st : IdempLedger) (docRef : Nat) (fp : Int) (a : LedgerAction)
    (hfresh : lookupDocRef docRef st.seenDocs = none) :
    let st1 := (applyByDocRef st docRef fp a).1
    applyByDocRef st1 docRef fp a = (st1, .duplicate) := by
  dsimp only
  have h1 : (applyByDocRef st docRef fp a).1 =
      { st with ledger := step st.ledger a, seenDocs := (docRef, fp) :: st.seenDocs } := by
    simp [applyByDocRef, hfresh]
  rw [h1]
  exact applyByDocRef_same_unchanged _ docRef fp a (lookupDocRef_cons_self docRef fp st.seenDocs)

theorem applyByDocRef_twice_mutated (st : IdempLedger) (docRef : Nat) (fp1 fp2 : Int)
    (a1 a2 : LedgerAction) (hfresh : lookupDocRef docRef st.seenDocs = none) (hne : fp1 ≠ fp2) :
    let st1 := (applyByDocRef st docRef fp1 a1).1
    applyByDocRef st1 docRef fp2 a2 = (st1, .conflict) := by
  dsimp only
  have h1 : (applyByDocRef st docRef fp1 a1).1 =
      { st with ledger := step st.ledger a1, seenDocs := (docRef, fp1) :: st.seenDocs } := by
    simp [applyByDocRef, hfresh]
  rw [h1]
  exact applyByDocRef_conflict_unchanged _ docRef fp1 fp2 a2
    (lookupDocRef_cons_self docRef fp1 st.seenDocs) hne

/-! ## 3. Daily Limit & Daily Cap Enforcement (with In-Flight Holds) -/

/-- Execution policy limits in exact EUR cents (`execution_policy.py`, `bettracker_policy.py`). -/
structure DailyPolicy where
  dailyLimit : Int
  dailyCap : Int
  legLimit : Int
  totalStakeCap : Int
  deriving Repr, DecidableEq

/-- Effective daily usage state combining today's accepted tickets/turnover AND
    currently active in-flight holds across all open operations. -/
structure DailyState where
  acceptedCount : Int
  acceptedTurnover : Int
  activeHeldCount : Int
  activeHeldCents : Int
  deriving Repr, DecidableEq

def DailyState.init : DailyState where
  acceptedCount := 0
  acceptedTurnover := 0
  activeHeldCount := 0
  activeHeldCents := 0

/-- Core daily cap safety invariant: realized today + active in-flight holds never
    exceed `dailyLimit` or `dailyCap`. -/
def DailyState.withinCaps (p : DailyPolicy) (d : DailyState) : Prop :=
  0 ≤ d.acceptedCount ∧ 0 ≤ d.acceptedTurnover ∧
  0 ≤ d.activeHeldCount ∧ 0 ≤ d.activeHeldCents ∧
  d.acceptedCount + d.activeHeldCount ≤ p.dailyLimit ∧
  d.acceptedTurnover + d.activeHeldCents ≤ p.dailyCap

/-- Prospective daily policy check (`bettracker_policy.policy_check` + `_active_other_holds`). -/
def dailyProspectiveAllowed (p : DailyPolicy) (d : DailyState)
    (remCount remCents : Int) : Prop :=
  0 ≤ remCount ∧ 0 ≤ remCents ∧
  d.acceptedCount + d.activeHeldCount + remCount ≤ p.dailyLimit ∧
  d.acceptedTurnover + d.activeHeldCents + remCents ≤ p.dailyCap

/-- Operations affecting daily cap accounting across all concurrent operations. -/
inductive DailyOp where
  | reserveOp (legCount stakeSum : Int)
  | acceptLeg (plannedHeld actualAccepted : Int)
  | releaseHold (plannedHeld : Int)
  | voidAccepted
  | midnightRollover
  deriving Repr, DecidableEq

def DailyOpValid (p : DailyPolicy) (d : DailyState) : DailyOp → Prop
  | .reserveOp legCount stakeSum =>
      0 < legCount ∧ 0 < stakeSum ∧ dailyProspectiveAllowed p d legCount stakeSum
  | .acceptLeg plannedHeld actualAccepted =>
      1 ≤ d.activeHeldCount ∧ 0 < actualAccepted ∧
      actualAccepted ≤ plannedHeld ∧ plannedHeld ≤ d.activeHeldCents
  | .releaseHold plannedHeld =>
      1 ≤ d.activeHeldCount ∧ 0 ≤ plannedHeld ∧ plannedHeld ≤ d.activeHeldCents
  | .voidAccepted => True
  | .midnightRollover => True

def dailyStep (d : DailyState) : DailyOp → DailyState
  | .reserveOp legCount stakeSum =>
      { d with
        activeHeldCount := d.activeHeldCount + legCount
        activeHeldCents := d.activeHeldCents + stakeSum }
  | .acceptLeg plannedHeld actualAccepted =>
      { d with
        acceptedCount := d.acceptedCount + 1
        acceptedTurnover := d.acceptedTurnover + actualAccepted
        activeHeldCount := d.activeHeldCount - 1
        activeHeldCents := d.activeHeldCents - plannedHeld }
  | .releaseHold plannedHeld =>
      { d with
        activeHeldCount := d.activeHeldCount - 1
        activeHeldCents := d.activeHeldCents - plannedHeld }
  | .voidAccepted => d
  | .midnightRollover =>
      { d with
        acceptedCount := 0
        acceptedTurnover := 0 }

def runDailyTrace (d : DailyState) : List DailyOp → DailyState
  | [] => d
  | op :: rest => runDailyTrace (dailyStep d op) rest

inductive ValidDailyTrace (p : DailyPolicy) : DailyState → List DailyOp → Prop where
  | nil (d : DailyState) : ValidDailyTrace p d []
  | cons (d : DailyState) (op : DailyOp) (rest : List DailyOp)
      (hop : DailyOpValid p d op) (hrest : ValidDailyTrace p (dailyStep d op) rest) :
      ValidDailyTrace p d (op :: rest)

theorem daily_init_withinCaps (p : DailyPolicy) (hl : 0 ≤ p.dailyLimit) (hc : 0 ≤ p.dailyCap) :
    DailyState.init.withinCaps p := by
  unfold DailyState.withinCaps DailyState.init
  dsimp only
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_⟩ <;> omega

theorem daily_step_preserves_withinCaps (p : DailyPolicy) (d : DailyState) (op : DailyOp)
    (hd : d.withinCaps p) (hop : DailyOpValid p d op) :
    (dailyStep d op).withinCaps p := by
  unfold DailyState.withinCaps at hd ⊢
  cases op <;> dsimp only [DailyOpValid, dailyProspectiveAllowed, dailyStep] at hop ⊢ <;>
    refine ⟨?_, ?_, ?_, ?_, ?_, ?_⟩ <;> omega

/-- **Multi-Step Daily Cap Enforcement Theorem** (trace induction):
    across ANY interleaving of multi-leg reservations, full or partial fills
    (`actualAccepted ≤ plannedHeld`), rejections/releases, voids, and midnight
    rollovers, both `acceptedCount + activeHeldCount ≤ dailyLimit` and
    `acceptedTurnover + activeHeldCents ≤ dailyCap` hold at every step. -/
theorem daily_trace_preserves_withinCaps (p : DailyPolicy) (d : DailyState) (ops : List DailyOp)
    (hd : d.withinCaps p) (htrace : ValidDailyTrace p d ops) :
    (runDailyTrace d ops).withinCaps p := by
  induction htrace with
  | nil d0 => exact hd
  | cons d0 op rest hop _ ih =>
    exact ih (daily_step_preserves_withinCaps p d0 op hd hop)

theorem daily_accepted_never_exceeds_limit (p : DailyPolicy) (d : DailyState)
    (hd : d.withinCaps p) : d.acceptedCount ≤ p.dailyLimit := by
  unfold DailyState.withinCaps at hd
  omega

theorem daily_turnover_never_exceeds_cap (p : DailyPolicy) (d : DailyState)
    (hd : d.withinCaps p) : d.acceptedTurnover ≤ p.dailyCap := by
  unfold DailyState.withinCaps at hd
  omega

/-- **Exact Cap Boundary Sharpness**: exact cap `turnover + held + rem = dailyCap`
    is allowed; `dailyCap + 1` is strictly rejected. -/
theorem daily_cap_boundary_exact (p : DailyPolicy) (d : DailyState)
    (remCount remCents : Int)
    (hcnt : 0 ≤ remCount ∧ d.acceptedCount + d.activeHeldCount + remCount ≤ p.dailyLimit)
    (hrem : 0 ≤ remCents)
    (hexact : d.acceptedTurnover + d.activeHeldCents + remCents = p.dailyCap) :
    dailyProspectiveAllowed p d remCount remCents ∧
    ¬ dailyProspectiveAllowed p d remCount (remCents + 1) := by
  unfold dailyProspectiveAllowed
  constructor
  · refine ⟨?_, ?_, ?_, ?_⟩ <;> omega
  · intro h
    omega

/-- **Exact Ticket-Limit Boundary Sharpness**: exact limit is allowed; `+1` ticket
    is strictly rejected. -/
theorem daily_limit_boundary_exact (p : DailyPolicy) (d : DailyState)
    (remCount remCents : Int)
    (hrem : 0 ≤ remCount)
    (hcap : 0 ≤ remCents ∧ d.acceptedTurnover + d.activeHeldCents + remCents ≤ p.dailyCap)
    (hexact : d.acceptedCount + d.activeHeldCount + remCount = p.dailyLimit) :
    dailyProspectiveAllowed p d remCount remCents ∧
    ¬ dailyProspectiveAllowed p d (remCount + 1) remCents := by
  unfold dailyProspectiveAllowed
  constructor
  · refine ⟨?_, ?_, ?_, ?_⟩ <;> omega
  · intro h
    omega

/-- **Concurrent In-Flight Holds Block Bypass**: if another open operation already
    holds the full `dailyCap` (or full `dailyLimit`), a second prospective operation
    with any positive stake (or leg count) is strictly rejected. -/
theorem daily_concurrent_holds_cannot_bypass (p : DailyPolicy) (d : DailyState)
    (remCount remCents : Int) (hd : d.withinCaps p) :
    (d.activeHeldCents = p.dailyCap ∧ 0 < remCents →
      ¬ dailyProspectiveAllowed p d remCount remCents) ∧
    (d.activeHeldCount = p.dailyLimit ∧ 0 < remCount →
      ¬ dailyProspectiveAllowed p d remCount remCents) := by
  unfold DailyState.withinCaps at hd
  unfold dailyProspectiveAllowed
  constructor
  · intro ⟨hfull, hpos⟩ hall
    omega
  · intro ⟨hfull, hpos⟩ hall
    omega

/-- **Midnight Continuation No-Double-Count Theorem**:
    when Leg 0 (`s0`) was accepted on Day 1 and Leg 1 (`s1`) continues on Day 2
    alongside Day-2 external turnover `extTurn`, after `midnightRollover` only
    `extTurn + s1 ≤ dailyCap` is needed on Day 2 — even if `s0 + extTurn + s1 > dailyCap`. -/
theorem midnight_continuation_no_double_count (p : DailyPolicy) (s0 s1 extTurn : Int)
    (hs0 : 0 < s0) (hs1 : 0 < s1) (hext : 0 ≤ extTurn)
    (hlim : 2 ≤ p.dailyLimit)
    (hday2 : extTurn + s1 ≤ p.dailyCap) :
    let dDay1 : DailyState := ⟨1, s0, 0, 0⟩
    let dDay2Base := dailyStep dDay1 .midnightRollover
    let dDay2Ext : DailyState := { dDay2Base with acceptedCount := 1, acceptedTurnover := extTurn }
    dailyProspectiveAllowed p dDay2Ext 1 s1 := by
  have _ := hs0
  have _ := hext
  dsimp only [dailyStep, dailyProspectiveAllowed]
  refine ⟨?_, ?_, ?_, ?_⟩ <;> omega

/-- Acceptance versions in one writer snapshot, one active verdict per ticket.
    Non-EUR acceptances count but contribute zero EUR cents. A correction
    reverses the old version and appends a new one with its own effective time. -/
structure DailyReceipt where
  seq : Nat
  reversedBy : Option Nat
  effectiveUs : Int
  eurCents : Nat

def DailyReceipt.activeAt (pin : Nat) (r : DailyReceipt) : Bool :=
  decide (r.seq ≤ pin) && match r.reversedBy with
    | none => true
    | some rev => decide (pin < rev)

/-- MAX(seq) is read in the same transaction as the receipts, reversals and holds.
    This covers even a receipt recorded after the clock used to select the day. -/
def coversReceipts (pin : Nat) (rows : List DailyReceipt) : Prop :=
  ∀ r ∈ rows, r.seq ≤ pin ∧ ∀ rev, r.reversedBy = some rev → rev ≤ pin

theorem daily_snapshot_active (pin : Nat) (rows : List DailyReceipt)
    (covered : coversReceipts pin rows) :
    rows.filter (DailyReceipt.activeAt pin) = rows.filter (fun r => r.reversedBy.isNone) := by
  induction rows with
  | nil => rfl
  | cons r rs ih =>
    have hr := covered r (by simp)
    have tail := ih (fun x hx => covered x (by simp [hx]))
    have active : DailyReceipt.activeAt pin r = r.reversedBy.isNone := by
      cases h : r.reversedBy with
      | none => simp [DailyReceipt.activeAt, hr.1, h]
      | some rev => simp [DailyReceipt.activeAt, hr.1, h, Nat.not_lt.mpr (hr.2 rev h)]
    simp only [List.filter_cons, active, tail]

/-- Only effective time is day-scoped. The other operations' current holds span midnight. -/
def dailyUsage (lo hi : Int) (heldCount heldCents : Nat) (active : List DailyReceipt) : DailyState :=
  let today := active.filter (fun r => decide (lo ≤ r.effectiveUs ∧ r.effectiveUs < hi))
  let turnover : Nat := (today.map (fun r => r.eurCents)).sum
  ⟨today.length, turnover, heldCount, heldCents⟩

/-- With both caps enabled, a grant accounts for every unreversed acceptance
    on the effective day. Receipt amounts need not fit the plan or prior limits. -/
theorem daily_snapshot_reserve (p : DailyPolicy) (pin : Nat) (rows : List DailyReceipt)
    (covered : coversReceipts pin rows) (lo hi : Int) (heldCount heldCents : Nat)
    (legs cents : Int)
    (grant : dailyProspectiveAllowed p
      (dailyUsage lo hi heldCount heldCents (rows.filter (DailyReceipt.activeAt pin))) legs cents) :
    (dailyStep (dailyUsage lo hi heldCount heldCents (rows.filter (fun r => r.reversedBy.isNone)))
      (.reserveOp legs cents)).withinCaps p := by
  rw [daily_snapshot_active pin rows covered] at grant
  dsimp only [DailyState.withinCaps, dailyProspectiveAllowed, dailyStep, dailyUsage] at grant ⊢
  omega

/-! ## 4. Refund, Uncertain-State, Per-Ticket & Non-Negative Available Safety -/

/-- **Uncertain State Cannot Credit Cash or Inflate Available Balance**:
    marking a ticket `unknown` (`markUnknown holdDelta` with `holdDelta ≥ 0`) never
    increases `cash` and can only maintain or decrease `available` balance. -/
theorem unknown_never_credits_cash_or_inflates_available (s : AccountLedger) (holdDelta : Int)
    (hdelta : 0 ≤ holdDelta) :
    let s' := step s (.markUnknown holdDelta)
    s'.cash = s.cash ∧ s'.available ≤ s.available ∧ s.held ≤ s'.held := by
  dsimp only [step, AccountLedger.available]
  refine ⟨?_, ?_, ?_⟩ <;> omega

/-- **Full Void/Refund Exact Round-Trip Theorem**:
    `reserve(a) -> accept(a, a) -> credit(cost=a, gross=a, fee=0)` restores exact
    initial `cash`, `held`, `openCost`, `available`, and `realizedPnl` with zero
    leak and zero double-credit. -/
theorem full_void_refund_exact_roundtrip (s : AccountLedger) (a : Int) :
    let s' := runTrace s [.reserve a, .accept a a, .credit a a 0]
    s'.cash = s.cash ∧ s'.held = s.held ∧ s'.openCost = s.openCost ∧
    s'.available = s.available ∧ s'.realizedPnl = s.realizedPnl := by
  dsimp only [runTrace, step, AccountLedger.available]
  refine ⟨?_, ?_, ?_, ?_, ?_⟩ <;> omega

/-- The ledger rejects either proof before acceptance. For wallet clock skew
    after acceptance it books the credit at the later evidence timestamp. -/
def refundCreditTime (accepted cancelled refunded : Nat) : Option Nat :=
  if cancelled < accepted || refunded < accepted then none else some (max refunded cancelled)

theorem refund_credit_time_exact (accepted cancelled refunded posted : Nat) :
    refundCreditTime accepted cancelled refunded = some posted ↔
      accepted ≤ cancelled ∧ accepted ≤ refunded ∧
      cancelled ≤ posted ∧ refunded ≤ posted ∧ (posted = cancelled ∨ posted = refunded) := by
  unfold refundCreditTime
  split <;> simp_all <;> omega

/-- Accounting after a full or capped fill. Before the credit, the cancellation
    decision alone leaves exposure open. The first credit restores capital;
    any number of replays after restart leave even the command table unchanged. -/
theorem refund_after_fill_replay (s : IdempLedger) (planned accepted : Int) (key n : Nat)
    (healthy : s.ledger.valid) (pos : 0 < accepted) (within : accepted ≤ planned)
    (unused : hasKey key s.seenKeys = false) :
    let pending := { s with ledger := runTrace s.ledger [.reserve planned, .accept planned accepted] }
    let posted := applyIdempotent pending key (.credit accepted accepted 0)
    pending.ledger.openCost = s.ledger.openCost + accepted ∧
    posted.ledger.valid ∧ posted.ledger.cash = s.ledger.cash ∧
    posted.ledger.held = s.ledger.held ∧ posted.ledger.openCost = s.ledger.openCost ∧
    posted.ledger.realizedPnl = s.ledger.realizedPnl ∧
    posted.ledger.turnover = s.ledger.turnover + accepted ∧
    posted.ledger.settledCost = s.ledger.settledCost + accepted ∧
    replayN n posted key (.credit accepted accepted 0) = posted := by
  have nonneg := healthy.2.2
  unfold AccountLedger.nonNegBalances at nonneg
  have reserved := step_preserves_valid s.ledger (.reserve planned) (by simp [ActionValid]; omega) healthy
  have filled := step_preserves_valid _ (.accept planned accepted)
    (by dsimp only [ActionValid, step]; exact ⟨by omega, by omega, pos⟩) reserved
  dsimp only
  refine ⟨rfl, applyIdempotent_preserves_valid _ _ _ ?_ filled, ?_, ?_, ?_, ?_, ?_, ?_,
    applyIdempotent_replayN _ _ _ _ (applyIdempotent_hasKey_after _ _ _)⟩
  · dsimp only [ActionValid, runTrace, step]
    exact ⟨pos, by omega, by omega, by omega⟩
  all_goals simp [applyIdempotent, unused, runTrace, step]

/-- **Partial Fill Exact Hold Release Theorem**:
    `reserve(planned) -> accept(planned, accepted)` with `0 < accepted ≤ planned`
    releases the entire `planned` hold, deducts only `accepted` from `available`,
    and puts exactly `accepted` into `openCost` (excess `planned - accepted` is
    immediately returned to `available` with zero leaked hold). -/
theorem partial_fill_releases_excess_hold (s : AccountLedger) (planned accepted : Int) :
    let s' := runTrace s [.reserve planned, .accept planned accepted]
    s'.held = s.held ∧ s'.openCost = s.openCost + accepted ∧
    s'.available = s.available - accepted ∧ s'.capital = s.capital := by
  dsimp only [runTrace, step, AccountLedger.available, AccountLedger.capital]
  refine ⟨?_, ?_, ?_, ?_⟩ <;> omega

/-- **No Double-Credit Beyond Open Cost**:
    once an accepted ticket's entire `accepted` cost has been credited (`openCost = 0`),
    no positive `credit` or `settleLoss` action is valid. -/
theorem no_double_credit_when_open_zero (s : AccountLedger) (cost gross fee : Int)
    (hopen : s.openCost = 0) :
    ¬ ActionValid s (.credit cost gross fee) ∧ ¬ ActionValid s (.settleLoss cost) := by
  unfold ActionValid
  constructor <;> intro h <;> omega

/-- Per-ticket settlement split state (`bettracker_receipts._pending_math` &
    `bettracker_views.tickets`). -/
structure TicketSplit where
  acceptedMinor : Int
  openMinor : Int
  pendingCost : Int
  settledCost : Int
  unverifiedCount : Nat
  deriving Repr, DecidableEq

def TicketSplit.conserved (t : TicketSplit) : Prop :=
  0 ≤ t.openMinor ∧ 0 ≤ t.pendingCost ∧ 0 ≤ t.settledCost ∧
  t.openMinor + t.pendingCost + t.settledCost = t.acceptedMinor

inductive TicketEvent where
  | unverifiedDecision
  | upgradeUnverifiedDecision (cost : Int)
  | verifiedDecision (cost : Int)
  | creditPending (cost : Int)
  | autoCreditLoss (cost : Int)
  | fullReopen (cost : Int)
  deriving Repr, DecidableEq

def TicketEventValid (t : TicketSplit) : TicketEvent → Prop
  | .unverifiedDecision => True
  | .upgradeUnverifiedDecision cost => 0 < t.unverifiedCount ∧ 0 < cost ∧ cost ≤ t.openMinor
  | .verifiedDecision cost => 0 < cost ∧ cost ≤ t.openMinor
  | .creditPending cost => 0 < cost ∧ cost ≤ t.pendingCost
  | .autoCreditLoss cost => 0 < cost ∧ cost ≤ t.openMinor
  | .fullReopen cost => 0 < cost ∧ cost ≤ t.settledCost

def ticketStep (t : TicketSplit) : TicketEvent → TicketSplit
  | .unverifiedDecision =>
      { t with unverifiedCount := t.unverifiedCount + 1 }
  | .upgradeUnverifiedDecision cost =>
      { t with
        unverifiedCount := t.unverifiedCount - 1
        openMinor := t.openMinor - cost
        pendingCost := t.pendingCost + cost }
  | .verifiedDecision cost =>
      { t with
        openMinor := t.openMinor - cost
        pendingCost := t.pendingCost + cost }
  | .creditPending cost =>
      { t with
        pendingCost := t.pendingCost - cost
        settledCost := t.settledCost + cost }
  | .autoCreditLoss cost =>
      { t with
        openMinor := t.openMinor - cost
        settledCost := t.settledCost + cost }
  | .fullReopen cost =>
      { t with
        openMinor := t.openMinor + cost
        settledCost := t.settledCost - cost }

/-- **Per-Ticket Split Conservation** (including unverified decision downgrade and
    strong-evidence `correct` upgrade): `open_minor + pending_cost + settled_cost = accepted_minor`. -/
theorem ticketStep_preserves_conserved (t : TicketSplit) (ev : TicketEvent)
    (ht : t.conserved) (hev : TicketEventValid t ev) :
    (ticketStep t ev).conserved := by
  unfold TicketSplit.conserved at ht ⊢
  cases ev <;> dsimp only [TicketEventValid, ticketStep] at hev ⊢ <;>
    refine ⟨?_, ?_, ?_, ?_⟩ <;> omega

/-- Accepted ticket, consistent journal. `keep` stands for the pre-existing
    result/submission/hold guards. The extra candidate must have outstanding
    cost and a remainder after effective pending decisions are subtracted. -/
def pilotPositionRequired (keep : Prop) (outstanding pending : Int) : Prop :=
  keep ∨ (outstanding ≠ 0 ∧ outstanding - pending ≠ 0)

theorem ticketStep_pilot_position_exact (t : TicketSplit) (ev : TicketEvent)
    (keep : Prop) (outstanding : Int) (ht : t.conserved) (hev : TicketEventValid t ev)
    (hcost : outstanding + (ticketStep t ev).settledCost = (ticketStep t ev).acceptedMinor) :
    let u := ticketStep t ev
    outstanding - u.pendingCost = u.openMinor ∧
      (pilotPositionRequired keep outstanding u.pendingCost ↔ keep ∨ 0 < u.openMinor) := by
  have h := ticketStep_preserves_conserved t ev ht hev
  unfold TicketSplit.conserved at h
  dsimp only [pilotPositionRequired]
  constructor
  · omega
  · apply or_congr Iff.rfl
    omega

/-- A partial verdict leaves the same positive remainder before and after
    credit, including an automatically credited loss. -/
theorem partial_verdict_keeps_open_minor (t : TicketSplit) (cost : Int)
    (h : cost < t.openMinor) :
    let u := ticketStep t (.verifiedDecision cost)
    0 < u.openMinor ∧
      (ticketStep u (.creditPending cost)).openMinor = u.openMinor ∧
      (ticketStep t (.autoCreditLoss cost)).openMinor = u.openMinor := by
  dsimp only [ticketStep]
  omega

/-- **Unverified Decision Cannot Unlock Credit**: an unverified attestation decision
    leaves `openMinor`, `pendingCost`, and `settledCost` strictly unchanged. -/
theorem unverified_decision_no_financial_effect (t : TicketSplit) :
    let t' := ticketStep t .unverifiedDecision
    t'.openMinor = t.openMinor ∧ t'.pendingCost = t.pendingCost ∧
    t'.settledCost = t.settledCost := by
  simp [ticketStep]

/-- **Guarded Non-Negative Available Balance Precondition**:
    when withdrawals, reserves, and accepts obey their liquidity bounds
    (`amount ≤ available`, `accepted ≤ holdReleased`), available balance never drops
    below zero. -/
def GuardedActionValid (s : AccountLedger) : LedgerAction → Prop
  | .deposit amount => 0 < amount
  | .withdraw amount => 0 < amount ∧ amount ≤ s.available
  | .adjust diff => diff ≠ 0 ∧ 0 ≤ s.available + diff
  | .reserve amount => 0 < amount ∧ amount ≤ s.available
  | .accept holdReleased accepted =>
      0 ≤ holdReleased ∧ holdReleased ≤ s.held ∧ 0 < accepted ∧ accepted ≤ holdReleased
  | .reject holdReleased => 0 ≤ holdReleased ∧ holdReleased ≤ s.held
  | .notSubmitted holdReleased => 0 ≤ holdReleased ∧ holdReleased ≤ s.held
  | .markUnknown holdDelta => 0 ≤ holdDelta ∧ holdDelta ≤ s.available
  | .credit cost gross fee => 0 < cost ∧ cost ≤ s.openCost ∧ 0 ≤ fee ∧ fee ≤ gross
  | .settleLoss cost => 0 < cost ∧ cost ≤ s.openCost
  | .fullReopenCredit cost gross fee =>
      0 < cost ∧ cost ≤ s.settledCost ∧ 0 ≤ fee ∧ fee ≤ gross ∧ gross - fee ≤ s.available
  | .fullReopenLoss cost => 0 < cost ∧ cost ≤ s.settledCost
  | .partialReopenDebit debit => 0 ≤ debit ∧ debit ≤ s.available
  | .resolvePartialReopen prevDebit cost gross fee =>
      0 ≤ prevDebit ∧ prevDebit ≤ s.reopenDebits ∧
      0 < cost ∧ cost ≤ s.settledCost ∧ 0 ≤ fee ∧ fee ≤ gross ∧
      gross - fee ≤ s.available + prevDebit
  | .noOp => True

inductive ValidGuardedTrace : AccountLedger → List LedgerAction → Prop where
  | nil (s : AccountLedger) : ValidGuardedTrace s []
  | cons (s : AccountLedger) (a : LedgerAction) (rest : List LedgerAction)
      (ha : GuardedActionValid s a) (hrest : ValidGuardedTrace (step s a) rest) :
      ValidGuardedTrace s (a :: rest)

theorem guarded_step_preserves_nonneg_available (s : AccountLedger) (a : LedgerAction)
    (havail : 0 ≤ s.available) (hguard : GuardedActionValid s a) :
    0 ≤ (step s a).available := by
  unfold AccountLedger.available at havail ⊢
  cases a <;> dsimp only [GuardedActionValid, AccountLedger.available, step] at hguard ⊢ <;> omega

theorem guarded_trace_preserves_nonneg_available (s : AccountLedger) (actions : List LedgerAction)
    (havail : 0 ≤ s.available) (htrace : ValidGuardedTrace s actions) :
    0 ≤ (runTrace s actions).available := by
  induction htrace with
  | nil s0 => exact havail
  | cons s0 a rest ha _ ih =>
    exact ih (guarded_step_preserves_nonneg_available s0 a havail ha)

/-! ## 5. Same-Direction Match Exposure Symmetry & Consistency -/

/-- Normalized team direction on a match (`bettracker_policy.direction`). -/
inductive Direction where
  | home
  | away
  | draw
  | unknown
  deriving Repr, DecidableEq

/-- Relative home/away team ordering between an existing open ticket and a new row. -/
inductive Orientation where
  | normal
  | swapped
  deriving Repr, DecidableEq

/-- Structural equality on `Direction` with definitional reduction. -/
def dirEq : Direction → Direction → Bool
  | .home, .home => true
  | .away, .away => true
  | .draw, .draw => true
  | .unknown, .unknown => true
  | _, _ => false

theorem dirEq_eq_true_iff (d1 d2 : Direction) : dirEq d1 d2 = true ↔ d1 = d2 := by
  cases d1 <;> cases d2 <;> simp [dirEq]

/-- Align `oldDir` into the new row's coordinate frame when home/away are swapped. -/
def alignDir : Orientation → Direction → Direction
  | .normal, d => d
  | .swapped, .home => .away
  | .swapped, .away => .home
  | .swapped, .draw => .draw
  | .swapped, .unknown => .unknown

/-- Concrete team-directional side (excludes `unknown`, e.g. totals or double chance `12`). -/
def isConcreteDir : Direction → Bool
  | .home => true
  | .away => true
  | .draw => true
  | .unknown => false

/-- Two directions conflict iff both are concrete (`home`/`away`/`draw`) and distinct. -/
def dirConflict (d1 d2 : Direction) : Bool :=
  isConcreteDir d1 && isConcreteDir d2 && !(dirEq d1 d2)

/-- Double-chance outcome classification (`bettracker_policy.direction`). -/
inductive DoubleChanceOutcome where
  | dc1X
  | dcX2
  | dc12
  deriving Repr, DecidableEq

def doubleChanceDir : DoubleChanceOutcome → Direction
  | .dc1X => .home
  | .dcX2 => .away
  | .dc12 => .unknown

/-- Exposure block predicate between one leg on canonical book `b1` (with `d1`)
    and another leg on canonical book `b2` (with `d2`) on the same match under
    relative orientation `orient`. Different canonical bookmakers NEVER conflict. -/
def legPairBlocked (b1 b2 : Nat) (orient : Orientation) (d1 d2 : Direction) : Bool :=
  if b1 = b2 then dirConflict (alignDir orient d1) d2 else false

/-- Cross-op check: does ANY leg in `newLegs` conflict with an existing open leg
    `(openBook, oldDir)` on the same match under orientation `orient`? -/
def anyBookConflict (openBook : Nat) (orient : Orientation) (oldDir : Direction) :
    List (Nat × Direction) → Bool
  | [] => false
  | (b, d) :: rest =>
      legPairBlocked openBook b orient oldDir d || anyBookConflict openBook orient oldDir rest

/-- Intra-op check: do any two legs within the SAME operation share a canonical
    bookmaker with conflicting directions? -/
def intraOpConflict : List (Nat × Direction) → Bool
  | [] => false
  | (b, d) :: rest =>
      anyBookConflict b .normal d rest || intraOpConflict rest

/-- Self-contained list membership predicate (independent of `List.Mem` version changes). -/
inductive ListMem {α : Type} (x : α) : List α → Prop where
  | head (xs : List α) : ListMem x (x :: xs)
  | tail (y : α) {xs : List α} : ListMem x xs → ListMem x (y :: xs)

theorem alignDir_normal (d : Direction) : alignDir .normal d = d := by
  rfl

theorem alignDir_swapped_involutive (d : Direction) :
    alignDir .swapped (alignDir .swapped d) = d := by
  cases d <;> rfl

theorem dirConflict_symm (d1 d2 : Direction) :
    dirConflict d1 d2 = dirConflict d2 d1 := by
  cases d1 <;> cases d2 <;> rfl

/-- **Same-Direction Allowed (Irreflexivity)**: two correlated bets in the same
    direction on the same match never conflict. -/
theorem dirConflict_irrefl (d : Direction) : dirConflict d d = false := by
  cases d <;> rfl

theorem dirConflict_unknown_left (d : Direction) : dirConflict .unknown d = false := by
  cases d <;> rfl

theorem dirConflict_unknown_right (d : Direction) : dirConflict d .unknown = false := by
  cases d <;> rfl

/-- **Opposite-Direction Rejection**: any two distinct concrete directions
    (`home`, `away`, `draw`) strictly conflict. -/
theorem dirConflict_distinct_concrete (d1 d2 : Direction)
    (h1 : isConcreteDir d1 = true) (h2 : isConcreteDir d2 = true) (hne : d1 ≠ d2) :
    dirConflict d1 d2 = true := by
  cases d1 <;> cases d2 <;> simp [isConcreteDir, dirConflict, dirEq] at h1 h2 ⊢ <;>
    exact absurd rfl hne

/-- **Double-Chance `12` (`home_or_away`) Has No Definite Side** (`unknown`),
    while `1X` -> `home` and `X2` -> `away` conflict with each other. -/
theorem doubleChance_semantics :
    doubleChanceDir .dc12 = .unknown ∧
    dirConflict (doubleChanceDir .dc1X) (doubleChanceDir .dcX2) = true ∧
    dirConflict (doubleChanceDir .dc12) (doubleChanceDir .dc1X) = false ∧
    dirConflict (doubleChanceDir .dc12) (doubleChanceDir .dcX2) = false := by
  refine ⟨rfl, rfl, rfl, rfl⟩

/-- **Swapped Home/Away Exposure Symmetry**:
    when `old` is `(A vs B)` and `new` is `(B vs A)`:
    - betting `home` on `(A vs B)` and `away` on `(B vs A)` backs the SAME team (`A`) -> ALLOWED;
    - betting `home` on `(A vs B)` and `home` on `(B vs A)` backs OPPOSITE teams (`A` vs `B`) -> BLOCKED. -/
theorem swapped_orientation_symmetry (b : Nat) :
    legPairBlocked b b .swapped .home .away = false ∧
    legPairBlocked b b .swapped .away .home = false ∧
    legPairBlocked b b .swapped .home .home = true ∧
    legPairBlocked b b .swapped .away .away = true ∧
    legPairBlocked b b .swapped .draw .draw = false ∧
    legPairBlocked b b .swapped .draw .home = true := by
  simp [legPairBlocked, alignDir, dirConflict, isConcreteDir, dirEq]

/-- **2-Way Paired Arb Legs Never Self-Block**: any two legs on distinct canonical
    bookmakers `b1 ≠ b2` never trigger an intra-op conflict, regardless of opposing
    directions (`home` vs `away`, etc.). -/
theorem paired_2way_arb_never_self_blocks (b1 b2 : Nat) (d1 d2 : Direction)
    (hne : b1 ≠ b2) :
    intraOpConflict [(b1, d1), (b2, d2)] = false := by
  simp [intraOpConflict, anyBookConflict, legPairBlocked, hne]

/-- **3-Way Paired Arb Legs Never Self-Block**: any three legs on pairwise distinct
    canonical bookmakers (`b1 ≠ b2`, `b1 ≠ b3`, `b2 ≠ b3`) never trigger an intra-op
    conflict (`home` + `draw` + `away`, etc.). -/
theorem paired_3way_arb_never_self_blocks (b1 b2 b3 : Nat) (d1 d2 d3 : Direction)
    (h12 : b1 ≠ b2) (h13 : b1 ≠ b3) (h23 : b2 ≠ b3) :
    intraOpConflict [(b1, d1), (b2, d2), (b3, d3)] = false := by
  simp [intraOpConflict, anyBookConflict, legPairBlocked, h12, h13, h23]

/-- **Intra-Op Same-Bookmaker Opposite Exposure Blocked**: two legs on the SAME
    canonical bookmaker with distinct concrete directions ARE blocked. -/
theorem intra_op_same_book_opposite_blocked (b : Nat) (d1 d2 : Direction)
    (h1 : isConcreteDir d1 = true) (h2 : isConcreteDir d2 = true) (hne : d1 ≠ d2) :
    intraOpConflict [(b, d1), (b, d2)] = true := by
  have hc := dirConflict_distinct_concrete d1 d2 h1 h2 hne
  simp [intraOpConflict, anyBookConflict, legPairBlocked, alignDir, hc]

/-- **Multi-Leg Same-Bookmaker Conflict Completeness**: if ANY leg `(openBook, d)`
    in `newLegs` conflicts with `alignDir orient oldDir`, `anyBookConflict` returns
    `true` (even when `newLegs` contains additional same-direction or unknown legs
    on `openBook` — preventing the multi-leg `"unknown"` collapse bug). -/
theorem anyBookConflict_catches_multileg_conflict (openBook : Nat) (orient : Orientation)
    (oldDir d : Direction) (newLegs : List (Nat × Direction))
    (hmem : ListMem (openBook, d) newLegs)
    (hconf : dirConflict (alignDir orient oldDir) d = true) :
    anyBookConflict openBook orient oldDir newLegs = true := by
  induction hmem with
  | head xs =>
    simp [anyBookConflict, legPairBlocked, hconf]
  | tail y _ ih =>
    cases y with
    | mk b d' =>
      simp only [anyBookConflict, ih, Bool.or_true]

/-- **Correlated Same-Direction Multi-Leg Allowed**: if every leg on `openBook` in
    `newLegs` matches `alignDir orient oldDir` (or belongs to a different bookmaker),
    `anyBookConflict` returns `false`. -/
theorem same_direction_legs_never_conflict (openBook : Nat) (orient : Orientation)
    (oldDir : Direction) (newLegs : List (Nat × Direction))
    (hall : ∀ b d, ListMem (b, d) newLegs → b = openBook → d = alignDir orient oldDir) :
    anyBookConflict openBook orient oldDir newLegs = false := by
  induction newLegs with
  | nil => rfl
  | cons hd rest ih =>
    cases hd with
    | mk b d =>
      simp only [anyBookConflict]
      have hhd : legPairBlocked openBook b orient oldDir d = false := by
        unfold legPairBlocked
        split
        · rename_i heq
          have hd_eq : d = alignDir orient oldDir :=
            hall b d (ListMem.head rest) heq.symm
          rw [hd_eq]
          exact dirConflict_irrefl (alignDir orient oldDir)
        · rfl
      have hrest : anyBookConflict openBook orient oldDir rest = false := by
        apply ih
        intro b' d' hmem' hb'
        exact hall b' d' (ListMem.tail (b, d) hmem') hb'
      simp [hhd, hrest]

/-! ## 6. R34b-R35 `pilot_ledger` Exposure Conservation, Idempotency, `AMBIGUOUS_SUBMIT`, `PARTIAL_ACCEPT`, Cancel Recovery & HALT -/

/-- Canonical SK bookmakers modeled in `pilot_store.pilot_exposure_limits` and
    `pilot_ledger._CANON_TO_BT_BOOK`. -/
inductive PilotBook where
  | fortuna
  | nike
  | tipos
  | tipsport
  | monacobet
  | synottip
  deriving Repr, DecidableEq

/-- Complete enumeration of `PilotBook`. -/
def allPilotBooks : List PilotBook :=
  [.fortuna, .nike, .tipos, .tipsport, .monacobet, .synottip]

/-- Dispatch phase in `pilot_store.pilot_submit_intents`. -/
inductive SubmitPhase where
  | leg1
  | leg2
  deriving Repr, DecidableEq

/-- Submit outcome lifecycle for a pilot submit intent.
    Note: uses `partialAccept` to avoid Lean's `partial` keyword. -/
inductive SubmitOutcome where
  | pending
  | accepted
  | rejected
  | partialAccept
  | ambiguousSubmit
  deriving Repr, DecidableEq

/-- Settlement state of a pilot ticket (`pilot_ledger.reconcile_ticket` and
    `record_leg1_storno_confirmed`). -/
inductive TicketSettlement where
  | openTicket
  | postponed
  | won
  | lost
  | void
  | push
  | refund
  | stornoConfirmed
  deriving Repr, DecidableEq

/-- Recovery mode tracked alongside `halted`; cancel recovery names its exact Leg 1 ticket. -/
inductive RecoveryStatus where
  | running
  | leg1CancelRecovery (leg1Tid : Nat)
  | halted
  deriving Repr, DecidableEq

/-- Whether recovery is the Leg 1 cancel-recovery mode, irrespective of its ticket ID. -/
def isLeg1CancelRecovery (r : RecoveryStatus) : Bool :=
  match r with
  | .leg1CancelRecovery _ => true
  | _ => false

/-- One durable ticket / submit-intent row in the abstract `pilot_ledger` model. -/
structure PilotLedgerTicket where
  tid : Nat
  oppHash : Nat
  phase : SubmitPhase
  /-- Leg 2 rows retain their exact parent Leg 1 ID; Leg 1 rows use `none`. -/
  leg1Tid : Option Nat
  book : PilotBook
  plannedCents : Nat
  acceptedCents : Nat
  observedCents : Nat
  submitOutcome : SubmitOutcome
  settlement : TicketSettlement
  deriving Repr, DecidableEq

/-- Worst-case EUR-cent exposure contribution of a single ticket.
    - Pending / ambiguous submissions reserve `max(plannedCents, observedCents)`.
    - Rejected submissions contribute `0`.
    - Accepted / partial-accept submissions retain `acceptedCents` while `openTicket`
      or `postponed`, and drop to `0` only upon verified settlement or storno. -/
def ticketWorstCaseExposure (t : PilotLedgerTicket) : Nat :=
  match t.submitOutcome with
  | .pending => Nat.max t.plannedCents t.observedCents
  | .ambiguousSubmit => Nat.max t.plannedCents t.observedCents
  | .rejected => 0
  | .accepted =>
      match t.settlement with
      | .openTicket => t.acceptedCents
      | .postponed => t.acceptedCents
      | .won | .lost | .void | .push | .refund | .stornoConfirmed => 0
  | .partialAccept =>
      match t.settlement with
      | .openTicket => t.acceptedCents
      | .postponed => t.acceptedCents
      | .won | .lost | .void | .push | .refund | .stornoConfirmed => 0

/-- Per-bookmaker worst-case exposure (`pilot_ledger.exposure_cents`). -/
def bookWorstCaseExposure : List PilotLedgerTicket → PilotBook → Nat
  | [], _ => 0
  | t :: rest, b =>
      (if t.book = b then ticketWorstCaseExposure t else 0) + bookWorstCaseExposure rest b

/-- Global worst-case exposure across all tickets. -/
def globalWorstCaseExposure : List PilotLedgerTicket → Nat
  | [] => 0
  | t :: rest => ticketWorstCaseExposure t + globalWorstCaseExposure rest

/-- Sum of per-bookmaker worst-case exposures across an explicit book list. -/
def sumBooksExposure (tickets : List PilotLedgerTicket) : List PilotBook → Nat
  | [] => 0
  | b :: bs => bookWorstCaseExposure tickets b + sumBooksExposure tickets bs

/-- Complete abstract state of the R34b-R35 pilot ledger and submit-intent store. -/
structure PilotLedgerState where
  bookCap : PilotBook → Nat
  globalCap : Nat
  tickets : List PilotLedgerTicket
  claimedKeys : List (Nat × SubmitPhase)
  /-- Exact Leg 1 ticket owning the normal claimLeg1-to-Leg 2 dispatch window. -/
  activeLeg1Tid : Option Nat
  /-- Crashed Leg 1 generation retained until manual resolution and acknowledgement. -/
  crashGeneration : Option Nat
  recovery : RecoveryStatus
  halted : Bool
  realizedPnl : Int

/-- Initial clean pilot ledger state with no tickets, claims, active attempt, or crash generation. -/
def PilotLedgerState.init (bookCap : PilotBook → Nat) (globalCap : Nat) : PilotLedgerState where
  bookCap := bookCap
  globalCap := globalCap
  tickets := []
  claimedKeys := []
  activeLeg1Tid := none
  crashGeneration := none
  recovery := .running
  halted := false
  realizedPnl := 0

/-- Per-bookmaker and global worst-case exposure cap invariant. -/
def PilotLedgerState.capsOk (s : PilotLedgerState) : Prop :=
  (∀ b : PilotBook, bookWorstCaseExposure s.tickets b ≤ s.bookCap b) ∧
  globalWorstCaseExposure s.tickets ≤ s.globalCap

/-- Decidable check whether `(oppHash, phase)` has already been irrevocably claimed
    (`UNIQUE(opportunity_hash, phase)` in `pilot_store.pilot_submit_intents`). -/
def keyClaimed : List (Nat × SubmitPhase) → Nat → SubmitPhase → Bool
  | [], _, _ => false
  | (h, p) :: rest, oppHash, phase =>
      if h = oppHash ∧ p = phase then true else keyClaimed rest oppHash phase

/-- Whether a ticket represents an unresolved submit blocking further dispatch. -/
def isUnresolvedSubmit (t : PilotLedgerTicket) : Bool :=
  match t.submitOutcome with
  | .pending => true
  | .ambiguousSubmit => true
  | .accepted => false
  | .rejected => false
  | .partialAccept => false

/-- True iff no ticket is in `.pending` or `.ambiguousSubmit`. -/
def noUnresolvedSubmit : List PilotLedgerTicket → Bool
  | [] => true
  | t :: rest => !(isUnresolvedSubmit t) && noUnresolvedSubmit rest

/-- True iff at least one ticket is in `.pending` or `.ambiguousSubmit`. -/
def hasUnresolvedOrPending : List PilotLedgerTicket → Bool
  | [] => false
  | t :: rest => isUnresolvedSubmit t || hasUnresolvedOrPending rest

/-- Whether a ticket ID is already present in `tickets`. -/
def hasTid : List PilotLedgerTicket → Nat → Bool
  | [], _ => false
  | t :: rest, tid => if t.tid = tid then true else hasTid rest tid

/-- Lookup the first ticket matching `tid`. -/
def findTicket : List PilotLedgerTicket → Nat → Option PilotLedgerTicket
  | [], _ => none
  | t :: rest, tid => if t.tid = tid then some t else findTicket rest tid

/-- Total map over ticket rows (self-contained core helper). -/
def mapTickets (f : PilotLedgerTicket → PilotLedgerTicket) :
    List PilotLedgerTicket → List PilotLedgerTicket
  | [] => []
  | t :: rest => f t :: mapTickets f rest

/-- Pointwise update of the first ticket matching `tid` (matching `findTicket` lookup
    semantics so no shadowed duplicate row can ever be mutated). -/
def updateTicket : List PilotLedgerTicket → Nat →
    (PilotLedgerTicket → PilotLedgerTicket) → List PilotLedgerTicket
  | [], _, _ => []
  | t :: rest, tid, f =>
      if t.tid = tid then f t :: rest else t :: updateTicket rest tid f

/-- Crash-restart transformation on a single ticket: `.pending` becomes
    `.ambiguousSubmit` while preserving `plannedCents`, `observedCents`, and exposure. -/
def crashTicket (t : PilotLedgerTicket) : PilotLedgerTicket :=
  if t.submitOutcome = .pending then
    { t with submitOutcome := .ambiguousSubmit }
  else
    t

/-- Atomic transitions modeling `pilot_store`, `pilot_ledger`, and `pilot_engine`
    including submit claims, fills, ambiguous submits, cancel recovery, settlement,
    process crash/restart, and halt acknowledgement. -/
inductive PilotLedgerOp where
  | claimLeg1 (tid oppHash : Nat) (b1 b2 : PilotBook) (s1 s2 : Nat)
  | resolveLeg1Accepted (tid acc : Nat)
  | resolveLeg1PartialAccept (tid acc : Nat) (cancelWindowOpen : Bool)
  | resolveLeg1Rejected (tid : Nat)
  | resolveLeg1Ambiguous (tid obs : Nat)
  | claimLeg2 (tid oppHash leg1Tid : Nat) (b2 : PilotBook) (s2 : Nat)
  | resolveLeg2Accepted (tid acc : Nat)
  | resolveLeg2Rejected (tid : Nat) (cancelWindowOpen : Bool)
  | resolveLeg2PartialAccept (tid acc : Nat)
  | resolveLeg2Ambiguous (tid obs : Nat)
  | completeLeg1CancelRecovery (leg1Tid : Nat) (dualProofValid : Bool)
  | reconcileTicket (tid : Nat) (outcome : TicketSettlement) (grossCents : Nat) (hasIndependentCredit : Bool)
  | reconcileAmbiguous (tid : Nat) (wasAccepted : Bool) (accCents : Nat)
  | processCrashRestart
  | acknowledgeHalt
  deriving Repr, DecidableEq

/-- Total fail-closed single-step transition semantics for the pilot ledger.
    Note: `resolveLeg1Ambiguous` and `resolveLeg2Ambiguous` enforce `obs ≤ plannedCents`
    for the cap-bounded transition model; in Python (`pilot_ledger.py`/`pilot_engine.py`),
    an unbounded overfill above `plannedCents` records `observed_cents` and latches `HALT`,
    blocking all further submits until manually reconciled. -/
def pilotLedgerStep (s : PilotLedgerState) (op : PilotLedgerOp) : PilotLedgerState :=
  match op with
  | .claimLeg1 tid oppHash b1 b2 s1 s2 =>
      if s.halted = false ∧ s.recovery = .running ∧
         s.activeLeg1Tid = none ∧
         noUnresolvedSubmit s.tickets = true ∧
         keyClaimed s.claimedKeys oppHash .leg1 = false ∧
         hasTid s.tickets tid = false ∧
         b1 ≠ .synottip ∧ b1 ≠ b2 ∧ 0 < s1 ∧ 0 < s2 ∧
         bookWorstCaseExposure s.tickets b1 + s1 ≤ s.bookCap b1 ∧
         bookWorstCaseExposure s.tickets b2 + s2 ≤ s.bookCap b2 ∧
         globalWorstCaseExposure s.tickets + s1 + s2 ≤ s.globalCap then
        { s with
          tickets := {
            tid := tid
            oppHash := oppHash
            phase := .leg1
            leg1Tid := none
            book := b1
            plannedCents := s1
            acceptedCents := 0
            observedCents := 0
            submitOutcome := .pending
            settlement := .openTicket
          } :: s.tickets
          claimedKeys := s.claimedKeys ++ [(oppHash, .leg1)]
          activeLeg1Tid := some tid }
      else
        s
  | .resolveLeg1Accepted tid acc =>
      match findTicket s.tickets tid with
      | some t =>
          if t.phase = .leg1 ∧ t.submitOutcome = .pending ∧ 0 < acc ∧ acc = t.plannedCents then
            { s with
              tickets := updateTicket s.tickets tid (fun row =>
                { row with
                  submitOutcome := .accepted
                  settlement := .openTicket
                  acceptedCents := acc }) }
          else
            s
      | none => s
  | .resolveLeg1PartialAccept tid acc cancelWindowOpen =>
      match findTicket s.tickets tid with
      | some t =>
          if t.phase = .leg1 ∧ t.submitOutcome = .pending ∧ 0 < acc ∧ acc < t.plannedCents then
            { s with
              tickets := updateTicket s.tickets tid (fun row =>
                { row with
                  submitOutcome := .partialAccept
                  settlement := .openTicket
                  acceptedCents := acc })
              recovery := if cancelWindowOpen then .leg1CancelRecovery tid else .halted
              halted := if cancelWindowOpen then s.halted else true
              activeLeg1Tid := none }
          else
            s
      | none => s
  | .resolveLeg1Rejected tid =>
      match findTicket s.tickets tid with
      | some t =>
          if t.phase = .leg1 ∧ t.submitOutcome = .pending then
            { s with
              tickets := updateTicket s.tickets tid (fun row =>
                { row with submitOutcome := .rejected, acceptedCents := 0 })
              activeLeg1Tid := none }
          else
            s
      | none => s
  | .resolveLeg1Ambiguous tid obs =>
      match findTicket s.tickets tid with
      | some t =>
          if t.phase = .leg1 ∧ t.submitOutcome = .pending ∧ obs ≤ t.plannedCents then
            { s with
              tickets := updateTicket s.tickets tid (fun row =>
                { row with
                  submitOutcome := .ambiguousSubmit
                  observedCents := Nat.max row.observedCents obs })
              recovery := .halted
              halted := true
              activeLeg1Tid := none }
          else
            s
      | none => s
  | .claimLeg2 tid oppHash leg1Tid b2 s2 =>
      match findTicket s.tickets leg1Tid with
      | some t1 =>
          if s.halted = false ∧ s.recovery = .running ∧
             s.activeLeg1Tid = some leg1Tid ∧
             noUnresolvedSubmit s.tickets = true ∧
             keyClaimed s.claimedKeys oppHash .leg2 = false ∧
             hasTid s.tickets tid = false ∧
             t1.phase = .leg1 ∧ t1.oppHash = oppHash ∧
             (t1.submitOutcome = .accepted ∧ 0 < t1.acceptedCents ∧
               t1.acceptedCents = t1.plannedCents) ∧ t1.settlement = .openTicket ∧
             t1.book ≠ b2 ∧ t1.book ≠ .synottip ∧ 0 < s2 ∧
             bookWorstCaseExposure s.tickets b2 + s2 ≤ s.bookCap b2 ∧
             globalWorstCaseExposure s.tickets + s2 ≤ s.globalCap then
            { s with
              tickets := {
                tid := tid
                oppHash := oppHash
                phase := .leg2
                leg1Tid := some leg1Tid
                book := b2
                plannedCents := s2
                acceptedCents := 0
                observedCents := 0
                submitOutcome := .pending
                settlement := .openTicket
              } :: s.tickets
              claimedKeys := s.claimedKeys ++ [(oppHash, .leg2)] }
          else
            s
      | none => s
  | .resolveLeg2Accepted tid acc =>
      match findTicket s.tickets tid with
      | some t =>
          if t.phase = .leg2 ∧ t.submitOutcome = .pending ∧ 0 < acc ∧ acc = t.plannedCents then
            { s with
              tickets := updateTicket s.tickets tid (fun row =>
                { row with
                  submitOutcome := .accepted
                  settlement := .openTicket
                  acceptedCents := acc })
              activeLeg1Tid := none }
          else
            s
      | none => s
  | .resolveLeg2Rejected tid cancelWindowOpen =>
      match findTicket s.tickets tid with
      | some t =>
          if t.phase = .leg2 ∧ t.submitOutcome = .pending then
            match t.leg1Tid with
            | some leg1Tid =>
                { s with
                  tickets := updateTicket s.tickets tid (fun row =>
                    { row with submitOutcome := .rejected, acceptedCents := 0 })
                  recovery := if cancelWindowOpen then .leg1CancelRecovery leg1Tid else .halted
                  halted := if cancelWindowOpen then s.halted else true
                  activeLeg1Tid := none }
            | none =>
                { s with
                  tickets := updateTicket s.tickets tid (fun row =>
                    { row with submitOutcome := .rejected, acceptedCents := 0 })
                  recovery := .halted
                  halted := true
                  activeLeg1Tid := none }
          else
            s
      | none => s
  | .resolveLeg2PartialAccept tid acc =>
      match findTicket s.tickets tid with
      | some t =>
          if t.phase = .leg2 ∧ t.submitOutcome = .pending ∧ 0 < acc ∧ acc < t.plannedCents then
            { s with
              tickets := updateTicket s.tickets tid (fun row =>
                { row with
                  submitOutcome := .partialAccept
                  settlement := .openTicket
                  acceptedCents := acc })
              recovery := .halted
              halted := true
              activeLeg1Tid := none }
          else
            s
      | none => s
  | .resolveLeg2Ambiguous tid obs =>
      match findTicket s.tickets tid with
      | some t =>
          if t.phase = .leg2 ∧ t.submitOutcome = .pending ∧ obs ≤ t.plannedCents then
            { s with
              tickets := updateTicket s.tickets tid (fun row =>
                { row with
                  submitOutcome := .ambiguousSubmit
                  observedCents := Nat.max row.observedCents obs })
              recovery := .halted
              halted := true
              activeLeg1Tid := none }
          else
            s
      | none => s
  | .completeLeg1CancelRecovery leg1Tid dualProofValid =>
      match findTicket s.tickets leg1Tid with
      | some t =>
          if s.recovery = .leg1CancelRecovery leg1Tid ∧ t.phase = .leg1 ∧
             (t.submitOutcome = .accepted ∨ t.submitOutcome = .partialAccept) ∧
             (t.settlement = .openTicket ∨ t.settlement = .postponed) then
            if dualProofValid then
              { s with
                tickets := updateTicket s.tickets leg1Tid (fun row =>
                  { row with settlement := .stornoConfirmed })
                recovery := .running }
            else
              { s with recovery := .halted, halted := true }
          else
            s
      | none => s
  | .reconcileTicket tid outcome grossCents hasIndependentCredit =>
      match findTicket s.tickets tid with
      | some t =>
          if t.submitOutcome = .accepted ∨ t.submitOutcome = .partialAccept then
            match outcome with
            | .postponed =>
                if t.settlement = .openTicket ∧ grossCents = 0 ∧ hasIndependentCredit = false then
                  { s with
                    tickets := updateTicket s.tickets tid (fun row =>
                      { row with settlement := .postponed }) }
                else
                  s
            | .lost =>
                if (t.settlement = .openTicket ∨ t.settlement = .postponed) ∧
                   grossCents = 0 ∧ hasIndependentCredit = false then
                  { s with
                    tickets := updateTicket s.tickets tid (fun row =>
                      { row with settlement := .lost })
                    realizedPnl := s.realizedPnl - Int.ofNat t.acceptedCents }
                else
                  s
            | .won =>
                if (t.settlement = .openTicket ∨ t.settlement = .postponed) ∧
                   t.acceptedCents < grossCents ∧ hasIndependentCredit = true then
                  { s with
                    tickets := updateTicket s.tickets tid (fun row =>
                      { row with settlement := .won })
                    realizedPnl := s.realizedPnl + Int.ofNat grossCents - Int.ofNat t.acceptedCents }
                else
                  s
            | .void =>
                if (t.settlement = .openTicket ∨ t.settlement = .postponed) ∧
                   grossCents = t.acceptedCents ∧ hasIndependentCredit = true then
                  { s with
                    tickets := updateTicket s.tickets tid (fun row =>
                      { row with settlement := .void }) }
                else
                  s
            | .push =>
                if (t.settlement = .openTicket ∨ t.settlement = .postponed) ∧
                   grossCents = t.acceptedCents ∧ hasIndependentCredit = true then
                  { s with
                    tickets := updateTicket s.tickets tid (fun row =>
                      { row with settlement := .push }) }
                else
                  s
            | .refund =>
                if (t.settlement = .openTicket ∨ t.settlement = .postponed) ∧
                   grossCents = t.acceptedCents ∧ hasIndependentCredit = true then
                  { s with
                    tickets := updateTicket s.tickets tid (fun row =>
                      { row with settlement := .refund }) }
                else
                  s
            | .openTicket => s
            | .stornoConfirmed => s
          else
            s
      | none => s
  | .reconcileAmbiguous tid wasAccepted accCents =>
      match findTicket s.tickets tid with
      | some t =>
          if t.submitOutcome = .ambiguousSubmit then
            if wasAccepted then
              if 0 < accCents ∧ accCents = t.plannedCents then
                { s with
                  tickets := updateTicket s.tickets tid (fun row =>
                    { row with
                      submitOutcome := .accepted
                      settlement := .openTicket
                      acceptedCents := accCents }) }
              else
                s
            else
              { s with
                tickets := updateTicket s.tickets tid (fun row =>
                  { row with submitOutcome := .rejected, acceptedCents := 0 }) }
          else
            s
      | none => s
  | .processCrashRestart =>
      let hasUnresolved := hasUnresolvedOrPending s.tickets = true
      let inCancelRecovery := isLeg1CancelRecovery s.recovery = true
      let hasActive := s.activeLeg1Tid ≠ none
      let hasCrashGeneration := s.crashGeneration ≠ none
      let needsHalt := hasUnresolved ∨ inCancelRecovery ∨ hasActive ∨ hasCrashGeneration
      { s with
        tickets := mapTickets crashTicket s.tickets
        recovery :=
          if hasUnresolved then .halted
          else if inCancelRecovery then s.recovery
          else if hasActive ∨ hasCrashGeneration then .halted
          else s.recovery
        halted := if needsHalt then true else s.halted
        activeLeg1Tid := none
        crashGeneration :=
          if hasCrashGeneration then s.crashGeneration else s.activeLeg1Tid }
  | .acknowledgeHalt =>
      let hasCrashGeneration := s.crashGeneration ≠ none
      let canResume := noUnresolvedSubmit s.tickets = true ∧
        isLeg1CancelRecovery s.recovery = false ∧
        (¬ hasCrashGeneration ∨ globalWorstCaseExposure s.tickets = 0)
      { s with
        halted := false
        recovery := if canResume then .running else s.recovery
        crashGeneration := if canResume then none else s.crashGeneration }

/-- Multi-step execution of an arbitrary sequence of pilot ledger operations. -/
def runPilotLedgerOps (s : PilotLedgerState) : List PilotLedgerOp → PilotLedgerState
  | [] => s
  | op :: rest => runPilotLedgerOps (pilotLedgerStep s op) rest

/-! ### Private Helpers for Section 6 -/

private theorem sumBooksExposure_cons (t : PilotLedgerTicket) (rest : List PilotLedgerTicket)
    (bs : List PilotBook) :
    sumBooksExposure (t :: rest) bs =
      sumBooksExposure [t] bs + sumBooksExposure rest bs := by
  induction bs with
  | nil => rfl
  | cons b bs ih =>
    simp only [sumBooksExposure, bookWorstCaseExposure] at ih ⊢
    omega

private theorem sumBooksExposure_singleton_all (t : PilotLedgerTicket) :
    sumBooksExposure [t] allPilotBooks = ticketWorstCaseExposure t := by
  cases hb : t.book <;>
    simp [sumBooksExposure, allPilotBooks, bookWorstCaseExposure, hb]

private theorem bookWorstCaseExposure_map_le (f : PilotLedgerTicket → PilotLedgerTicket)
    (tickets : List PilotLedgerTicket) (b : PilotBook)
    (hbook : ∀ t, (f t).book = t.book)
    (hexp : ∀ t, ticketWorstCaseExposure (f t) ≤ ticketWorstCaseExposure t) :
    bookWorstCaseExposure (mapTickets f tickets) b ≤ bookWorstCaseExposure tickets b := by
  induction tickets with
  | nil => exact Nat.le_refl 0
  | cons t rest ih =>
    simp only [mapTickets, bookWorstCaseExposure, hbook t]
    have h1 := hexp t
    split <;> omega

private theorem globalWorstCaseExposure_map_le (f : PilotLedgerTicket → PilotLedgerTicket)
    (tickets : List PilotLedgerTicket)
    (hexp : ∀ t, ticketWorstCaseExposure (f t) ≤ ticketWorstCaseExposure t) :
    globalWorstCaseExposure (mapTickets f tickets) ≤ globalWorstCaseExposure tickets := by
  induction tickets with
  | nil => exact Nat.le_refl 0
  | cons t rest ih =>
    simp only [mapTickets, globalWorstCaseExposure]
    have h1 := hexp t
    omega

private theorem bookWorstCaseExposure_map_eq (f : PilotLedgerTicket → PilotLedgerTicket)
    (tickets : List PilotLedgerTicket) (b : PilotBook)
    (hbook : ∀ t, (f t).book = t.book)
    (hexp : ∀ t, ticketWorstCaseExposure (f t) = ticketWorstCaseExposure t) :
    bookWorstCaseExposure (mapTickets f tickets) b = bookWorstCaseExposure tickets b := by
  induction tickets with
  | nil => rfl
  | cons t rest ih =>
    simp only [mapTickets, bookWorstCaseExposure, hbook t, hexp t, ih]

private theorem globalWorstCaseExposure_map_eq (f : PilotLedgerTicket → PilotLedgerTicket)
    (tickets : List PilotLedgerTicket)
    (hexp : ∀ t, ticketWorstCaseExposure (f t) = ticketWorstCaseExposure t) :
    globalWorstCaseExposure (mapTickets f tickets) = globalWorstCaseExposure tickets := by
  induction tickets with
  | nil => rfl
  | cons t rest ih =>
    simp only [mapTickets, globalWorstCaseExposure, hexp t, ih]

private theorem bookWorstCaseExposure_updateTicket_le (tickets : List PilotLedgerTicket)
    (tid : Nat) (f : PilotLedgerTicket → PilotLedgerTicket) (t : PilotLedgerTicket)
    (b : PilotBook) (hfind : findTicket tickets tid = some t)
    (hbook : (f t).book = t.book)
    (hexp : ticketWorstCaseExposure (f t) ≤ ticketWorstCaseExposure t) :
    bookWorstCaseExposure (updateTicket tickets tid f) b ≤ bookWorstCaseExposure tickets b := by
  induction tickets with
  | nil => simp [findTicket] at hfind
  | cons hd rest ih =>
    simp only [findTicket] at hfind
    by_cases heq : hd.tid = tid
    · simp [heq] at hfind
      subst hfind
      simp only [updateTicket, if_pos heq, bookWorstCaseExposure, hbook]
      split <;> omega
    · simp [heq] at hfind
      simp only [updateTicket, if_neg heq, bookWorstCaseExposure]
      have hrest := ih hfind
      omega

private theorem globalWorstCaseExposure_updateTicket_le (tickets : List PilotLedgerTicket)
    (tid : Nat) (f : PilotLedgerTicket → PilotLedgerTicket) (t : PilotLedgerTicket)
    (hfind : findTicket tickets tid = some t)
    (hexp : ticketWorstCaseExposure (f t) ≤ ticketWorstCaseExposure t) :
    globalWorstCaseExposure (updateTicket tickets tid f) ≤ globalWorstCaseExposure tickets := by
  induction tickets with
  | nil => simp [findTicket] at hfind
  | cons hd rest ih =>
    simp only [findTicket] at hfind
    by_cases heq : hd.tid = tid
    · simp [heq] at hfind
      subst hfind
      simp only [updateTicket, if_pos heq, globalWorstCaseExposure]
      omega
    · simp [heq] at hfind
      simp only [updateTicket, if_neg heq, globalWorstCaseExposure]
      have hrest := ih hfind
      omega

private theorem bookWorstCaseExposure_updateTicket_eq (tickets : List PilotLedgerTicket)
    (tid : Nat) (f : PilotLedgerTicket → PilotLedgerTicket) (t : PilotLedgerTicket)
    (b : PilotBook) (hfind : findTicket tickets tid = some t)
    (hbook : (f t).book = t.book)
    (hexp : ticketWorstCaseExposure (f t) = ticketWorstCaseExposure t) :
    bookWorstCaseExposure (updateTicket tickets tid f) b = bookWorstCaseExposure tickets b := by
  induction tickets with
  | nil => simp [findTicket] at hfind
  | cons hd rest ih =>
    simp only [findTicket] at hfind
    by_cases heq : hd.tid = tid
    · simp [heq] at hfind
      subst hfind
      simp only [updateTicket, if_pos heq, bookWorstCaseExposure, hbook, hexp]
    · simp [heq] at hfind
      simp only [updateTicket, if_neg heq, bookWorstCaseExposure, ih hfind]

private theorem globalWorstCaseExposure_updateTicket_eq (tickets : List PilotLedgerTicket)
    (tid : Nat) (f : PilotLedgerTicket → PilotLedgerTicket) (t : PilotLedgerTicket)
    (hfind : findTicket tickets tid = some t)
    (hexp : ticketWorstCaseExposure (f t) = ticketWorstCaseExposure t) :
    globalWorstCaseExposure (updateTicket tickets tid f) = globalWorstCaseExposure tickets := by
  induction tickets with
  | nil => simp [findTicket] at hfind
  | cons hd rest ih =>
    simp only [findTicket] at hfind
    by_cases heq : hd.tid = tid
    · simp [heq] at hfind
      subst hfind
      simp only [updateTicket, if_pos heq, globalWorstCaseExposure, hexp]
    · simp [heq] at hfind
      simp only [updateTicket, if_neg heq, globalWorstCaseExposure, ih hfind]

private theorem updateTicket_caps_preserved (s : PilotLedgerState) (tid : Nat)
    (f : PilotLedgerTicket → PilotLedgerTicket) (t : PilotLedgerTicket)
    (hfind : findTicket s.tickets tid = some t)
    (hcaps : s.capsOk)
    (hbook : (f t).book = t.book)
    (hexp : ticketWorstCaseExposure (f t) ≤ ticketWorstCaseExposure t) :
    (∀ b : PilotBook, bookWorstCaseExposure (updateTicket s.tickets tid f) b ≤ s.bookCap b) ∧
    globalWorstCaseExposure (updateTicket s.tickets tid f) ≤ s.globalCap := by
  constructor
  · intro b
    exact Nat.le_trans (bookWorstCaseExposure_updateTicket_le s.tickets tid f t b hfind hbook hexp)
      (hcaps.1 b)
  · exact Nat.le_trans (globalWorstCaseExposure_updateTicket_le s.tickets tid f t hfind hexp)
      hcaps.2

private theorem findTicket_updateTicket_some (tickets : List PilotLedgerTicket) (tid : Nat)
    (f : PilotLedgerTicket → PilotLedgerTicket) (t : PilotLedgerTicket)
    (hfind : findTicket tickets tid = some t)
    (htid : ∀ r, (f r).tid = r.tid) :
    findTicket (updateTicket tickets tid f) tid = some (f t) := by
  induction tickets with
  | nil =>
    simp [findTicket] at hfind
  | cons hd rest ih =>
    simp only [findTicket] at hfind
    by_cases heq : hd.tid = tid
    · simp [heq] at hfind
      subst hfind
      simp [updateTicket, findTicket, htid hd, heq]
    · simp [heq] at hfind
      simp only [updateTicket, findTicket, heq, if_false]
      exact ih hfind

private theorem ticketWorstCaseExposure_crashTicket (t : PilotLedgerTicket) :
    ticketWorstCaseExposure (crashTicket t) = ticketWorstCaseExposure t := by
  unfold crashTicket
  split
  · rename_i hpend
    simp [ticketWorstCaseExposure, hpend]
  · rfl

private theorem crashTicket_idempotent (t : PilotLedgerTicket) :
    crashTicket (crashTicket t) = crashTicket t := by
  unfold crashTicket
  by_cases h : t.submitOutcome = .pending
  · simp [h]
  · simp [h]

private theorem mapTickets_crashTicket_idempotent (tickets : List PilotLedgerTicket) :
    mapTickets crashTicket (mapTickets crashTicket tickets) = mapTickets crashTicket tickets := by
  induction tickets with
  | nil => rfl
  | cons t rest ih =>
    simp only [mapTickets, crashTicket_idempotent, ih]

private theorem isUnresolvedSubmit_crashTicket (t : PilotLedgerTicket) :
    isUnresolvedSubmit (crashTicket t) = isUnresolvedSubmit t := by
  unfold crashTicket
  split
  · rename_i hpend
    simp [isUnresolvedSubmit, hpend]
  · rfl

private theorem hasUnresolvedOrPending_map_crash (tickets : List PilotLedgerTicket) :
    hasUnresolvedOrPending (mapTickets crashTicket tickets) = hasUnresolvedOrPending tickets := by
  induction tickets with
  | nil => rfl
  | cons t rest ih =>
    simp only [mapTickets, hasUnresolvedOrPending, isUnresolvedSubmit_crashTicket, ih]

private theorem noUnresolvedSubmit_eq_false_of_mem (tickets : List PilotLedgerTicket)
    (t : PilotLedgerTicket) (hmem : ListMem t tickets)
    (hunres : isUnresolvedSubmit t = true) :
    noUnresolvedSubmit tickets = false := by
  induction hmem with
  | head xs =>
    simp [noUnresolvedSubmit, hunres]
  | tail y _ ih =>
    simp [noUnresolvedSubmit, ih]

private theorem hasUnresolvedOrPending_eq_true_of_mem (tickets : List PilotLedgerTicket)
    (t : PilotLedgerTicket) (hmem : ListMem t tickets)
    (hunres : isUnresolvedSubmit t = true) :
    hasUnresolvedOrPending tickets = true := by
  induction hmem with
  | head xs =>
    simp [hasUnresolvedOrPending, hunres]
  | tail y _ ih =>
    simp [hasUnresolvedOrPending, ih]

private theorem listMem_mapTickets {f : PilotLedgerTicket → PilotLedgerTicket}
    {t : PilotLedgerTicket} {tickets : List PilotLedgerTicket}
    (hmem : ListMem t tickets) : ListMem (f t) (mapTickets f tickets) := by
  induction hmem with
  | head xs => exact ListMem.head (mapTickets f xs)
  | tail y _ ih => exact ListMem.tail (f y) ih

private theorem listMem_of_mapTickets {f : PilotLedgerTicket → PilotLedgerTicket}
    {t' : PilotLedgerTicket} {tickets : List PilotLedgerTicket}
    (hmem : ListMem t' (mapTickets f tickets)) :
    ∃ t, ListMem t tickets ∧ f t = t' := by
  induction tickets with
  | nil =>
    cases hmem
  | cons hd rest ih =>
    cases hmem with
    | head _ =>
      exact ⟨hd, ListMem.head rest, rfl⟩
    | tail _ htail =>
      let ⟨t, htmem, hteq⟩ := ih htail
      exact ⟨t, ListMem.tail hd htmem, hteq⟩

private theorem listMem_updateTicket_fixed (tickets : List PilotLedgerTicket) (tid : Nat)
    (f : PilotLedgerTicket → PilotLedgerTicket) (t : PilotLedgerTicket)
    (hmem : ListMem t tickets) (hfix : t.tid = tid → f t = t) :
    ListMem t (updateTicket tickets tid f) := by
  induction hmem with
  | head xs =>
    simp only [updateTicket]
    by_cases heq : t.tid = tid
    · simp [heq, hfix heq]
      exact ListMem.head _
    · simp [heq]
      exact ListMem.head _
  | tail y _ ih =>
    simp only [updateTicket]
    by_cases hy : y.tid = tid
    · simp only [if_pos hy]
      exact ListMem.tail (f y) (by assumption)
    · simp only [if_neg hy]
      exact ListMem.tail y ih

private theorem ticketWorstCaseExposure_le_book (tickets : List PilotLedgerTicket)
    (t : PilotLedgerTicket) (hmem : ListMem t tickets) :
    ticketWorstCaseExposure t ≤ bookWorstCaseExposure tickets t.book := by
  induction hmem with
  | head xs =>
    simp [bookWorstCaseExposure]
  | tail y _ ih =>
    simp only [bookWorstCaseExposure]
    by_cases hb : y.book = t.book
    · simp only [if_pos hb]
      omega
    · simp only [if_neg hb]
      omega

private theorem ticketWorstCaseExposure_le_global (tickets : List PilotLedgerTicket)
    (t : PilotLedgerTicket) (hmem : ListMem t tickets) :
    ticketWorstCaseExposure t ≤ globalWorstCaseExposure tickets := by
  induction hmem with
  | head xs =>
    simp only [globalWorstCaseExposure]
    omega
  | tail y _ ih =>
    simp only [globalWorstCaseExposure]
    omega

private theorem keyClaimed_append_left (keys extra : List (Nat × SubmitPhase))
    (oppHash : Nat) (phase : SubmitPhase)
    (h : keyClaimed keys oppHash phase = true) :
    keyClaimed (keys ++ extra) oppHash phase = true := by
  induction keys with
  | nil =>
    simp [keyClaimed] at h
  | cons kp rest ih =>
    cases kp with
    | mk h0 p0 =>
      simp only [List.cons_append, keyClaimed] at h ⊢
      by_cases heq : h0 = oppHash ∧ p0 = phase
      · simp [heq]
      · simp [heq] at h ⊢
        exact ih h

private theorem listMem_updateTicket_of_find_ne (tickets : List PilotLedgerTicket) (tid : Nat)
    (f : PilotLedgerTicket → PilotLedgerTicket) (t0 t : PilotLedgerTicket)
    (hfind : findTicket tickets tid = some t0)
    (hmem : ListMem t tickets) (hne : t ≠ t0) :
    ListMem t (updateTicket tickets tid f) := by
  induction hmem with
  | head xs =>
    simp only [findTicket] at hfind
    by_cases heq : t.tid = tid
    · simp [heq] at hfind
      exact absurd hfind hne
    · simp only [updateTicket, if_neg heq]
      exact ListMem.head _
  | tail y htail ih =>
    simp only [findTicket] at hfind
    by_cases hy : y.tid = tid
    · simp only [updateTicket, if_pos hy]
      exact ListMem.tail (f y) htail
    · simp only [hy, if_false] at hfind
      simp only [updateTicket, if_neg hy]
      exact ListMem.tail y (ih hfind)

private theorem claimLeg1_blocked_of_unresolved (s : PilotLedgerState)
    (hno : noUnresolvedSubmit s.tickets = false)
    (tid oppHash : Nat) (b1 b2 : PilotBook) (s1 s2 : Nat) :
    pilotLedgerStep s (.claimLeg1 tid oppHash b1 b2 s1 s2) = s := by
  unfold pilotLedgerStep
  simp [hno]

private theorem claimLeg2_blocked_of_unresolved (s : PilotLedgerState)
    (hno : noUnresolvedSubmit s.tickets = false)
    (tid oppHash leg1Tid : Nat) (b2 : PilotBook) (s2 : Nat) :
    pilotLedgerStep s (.claimLeg2 tid oppHash leg1Tid b2 s2) = s := by
  dsimp only [pilotLedgerStep]
  cases hf : findTicket s.tickets leg1Tid with
  | none => simp
  | some t1 => simp [hno]

private theorem claimLeg2_blocked_of_partial (s : PilotLedgerState)
    (leg1Tid : Nat) (t1 : PilotLedgerTicket)
    (hfind : findTicket s.tickets leg1Tid = some t1)
    (hpart : t1.submitOutcome = .partialAccept)
    (tid oppHash : Nat) (b2 : PilotBook) (s2 : Nat) :
    pilotLedgerStep s (.claimLeg2 tid oppHash leg1Tid b2 s2) = s := by
  dsimp only [pilotLedgerStep]
  simp [hfind, hpart]

private theorem claimLeg1_blocked_of_recovery_ne (s : PilotLedgerState)
    (hrec : s.recovery ≠ .running)
    (tid oppHash : Nat) (b1 b2 : PilotBook) (s1 s2 : Nat) :
    pilotLedgerStep s (.claimLeg1 tid oppHash b1 b2 s1 s2) = s := by
  dsimp only [pilotLedgerStep]
  simp [hrec]

private theorem claimLeg2_blocked_of_recovery_ne (s : PilotLedgerState)
    (hrec : s.recovery ≠ .running)
    (tid oppHash leg1Tid : Nat) (b2 : PilotBook) (s2 : Nat) :
    pilotLedgerStep s (.claimLeg2 tid oppHash leg1Tid b2 s2) = s := by
  dsimp only [pilotLedgerStep]
  cases hf : findTicket s.tickets leg1Tid with
  | none => simp
  | some t1 => simp [hrec]

private theorem pilotLedgerStep_claimedKeys_prefix (s : PilotLedgerState) (op : PilotLedgerOp) :
    ∃ extra, (pilotLedgerStep s op).claimedKeys = s.claimedKeys ++ extra := by
  cases op with
  | claimLeg1 tid oppHash b1 b2 s1 s2 =>
    dsimp only [pilotLedgerStep]
    split
    · exact ⟨[(oppHash, .leg1)], rfl⟩
    · exact ⟨[], by simp⟩
  | resolveLeg1Accepted tid acc =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact ⟨[], by simp⟩
    | some t => simp only [hf]; split <;> exact ⟨[], by simp⟩
  | resolveLeg1PartialAccept tid acc cancelWindowOpen =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact ⟨[], by simp⟩
    | some t => simp only [hf]; split <;> exact ⟨[], by simp⟩
  | resolveLeg1Rejected tid =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact ⟨[], by simp⟩
    | some t => simp only [hf]; split <;> exact ⟨[], by simp⟩
  | resolveLeg1Ambiguous tid obs =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact ⟨[], by simp⟩
    | some t => simp only [hf]; split <;> exact ⟨[], by simp⟩
  | claimLeg2 tid oppHash leg1Tid b2 s2 =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets leg1Tid with
    | none => exact ⟨[], by simp⟩
    | some t1 =>
      simp only [hf]
      split
      · exact ⟨[(oppHash, .leg2)], rfl⟩
      · exact ⟨[], by simp⟩
  | resolveLeg2Accepted tid acc =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact ⟨[], by simp⟩
    | some t => simp only [hf]; split <;> exact ⟨[], by simp⟩
  | resolveLeg2Rejected tid cancelWindowOpen =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact ⟨[], by simp⟩
    | some t =>
      simp only [hf]
      split <;> cases t.leg1Tid <;> exact ⟨[], by simp⟩
  | resolveLeg2PartialAccept tid acc =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact ⟨[], by simp⟩
    | some t => simp only [hf]; split <;> exact ⟨[], by simp⟩
  | resolveLeg2Ambiguous tid obs =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact ⟨[], by simp⟩
    | some t => simp only [hf]; split <;> exact ⟨[], by simp⟩
  | completeLeg1CancelRecovery leg1Tid dualProofValid =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets leg1Tid with
    | none => exact ⟨[], by simp⟩
    | some t =>
      simp only [hf]
      split
      · cases dualProofValid <;> exact ⟨[], by simp⟩
      · exact ⟨[], by simp⟩
  | reconcileTicket tid outcome grossCents hasIndependentCredit =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact ⟨[], by simp⟩
    | some t =>
      simp only [hf]
      split
      · cases outcome <;> dsimp only <;> (try split) <;> exact ⟨[], by simp⟩
      · exact ⟨[], by simp⟩
  | reconcileAmbiguous tid wasAccepted accCents =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact ⟨[], by simp⟩
    | some t =>
      simp only [hf]
      split
      · cases wasAccepted with
        | false => exact ⟨[], by simp⟩
        | true => simp only [if_true]; split <;> exact ⟨[], by simp⟩
      · exact ⟨[], by simp⟩
  | processCrashRestart =>
    exact ⟨[], by simp [pilotLedgerStep]⟩
  | acknowledgeHalt =>
    exact ⟨[], by simp [pilotLedgerStep]⟩

private def notReconcileFor (tid : Nat) : PilotLedgerOp → Prop
  | .reconcileAmbiguous t _ _ => t ≠ tid
  | _ => True

private theorem findTicket_tid_eq (tickets : List PilotLedgerTicket) (tid : Nat)
    (t0 : PilotLedgerTicket) (hf : findTicket tickets tid = some t0) : t0.tid = tid := by
  induction tickets with
  | nil => simp [findTicket] at hf
  | cons hd rest ih =>
    simp only [findTicket] at hf
    by_cases hhd : hd.tid = tid
    · simp [hhd] at hf; rw [← hf]; exact hhd
    · simp [hhd] at hf; exact ih hf

private theorem ambiguous_mem_preserved_step (s : PilotLedgerState) (op : PilotLedgerOp)
    (t : PilotLedgerTicket) (hmem : ListMem t s.tickets)
    (hamb : t.submitOutcome = .ambiguousSubmit)
    (hop : notReconcileFor t.tid op) :
    ListMem t (pilotLedgerStep s op).tickets := by
  have hunres : isUnresolvedSubmit t = true := by simp [isUnresolvedSubmit, hamb]
  have hno : noUnresolvedSubmit s.tickets = false :=
    noUnresolvedSubmit_eq_false_of_mem s.tickets t hmem hunres
  cases op with
  | claimLeg1 tid oppHash b1 b2 s1 s2 =>
    rw [claimLeg1_blocked_of_unresolved s hno]
    exact hmem
  | claimLeg2 tid oppHash leg1Tid b2 s2 =>
    rw [claimLeg2_blocked_of_unresolved s hno]
    exact hmem
  | resolveLeg1Accepted tid acc =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact hmem
    | some t0 =>
      simp only [hf]
      split
      · rename_i hg
        have hne : t ≠ t0 := fun heq => by rw [heq, hg.2.1] at hamb; cases hamb
        exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
      · exact hmem
  | resolveLeg1PartialAccept tid acc cancelWindowOpen =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact hmem
    | some t0 =>
      simp only [hf]
      split
      · rename_i hg
        have hne : t ≠ t0 := fun heq => by rw [heq, hg.2.1] at hamb; cases hamb
        exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
      · exact hmem
  | resolveLeg1Rejected tid =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact hmem
    | some t0 =>
      simp only [hf]
      split
      · rename_i hg
        have hne : t ≠ t0 := fun heq => by rw [heq, hg.2] at hamb; cases hamb
        exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
      · exact hmem
  | resolveLeg1Ambiguous tid obs =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact hmem
    | some t0 =>
      simp only [hf]
      split
      · rename_i hg
        have hne : t ≠ t0 := fun heq => by rw [heq, hg.2.1] at hamb; cases hamb
        exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
      · exact hmem
  | resolveLeg2Accepted tid acc =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact hmem
    | some t0 =>
      simp only [hf]
      split
      · rename_i hg
        have hne : t ≠ t0 := fun heq => by rw [heq, hg.2.1] at hamb; cases hamb
        exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
      · exact hmem
  | resolveLeg2Rejected tid cancelWindowOpen =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact hmem
    | some t0 =>
      simp only [hf]
      split
      · rename_i hg
        have hne : t ≠ t0 := fun heq => by rw [heq, hg.2] at hamb; cases hamb
        cases t0.leg1Tid <;> exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
      · exact hmem
  | resolveLeg2PartialAccept tid acc =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact hmem
    | some t0 =>
      simp only [hf]
      split
      · rename_i hg
        have hne : t ≠ t0 := fun heq => by rw [heq, hg.2.1] at hamb; cases hamb
        exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
      · exact hmem
  | resolveLeg2Ambiguous tid obs =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact hmem
    | some t0 =>
      simp only [hf]
      split
      · rename_i hg
        have hne : t ≠ t0 := fun heq => by rw [heq, hg.2.1] at hamb; cases hamb
        exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
      · exact hmem
  | completeLeg1CancelRecovery leg1Tid dualProofValid =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets leg1Tid with
    | none => exact hmem
    | some t0 =>
      simp only [hf]
      split
      · rename_i hg
        have hne : t ≠ t0 := by
          intro heq
          rw [heq] at hamb
          cases hg.2.2.1 with
          | inl ha => rw [ha] at hamb; cases hamb
          | inr hp => rw [hp] at hamb; cases hamb
        cases dualProofValid
        · exact hmem
        · exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
      · exact hmem
  | reconcileTicket tid outcome grossCents hasIndependentCredit =>
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact hmem
    | some t0 =>
      simp only [hf]
      split
      · rename_i hg
        have hne : t ≠ t0 := by
          intro heq
          rw [heq] at hamb
          cases hg with
          | inl ha => rw [ha] at hamb; cases hamb
          | inr hp => rw [hp] at hamb; cases hamb
        cases outcome with
        | postponed =>
          dsimp only; split
          · exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
          · exact hmem
        | lost =>
          dsimp only; split
          · exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
          · exact hmem
        | won =>
          dsimp only; split
          · exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
          · exact hmem
        | void =>
          dsimp only; split
          · exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
          · exact hmem
        | push =>
          dsimp only; split
          · exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
          · exact hmem
        | refund =>
          dsimp only; split
          · exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
          · exact hmem
        | openTicket => exact hmem
        | stornoConfirmed => exact hmem
      · exact hmem
  | reconcileAmbiguous tid wasAccepted accCents =>
    dsimp only [notReconcileFor] at hop
    dsimp only [pilotLedgerStep]
    cases hf : findTicket s.tickets tid with
    | none => exact hmem
    | some t0 =>
      simp only [hf]
      split
      · have hne : t ≠ t0 := by
          intro heq
          rw [heq, findTicket_tid_eq s.tickets tid t0 hf] at hop
          exact hop rfl
        cases wasAccepted with
        | false =>
          exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
        | true =>
          simp only [if_true]
          split
          · exact listMem_updateTicket_of_find_ne _ _ _ t0 t hf hmem hne
          · exact hmem
      · exact hmem
  | processCrashRestart =>
    dsimp only [pilotLedgerStep]
    have hfix : crashTicket t = t := by simp [crashTicket, hamb]
    rw [← hfix]
    exact listMem_mapTickets hmem
  | acknowledgeHalt =>
    exact hmem

private theorem ambiguous_mem_preserved_trace (s : PilotLedgerState) (ops : List PilotLedgerOp)
    (t : PilotLedgerTicket) (hmem : ListMem t s.tickets)
    (hamb : t.submitOutcome = .ambiguousSubmit)
    (hnorec : ∀ wasAcc acc, ¬ ListMem (.reconcileAmbiguous t.tid wasAcc acc) ops) :
    ListMem t (runPilotLedgerOps s ops).tickets := by
  induction ops generalizing s with
  | nil => exact hmem
  | cons op rest ih =>
    have hop : notReconcileFor t.tid op := by
      cases op with
      | reconcileAmbiguous tid wasAcc acc =>
        dsimp only [notReconcileFor]
        intro heq
        subst heq
        exact hnorec wasAcc acc (ListMem.head rest)
      | _ => trivial
    have hmem' := ambiguous_mem_preserved_step s op t hmem hamb hop
    have hnorec' : ∀ wasAcc acc, ¬ ListMem (.reconcileAmbiguous t.tid wasAcc acc) rest := by
      intro wasAcc acc hm
      exact hnorec wasAcc acc (ListMem.tail op hm)
    exact ih (pilotLedgerStep s op) hmem' hnorec'

/-! ### Required Public Theorems (Section 6) -/

/-- **1. Positive End-to-End Witness**: claim & accept a 2-leg Fortuna/Nike arb
    (30 EUR + 20 EUR), confirm exact midpoint exposure (3000 + 2000 = 5000) within
    caps, then settle Leg 1 as `won` (54 EUR gross with independent credit) and
    Leg 2 as `lost`, yielding `0` final exposure and exact `realizedPnl = 400`. -/
theorem pilotLedger_hedged_and_settled_witness :
    let cap : PilotBook → Nat := fun _ => 5000
    let s0 := PilotLedgerState.init cap 10000
    let mid := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1Accepted 1 3000,
      .claimLeg2 2 100 1 .nike 2000,
      .resolveLeg2Accepted 2 2000
    ]
    let fin := runPilotLedgerOps mid [
      .reconcileTicket 1 .won 5400 true,
      .reconcileTicket 2 .lost 0 false
    ]
    mid.halted = false ∧
    mid.recovery = .running ∧
    bookWorstCaseExposure mid.tickets .fortuna = 3000 ∧
    bookWorstCaseExposure mid.tickets .nike = 2000 ∧
    globalWorstCaseExposure mid.tickets = 5000 ∧
    mid.capsOk ∧
    fin.halted = false ∧
    fin.recovery = .running ∧
    bookWorstCaseExposure fin.tickets .fortuna = 0 ∧
    bookWorstCaseExposure fin.tickets .nike = 0 ∧
    globalWorstCaseExposure fin.tickets = 0 ∧
    fin.realizedPnl = 400 ∧
    fin.capsOk := by
  refine ⟨by decide, by decide, by decide, by decide, by decide, ?_,
          by decide, by decide, by decide, by decide, by decide, by decide, ?_⟩
  · constructor
    · intro b; cases b <;> decide
    · decide
  · constructor
    · intro b; cases b <;> decide
    · decide

/-- **2. Global Exposure Equals Sum of All Books**: for every ticket list,
    `globalWorstCaseExposure` equals the sum of `bookWorstCaseExposure` over all
    six canonical SK bookmakers. -/
theorem pilotLedger_global_eq_sum_books (tickets : List PilotLedgerTicket) :
    globalWorstCaseExposure tickets = sumBooksExposure tickets allPilotBooks := by
  induction tickets with
  | nil => rfl
  | cons t rest ih =>
    rw [globalWorstCaseExposure, sumBooksExposure_cons, sumBooksExposure_singleton_all, ih]

/-- **3. Single-Step Exposure Cap Conservation**: every transition in
    `pilotLedgerStep` preserves both per-bookmaker caps and the global cap. -/
theorem pilotLedger_caps_preserved_step (s : PilotLedgerState) (op : PilotLedgerOp)
    (hcaps : s.capsOk) : (pilotLedgerStep s op).capsOk := by
  cases op with
  | claimLeg1 tid oppHash b1 b2 s1 s2 =>
    dsimp only [pilotLedgerStep]
    split
    · rename_i hg
      let ⟨_, _, _, _, _, _, _, _, _, _, hcap1, _, hglob⟩ := hg
      constructor
      · intro b
        simp only [bookWorstCaseExposure, ticketWorstCaseExposure, Nat.max_zero]
        by_cases hb : b1 = b
        · subst hb
          simp only [if_true]
          omega
        · simp only [if_neg hb, Nat.zero_add]
          exact hcaps.1 b
      · simp only [globalWorstCaseExposure, ticketWorstCaseExposure, Nat.max_zero]
        omega
    · exact hcaps
  | resolveLeg1Accepted tid acc =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets tid with
    | none => exact hcaps
    | some t =>
      simp only [hfind]
      split
      · rename_i hg
        exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
          simp [ticketWorstCaseExposure, hg.2.1]; simp only [Nat.max_def]; split <;> omega)
      · exact hcaps
  | resolveLeg1PartialAccept tid acc cancelWindowOpen =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets tid with
    | none => exact hcaps
    | some t =>
      simp only [hfind]
      split
      · rename_i hg
        exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
          simp [ticketWorstCaseExposure, hg.2.1]; simp only [Nat.max_def]; split <;> omega)
      · exact hcaps
  | resolveLeg1Rejected tid =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets tid with
    | none => exact hcaps
    | some t =>
      simp only [hfind]
      split
      · exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
          simp [ticketWorstCaseExposure])
      · exact hcaps
  | resolveLeg1Ambiguous tid obs =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets tid with
    | none => exact hcaps
    | some t =>
      simp only [hfind]
      split
      · rename_i hg
        exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
          simp [ticketWorstCaseExposure, hg.2.1]; simp only [Nat.max_def]
          split <;> split <;> (try split) <;> omega)
      · exact hcaps
  | claimLeg2 tid oppHash leg1Tid b2 s2 =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets leg1Tid with
    | none => exact hcaps
    | some t1 =>
      simp only [hfind]
      split
      · rename_i hg
        let ⟨_, _, _, _, _, _, _, _, _, _, _, _, _, hcap2, hglob⟩ := hg
        constructor
        · intro b
          simp only [bookWorstCaseExposure, ticketWorstCaseExposure, Nat.max_zero]
          by_cases hb : b2 = b
          · subst hb
            simp only [if_true]
            omega
          · simp only [if_neg hb, Nat.zero_add]
            exact hcaps.1 b
        · simp only [globalWorstCaseExposure, ticketWorstCaseExposure, Nat.max_zero]
          omega
      · exact hcaps
  | resolveLeg2Accepted tid acc =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets tid with
    | none => exact hcaps
    | some t =>
      simp only [hfind]
      split
      · rename_i hg
        exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
          simp [ticketWorstCaseExposure, hg.2.1]; simp only [Nat.max_def]; split <;> omega)
      · exact hcaps
  | resolveLeg2Rejected tid cancelWindowOpen =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets tid with
    | none => exact hcaps
    | some t =>
      simp only [hfind]
      split
      · cases t.leg1Tid <;>
          exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
            simp [ticketWorstCaseExposure])
      · exact hcaps
  | resolveLeg2PartialAccept tid acc =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets tid with
    | none => exact hcaps
    | some t =>
      simp only [hfind]
      split
      · rename_i hg
        exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
          simp [ticketWorstCaseExposure, hg.2.1]; simp only [Nat.max_def]; split <;> omega)
      · exact hcaps
  | resolveLeg2Ambiguous tid obs =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets tid with
    | none => exact hcaps
    | some t =>
      simp only [hfind]
      split
      · rename_i hg
        exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
          simp [ticketWorstCaseExposure, hg.2.1]; simp only [Nat.max_def]
          split <;> split <;> (try split) <;> omega)
      · exact hcaps
  | completeLeg1CancelRecovery leg1Tid dualProofValid =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets leg1Tid with
    | none => exact hcaps
    | some t =>
      simp only [hfind]
      split
      · rename_i hg
        cases dualProofValid
        · exact hcaps
        · exact updateTicket_caps_preserved s leg1Tid _ t hfind hcaps rfl (by
            cases hg.2.2.1 with
            | inl h => simp [ticketWorstCaseExposure, h]
            | inr h => simp [ticketWorstCaseExposure, h])
      · exact hcaps
  | reconcileTicket tid outcome grossCents hasIndependentCredit =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets tid with
    | none => exact hcaps
    | some t =>
      simp only [hfind]
      split
      · rename_i hacc
        cases outcome with
        | postponed =>
          dsimp only; split
          · rename_i hg
            exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
              cases hacc with
              | inl h => simp [ticketWorstCaseExposure, h, hg.1]
              | inr h => simp [ticketWorstCaseExposure, h, hg.1])
          · exact hcaps
        | lost =>
          dsimp only; split
          · exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
              cases hacc with
              | inl h => simp [ticketWorstCaseExposure, h]
              | inr h => simp [ticketWorstCaseExposure, h])
          · exact hcaps
        | won =>
          dsimp only; split
          · exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
              cases hacc with
              | inl h => simp [ticketWorstCaseExposure, h]
              | inr h => simp [ticketWorstCaseExposure, h])
          · exact hcaps
        | void =>
          dsimp only; split
          · exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
              cases hacc with
              | inl h => simp [ticketWorstCaseExposure, h]
              | inr h => simp [ticketWorstCaseExposure, h])
          · exact hcaps
        | push =>
          dsimp only; split
          · exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
              cases hacc with
              | inl h => simp [ticketWorstCaseExposure, h]
              | inr h => simp [ticketWorstCaseExposure, h])
          · exact hcaps
        | refund =>
          dsimp only; split
          · exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
              cases hacc with
              | inl h => simp [ticketWorstCaseExposure, h]
              | inr h => simp [ticketWorstCaseExposure, h])
          · exact hcaps
        | openTicket => exact hcaps
        | stornoConfirmed => exact hcaps
      · exact hcaps
  | reconcileAmbiguous tid wasAccepted accCents =>
    dsimp only [pilotLedgerStep]
    cases hfind : findTicket s.tickets tid with
    | none => exact hcaps
    | some t =>
      simp only [hfind]
      split
      · rename_i hamb
        cases wasAccepted with
        | false =>
          exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
            simp [ticketWorstCaseExposure])
        | true =>
          simp only [if_true]
          split
          · rename_i hacc
            exact updateTicket_caps_preserved s tid _ t hfind hcaps rfl (by
              simp [ticketWorstCaseExposure, hamb]
              simp only [Nat.max_def]
              split <;> omega)
          · exact hcaps
      · exact hcaps
  | processCrashRestart =>
    dsimp only [pilotLedgerStep]
    constructor
    · intro b
      rw [bookWorstCaseExposure_map_eq crashTicket s.tickets b
        (fun row => by unfold crashTicket; split <;> rfl)
        ticketWorstCaseExposure_crashTicket]
      exact hcaps.1 b
    · rw [globalWorstCaseExposure_map_eq crashTicket s.tickets
        ticketWorstCaseExposure_crashTicket]
      exact hcaps.2
  | acknowledgeHalt =>
    exact hcaps

/-- **4. Multi-Step Exposure Cap Conservation**: ANY arbitrary trace of pilot ledger
    operations (including crashes, restarts, partial fills, ambiguous submits, and
    reconciliations) preserves all per-bookmaker caps and the global cap. -/
theorem pilotLedger_caps_preserved_trace (s : PilotLedgerState) (ops : List PilotLedgerOp)
    (hcaps : s.capsOk) : (runPilotLedgerOps s ops).capsOk := by
  induction ops generalizing s with
  | nil => exact hcaps
  | cons op rest ih =>
    exact ih (pilotLedgerStep s op) (pilotLedger_caps_preserved_step s op hcaps)

/-- **5. Postponement Never Releases Exposure**: postponing an open accepted or
    partial-accept ticket preserves ticket exposure, per-bookmaker exposure, global
    exposure, and `realizedPnl` unchanged. -/
theorem pilotLedger_postponed_preserves_exposure (s : PilotLedgerState) (tid : Nat)
    (t : PilotLedgerTicket)
    (hfind : findTicket s.tickets tid = some t)
    (hacc : t.submitOutcome = .accepted ∨ t.submitOutcome = .partialAccept)
    (hopen : t.settlement = .openTicket) :
    let s' := pilotLedgerStep s (.reconcileTicket tid .postponed 0 false)
    findTicket s'.tickets tid = some { t with settlement := .postponed } ∧
    ticketWorstCaseExposure { t with settlement := .postponed } = ticketWorstCaseExposure t ∧
    (∀ b : PilotBook, bookWorstCaseExposure s'.tickets b = bookWorstCaseExposure s.tickets b) ∧
    globalWorstCaseExposure s'.tickets = globalWorstCaseExposure s.tickets ∧
    s'.realizedPnl = s.realizedPnl := by
  have hstep : pilotLedgerStep s (.reconcileTicket tid .postponed 0 false) =
      { s with tickets := updateTicket s.tickets tid (fun row =>
          { row with settlement := .postponed }) } := by
    simp [pilotLedgerStep, hfind, hacc, hopen]
  have hpost_eq :
      ticketWorstCaseExposure { t with settlement := .postponed } =
        ticketWorstCaseExposure t := by
    cases hacc with
    | inl h => simp [ticketWorstCaseExposure, h, hopen]
    | inr h => simp [ticketWorstCaseExposure, h, hopen]
  have hfind_post : findTicket (updateTicket s.tickets tid (fun row =>
      { row with settlement := .postponed })) tid =
      some { t with settlement := .postponed } :=
    findTicket_updateTicket_some s.tickets tid _ t hfind (fun _ => rfl)
  dsimp only
  rw [hstep]
  refine ⟨hfind_post, hpost_eq, ?_, ?_, rfl⟩
  · intro b
    exact bookWorstCaseExposure_updateTicket_eq s.tickets tid _ t b hfind rfl hpost_eq
  · exact globalWorstCaseExposure_updateTicket_eq s.tickets tid _ t hfind hpost_eq

/-- **6. Settlement Without Independent Credit Is a Strict No-Op**: attempting to
    reconcile `won`, `void`, `push`, or `refund` with `hasIndependentCredit = false`
    leaves the entire state (tickets, exposure, and `realizedPnl`) strictly unchanged. -/
theorem pilotLedger_settlement_without_credit_preserves_exposure
    (s : PilotLedgerState) (tid grossCents : Nat) (outcome : TicketSettlement)
    (hout : outcome = .won ∨ outcome = .void ∨ outcome = .push ∨ outcome = .refund) :
    let s' := pilotLedgerStep s (.reconcileTicket tid outcome grossCents false)
    s' = s ∧
    globalWorstCaseExposure s'.tickets = globalWorstCaseExposure s.tickets ∧
    s'.realizedPnl = s.realizedPnl := by
  have heq : pilotLedgerStep s (.reconcileTicket tid outcome grossCents false) = s := by
    dsimp only [pilotLedgerStep]
    cases findTicket s.tickets tid with
    | none => rfl
    | some t =>
      split
      · cases hout with
        | inl hw => subst hw; simp
        | inr hr =>
          cases hr with
          | inl hv => subst hv; simp
          | inr hr2 =>
            cases hr2 with
            | inl hp => subst hp; simp
            | inr hf => subst hf; simp
      · rfl
  simp [heq]

/-- **7. Exact Settlement P&L Accounting**: every valid settlement updates
    `realizedPnl` by the exact integer minor-unit formula and zeroes exposure for
    terminal outcomes (`won`, `lost`, `void`, `push`, `refund`). -/
theorem pilotLedger_settlement_pnl_exact (s : PilotLedgerState) (tid : Nat)
    (t : PilotLedgerTicket)
    (hfind : findTicket s.tickets tid = some t)
    (hacc : t.submitOutcome = .accepted ∨ t.submitOutcome = .partialAccept)
    (hset : t.settlement = .openTicket ∨ t.settlement = .postponed) :
    (pilotLedgerStep s (.reconcileTicket tid .lost 0 false)).realizedPnl =
      s.realizedPnl - Int.ofNat t.acceptedCents ∧
    ticketWorstCaseExposure { t with settlement := .lost } = 0 ∧
    (∀ gross, t.acceptedCents < gross →
      (pilotLedgerStep s (.reconcileTicket tid .won gross true)).realizedPnl =
        s.realizedPnl + Int.ofNat gross - Int.ofNat t.acceptedCents ∧
      ticketWorstCaseExposure { t with settlement := .won } = 0) ∧
    (pilotLedgerStep s (.reconcileTicket tid .void t.acceptedCents true)).realizedPnl =
      s.realizedPnl ∧
    ticketWorstCaseExposure { t with settlement := .void } = 0 ∧
    (pilotLedgerStep s (.reconcileTicket tid .push t.acceptedCents true)).realizedPnl =
      s.realizedPnl ∧
    ticketWorstCaseExposure { t with settlement := .push } = 0 ∧
    (pilotLedgerStep s (.reconcileTicket tid .refund t.acceptedCents true)).realizedPnl =
      s.realizedPnl ∧
    ticketWorstCaseExposure { t with settlement := .refund } = 0 := by
  refine ⟨?_, ?_, ?_, ?_, ?_, ?_, ?_, ?_, ?_⟩
  · simp [pilotLedgerStep, hfind, hacc, hset]
  · cases hacc with
    | inl h => simp [ticketWorstCaseExposure, h]
    | inr h => simp [ticketWorstCaseExposure, h]
  · intro gross hlt
    constructor
    · simp [pilotLedgerStep, hfind, hacc, hset, hlt]
    · cases hacc with
      | inl h => simp [ticketWorstCaseExposure, h]
      | inr h => simp [ticketWorstCaseExposure, h]
  · simp [pilotLedgerStep, hfind, hacc, hset]
  · cases hacc with
    | inl h => simp [ticketWorstCaseExposure, h]
    | inr h => simp [ticketWorstCaseExposure, h]
  · simp [pilotLedgerStep, hfind, hacc, hset]
  · cases hacc with
    | inl h => simp [ticketWorstCaseExposure, h]
    | inr h => simp [ticketWorstCaseExposure, h]
  · simp [pilotLedgerStep, hfind, hacc, hset]
  · cases hacc with
    | inl h => simp [ticketWorstCaseExposure, h]
    | inr h => simp [ticketWorstCaseExposure, h]

/-- **8. Monotonicity of `claimedKeys`**: across ANY arbitrary sequence of operations
    (including rejections, reconciliations, crash/restarts, and halt acknowledgements),
    `claimedKeys` is strictly append-only and no claimed `(oppHash, phase)` is ever lost. -/
theorem pilotLedger_claimedKeys_monotone (s : PilotLedgerState) (ops : List PilotLedgerOp) :
    (∃ extra, (runPilotLedgerOps s ops).claimedKeys = s.claimedKeys ++ extra) ∧
    (∀ oppHash phase,
      keyClaimed s.claimedKeys oppHash phase = true →
      keyClaimed (runPilotLedgerOps s ops).claimedKeys oppHash phase = true) := by
  have hprefix : ∃ extra, (runPilotLedgerOps s ops).claimedKeys = s.claimedKeys ++ extra := by
    induction ops generalizing s with
    | nil =>
      exact ⟨[], by simp [runPilotLedgerOps]⟩
    | cons op rest ih =>
      let ⟨e1, he1⟩ := pilotLedgerStep_claimedKeys_prefix s op
      let ⟨e2, he2⟩ := ih (pilotLedgerStep s op)
      refine ⟨e1 ++ e2, ?_⟩
      simp only [runPilotLedgerOps]
      rw [he2, he1, List.append_assoc]
  refine ⟨hprefix, ?_⟩
  intro oppHash phase hcl
  let ⟨extra, hex⟩ := hprefix
  rw [hex]
  exact keyClaimed_append_left s.claimedKeys extra oppHash phase hcl

/-- **9. `AMBIGUOUS_SUBMIT` Blocks Duplicate Resubmission Forever**: once `(oppHash, phase)`
    is claimed for an ambiguous ticket, ANY arbitrary trace `ops` (including reconciliation,
    `processCrashRestart`, and `acknowledgeHalt`) preserves the claim and ensures every
    subsequent `claimLeg1`/`claimLeg2` for that `(oppHash, phase)` is a strict no-op. -/
theorem pilotLedger_ambiguous_blocks_duplicate_resubmit
    (s : PilotLedgerState) (t : PilotLedgerTicket) (ops : List PilotLedgerOp)
    (ht : findTicket s.tickets t.tid = some t)
    (hamb : t.submitOutcome = .ambiguousSubmit)
    (hclaimed : keyClaimed s.claimedKeys t.oppHash t.phase = true) :
    let s' := runPilotLedgerOps s ops
    keyClaimed s'.claimedKeys t.oppHash t.phase = true ∧
    (t.phase = .leg1 →
      ∀ tid b1 b2 s1 s2,
        pilotLedgerStep s' (.claimLeg1 tid t.oppHash b1 b2 s1 s2) = s') ∧
    (t.phase = .leg2 →
      ∀ tid leg1Tid b2 s2,
        pilotLedgerStep s' (.claimLeg2 tid t.oppHash leg1Tid b2 s2) = s') := by
  let _ := ht
  let _ := hamb
  have hcl' : keyClaimed (runPilotLedgerOps s ops).claimedKeys t.oppHash t.phase = true :=
    (pilotLedger_claimedKeys_monotone s ops).2 t.oppHash t.phase hclaimed
  dsimp only
  refine ⟨hcl', ?_, ?_⟩
  · intro hp1 tid b1 b2 s1 s2
    have hcl1 : keyClaimed (runPilotLedgerOps s ops).claimedKeys t.oppHash .leg1 = true := by
      simpa only [hp1] using hcl'
    simp [pilotLedgerStep, hcl1]
  · intro hp2 tid leg1Tid b2 s2
    have hcl2 : keyClaimed (runPilotLedgerOps s ops).claimedKeys t.oppHash .leg2 = true := by
      simpa only [hp2] using hcl'
    dsimp only [pilotLedgerStep]
    cases findTicket (runPilotLedgerOps s ops).tickets leg1Tid with
    | none => rfl
    | some t1 => simp [hcl2]

/-- **10. `AMBIGUOUS_SUBMIT` Survives Crash/Restart and Blocks ALL New Claims**:
    restarting with an ambiguous ticket forces `halted = true` and `recovery = .halted`;
    subsequently, across ANY trace containing no `reconcileAmbiguous t.tid`, the ambiguous
    ticket and its exposure survive intact, `noUnresolvedSubmit` stays `false`, and EVERY
    `claimLeg1`/`claimLeg2` (for ANY `oppHash`, ANY bookmaker, even after `acknowledgeHalt`)
    is rejected as a strict no-op. -/
theorem pilotLedger_ambiguous_survives_restart_and_blocks_all_claims
    (s : PilotLedgerState) (t : PilotLedgerTicket) (ops : List PilotLedgerOp)
    (hmem : ListMem t s.tickets)
    (hamb : t.submitOutcome = .ambiguousSubmit)
    (hnorec : ∀ wasAcc acc, ¬ ListMem (.reconcileAmbiguous t.tid wasAcc acc) ops) :
    let s1 := pilotLedgerStep s .processCrashRestart
    let s2 := runPilotLedgerOps s1 ops
    s1.halted = true ∧
    s1.recovery = .halted ∧
    ListMem t s1.tickets ∧
    ListMem t s2.tickets ∧
    noUnresolvedSubmit s2.tickets = false ∧
    ticketWorstCaseExposure t ≤ bookWorstCaseExposure s2.tickets t.book ∧
    ticketWorstCaseExposure t ≤ globalWorstCaseExposure s2.tickets ∧
    (∀ tid oppHash b1 b2 s1amt s2amt,
      pilotLedgerStep s2 (.claimLeg1 tid oppHash b1 b2 s1amt s2amt) = s2) ∧
    (∀ tid oppHash leg1Tid b2 s2amt,
      pilotLedgerStep s2 (.claimLeg2 tid oppHash leg1Tid b2 s2amt) = s2) := by
  have hunres : isUnresolvedSubmit t = true := by simp [isUnresolvedSubmit, hamb]
  have hhas : hasUnresolvedOrPending s.tickets = true :=
    hasUnresolvedOrPending_eq_true_of_mem s.tickets t hmem hunres
  have hmem1 : ListMem t (pilotLedgerStep s .processCrashRestart).tickets := by
    dsimp only [pilotLedgerStep]
    have hfix : crashTicket t = t := by simp [crashTicket, hamb]
    rw [← hfix]
    exact listMem_mapTickets hmem
  have hmem2 : ListMem t (runPilotLedgerOps (pilotLedgerStep s .processCrashRestart) ops).tickets :=
    ambiguous_mem_preserved_trace (pilotLedgerStep s .processCrashRestart) ops t hmem1 hamb hnorec
  have hno2 : noUnresolvedSubmit (runPilotLedgerOps (pilotLedgerStep s .processCrashRestart) ops).tickets = false :=
    noUnresolvedSubmit_eq_false_of_mem _ t hmem2 hunres
  dsimp only
  refine ⟨?_, ?_, hmem1, hmem2, hno2,
          ticketWorstCaseExposure_le_book _ t hmem2,
          ticketWorstCaseExposure_le_global _ t hmem2, ?_, ?_⟩
  · simp [pilotLedgerStep, hhas]
  · simp [pilotLedgerStep, hhas]
  · exact fun tid oppHash b1 b2 s1amt s2amt =>
      claimLeg1_blocked_of_unresolved _ hno2 tid oppHash b1 b2 s1amt s2amt
  · exact fun tid oppHash leg1Tid b2 s2amt =>
      claimLeg2_blocked_of_unresolved _ hno2 tid oppHash leg1Tid b2 s2amt

/-- **11. Crash/Restart Is Unconditionally Idempotent**: running `processCrashRestart`
    twice produces the exact same state as running it once. -/
theorem pilotLedger_crash_restart_idempotent (s : PilotLedgerState) :
    pilotLedgerStep (pilotLedgerStep s .processCrashRestart) .processCrashRestart =
      pilotLedgerStep s .processCrashRestart := by
  cases hgen : s.crashGeneration <;>
    cases hactive : s.activeLeg1Tid <;>
    cases hrec : s.recovery <;>
    by_cases h : hasUnresolvedOrPending s.tickets = true <;>
    simp [pilotLedgerStep, hgen, hactive, hrec, isLeg1CancelRecovery, h,
      mapTickets_crashTicket_idempotent, hasUnresolvedOrPending_map_crash]

/-- **12. Crash/Restart Converts Every `.pending` Ticket to `.ambiguousSubmit`**:
    preserves exact ticket, per-bookmaker, and global exposure, preserves `claimedKeys`,
    forces `halted = true` and `recovery = .halted`, and leaves zero `.pending` tickets. -/
theorem pilotLedger_crash_converts_pending_to_ambiguous (s : PilotLedgerState)
    (t : PilotLedgerTicket) (hmem : ListMem t s.tickets)
    (hpend : t.submitOutcome = .pending) :
    let s' := pilotLedgerStep s .processCrashRestart
    ListMem { t with submitOutcome := .ambiguousSubmit } s'.tickets ∧
    ticketWorstCaseExposure { t with submitOutcome := .ambiguousSubmit } = ticketWorstCaseExposure t ∧
    (∀ b : PilotBook, bookWorstCaseExposure s'.tickets b = bookWorstCaseExposure s.tickets b) ∧
    globalWorstCaseExposure s'.tickets = globalWorstCaseExposure s.tickets ∧
    s'.claimedKeys = s.claimedKeys ∧
    s'.halted = true ∧
    s'.recovery = .halted ∧
    noUnresolvedSubmit s'.tickets = false ∧
    (∀ t', ListMem t' s'.tickets → t'.submitOutcome ≠ .pending) := by
  have hunres : isUnresolvedSubmit t = true := by simp [isUnresolvedSubmit, hpend]
  have hhas : hasUnresolvedOrPending s.tickets = true :=
    hasUnresolvedOrPending_eq_true_of_mem s.tickets t hmem hunres
  have hct : crashTicket t = { t with submitOutcome := .ambiguousSubmit } := by
    simp [crashTicket, hpend]
  have hmem' : ListMem { t with submitOutcome := .ambiguousSubmit }
      (pilotLedgerStep s .processCrashRestart).tickets := by
    dsimp only [pilotLedgerStep]
    rw [← hct]
    exact listMem_mapTickets hmem
  have hno' : noUnresolvedSubmit (pilotLedgerStep s .processCrashRestart).tickets = false :=
    noUnresolvedSubmit_eq_false_of_mem _ _ hmem' (by simp [isUnresolvedSubmit])
  dsimp only
  refine ⟨hmem', ?_, ?_, ?_, rfl, ?_, ?_, hno', ?_⟩
  · simp [ticketWorstCaseExposure, hpend]
  · intro b
    dsimp only [pilotLedgerStep]
    exact bookWorstCaseExposure_map_eq crashTicket s.tickets b
      (fun row => by unfold crashTicket; split <;> rfl)
      ticketWorstCaseExposure_crashTicket
  · dsimp only [pilotLedgerStep]
    exact globalWorstCaseExposure_map_eq crashTicket s.tickets
      ticketWorstCaseExposure_crashTicket
  · simp [pilotLedgerStep, hhas]
  · simp [pilotLedgerStep, hhas]
  · intro t' htmem'
    dsimp only [pilotLedgerStep] at htmem'
    let ⟨r, _, hreq⟩ := listMem_of_mapTickets htmem'
    rw [← hreq]
    unfold crashTicket
    split
    · intro hbad; cases hbad
    · rename_i hne; exact hne

/-- **13. Leg 1 `PARTIAL_ACCEPT` Enters Cancel Recovery or Halts (Never Proceeds to Leg 2)**:
    a partial fill on Leg 1 routes to `.leg1CancelRecovery` when the cancel window is open,
    otherwise immediately latches `halted = true` and `recovery = .halted`, and in both cases
    blocks both `claimLeg2` against that partial Leg 1 and any new `claimLeg1`. -/
theorem pilotLedger_leg1_partial_accept_recovers_or_halts (s : PilotLedgerState)
    (tid acc : Nat) (t : PilotLedgerTicket) (cancelWindowOpen : Bool)
    (hfind : findTicket s.tickets tid = some t)
    (hphase : t.phase = .leg1)
    (hpend : t.submitOutcome = .pending)
    (hpos : 0 < acc)
    (hlt : acc < t.plannedCents) :
    let s' := pilotLedgerStep s (.resolveLeg1PartialAccept tid acc cancelWindowOpen)
    findTicket s'.tickets tid =
      some { t with submitOutcome := .partialAccept, settlement := .openTicket, acceptedCents := acc } ∧
    (cancelWindowOpen = true → s'.recovery = .leg1CancelRecovery tid ∧ s'.halted = s.halted) ∧
    (cancelWindowOpen = false → s'.recovery = .halted ∧ s'.halted = true) ∧
    (∀ tid2 oppHash b2 s2, pilotLedgerStep s' (.claimLeg2 tid2 oppHash tid b2 s2) = s') ∧
    (∀ tid2 oppHash b1 b2 s1 s2, pilotLedgerStep s' (.claimLeg1 tid2 oppHash b1 b2 s1 s2) = s') := by
  have hstep : pilotLedgerStep s (.resolveLeg1PartialAccept tid acc cancelWindowOpen) =
      { s with
        tickets := updateTicket s.tickets tid (fun row =>
          { row with submitOutcome := .partialAccept, settlement := .openTicket, acceptedCents := acc })
        recovery := if cancelWindowOpen then .leg1CancelRecovery tid else .halted
        halted := if cancelWindowOpen then s.halted else true
        activeLeg1Tid := none } := by
    simp [pilotLedgerStep, hfind, hphase, hpend, hpos, hlt]
  have hfind' : findTicket (pilotLedgerStep s (.resolveLeg1PartialAccept tid acc cancelWindowOpen)).tickets tid =
      some { t with submitOutcome := .partialAccept, settlement := .openTicket, acceptedCents := acc } := by
    rw [hstep]
    exact findTicket_updateTicket_some s.tickets tid _ t hfind (fun _ => rfl)
  dsimp only
  refine ⟨hfind', ?_, ?_, ?_, ?_⟩
  · intro hopen; rw [hstep]; simp [hopen]
  · intro hclosed; rw [hstep]; simp [hclosed]
  · exact fun tid2 oppHash b2 s2 =>
      claimLeg2_blocked_of_partial _ tid _ hfind' rfl tid2 oppHash b2 s2
  · intro tid2 oppHash b1 b2 s1 s2
    exact claimLeg1_blocked_of_recovery_ne _ (by rw [hstep]; cases cancelWindowOpen <;> simp)
      tid2 oppHash b1 b2 s1 s2

/-- **14. Leg 2 Rejection Routes to Leg 1 Cancel Recovery or Halts**:
    rejecting Leg 2 zeroes Leg 2 exposure and keeps `claimedKeys` intact. With an
    open cancel window, a linked parent enters `.leg1CancelRecovery leg1Tid`;
    a missing parent fails closed into `.halted` with `halted = true`. A closed
    window also halts. Every case blocks new `claimLeg1` calls. -/
theorem pilotLedger_leg2_reject_recovers_or_halts (s : PilotLedgerState)
    (tid : Nat) (t : PilotLedgerTicket) (cancelWindowOpen : Bool)
    (hfind : findTicket s.tickets tid = some t)
    (hphase : t.phase = .leg2)
    (hpend : t.submitOutcome = .pending) :
    let s' := pilotLedgerStep s (.resolveLeg2Rejected tid cancelWindowOpen)
    findTicket s'.tickets tid = some { t with submitOutcome := .rejected, acceptedCents := 0 } ∧
    s'.claimedKeys = s.claimedKeys ∧
    (cancelWindowOpen = true →
      (match t.leg1Tid with
       | some leg1Tid => s'.recovery = .leg1CancelRecovery leg1Tid ∧ s'.halted = s.halted
       | none => s'.recovery = .halted ∧ s'.halted = true)) ∧
    (cancelWindowOpen = false → s'.recovery = .halted ∧ s'.halted = true) ∧
    (∀ tid2 oppHash b1 b2 s1 s2, pilotLedgerStep s' (.claimLeg1 tid2 oppHash b1 b2 s1 s2) = s') := by
  cases hparent : t.leg1Tid with
  | none =>
      have hstep : pilotLedgerStep s (.resolveLeg2Rejected tid cancelWindowOpen) =
          { s with
            tickets := updateTicket s.tickets tid (fun row =>
              { row with submitOutcome := .rejected, acceptedCents := 0 })
            recovery := .halted
            halted := true
            activeLeg1Tid := none } := by
        simp [pilotLedgerStep, hfind, hphase, hpend, hparent]
      have hfind' : findTicket (pilotLedgerStep s (.resolveLeg2Rejected tid cancelWindowOpen)).tickets tid =
          some { t with submitOutcome := .rejected, acceptedCents := 0 } := by
        rw [hstep]
        exact findTicket_updateTicket_some s.tickets tid _ t hfind (fun _ => rfl)
      dsimp only
      refine ⟨by simpa [hparent] using hfind', ?_, ?_, ?_, ?_⟩
      · rw [hstep]
      · intro hopen
        rw [hstep]
        simp [hopen, hparent]
      · intro hclosed
        rw [hstep]
        simp [hclosed]
      · intro tid2 oppHash b1 b2 s1 s2
        rw [hstep]
        simp [pilotLedgerStep]
  | some leg1Tid =>
      have hstep : pilotLedgerStep s (.resolveLeg2Rejected tid cancelWindowOpen) =
          { s with
            tickets := updateTicket s.tickets tid (fun row =>
              { row with submitOutcome := .rejected, acceptedCents := 0 })
            recovery := if cancelWindowOpen then .leg1CancelRecovery leg1Tid else .halted
            halted := if cancelWindowOpen then s.halted else true
            activeLeg1Tid := none } := by
        simp [pilotLedgerStep, hfind, hphase, hpend, hparent]
      have hfind' : findTicket (pilotLedgerStep s (.resolveLeg2Rejected tid cancelWindowOpen)).tickets tid =
          some { t with submitOutcome := .rejected, acceptedCents := 0 } := by
        rw [hstep]
        exact findTicket_updateTicket_some s.tickets tid _ t hfind (fun _ => rfl)
      dsimp only
      refine ⟨by simpa [hparent] using hfind', ?_, ?_, ?_, ?_⟩
      · rw [hstep]
      · intro hopen
        rw [hstep]
        simp [hopen, hparent]
      · intro hclosed
        rw [hstep]
        simp [hclosed]
      · intro tid2 oppHash b1 b2 s1 s2
        rw [hstep]
        cases cancelWindowOpen <;> simp [pilotLedgerStep]

/-- **15. Leg 2 `PARTIAL_ACCEPT` Directly Halts (Fail-Closed)**:
    a partial fill on Leg 2 immediately sets `halted = true` and `recovery = .halted`,
    bypassing cancel recovery and blocking all further `claimLeg1` and `claimLeg2` calls. -/
theorem pilotLedger_leg2_partial_accept_direct_halt (s : PilotLedgerState)
    (tid acc : Nat) (t : PilotLedgerTicket)
    (hfind : findTicket s.tickets tid = some t)
    (hphase : t.phase = .leg2)
    (hpend : t.submitOutcome = .pending)
    (hpos : 0 < acc)
    (hlt : acc < t.plannedCents) :
    let s' := pilotLedgerStep s (.resolveLeg2PartialAccept tid acc)
    s'.halted = true ∧
    s'.recovery = .halted ∧
    findTicket s'.tickets tid =
      some { t with submitOutcome := .partialAccept, settlement := .openTicket, acceptedCents := acc } ∧
    (∀ tid2 oppHash b1 b2 s1 s2, pilotLedgerStep s' (.claimLeg1 tid2 oppHash b1 b2 s1 s2) = s') ∧
    (∀ tid2 oppHash leg1Tid b2 s2, pilotLedgerStep s' (.claimLeg2 tid2 oppHash leg1Tid b2 s2) = s') := by
  have hstep : pilotLedgerStep s (.resolveLeg2PartialAccept tid acc) =
      { s with
        tickets := updateTicket s.tickets tid (fun row =>
          { row with submitOutcome := .partialAccept, settlement := .openTicket, acceptedCents := acc })
        recovery := .halted
        halted := true
        activeLeg1Tid := none } := by
    simp [pilotLedgerStep, hfind, hphase, hpend, hpos, hlt]
  have hfind' : findTicket (pilotLedgerStep s (.resolveLeg2PartialAccept tid acc)).tickets tid =
      some { t with submitOutcome := .partialAccept, settlement := .openTicket, acceptedCents := acc } := by
    rw [hstep]
    exact findTicket_updateTicket_some s.tickets tid _ t hfind (fun _ => rfl)
  dsimp only
  refine ⟨?_, ?_, hfind', ?_, ?_⟩
  · rw [hstep]
  · rw [hstep]
  · intro tid2 oppHash b1 b2 s1 s2
    exact claimLeg1_blocked_of_recovery_ne _ (by rw [hstep]; intro h; cases h) tid2 oppHash b1 b2 s1 s2
  · intro tid2 oppHash leg1Tid b2 s2
    exact claimLeg2_blocked_of_recovery_ne _ (by rw [hstep]; intro h; cases h) tid2 oppHash leg1Tid b2 s2

/-- A cancel-recovery completion for any other Leg 1 ticket is a strict no-op. -/
theorem pilotLedger_complete_recovery_requires_exact_leg1
    (s : PilotLedgerState) (recoveryTid leg1Tid : Nat)
    (hrec : s.recovery = .leg1CancelRecovery recoveryTid)
    (hne : leg1Tid ≠ recoveryTid) (dualProofValid : Bool) :
    pilotLedgerStep s (.completeLeg1CancelRecovery leg1Tid dualProofValid) = s := by
  have hne' : recoveryTid ≠ leg1Tid := fun h => hne h.symm
  cases hf : findTicket s.tickets leg1Tid with
  | none => simp [pilotLedgerStep, hf]
  | some t => simp [pilotLedgerStep, hf, hrec, hne']

/-- **16. Cancel Recovery Has Only Bounded Exits**:
    from `.leg1CancelRecovery recoveryTid`, only that exact ticket can confirm dual-proof
    storno (zeroing Leg 1 exposure and returning to `.running`) or fail closed into
    `.halted` with `halted = true` while preserving Leg 1 open exposure; furthermore,
    NO other operation (including `acknowledgeHalt`) or different ticket can exit
    that recovery to `.running`. -/
theorem pilotLedger_cancel_recovery_bounded_exit (s : PilotLedgerState)
    (recoveryTid : Nat) (hrec : s.recovery = .leg1CancelRecovery recoveryTid) :
    (∀ leg1Tid t,
      leg1Tid = recoveryTid →
      findTicket s.tickets leg1Tid = some t →
      t.phase = .leg1 →
      (t.submitOutcome = .accepted ∨ t.submitOutcome = .partialAccept) →
      (t.settlement = .openTicket ∨ t.settlement = .postponed) →
      let sOk := pilotLedgerStep s (.completeLeg1CancelRecovery leg1Tid true)
      let sFail := pilotLedgerStep s (.completeLeg1CancelRecovery leg1Tid false)
      sOk.recovery = .running ∧
      sOk.halted = s.halted ∧
      findTicket sOk.tickets leg1Tid = some { t with settlement := .stornoConfirmed } ∧
      ticketWorstCaseExposure { t with settlement := .stornoConfirmed } = 0 ∧
      sFail.recovery = .halted ∧
      sFail.halted = true ∧
      sFail.tickets = s.tickets ∧
      globalWorstCaseExposure sFail.tickets = globalWorstCaseExposure s.tickets) ∧
    (∀ op, (pilotLedgerStep s op).recovery = .running →
      ∃ leg1Tid, op = .completeLeg1CancelRecovery leg1Tid true ∧ leg1Tid = recoveryTid) := by
  constructor
  · intro leg1Tid t hid hfind hphase hacc hset
    subst recoveryTid
    have hok : pilotLedgerStep s (.completeLeg1CancelRecovery leg1Tid true) =
        { s with
          tickets := updateTicket s.tickets leg1Tid (fun row =>
            { row with settlement := .stornoConfirmed })
          recovery := .running } := by
      simp [pilotLedgerStep, hrec, hfind, hphase, hacc, hset]
    have hfail : pilotLedgerStep s (.completeLeg1CancelRecovery leg1Tid false) =
        { s with recovery := .halted, halted := true } := by
      simp [pilotLedgerStep, hrec, hfind, hphase, hacc, hset]
    dsimp only
    refine ⟨?_, ?_, ?_, ?_, ?_, ?_, ?_, ?_⟩
    · rw [hok]
    · rw [hok]
    · rw [hok]
      exact findTicket_updateTicket_some s.tickets leg1Tid _ t hfind (fun _ => rfl)
    · cases hacc with
      | inl h => simp [ticketWorstCaseExposure, h]
      | inr h => simp [ticketWorstCaseExposure, h]
    · rw [hfail]
    · rw [hfail]
    · rw [hfail]
    · rw [hfail]
  · intro op hrun
    cases op with
    | claimLeg1 tid oppHash b1 b2 s1 s2 =>
      simp [pilotLedgerStep, hrec] at hrun
    | resolveLeg1Accepted tid acc =>
      dsimp only [pilotLedgerStep] at hrun
      cases hf : findTicket s.tickets tid with
      | none => simp [hf, hrec] at hrun
      | some t => simp only [hf] at hrun; split at hrun <;> simp [hrec] at hrun
    | resolveLeg1PartialAccept tid acc cancelWindowOpen =>
      dsimp only [pilotLedgerStep] at hrun
      cases hf : findTicket s.tickets tid with
      | none => simp [hf, hrec] at hrun
      | some t =>
        simp only [hf] at hrun
        split at hrun
        · cases cancelWindowOpen <;> simp at hrun
        · simp [hrec] at hrun
    | resolveLeg1Rejected tid =>
      dsimp only [pilotLedgerStep] at hrun
      cases hf : findTicket s.tickets tid with
      | none => simp [hf, hrec] at hrun
      | some t => simp only [hf] at hrun; split at hrun <;> simp [hrec] at hrun
    | resolveLeg1Ambiguous tid obs =>
      dsimp only [pilotLedgerStep] at hrun
      cases hf : findTicket s.tickets tid with
      | none => simp [hf, hrec] at hrun
      | some t => simp only [hf] at hrun; split at hrun <;> simp [hrec] at hrun
    | claimLeg2 tid oppHash leg1Tid b2 s2 =>
      dsimp only [pilotLedgerStep] at hrun
      cases hf : findTicket s.tickets leg1Tid with
      | none => simp [hf, hrec] at hrun
      | some t1 => simp [hf, hrec] at hrun
    | resolveLeg2Accepted tid acc =>
      dsimp only [pilotLedgerStep] at hrun
      cases hf : findTicket s.tickets tid with
      | none => simp [hf, hrec] at hrun
      | some t => simp only [hf] at hrun; split at hrun <;> simp [hrec] at hrun
    | resolveLeg2Rejected tid cancelWindowOpen =>
      dsimp only [pilotLedgerStep] at hrun
      cases hf : findTicket s.tickets tid with
      | none => simp [hf, hrec] at hrun
      | some t =>
        simp only [hf] at hrun
        split at hrun
        · cases hparent : t.leg1Tid with
          | none => simp [hparent, hrec] at hrun
          | some parentTid =>
            cases cancelWindowOpen <;> simp [hparent, hrec] at hrun
        · simp [hrec] at hrun
    | resolveLeg2PartialAccept tid acc =>
      dsimp only [pilotLedgerStep] at hrun
      cases hf : findTicket s.tickets tid with
      | none => simp [hf, hrec] at hrun
      | some t => simp only [hf] at hrun; split at hrun <;> simp [hrec] at hrun
    | resolveLeg2Ambiguous tid obs =>
      dsimp only [pilotLedgerStep] at hrun
      cases hf : findTicket s.tickets tid with
      | none => simp [hf, hrec] at hrun
      | some t => simp only [hf] at hrun; split at hrun <;> simp [hrec] at hrun
    | completeLeg1CancelRecovery leg1Tid dualProofValid =>
      by_cases hid : leg1Tid = recoveryTid
      · subst leg1Tid
        cases dualProofValid with
        | true => exact ⟨recoveryTid, rfl, rfl⟩
        | false =>
          dsimp only [pilotLedgerStep] at hrun
          cases hf : findTicket s.tickets recoveryTid with
          | none => simp [hf, hrec] at hrun
          | some t => simp only [hf] at hrun; split at hrun <;> simp [hrec] at hrun
      · have hno := pilotLedger_complete_recovery_requires_exact_leg1
          s recoveryTid leg1Tid hrec hid dualProofValid
        rw [hno] at hrun
        simp [hrec] at hrun
    | reconcileTicket tid outcome grossCents hasIndependentCredit =>
      dsimp only [pilotLedgerStep] at hrun
      cases hf : findTicket s.tickets tid with
      | none => simp [hf, hrec] at hrun
      | some t =>
        simp only [hf] at hrun
        split at hrun
        · cases outcome <;> dsimp only at hrun <;> (try split at hrun) <;> simp [hrec] at hrun
        · simp [hrec] at hrun
    | reconcileAmbiguous tid wasAccepted accCents =>
      dsimp only [pilotLedgerStep] at hrun
      cases hf : findTicket s.tickets tid with
      | none => simp [hf, hrec] at hrun
      | some t =>
        simp only [hf] at hrun
        split at hrun
        · cases wasAccepted with
          | false => simp [hrec] at hrun
          | true => simp only [if_true] at hrun; split at hrun <;> simp [hrec] at hrun
        · simp [hrec] at hrun
    | processCrashRestart =>
      cases ha : s.activeLeg1Tid <;>
        by_cases hunres : hasUnresolvedOrPending s.tickets = true <;>
        simp [pilotLedgerStep, hrec, isLeg1CancelRecovery, ha, hunres] at hrun
    | acknowledgeHalt =>
      simp [pilotLedgerStep, hrec, isLeg1CancelRecovery] at hrun

/-- An active Leg 1 attempt excludes every parallel Leg 1 claim. -/
theorem pilotLedger_claimLeg1_blocked_of_active (s : PilotLedgerState) (activeTid : Nat)
    (hactive : s.activeLeg1Tid = some activeTid)
    (tid oppHash : Nat) (b1 b2 : PilotBook) (s1 s2 : Nat) :
    pilotLedgerStep s (.claimLeg1 tid oppHash b1 b2 s1 s2) = s := by
  unfold pilotLedgerStep
  simp [hactive]

private theorem claimLeg1_blocked_of_halted (s : PilotLedgerState) (hhalt : s.halted = true)
    (tid oppHash : Nat) (b1 b2 : PilotBook) (s1 s2 : Nat) :
    pilotLedgerStep s (.claimLeg1 tid oppHash b1 b2 s1 s2) = s := by
  unfold pilotLedgerStep
  simp [hhalt]

private theorem claimLeg2_blocked_of_halted (s : PilotLedgerState) (hhalt : s.halted = true)
    (tid oppHash leg1Tid : Nat) (b2 : PilotBook) (s2 : Nat) :
    pilotLedgerStep s (.claimLeg2 tid oppHash leg1Tid b2 s2) = s := by
  dsimp only [pilotLedgerStep]
  cases hf : findTicket s.tickets leg1Tid with
  | none => simp
  | some t1 => simp [hhalt]


/-- Crash during any active attempt HALTs, retains its generation, and blocks both claims. -/
theorem pilotLedger_crash_active_attempt_blocks_claims (s : PilotLedgerState) (activeTid : Nat)
    (hactive : s.activeLeg1Tid = some activeTid) :
    let s' := pilotLedgerStep s .processCrashRestart
    s'.halted = true ∧
    s'.recovery ≠ .running ∧
    s'.activeLeg1Tid = none ∧
    s'.crashGeneration ≠ none ∧
    (∀ tid oppHash b1 b2 s1 s2,
      pilotLedgerStep s' (.claimLeg1 tid oppHash b1 b2 s1 s2) = s') ∧
    (∀ tid oppHash leg1Tid b2 s2,
      pilotLedgerStep s' (.claimLeg2 tid oppHash leg1Tid b2 s2) = s') := by
  dsimp only
  have hhalt : (pilotLedgerStep s .processCrashRestart).halted = true := by
    simp [pilotLedgerStep, hactive]
  have hrec : (pilotLedgerStep s .processCrashRestart).recovery ≠ .running := by
    cases hr : s.recovery <;>
      by_cases hu : hasUnresolvedOrPending s.tickets = true <;>
      simp [pilotLedgerStep, hactive, hr, isLeg1CancelRecovery, hu]
  have hactive' : (pilotLedgerStep s .processCrashRestart).activeLeg1Tid = none := by
    simp [pilotLedgerStep]
  have hgen' : (pilotLedgerStep s .processCrashRestart).crashGeneration ≠ none := by
    cases hg : s.crashGeneration <;>
      simp [pilotLedgerStep, hactive, hg]
  refine ⟨hhalt, hrec, hactive', hgen', ?_, ?_⟩
  · intro tid oppHash b1 b2 s1 s2
    exact claimLeg1_blocked_of_halted _ hhalt tid oppHash b1 b2 s1 s2
  · intro tid oppHash leg1Tid b2 s2
    exact claimLeg2_blocked_of_halted _ hhalt tid oppHash leg1Tid b2 s2

/-- Crash generation with exposure survives HALT ack and blocks both new claims. -/
theorem pilotLedger_crash_ack_blocks_claims_with_exposure
    (s : PilotLedgerState) (crashTid : Nat)
    (hgen : s.crashGeneration = some crashTid)
    (hrec : s.recovery ≠ .running)
    (hexp : globalWorstCaseExposure s.tickets ≠ 0) :
    let s' := pilotLedgerStep s .acknowledgeHalt
    s'.recovery = s.recovery ∧
    s'.crashGeneration = some crashTid ∧
    (∀ tid oppHash b1 b2 s1 s2,
      pilotLedgerStep s' (.claimLeg1 tid oppHash b1 b2 s1 s2) = s') ∧
    (∀ tid oppHash leg1Tid b2 s2,
      pilotLedgerStep s' (.claimLeg2 tid oppHash leg1Tid b2 s2) = s') := by
  have hrec' : (pilotLedgerStep s .acknowledgeHalt).recovery = s.recovery := by
    simp [pilotLedgerStep, hgen, hexp]
  have hgen' : (pilotLedgerStep s .acknowledgeHalt).crashGeneration = some crashTid := by
    simp [pilotLedgerStep, hgen, hexp]
  dsimp only
  refine ⟨hrec', hgen', ?_, ?_⟩
  · intro tid oppHash b1 b2 s1 s2
    exact claimLeg1_blocked_of_recovery_ne _ (by rw [hrec']; exact hrec) tid oppHash b1 b2 s1 s2
  · intro tid oppHash leg1Tid b2 s2
    exact claimLeg2_blocked_of_recovery_ne _ (by rw [hrec']; exact hrec) tid oppHash leg1Tid b2 s2

/-- Crash generation permits manual ack only after unresolved submits and exposure are cleared. -/
theorem pilotLedger_acknowledge_crash_generation_zero_exposure
    (s : PilotLedgerState) (crashTid : Nat)
    (hgen : s.crashGeneration = some crashTid)
    (hcancel : isLeg1CancelRecovery s.recovery = false)
    (hno : noUnresolvedSubmit s.tickets = true)
    (hexp : globalWorstCaseExposure s.tickets = 0) :
    let s' := pilotLedgerStep s .acknowledgeHalt
    s'.recovery = .running ∧ s'.halted = false ∧ s'.crashGeneration = none := by
  dsimp only
  simp [pilotLedgerStep, hgen, hcancel, hno, hexp]


/-- P2 fail-closed proof: terminal settlement makes recovery completion a strict no-op.
    Safety is preserved; exiting the still-bound recovery is a separate liveness problem. -/
theorem pilotLedger_complete_recovery_after_terminal_settlement_noop
    (s : PilotLedgerState) (leg1Tid : Nat) (t : PilotLedgerTicket)
    (hrec : s.recovery = .leg1CancelRecovery leg1Tid)
    (hfind : findTicket s.tickets leg1Tid = some t)
    (hsettled : t.settlement = .void ∨ t.settlement = .lost)
    (dualProofValid : Bool) :
    pilotLedgerStep s (.completeLeg1CancelRecovery leg1Tid dualProofValid) = s := by
  dsimp only [pilotLedgerStep]
  rw [hfind]
  cases hsettled with
  | inl h => simp [hrec, h]
  | inr h => simp [hrec, h]


/-- Regression: a reduced Leg 1 fill is not a full acceptance. -/
theorem pilotLedger_leg1_underfill_is_not_full_accept_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000]
    let s2 := pilotLedgerStep s1 (.resolveLeg1Accepted 1 2000)
    (findTicket s2.tickets 1).map (fun t => t.submitOutcome) = some .pending := by
  decide

/-- Regression: an underfilled Leg 1 cannot authorize a Leg 2 claim. -/
theorem pilotLedger_leg1_underfill_blocks_leg2_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1Accepted 1 2000]
    (pilotLedgerStep s1 (.claimLeg2 2 100 1 .nike 2000)).tickets = s1.tickets := by
  decide

/-- Regression: even an already-accepted underfill cannot authorize Leg 2. -/
theorem pilotLedger_accepted_underfill_blocks_leg2_regression :
    let t : PilotLedgerTicket := {
      tid := 1
      oppHash := 100
      phase := .leg1
      leg1Tid := none
      book := .fortuna
      plannedCents := 3000
      acceptedCents := 2000
      observedCents := 0
      submitOutcome := .accepted
      settlement := .openTicket }
    let s : PilotLedgerState := {
      bookCap := fun _ => 10000
      globalCap := 20000
      tickets := [t]
      claimedKeys := [(100, .leg1)]
      activeLeg1Tid := some 1
      crashGeneration := none
      recovery := .running
      halted := false
      realizedPnl := 0 }
    (pilotLedgerStep s (.claimLeg2 2 100 1 .nike 2000)).tickets = s.tickets := by
  decide

/-- Regression: a reduced Leg 2 fill is not a full acceptance. -/
theorem pilotLedger_leg2_underfill_is_not_full_accept_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1Accepted 1 3000,
      .claimLeg2 2 100 1 .nike 2000]
    let s2 := pilotLedgerStep s1 (.resolveLeg2Accepted 2 1000)
    (findTicket s2.tickets 2).map (fun t => t.submitOutcome) = some .pending := by
  decide

/-- Regression: ambiguous reconciliation cannot relabel an underfill as full. -/
theorem pilotLedger_ambiguous_underfill_is_not_full_accept_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1Ambiguous 1 3000]
    let s2 := pilotLedgerStep s1 (.reconcileAmbiguous 1 true 2000)
    (findTicket s2.tickets 1).map (fun t => t.submitOutcome) = some .ambiguousSubmit := by
  decide

/-- Regression: recovery for ticket B cannot be completed through ticket A. -/
theorem pilotLedger_recovery_wrong_leg1_is_noop_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1Accepted 1 3000,
      .claimLeg2 2 100 1 .nike 2000,
      .resolveLeg2Accepted 2 2000,
      .claimLeg1 3 200 .fortuna .nike 3000 2000,
      .resolveLeg1PartialAccept 3 1000 true]
    let s2 := pilotLedgerStep s1 (.completeLeg1CancelRecovery 1 true)
    s1.recovery = .leg1CancelRecovery 3 ∧
    s2.recovery = s1.recovery ∧ s2.tickets = s1.tickets := by
  decide

/-- Regression: crash followed by HALT acknowledgement cannot erase bound cancel recovery. -/
theorem pilotLedger_crash_ack_preserves_cancel_recovery_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1PartialAccept 1 1000 true]
    let s2 := runPilotLedgerOps s1 [.processCrashRestart, .acknowledgeHalt]
    s2.recovery = .leg1CancelRecovery 1 ∧
    (pilotLedgerStep s2 (.claimLeg1 2 200 .fortuna .nike 3000 2000)).tickets = s2.tickets := by
  decide

/-- Regression: a full Leg 1 fill still owns the active attempt and blocks parallel Leg 1 B. -/
theorem pilotLedger_accepted_leg1_blocks_parallel_claim_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1Accepted 1 3000]
    let s2 := pilotLedgerStep s1 (.claimLeg1 2 200 .fortuna .nike 3000 2000)
    s2.tickets = s1.tickets := by
  decide

/-- Regression: crash during the accepted Leg 1 to Leg 2 window HALTs and blocks both claims. -/
theorem pilotLedger_crash_blocks_active_leg1_window_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1Accepted 1 3000]
    let s2 := pilotLedgerStep s1 .processCrashRestart
    s2.halted = true ∧
    s2.recovery = .halted ∧
    s2.crashGeneration = some 1 ∧
    (pilotLedgerStep s2 (.claimLeg2 2 100 1 .nike 2000)).tickets = s2.tickets ∧
    (pilotLedgerStep s2 (.claimLeg1 2 200 .fortuna .nike 3000 2000)).tickets = s2.tickets := by
  decide

/-- Regression: crash after a closed hedged pair causes neither false HALT nor a claim lock. -/
theorem pilotLedger_closed_pair_crash_no_false_halt_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1Accepted 1 3000,
      .claimLeg2 2 100 1 .nike 2000,
      .resolveLeg2Accepted 2 2000]
    let s2 := pilotLedgerStep s1 .processCrashRestart
    s2.halted = false ∧
    s2.recovery = .running ∧
    (pilotLedgerStep s2 (.claimLeg1 3 300 .fortuna .nike 3000 2000)).tickets ≠ s2.tickets := by
  decide

/-- P2 safety regression: settlement before recovery completion stays fail-closed with zero exposure.
    The remaining bound recovery is a liveness limitation, not permission to rewrite settlement. -/
theorem pilotLedger_reconciled_recovery_completion_fail_closed_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1PartialAccept 1 1000 true,
      .reconcileTicket 1 .void 1000 true,
      .completeLeg1CancelRecovery 1 true]
    s1.recovery = .leg1CancelRecovery 1 ∧
    globalWorstCaseExposure s1.tickets = 0 ∧
    (findTicket s1.tickets 1).map (fun t => t.settlement) = some .void ∧
    (pilotLedgerStep s1 (.claimLeg1 2 200 .fortuna .nike 3000 2000)).tickets = s1.tickets := by
  decide

/-- Blocker regression: crash then HALT ack cannot release a parallel Leg 1 B. -/
theorem pilotLedger_crash_ack_blocks_parallel_leg1_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1Accepted 1 3000]
    let s2 := runPilotLedgerOps s1 [.processCrashRestart, .acknowledgeHalt]
    s2.recovery ≠ .running ∧
    (pilotLedgerStep s2 (.claimLeg1 2 200 .fortuna .nike 3000 2000)).tickets = s2.tickets := by
  decide

/-- Blocker regression: crash then HALT ack cannot release the crashed attempt's Leg 2 A. -/
theorem pilotLedger_crash_ack_blocks_leg2_active_attempt_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1Accepted 1 3000]
    let s2 := runPilotLedgerOps s1 [.processCrashRestart, .acknowledgeHalt]
    s2.recovery ≠ .running ∧
    (pilotLedgerStep s2 (.claimLeg2 2 100 1 .nike 2000)).tickets = s2.tickets := by
  decide

/-- Liveness control: terminal settlement and zero exposure permit manual crash-generation ack. -/
theorem pilotLedger_crash_settled_ack_recovers_generation_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .resolveLeg1Accepted 1 3000,
      .processCrashRestart,
      .reconcileTicket 1 .lost 0 false,
      .acknowledgeHalt]
    s1.recovery = .running ∧
    s1.halted = false ∧
    (pilotLedgerStep s1 (.claimLeg1 2 200 .fortuna .nike 3000 2000)).tickets ≠ s1.tickets := by
  decide

/-- Blocker regression: ambiguous crash reconciliation must not erase crash generation before ack. -/
theorem pilotLedger_crash_reconcile_ack_blocks_parallel_leg1_regression :
    let cap : PilotBook → Nat := fun _ => 10000
    let s0 := PilotLedgerState.init cap 20000
    let s1 := runPilotLedgerOps s0 [
      .claimLeg1 1 100 .fortuna .nike 3000 2000,
      .processCrashRestart,
      .reconcileAmbiguous 1 true 3000,
      .acknowledgeHalt]
    s1.recovery ≠ .running ∧
    (pilotLedgerStep s1 (.claimLeg1 2 200 .fortuna .nike 3000 2000)).tickets = s1.tickets := by
  decide

/-! External facts are outside the cap-preserving transition domain above.
    A position projects one durable (reservation, intent, phase) row. Only a
    definitive bound receipt replaces its hold; the incident is derived from
    durable accepted cents, independently of the notification latch. -/

structure ExternalPosition where
  approved : Nat
  upper : Option Nat
  accepted : Nat
  deriving DecidableEq

def observeUpper (p : ExternalPosition) (hint : Option Nat) : ExternalPosition :=
  { p with upper := match p.upper, hint with
    | some a, some b => some (max p.approved (max a b))
    | _, _ => none }

def confirmExternal (p : ExternalPosition) (actual : Nat) : ExternalPosition :=
  if p.accepted = 0 then { p with accepted := actual, upper := some actual }
  else if p.accepted = actual then p
  else { p with accepted := max p.accepted actual, upper := none }

def externalOverfill (p : ExternalPosition) : Bool := decide (p.approved < p.accepted)

theorem external_upper_conservative (p : ExternalPosition) (a b : Nat)
    (known : p.upper = some a) :
    (observeUpper p (some b)).upper = some (max p.approved (max a b)) ∧
    (observeUpper (observeUpper p none) (some b)).upper = none := by
  simp [observeUpper, known]

theorem external_fill_exact_once (p : ExternalPosition) (actual : Nat)
    (pending : p.accepted = 0) (positive : 0 < actual) :
    let q := confirmExternal p actual
    q.upper = some actual ∧ q.accepted = actual ∧ q.approved = p.approved ∧
    confirmExternal q actual = q ∧
    externalOverfill q = decide (p.approved < actual) := by
  simp [confirmExternal, pending, Nat.ne_of_gt positive, externalOverfill]

theorem external_incident_latched (p : ExternalPosition) (actual : Nat)
    (incident : externalOverfill p = true) :
    externalOverfill (confirmExternal p actual) = true := by
  simp only [externalOverfill, decide_eq_true_eq] at incident ⊢
  unfold confirmExternal
  split
  · omega
  · split
    · exact incident
    · dsimp only
      omega

/-- Durable generation and a separately acknowledged alert. `held` denotes
    the still-owned reservation. Restart is OFF even if the barrier write
    never committed. Repeating an interrupted recovery cannot mint a quota. -/
structure CrashFence where
  reservation : Nat
  generation : Nat
  resolved : Nat
  held : Bool
  acknowledged : Bool
  live : Bool
  consumed : Bool
  deriving DecidableEq

def restartOff (s : CrashFence) : CrashFence := { s with live := false }

def persistCrash (s : CrashFence) : CrashFence :=
  if s.held = true ∧ s.generation = s.resolved then
    { s with generation := s.generation + 1, live := false, acknowledged := false }
  else s

def releaseCrashed (s : CrashFence) : CrashFence :=
  if s.resolved < s.generation then { s with held := false } else s

def acknowledgeAlert (s : CrashFence) : CrashFence := { s with acknowledged := true }

structure Reconciliation where
  reservation : Nat
  generation : Nat
  journal : Bool
  attempts : Bool × Bool
  receipts : Bool × Bool
  globalUpper : Option Nat
  pendingCredit : Option Nat

def resolveCrash (s : CrashFence) (r : Reconciliation) : CrashFence :=
  if s.held = false ∧ r.reservation = s.reservation ∧ r.generation = s.generation ∧
     s.resolved < s.generation ∧ r.journal = true ∧ r.attempts = (true, true) ∧
     r.receipts = (true, true) ∧ r.globalUpper = some 0 ∧ r.pendingCredit = some 0 then
    { s with resolved := s.generation, live := false }
  else s

inductive RiskAction where
  | enable | reserve | intent | press
  deriving DecidableEq

/-- Extra veto at every authorization point. All other existing gates still
    apply. The inputs are both positions of the same durable reservation. -/
def riskPermit (s : CrashFence) (first second : ExternalPosition) (action : RiskAction)
    (phase : SubmitPhase) (requested : Nat) : Bool :=
  decide (s.generation = s.resolved ∧
    externalOverfill first = false ∧ externalOverfill second = false ∧
    first.upper ≠ none ∧ second.upper ≠ none ∧
    (if action = .enable ∨ action = .reserve then !s.held && !s.consumed
     else s.held && s.live) = true ∧
    0 < requested ∧ requested ≤ (if phase = .leg1 then first.approved else second.approved))

theorem risk_permit_never_exceeds_approval (s : CrashFence) (a b : ExternalPosition)
    (action : RiskAction) (phase : SubmitPhase) (n : Nat)
    (h : riskPermit s a b action phase n = true) :
    0 < n ∧ n ≤ (if phase = .leg1 then a.approved else b.approved) := by
  simp only [riskPermit, decide_eq_true_eq] at h
  exact h.2.2.2.2.2.2

theorem external_incident_or_unknown_blocks_after_restart (s : CrashFence) (a b : ExternalPosition)
    (action : RiskAction) (phase : SubmitPhase) (n : Nat)
    (bad : externalOverfill a = true ∨ externalOverfill b = true ∨ a.upper = none ∨ b.upper = none) :
    riskPermit s a b action phase n = false ∧
    riskPermit (acknowledgeAlert (restartOff s)) a b action phase n = false := by
  cases bad with
  | inl h => simp [riskPermit, h]
  | inr rest =>
    cases rest with
    | inl h => simp [riskPermit, h]
    | inr rest =>
      cases rest with
      | inl h => simp [riskPermit, h]
      | inr h => simp [riskPermit, h]

theorem crash_before_and_after_write (s : CrashFence) (held : s.held = true)
    (closed : s.generation = s.resolved) (a b : ExternalPosition)
    (action : RiskAction) (phase : SubmitPhase) (n : Nat) :
    let boot := restartOff s
    let opened := persistCrash boot
    releaseCrashed boot = boot ∧ riskPermit boot a b action phase n = false ∧
    opened.generation = s.generation + 1 ∧ opened.held = true ∧
    persistCrash opened = opened ∧ (releaseCrashed opened).held = false ∧
    (releaseCrashed opened).resolved < (releaseCrashed opened).generation := by
  cases action <;> simp [restartOff, releaseCrashed, persistCrash, riskPermit, held, closed]

theorem crash_ack_is_not_recovery (s : CrashFence) (a b : ExternalPosition)
    (action : RiskAction) (phase : SubmitPhase) (n : Nat) (openGen : s.resolved < s.generation) :
    let after := acknowledgeAlert (restartOff s)
    acknowledgeAlert after = after ∧ after.live = false ∧ after.consumed = s.consumed ∧
    after.generation = s.generation ∧ after.resolved = s.resolved ∧
    riskPermit after a b action phase n = false := by
  simp [acknowledgeAlert, restartOff, riskPermit, Nat.ne_of_gt openGen]

theorem crash_resolution_requires_global_zero (s : CrashFence) (r : Reconciliation)
    (changed : (resolveCrash s r).resolved ≠ s.resolved) :
    r.reservation = s.reservation ∧ r.generation = s.generation ∧
    r.journal = true ∧ r.attempts = (true, true) ∧ r.receipts = (true, true) ∧
    r.globalUpper = some 0 ∧ r.pendingCredit = some 0 ∧
    (resolveCrash s r).live = false ∧ (resolveCrash s r).consumed = s.consumed := by
  unfold resolveCrash at changed ⊢
  split
  · rename_i complete
    have ⟨_, reservation, generation, _, journal, attempts, receipts, zero, pending⟩ := complete
    exact ⟨reservation, generation, journal, attempts, receipts, zero, pending, rfl, rfl⟩
  · rename_i missing
    simp [missing] at changed

/-- Non-vacuous control mirrored in the Python crash matrix. -/
theorem crash_generation_witness :
    let boot : CrashFence := ⟨7, 1, 1, true, false, false, true⟩
    let after := acknowledgeAlert (releaseCrashed (persistCrash boot))
    let proof : Reconciliation := ⟨7, 2, true, (true, true), (true, true), some 0, some 0⟩
    (resolveCrash after proof).resolved = 2 ∧
    resolveCrash after { proof with pendingCredit := some 1 } = after ∧
    resolveCrash after { proof with globalUpper := none } = after ∧
    resolveCrash after { proof with generation := 1 } = after := by
  decide

/-- An unmatched upper bound is additional risk only above this leg's
    original debit, even after settlement. Conflicting observations veto. -/
def residualExposure (debit observed : Nat) (upper : Option Nat) : Option Nat :=
  if observed = debit then upper.map (fun n => n - debit) else none

theorem residual_exposure_counts_once (debit observed upper : Nat) :
    debit + (residualExposure debit debit (some upper)).getD 0 = max debit upper ∧
    residualExposure debit observed none = none ∧
    (observed ≠ debit → residualExposure debit observed (some upper) = none) := by
  simp [residualExposure]
  omega

theorem micro_completion_consumed_after_ack (s : CrashFence) (a b : ExternalPosition)
    (phase : SubmitPhase) (n : Nat) (spent : s.consumed = true) :
    let done := acknowledgeAlert (restartOff { s with held := false })
    done.live = false ∧ done.consumed = true ∧
    riskPermit done a b .reserve phase n = false ∧ riskPermit done a b .press phase n = false := by
  simp [acknowledgeAlert, restartOff, spent, riskPermit]

/-! ## 7. Pilot v2 Repeatable Reservations, Proven Terminal End, 3 Tickets/Book/Day & HALT -/

inductive V2AttemptStatus where
  | inProgress
  | hedged
  | stornoConfirmed
  | aborted
  | failed
  | manualInterventionRequired
  deriving Repr, DecidableEq

inductive V2IntentOutcome where
  | untouched
  | pending
  | accepted (obs : Nat)
  | partialAccept (obs : Nat)
  | rejected
  | ambiguousSubmit
  deriving Repr, DecidableEq

structure V2Attempt where
  aid : Nat
  oppHash : Nat
  book1 : PilotBook
  book2 : PilotBook
  s1 : Nat
  s2 : Nat
  costCents : Nat
  status : V2AttemptStatus
  leg1Intent : V2IntentOutcome
  leg2Intent : V2IntentOutcome
  stornoRefundCredited : Bool
  crashResolved : Bool
  deriving Repr, DecidableEq

def v2IntentCountsDaily : V2IntentOutcome → Nat
  | .untouched => 0
  | .rejected => 0
  | .pending => 1
  | .accepted _ => 1
  | .partialAccept _ => 1
  | .ambiguousSubmit => 1

def v2BookTickets : List V2Attempt → PilotBook → Nat
  | [], _ => 0
  | a :: rest, b =>
      (if a.book1 = b then v2IntentCountsDaily a.leg1Intent else 0) +
      (if a.book2 = b then v2IntentCountsDaily a.leg2Intent else 0) +
      v2BookTickets rest b

def v2AttemptProvenTerminal (a : V2Attempt) : Bool :=
  if a.crashResolved then true
  else match a.status with
  | .hedged => (a.leg1Intent == .accepted a.s1) && (a.leg2Intent == .accepted a.s2)
  | .stornoConfirmed =>
      (match a.leg1Intent with
       | .accepted o => decide (o ≤ a.s1)
       | .partialAccept o => decide (o ≤ a.s1)
       | _ => false) &&
      (a.leg2Intent == .untouched || a.leg2Intent == .rejected) &&
      a.stornoRefundCredited
  | .aborted | .failed =>
      (a.leg1Intent == .untouched || a.leg1Intent == .rejected) &&
      (a.leg2Intent == .untouched || a.leg2Intent == .rejected)
  | .inProgress | .manualInterventionRequired => false

def v2AllProvenTerminal : List V2Attempt → Bool
  | [] => true
  | a :: rest => v2AttemptProvenTerminal a && v2AllProvenTerminal rest

def v2HasOppHash : List V2Attempt → Nat → Bool
  | [], _ => false
  | a :: rest, h => (a.oppHash == h) || v2HasOppHash rest h

def v2FindAttempt : List V2Attempt → Nat → Option V2Attempt
  | [], _ => none
  | a :: rest, aid => if a.aid = aid then some a else v2FindAttempt rest aid

def v2UpdateAttempt : List V2Attempt → Nat → (V2Attempt → V2Attempt) → List V2Attempt
  | [], _, _ => []
  | a :: rest, aid, f =>
      if a.aid = aid then f a :: rest else a :: v2UpdateAttempt rest aid f

/-- Outstanding exposure for one accepted leg, in cents. `paid` is the sum
    of effective credit fees over the whole ticket, including earlier days. -/
def v2OpenCost (principal ceiling paid : Nat) : Nat :=
  if principal = 0 then 0 else principal + (ceiling - paid)

/-- No credit releases a second allowance: while open the total fee provision
    is at least the ceiling, with no duplication of actual payments. -/
theorem pilotV2_open_cost_conservation (principal ceiling paid : Nat) :
    paid + v2OpenCost principal ceiling paid =
      if principal = 0 then paid else principal + max ceiling paid := by
  unfold v2OpenCost
  split <;> omega

structure PilotV2LedgerState where
  liveArmed : Bool
  halted : Bool
  overfillIncident : Bool
  unresolvedCrash : Bool
  activeAid : Option Nat
  attempts : List V2Attempt
  policyDailyCap : PilotBook → Nat
  -- Current effective daily losses plus outstanding risk (including v2OpenCost).
  dailyLossCents : Nat
  dailyLossCap : Nat

def PilotV2LedgerState.init (policyDailyCap : PilotBook → Nat) (dailyLossCap : Nat) :
    PilotV2LedgerState :=
  { liveArmed := false
    halted := false
    overfillIncident := false
    unresolvedCrash := false
    activeAid := none
    attempts := []
    policyDailyCap := policyDailyCap
    dailyLossCents := 0
    dailyLossCap := min dailyLossCap 100000 }

inductive PilotV2LedgerOp where
  | armLive
  | reserveAttempt (aid oppHash : Nat) (b1 b2 : PilotBook) (s1 s2 costCents : Nat)
  | claimLeg1 (aid : Nat)
  | resolveLeg1 (aid : Nat) (outcome : V2IntentOutcome)
  | claimLeg2 (aid : Nat)
  | resolveLeg2 (aid : Nat) (outcome : V2IntentOutcome)
  | creditStornoRefund (aid : Nat)
  | finishAttempt (aid : Nat) (st : V2AttemptStatus)
  | recordOverfill
  | crashDuringAttempt
  | resolveCrash (aid : Nat)
  | acknowledgeHalt
  deriving Repr, DecidableEq

def pilotV2LedgerStep (s : PilotV2LedgerState) (op : PilotV2LedgerOp) : PilotV2LedgerState :=
  match op with
  | .armLive =>
      if !s.halted && !s.overfillIncident && !s.unresolvedCrash &&
          s.activeAid.isNone && v2AllProvenTerminal s.attempts then
        { s with liveArmed := true }
      else s
  | .reserveAttempt aid oppHash b1 b2 s1 s2 costCents =>
      if s.liveArmed && !s.halted && !s.overfillIncident && !s.unresolvedCrash &&
          s.activeAid.isNone && v2AllProvenTerminal s.attempts && !v2HasOppHash s.attempts oppHash &&
          (b1 != b2) && (b1 != .synottip) &&
          decide (100 ≤ s1 ∧ s1 ≤ 2400 ∧ 100 ≤ s2 ∧ s2 ≤ 2400 ∧
            s1 + s2 + costCents ≤ 2500 ∧
            v2BookTickets s.attempts b1 < min 3 (s.policyDailyCap b1) ∧
            v2BookTickets s.attempts b2 < min 3 (s.policyDailyCap b2) ∧
            s.dailyLossCents + s1 + s2 + costCents ≤ s.dailyLossCap) then
        let recA : V2Attempt :=
          { aid := aid, oppHash := oppHash, book1 := b1, book2 := b2,
            s1 := s1, s2 := s2, costCents := costCents, status := .inProgress,
            leg1Intent := .untouched, leg2Intent := .untouched,
            stornoRefundCredited := false, crashResolved := false }
        { s with activeAid := some aid, attempts := recA :: s.attempts }
      else s
  | .claimLeg1 aid =>
      if s.activeAid == some aid && !s.halted && !s.overfillIncident && !s.unresolvedCrash then
        match v2FindAttempt s.attempts aid with
        | some a =>
            if a.leg1Intent == .untouched &&
                decide (v2BookTickets s.attempts a.book1 < min 3 (s.policyDailyCap a.book1)) then
              { s with attempts := v2UpdateAttempt s.attempts aid (fun x => { x with leg1Intent := .pending }) }
            else s
        | none => s
      else s
  | .resolveLeg1 aid outcome =>
      match v2FindAttempt s.attempts aid with
      | some a =>
          if a.leg1Intent == .pending then
            let isAmb := outcome == .ambiguousSubmit
            { s with
              halted := s.halted || isAmb
              liveArmed := if isAmb then false else s.liveArmed
              attempts := v2UpdateAttempt s.attempts aid (fun x => { x with leg1Intent := outcome }) }
          else s
      | none => s
  | .claimLeg2 aid =>
      if s.activeAid == some aid && !s.halted && !s.overfillIncident && !s.unresolvedCrash then
        match v2FindAttempt s.attempts aid with
        | some a =>
            if a.leg1Intent == .accepted a.s1 && a.leg2Intent == .untouched &&
                decide (v2BookTickets s.attempts a.book2 < min 3 (s.policyDailyCap a.book2)) then
              { s with attempts := v2UpdateAttempt s.attempts aid (fun x => { x with leg2Intent := .pending }) }
            else s
        | none => s
      else s
  | .resolveLeg2 aid outcome =>
      match v2FindAttempt s.attempts aid with
      | some a =>
          if a.leg2Intent == .pending then
            let isAmb := outcome == .ambiguousSubmit
            { s with
              halted := s.halted || isAmb
              liveArmed := if isAmb then false else s.liveArmed
              attempts := v2UpdateAttempt s.attempts aid (fun x => { x with leg2Intent := outcome }) }
          else s
      | none => s
  | .creditStornoRefund aid =>
      match v2FindAttempt s.attempts aid with
      | some _ =>
          { s with attempts := v2UpdateAttempt s.attempts aid (fun x => { x with stornoRefundCredited := true }) }
      | none => s
  | .finishAttempt aid st =>
      if s.activeAid == some aid && st != .inProgress then
        match v2FindAttempt s.attempts aid with
        | some a =>
            let upd := { a with status := st }
            let proven := v2AttemptProvenTerminal upd
            let attempts' := v2UpdateAttempt s.attempts aid (fun x => { x with status := st })
            { s with
              activeAid := none
              attempts := attempts'
              halted := s.halted || !proven
              liveArmed := if !proven || st == .failed then false else s.liveArmed }
        | none => s
      else s
  | .recordOverfill =>
      { s with overfillIncident := true, halted := true, liveArmed := false }
  | .crashDuringAttempt =>
      { s with unresolvedCrash := true, halted := true, liveArmed := false, activeAid := none }
  | .resolveCrash aid =>
      match v2FindAttempt s.attempts aid with
      | some _ =>
          { s with
            unresolvedCrash := false
            halted := true
            liveArmed := false
            attempts := v2UpdateAttempt s.attempts aid (fun x => { x with crashResolved := true }) }
      | none => s
  | .acknowledgeHalt =>
      if !s.overfillIncident && !s.unresolvedCrash && s.activeAid.isNone &&
          v2AllProvenTerminal s.attempts then
        { s with halted := false, liveArmed := false }
      else
        { s with liveArmed := false }

def runPilotV2LedgerOps (s : PilotV2LedgerState) : List PilotV2LedgerOp → PilotV2LedgerState
  | [] => s
  | op :: rest => runPilotV2LedgerOps (pilotV2LedgerStep s op) rest

private theorem v2IntentCountsDaily_le_one (o : V2IntentOutcome) :
    v2IntentCountsDaily o ≤ 1 := by
  cases o <;> simp [v2IntentCountsDaily]

private theorem v2BookTickets_update_le_self
    (attempts : List V2Attempt) (aid : Nat) (f : V2Attempt → V2Attempt) (b : PilotBook)
    (hsameBooks : ∀ x, (f x).book1 = x.book1 ∧ (f x).book2 = x.book2)
    (hle : ∀ x, x.aid = aid →
      v2IntentCountsDaily (f x).leg1Intent ≤ v2IntentCountsDaily x.leg1Intent ∧
      v2IntentCountsDaily (f x).leg2Intent ≤ v2IntentCountsDaily x.leg2Intent) :
    v2BookTickets (v2UpdateAttempt attempts aid f) b ≤ v2BookTickets attempts b := by
  induction attempts with
  | nil => simp [v2UpdateAttempt, v2BookTickets]
  | cons a rest ih =>
    simp only [v2UpdateAttempt]
    by_cases h : a.aid = aid
    · simp only [if_pos h, v2BookTickets, (hsameBooks a).1, (hsameBooks a).2]
      have ⟨h1, h2⟩ := hle a h
      by_cases hb1 : a.book1 = b <;> by_cases hb2 : a.book2 = b <;> simp [hb1, hb2] <;> omega
    · simp only [if_neg h, v2BookTickets]
      omega

private theorem v2BookTickets_update_leg1_pending
    (ls : List V2Attempt) (aid : Nat) (a : V2Attempt) (b : PilotBook) (cap : Nat)
    (hfl : v2FindAttempt ls aid = some a)
    (hu : a.leg1Intent = .untouched)
    (hbl : a.book1 = b → v2BookTickets ls b < cap)
    (hcl : v2BookTickets ls b ≤ cap) :
    v2BookTickets (v2UpdateAttempt ls aid (fun x => { x with leg1Intent := .pending })) b ≤ cap := by
  induction ls with
  | nil => simp [v2FindAttempt] at hfl
  | cons x rest ih =>
    simp only [v2UpdateAttempt]
    by_cases hx : x.aid = aid
    · simp only [v2FindAttempt, if_pos hx, Option.some.injEq] at hfl
      subst hfl
      simp only [if_pos hx, v2BookTickets] at hcl ⊢
      by_cases h1b : x.book1 = b
      · have hlt2 := hbl h1b
        simp only [v2BookTickets, if_pos h1b, hu, v2IntentCountsDaily] at hlt2 ⊢
        omega
      · simp only [if_neg h1b] at hcl ⊢
        omega
    · simp only [v2FindAttempt, if_neg hx] at hfl
      simp only [if_neg hx, v2BookTickets] at hcl ⊢
      have hrest := ih hfl
        (fun h1b => by
          have hlt2 := hbl h1b
          simp only [v2BookTickets] at hlt2
          omega)
        (by omega)
      by_cases h1b : a.book1 = b
      · have hlt2 := hbl h1b
        simp only [v2BookTickets] at hlt2
        -- Bounding the difference directly on the single updated entry
        have hstep1 : ∀ (ys : List V2Attempt),
            v2BookTickets (v2UpdateAttempt ys aid (fun z => { z with leg1Intent := .pending })) b ≤
              v2BookTickets ys b + 1 := by
          intro ys
          induction ys with
          | nil => simp [v2UpdateAttempt, v2BookTickets]
          | cons y ys' ihy =>
            simp only [v2UpdateAttempt]
            by_cases hy : y.aid = aid
            · simp only [if_pos hy, v2BookTickets]
              have hc := v2IntentCountsDaily_le_one .pending
              by_cases hb1 : y.book1 = b <;> simp [hb1] <;> omega
            · simp only [if_neg hy, v2BookTickets]
              omega
        have hru := hstep1 rest
        omega
      · have hno : ∀ (ys : List V2Attempt),
            v2FindAttempt ys aid = some a →
            v2BookTickets (v2UpdateAttempt ys aid (fun z => { z with leg1Intent := .pending })) b =
              v2BookTickets ys b := by
          intro ys
          induction ys with
          | nil => intro h0; simp [v2FindAttempt] at h0
          | cons y ys' ihy =>
            intro hf'
            simp only [v2UpdateAttempt]
            by_cases hy : y.aid = aid
            · simp only [v2FindAttempt, if_pos hy, Option.some.injEq] at hf'
              subst hf'
              simp only [if_pos hy, v2BookTickets, if_neg h1b]
            · simp only [v2FindAttempt, if_neg hy] at hf'
              simp only [if_neg hy, v2BookTickets, ihy hf']
        rw [hno rest hfl]
        omega

private theorem v2BookTickets_update_leg2_pending
    (ls : List V2Attempt) (aid : Nat) (a : V2Attempt) (b : PilotBook) (cap : Nat)
    (hfl : v2FindAttempt ls aid = some a)
    (hu : a.leg2Intent = .untouched)
    (hbl : a.book2 = b → v2BookTickets ls b < cap)
    (hcl : v2BookTickets ls b ≤ cap) :
    v2BookTickets (v2UpdateAttempt ls aid (fun x => { x with leg2Intent := .pending })) b ≤ cap := by
  induction ls with
  | nil => simp [v2FindAttempt] at hfl
  | cons x rest ih =>
    simp only [v2UpdateAttempt]
    by_cases hx : x.aid = aid
    · simp only [v2FindAttempt, if_pos hx, Option.some.injEq] at hfl
      subst hfl
      simp only [if_pos hx, v2BookTickets] at hcl ⊢
      by_cases h2b : x.book2 = b
      · have hlt2 := hbl h2b
        simp only [v2BookTickets, if_pos h2b, hu, v2IntentCountsDaily] at hlt2 ⊢
        omega
      · simp only [if_neg h2b] at hcl ⊢
        omega
    · simp only [v2FindAttempt, if_neg hx] at hfl
      simp only [if_neg hx, v2BookTickets] at hcl ⊢
      have hrest := ih hfl
        (fun h2b => by
          have hlt2 := hbl h2b
          simp only [v2BookTickets] at hlt2
          omega)
        (by omega)
      by_cases h2b : a.book2 = b
      · have hlt2 := hbl h2b
        simp only [v2BookTickets] at hlt2
        have hstep1 : ∀ (ys : List V2Attempt),
            v2BookTickets (v2UpdateAttempt ys aid (fun z => { z with leg2Intent := .pending })) b ≤
              v2BookTickets ys b + 1 := by
          intro ys
          induction ys with
          | nil => simp [v2UpdateAttempt, v2BookTickets]
          | cons y ys' ihy =>
            simp only [v2UpdateAttempt]
            by_cases hy : y.aid = aid
            · simp only [if_pos hy, v2BookTickets]
              have hc := v2IntentCountsDaily_le_one .pending
              by_cases hb2 : y.book2 = b <;> simp [hb2] <;> omega
            · simp only [if_neg hy, v2BookTickets]
              omega
        have hru := hstep1 rest
        omega
      · have hno : ∀ (ys : List V2Attempt),
            v2FindAttempt ys aid = some a →
            v2BookTickets (v2UpdateAttempt ys aid (fun z => { z with leg2Intent := .pending })) b =
              v2BookTickets ys b := by
          intro ys
          induction ys with
          | nil => intro h0; simp [v2FindAttempt] at h0
          | cons y ys' ihy =>
            intro hf'
            simp only [v2UpdateAttempt]
            by_cases hy : y.aid = aid
            · simp only [v2FindAttempt, if_pos hy, Option.some.injEq] at hf'
              subst hf'
              simp only [if_pos hy, v2BookTickets, if_neg h2b]
            · simp only [v2FindAttempt, if_neg hy] at hf'
              simp only [if_neg hy, v2BookTickets, ihy hf']
        rw [hno rest hfl]
        omega

theorem pilotV2_next_attempt_requires_proven_terminal_end
    (s : PilotV2LedgerState) (aid oppHash : Nat) (b1 b2 : PilotBook) (s1 s2 cost : Nat)
    (hchg : (pilotV2LedgerStep s (.reserveAttempt aid oppHash b1 b2 s1 s2 cost)).attempts ≠ s.attempts) :
    s.liveArmed = true ∧ s.halted = false ∧ s.overfillIncident = false ∧
    s.unresolvedCrash = false ∧ s.activeAid = none ∧
    v2AllProvenTerminal s.attempts = true ∧ v2HasOppHash s.attempts oppHash = false ∧
    b1 ≠ .synottip ∧ b1 ≠ b2 ∧
    100 ≤ s1 ∧ s1 ≤ 2400 ∧ 100 ≤ s2 ∧ s2 ≤ 2400 ∧ s1 + s2 + cost ≤ 2500 ∧
    v2BookTickets s.attempts b1 < min 3 (s.policyDailyCap b1) ∧
    v2BookTickets s.attempts b2 < min 3 (s.policyDailyCap b2) := by
  unfold pilotV2LedgerStep at hchg
  dsimp only at hchg
  split at hchg
  · rename_i hg
    simp only [Bool.and_eq_true, Bool.not_eq_true', bne_iff_ne, decide_eq_true_eq,
      Option.isNone_iff_eq_none] at hg
    have ⟨⟨⟨⟨⟨⟨⟨⟨⟨hlive, hhalt⟩, hov⟩, hcr⟩, hact⟩, hterm⟩, hdup⟩, hdiff⟩, hsyn⟩,
      hs1lo, hs1hi, hs2lo, hs2hi, htot, hc1, hc2, _⟩ := hg
    exact ⟨hlive, hhalt, hov, hcr, hact, hterm, hdup, hsyn, hdiff,
      hs1lo, hs1hi, hs2lo, hs2hi, htot, hc1, hc2⟩
  · exact absurd rfl hchg

theorem pilotV2_finish_unproven_latches_halt_and_blocks_next
    (s : PilotV2LedgerState) (aid : Nat) (st : V2AttemptStatus) (a : V2Attempt)
    (hact : s.activeAid = some aid) (hne : st ≠ .inProgress)
    (hfind : v2FindAttempt s.attempts aid = some a)
    (hunproven : v2AttemptProvenTerminal { a with status := st } = false)
    (aid2 oppHash2 : Nat) (b1 b2 : PilotBook) (s1 s2 cost2 : Nat) :
    let s' := pilotV2LedgerStep s (.finishAttempt aid st)
    s'.halted = true ∧ s'.liveArmed = false ∧
    pilotV2LedgerStep s' (.reserveAttempt aid2 oppHash2 b1 b2 s1 s2 cost2) = s' := by
  have hs' :
      pilotV2LedgerStep s (.finishAttempt aid st) =
      { s with
        activeAid := none
        attempts := v2UpdateAttempt s.attempts aid (fun x => { x with status := st })
        halted := true
        liveArmed := false } := by
    simp [pilotV2LedgerStep, hact, hne, hfind, hunproven]
  dsimp only
  rw [hs']
  refine ⟨rfl, rfl, ?_⟩
  simp [pilotV2LedgerStep]

theorem pilotV2_failed_disarms_live
    (s : PilotV2LedgerState) (aid : Nat) (a : V2Attempt)
    (hact : s.activeAid = some aid)
    (hfind : v2FindAttempt s.attempts aid = some a)
    (aid2 oppHash2 : Nat) (b1 b2 : PilotBook) (s1 s2 cost2 : Nat) :
    let s' := pilotV2LedgerStep s (.finishAttempt aid .failed)
    s'.liveArmed = false ∧
    pilotV2LedgerStep s' (.reserveAttempt aid2 oppHash2 b1 b2 s1 s2 cost2) = s' := by
  have hs' :
      pilotV2LedgerStep s (.finishAttempt aid .failed) =
      { s with
        activeAid := none
        attempts := v2UpdateAttempt s.attempts aid (fun x => { x with status := .failed })
        halted := s.halted || !v2AttemptProvenTerminal { a with status := .failed }
        liveArmed := false } := by
    simp [pilotV2LedgerStep, hact, hfind]
  dsimp only
  rw [hs']
  refine ⟨rfl, ?_⟩
  simp [pilotV2LedgerStep]

private theorem pilotV2LedgerStep_policyDailyCap_eq (s : PilotV2LedgerState) (op : PilotV2LedgerOp) :
    (pilotV2LedgerStep s op).policyDailyCap = s.policyDailyCap := by
  cases op with
  | armLive =>
    unfold pilotV2LedgerStep; dsimp only; split <;> rfl
  | reserveAttempt aid oppHash b1 b2 s1 s2 cost =>
    unfold pilotV2LedgerStep; dsimp only; split <;> rfl
  | claimLeg1 aid =>
    unfold pilotV2LedgerStep; dsimp only; split
    · cases v2FindAttempt s.attempts aid with
      | none => rfl
      | some a => dsimp only; split <;> rfl
    · rfl
  | resolveLeg1 aid outcome =>
    unfold pilotV2LedgerStep; dsimp only
    cases v2FindAttempt s.attempts aid with
    | none => rfl
    | some a => dsimp only; split <;> rfl
  | claimLeg2 aid =>
    unfold pilotV2LedgerStep; dsimp only; split
    · cases v2FindAttempt s.attempts aid with
      | none => rfl
      | some a => dsimp only; split <;> rfl
    · rfl
  | resolveLeg2 aid outcome =>
    unfold pilotV2LedgerStep; dsimp only
    cases v2FindAttempt s.attempts aid with
    | none => rfl
    | some a => dsimp only; split <;> rfl
  | creditStornoRefund aid =>
    unfold pilotV2LedgerStep; dsimp only
    cases v2FindAttempt s.attempts aid <;> rfl
  | finishAttempt aid st =>
    unfold pilotV2LedgerStep; dsimp only; split
    · cases v2FindAttempt s.attempts aid <;> rfl
    · rfl
  | recordOverfill => rfl
  | crashDuringAttempt => rfl
  | resolveCrash aid =>
    unfold pilotV2LedgerStep; dsimp only
    cases v2FindAttempt s.attempts aid <;> rfl
  | acknowledgeHalt =>
    unfold pilotV2LedgerStep; dsimp only; split <;> rfl

private theorem pilotV2LedgerStep_preserves_daily_cap
    (s : PilotV2LedgerState) (op : PilotV2LedgerOp)
    (hinv : ∀ b : PilotBook, v2BookTickets s.attempts b ≤ min 3 (s.policyDailyCap b)) :
    ∀ b : PilotBook,
      v2BookTickets (pilotV2LedgerStep s op).attempts b ≤
      min 3 ((pilotV2LedgerStep s op).policyDailyCap b) := by
  intro b
  rw [pilotV2LedgerStep_policyDailyCap_eq]
  cases op with
  | armLive =>
    unfold pilotV2LedgerStep; dsimp only; split <;> exact hinv b
  | reserveAttempt aid oppHash b1 b2 s1 s2 cost =>
    unfold pilotV2LedgerStep; dsimp only
    split
    · simp only [v2BookTickets, v2IntentCountsDaily, ite_self, Nat.zero_add]
      exact hinv b
    · exact hinv b
  | claimLeg1 aid =>
    unfold pilotV2LedgerStep; dsimp only
    split
    · cases hf : v2FindAttempt s.attempts aid with
      | none => exact hinv b
      | some a =>
        simp only [hf]
        split
        · rename_i hg
          simp only [Bool.and_eq_true, decide_eq_true_eq] at hg
          exact v2BookTickets_update_leg1_pending s.attempts aid a b
            (min 3 (s.policyDailyCap b)) hf (beq_iff_eq.mp hg.1)
            (fun h1b => by rw [← h1b]; exact hg.2) (hinv b)
        · exact hinv b
    · exact hinv b
  | resolveLeg1 aid outcome =>
    unfold pilotV2LedgerStep; dsimp only
    cases hf : v2FindAttempt s.attempts aid with
    | none => exact hinv b
    | some a =>
      simp only [hf]
      split
      · rename_i hpend
        have hpeq : a.leg1Intent = .pending := beq_iff_eq.mp hpend
        have hupd : ∀ (ls : List V2Attempt),
            v2FindAttempt ls aid = some a →
            v2BookTickets (v2UpdateAttempt ls aid (fun x => { x with leg1Intent := outcome })) b ≤
              v2BookTickets ls b := by
          intro ls
          induction ls with
          | nil => intro h0; simp [v2FindAttempt] at h0
          | cons x rest ih =>
            intro hfl
            simp only [v2UpdateAttempt]
            by_cases hx : x.aid = aid
            · simp only [v2FindAttempt, if_pos hx, Option.some.injEq] at hfl
              subst hfl
              simp only [if_pos hx, v2BookTickets, hpeq]
              cases outcome <;> by_cases hb1 : x.book1 = b <;> by_cases hb2 : x.book2 = b <;>
                simp [hb1, hb2, v2IntentCountsDaily] <;> omega
            · simp only [v2FindAttempt, if_neg hx] at hfl
              simp only [if_neg hx, v2BookTickets]
              have := ih hfl
              omega
        exact Nat.le_trans (hupd s.attempts hf) (hinv b)
      · exact hinv b
  | claimLeg2 aid =>
    unfold pilotV2LedgerStep; dsimp only
    split
    · cases hf : v2FindAttempt s.attempts aid with
      | none => exact hinv b
      | some a =>
        simp only [hf]
        split
        · rename_i hg
          simp only [Bool.and_eq_true, decide_eq_true_eq] at hg
          exact v2BookTickets_update_leg2_pending s.attempts aid a b
            (min 3 (s.policyDailyCap b)) hf (beq_iff_eq.mp hg.1.2)
            (fun h2b => by rw [← h2b]; exact hg.2) (hinv b)
        · exact hinv b
    · exact hinv b
  | resolveLeg2 aid outcome =>
    unfold pilotV2LedgerStep; dsimp only
    cases hf : v2FindAttempt s.attempts aid with
    | none => exact hinv b
    | some a =>
      simp only [hf]
      split
      · rename_i hpend
        have hpeq : a.leg2Intent = .pending := beq_iff_eq.mp hpend
        have hupd : ∀ (ls : List V2Attempt),
            v2FindAttempt ls aid = some a →
            v2BookTickets (v2UpdateAttempt ls aid (fun x => { x with leg2Intent := outcome })) b ≤
              v2BookTickets ls b := by
          intro ls
          induction ls with
          | nil => intro h0; simp [v2FindAttempt] at h0
          | cons x rest ih =>
            intro hfl
            simp only [v2UpdateAttempt]
            by_cases hx : x.aid = aid
            · simp only [v2FindAttempt, if_pos hx, Option.some.injEq] at hfl
              subst hfl
              simp only [if_pos hx, v2BookTickets, hpeq]
              cases outcome <;> by_cases hb1 : x.book1 = b <;> by_cases hb2 : x.book2 = b <;>
                simp [hb1, hb2, v2IntentCountsDaily] <;> omega
            · simp only [v2FindAttempt, if_neg hx] at hfl
              simp only [if_neg hx, v2BookTickets]
              have := ih hfl
              omega
        exact Nat.le_trans (hupd s.attempts hf) (hinv b)
      · exact hinv b
  | creditStornoRefund aid =>
    unfold pilotV2LedgerStep; dsimp only
    cases v2FindAttempt s.attempts aid with
    | none => exact hinv b
    | some _ =>
      exact Nat.le_trans (v2BookTickets_update_le_self s.attempts aid
        (fun x => { x with stornoRefundCredited := true }) b
        (fun _ => ⟨rfl, rfl⟩) (fun _ _ => ⟨Nat.le_refl _, Nat.le_refl _⟩)) (hinv b)
  | finishAttempt aid st =>
    unfold pilotV2LedgerStep; dsimp only
    split
    · cases v2FindAttempt s.attempts aid with
      | none => exact hinv b
      | some _ =>
        exact Nat.le_trans (v2BookTickets_update_le_self s.attempts aid
          (fun x => { x with status := st }) b
          (fun _ => ⟨rfl, rfl⟩) (fun _ _ => ⟨Nat.le_refl _, Nat.le_refl _⟩)) (hinv b)
    · exact hinv b
  | recordOverfill => exact hinv b
  | crashDuringAttempt => exact hinv b
  | resolveCrash aid =>
    unfold pilotV2LedgerStep; dsimp only
    cases v2FindAttempt s.attempts aid with
    | none => exact hinv b
    | some _ =>
      exact Nat.le_trans (v2BookTickets_update_le_self s.attempts aid
        (fun x => { x with crashResolved := true }) b
        (fun _ => ⟨rfl, rfl⟩) (fun _ _ => ⟨Nat.le_refl _, Nat.le_refl _⟩)) (hinv b)
  | acknowledgeHalt =>
    unfold pilotV2LedgerStep; dsimp only; split <;> exact hinv b

theorem pilotV2_daily_tickets_per_book_le_three
    (cap : PilotBook → Nat) (lossCap : Nat) (ops : List PilotV2LedgerOp) (b : PilotBook) :
    let sf := runPilotV2LedgerOps (PilotV2LedgerState.init cap lossCap) ops
    v2BookTickets sf.attempts b ≤ min 3 (cap b) ∧
    v2BookTickets sf.attempts b ≤ 3 := by
  have hall : ∀ (ops' : List PilotV2LedgerOp) (s : PilotV2LedgerState),
      (∀ x : PilotBook, v2BookTickets s.attempts x ≤ min 3 (s.policyDailyCap x)) →
      ∀ x : PilotBook,
        v2BookTickets (runPilotV2LedgerOps s ops').attempts x ≤
        min 3 ((runPilotV2LedgerOps s ops').policyDailyCap x) := by
    intro ops'
    induction ops' with
    | nil => intro s hs; exact hs
    | cons op rest ih =>
      intro s hs
      exact ih (pilotV2LedgerStep s op) (pilotV2LedgerStep_preserves_daily_cap s op hs)
  have hpol : ∀ (ops' : List PilotV2LedgerOp) (s : PilotV2LedgerState),
      (runPilotV2LedgerOps s ops').policyDailyCap = s.policyDailyCap := by
    intro ops'
    induction ops' with
    | nil => intro _; rfl
    | cons op rest ih =>
      intro s
      simp only [runPilotV2LedgerOps]
      rw [ih (pilotV2LedgerStep s op), pilotV2LedgerStep_policyDailyCap_eq]
  have hbound := hall ops (PilotV2LedgerState.init cap lossCap) (fun _ => Nat.zero_le _) b
  rw [hpol] at hbound
  dsimp only [PilotV2LedgerState.init] at hbound ⊢
  exact ⟨hbound, by omega⟩

theorem pilotV2_ambiguous_overfill_or_crash_blocks_reservations
    (s : PilotV2LedgerState) (aid aid2 oppHash2 : Nat) (b1 b2 : PilotBook) (s1 s2 cost2 : Nat) :
    ((pilotV2LedgerStep s .recordOverfill).halted = true ∧
      pilotV2LedgerStep (pilotV2LedgerStep s .recordOverfill)
        (.reserveAttempt aid2 oppHash2 b1 b2 s1 s2 cost2) =
      pilotV2LedgerStep s .recordOverfill) ∧
    ((pilotV2LedgerStep s .crashDuringAttempt).halted = true ∧
      pilotV2LedgerStep (pilotV2LedgerStep s .crashDuringAttempt)
        (.reserveAttempt aid2 oppHash2 b1 b2 s1 s2 cost2) =
      pilotV2LedgerStep s .crashDuringAttempt) ∧
    ((pilotV2LedgerStep s .acknowledgeHalt).liveArmed = false) ∧
    ((s.overfillIncident = true ∨ s.unresolvedCrash = true ∨ v2AllProvenTerminal s.attempts = false) →
      (pilotV2LedgerStep s .acknowledgeHalt).halted = s.halted) ∧
    (∀ a, v2FindAttempt s.attempts aid = some a → a.leg1Intent = .pending →
      (pilotV2LedgerStep s (.resolveLeg1 aid .ambiguousSubmit)).halted = true) ∧
    (∀ a, v2FindAttempt s.attempts aid = some a → a.leg2Intent = .pending →
      (pilotV2LedgerStep s (.resolveLeg2 aid .ambiguousSubmit)).halted = true) := by
  refine ⟨⟨rfl, by simp [pilotV2LedgerStep]⟩,
          ⟨rfl, by simp [pilotV2LedgerStep]⟩,
          ?_, ?_, ?_, ?_⟩
  · unfold pilotV2LedgerStep; dsimp only; split <;> rfl
  · intro hbad
    cases hbad with
    | inl ho => simp [pilotV2LedgerStep, ho]
    | inr hrest =>
      cases hrest with
      | inl hc => simp [pilotV2LedgerStep, hc]
      | inr ht => simp [pilotV2LedgerStep, ht]
  · intro a hfind hpend
    simp [pilotV2LedgerStep, hfind, hpend]
  · intro a hfind hpend
    simp [pilotV2LedgerStep, hfind, hpend]

theorem pilotV2_repeatable_proven_ends_witness :
    let cap : PilotBook → Nat := fun _ => 10
    let s0 := PilotV2LedgerState.init cap 100000
    let sRep := runPilotV2LedgerOps s0 [
      .armLive,
      .reserveAttempt 1 101 .fortuna .nike 1200 1300 0,
      .claimLeg1 1, .resolveLeg1 1 (.accepted 1200),
      .claimLeg2 1, .resolveLeg2 1 (.accepted 1300),
      .finishAttempt 1 .hedged,
      .reserveAttempt 2 102 .fortuna .nike 1000 1000 0,
      .claimLeg1 2, .resolveLeg1 2 (.accepted 1000),
      .creditStornoRefund 2,
      .finishAttempt 2 .stornoConfirmed,
      .reserveAttempt 3 103 .fortuna .nike 500 500 0,
      .claimLeg1 3, .resolveLeg1 3 .rejected,
      .finishAttempt 3 .aborted,
      .reserveAttempt 4 104 .fortuna .nike 100 100 0
    ]
    let sNoCredit := runPilotV2LedgerOps s0 [
      .armLive,
      .reserveAttempt 1 201 .fortuna .nike 100 100 0,
      .claimLeg1 1, .resolveLeg1 1 (.accepted 100),
      .finishAttempt 1 .stornoConfirmed,
      .reserveAttempt 2 202 .fortuna .nike 100 100 0
    ]
    let sThree := runPilotV2LedgerOps s0 [
      .armLive,
      .reserveAttempt 1 301 .fortuna .nike 100 100 0,
      .claimLeg1 1, .resolveLeg1 1 (.accepted 100),
      .claimLeg2 1, .resolveLeg2 1 (.accepted 100),
      .finishAttempt 1 .hedged,
      .reserveAttempt 2 302 .fortuna .nike 100 100 0,
      .claimLeg1 2, .resolveLeg1 2 (.accepted 100),
      .claimLeg2 2, .resolveLeg2 2 (.accepted 100),
      .finishAttempt 2 .hedged,
      .reserveAttempt 3 303 .fortuna .nike 100 100 0,
      .claimLeg1 3, .resolveLeg1 3 (.accepted 100),
      .claimLeg2 3, .resolveLeg2 3 (.accepted 100),
      .finishAttempt 3 .hedged,
      .reserveAttempt 4 304 .fortuna .tipos 100 100 0,
      .reserveAttempt 5 305 .tipos .tipsport 100 100 0
    ]
    sRep.liveArmed = true ∧ sRep.halted = false ∧ sRep.attempts.length = 4 ∧
    v2BookTickets sRep.attempts .fortuna = 2 ∧
    sNoCredit.halted = true ∧ sNoCredit.attempts.length = 1 ∧
    v2BookTickets sThree.attempts .fortuna = 3 ∧
    sThree.activeAid = some 5 ∧ sThree.attempts.length = 4 := by
  refine ⟨rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl, rfl⟩

end Surebet.LedgerInvariants

/-! ## Axiom Verification (`#print axioms` for every theorem) -/

#print axioms Surebet.LedgerInvariants.init_valid
#print axioms Surebet.LedgerInvariants.external_upper_conservative
#print axioms Surebet.LedgerInvariants.external_fill_exact_once
#print axioms Surebet.LedgerInvariants.residual_exposure_counts_once
#print axioms Surebet.LedgerInvariants.micro_completion_consumed_after_ack
#print axioms Surebet.LedgerInvariants.external_incident_latched
#print axioms Surebet.LedgerInvariants.risk_permit_never_exceeds_approval
#print axioms Surebet.LedgerInvariants.external_incident_or_unknown_blocks_after_restart
#print axioms Surebet.LedgerInvariants.crash_before_and_after_write
#print axioms Surebet.LedgerInvariants.crash_ack_is_not_recovery
#print axioms Surebet.LedgerInvariants.crash_resolution_requires_global_zero
#print axioms Surebet.LedgerInvariants.crash_generation_witness
#print axioms Surebet.LedgerInvariants.step_preserves_capitalConserved
#print axioms Surebet.LedgerInvariants.step_preserves_stakeConserved
#print axioms Surebet.LedgerInvariants.step_preserves_nonNegBalances
#print axioms Surebet.LedgerInvariants.step_preserves_valid
#print axioms Surebet.LedgerInvariants.trace_preserves_valid
#print axioms Surebet.LedgerInvariants.init_trace_preserves_valid
#print axioms Surebet.LedgerInvariants.reverse_entry_exact_inverse
#print axioms Surebet.LedgerInvariants.correct_replaces_cleanly
#print axioms Surebet.LedgerInvariants.hasKey_cons_self
#print axioms Surebet.LedgerInvariants.hasKey_cons_of_true
#print axioms Surebet.LedgerInvariants.lookupDocRef_cons_self
#print axioms Surebet.LedgerInvariants.applyIdempotent_replay_unchanged
#print axioms Surebet.LedgerInvariants.applyIdempotent_hasKey_after
#print axioms Surebet.LedgerInvariants.applyIdempotent_twice
#print axioms Surebet.LedgerInvariants.applyIdempotent_replayN
#print axioms Surebet.LedgerInvariants.applyIdempotent_preserves_valid
#print axioms Surebet.LedgerInvariants.applyByDocRef_same_unchanged
#print axioms Surebet.LedgerInvariants.applyByDocRef_conflict_unchanged
#print axioms Surebet.LedgerInvariants.applyByDocRef_twice_same
#print axioms Surebet.LedgerInvariants.applyByDocRef_twice_mutated
#print axioms Surebet.LedgerInvariants.daily_init_withinCaps
#print axioms Surebet.LedgerInvariants.daily_step_preserves_withinCaps
#print axioms Surebet.LedgerInvariants.daily_trace_preserves_withinCaps
#print axioms Surebet.LedgerInvariants.daily_accepted_never_exceeds_limit
#print axioms Surebet.LedgerInvariants.daily_turnover_never_exceeds_cap
#print axioms Surebet.LedgerInvariants.daily_cap_boundary_exact
#print axioms Surebet.LedgerInvariants.daily_limit_boundary_exact
#print axioms Surebet.LedgerInvariants.daily_concurrent_holds_cannot_bypass
#print axioms Surebet.LedgerInvariants.midnight_continuation_no_double_count
#print axioms Surebet.LedgerInvariants.daily_snapshot_active
#print axioms Surebet.LedgerInvariants.daily_snapshot_reserve
#print axioms Surebet.LedgerInvariants.unknown_never_credits_cash_or_inflates_available
#print axioms Surebet.LedgerInvariants.full_void_refund_exact_roundtrip
#print axioms Surebet.LedgerInvariants.refund_credit_time_exact
#print axioms Surebet.LedgerInvariants.refund_after_fill_replay
#print axioms Surebet.LedgerInvariants.partial_fill_releases_excess_hold
#print axioms Surebet.LedgerInvariants.no_double_credit_when_open_zero
#print axioms Surebet.LedgerInvariants.ticketStep_preserves_conserved
#print axioms Surebet.LedgerInvariants.ticketStep_pilot_position_exact
#print axioms Surebet.LedgerInvariants.partial_verdict_keeps_open_minor
#print axioms Surebet.LedgerInvariants.unverified_decision_no_financial_effect
#print axioms Surebet.LedgerInvariants.guarded_step_preserves_nonneg_available
#print axioms Surebet.LedgerInvariants.guarded_trace_preserves_nonneg_available
#print axioms Surebet.LedgerInvariants.dirEq_eq_true_iff
#print axioms Surebet.LedgerInvariants.alignDir_normal
#print axioms Surebet.LedgerInvariants.alignDir_swapped_involutive
#print axioms Surebet.LedgerInvariants.dirConflict_symm
#print axioms Surebet.LedgerInvariants.dirConflict_irrefl
#print axioms Surebet.LedgerInvariants.dirConflict_unknown_left
#print axioms Surebet.LedgerInvariants.dirConflict_unknown_right
#print axioms Surebet.LedgerInvariants.dirConflict_distinct_concrete
#print axioms Surebet.LedgerInvariants.doubleChance_semantics
#print axioms Surebet.LedgerInvariants.swapped_orientation_symmetry
#print axioms Surebet.LedgerInvariants.paired_2way_arb_never_self_blocks
#print axioms Surebet.LedgerInvariants.paired_3way_arb_never_self_blocks
#print axioms Surebet.LedgerInvariants.intra_op_same_book_opposite_blocked
#print axioms Surebet.LedgerInvariants.anyBookConflict_catches_multileg_conflict
#print axioms Surebet.LedgerInvariants.same_direction_legs_never_conflict
#print axioms Surebet.LedgerInvariants.pilotLedger_hedged_and_settled_witness
#print axioms Surebet.LedgerInvariants.pilotLedger_global_eq_sum_books
#print axioms Surebet.LedgerInvariants.pilotLedger_caps_preserved_step
#print axioms Surebet.LedgerInvariants.pilotLedger_caps_preserved_trace
#print axioms Surebet.LedgerInvariants.pilotLedger_postponed_preserves_exposure
#print axioms Surebet.LedgerInvariants.pilotLedger_settlement_without_credit_preserves_exposure
#print axioms Surebet.LedgerInvariants.pilotLedger_settlement_pnl_exact
#print axioms Surebet.LedgerInvariants.pilotLedger_claimedKeys_monotone
#print axioms Surebet.LedgerInvariants.pilotLedger_ambiguous_blocks_duplicate_resubmit
#print axioms Surebet.LedgerInvariants.pilotLedger_ambiguous_survives_restart_and_blocks_all_claims
#print axioms Surebet.LedgerInvariants.pilotLedger_crash_restart_idempotent
#print axioms Surebet.LedgerInvariants.pilotLedger_crash_converts_pending_to_ambiguous
#print axioms Surebet.LedgerInvariants.pilotLedger_leg1_partial_accept_recovers_or_halts
#print axioms Surebet.LedgerInvariants.pilotLedger_leg2_reject_recovers_or_halts
#print axioms Surebet.LedgerInvariants.pilotLedger_leg2_partial_accept_direct_halt
#print axioms Surebet.LedgerInvariants.pilotLedger_complete_recovery_requires_exact_leg1
#print axioms Surebet.LedgerInvariants.pilotLedger_cancel_recovery_bounded_exit
#print axioms Surebet.LedgerInvariants.pilotLedger_leg1_underfill_is_not_full_accept_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_leg1_underfill_blocks_leg2_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_leg2_underfill_is_not_full_accept_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_recovery_wrong_leg1_is_noop_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_accepted_underfill_blocks_leg2_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_ambiguous_underfill_is_not_full_accept_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_crash_ack_preserves_cancel_recovery_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_accepted_leg1_blocks_parallel_claim_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_crash_blocks_active_leg1_window_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_closed_pair_crash_no_false_halt_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_reconciled_recovery_completion_fail_closed_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_claimLeg1_blocked_of_active
#print axioms Surebet.LedgerInvariants.pilotLedger_crash_active_attempt_blocks_claims
#print axioms Surebet.LedgerInvariants.pilotLedger_complete_recovery_after_terminal_settlement_noop
#print axioms Surebet.LedgerInvariants.pilotLedger_crash_ack_blocks_parallel_leg1_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_crash_ack_blocks_leg2_active_attempt_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_crash_settled_ack_recovers_generation_regression
#print axioms Surebet.LedgerInvariants.pilotLedger_crash_ack_blocks_claims_with_exposure
#print axioms Surebet.LedgerInvariants.pilotLedger_acknowledge_crash_generation_zero_exposure
#print axioms Surebet.LedgerInvariants.pilotLedger_crash_reconcile_ack_blocks_parallel_leg1_regression
#print axioms Surebet.LedgerInvariants.pilotV2_open_cost_conservation
#print axioms Surebet.LedgerInvariants.pilotV2_next_attempt_requires_proven_terminal_end
#print axioms Surebet.LedgerInvariants.pilotV2_finish_unproven_latches_halt_and_blocks_next
#print axioms Surebet.LedgerInvariants.pilotV2_failed_disarms_live
#print axioms Surebet.LedgerInvariants.pilotV2_daily_tickets_per_book_le_three
#print axioms Surebet.LedgerInvariants.pilotV2_ambiguous_overfill_or_crash_blocks_reservations
#print axioms Surebet.LedgerInvariants.pilotV2_repeatable_proven_ends_witness
