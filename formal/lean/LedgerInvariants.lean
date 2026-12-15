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

end Surebet.LedgerInvariants

/-! ## Axiom Verification (`#print axioms` for every theorem) -/

#print axioms Surebet.LedgerInvariants.init_valid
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
#print axioms Surebet.LedgerInvariants.unknown_never_credits_cash_or_inflates_available
#print axioms Surebet.LedgerInvariants.full_void_refund_exact_roundtrip
#print axioms Surebet.LedgerInvariants.partial_fill_releases_excess_hold
#print axioms Surebet.LedgerInvariants.no_double_credit_when_open_zero
#print axioms Surebet.LedgerInvariants.ticketStep_preserves_conserved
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
