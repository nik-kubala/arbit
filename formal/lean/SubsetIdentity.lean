/-
  SubsetIdentity.lean
  ===================
  Self-contained Lean 4 formal verification of R18 Subset-Verified Group Identity
  (`fxv1` fixture-scoped proof triplets, subset preservation under member drop /
  native-ID rotation, non-absorption of rotated or unknown IDs, dual-group HOLD
  fail-closed semantics, revocation/quarantine preservation, and resolution-to-cohort
  soundness).

  Pure Lean 4 core (`Init` only — ZERO Mathlib imports, ZERO `sorry`, ZERO `admit`,
  ZERO custom axioms).

  Code correspondence (relative to repository root):
    - `surebet/identity.py`
        (`fixture_proof_native`, `_fixture_proof_fingerprint`, `parse_fixture_proof_native`,
         `fixture_proof_lineage`, `fixture_evidence`, `_derive_fixture`)
    - `surebet/match_store.py`
        (`EvidenceSnapshot`: `fixture_ids`, `fixture_members`, `fixture_active_members`;
         `_evidence_record`, `_fx_import_groups`, `revoke_verified_binding`,
         `quarantine_mapping`)
    - `surebet/matcher.py`
        (`_verified_orientation`, `_fx_approved_members`, `_fixture_scoped_group_ok`,
         `_fx_is_rotated_legacy_eviction_allowed`, `_fx_anchor_outsiders_safe`,
         `_fx_relative_orient_ok`, `verify_event_group`, `cohort_compatible`,
         `current_cohort`, `resolve_verified` Pass 1 & Pass 2)
    - `surebet/identity_r13_fragility_tests.py` & `surebet/fixture_proof_tests.py`
-/

namespace Surebet.SubsetIdentity

/-! ## 1. Core Identity Types, Exact `fxv1` Keys, Triplets & Revocation/Quarantine -/

abbrev BookId := Nat
abbrev SourceId := Nat
abbrev SportId := Nat
abbrev FixtureId := Nat
abbrev NameKey := Nat
abbrev CanonId := Nat
abbrev LineageId := Nat
abbrev AnchorId := Nat
abbrev RefNs := Nat
abbrev RefVal := Nat

/-- Canonical constants for `TipsportSK` and its `prematch-cdp` source
    (`surebet/matcher.py:2558`). -/
def tipsportBook : BookId := 1
def tipsportCdpSource : SourceId := 1

/-- Native event member identifier `f"{bookmaker}:{fid}"` (`surebet/match_store.py:312`). -/
structure MemberId where
  book : BookId
  fixture : FixtureId
  deriving Repr, DecidableEq

/-- Squad competition class `(gender, age, reserve)` (`surebet/identity.py:100`). -/
structure SquadClass where
  gender : Nat
  age : Nat
  reserve : Nat
  deriving Repr, DecidableEq

/-- Exact relative side orientation (`surebet/matcher.py:2378-2385`). -/
inductive Orientation where
  | same
  | swapped
  deriving Repr, DecidableEq

/-- The three mandatory roles of an `fxv1` fixture-scoped proof triplet
    (`surebet/identity.py:306, 572-573`; `surebet/match_store.py:334, 773`). -/
inductive FxRole where
  | home
  | away
  | comp
  deriving Repr, DecidableEq

/-- Deterministic structural model of `_fixture_proof_fingerprint`
    (`surebet/identity.py:294-300`): binds `(sport, league, compId, refs, participantIds)`. -/
structure HeaderFingerprint where
  sport : SportId
  league : Nat
  compId : Option Nat
  refs : List (RefNs × RefVal)
  participantIds : Option (Nat × Nat)
  deriving Repr, DecidableEq

/-- Exact `fxv1` triplet key mirroring `match_store.py:319` (`tkey`):
    `(lineage, member, source, sport, kickoff, homeName, awayName, fingerprint)`. -/
structure TripletKey where
  lineage : LineageId
  member : MemberId
  source : SourceId
  sport : SportId
  kickoff : Int
  homeName : NameKey
  awayName : NameKey
  fingerprint : HeaderFingerprint
  deriving Repr, DecidableEq

/-- Single `fxv1` registry binding record (`surebet/match_store.py:240-253`). -/
structure FxRecord where
  role : FxRole
  key : TripletKey
  canonical : CanonId
  validUntil : Int
  revoked : Bool
  deriving Repr, DecidableEq

/-- Active predicate at snapshot time `now`: unrevoked AND strictly before `validUntil`
    (`surebet/match_store.py:445`: `revoked_at is None and at < valid_until`). -/
def FxRecord.isActive (now : Int) (r : FxRecord) : Bool :=
  (!r.revoked) && decide (now < r.validUntil)

/-- Lookup the first active `fxv1` record matching exact `(role, tk)` at `now`. -/
def findActiveRole (now : Int) (recs : List FxRecord) (role : FxRole)
    (tk : TripletKey) : Option CanonId :=
  match recs with
  | [] => none
  | r :: rest =>
    if r.isActive now && r.role == role && r.key == tk then
      some r.canonical
    else
      findActiveRole now rest role tk

/-- Exact active triplet canonical triple `(canonHome, canonAway, canonComp)` for `tk`:
    requires ALL THREE roles `{home, away, comp}` active on the SAME `TripletKey`
    and distinct canonical sides `canonHome ≠ canonAway`
    (`surebet/identity.py:576-577`; `surebet/match_store.py:333-336`). -/
def activeTripletCanon (now : Int) (recs : List FxRecord)
    (tk : TripletKey) : Option (CanonId × CanonId × CanonId) :=
  match findActiveRole now recs .home tk,
        findActiveRole now recs .away tk,
        findActiveRole now recs .comp tk with
  | some ch, some ca, some cc =>
    if ch == ca then none else some (ch, ca, cc)
  | _, _, _ => none

/-- `evidence.fixture_ids` (`surebet/match_store.py:313`): any member appearing in any
    `fxv1` record, regardless of active/revoked/expired status. -/
def inAnyFixtureIds (recs : List FxRecord) (m : MemberId) : Bool :=
  recs.any (fun r => r.key.member == m)

/-- `evidence.fixture_members[lin]` (`surebet/match_store.py:317`): any member appearing
    in any `fxv1` record under proposal lineage `lin` (active OR revoked/expired). -/
def inProposal (recs : List FxRecord) (lin : LineageId) (m : MemberId) : Bool :=
  recs.any (fun r => r.key.lineage == lin && r.key.member == m)

/-- `evidence.fixture_active_members[lin]` (`surebet/match_store.py:333-336`):
    member `m` has at least one `TripletKey` under `lin` with a complete active
    `{home, away, comp}` triplet and `canonHome ≠ canonAway`. -/
def activeApproved (now : Int) (recs : List FxRecord) (lin : LineageId)
    (m : MemberId) : Bool :=
  recs.any (fun r =>
    r.key.lineage == lin &&
    r.key.member == m &&
    (activeTripletCanon now recs r.key).isSome)

/-- Revoke or quarantine a single `(role, tk)` binding
    (`surebet/match_store.py:1026, 1203`). -/
def revokeRole (role : FxRole) (tk : TripletKey) (recs : List FxRecord) : List FxRecord :=
  recs.map (fun r =>
    if r.role == role && r.key == tk then { r with revoked := true } else r)

/-- Revoke or quarantine ALL `fxv1` bindings for member `m` under lineage `lin`. -/
def revokeMember (lin : LineageId) (m : MemberId) (recs : List FxRecord) : List FxRecord :=
  recs.map (fun r =>
    if r.key.lineage == lin && r.key.member == m then { r with revoked := true } else r)

/-! ### List & Boolean Helper Lemmas -/

private theorem mem_list_any_true {α : Type} {p : α → Bool} {xs : List α} :
    xs.any p = true ↔ ∃ x, x ∈ xs ∧ p x = true := by
  induction xs with
  | nil =>
    simp
  | cons hd tl ih =>
    simp only [List.any_cons, Bool.or_eq_true, ih, List.mem_cons]
    constructor
    · intro h
      cases h with
      | inl hp => exact ⟨hd, Or.inl rfl, hp⟩
      | inr hex =>
        cases hex with
        | intro x hx => exact ⟨x, Or.inr hx.1, hx.2⟩
    · intro hex
      cases hex with
      | intro x hx =>
        cases hx.1 with
        | inl heq =>
          subst heq
          exact Or.inl hx.2
        | inr htl =>
          exact Or.inr ⟨x, htl, hx.2⟩

private theorem mem_list_all_true {α : Type} {p : α → Bool} {xs : List α} :
    xs.all p = true ↔ ∀ x, x ∈ xs → p x = true := by
  induction xs with
  | nil =>
    simp
  | cons hd tl ih =>
    simp only [List.all_cons, Bool.and_eq_true, ih, List.mem_cons]
    constructor
    · intro ⟨hhd, htl⟩ x hx
      cases hx with
      | inl heq => subst heq; exact hhd
      | inr hin => exact htl x hin
    · intro hall
      exact ⟨hall hd (Or.inl rfl), fun x hin => hall x (Or.inr hin)⟩

private theorem findActiveRole_some_witness (now : Int) (recs : List FxRecord)
    (role : FxRole) (tk : TripletKey) (c : CanonId)
    (h : findActiveRole now recs role tk = some c) :
    ∃ r, r ∈ recs ∧ r.isActive now = true ∧ r.role = role ∧ r.key = tk ∧ r.canonical = c := by
  induction recs with
  | nil =>
    simp [findActiveRole] at h
  | cons hd tl ih =>
    simp only [findActiveRole] at h
    split at h
    · rename_i hcond
      simp only [Bool.and_eq_true, beq_iff_eq] at hcond
      injection h with hc
      exact ⟨hd, List.Mem.head tl, hcond.1.1, hcond.1.2, hcond.2, hc⟩
    · have hw := ih h
      cases hw with
      | intro r hr =>
        exact ⟨r, List.Mem.tail hd hr.1, hr.2⟩

private theorem findActiveRole_none_of_all_fail (now : Int) (recs : List FxRecord)
    (role : FxRole) (tk : TripletKey)
    (h : ∀ r, r ∈ recs → r.isActive now = true → r.role = role → r.key ≠ tk) :
    findActiveRole now recs role tk = none := by
  induction recs with
  | nil => rfl
  | cons hd tl ih =>
    simp only [findActiveRole]
    split
    · rename_i hcond
      simp only [Bool.and_eq_true, beq_iff_eq] at hcond
      exact absurd hcond.2 (h hd (List.Mem.head tl) hcond.1.1 hcond.1.2)
    · exact ih (fun r hin => h r (List.Mem.tail hd hin))

/-! ### Triplet Integrity, Exact Kickoff Expiry & Revocation/Quarantine Theorems -/

/-- Exact active-status characterization (`match_store.py:445`). -/
theorem active_record_iff (now : Int) (r : FxRecord) :
    r.isActive now = true ↔ r.revoked = false ∧ now < r.validUntil := by
  unfold FxRecord.isActive
  simp only [Bool.and_eq_true, Bool.not_eq_true', decide_eq_true_eq]

/-- **Exact Kickoff Expiry Theorem** (`fixture_proof_tests.py:300`, `identity_r13_fragility_tests.py:690`):
    at `now ≥ kickoff` (including exact kickoff `now = kickoff`), any `fxv1` record with
    `validUntil = kickoff` is strictly inactive. -/
theorem expired_at_kickoff_inactive (now kickoff : Int) (r : FxRecord)
    (hvu : r.validUntil = kickoff) (hge : kickoff ≤ now) :
    r.isActive now = false := by
  unfold FxRecord.isActive
  rw [hvu]
  have hnot : ¬ (now < kickoff) := by omega
  simp [hnot]

/-- **All-Three-Roles Requirement**: if any of `home`, `away`, or `comp` has no active
    record for `tk`, then `activeTripletCanon` returns `none`. -/
theorem triplet_requires_all_three_roles (now : Int) (recs : List FxRecord) (tk : TripletKey) :
    (findActiveRole now recs .home tk = none ∨
     findActiveRole now recs .away tk = none ∨
     findActiveRole now recs .comp tk = none) →
    activeTripletCanon now recs tk = none := by
  intro h
  unfold activeTripletCanon
  cases h with
  | inl hh => simp [hh]
  | inr hrest =>
    cases hrest with
    | inl ha =>
      cases findActiveRole now recs .home tk <;> simp [ha]
    | inr hc =>
      cases findActiveRole now recs .home tk <;>
        cases findActiveRole now recs .away tk <;> simp [hc]

/-- **Triplet Key Exactness / Hardening Theorem** (`identity_r13_fragility_tests.py:722-749`):
    if every record in `recs` with role `role` has a `TripletKey` differing from `tk`
    (e.g., mismatched `source`, `sport`, `kickoff`, `homeName`, `awayName`, `fingerprint`,
    or `lineage`), then `activeTripletCanon now recs tk = none`. -/
theorem mismatched_triplet_key_never_completes (now : Int) (recs : List FxRecord)
    (tk : TripletKey) (role : FxRole)
    (hmis : ∀ r, r ∈ recs → r.role = role → r.key ≠ tk) :
    activeTripletCanon now recs tk = none := by
  have hnone : findActiveRole now recs role tk = none :=
    findActiveRole_none_of_all_fail now recs role tk (fun r hin _ hrole => hmis r hin hrole)
  apply triplet_requires_all_three_roles
  cases role with
  | home => exact Or.inl hnone
  | away => exact Or.inr (Or.inl hnone)
  | comp => exact Or.inr (Or.inr hnone)

/-- **Single-Role Revocation / Quarantine Invalidates Triplet**:
    revoking or quarantining ANY single role (`home`, `away`, or `comp`) of `tk`
    immediately invalidates `activeTripletCanon` for `tk`. -/
theorem revoke_single_role_invalidates_triplet (now : Int) (recs : List FxRecord)
    (role : FxRole) (tk : TripletKey) :
    activeTripletCanon now (revokeRole role tk recs) tk = none := by
  have hnone : findActiveRole now (revokeRole role tk recs) role tk = none := by
    apply findActiveRole_none_of_all_fail
    intro r hin hact hrole hkey
    unfold revokeRole at hin
    have hmap := List.mem_map.mp hin
    cases hmap with
    | intro orig horig =>
      have hsub := horig.2
      split at hsub
      · subst hsub
        simp [FxRecord.isActive] at hact
      · rename_i hnc
        subst hsub
        exact hnc (by simp [hrole, hkey])
  apply triplet_requires_all_three_roles
  cases role with
  | home => exact Or.inl hnone
  | away => exact Or.inr (Or.inl hnone)
  | comp => exact Or.inr (Or.inr hnone)

/-- **Revocation Preserves Proposal & Fixture-ID Tombstone Membership**:
    revoking/quarantining a role NEVER erases the member from `inProposal` (`fixture_members`)
    or `inAnyFixtureIds` (`fixture_ids`), ensuring present revoked members still fail closed. -/
theorem revoke_role_preserves_tombstone_membership (role : FxRole) (tk : TripletKey)
    (recs : List FxRecord) (lin : LineageId) (m : MemberId) :
    inProposal (revokeRole role tk recs) lin m = inProposal recs lin m ∧
    inAnyFixtureIds (revokeRole role tk recs) m = inAnyFixtureIds recs m := by
  constructor
  · induction recs with
    | nil => rfl
    | cons hd tl ih =>
      unfold inProposal revokeRole at ih ⊢
      simp only [List.map_cons, List.any_cons]
      have hkey : (if hd.role == role && hd.key == tk then { hd with revoked := true } else hd).key = hd.key := by
        split <;> rfl
      rw [hkey, ih]
  · induction recs with
    | nil => rfl
    | cons hd tl ih =>
      unfold inAnyFixtureIds revokeRole at ih ⊢
      simp only [List.map_cons, List.any_cons]
      have hkey : (if hd.role == role && hd.key == tk then { hd with revoked := true } else hd).key = hd.key := by
        split <;> rfl
      rw [hkey, ih]

/-- **Full Member Revocation / Quarantine Deactivates Member While Preserving Tombstone**:
    after `revokeMember lin m recs`, `activeApproved` is strictly `false` for `(lin, m)`,
    while `inProposal` and `inAnyFixtureIds` are completely preserved. -/
theorem revoke_member_deactivates_and_preserves_tombstone (now : Int)
    (recs : List FxRecord) (lin : LineageId) (m : MemberId) :
    activeApproved now (revokeMember lin m recs) lin m = false ∧
    inProposal (revokeMember lin m recs) lin m = inProposal recs lin m ∧
    inAnyFixtureIds (revokeMember lin m recs) m = inAnyFixtureIds recs m := by
  refine ⟨?_, ?_, ?_⟩
  · cases hact : activeApproved now (revokeMember lin m recs) lin m with
    | false => rfl
    | true =>
      exfalso
      unfold activeApproved at hact
      have hex := mem_list_any_true.mp hact
      cases hex with
      | intro r hr =>
        have hcond := hr.2
        simp only [Bool.and_eq_true, beq_iff_eq] at hcond
        have hlin : r.key.lineage = lin := hcond.1.1
        have hm : r.key.member = m := hcond.1.2
        have hsome := hcond.2
        have hhomeNone : findActiveRole now (revokeMember lin m recs) .home r.key = none := by
          apply findActiveRole_none_of_all_fail
          intro r' hin' hact' _ hkey'
          unfold revokeMember at hin'
          have hmap := List.mem_map.mp hin'
          cases hmap with
          | intro orig horig =>
            have hsub := horig.2
            split at hsub
            · subst hsub
              simp [FxRecord.isActive] at hact'
            · rename_i hnc
              subst hsub
              have : orig.key.lineage = lin ∧ orig.key.member = m := by
                rw [hkey']; exact ⟨hlin, hm⟩
              exact hnc (by simp [this.1, this.2])
        have htripNone : activeTripletCanon now (revokeMember lin m recs) r.key = none :=
          triplet_requires_all_three_roles now (revokeMember lin m recs) r.key (Or.inl hhomeNone)
        rw [htripNone] at hsome
        simp at hsome
  · induction recs with
    | nil => rfl
    | cons hd tl ih =>
      unfold inProposal revokeMember at ih ⊢
      simp only [List.map_cons, List.any_cons]
      have hkey : (if hd.key.lineage == lin && hd.key.member == m then { hd with revoked := true } else hd).key = hd.key := by
        split <;> rfl
      rw [hkey, ih]
  · induction recs with
    | nil => rfl
    | cons hd tl ih =>
      unfold inAnyFixtureIds revokeMember at ih ⊢
      simp only [List.map_cons, List.any_cons]
      have hkey : (if hd.key.lineage == lin && hd.key.member == m then { hd with revoked := true } else hd).key = hd.key := by
        split <;> rfl
      rw [hkey, ih]

/-- **Active Approved Implies Proposal & Fixture-ID Membership**:
    any active-approved member of `lin` is necessarily recorded in both
    `inProposal` and `inAnyFixtureIds`. -/
theorem activeApproved_implies_inProposal_and_fixtureIds (now : Int)
    (recs : List FxRecord) (lin : LineageId) (m : MemberId)
    (h : activeApproved now recs lin m = true) :
    inProposal recs lin m = true ∧ inAnyFixtureIds recs m = true := by
  unfold activeApproved at h
  have hex := mem_list_any_true.mp h
  cases hex with
  | intro r hr =>
    have hc := hr.2
    simp only [Bool.and_eq_true, beq_iff_eq] at hc
    constructor
    · unfold inProposal
      exact mem_list_any_true.mpr ⟨r, hr.1, by simp [hc.1.1, hc.1.2]⟩
    · unfold inAnyFixtureIds
      exact mem_list_any_true.mpr ⟨r, hr.1, by simp [hc.1.2]⟩

/-! ## 2. FixtureEvidence Derivation, Header Drift Rejection & Orientation Algebra -/

abbrev Side := CanonId × SquadClass

def sideLe (a b : Side) : Bool :=
  a.1 < b.1 || (a.1 == b.1 && (a.2.gender < b.2.gender ||
    (a.2.gender == b.2.gender && (a.2.age < b.2.age ||
      (a.2.age == b.2.age && a.2.reserve ≤ b.2.reserve)))))

/-- Canonicalized unordered pair of sides, mirroring `tuple(sorted(sides))`
    (`surebet/identity.py:629`). -/
def unorderedSides (h a : Side) : Side × Side :=
  if sideLe h a then (h, a) else (a, h)

/-- Canonicalized squad-class shape `tuple(sorted((is_pair, cls)))`
    (`surebet/matcher.py:2629`). -/
def squadLe (a b : SquadClass) : Bool :=
  a.gender < b.gender || (a.gender == b.gender && (a.age < b.age ||
    (a.age == b.age && a.reserve ≤ b.reserve)))

def unorderedSquadShape (h a : SquadClass) : SquadClass × SquadClass :=
  if squadLe h a then (h, a) else (a, h)

structure CanonicalInstance where
  sport : SportId
  live : Bool
  kickoff : Int
  sides : Side × Side
  deriving Repr, DecidableEq

/-- Observed native fixture header from a bookmaker feed (`surebet/models.py:Event`). -/
structure FixtureHeader where
  member : MemberId
  source : SourceId
  sport : SportId
  live : Bool
  kickoff : Int
  homeName : NameKey
  awayName : NameKey
  league : Nat
  compId : Option Nat
  participantIds : Option (Nat × Nat)
  squadHome : SquadClass
  squadAway : SquadClass
  isPair : Bool
  identityConflict : Bool
  duplicateId : Bool
  generalHome : Option CanonId
  generalAway : Option CanonId
  generalComp : Option CanonId
  anchors : List AnchorId
  refs : List (RefNs × RefVal)
  country : Option Nat
  esportGame : Option Nat
  deriving Repr, DecidableEq

def FixtureHeader.fingerprint (h : FixtureHeader) : HeaderFingerprint where
  sport := h.sport
  league := h.league
  compId := h.compId
  refs := h.refs
  participantIds := h.participantIds

def FixtureHeader.tripletKey (lin : LineageId) (h : FixtureHeader) : TripletKey where
  lineage := lin
  member := h.member
  source := h.source
  sport := h.sport
  kickoff := h.kickoff
  homeName := h.homeName
  awayName := h.awayName
  fingerprint := h.fingerprint

/-- Check whether `h` matches the non-lineage fields of a `TripletKey`. -/
def headerMatchesKey (h : FixtureHeader) (tk : TripletKey) : Bool :=
  h.tripletKey tk.lineage == tk

structure FxSignature where
  member : MemberId
  source : SourceId
  lineage : LineageId
  canonInst : CanonicalInstance
  homeSide : Side
  awaySide : Side
  competition : CanonId
  anchors : List AnchorId
  refs : List (RefNs × RefVal)
  country : Option Nat
  esportGame : Option Nat
  hasTipsportPids : Bool
  deriving Repr, DecidableEq

/-- Find the first active `TripletKey` in `recs` matching exact header `h`. -/
def findMatchingActiveTriplet (now : Int) (recs : List FxRecord)
    (h : FixtureHeader) : Option (LineageId × CanonId × CanonId × CanonId) :=
  let rec go : List FxRecord → Option (LineageId × CanonId × CanonId × CanonId)
    | [] => none
    | r :: rest =>
      if headerMatchesKey h r.key then
        match activeTripletCanon now recs r.key with
        | some (ch, ca, cc) => some (r.key.lineage, ch, ca, cc)
        | none => go rest
      else
        go rest
  go recs

private theorem findMatchingActiveTriplet_go_sound (now : Int) (allRecs : List FxRecord)
    (h : FixtureHeader) (cur : List FxRecord) (lin : LineageId) (ch ca cc : CanonId)
    (hsub : ∀ r, r ∈ cur → r ∈ allRecs)
    (hres : findMatchingActiveTriplet.go now allRecs h cur = some (lin, ch, ca, cc)) :
    ∃ r, r ∈ allRecs ∧ headerMatchesKey h r.key = true ∧ r.key.lineage = lin ∧
      activeTripletCanon now allRecs r.key = some (ch, ca, cc) := by
  induction cur with
  | nil =>
    simp [findMatchingActiveTriplet.go] at hres
  | cons hd tl ih =>
    simp only [findMatchingActiveTriplet.go] at hres
    split at hres
    · rename_i hm
      cases htc : activeTripletCanon now allRecs hd.key with
      | none =>
        rw [htc] at hres
        exact ih (fun r hin => hsub r (List.Mem.tail hd hin)) hres
      | some triple =>
        rw [htc] at hres
        cases triple with
        | mk c1 rest =>
          cases rest with
          | mk c2 c3 =>
            injection hres with heq
            injection heq with h1 h2
            injection h2 with h2a h2b
            injection h2b with h3 h4
            subst h1; subst h2a; subst h3; subst h4
            exact ⟨hd, hsub hd (List.Mem.head tl), hm, rfl, htc⟩
    · exact ih (fun r hin => hsub r (List.Mem.tail hd hin)) hres

/-- Exact `fixture_evidence(..., fixture_proof=True)` derivation (`surebet/identity.py:484-630`).
    Fails closed (`none`) on unavailable registry, live fixtures, doubles pairs,
    `identity_conflict`, duplicate IDs, missing/revoked/expired/drifted triplet,
    or disagreement with any general participant/competition binding. -/
def deriveFxSignature (regAvail : Bool) (now : Int) (recs : List FxRecord)
    (h : FixtureHeader) : Option FxSignature :=
  if !regAvail || h.live || h.isPair || h.identityConflict || h.duplicateId then
    none
  else
    match findMatchingActiveTriplet now recs h with
    | none => none
    | some (lin, ch, ca, cc) =>
      let homeConflict := match h.generalHome with | some gh => gh != ch | none => false
      let awayConflict := match h.generalAway with | some ga => ga != ca | none => false
      let compConflict := match h.generalComp with | some gc => gc != cc | none => false
      if homeConflict || awayConflict || compConflict then
        none
      else
        let hs : Side := (ch, h.squadHome)
        let as_ : Side := (ca, h.squadAway)
        if hs == as_ then none
        else
          let tipsPids := match h.participantIds with
            | some (p1, p2) => p1 != 0 && p2 != 0
            | none => false
          some {
            member := h.member
            source := h.source
            lineage := lin
            canonInst := {
              sport := h.sport
              live := false
              kickoff := h.kickoff
              sides := unorderedSides hs as_
            }
            homeSide := hs
            awaySide := as_
            competition := cc
            anchors := h.anchors
            refs := h.refs
            country := h.country
            esportGame := h.esportGame
            hasTipsportPids := tipsPids
          }

/-- Exact orientation between two `FxSignature`s (`surebet/matcher.py:2378-2385`). -/
def verifiedOrientation (a b : FxSignature) : Option Orientation :=
  if a.canonInst != b.canonInst then
    none
  else if a.homeSide == b.homeSide && a.awaySide == b.awaySide then
    some .same
  else if a.homeSide == b.awaySide && a.awaySide == b.homeSide then
    some .swapped
  else
    none

/-- Z/2Z orientation composition (`same` = identity, `swapped` = involution). -/
def orientCompose : Orientation → Orientation → Orientation
  | .same, o => o
  | .swapped, .same => .swapped
  | .swapped, .swapped => .same

/-- Relative orientation frame check on the overlap of a legacy group and an fx group
    (`surebet/matcher.py:2695-2711` `_fx_relative_orient_ok`). -/
def relativeOrientOk (legOrient fxOrient : MemberId → Option Orientation)
    (shared : List MemberId) : Bool :=
  match shared with
  | [] => false
  | ref :: rest =>
    match legOrient ref, fxOrient ref with
    | some rl, some rf =>
      let sameFrame := (rl == rf)
      rest.all (fun m =>
        match legOrient m, fxOrient m with
        | some lo, some fo => (lo == fo) == sameFrame
        | _, _ => false)
    | _, _ => false

/-! ### Header Exactness, Drift Rejection & Orientation Theorems -/

/-- Reflexivity of `verifiedOrientation`. -/
theorem verifiedOrientation_refl (a : FxSignature) :
    verifiedOrientation a a = some .same := by
  unfold verifiedOrientation
  simp

/-- Swapping home and away sides on the same canonical instance yields `.swapped`. -/
theorem verifiedOrientation_swap (a b : FxSignature)
    (hinst : a.canonInst = b.canonInst)
    (hneq : a.homeSide ≠ a.awaySide)
    (hha : a.homeSide = b.awaySide)
    (hah : a.awaySide = b.homeSide) :
    verifiedOrientation a b = some .swapped := by
  unfold verifiedOrientation
  have h1 : (a.canonInst != b.canonInst) = false := by simp [hinst]
  have h2 : (a.homeSide == b.homeSide) = false := by
    rw [← hah]; exact beq_false_of_ne hneq
  rw [h1, h2]
  simp [hha, hah]

/-- Symmetry of `verifiedOrientation`. -/
theorem verifiedOrientation_symm (a b : FxSignature) :
    verifiedOrientation a b = verifiedOrientation b a := by
  unfold verifiedOrientation
  by_cases hi : a.canonInst = b.canonInst
  · have h1 : (a.canonInst != b.canonInst) = false := by simp [hi]
    have h2 : (b.canonInst != a.canonInst) = false := by simp [hi]
    rw [h1, h2]
    simp only [Bool.false_eq_true, ↓reduceIte]
    by_cases hs : a.homeSide = b.homeSide ∧ a.awaySide = b.awaySide
    · simp [hs.1, hs.2]
    · have b1 : (a.homeSide == b.homeSide && a.awaySide == b.awaySide) = false := by
        cases hhh : (a.homeSide == b.homeSide) <;> cases haa : (a.awaySide == b.awaySide) <;>
          simp_all
      have b1' : (b.homeSide == a.homeSide && b.awaySide == a.awaySide) = false := by
        cases hhh : (b.homeSide == a.homeSide) <;> cases haa : (b.awaySide == a.awaySide) <;>
          simp_all
      rw [b1, b1']
      simp only [Bool.false_eq_true, ↓reduceIte]
      by_cases hw : a.homeSide = b.awaySide ∧ a.awaySide = b.homeSide
      · simp [hw.1, hw.2]
      · have b2 : (a.homeSide == b.awaySide && a.awaySide == b.homeSide) = false := by
          cases hha : (a.homeSide == b.awaySide) <;> cases hah : (a.awaySide == b.homeSide) <;>
            simp_all
        have b2' : (b.homeSide == a.awaySide && b.awaySide == a.homeSide) = false := by
          cases hha : (b.homeSide == a.awaySide) <;> cases hah : (b.awaySide == a.homeSide) <;>
            simp_all
        rw [b2, b2']
  · have h1 : (a.canonInst != b.canonInst) = true := bne_iff_ne.mpr hi
    have h2 : (b.canonInst != a.canonInst) = true := bne_iff_ne.mpr (fun h => hi h.symm)
    rw [h1, h2]
    simp

/-- Transitivity (Z/2Z composition) of `verifiedOrientation` for distinct-sided signatures. -/
theorem verifiedOrientation_trans (a b c : FxSignature) (o1 o2 : Orientation)
    (hneq : a.homeSide ≠ a.awaySide)
    (h1 : verifiedOrientation a b = some o1)
    (h2 : verifiedOrientation b c = some o2) :
    verifiedOrientation a c = some (orientCompose o1 o2) := by
  unfold verifiedOrientation at h1 h2 ⊢
  split at h1
  · contradiction
  · rename_i hi1
    simp only [bne_iff_ne, Decidable.not_not] at hi1
    split at h2
    · contradiction
    · rename_i hi2
      simp only [bne_iff_ne, Decidable.not_not] at hi2
      have hi13 : (a.canonInst != c.canonInst) = false := by simp [hi1, hi2]
      rw [hi13]
      simp only [Bool.false_eq_true, ↓reduceIte]
      split at h1
      · rename_i hs1
        simp only [Bool.and_eq_true, beq_iff_eq] at hs1
        injection h1 with ho1; subst ho1
        split at h2
        · rename_i hs2
          simp only [Bool.and_eq_true, beq_iff_eq] at hs2
          injection h2 with ho2; subst ho2
          simp [hs1.1, hs1.2, hs2.1, hs2.2, orientCompose]
        · split at h2
          · rename_i hns2 hsw2
            simp only [Bool.and_eq_true, beq_iff_eq] at hsw2
            injection h2 with ho2; subst ho2
            have hne1 : (a.homeSide == c.homeSide) = false := by
              have hc : c.homeSide = a.awaySide := hsw2.2.symm.trans hs1.2.symm
              rw [hc]; exact beq_false_of_ne hneq
            rw [hne1]
            simp [hs1.1, hs1.2, hsw2.1, hsw2.2, orientCompose]
          · contradiction
      · split at h1
        · rename_i hns1 hsw1
          simp only [Bool.and_eq_true, beq_iff_eq] at hsw1
          injection h1 with ho1; subst ho1
          split at h2
          · rename_i hs2
            simp only [Bool.and_eq_true, beq_iff_eq] at hs2
            injection h2 with ho2; subst ho2
            have hne1 : (a.homeSide == c.homeSide) = false := by
              have hc : c.homeSide = a.awaySide := hs2.1.symm.trans hsw1.2.symm
              rw [hc]; exact beq_false_of_ne hneq
            rw [hne1]
            simp [hsw1.1, hsw1.2, hs2.1, hs2.2, orientCompose]
          · split at h2
            · rename_i hns2 hsw2
              simp only [Bool.and_eq_true, beq_iff_eq] at hsw2
              injection h2 with ho2; subst ho2
              simp [hsw1.1, hsw1.2, hsw2.1, hsw2.2, orientCompose]
            · contradiction
        · contradiction

/-- **Swapped Home/Away Breaks Exact `fxv1` Key Match** (`fixture_proof_tests.py:235`):
    if an event approved with `(homeName, awayName)` (`homeName ≠ awayName`) swaps its
    native home and away names at runtime, `headerMatchesKey` is strictly `false`. -/
theorem swapped_home_away_breaks_fx_key (h : FixtureHeader) (tk : TripletKey)
    (hm : headerMatchesKey h tk = true)
    (hneq : h.homeName ≠ h.awayName) :
    headerMatchesKey { h with homeName := h.awayName, awayName := h.homeName } tk = false := by
  unfold headerMatchesKey at hm ⊢
  simp only [beq_iff_eq] at hm
  rw [beq_eq_false_iff_ne]
  intro heq
  have h1 : h.homeName = tk.homeName := by rw [← hm]; rfl
  have h2 : h.awayName = tk.homeName := by rw [← heq]; rfl
  exact hneq (h1.trans h2.symm)

/-- **Header Drift Breaks Exact `fxv1` Key Match**:
    changing ANY of `fixture` ID, `source`, `sport`, `kickoff`, `homeName`, `awayName`,
    `league`, `compId`, `refs`, or `participantIds` strictly breaks `headerMatchesKey`. -/
theorem header_drift_breaks_fx_key (h h' : FixtureHeader) (tk : TripletKey)
    (hm : headerMatchesKey h tk = true)
    (hdrift : h.member ≠ h'.member ∨ h.source ≠ h'.source ∨ h.sport ≠ h'.sport ∨
              h.kickoff ≠ h'.kickoff ∨ h.homeName ≠ h'.homeName ∨ h.awayName ≠ h'.awayName ∨
              h.fingerprint ≠ h'.fingerprint) :
    headerMatchesKey h' tk = false := by
  unfold headerMatchesKey at hm ⊢
  simp only [beq_iff_eq] at hm
  rw [beq_eq_false_iff_ne]
  intro heq
  have htk : h.tripletKey tk.lineage = h'.tripletKey tk.lineage := hm.trans heq.symm
  unfold FixtureHeader.tripletKey at htk
  injection htk with _ hmem hsrc hsp hk hh ha hfp
  cases hdrift with
  | inl x => exact x hmem
  | inr hdrift => cases hdrift with
    | inl x => exact x hsrc
    | inr hdrift => cases hdrift with
      | inl x => exact x hsp
      | inr hdrift => cases hdrift with
        | inl x => exact x hk
        | inr hdrift => cases hdrift with
          | inl x => exact x hh
          | inr hdrift => cases hdrift with
            | inl x => exact x ha
            | inr x => exact x hfp

/-- **Live Fixtures & Doubles Pairs Never Derive `fxv1`**
    (`fixture_proof_tests.py:275, 293`). -/
theorem live_or_pair_never_derives_fx (regAvail : Bool) (now : Int)
    (recs : List FxRecord) (h : FixtureHeader)
    (hbad : h.live = true ∨ h.isPair = true ∨ h.identityConflict = true ∨ h.duplicateId = true) :
    deriveFxSignature regAvail now recs h = none := by
  unfold deriveFxSignature
  cases hbad with
  | inl x => simp [x]
  | inr hbad => cases hbad with
    | inl x => simp [x]
    | inr hbad => cases hbad with
      | inl x => simp [x]
      | inr x => simp [x]

/-- **General Binding Disagreement Vetoes `fxv1`**
    (`surebet/identity.py:580-582, 623-624`; `fixture_proof_tests.py:259`). -/
theorem general_binding_conflict_vetoes_fx (regAvail : Bool) (now : Int)
    (recs : List FxRecord) (h : FixtureHeader) (lin : LineageId) (ch ca cc : CanonId)
    (hfind : findMatchingActiveTriplet now recs h = some (lin, ch, ca, cc))
    (hconf : (∃ gh, h.generalHome = some gh ∧ gh ≠ ch) ∨
             (∃ ga, h.generalAway = some ga ∧ ga ≠ ca) ∨
             (∃ gc, h.generalComp = some gc ∧ gc ≠ cc)) :
    deriveFxSignature regAvail now recs h = none := by
  unfold deriveFxSignature
  split
  · rfl
  · rw [hfind]
    dsimp only
    cases hconf with
    | inl hh =>
      cases hh with
      | intro gh hgh =>
        have hb : (gh != ch) = true := bne_iff_ne.mpr hgh.2
        simp [hgh.1, hb]
    | inr hr =>
      cases hr with
      | inl ha =>
        cases ha with
        | intro ga hga =>
          have hb : (ga != ca) = true := bne_iff_ne.mpr hga.2
          simp [hga.1, hb]
      | inr hc =>
        cases hc with
        | intro gc hgc =>
          have hb : (gc != cc) = true := bne_iff_ne.mpr hgc.2
          simp [hgc.1, hb]

/-- **Soundness of `deriveFxSignature`**: any header that succeeds in deriving an
    `FxSignature` necessarily belongs to `activeApproved` under `sig.lineage`,
    has `sig.canonInst.live = false`, and matches exact `(member, source, sport, kickoff)`. -/
theorem deriveFxSignature_implies_activeApproved (regAvail : Bool) (now : Int)
    (recs : List FxRecord) (h : FixtureHeader) (sig : FxSignature)
    (hder : deriveFxSignature regAvail now recs h = some sig) :
    regAvail = true ∧
    sig.member = h.member ∧
    sig.canonInst.sport = h.sport ∧
    sig.canonInst.live = false ∧
    sig.canonInst.kickoff = h.kickoff ∧
    activeApproved now recs sig.lineage sig.member = true := by
  unfold deriveFxSignature at hder
  split at hder
  · contradiction
  · rename_i hok
    simp only [Bool.or_eq_true, Bool.not_eq_true', not_or] at hok
    have hreg : regAvail = true := by
      cases regAvail with
      | true => rfl
      | false => exact absurd rfl hok.1.1.1.1
    cases hfind : findMatchingActiveTriplet now recs h with
    | none =>
      rw [hfind] at hder; simp at hder
    | some quad =>
      rw [hfind] at hder
      cases quad with
      | mk lin rest =>
        cases rest with
        | mk ch rest2 =>
          cases rest2 with
          | mk ca cc =>
            dsimp only at hder
            split at hder
            · contradiction
            · split at hder
              · contradiction
              · injection hder with hsig
                subst hsig
                have hw := findMatchingActiveTriplet_go_sound now recs h recs lin ch ca cc
                  (fun _ hin => hin) hfind
                cases hw with
                | intro r hr =>
                  have hm : h.tripletKey r.key.lineage = r.key := by
                    have hmk := hr.2.1
                    unfold headerMatchesKey at hmk
                    exact beq_iff_eq.mp hmk
                  have hmem : r.key.member = h.member := by rw [← hm]; rfl
                  refine ⟨hreg, rfl, rfl, rfl, rfl, ?_⟩
                  unfold activeApproved
                  exact mem_list_any_true.mpr ⟨r, hr.1, by simp [hr.2.2.1, hmem, hr.2.2.2]⟩

/-! ## 3. R18 Subset-Verified Group Identity Model & Decision Procedure -/

/-- Outcome of R18 subset-verified `fxv1` resolution (`resolve_verified` Pass 2). -/
inductive FxDecision where
  | verified (members : List MemberId)
  | hold
  deriving Repr, DecidableEq

/-- A Pass-1 verified legacy group (`surebet/matcher.py:3269-3301, 3393-3400`). -/
structure LegacyGroup where
  groupId : Nat
  members : List MemberId
  orient : MemberId → Option Orientation
  /-- Whether member `m` stands on general permanent `participant`/`participant_id`/`competition`
      registry bindings (`surebet/matcher.py:2591`). -/
  hasPermanentBinding : MemberId → Bool

/-- An observed anchor-sharing peer outside candidate subset `S`
    (`surebet/matcher.py:3437-3449, 2596-2692`). -/
structure AnchorOutsider where
  member : MemberId
  sport : SportId
  live : Bool
  kickoff : Int
  competition : Option CanonId
  squadShape : SquadClass × SquadClass
  isPair : Bool
  mappedSides : List CanonId
  anchors : List AnchorId
  refs : List (RefNs × RefVal)
  country : Option Nat
  esportGame : Option Nat
  /-- Pass-1 `blocked` status or missing legacy sig (`surebet/matcher.py:3444`). -/
  blockedOrNoSig : Bool
  /-- `_spelling_only` + raw-word overlap check (`surebet/matcher.py:2685-2691`). -/
  spellingAndWordsOk : Bool
  /-- 2-hop secondary anchor safety (`cohort_compatible` and Pass 1):
      no denied pair on secondary anchors, distinct lowercased bookmakers, short-word
      overlap, and no collision with `outside`. This input assumes complete peer
      retrieval even for anchors of returning proposal members. Indexed retrieval
      in `current_cohort` is exercised by `verify_subset_identity.py`, suite 7. -/
  secondaryHopSafe : Bool
  deriving Repr, DecidableEq

/-- Complete resolution / cohort-compatibility snapshot context. -/
structure SnapshotContext where
  now : Int
  registryAvailable : Bool
  spellingTolerance : Bool
  records : List FxRecord
  /-- All native event IDs currently present in the live scan (`present_ids`). -/
  presentIds : List MemberId
  /-- Symmetric operator denial predicate (`evidence.denied | overrides=='different'`). -/
  denied : MemberId → MemberId → Bool
  /-- Pass-1 verified legacy groups in the current scan/candidate cohort. -/
  legacyGroups : List LegacyGroup
  /-- Observed anchor-sharing outsiders outside candidate subset `S`. -/
  outsiders : List AnchorOutsider
  /-- Pass-1 `instances[inst] \ S`, including general bindings of IDs in other fx proposals.
      An observed fx triplet is a separate veto and cannot replace this input. -/
  hasSameInstanceNonFx : Bool
  /-- Whether any fx-known event collided into `fx_conflicts` or `blocked_instances`. -/
  hasInstanceConflict : Bool

/-- Pairwise distinctness of a `List Nat` (used for distinct lowercased bookmakers). -/
def noDupNat : List Nat → Bool
  | [] => true
  | x :: xs => !(xs.any (fun y => y == x)) && noDupNat xs

/-- Membership predicate on `List MemberId`. -/
def memMember (m : MemberId) (ms : List MemberId) : Bool :=
  ms.any (fun x => x == m)

/-- No denied pair among a list of member IDs (`surebet/matcher.py:2994-2996`). -/
def noDeniedPairs (denied : MemberId → MemberId → Bool) : List MemberId → Bool
  | [] => true
  | x :: xs => !(xs.any (fun y => denied x y || denied y x)) && noDeniedPairs denied xs

/-- Non-conflicting `(namespace, value)` reference pairs across a combined ref list
    (`surebet/matcher.py:2515-2517, 2664-2666`). -/
def refsConsistent : List (RefNs × RefVal) → Bool
  | [] => true
  | (ns, val) :: rest =>
    rest.all (fun p => p.1 != ns || p.2 == val) && refsConsistent rest

/-- Compatible optional metadata across a list (e.g. `country` / `esportGame`). -/
def optConsistent : List (Option Nat) → Bool
  | [] => true
  | none :: rest => optConsistent rest
  | some v :: rest =>
    rest.all (fun o => match o with | none => true | some w => w == v) && optConsistent rest

/-- Derive all signatures for a candidate list `S`, returning `none` if any member fails. -/
def deriveAll (regAvail : Bool) (now : Int) (recs : List FxRecord)
    : List FixtureHeader → Option (List FxSignature)
  | [] => some []
  | h :: rest =>
    match deriveFxSignature regAvail now recs h, deriveAll regAvail now recs rest with
    | some sig, some sigs => some (sig :: sigs)
    | _, _ => none

private theorem deriveAll_length (regAvail : Bool) (now : Int) (recs : List FxRecord)
    (S : List FixtureHeader) (sigs : List FxSignature)
    (h : deriveAll regAvail now recs S = some sigs) :
    sigs.length = S.length := by
  induction S generalizing sigs with
  | nil =>
    simp [deriveAll] at h; subst h; rfl
  | cons hd tl ih =>
    simp only [deriveAll] at h
    cases h1 : deriveFxSignature regAvail now recs hd with
    | none => rw [h1] at h; simp at h
    | some s =>
      rw [h1] at h
      cases h2 : deriveAll regAvail now recs tl with
      | none => rw [h2] at h; simp at h
      | some ss =>
        rw [h2] at h
        injection h with heq
        subst heq
        simp [ih ss h2]

private theorem deriveAll_members (regAvail : Bool) (now : Int) (recs : List FxRecord)
    (S : List FixtureHeader) (sigs : List FxSignature)
    (h : deriveAll regAvail now recs S = some sigs) :
    sigs.map (·.member) = S.map (·.member) := by
  induction S generalizing sigs with
  | nil =>
    simp [deriveAll] at h; subst h; rfl
  | cons hd tl ih =>
    simp only [deriveAll] at h
    cases h1 : deriveFxSignature regAvail now recs hd with
    | none => rw [h1] at h; simp at h
    | some s =>
      rw [h1] at h
      cases h2 : deriveAll regAvail now recs tl with
      | none => rw [h2] at h; simp at h
      | some ss =>
        rw [h2] at h
        injection h with heq
        subst heq
        have hsound := deriveFxSignature_implies_activeApproved regAvail now recs hd s h1
        simp [hsound.2.1, ih ss h2]

private theorem deriveAll_mem_sound (regAvail : Bool) (now : Int) (recs : List FxRecord)
    (S : List FixtureHeader) (sigs : List FxSignature)
    (h : deriveAll regAvail now recs S = some sigs) :
    ∀ s, s ∈ sigs → ∃ hdr, hdr ∈ S ∧ deriveFxSignature regAvail now recs hdr = some s := by
  induction S generalizing sigs with
  | nil =>
    simp [deriveAll] at h; subst h; intro s hs; cases hs
  | cons hd tl ih =>
    simp only [deriveAll] at h
    cases h1 : deriveFxSignature regAvail now recs hd with
    | none => rw [h1] at h; simp at h
    | some s0 =>
      rw [h1] at h
      cases h2 : deriveAll regAvail now recs tl with
      | none => rw [h2] at h; simp at h
      | some ss =>
        rw [h2] at h
        injection h with heq
        subst heq
        intro s hs
        cases hs with
        | head => exact ⟨hd, List.Mem.head tl, h1⟩
        | tail _ htl =>
          have hprev := ih ss h2 s htl
          cases hprev with
          | intro hdr hhdr => exact ⟨hdr, List.Mem.tail hd hhdr.1, hhdr.2⟩

/-- Core group-internal validity check mirroring `verify_event_group` + `_fixture_scoped_group_ok`
    + `_cohort_evidence` (`surebet/matcher.py:2525-2574, 2714-2763`). -/
def groupCoreValid (now : Int) (recs : List FxRecord)
    (denied : MemberId → MemberId → Bool) (sigs : List FxSignature) : Bool :=
  match sigs with
  | [] => false
  | founder :: rest =>
    -- Quorum: at least 2 members (`len(items) >= 2`)
    decide (sigs.length ≥ 2) &&
    -- Quorum: at least one TipsportSK prematch-cdp member with both participant_ids
    sigs.any (fun s => s.member.book == tipsportBook && s.source == tipsportCdpSource && s.hasTipsportPids) &&
    -- Distinct bookmakers across the subset
    noDupNat (sigs.map (fun s => s.member.book)) &&
    -- Single shared lineage `(file, proposal)` across all members
    rest.all (fun s => s.lineage == founder.lineage) &&
    -- Every member is in `activeApproved` for that lineage
    sigs.all (fun s => activeApproved now recs founder.lineage s.member) &&
    -- Exact canonical instance, orientation, and competition agreement across all members
    rest.all (fun s =>
      s.canonInst == founder.canonInst &&
      (verifiedOrientation founder s).isSome &&
      s.competition == founder.competition) &&
    -- Compatible refs, league countries, and esports game titles
    refsConsistent (sigs.flatMap (fun s => s.refs)) &&
    optConsistent (sigs.map (fun s => s.country)) &&
    optConsistent (sigs.map (fun s => s.esportGame)) &&
    -- No denied pair among members
    noDeniedPairs denied (sigs.map (fun s => s.member))

/-- Relative fx orientation lookup of `m` against `founder`. -/
def fxOrientOf (founder : FxSignature) (sigs : List FxSignature)
    (m : MemberId) : Option Orientation :=
  match sigs.find? (fun s => s.member == m) with
  | none => none
  | some s => verifiedOrientation founder s

/-- Check whether bookmaker `b` has an active-approved member of `lin` that is
    currently absent from `sIds` (`absent_books` in `surebet/matcher.py:3482, 2908`). -/
def isAbsentApprovedBook (now : Int) (recs : List FxRecord) (lin : LineageId)
    (sIds : List MemberId) (b : BookId) : Bool :=
  recs.any (fun r =>
    r.key.lineage == lin &&
    r.key.member.book == b &&
    !(memMember r.key.member sIds) &&
    (activeTripletCanon now recs r.key).isSome)

/-- Exact model of `_fx_anchor_outsiders_safe` + 2-hop safety
    (`surebet/matcher.py:2596-2692, 2839-2870`). -/
def outsidersSafe (ctx : SnapshotContext) (founder : FxSignature)
    (sigs : List FxSignature) : Bool :=
  match ctx.outsiders with
  | [] => true
  | _ :: _ =>
    let sIds := sigs.map (fun s => s.member)
    let oIds := ctx.outsiders.map (fun u => u.member)
    let allBooks := sigs.map (fun s => s.member.book) ++ ctx.outsiders.map (fun u => u.member.book)
    let sAnchors := sigs.flatMap (fun s => s.anchors)
    let canonSides := [founder.homeSide.1, founder.awaySide.1]
    let fShape := unorderedSquadShape founder.homeSide.2 founder.awaySide.2
    let allRefs := sigs.flatMap (fun s => s.refs) ++ ctx.outsiders.flatMap (fun u => u.refs)
    let allCountries := sigs.map (fun s => s.country) ++ ctx.outsiders.map (fun u => u.country)
    let allGames := sigs.map (fun s => s.esportGame) ++ ctx.outsiders.map (fun u => u.esportGame)
    ctx.spellingTolerance &&
    noDeniedPairs ctx.denied (sIds ++ oIds) &&
    noDupNat allBooks &&
    refsConsistent allRefs &&
    optConsistent allCountries &&
    optConsistent allGames &&
    ctx.outsiders.all (fun u =>
      (!u.blockedOrNoSig) &&
      (!inAnyFixtureIds ctx.records u.member) &&
      u.sport == founder.canonInst.sport &&
      u.live == founder.canonInst.live &&
      u.kickoff == founder.canonInst.kickoff &&
      (!u.isPair) &&
      u.squadShape == fShape &&
      (match u.competition with | none => true | some c => c == founder.competition) &&
      u.mappedSides.all (fun cid => canonSides.any (fun cs => cs == cid)) &&
      u.anchors.any (fun a => sAnchors.any (fun sa => sa == a)) &&
      u.spellingAndWordsOk &&
      u.secondaryHopSafe)

/-- Exact model of `_fx_is_rotated_legacy_eviction_allowed`
    (`surebet/matcher.py:2576-2593`). -/
def rotatedEvictionAllowed (now : Int) (recs : List FxRecord) (lin : LineageId)
    (sIds outsiderIds : List MemberId) (lg : LegacyGroup) (evicted : List MemberId) : Bool :=
  evicted.all (fun u =>
    memMember u outsiderIds &&
    isAbsentApprovedBook now recs lin sIds u.book &&
    (!lg.hasPermanentBinding u))

/-- Legacy groups touched by `S ∪ outsiders` (`touched_gis` in `surebet/matcher.py:3452`). -/
def touchedLegacyGroups (sIds outsiderIds : List MemberId)
    (lgs : List LegacyGroup) : List LegacyGroup :=
  lgs.filter (fun lg =>
    lg.members.any (fun m => memMember m sIds || memMember m outsiderIds))

/-- Exact model of Pass-2 legacy upgrade safety + dual-group HOLD + rotated eviction
    (`surebet/matcher.py:3450-3490`, and the SOUND unconditional check in `cohort_compatible`). -/
def legacyUpgradeSafe (ctx : SnapshotContext) (founder : FxSignature)
    (sigs : List FxSignature) : Bool :=
  let sIds := sigs.map (fun s => s.member)
  let outsiderIds := ctx.outsiders.map (fun u => u.member)
  let touched := touchedLegacyGroups sIds outsiderIds ctx.legacyGroups
  match touched with
  | [] => true
  | [lg] =>
    let shared := lg.members.filter (fun m => memMember m sIds)
    let added := sIds.filter (fun m => !(memMember m lg.members))
    let evicted := lg.members.filter (fun m => !(memMember m sIds))
    (!shared.isEmpty) &&
    (!added.isEmpty) &&
    relativeOrientOk lg.orient (fxOrientOf founder sigs) shared &&
    rotatedEvictionAllowed ctx.now ctx.records founder.lineage sIds outsiderIds lg evicted
  | _ :: _ :: _ => false

/-- No present member of `allProposalMembers(lineage)` outside `S` (blocks drift/revocation
    of any present proposal peer while permitting offline absent peers: `matcher.py:3434`). -/
def noPresentDriftedProposalMember (ctx : SnapshotContext) (lin : LineageId)
    (sIds : List MemberId) : Bool :=
  ctx.presentIds.all (fun mid => !(inProposal ctx.records lin mid) || memMember mid sIds)

/-- **Verification Gate (`verify_event_group`)**: re-derives every member from native
    headers and fresh registry snapshot (`surebet/matcher.py:2714-2763`). -/
def verifyEventGroup (regAvail : Bool) (now : Int) (recs : List FxRecord)
    (denied : MemberId → MemberId → Bool) (S : List FixtureHeader) : Bool :=
  if !regAvail then false
  else
    match deriveAll true now recs S with
    | none => false
    | some sigs => groupCoreValid now recs denied sigs

/-- **Publication Cohort Gate (`cohort_compatible` — sound unweakened specification)**:
    verifies the group AND enforces no instance conflict, no same-instance non-fx peer,
    all proof members present, no present drifted/revoked proposal member, safe outsiders,
    and UNCONDITIONAL `legacyUpgradeSafe` (even when `ctx.outsiders = []`). -/
def cohortCompatible (ctx : SnapshotContext) (S : List FixtureHeader) : Bool :=
  if !ctx.registryAvailable || ctx.hasInstanceConflict || ctx.hasSameInstanceNonFx then
    false
  else
    match deriveAll true ctx.now ctx.records S with
    | none => false
    | some [] => false
    | some (founder :: rest) =>
      let sigs := founder :: rest
      let sIds := sigs.map (fun s => s.member)
      groupCoreValid ctx.now ctx.records ctx.denied sigs &&
      sIds.all (fun mid => memMember mid ctx.presentIds) &&
      noPresentDriftedProposalMember ctx founder.lineage sIds &&
      outsidersSafe ctx founder sigs &&
      legacyUpgradeSafe ctx founder sigs

/-- **R18 Subset-Verified Group Identity Resolution (`resolve_verified` Pass 2)**:
    returns `.verified (S.map (·.member))` iff all R18 subset, quorum, drift, outsider,
    and legacy-upgrade guards hold; otherwise `.hold`. -/
def resolveFxSubset (ctx : SnapshotContext) (S : List FixtureHeader) : FxDecision :=
  if cohortCompatible ctx S then
    .verified (S.map (fun h => h.member))
  else
    .hold

/-! ## 4. Core Soundness, Subset Preservation, Non-Absorption & Fail-Closed Theorems -/

private theorem hold_and_unverified_of_core_false (ctx : SnapshotContext) (S : List FixtureHeader)
    (hcore : ∀ sigs, deriveAll true ctx.now ctx.records S = some sigs →
      groupCoreValid ctx.now ctx.records ctx.denied sigs = false) :
    resolveFxSubset ctx S = .hold ∧
    verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied S = false := by
  have hcc : cohortCompatible ctx S = false := by
    unfold cohortCompatible
    split
    · rfl
    · cases hder : deriveAll true ctx.now ctx.records S with
      | none => rfl
      | some sigs =>
        cases sigs with
        | nil => rfl
        | cons f r =>
          dsimp only
          rw [hcore (f :: r) hder]
          rfl
  constructor
  · unfold resolveFxSubset; simp [hcc]
  · unfold verifyEventGroup
    split
    · rfl
    · cases hder : deriveAll true ctx.now ctx.records S with
      | none => rfl
      | some sigs => exact hcore sigs hder

private theorem noDeniedPairs_filter (denied : MemberId → MemberId → Bool)
    (p : MemberId → Bool) (xs : List MemberId)
    (h : noDeniedPairs denied xs = true) :
    noDeniedPairs denied (xs.filter p) = true := by
  induction xs with
  | nil => rfl
  | cons x rest ih =>
    simp only [noDeniedPairs, Bool.and_eq_true, Bool.not_eq_true'] at h
    simp only [List.filter_cons]
    split
    · simp only [noDeniedPairs, Bool.and_eq_true, Bool.not_eq_true']
      constructor
      · cases ha : (rest.filter p).any (fun y => denied x y || denied y x) with
        | false => rfl
        | true =>
          exfalso
          have hex := mem_list_any_true.mp ha
          cases hex with
          | intro y hy =>
            have hin := (List.mem_filter.mp hy.1).1
            have hall : rest.any (fun z => denied x z || denied z x) = true :=
              mem_list_any_true.mpr ⟨y, hin, hy.2⟩
            rw [hall] at h
            cases h.1
      · exact ih h.2
    · exact ih h.2

private theorem noDeniedPairs_mem_false (denied : MemberId → MemberId → Bool)
    (xs : List MemberId) (a b : MemberId)
    (ha : a ∈ xs) (hb : b ∈ xs) (hne : a ≠ b)
    (hd : denied a b = true ∨ denied b a = true) :
    noDeniedPairs denied xs = false := by
  induction xs with
  | nil => cases ha
  | cons x rest ih =>
    cases ha with
    | head =>
      cases hb with
      | head => exact absurd rfl hne
      | tail _ hbin =>
        unfold noDeniedPairs
        have hany : rest.any (fun y => denied a y || denied y a) = true := by
          apply mem_list_any_true.mpr
          refine ⟨b, hbin, ?_⟩
          cases hd with
          | inl h1 => simp [h1]
          | inr h2 => simp [h2]
        simp [hany]
    | tail _ hain =>
      cases hb with
      | head =>
        unfold noDeniedPairs
        have hany : rest.any (fun y => denied b y || denied y b) = true := by
          apply mem_list_any_true.mpr
          refine ⟨a, hain, ?_⟩
          cases hd with
          | inl h1 => simp [h1]
          | inr h2 => simp [h2]
        simp [hany]
      | tail _ hbin =>
        unfold noDeniedPairs
        rw [ih hain hbin]
        simp

private theorem refsConsistent_sublist (xs ys : List (RefNs × RefVal))
    (hsub : ∀ p, p ∈ xs → p ∈ ys)
    (hcons : refsConsistent ys = true) :
    refsConsistent xs = true := by
  have hpair : ∀ p q, p ∈ ys → q ∈ ys → p.1 = q.1 → p.2 = q.2 := by
    clear hsub xs
    induction ys with
    | nil => intro p _ hp; cases hp
    | cons hd tl ih =>
      simp only [refsConsistent, Bool.and_eq_true] at hcons
      intro p q hp hq hns
      cases hp with
      | head =>
        cases hq with
        | head => rfl
        | tail _ hqt =>
          have hall := mem_list_all_true.mp hcons.1 q hqt
          simp only [Bool.or_eq_true, bne_iff_ne, beq_iff_eq] at hall
          cases hall with
          | inl hne => exact absurd hns.symm hne
          | inr heq => exact heq.symm
      | tail _ hpt =>
        cases hq with
        | head =>
          have hall := mem_list_all_true.mp hcons.1 p hpt
          simp only [Bool.or_eq_true, bne_iff_ne, beq_iff_eq] at hall
          cases hall with
          | inl hne => exact absurd hns hne
          | inr heq => exact heq
        | tail _ hqt =>
          exact ih hcons.2 p q hpt hqt hns
  induction xs with
  | nil => rfl
  | cons hd tl ih =>
    simp only [refsConsistent, Bool.and_eq_true]
    constructor
    · apply mem_list_all_true.mpr
      intro q hq
      simp only [Bool.or_eq_true, bne_iff_ne, beq_iff_eq]
      by_cases hns : q.1 = hd.1
      · exact Or.inr (hpair hd q (hsub hd (List.Mem.head tl)) (hsub q (List.Mem.tail hd hq)) hns.symm).symm
      · exact Or.inl hns
    · exact ih (fun p hp => hsub p (List.Mem.tail hd hp))

private theorem optConsistent_sublist (xs ys : List (Option Nat))
    (hsub : ∀ o, o ∈ xs → o ∈ ys)
    (hcons : optConsistent ys = true) :
    optConsistent xs = true := by
  have hpair : ∀ v w, some v ∈ ys → some w ∈ ys → v = w := by
    clear hsub xs
    induction ys with
    | nil => intro _ _ hv; cases hv
    | cons hd tl ih =>
      cases hd with
      | none =>
        simp only [optConsistent] at hcons
        intro v w hv hw
        cases hv with
        | tail _ hvt =>
          cases hw with
          | tail _ hwt => exact ih hcons v w hvt hwt
      | some u =>
        simp only [optConsistent, Bool.and_eq_true] at hcons
        intro v w hv hw
        cases hv with
        | head =>
          cases hw with
          | head => rfl
          | tail _ hwt =>
            have hall := mem_list_all_true.mp hcons.1 (some w) hwt
            exact (beq_iff_eq.mp hall).symm
        | tail _ hvt =>
          cases hw with
          | head =>
            have hall := mem_list_all_true.mp hcons.1 (some v) hvt
            exact beq_iff_eq.mp hall
          | tail _ hwt => exact ih hcons.2 v w hvt hwt
  induction xs with
  | nil => rfl
  | cons hd tl ih =>
    cases hd with
    | none =>
      simp only [optConsistent]
      exact ih (fun o ho => hsub o (List.Mem.tail none ho))
    | some v =>
      simp only [optConsistent, Bool.and_eq_true]
      constructor
      · apply mem_list_all_true.mpr
        intro o ho
        cases o with
        | none => rfl
        | some w =>
          have heq := hpair v w (hsub (some v) (List.Mem.head tl)) (hsub (some w) (List.Mem.tail (some v) ho))
          simp [heq]
      · exact ih (fun o ho => hsub o (List.Mem.tail (some v) ho))

/-- **Master Soundness Bridge Theorem**:
    whenever `resolveFxSubset ctx S = .verified ms`:
    1. `ms = S.map (·.member)`,
    2. `verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied S = true`,
    3. `cohortCompatible ctx S = true`,
    4. `ms.length ≥ 2`,
    5. there is a single shared lineage `lin` such that EVERY `m ∈ ms` satisfies
       `activeApproved ctx.now ctx.records lin m = true`! -/
theorem resolve_verified_soundness (ctx : SnapshotContext) (S : List FixtureHeader)
    (ms : List MemberId)
    (hres : resolveFxSubset ctx S = .verified ms) :
    ms = S.map (fun h => h.member) ∧
    verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied S = true ∧
    cohortCompatible ctx S = true ∧
    ms.length ≥ 2 ∧
    ∃ lin, ∀ m, m ∈ ms → activeApproved ctx.now ctx.records lin m = true := by
  unfold resolveFxSubset at hres
  split at hres
  · rename_i hcc
    injection hres with hms
    subst hms
    have hccCopy := hcc
    unfold cohortCompatible at hcc
    split at hcc
    · contradiction
    · rename_i hflags
      simp only [Bool.or_eq_true, Bool.not_eq_true', not_or] at hflags
      have hreg : ctx.registryAvailable = true := by
        cases h : ctx.registryAvailable with
        | true => rfl
        | false => exact absurd h hflags.1.1
      cases hder : deriveAll true ctx.now ctx.records S with
      | none => rw [hder] at hcc; simp at hcc
      | some sigs =>
        rw [hder] at hcc
        cases sigs with
        | nil => simp at hcc
        | cons founder rest =>
          dsimp only at hcc
          simp only [Bool.and_eq_true] at hcc
          have hcore := hcc.1.1.1.1
          have hv : verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied S = true := by
            unfold verifyEventGroup
            rw [hreg]
            simp only [Bool.not_true, Bool.false_eq_true, ↓reduceIte]
            rw [hder]
            exact hcore
          unfold groupCoreValid at hcore
          simp only [Bool.and_eq_true, decide_eq_true_eq] at hcore
          have hlenSigs : (founder :: rest).length ≥ 2 := hcore.1.1.1.1.1.1.1.1.1
          have hlenEq : (founder :: rest).length = S.length :=
            deriveAll_length true ctx.now ctx.records S (founder :: rest) hder
          have hlenMs : (S.map (fun h => h.member)).length ≥ 2 := by
            rw [List.length_map, ← hlenEq]; exact hlenSigs
          have hmemEq := deriveAll_members true ctx.now ctx.records S (founder :: rest) hder
          have hallAct := mem_list_all_true.mp hcore.1.1.1.1.1.2
          refine ⟨rfl, hv, hccCopy, hlenMs, founder.lineage, ?_⟩
          intro m hm
          rw [← hmemEq] at hm
          have hmap := List.mem_map.mp hm
          cases hmap with
          | intro s hs =>
            rw [← hs.2]
            exact hallAct s hs.1
  · contradiction

/-- **Non-Absorption of Rotated or Unknown Native IDs Theorem** (Core Safety #2):
    if member `m` is NOT actively approved under the proposal lineage (e.g. a rotated
    native ID, unknown fixture, unapproved bookmaker, revoked or expired member), then
    `m` can NEVER appear in any `.verified` group produced by `resolveFxSubset`! -/
theorem rotated_or_unknown_id_never_absorbed (ctx : SnapshotContext) (S : List FixtureHeader)
    (ms : List MemberId) (m : MemberId)
    (hres : resolveFxSubset ctx S = .verified ms)
    (hunapproved : ∀ lin, activeApproved ctx.now ctx.records lin m = false) :
    m ∉ ms := by
  intro hmem
  have hsound := resolve_verified_soundness ctx S ms hres
  cases hsound.2.2.2.2 with
  | intro lin hlin =>
    have htrue := hlin m hmem
    have hfalse := hunapproved lin
    rw [htrue] at hfalse
    contradiction

/-- **Non-Forgery Theorem for `verifyEventGroup`**:
    appending ANY rotated, unknown, revoked, or unapproved fixture `u`
    (`∀ lin, activeApproved now recs lin u.member = false`) to a group ALWAYS makes
    `verifyEventGroup` return `false`. -/
theorem forged_unapproved_member_rejected (regAvail : Bool) (now : Int)
    (recs : List FxRecord) (denied : MemberId → MemberId → Bool)
    (u : FixtureHeader) (S : List FixtureHeader)
    (hunapproved : ∀ lin, activeApproved now recs lin u.member = false) :
    verifyEventGroup regAvail now recs denied (u :: S) = false := by
  unfold verifyEventGroup
  split
  · rfl
  · simp only [deriveAll]
    cases hu : deriveFxSignature true now recs u with
    | none => simp
    | some su =>
      exfalso
      have hact := (deriveFxSignature_implies_activeApproved true now recs u su hu).2.2.2.2.2
      have hmid := (deriveFxSignature_implies_activeApproved true now recs u su hu).2.1
      rw [hmid] at hact
      have hfalse := hunapproved su.lineage
      rw [hact] at hfalse
      contradiction

/-- **Strict Quorum Boundary — Singleton Never Verifies**:
    any 1-member candidate `[h]` (even `TipsportSK` alone with full valid bindings)
    ALWAYS resolves to `.hold` and fails `verifyEventGroup`. -/
theorem singleton_never_verifies (ctx : SnapshotContext) (h : FixtureHeader) :
    resolveFxSubset ctx [h] = .hold ∧
    verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied [h] = false := by
  apply hold_and_unverified_of_core_false
  intro sigs hder
  have hl := deriveAll_length true ctx.now ctx.records [h] sigs hder
  cases sigs with
  | nil => rfl
  | cons s rest =>
    cases rest with
    | nil => simp [groupCoreValid]
    | cons _ _ => simp at hl

/-- **Strict Quorum Boundary — Missing Valid `TipsportSK` (`prematch-cdp` + both PIDs) Never Verifies**:
    if no member of `S` is `TipsportSK` on `prematch-cdp` with both non-empty `participant_ids`,
    `resolveFxSubset` ALWAYS returns `.hold` and `verifyEventGroup` returns `false`. -/
theorem missing_tipsport_anchor_never_verifies (ctx : SnapshotContext) (S : List FixtureHeader)
    (hnoTips : ∀ h, h ∈ S →
      !(h.member.book == tipsportBook && h.source == tipsportCdpSource &&
        match h.participantIds with | some (p1, p2) => p1 != 0 && p2 != 0 | none => false)) :
    resolveFxSubset ctx S = .hold ∧
    verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied S = false := by
  apply hold_and_unverified_of_core_false
  intro sigs hder
  cases sigs with
  | nil => rfl
  | cons founder rest =>
    unfold groupCoreValid
    have hnone : (founder :: rest).any (fun s =>
        s.member.book == tipsportBook && s.source == tipsportCdpSource && s.hasTipsportPids) = false := by
      cases ha : (founder :: rest).any (fun s =>
          s.member.book == tipsportBook && s.source == tipsportCdpSource && s.hasTipsportPids) with
      | false => rfl
      | true =>
        exfalso
        have hex := mem_list_any_true.mp ha
        cases hex with
        | intro s hs =>
          have hsrc := deriveAll_mem_sound true ctx.now ctx.records S (founder :: rest) hder s hs.1
          cases hsrc with
          | intro hdr hhdr =>
            have hbad := hnoTips hdr hhdr.1
            have hder1 := hhdr.2
            unfold deriveFxSignature at hder1
            split at hder1
            · contradiction
            · cases hfind : findMatchingActiveTriplet ctx.now ctx.records hdr with
              | none => rw [hfind] at hder1; simp at hder1
              | some quad =>
                rw [hfind] at hder1
                cases quad with
                | mk _ r1 => cases r1 with
                  | mk _ r2 => cases r2 with
                    | mk _ _ =>
                      dsimp only at hder1
                      split at hder1
                      · contradiction
                      · split at hder1
                        · contradiction
                        · injection hder1 with hsig
                          rw [← hsig] at hs
                          have ht := hs.2
                          simp [ht] at hbad
    simp [hnone]

/-- **Dual-Group Conflict Strictly Fail-Closed (HOLD)** (Core Safety #3 — R13 Wolfsburg / Konyaspor
    AND internal dual-legacy-group conflict A2):
    whenever 2 or more Pass-1 legacy groups are touched by `S ∪ outsiders`,
    BOTH `resolveFxSubset` returns `.hold` AND `cohortCompatible` returns `false`! -/
theorem dual_legacy_group_conflict_strictly_hold (ctx : SnapshotContext) (S : List FixtureHeader)
    (hdual : (touchedLegacyGroups (S.map (·.member)) (ctx.outsiders.map (·.member)) ctx.legacyGroups).length ≥ 2) :
    resolveFxSubset ctx S = .hold ∧ cohortCompatible ctx S = false := by
  have hcc : cohortCompatible ctx S = false := by
    unfold cohortCompatible
    split
    · rfl
    · cases hder : deriveAll true ctx.now ctx.records S with
      | none => rfl
      | some sigs =>
        cases sigs with
        | nil => rfl
        | cons founder rest =>
          dsimp only
          have hmems := deriveAll_members true ctx.now ctx.records S (founder :: rest) hder
          have hleg : legacyUpgradeSafe ctx founder (founder :: rest) = false := by
            unfold legacyUpgradeSafe
            dsimp only
            rw [hmems]
            cases ht : touchedLegacyGroups (S.map (fun h => h.member))
                (ctx.outsiders.map (fun u => u.member)) ctx.legacyGroups with
            | nil => rw [ht] at hdual; simp at hdual
            | cons g1 restg =>
              cases restg with
              | nil => rw [ht] at hdual; simp at hdual
              | cons g2 restg2 => rfl
          simp [hleg]
  exact ⟨by unfold resolveFxSubset; simp [hcc], hcc⟩

/-- **Disjoint Outsider Legacy Group Strictly Fail-Closed (HOLD)**:
    even when only 1 legacy group `lg` is touched (e.g., `{MonacoBet_rot, Stake}`),
    if `lg` shares ZERO members with `S`, BOTH `resolveFxSubset` returns `.hold`
    and `cohortCompatible` returns `false`. -/
theorem disjoint_outsider_legacy_group_strictly_hold (ctx : SnapshotContext)
    (S : List FixtureHeader) (lg : LegacyGroup)
    (htouch : touchedLegacyGroups (S.map (·.member)) (ctx.outsiders.map (·.member)) ctx.legacyGroups = [lg])
    (hdisj : ∀ m, m ∈ lg.members → memMember m (S.map (·.member)) = false) :
    resolveFxSubset ctx S = .hold ∧ cohortCompatible ctx S = false := by
  have hcc : cohortCompatible ctx S = false := by
    unfold cohortCompatible
    split
    · rfl
    · cases hder : deriveAll true ctx.now ctx.records S with
      | none => rfl
      | some sigs =>
        cases sigs with
        | nil => rfl
        | cons founder rest =>
          dsimp only
          have hmems := deriveAll_members true ctx.now ctx.records S (founder :: rest) hder
          have hleg : legacyUpgradeSafe ctx founder (founder :: rest) = false := by
            unfold legacyUpgradeSafe
            dsimp only
            rw [hmems, htouch]
            have hemptyGen : ∀ (ms : List MemberId),
                (∀ m, m ∈ ms → memMember m (S.map (fun h => h.member)) = false) →
                ms.filter (fun m => memMember m (S.map (fun h => h.member))) = [] := by
              intro ms
              induction ms with
              | nil => intro _; rfl
              | cons x xs ih =>
                intro hd
                simp only [List.filter_cons, hd x (List.Mem.head xs), Bool.false_eq_true, ↓reduceIte]
                exact ih (fun m hm => hd m (List.Mem.tail x hm))
            have hempty := hemptyGen lg.members hdisj
            simp [hempty]
          simp [hleg]
  exact ⟨by unfold resolveFxSubset; simp [hcc], hcc⟩

/-- **FX vs Legacy Relative Orientation Conflict Strictly Fail-Closed (HOLD)**
    (Directly formalizes Bug A1 invariant: MUST hold even when `ctx.outsiders = []`!):
    if a single touched legacy group disagrees with fx on relative orientation across
    `shared`, BOTH `resolveFxSubset` returns `.hold` and `cohortCompatible` returns `false`. -/
theorem fx_legacy_orientation_conflict_strictly_hold (ctx : SnapshotContext)
    (S : List FixtureHeader) (lg : LegacyGroup)
    (htouch : touchedLegacyGroups (S.map (·.member)) (ctx.outsiders.map (·.member)) ctx.legacyGroups = [lg])
    (hbadOrient : ∀ founder rest,
      deriveAll true ctx.now ctx.records S = some (founder :: rest) →
      relativeOrientOk lg.orient (fxOrientOf founder (founder :: rest))
        (lg.members.filter (fun m => memMember m (S.map (·.member)))) = false) :
    resolveFxSubset ctx S = .hold ∧ cohortCompatible ctx S = false := by
  have hcc : cohortCompatible ctx S = false := by
    unfold cohortCompatible
    split
    · rfl
    · cases hder : deriveAll true ctx.now ctx.records S with
      | none => rfl
      | some sigs =>
        cases sigs with
        | nil => rfl
        | cons founder rest =>
          dsimp only
          have hmems := deriveAll_members true ctx.now ctx.records S (founder :: rest) hder
          have hleg : legacyUpgradeSafe ctx founder (founder :: rest) = false := by
            unfold legacyUpgradeSafe
            dsimp only
            rw [hmems, htouch]
            dsimp only
            rw [hbadOrient founder rest hder]
            simp
          simp [hleg]
  exact ⟨by unfold resolveFxSubset; simp [hcc], hcc⟩

/-- **Unapproved Outsider Never Evicted From Verified Legacy Group**
    (R13 St. Pauli + unapproved Stake invariant, `identity_r13_fragility_tests.py:489-499`):
    if a touched legacy group contains an evicted member `u ∉ S` whose bookmaker has NO
    absent active-approved member of `lin`, `resolveFxSubset` strictly returns `.hold`. -/
theorem unapproved_outsider_never_evicted (ctx : SnapshotContext) (S : List FixtureHeader)
    (lg : LegacyGroup) (u : MemberId)
    (htouch : touchedLegacyGroups (S.map (·.member)) (ctx.outsiders.map (·.member)) ctx.legacyGroups = [lg])
    (hinLg : u ∈ lg.members)
    (hnotInS : memMember u (S.map (·.member)) = false)
    (hnotAbsent : ∀ lin, isAbsentApprovedBook ctx.now ctx.records lin (S.map (·.member)) u.book = false) :
    resolveFxSubset ctx S = .hold ∧ cohortCompatible ctx S = false := by
  have hcc : cohortCompatible ctx S = false := by
    unfold cohortCompatible
    split
    · rfl
    · cases hder : deriveAll true ctx.now ctx.records S with
      | none => rfl
      | some sigs =>
        cases sigs with
        | nil => rfl
        | cons founder rest =>
          dsimp only
          have hmems := deriveAll_members true ctx.now ctx.records S (founder :: rest) hder
          have hleg : legacyUpgradeSafe ctx founder (founder :: rest) = false := by
            unfold legacyUpgradeSafe
            dsimp only
            rw [hmems, htouch]
            have huEv : u ∈ lg.members.filter (fun m => !memMember m (S.map (fun h => h.member))) :=
              List.mem_filter.mpr ⟨hinLg, by simp [hnotInS]⟩
            have hrotFalse : rotatedEvictionAllowed ctx.now ctx.records founder.lineage
                (S.map (fun h => h.member)) (ctx.outsiders.map (fun o => o.member)) lg
                (lg.members.filter (fun m => !memMember m (S.map (fun h => h.member)))) = false := by
              unfold rotatedEvictionAllowed
              cases ha : (lg.members.filter (fun m => !memMember m (S.map (fun h => h.member)))).all
                  (fun x => memMember x (ctx.outsiders.map (fun o => o.member)) &&
                    isAbsentApprovedBook ctx.now ctx.records founder.lineage (S.map (fun h => h.member)) x.book &&
                    !lg.hasPermanentBinding x) with
              | false => rfl
              | true =>
                exfalso
                have hall := mem_list_all_true.mp ha u huEv
                rw [hnotAbsent founder.lineage] at hall
                simp at hall
            simp [hrotFalse]
          simp [hleg]
  exact ⟨by unfold resolveFxSubset; simp [hcc], hcc⟩

/-- **Permanent-Binding Member Never Evicted From Verified Legacy Group**
    (`surebet/matcher.py:2591`): even if bookmaker `u.book` is absent-approved, if `u`
    stands on general permanent participant/competition bindings, eviction fails closed. -/
theorem permanent_binding_member_never_evicted (ctx : SnapshotContext) (S : List FixtureHeader)
    (lg : LegacyGroup) (u : MemberId)
    (htouch : touchedLegacyGroups (S.map (·.member)) (ctx.outsiders.map (·.member)) ctx.legacyGroups = [lg])
    (hinLg : u ∈ lg.members)
    (hnotInS : memMember u (S.map (·.member)) = false)
    (hperm : lg.hasPermanentBinding u = true) :
    resolveFxSubset ctx S = .hold ∧ cohortCompatible ctx S = false := by
  have hcc : cohortCompatible ctx S = false := by
    unfold cohortCompatible
    split
    · rfl
    · cases hder : deriveAll true ctx.now ctx.records S with
      | none => rfl
      | some sigs =>
        cases sigs with
        | nil => rfl
        | cons founder rest =>
          dsimp only
          have hmems := deriveAll_members true ctx.now ctx.records S (founder :: rest) hder
          have hleg : legacyUpgradeSafe ctx founder (founder :: rest) = false := by
            unfold legacyUpgradeSafe
            dsimp only
            rw [hmems, htouch]
            have huEv : u ∈ lg.members.filter (fun m => !memMember m (S.map (fun h => h.member))) :=
              List.mem_filter.mpr ⟨hinLg, by simp [hnotInS]⟩
            have hrotFalse : rotatedEvictionAllowed ctx.now ctx.records founder.lineage
                (S.map (fun h => h.member)) (ctx.outsiders.map (fun o => o.member)) lg
                (lg.members.filter (fun m => !memMember m (S.map (fun h => h.member)))) = false := by
              unfold rotatedEvictionAllowed
              cases ha : (lg.members.filter (fun m => !memMember m (S.map (fun h => h.member)))).all
                  (fun x => memMember x (ctx.outsiders.map (fun o => o.member)) &&
                    isAbsentApprovedBook ctx.now ctx.records founder.lineage (S.map (fun h => h.member)) x.book &&
                    !lg.hasPermanentBinding x) with
              | false => rfl
              | true =>
                exfalso
                have hall := mem_list_all_true.mp ha u huEv
                rw [hperm] at hall
                simp at hall
            simp [hrotFalse]
          simp [hleg]
  exact ⟨by unfold resolveFxSubset; simp [hcc], hcc⟩

/-- **Revoking Absent Member Removes Rotated-ID Eviction Privilege**
    (R13 Kasimpasa Revocation Test #13, `identity_r13_fragility_tests.py:669-688`):
    if `m_old` was the ONLY member of bookmaker `b` in proposal `lin`, revoking `m_old`
    makes `isAbsentApprovedBook ... b = false`, blocking rotated-ID eviction of `b`. -/
theorem revoking_member_removes_rotated_eviction_privilege (now : Int)
    (recs : List FxRecord) (lin : LineageId) (mOld : MemberId) (sIds : List MemberId)
    (hunique : ∀ r, r ∈ recs → r.key.lineage = lin → r.key.member.book = mOld.book →
      r.key.member = mOld) :
    isAbsentApprovedBook now (revokeMember lin mOld recs) lin sIds mOld.book = false := by
  cases h : isAbsentApprovedBook now (revokeMember lin mOld recs) lin sIds mOld.book with
  | false => rfl
  | true =>
    exfalso
    unfold isAbsentApprovedBook at h
    have hex := mem_list_any_true.mp h
    cases hex with
    | intro r hr =>
      have hc := hr.2
      simp only [Bool.and_eq_true, beq_iff_eq] at hc
      have hmap := List.mem_map.mp hr.1
      cases hmap with
      | intro orig horig =>
        have hkeyEq : r.key = orig.key := by
          have hs := horig.2; split at hs <;> (subst hs; rfl)
        rw [hkeyEq] at hc
        have hmeq : orig.key.member = mOld := hunique orig horig.1 hc.1.1.1 hc.1.1.2
        have hact : activeApproved now (revokeMember lin mOld recs) lin mOld = true := by
          unfold activeApproved
          exact mem_list_any_true.mpr ⟨r, hr.1, by rw [hkeyEq]; simp [hc.1.1.1, hmeq, hc.2]⟩
        have hdeact := (revoke_member_deactivates_and_preserves_tombstone now recs lin mOld).1
        rw [hact] at hdeact
        contradiction

/-- **Present Drifted or Revoked Proposal Member Strictly Fail-Closed (HOLD)**
    (`surebet/matcher.py:3434`, `fixture_proof_tests.py:465`, `identity_r13_fragility_tests.py:605-615`):
    if ANY member `m` of the proposal lineage `lin` is present in `ctx.presentIds`
    yet NOT in `S` (because its header drifted, swapped, shifted kickoff, or was revoked),
    `resolveFxSubset` returns `.hold` and `cohortCompatible` returns `false`. -/
theorem present_drifted_or_revoked_member_strictly_hold (ctx : SnapshotContext)
    (S : List FixtureHeader) (m : MemberId)
    (hpresent : m ∈ ctx.presentIds)
    (hnotInS : memMember m (S.map (·.member)) = false)
    (hinProp : ∀ founder rest,
      deriveAll true ctx.now ctx.records S = some (founder :: rest) →
      inProposal ctx.records founder.lineage m = true) :
    resolveFxSubset ctx S = .hold ∧ cohortCompatible ctx S = false := by
  have hcc : cohortCompatible ctx S = false := by
    unfold cohortCompatible
    split
    · rfl
    · cases hder : deriveAll true ctx.now ctx.records S with
      | none => rfl
      | some sigs =>
        cases sigs with
        | nil => rfl
        | cons founder rest =>
          dsimp only
          have hmems := deriveAll_members true ctx.now ctx.records S (founder :: rest) hder
          have hdrift : noPresentDriftedProposalMember ctx founder.lineage ((founder :: rest).map (·.member)) = false := by
            unfold noPresentDriftedProposalMember
            rw [hmems]
            cases ha : ctx.presentIds.all (fun mid => !inProposal ctx.records founder.lineage mid ||
                memMember mid (S.map (fun h => h.member))) with
            | false => rfl
            | true =>
              exfalso
              have hall := mem_list_all_true.mp ha m hpresent
              rw [hinProp founder rest hder, hnotInS] at hall
              simp at hall
          rw [hdrift]
          simp
  exact ⟨by unfold resolveFxSubset; simp [hcc], hcc⟩

/-- **Cross-Lineage Mixing Strictly Rejected** (`fixture_proof_tests.py:375-385`):
    if two members of `S` derive `fxv1` signatures from DIFFERENT `(file, proposal)` lineages,
    `resolveFxSubset` returns `.hold` and `verifyEventGroup` returns `false`. -/
theorem cross_lineage_mixing_rejected (ctx : SnapshotContext)
    (h1 h2 : FixtureHeader) (rest : List FixtureHeader) (s1 s2 : FxSignature)
    (hd1 : deriveFxSignature true ctx.now ctx.records h1 = some s1)
    (hd2 : deriveFxSignature true ctx.now ctx.records h2 = some s2)
    (hneq : s1.lineage ≠ s2.lineage) :
    resolveFxSubset ctx (h1 :: h2 :: rest) = .hold ∧
    verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied (h1 :: h2 :: rest) = false := by
  apply hold_and_unverified_of_core_false
  intro sigs hder
  simp only [deriveAll, hd1, hd2] at hder
  cases hrest : deriveAll true ctx.now ctx.records rest with
  | none => rw [hrest] at hder; simp at hder
  | some ss =>
    rw [hrest] at hder
    injection hder with heq
    subst heq
    unfold groupCoreValid
    have hne : (s2.lineage == s1.lineage) = false := beq_false_of_ne (fun h => hneq h.symm)
    simp [hne]

/-- **Same-Bookmaker Competing Fixture Strictly Rejected**
    (`fixture_proof_tests.py:250, 322`; `identity_r13_fragility_tests.py:595-603`):
    if two members in `S` belong to the same bookmaker, `resolveFxSubset` returns `.hold`
    and `verifyEventGroup` returns `false`. -/
theorem same_bookmaker_in_subset_rejected (ctx : SnapshotContext)
    (h1 h2 : FixtureHeader) (rest : List FixtureHeader)
    (hsame : h1.member.book = h2.member.book) :
    resolveFxSubset ctx (h1 :: h2 :: rest) = .hold ∧
    verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied (h1 :: h2 :: rest) = false := by
  apply hold_and_unverified_of_core_false
  intro sigs hder
  simp only [deriveAll] at hder
  cases hd1 : deriveFxSignature true ctx.now ctx.records h1 with
  | none => rw [hd1] at hder; simp at hder
  | some s1 =>
    rw [hd1] at hder
    cases hd2 : deriveFxSignature true ctx.now ctx.records h2 with
    | none => rw [hd2] at hder; simp at hder
    | some s2 =>
      rw [hd2] at hder
      cases hrest : deriveAll true ctx.now ctx.records rest with
      | none => rw [hrest] at hder; simp at hder
      | some ss =>
        rw [hrest] at hder
        injection hder with heq
        subst heq
        have hb1 := (deriveFxSignature_implies_activeApproved true ctx.now ctx.records h1 s1 hd1).2.1
        have hb2 := (deriveFxSignature_implies_activeApproved true ctx.now ctx.records h2 s2 hd2).2.1
        have hbeq : s1.member.book = s2.member.book := by rw [hb1, hb2]; exact hsame
        unfold groupCoreValid
        simp [noDupNat, hbeq]

/-- **Kickoff Mismatch Inside Subset Strictly Rejected**:
    if two members of `S` disagree on exact `kickoff`, `resolveFxSubset` returns `.hold`
    and `verifyEventGroup` returns `false`. -/
theorem kickoff_mismatch_in_subset_rejected (ctx : SnapshotContext)
    (h1 h2 : FixtureHeader) (rest : List FixtureHeader)
    (hne : h1.kickoff ≠ h2.kickoff) :
    resolveFxSubset ctx (h1 :: h2 :: rest) = .hold ∧
    verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied (h1 :: h2 :: rest) = false := by
  apply hold_and_unverified_of_core_false
  intro sigs hder
  simp only [deriveAll] at hder
  cases hd1 : deriveFxSignature true ctx.now ctx.records h1 with
  | none => rw [hd1] at hder; simp at hder
  | some s1 =>
    rw [hd1] at hder
    cases hd2 : deriveFxSignature true ctx.now ctx.records h2 with
    | none => rw [hd2] at hder; simp at hder
    | some s2 =>
      rw [hd2] at hder
      cases hrest : deriveAll true ctx.now ctx.records rest with
      | none => rw [hrest] at hder; simp at hder
      | some ss =>
        rw [hrest] at hder
        injection hder with heq
        subst heq
        have hk1 := (deriveFxSignature_implies_activeApproved true ctx.now ctx.records h1 s1 hd1).2.2.2.2.1
        have hk2 := (deriveFxSignature_implies_activeApproved true ctx.now ctx.records h2 s2 hd2).2.2.2.2.1
        have hinstNe : s2.canonInst ≠ s1.canonInst := by
          intro hi
          have : s2.canonInst.kickoff = s1.canonInst.kickoff := congrArg CanonicalInstance.kickoff hi
          rw [hk1, hk2] at this
          exact hne this.symm
        have hbeq : (s2.canonInst == s1.canonInst) = false := beq_false_of_ne hinstNe
        unfold groupCoreValid
        simp [hbeq]

/-- **Competition or Participant/Squad Mismatch Inside Subset Strictly Rejected**:
    if two members of `S` disagree on canonical competition OR canonical instance
    (participants/squad class/sport), `resolveFxSubset` returns `.hold` and
    `verifyEventGroup` returns `false`. -/
theorem participant_or_competition_mismatch_in_subset_rejected (ctx : SnapshotContext)
    (h1 h2 : FixtureHeader) (rest : List FixtureHeader) (s1 s2 : FxSignature)
    (hd1 : deriveFxSignature true ctx.now ctx.records h1 = some s1)
    (hd2 : deriveFxSignature true ctx.now ctx.records h2 = some s2)
    (hmis : s1.canonInst ≠ s2.canonInst ∨ s1.competition ≠ s2.competition) :
    resolveFxSubset ctx (h1 :: h2 :: rest) = .hold ∧
    verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied (h1 :: h2 :: rest) = false := by
  apply hold_and_unverified_of_core_false
  intro sigs hder
  simp only [deriveAll, hd1, hd2] at hder
  cases hrest : deriveAll true ctx.now ctx.records rest with
  | none => rw [hrest] at hder; simp at hder
  | some ss =>
    rw [hrest] at hder
    injection hder with heq
    subst heq
    unfold groupCoreValid
    cases hmis with
    | inl hi =>
      have hb : (s2.canonInst == s1.canonInst) = false := beq_false_of_ne (fun h => hi h.symm)
      simp [hb]
    | inr hc =>
      have hb : (s2.competition == s1.competition) = false := beq_false_of_ne (fun h => hc h.symm)
      simp [hb]

/-- **Denied Pair Inside Subset Strictly Fail-Closed (HOLD)**:
    if any two distinct members in `S` are denied (`ctx.denied a b = true`),
    `resolveFxSubset` returns `.hold` and `verifyEventGroup` returns `false`. -/
theorem denied_pair_in_subset_strictly_hold (ctx : SnapshotContext) (S : List FixtureHeader)
    (a b : MemberId)
    (ha : a ∈ S.map (·.member)) (hb : b ∈ S.map (·.member)) (hne : a ≠ b)
    (hd : ctx.denied a b = true ∨ ctx.denied b a = true) :
    resolveFxSubset ctx S = .hold ∧
    verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied S = false := by
  apply hold_and_unverified_of_core_false
  intro sigs hder
  have hmems := deriveAll_members true ctx.now ctx.records S sigs hder
  cases sigs with
  | nil => rfl
  | cons founder rest =>
    unfold groupCoreValid
    have hnd : noDeniedPairs ctx.denied ((founder :: rest).map (·.member)) = false := by
      rw [hmems]
      exact noDeniedPairs_mem_false ctx.denied (S.map (·.member)) a b ha hb hne hd
    rw [hnd]
    simp

/-- **Anchor Outsider Mismatch Strictly Fail-Closed (HOLD)**
    (`identity_r13_fragility_tests.py:563-668`, plus Bug B1/B2/B3 2-hop safety):
    if any anchor outsider `u ∈ ctx.outsiders` has:
    - `spellingTolerance = false`, OR
    - `blockedOrNoSig = true`, OR
    - `inAnyFixtureIds = true`, OR
    - kickoff / sport / live / competition / squad-shape mismatch with `S`, OR
    - `spellingAndWordsOk = false`, OR
    - `secondaryHopSafe = false` (2-hop denied pair, 2-char unrelated name, or 2-hop duplicate book),
    then `resolveFxSubset` returns `.hold` and `cohortCompatible` returns `false`! -/
theorem outsider_mismatch_strictly_hold (ctx : SnapshotContext)
    (h1 : FixtureHeader) (rest : List FixtureHeader) (u : AnchorOutsider)
    (hu : u ∈ ctx.outsiders)
    (hbad : ctx.spellingTolerance = false ∨
            u.blockedOrNoSig = true ∨
            inAnyFixtureIds ctx.records u.member = true ∨
            u.kickoff ≠ h1.kickoff ∨
            u.sport ≠ h1.sport ∨
            u.live = true ∨
            u.isPair = true ∨
            u.spellingAndWordsOk = false ∨
            u.secondaryHopSafe = false) :
    resolveFxSubset ctx (h1 :: rest) = .hold ∧ cohortCompatible ctx (h1 :: rest) = false := by
  have hcc : cohortCompatible ctx (h1 :: rest) = false := by
    unfold cohortCompatible
    split
    · rfl
    · cases hder : deriveAll true ctx.now ctx.records (h1 :: rest) with
      | none => rfl
      | some sigs =>
        cases sigs with
        | nil => rfl
        | cons founder sigRest =>
          dsimp only
          have hderHead : deriveFxSignature true ctx.now ctx.records h1 = some founder := by
            simp only [deriveAll] at hder
            cases hd1 : deriveFxSignature true ctx.now ctx.records h1 with
            | none => rw [hd1] at hder; simp at hder
            | some s1 =>
              rw [hd1] at hder
              cases hdt : deriveAll true ctx.now ctx.records rest with
              | none => rw [hdt] at hder; simp at hder
              | some st =>
                rw [hdt] at hder
                injection hder with heq
                injection heq with hf _
                subst hf; rfl
          have hs1 := deriveFxSignature_implies_activeApproved true ctx.now ctx.records h1 founder hderHead
          have houtFalse : outsidersSafe ctx founder (founder :: sigRest) = false := by
            unfold outsidersSafe
            cases ho : ctx.outsiders with
            | nil => rw [ho] at hu; cases hu
            | cons o0 os =>
              rw [ho] at hu
              dsimp only
              cases hbad with
              | inl hsp => simp [hsp]
              | inr hbad =>
                have hallFalse : (o0 :: os).all (fun x =>
                    !x.blockedOrNoSig && !inAnyFixtureIds ctx.records x.member &&
                    x.sport == founder.canonInst.sport && x.live == founder.canonInst.live &&
                    x.kickoff == founder.canonInst.kickoff && !x.isPair &&
                    x.squadShape == unorderedSquadShape founder.homeSide.2 founder.awaySide.2 &&
                    (match x.competition with | none => true | some c => c == founder.competition) &&
                    x.mappedSides.all (fun cid => [founder.homeSide.1, founder.awaySide.1].any (fun cs => cs == cid)) &&
                    x.anchors.any (fun a => ((founder :: sigRest).flatMap (fun s => s.anchors)).any (fun sa => sa == a)) &&
                    x.spellingAndWordsOk && x.secondaryHopSafe) = false := by
                  cases ha : (o0 :: os).all (fun x =>
                      !x.blockedOrNoSig && !inAnyFixtureIds ctx.records x.member &&
                      x.sport == founder.canonInst.sport && x.live == founder.canonInst.live &&
                      x.kickoff == founder.canonInst.kickoff && !x.isPair &&
                      x.squadShape == unorderedSquadShape founder.homeSide.2 founder.awaySide.2 &&
                      (match x.competition with | none => true | some c => c == founder.competition) &&
                      x.mappedSides.all (fun cid => [founder.homeSide.1, founder.awaySide.1].any (fun cs => cs == cid)) &&
                      x.anchors.any (fun a => ((founder :: sigRest).flatMap (fun s => s.anchors)).any (fun sa => sa == a)) &&
                      x.spellingAndWordsOk && x.secondaryHopSafe) with
                  | false => rfl
                  | true =>
                    exfalso
                    have hx := mem_list_all_true.mp ha u hu
                    cases hbad with
                    | inl x => simp [x] at hx
                    | inr hbad => cases hbad with
                      | inl x => simp [x] at hx
                      | inr hbad => cases hbad with
                        | inl x =>
                          have hk : (u.kickoff == founder.canonInst.kickoff) = false := by
                            rw [hs1.2.2.2.2.1]; exact beq_false_of_ne x
                          simp [hk] at hx
                        | inr hbad => cases hbad with
                          | inl x =>
                            have hsp : (u.sport == founder.canonInst.sport) = false := by
                              rw [hs1.2.2.1]; exact beq_false_of_ne x
                            simp [hsp] at hx
                          | inr hbad => cases hbad with
                            | inl x =>
                              have hlv : (u.live == founder.canonInst.live) = false := by
                                rw [hs1.2.2.2.1, x]; rfl
                              simp [hlv] at hx
                            | inr hbad => cases hbad with
                              | inl x => simp [x] at hx
                              | inr hbad => cases hbad with
                                | inl x => simp [x] at hx
                                | inr x => simp [x] at hx
                rw [hallFalse]
                simp
          simp [houtFalse]
  exact ⟨by unfold resolveFxSubset; simp [hcc], hcc⟩

/-- **Anchor Outsider Bookmaker / Denial / Claims Mismatch Strictly Fail-Closed (HOLD)**
    (`identity_r13_fragility_tests.py:586-668`):
    if any anchor outsider `u ∈ ctx.outsiders` has a competing bookmaker matching a member of `S`,
    a denied pair with a member of `S`, a conflicting competition, a mismatched squad-class shape
    (e.g. U21/Women vs Senior), or a mapped participant outside `S`'s canonical sides,
    then BOTH `resolveFxSubset` returns `.hold` AND `cohortCompatible` returns `false`. -/
theorem outsider_claims_or_book_or_denial_strictly_hold (ctx : SnapshotContext)
    (h1 : FixtureHeader) (rest : List FixtureHeader) (u : AnchorOutsider)
    (hu : u ∈ ctx.outsiders)
    (hbad : (∃ m, m ∈ (h1 :: rest).map (·.member) ∧ m.book = u.member.book) ∨
            (∃ m, m ∈ (h1 :: rest).map (·.member) ∧ m ≠ u.member ∧
              (ctx.denied m u.member = true ∨ ctx.denied u.member m = true)) ∨
            (∀ founder, deriveFxSignature true ctx.now ctx.records h1 = some founder →
              (∃ c, u.competition = some c ∧ c ≠ founder.competition) ∨
              u.squadShape ≠ unorderedSquadShape founder.homeSide.2 founder.awaySide.2 ∨
              (∃ cid, cid ∈ u.mappedSides ∧ cid ≠ founder.homeSide.1 ∧ cid ≠ founder.awaySide.1))) :
    resolveFxSubset ctx (h1 :: rest) = .hold ∧ cohortCompatible ctx (h1 :: rest) = false := by
  have hcc : cohortCompatible ctx (h1 :: rest) = false := by
    unfold cohortCompatible
    split
    · rfl
    · cases hder : deriveAll true ctx.now ctx.records (h1 :: rest) with
      | none => rfl
      | some sigs =>
        cases sigs with
        | nil => rfl
        | cons founder sigRest =>
          dsimp only
          have hmems := deriveAll_members true ctx.now ctx.records (h1 :: rest) (founder :: sigRest) hder
          have hderHead : deriveFxSignature true ctx.now ctx.records h1 = some founder := by
            simp only [deriveAll] at hder
            cases hd1 : deriveFxSignature true ctx.now ctx.records h1 with
            | none => rw [hd1] at hder; simp at hder
            | some s1 =>
              rw [hd1] at hder
              cases hdt : deriveAll true ctx.now ctx.records rest with
              | none => rw [hdt] at hder; simp at hder
              | some st =>
                rw [hdt] at hder
                injection hder with heq
                injection heq with hf _
                subst hf; rfl
          have houtFalse : outsidersSafe ctx founder (founder :: sigRest) = false := by
            unfold outsidersSafe
            cases ho : ctx.outsiders with
            | nil => rw [ho] at hu; cases hu
            | cons o0 os =>
              rw [ho] at hu
              dsimp only
              cases hbad with
              | inl hbook =>
                cases hbook with
                | intro m hm =>
                  have hmInSigs : m ∈ (founder :: sigRest).map (·.member) := by
                    rw [hmems]; exact hm.1
                  have hdup : noDupNat ((founder :: sigRest).map (fun s => s.member.book) ++
                      (o0 :: os).map (fun x => x.member.book)) = false := by
                    have hmb : m.book ∈ (founder :: sigRest).map (fun s => s.member.book) := by
                      have hmp := List.mem_map.mp hmInSigs
                      cases hmp with
                      | intro s hs => exact List.mem_map.mpr ⟨s, hs.1, congrArg MemberId.book hs.2⟩
                    have hub : m.book ∈ (o0 :: os).map (fun x => x.member.book) := by
                      rw [hm.2]; exact List.mem_map.mpr ⟨u, hu, rfl⟩
                    have hgen : ∀ (xs ys : List Nat) (b : Nat), b ∈ xs → b ∈ ys → noDupNat (xs ++ ys) = false := by
                      intro xs ys b hbx hby
                      induction xs with
                      | nil => cases hbx
                      | cons x tl ih =>
                        change (!( (tl ++ ys).any (fun y => y == x) ) && noDupNat (tl ++ ys)) = false
                        cases hbx with
                        | head =>
                          have hany : (tl ++ ys).any (fun y => y == b) = true :=
                            mem_list_any_true.mpr ⟨b, List.mem_append_right tl hby, by simp⟩
                          rw [hany]; rfl
                        | tail _ htl =>
                          rw [ih htl]
                          simp
                    exact hgen _ _ m.book hmb hub
                  rw [hdup]; simp
              | inr hrestBad =>
                cases hrestBad with
                | inl hden =>
                  cases hden with
                  | intro m hm =>
                    have hmIn : m ∈ (founder :: sigRest).map (fun s => s.member) ++
                        (o0 :: os).map (fun x => x.member) :=
                      List.mem_append_left _ (by rw [hmems]; exact hm.1)
                    have huIn : u.member ∈ (founder :: sigRest).map (fun s => s.member) ++
                        (o0 :: os).map (fun x => x.member) :=
                      List.mem_append_right _ (List.mem_map.mpr ⟨u, hu, rfl⟩)
                    have hnd := noDeniedPairs_mem_false ctx.denied _ m u.member hmIn huIn hm.2.1 hm.2.2
                    rw [hnd]; simp
                | inr hclaims =>
                  have hc := hclaims founder hderHead
                  have hallFalse : (o0 :: os).all (fun x =>
                      !x.blockedOrNoSig && !inAnyFixtureIds ctx.records x.member &&
                      x.sport == founder.canonInst.sport && x.live == founder.canonInst.live &&
                      x.kickoff == founder.canonInst.kickoff && !x.isPair &&
                      x.squadShape == unorderedSquadShape founder.homeSide.2 founder.awaySide.2 &&
                      (match x.competition with | none => true | some c => c == founder.competition) &&
                      x.mappedSides.all (fun cid => [founder.homeSide.1, founder.awaySide.1].any (fun cs => cs == cid)) &&
                      x.anchors.any (fun a => ((founder :: sigRest).flatMap (fun s => s.anchors)).any (fun sa => sa == a)) &&
                      x.spellingAndWordsOk && x.secondaryHopSafe) = false := by
                    cases ha : (o0 :: os).all (fun x =>
                        !x.blockedOrNoSig && !inAnyFixtureIds ctx.records x.member &&
                        x.sport == founder.canonInst.sport && x.live == founder.canonInst.live &&
                        x.kickoff == founder.canonInst.kickoff && !x.isPair &&
                        x.squadShape == unorderedSquadShape founder.homeSide.2 founder.awaySide.2 &&
                        (match x.competition with | none => true | some c => c == founder.competition) &&
                        x.mappedSides.all (fun cid => [founder.homeSide.1, founder.awaySide.1].any (fun cs => cs == cid)) &&
                        x.anchors.any (fun a => ((founder :: sigRest).flatMap (fun s => s.anchors)).any (fun sa => sa == a)) &&
                        x.spellingAndWordsOk && x.secondaryHopSafe) with
                    | false => rfl
                    | true =>
                      exfalso
                      have hx := mem_list_all_true.mp ha u hu
                      cases hc with
                      | inl hcomp =>
                        cases hcomp with
                        | intro c hc2 =>
                          have hne : (c == founder.competition) = false := beq_false_of_ne hc2.2
                          simp [hc2.1, hne] at hx
                      | inr hrest2 =>
                        cases hrest2 with
                        | inl hsq =>
                          have hne : (u.squadShape == unorderedSquadShape founder.homeSide.2 founder.awaySide.2) = false :=
                            beq_false_of_ne hsq
                          simp [hne] at hx
                        | inr hmp =>
                          cases hmp with
                          | intro cid hcid =>
                            simp only [Bool.and_eq_true] at hx
                            have hcidOk := mem_list_all_true.mp hx.1.1.1.2 cid hcid.1
                            simp only [List.any_cons, List.any_nil, Bool.or_false, Bool.or_eq_true, beq_iff_eq] at hcidOk
                            cases hcidOk with
                            | inl e1 => exact hcid.2.1 e1.symm
                            | inr e2 => exact hcid.2.2 e2.symm
                  rw [hallFalse]; simp
          simp [houtFalse]
  exact ⟨by unfold resolveFxSubset; simp [hcc], hcc⟩

/-- **Single Rotated-ID Legacy Eviction Positive Lemma**:
    when exactly one legacy group `lg` is touched, `lg ∩ S` is non-empty, `S \ lg` is non-empty,
    relative orientation agrees on `lg ∩ S`, and every evicted member `m ∈ lg \ S` equals
    the rotated outsider `u` from an absent active-approved bookmaker with no permanent bindings,
    then `legacyUpgradeSafe` is strictly `true`. -/
theorem single_rotated_eviction_legacyUpgradeSafe (ctx : SnapshotContext)
    (founder : FxSignature) (sigs : List FxSignature) (lg : LegacyGroup) (u : AnchorOutsider)
    (hout : ctx.outsiders = [u])
    (htouch : touchedLegacyGroups (sigs.map (·.member)) [u.member] ctx.legacyGroups = [lg])
    (hshared : (lg.members.filter (fun m => memMember m (sigs.map (·.member)))).isEmpty = false)
    (hadded : ((sigs.map (·.member)).filter (fun m => !memMember m lg.members)).isEmpty = false)
    (hori : relativeOrientOk lg.orient (fxOrientOf founder sigs)
      (lg.members.filter (fun m => memMember m (sigs.map (·.member)))) = true)
    (hevOnly : ∀ m, m ∈ lg.members → memMember m (sigs.map (·.member)) = false → m = u.member)
    (habsBook : isAbsentApprovedBook ctx.now ctx.records founder.lineage (sigs.map (·.member)) u.member.book = true)
    (hnoPerm : lg.hasPermanentBinding u.member = false) :
    legacyUpgradeSafe ctx founder sigs = true := by
  unfold legacyUpgradeSafe
  dsimp only
  rw [hout]
  simp only [List.map_cons, List.map_nil, htouch]
  simp only [hshared, hadded, hori, Bool.not_false, Bool.and_true, Bool.true_and]
  unfold rotatedEvictionAllowed
  apply mem_list_all_true.mpr
  intro m hm
  have hmf := List.mem_filter.mp hm
  have hnotIn : memMember m (sigs.map (·.member)) = false := by
    cases h : memMember m (sigs.map (·.member)) with
    | false => rfl
    | true => simp [h] at hmf
  have heq : m = u.member := hevOnly m hmf.1 hnotIn
  rw [heq]
  simp [memMember, habsBook, hnoPerm]

/-- **Registry Unavailable or Same-Instance Non-FX Peer Strictly Fail-Closed (HOLD)**
    (`surebet/matcher.py:2717, 3409, 2820`):
    when the registry is unavailable OR an unapproved/non-fx event shares the exact
    canonical instance (e.g. via general participant bindings), resolution fails closed. -/
theorem unavailable_or_competing_instance_strictly_hold (ctx : SnapshotContext)
    (S : List FixtureHeader)
    (hbad : ctx.registryAvailable = false ∨ ctx.hasInstanceConflict = true ∨ ctx.hasSameInstanceNonFx = true) :
    resolveFxSubset ctx S = .hold ∧ cohortCompatible ctx S = false := by
  have hcc : cohortCompatible ctx S = false := by
    unfold cohortCompatible
    cases hbad with
    | inl x => simp [x]
    | inr hr => cases hr with
      | inl x => simp [x]
      | inr x => simp [x]
  exact ⟨by unfold resolveFxSubset; simp [hcc], hcc⟩

/-- Conflicting known countries or games among outsiders alone force HOLD, even
    when every member of the approved group has unknown metadata. -/
theorem outsider_metadata_conflict_strictly_hold (ctx : SnapshotContext) (S : List FixtureHeader)
    (hbad : optConsistent (ctx.outsiders.map (·.country)) = false ∨
            optConsistent (ctx.outsiders.map (·.esportGame)) = false) :
    resolveFxSubset ctx S = .hold ∧ cohortCompatible ctx S = false := by
  have incompatible (xs ys : List (Option Nat)) (h : optConsistent xs = false) :
      optConsistent (ys ++ xs) = false := by
    cases he : optConsistent (ys ++ xs) with
    | false => rfl
    | true =>
      have hc := optConsistent_sublist xs (ys ++ xs) (fun _ hx => List.mem_append_right _ hx) he
      simp [hc] at h
  have hout (f : FxSignature) (sigs : List FxSignature) : outsidersSafe ctx f sigs = false := by
    unfold outsidersSafe
    cases ho : ctx.outsiders with
    | nil => simp [ho, optConsistent] at hbad
    | cons hd tl =>
      rw [ho] at hbad
      dsimp only
      cases hbad with
      | inl h => rw [incompatible _ (sigs.map (·.country)) h]; simp
      | inr h => rw [incompatible _ (sigs.map (·.esportGame)) h]; simp
  have hcc : cohortCompatible ctx S = false := by
    unfold cohortCompatible
    split
    · rfl
    · cases deriveAll true ctx.now ctx.records S with
      | none => rfl
      | some sigs => cases sigs <;> simp [hout]
  exact ⟨by unfold resolveFxSubset; simp [hcc], hcc⟩

/-- **Post-Kickoff Expiry Forces Group Resolution & Verification to Fail Closed**:
    if `now ≥ kickoff` and every `fxv1` record in `recs` has `validUntil ≤ kickoff`
    (exact kickoff expiry invariant enforced at import `match_store.py:702`), then
    no subset `S` can verify. -/
theorem post_kickoff_expiry_strictly_hold (ctx : SnapshotContext) (kickoff : Int)
    (S : List FixtureHeader)
    (hvu : ∀ r, r ∈ ctx.records → r.validUntil ≤ kickoff)
    (hge : kickoff ≤ ctx.now) :
    resolveFxSubset ctx S = .hold ∧
    verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied S = false := by
  have hnoDer : ∀ h, deriveFxSignature true ctx.now ctx.records h = none := by
    intro h
    cases hd : deriveFxSignature true ctx.now ctx.records h with
    | none => rfl
    | some sig =>
      exfalso
      have hact := (deriveFxSignature_implies_activeApproved true ctx.now ctx.records h sig hd).2.2.2.2.2
      unfold activeApproved at hact
      have hex := mem_list_any_true.mp hact
      cases hex with
      | intro r hr =>
        have hc := hr.2
        simp only [Bool.and_eq_true] at hc
        cases htc : activeTripletCanon ctx.now ctx.records r.key with
        | none => rw [htc] at hc; simp at hc
        | some triple =>
          unfold activeTripletCanon at htc
          cases hfh : findActiveRole ctx.now ctx.records .home r.key with
          | none => rw [hfh] at htc; simp at htc
          | some ch =>
            have hw := findActiveRole_some_witness ctx.now ctx.records .home r.key ch hfh
            cases hw with
            | intro rh hrh =>
              have hlt := (active_record_iff ctx.now rh).mp hrh.2.1
              have hle := hvu rh hrh.1
              omega
  cases S with
  | nil =>
    constructor
    · unfold resolveFxSubset cohortCompatible deriveAll; split <;> simp
    · unfold verifyEventGroup deriveAll; split <;> simp [groupCoreValid]
  | cons hd tl =>
    have hcc : cohortCompatible ctx (hd :: tl) = false := by
      unfold cohortCompatible
      split
      · rfl
      · simp [deriveAll, hnoDer hd]
    constructor
    · unfold resolveFxSubset; simp [hcc]
    · unfold verifyEventGroup
      split
      · rfl
      · simp [deriveAll, hnoDer hd]

/-! ## 5. Main Positive Theorems: Subset Preservation Under Member Drop & ID Rotation -/

private theorem deriveAll_filter (regAvail : Bool) (now : Int) (recs : List FxRecord)
    (p : MemberId → Bool) (S : List FixtureHeader) (sigs : List FxSignature)
    (h : deriveAll regAvail now recs S = some sigs) :
    deriveAll regAvail now recs (S.filter (fun x => p x.member)) =
      some (sigs.filter (fun s => p s.member)) := by
  induction S generalizing sigs with
  | nil =>
    simp [deriveAll] at h; subst h; rfl
  | cons hd tl ih =>
    simp only [deriveAll] at h
    cases h1 : deriveFxSignature regAvail now recs hd with
    | none => rw [h1] at h; simp at h
    | some s =>
      rw [h1] at h
      cases h2 : deriveAll regAvail now recs tl with
      | none => rw [h2] at h; simp at h
      | some ss =>
        rw [h2] at h
        injection h with heq
        subst heq
        have hmem := (deriveFxSignature_implies_activeApproved regAvail now recs hd s h1).2.1
        simp only [List.filter_cons, hmem]
        split
        · simp [deriveAll, h1, ih ss h2]
        · exact ih ss h2

private theorem groupCoreValid_subset_of_filter (now : Int) (recs : List FxRecord)
    (denied : MemberId → MemberId → Bool) (p : MemberId → Bool)
    (sigs : List FxSignature)
    (hvalid : groupCoreValid now recs denied sigs = true)
    (hquorum : (sigs.filter (fun s => p s.member)).length ≥ 2)
    (htips : (sigs.filter (fun s => p s.member)).any
      (fun s => s.member.book == tipsportBook && s.source == tipsportCdpSource && s.hasTipsportPids) = true) :
    groupCoreValid now recs denied (sigs.filter (fun s => p s.member)) = true := by
  cases sigs with
  | nil => simp [groupCoreValid] at hvalid
  | cons f0 r0 =>
    unfold groupCoreValid at hvalid
    simp only [Bool.and_eq_true, decide_eq_true_eq] at hvalid
    have hnd0 : noDupNat ((f0 :: r0).map (fun s => s.member.book)) = true := hvalid.1.1.1.1.1.1.1.2
    have hlin0 : ∀ s, s ∈ f0 :: r0 → s.lineage = f0.lineage := by
      intro s hs
      cases hs with
      | head => rfl
      | tail _ htl => exact beq_iff_eq.mp (mem_list_all_true.mp hvalid.1.1.1.1.1.1.2 s htl)
    have hact0 : ∀ s, s ∈ f0 :: r0 → activeApproved now recs f0.lineage s.member = true :=
      mem_list_all_true.mp hvalid.1.1.1.1.1.2
    have hagr0 : ∀ s, s ∈ f0 :: r0 →
        s.canonInst = f0.canonInst ∧ (verifiedOrientation f0 s).isSome = true ∧ s.competition = f0.competition := by
      intro s hs
      cases hs with
      | head => exact ⟨rfl, by simp [verifiedOrientation_refl], rfl⟩
      | tail _ htl =>
        have hc := mem_list_all_true.mp hvalid.1.1.1.1.2 s htl
        simp only [Bool.and_eq_true, beq_iff_eq] at hc
        exact ⟨hc.1.1, hc.1.2, hc.2⟩
    have hrefs0 := hvalid.1.1.1.2
    have hctry0 := hvalid.1.1.2
    have hgame0 := hvalid.1.2
    have hden0 := hvalid.2
    cases hfilt : (f0 :: r0).filter (fun s => p s.member) with
    | nil => rw [hfilt] at hquorum; simp at hquorum
    | cons f1 r1 =>
      have hf1Mem : f1 ∈ f0 :: r0 := by
        have : f1 ∈ (f0 :: r0).filter (fun s => p s.member) := by rw [hfilt]; exact List.Mem.head r1
        exact (List.mem_filter.mp this).1
      have hsubMem : ∀ s, s ∈ f1 :: r1 → s ∈ f0 :: r0 := by
        intro s hs
        have : s ∈ (f0 :: r0).filter (fun s => p s.member) := by rw [hfilt]; exact hs
        exact (List.mem_filter.mp this).1
      have hlinF1 : f1.lineage = f0.lineage := hlin0 f1 hf1Mem
      have hagrF1 := hagr0 f1 hf1Mem
      unfold groupCoreValid
      simp only [Bool.and_eq_true, decide_eq_true_eq]
      rw [hfilt] at hquorum htips
      refine ⟨⟨⟨⟨⟨⟨⟨⟨⟨hquorum, htips⟩, ?_⟩, ?_⟩, ?_⟩, ?_⟩, ?_⟩, ?_⟩, ?_⟩, ?_⟩
      · -- Distinct bookmakers preserved on subset!
        have hndSub : ∀ (xs : List FxSignature),
            noDupNat (xs.map (fun s => s.member.book)) = true →
            noDupNat ((xs.filter (fun s => p s.member)).map (fun s => s.member.book)) = true := by
          intro xs
          induction xs with
          | nil => intro _; rfl
          | cons x tl ih =>
            intro hx
            simp only [List.map_cons, noDupNat, Bool.and_eq_true, Bool.not_eq_true'] at hx
            simp only [List.filter_cons]
            split
            · simp only [List.map_cons, noDupNat, Bool.and_eq_true, Bool.not_eq_true']
              constructor
              · cases ha : ((tl.filter (fun s => p s.member)).map (fun s => s.member.book)).any
                    (fun y => y == x.member.book) with
                | false => rfl
                | true =>
                  exfalso
                  have hex := mem_list_any_true.mp ha
                  cases hex with
                  | intro y hy =>
                    have hmap := List.mem_map.mp hy.1
                    cases hmap with
                    | intro s hs =>
                      have hin := (List.mem_filter.mp hs.1).1
                      have hyin : y ∈ tl.map (fun s => s.member.book) :=
                        List.mem_map.mpr ⟨s, hin, hs.2⟩
                      have hall : (tl.map (fun s => s.member.book)).any (fun z => z == x.member.book) = true :=
                        mem_list_any_true.mpr ⟨y, hyin, hy.2⟩
                      rw [hall] at hx
                      cases hx.1
              · exact ih hx.2
            · exact ih hx.2
        rw [← hfilt]
        exact hndSub (f0 :: r0) hnd0
      · -- Same lineage across subset
        apply mem_list_all_true.mpr
        intro s hs
        have hls := hlin0 s (hsubMem s (List.Mem.tail f1 hs))
        simp [hls, hlinF1]
      · -- Every member activeApproved under f1.lineage
        apply mem_list_all_true.mpr
        intro s hs
        rw [hlinF1]
        exact hact0 s (hsubMem s hs)
      · -- Exact canonical instance, orientation, and competition agreement across subset
        apply mem_list_all_true.mpr
        intro s hs
        have hags := hagr0 s (hsubMem s (List.Mem.tail f1 hs))
        have hinstEq : s.canonInst = f1.canonInst := hags.1.trans hagrF1.1.symm
        have hcompEq : s.competition = f1.competition := hags.2.2.trans hagrF1.2.2.symm
        have hori : (verifiedOrientation f1 s).isSome = true := by
          cases ho1 : verifiedOrientation f0 f1 with
          | none =>
            have hsome := hagrF1.2.1; rw [ho1] at hsome; simp at hsome
          | some o1 =>
            cases ho2 : verifiedOrientation f0 s with
            | none =>
              have hsome := hags.2.1; rw [ho2] at hsome; simp at hsome
            | some o2 =>
              have hsym : verifiedOrientation f1 f0 = some o1 := by
                rw [verifiedOrientation_symm]; exact ho1
              -- Direct orientation check from same/swapped against f0
              unfold verifiedOrientation at ho1 ho2 ⊢
              have hi : (f1.canonInst != s.canonInst) = false := by simp [hinstEq]
              rw [hi]; simp only [Bool.false_eq_true, ↓reduceIte]
              split at ho1
              · contradiction
              · split at ho2
                · contradiction
                · split at ho1
                  · rename_i h1s
                    simp only [Bool.and_eq_true, beq_iff_eq] at h1s
                    split at ho2
                    · rename_i h2s
                      simp only [Bool.and_eq_true, beq_iff_eq] at h2s
                      simp [← h1s.1, ← h1s.2, h2s.1, h2s.2]
                    · split at ho2
                      · rename_i _ h2w
                        simp only [Bool.and_eq_true, beq_iff_eq] at h2w
                        split
                        · rfl
                        · simp [← h1s.1, ← h1s.2, h2w.1, h2w.2]
                      · contradiction
                  · split at ho1
                    · rename_i _ h1w
                      simp only [Bool.and_eq_true, beq_iff_eq] at h1w
                      split at ho2
                      · rename_i h2s
                        simp only [Bool.and_eq_true, beq_iff_eq] at h2s
                        split
                        · rfl
                        · simp [← h1w.1, ← h1w.2, h2s.1, h2s.2]
                      · split at ho2
                        · rename_i _ h2w
                          simp only [Bool.and_eq_true, beq_iff_eq] at h2w
                          simp [← h1w.1, ← h1w.2, h2w.1, h2w.2]
                        · contradiction
                    · contradiction
        simp [hinstEq, hori, hcompEq]
      · -- Refs consistent on subset
        apply refsConsistent_sublist _ _ _ hrefs0
        intro q hq
        have hfm := List.mem_flatMap.mp hq
        cases hfm with
        | intro s hs =>
          exact List.mem_flatMap.mpr ⟨s, hsubMem s hs.1, hs.2⟩
      · -- Countries consistent on subset
        apply optConsistent_sublist _ _ _ hctry0
        intro o ho
        have hm := List.mem_map.mp ho
        cases hm with
        | intro s hs =>
          exact List.mem_map.mpr ⟨s, hsubMem s hs.1, hs.2⟩
      · -- Esport games consistent on subset
        apply optConsistent_sublist _ _ _ hgame0
        intro o ho
        have hm := List.mem_map.mp ho
        cases hm with
        | intro s hs =>
          exact List.mem_map.mpr ⟨s, hsubMem s hs.1, hs.2⟩
      · -- No denied pairs on subset
        have hmapFilt : ((f0 :: r0).filter (fun s => p s.member)).map (fun s => s.member) =
            ((f0 :: r0).map (fun s => s.member)).filter p := by
          clear hfilt hquorum htips hf1Mem hsubMem hlinF1 hagrF1
          induction (f0 :: r0) with
          | nil => rfl
          | cons x tl ih =>
            simp only [List.filter_cons, List.map_cons]
            split <;> simp [ih]
        rw [← hfilt, hmapFilt]
        exact noDeniedPairs_filter denied p _ hden0

/-- **Main Positive Theorem #1 — Offline Member Drop Preserves Verified Subset**
    (Core Requirement #1 — R13 Sabadell / Kasimpasa / St. Pauli offline SYNOTtip drop):
    Suppose a full approved `fxv1` group `S_full` is verified (`verifyEventGroup = true`).
    When one or more non-Tipsport approved members drop offline — leaving an active subset
    `S_sub = S_full.filter (fun h => keep h.member)` with `|S_sub| ≥ 2` and a valid
    `TipsportSK` (`prematch-cdp` + both PIDs) still in `S_sub`, where the dropped members
    are absent from `presentIds` and no outsiders/dual-legacy conflicts exist —
    then `resolveFxSubset` STILL returns `.verified (S_sub.map (·.member))`! -/
theorem offline_member_drop_preserves_verified
    (ctxSub : SnapshotContext)
    (S_full : List FixtureHeader)
    (keep : MemberId → Bool)
    (hfullValid : verifyEventGroup ctxSub.registryAvailable ctxSub.now ctxSub.records ctxSub.denied S_full = true)
    (hnoConf : ctxSub.hasInstanceConflict = false ∧ ctxSub.hasSameInstanceNonFx = false)
    (hquorum : (S_full.filter (fun h => keep h.member)).length ≥ 2)
    (htips : (S_full.filter (fun h => keep h.member)).any (fun h =>
      h.member.book == tipsportBook && h.source == tipsportCdpSource &&
      match h.participantIds with | some (p1, p2) => p1 != 0 && p2 != 0 | none => false) = true)
    (hpresentSub : ∀ h, h ∈ S_full.filter (fun x => keep x.member) → memMember h.member ctxSub.presentIds = true)
    (hnoDrift : ∀ lin, noPresentDriftedProposalMember ctxSub lin
      ((S_full.filter (fun x => keep x.member)).map (·.member)) = true)
    (hnoOut : ctxSub.outsiders = [])
    (hnoTouchedLg : touchedLegacyGroups
      ((S_full.filter (fun x => keep x.member)).map (·.member)) [] ctxSub.legacyGroups = []) :
    resolveFxSubset ctxSub (S_full.filter (fun h => keep h.member)) =
      .verified ((S_full.filter (fun h => keep h.member)).map (·.member)) := by
  have hcc : cohortCompatible ctxSub (S_full.filter (fun h => keep h.member)) = true := by
    unfold verifyEventGroup at hfullValid
    split at hfullValid
    · contradiction
    · rename_i hregNot
      have hreg : ctxSub.registryAvailable = true := by
        cases h : ctxSub.registryAvailable with
        | true => rfl
        | false => simp [h] at hregNot
      cases hderFull : deriveAll true ctxSub.now ctxSub.records S_full with
      | none => rw [hderFull] at hfullValid; simp at hfullValid
      | some sigsFull =>
        rw [hderFull] at hfullValid
        have hderSub := deriveAll_filter true ctxSub.now ctxSub.records keep S_full sigsFull hderFull
        have hlenSub : (sigsFull.filter (fun s => keep s.member)).length ≥ 2 := by
          rw [deriveAll_length true ctxSub.now ctxSub.records _ _ hderSub]
          exact hquorum
        have htipsSigs : (sigsFull.filter (fun s => keep s.member)).any
            (fun s => s.member.book == tipsportBook && s.source == tipsportCdpSource && s.hasTipsportPids) = true := by
          have hex := mem_list_any_true.mp htips
          cases hex with
          | intro h hdr =>
            -- Find corresponding signature in filtered sigs
            have hfindSig : ∀ (xs : List FixtureHeader) (ss : List FxSignature),
                deriveAll true ctxSub.now ctxSub.records xs = some ss →
                h ∈ xs →
                ∃ s, s ∈ ss ∧ deriveFxSignature true ctxSub.now ctxSub.records h = some s := by
              intro xs
              induction xs with
              | nil => intro _ _ hin; cases hin
              | cons x rest ih =>
                intro ss hdx hin
                simp only [deriveAll] at hdx
                cases h1 : deriveFxSignature true ctxSub.now ctxSub.records x with
                | none => rw [h1] at hdx; simp at hdx
                | some s1 =>
                  rw [h1] at hdx
                  cases h2 : deriveAll true ctxSub.now ctxSub.records rest with
                  | none => rw [h2] at hdx; simp at hdx
                  | some s2 =>
                    rw [h2] at hdx
                    injection hdx with heq; subst heq
                    cases hin with
                    | head => exact ⟨s1, List.Mem.head s2, h1⟩
                    | tail _ htl =>
                      have hr := ih s2 h2 htl
                      cases hr with
                      | intro s hs => exact ⟨s, List.Mem.tail s1 hs.1, hs.2⟩
            have hpair := hfindSig _ _ hderSub hdr.1
            cases hpair with
            | intro s hs =>
              have hderH := hs.2
              unfold deriveFxSignature at hderH
              split at hderH
              · contradiction
              · cases hf : findMatchingActiveTriplet ctxSub.now ctxSub.records h with
                | none => rw [hf] at hderH; simp at hderH
                | some quad =>
                  rw [hf] at hderH
                  cases quad with
                  | mk _ r1 => cases r1 with
                    | mk _ r2 => cases r2 with
                      | mk _ _ =>
                        dsimp only at hderH
                        split at hderH
                        · contradiction
                        · split at hderH
                          · contradiction
                          · injection hderH with hseq
                            subst hseq
                            exact mem_list_any_true.mpr ⟨_, hs.1, hdr.2⟩
        have hcoreSub := groupCoreValid_subset_of_filter ctxSub.now ctxSub.records ctxSub.denied
          keep sigsFull hfullValid hlenSub htipsSigs
        unfold cohortCompatible
        simp only [hreg, hnoConf.1, hnoConf.2, Bool.not_true, Bool.or_self, Bool.false_eq_true, ↓reduceIte]
        rw [hderSub]
        cases hf : sigsFull.filter (fun s => keep s.member) with
        | nil => rw [hf] at hlenSub; simp at hlenSub
        | cons f1 r1 =>
          rw [hf] at hcoreSub
          have hmemsSub := deriveAll_members true ctxSub.now ctxSub.records _ _ (by rw [hf] at hderSub; exact hderSub)
          dsimp only
          simp only [Bool.and_eq_true]
          refine ⟨⟨⟨⟨hcoreSub, ?_⟩, ?_⟩, ?_⟩, ?_⟩
          · rw [hmemsSub]
            apply mem_list_all_true.mpr
            intro mid hmid
            have hmap := List.mem_map.mp hmid
            cases hmap with
            | intro hdr hhdr =>
              rw [← hhdr.2]
              exact hpresentSub hdr hhdr.1
          · rw [hmemsSub]
            exact hnoDrift f1.lineage
          · unfold outsidersSafe; rw [hnoOut]
          · unfold legacyUpgradeSafe
            dsimp only
            rw [hmemsSub, hnoOut]
            simp only [List.map_nil, hnoTouchedLg]
  unfold resolveFxSubset
  simp [hcc]

/-- **Main Positive Theorem #2 — Rotated Native ID Keeps Untouched Approved Subset Verified
    AND Strictly Isolated (Never Absorbed)**
    (Core Requirement #1 & #2 — R13 Sabadell / Kasimpasa / St. Pauli rotated MonacoBet ID):
    When an active approved member `mOld` of bookmaker `b` drops offline and its bookmaker
    emits a rotated native ID `u` (`u.member.book = b`, `u.member ≠ mOld`, `u.member ∉ fixture_ids`)
    that shares an external anchor and satisfies `_fx_anchor_outsiders_safe` + 2-hop safety,
    with at most one compatible legacy group (where `u` has no permanent bindings):
    1. `resolveFxSubset ctx S = .verified (S.map (·.member))` — the untouched approved subset
       `S` STAYS `verified`!
    2. `u.member ∉ S.map (·.member)` — the rotated native ID `u` is NEVER absorbed into `verified`! -/
theorem rotated_id_preserves_subset_and_stays_isolated
    (ctx : SnapshotContext)
    (S : List FixtureHeader)
    (u : AnchorOutsider)
    (hvalid : verifyEventGroup ctx.registryAvailable ctx.now ctx.records ctx.denied S = true)
    (hnoConf : ctx.hasInstanceConflict = false ∧ ctx.hasSameInstanceNonFx = false)
    (hpres : ∀ h, h ∈ S → memMember h.member ctx.presentIds = true)
    (hnoDrift : ∀ lin, noPresentDriftedProposalMember ctx lin (S.map (·.member)) = true)
    (hout : ctx.outsiders = [u])
    (houtsSafe : ∀ founder rest,
      deriveAll true ctx.now ctx.records S = some (founder :: rest) →
      outsidersSafe ctx founder (founder :: rest) = true)
    (hlegSafe : ∀ founder rest,
      deriveAll true ctx.now ctx.records S = some (founder :: rest) →
      legacyUpgradeSafe ctx founder (founder :: rest) = true)
    (hrotNotFx : inAnyFixtureIds ctx.records u.member = false) :
    resolveFxSubset ctx S = .verified (S.map (·.member)) ∧
    u.member ∉ S.map (·.member) := by
  have hcc : cohortCompatible ctx S = true := by
    unfold verifyEventGroup at hvalid
    split at hvalid
    · contradiction
    · rename_i hregNot
      have hreg : ctx.registryAvailable = true := by
        cases h : ctx.registryAvailable with
        | true => rfl
        | false => simp [h] at hregNot
      cases hder : deriveAll true ctx.now ctx.records S with
      | none => rw [hder] at hvalid; simp at hvalid
      | some sigs =>
        rw [hder] at hvalid
        cases sigs with
        | nil => simp [groupCoreValid] at hvalid
        | cons founder rest =>
          have hmems := deriveAll_members true ctx.now ctx.records S (founder :: rest) hder
          unfold cohortCompatible
          simp only [hreg, hnoConf.1, hnoConf.2, Bool.not_true, Bool.or_self, Bool.false_eq_true, ↓reduceIte]
          rw [hder]
          dsimp only
          simp only [Bool.and_eq_true]
          refine ⟨⟨⟨⟨hvalid, ?_⟩, ?_⟩, houtsSafe founder rest hder⟩, hlegSafe founder rest hder⟩
          · rw [hmems]
            apply mem_list_all_true.mpr
            intro mid hmid
            have hmap := List.mem_map.mp hmid
            cases hmap with
            | intro hdr hhdr =>
              rw [← hhdr.2]
              exact hpres hdr hhdr.1
          · rw [hmems]
            exact hnoDrift founder.lineage
  have hres : resolveFxSubset ctx S = .verified (S.map (·.member)) := by
    unfold resolveFxSubset; simp [hcc]
  have hnotAbsorbed : u.member ∉ S.map (·.member) := by
    have _ := hout
    apply rotated_or_unknown_id_never_absorbed ctx S (S.map (·.member)) u.member hres
    intro lin
    cases ha : activeApproved ctx.now ctx.records lin u.member with
    | false => rfl
    | true =>
      exfalso
      have hfx := (activeApproved_implies_inProposal_and_fixtureIds ctx.now ctx.records lin u.member ha).2
      rw [hfx] at hrotNotFx
      contradiction
  exact ⟨hres, hnotAbsorbed⟩

/-- **Exact Minimal-Quorum Positive Witness (`|S| = 2`, TipsportSK + 1 Peer)**:
    a minimal 2-member approved subset `[tips, peer]` with exact active `fxv1` triplets,
    same lineage/instance/competition, distinct books, no conflicts/outsiders/legacy-conflicts,
    and `now < kickoff` resolves strictly to `.verified [tips.member, peer.member]`. -/
theorem minimal_two_member_subset_verifies
    (ctx : SnapshotContext)
    (tips peer : FixtureHeader)
    (st sp : FxSignature)
    (hreg : ctx.registryAvailable = true)
    (hnoConf : ctx.hasInstanceConflict = false ∧ ctx.hasSameInstanceNonFx = false)
    (hdt : deriveFxSignature true ctx.now ctx.records tips = some st)
    (hdp : deriveFxSignature true ctx.now ctx.records peer = some sp)
    (htipsAnchor : st.member.book = tipsportBook ∧ st.source = tipsportCdpSource ∧ st.hasTipsportPids = true)
    (hdiffBook : st.member.book ≠ sp.member.book)
    (hlin : sp.lineage = st.lineage)
    (hinst : sp.canonInst = st.canonInst)
    (hori : (verifiedOrientation st sp).isSome = true)
    (hcomp : sp.competition = st.competition)
    (hrefs : refsConsistent (st.refs ++ sp.refs) = true)
    (hctry : optConsistent [st.country, sp.country] = true)
    (hgame : optConsistent [st.esportGame, sp.esportGame] = true)
    (hnoDen : ctx.denied st.member sp.member = false ∧ ctx.denied sp.member st.member = false)
    (hpres : memMember tips.member ctx.presentIds = true ∧ memMember peer.member ctx.presentIds = true)
    (hnoDrift : noPresentDriftedProposalMember ctx st.lineage [tips.member, peer.member] = true)
    (hnoOut : ctx.outsiders = [])
    (hnoLg : touchedLegacyGroups [tips.member, peer.member] [] ctx.legacyGroups = []) :
    resolveFxSubset ctx [tips, peer] = .verified [tips.member, peer.member] := by
  have hstSound := deriveFxSignature_implies_activeApproved true ctx.now ctx.records tips st hdt
  have hspSound := deriveFxSignature_implies_activeApproved true ctx.now ctx.records peer sp hdp
  have hcc : cohortCompatible ctx [tips, peer] = true := by
    unfold cohortCompatible
    simp only [hreg, hnoConf.1, hnoConf.2, Bool.not_true, Bool.or_self, Bool.false_eq_true, ↓reduceIte]
    simp only [deriveAll, hdt, hdp]
    simp only [Bool.and_eq_true]
    refine ⟨⟨⟨⟨?_, ?_⟩, ?_⟩, ?_⟩, ?_⟩
    · unfold groupCoreValid
      have hneB : (sp.member.book == st.member.book) = false :=
        beq_false_of_ne (fun h => hdiffBook h.symm)
      simp only [List.length_cons, List.length_nil, List.any_cons, List.any_nil,
        List.map_cons, List.map_nil, List.all_cons, List.all_nil, List.flatMap_cons,
        List.flatMap_nil, List.append_nil, noDupNat, noDeniedPairs]
      simp [htipsAnchor.1, htipsAnchor.2.1, htipsAnchor.2.2, hneB, hlin,
            hstSound.2.2.2.2.2, hinst, hori, hcomp,
            hrefs, hctry, hgame, hnoDen.1, hnoDen.2]
      exact ⟨fun h => hdiffBook (htipsAnchor.1.trans h.symm), by rw [← hlin]; exact hspSound.2.2.2.2.2⟩
    · simp [hstSound.2.1, hspSound.2.1, hpres.1, hpres.2]
    · simp [hstSound.2.1, hspSound.2.1, hnoDrift]
    · unfold outsidersSafe; rw [hnoOut]
    · unfold legacyUpgradeSafe
      simp [hstSound.2.1, hspSound.2.1, hnoOut, hnoLg]
  unfold resolveFxSubset
  simp [hcc]

/-! ## 6. Concrete R13 Scenario Kernel Witnesses (Sabadell / Kasimpasa / Wolfsburg / Konyaspor) -/

private def sampleSquad : SquadClass := ⟨0, 0, 0⟩
private def sampleStart : Int := 1900072000
private def sampleNow : Int := 1899996400

private def mkSampleHeader (book fid src comp hName aName : Nat)
    (pids : Option (Nat × Nat)) (anchors : List AnchorId) : FixtureHeader where
  member := ⟨book, fid⟩
  source := src
  sport := 1
  live := false
  kickoff := sampleStart
  homeName := hName
  awayName := aName
  league := 10
  compId := some comp
  participantIds := pids
  squadHome := sampleSquad
  squadAway := sampleSquad
  isPair := false
  identityConflict := false
  duplicateId := false
  generalHome := none
  generalAway := none
  generalComp := none
  anchors := anchors
  refs := []
  country := some 34
  esportGame := none

private def mkTripletRecs (lin : LineageId) (h : FixtureHeader) (ch ca cc : CanonId) : List FxRecord :=
  let tk := h.tripletKey lin
  [ ⟨.home, tk, ch, h.kickoff, false⟩,
    ⟨.away, tk, ca, h.kickoff, false⟩,
    ⟨.comp, tk, cc, h.kickoff, false⟩ ]

/-- **Concrete R13 Witness #1 (Sabadell / Kasimpasa)**:
    TipsportSK(1) + FortunaSK(2) + NikeSK(3) + SYNOTtip(6, offline) + MonacoBet(7, rotated 513805815->513807387)
    in a single legacy group `{Fortuna, Nike, MonacoBet_rot}`:
    untouched subset `[Tipsport, Fortuna, Nike]` stays `.verified`, rotated MonacoBet stays excluded! -/
theorem r13_rotated_monacobet_subset_witness :
    let tips := mkSampleHeader 1 8325360 1 112 101 102 (some (112515, 408)) []
    let fort := mkSampleHeader 2 1001 2 201 101 102 none [72477708]
    let nike := mkSampleHeader 3 1018299171 2 39 101 102 none [72477708]
    let syno := mkSampleHeader 6 3963088 2 174 101 102 none [72477708]
    let monOld := mkSampleHeader 7 513805815 2 2529486 101 102 none [72477708]
    let recs := mkTripletRecs 42 tips 5001 5002 9001 ++
                mkTripletRecs 42 fort 5001 5002 9001 ++
                mkTripletRecs 42 nike 5001 5002 9001 ++
                mkTripletRecs 42 syno 5001 5002 9001 ++
                mkTripletRecs 42 monOld 5001 5002 9001
    let monRot : AnchorOutsider := {
      member := ⟨7, 513807387⟩
      sport := 1, live := false, kickoff := sampleStart
      competition := none, squadShape := (sampleSquad, sampleSquad), isPair := false
      mappedSides := [], anchors := [72477708], refs := []
      country := some 34, esportGame := none
      blockedOrNoSig := false, spellingAndWordsOk := true, secondaryHopSafe := true
    }
    let lg1 : LegacyGroup := {
      groupId := 1
      members := [fort.member, nike.member, monRot.member]
      orient := fun m => if m == fort.member || m == nike.member || m == monRot.member then some .same else none
      hasPermanentBinding := fun _ => false
    }
    let ctx : SnapshotContext := {
      now := sampleNow, registryAvailable := true, spellingTolerance := true
      records := recs
      presentIds := [tips.member, fort.member, nike.member, monRot.member]
      denied := fun _ _ => false
      legacyGroups := [lg1]
      outsiders := [monRot]
      hasSameInstanceNonFx := false, hasInstanceConflict := false
    }
    resolveFxSubset ctx [tips, fort, nike] = .verified [tips.member, fort.member, nike.member] ∧
    monRot.member ∉ [tips.member, fort.member, nike.member] := by
  decide

/-- **Concrete R13 Witness #2 (Wolfsburg / Konyaspor Dual-Group HOLD)**:
    two Pass-1 legacy groups `L1 = {Nike, Tipos}` and `L2 = {MonacoBet_rot, Stake}`
    force `resolveFxSubset` to `.hold` and `cohortCompatible` to `false`. -/
theorem r13_wolfsburg_dual_group_hold_witness :
    let tips := mkSampleHeader 1 8290484 1 106 201 202 (some (703, 241)) []
    let fort := mkSampleHeader 2 2001 2 206 201 202 none [72514050]
    let nike := mkSampleHeader 3 1016976197 2 16 201 202 none [72514050]
    let tipos := mkSampleHeader 4 3034696 2 374 201 202 none [72514050]
    let monOld := mkSampleHeader 7 513805749 2 2529416 201 202 none [72514050]
    let recs := mkTripletRecs 43 tips 6001 6002 9002 ++
                mkTripletRecs 43 fort 6001 6002 9002 ++
                mkTripletRecs 43 nike 6001 6002 9002 ++
                mkTripletRecs 43 tipos 6001 6002 9002 ++
                mkTripletRecs 43 monOld 6001 6002 9002
    let monRot : AnchorOutsider := {
      member := ⟨7, 513807372⟩, sport := 1, live := false, kickoff := sampleStart
      competition := none, squadShape := (sampleSquad, sampleSquad), isPair := false
      mappedSides := [], anchors := [72514050], refs := []
      country := some 49, esportGame := none
      blockedOrNoSig := false, spellingAndWordsOk := true, secondaryHopSafe := true
    }
    let stake : AnchorOutsider := {
      member := ⟨5, 999001⟩, sport := 1, live := false, kickoff := sampleStart
      competition := none, squadShape := (sampleSquad, sampleSquad), isPair := false
      mappedSides := [], anchors := [72514050], refs := []
      country := some 49, esportGame := none
      blockedOrNoSig := false, spellingAndWordsOk := true, secondaryHopSafe := true
    }
    let lg1 : LegacyGroup := {
      groupId := 1, members := [nike.member, tipos.member]
      orient := fun _ => some .same, hasPermanentBinding := fun _ => false
    }
    let lg2 : LegacyGroup := {
      groupId := 2, members := [monRot.member, stake.member]
      orient := fun _ => some .same, hasPermanentBinding := fun _ => false
    }
    let ctx : SnapshotContext := {
      now := sampleNow, registryAvailable := true, spellingTolerance := true
      records := recs
      presentIds := [tips.member, fort.member, nike.member, tipos.member, monRot.member, stake.member]
      denied := fun _ _ => false
      legacyGroups := [lg1, lg2]
      outsiders := [monRot, stake]
      hasSameInstanceNonFx := false, hasInstanceConflict := false
    }
    resolveFxSubset ctx [tips, fort, nike, tipos] = .hold ∧
    cohortCompatible ctx [tips, fort, nike, tipos] = false := by
  decide

end Surebet.SubsetIdentity

/-! ## Axiom Verification (`#print axioms` for every public theorem) -/

#print axioms Surebet.SubsetIdentity.active_record_iff
#print axioms Surebet.SubsetIdentity.expired_at_kickoff_inactive
#print axioms Surebet.SubsetIdentity.triplet_requires_all_three_roles
#print axioms Surebet.SubsetIdentity.mismatched_triplet_key_never_completes
#print axioms Surebet.SubsetIdentity.revoke_single_role_invalidates_triplet
#print axioms Surebet.SubsetIdentity.revoke_role_preserves_tombstone_membership
#print axioms Surebet.SubsetIdentity.revoke_member_deactivates_and_preserves_tombstone
#print axioms Surebet.SubsetIdentity.activeApproved_implies_inProposal_and_fixtureIds
#print axioms Surebet.SubsetIdentity.verifiedOrientation_refl
#print axioms Surebet.SubsetIdentity.verifiedOrientation_swap
#print axioms Surebet.SubsetIdentity.verifiedOrientation_symm
#print axioms Surebet.SubsetIdentity.verifiedOrientation_trans
#print axioms Surebet.SubsetIdentity.swapped_home_away_breaks_fx_key
#print axioms Surebet.SubsetIdentity.header_drift_breaks_fx_key
#print axioms Surebet.SubsetIdentity.live_or_pair_never_derives_fx
#print axioms Surebet.SubsetIdentity.general_binding_conflict_vetoes_fx
#print axioms Surebet.SubsetIdentity.deriveFxSignature_implies_activeApproved
#print axioms Surebet.SubsetIdentity.resolve_verified_soundness
#print axioms Surebet.SubsetIdentity.rotated_or_unknown_id_never_absorbed
#print axioms Surebet.SubsetIdentity.forged_unapproved_member_rejected
#print axioms Surebet.SubsetIdentity.singleton_never_verifies
#print axioms Surebet.SubsetIdentity.missing_tipsport_anchor_never_verifies
#print axioms Surebet.SubsetIdentity.dual_legacy_group_conflict_strictly_hold
#print axioms Surebet.SubsetIdentity.disjoint_outsider_legacy_group_strictly_hold
#print axioms Surebet.SubsetIdentity.fx_legacy_orientation_conflict_strictly_hold
#print axioms Surebet.SubsetIdentity.unapproved_outsider_never_evicted
#print axioms Surebet.SubsetIdentity.permanent_binding_member_never_evicted
#print axioms Surebet.SubsetIdentity.revoking_member_removes_rotated_eviction_privilege
#print axioms Surebet.SubsetIdentity.present_drifted_or_revoked_member_strictly_hold
#print axioms Surebet.SubsetIdentity.cross_lineage_mixing_rejected
#print axioms Surebet.SubsetIdentity.same_bookmaker_in_subset_rejected
#print axioms Surebet.SubsetIdentity.kickoff_mismatch_in_subset_rejected
#print axioms Surebet.SubsetIdentity.participant_or_competition_mismatch_in_subset_rejected
#print axioms Surebet.SubsetIdentity.denied_pair_in_subset_strictly_hold
#print axioms Surebet.SubsetIdentity.outsider_mismatch_strictly_hold
#print axioms Surebet.SubsetIdentity.outsider_claims_or_book_or_denial_strictly_hold
#print axioms Surebet.SubsetIdentity.single_rotated_eviction_legacyUpgradeSafe
#print axioms Surebet.SubsetIdentity.unavailable_or_competing_instance_strictly_hold
#print axioms Surebet.SubsetIdentity.outsider_metadata_conflict_strictly_hold
#print axioms Surebet.SubsetIdentity.post_kickoff_expiry_strictly_hold
#print axioms Surebet.SubsetIdentity.offline_member_drop_preserves_verified
#print axioms Surebet.SubsetIdentity.rotated_id_preserves_subset_and_stays_isolated
#print axioms Surebet.SubsetIdentity.minimal_two_member_subset_verifies
#print axioms Surebet.SubsetIdentity.r13_rotated_monacobet_subset_witness
#print axioms Surebet.SubsetIdentity.r13_wolfsburg_dual_group_hold_witness
