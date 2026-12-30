# Formal Verification CI Gate (`formal/`)

Machine-verified Lean 4 (`leanprover/lean4:v4.14.0`, pure `Init` only) formal proofs and unweakened adversarial Python/Node verification suites covering core arbitrage, allocation, ledger, group identity, Phase B execution state-machine, and R19 market-partition invariants.

## Layout

| Path | Purpose |
|---|---|
| `formal/lean/lean-toolchain` | Pinned Lean 4 toolchain (`leanprover/lean4:v4.14.0`). |
| `formal/lean/lakefile.toml` | Lake package manifest (`SurebetFormal`, 6 roots: `ArbPartition`, `WholeEuroAlloc`, `LedgerInvariants`, `SubsetIdentity`, `ExecutionStateMachine`, `ArbPartitionR19`). |
| `formal/lean/ArbPartition.lean` | Domain 1 Lean 4 proofs — exact rational arbitrage iff, market outcome partitions, settlement monotonicity (**45** public + **26** private theorems). |
| `formal/lean/WholeEuroAlloc.lean` | Domény 2 a 3: centová podlaha, kroky, dominancia mriežky, hranice druhej nohy, storno a minimax (**26** verejných + **27** súkromných viet). `fixed_leg1_capped_floor_cent_iff` vyžaduje oba stropy druhej nohy a po zaokrúhlení nadol aspoň cent v oboch scenároch. |
| `formal/lean/LedgerInvariants.lean` | Domain 4 — BetTracker conservation, reversal, idempotency, limits, unknown-state safety, match exposure symmetry, plus Section 6 `pilot_ledger` exposure caps, crash recovery between legs, `AMBIGUOUS_SUBMIT`, exact full versus partial fills, settlement matrix and bounded cancel recovery for the exact parent ticket / HALT. |
| `formal/lean/SubsetIdentity.lean` | Doména 5 – R18 (`fxv1`): triplety, expirácia, revokácia, orientácia, podmnožiny pri výpadku a rotácii ID, ochrana pred pridaním cudzieho člena a falšovaním. Konflikt dvoch skupín, krajín alebo hier vedie k HOLD (**45** verejných + **15** súkromných viet, **45** `#print axioms`). |
| `formal/lean/ExecutionStateMachine.lean` | Domain 6 — Phase B 16-state execution machine plus Section 8 (`SYNOTtip` leg-2-only, 6-SK capabilities and re-checking Leg 1 protection without extending its deadline), Section 9 (strict `LIVE` / `PHASE_B_LIVE_EXECUTION` isolation from `allow_unverified_pilot`), and Section 10 (ownership-verified clearing; durable marks only from another DRY attempt in DRY mode). |
| `formal/lean/ArbPartitionR19.lean` | Domain 7 Lean 4 proofs — R19 market-family partition completeness (`n`-way reciprocal portfolios, same-scope combos, Odd/Even, countable non-goal/team/period Totals & AH, esports BO3/BO5 `maps`/`map_k`, basketball `pts_ah`/`1h_pts_ah`/`q1_pts_ah`, soccer `dc` vs `ah` equivalence & `dc 12` impossibility) + 15 exact-rational false-arb counterexamples (**66** public + **33** private = **99** theorems, **66** `#print axioms`). |
| `formal/verify/run_all.py` | Unified runner executing all 6 adversarial Python/Node verifiers (including integrated R34b–R35 suites from `verify_pilot_r35.py`). |
| `formal/verify/verify_pilot_r35.py` | Standalone & integrated differential verifier against `surebet/execution/` and `phaseb-exec-broker`. `--strict-upstream` also fails on tracked findings; `--spec-only` tests the Python model without the runtime. Neither substitutes for checking the Lean proofs. |
| `formal/verify/verify_arb_partition.py` | Domain 1 adversarial verifier (**103,497** checks against `surebet/arbitrage.py`, `surebet/settlement*.py`). |
| `formal/verify/verify_whole_euro_alloc.py` | Domény 2 a 3 (**52 008** prípadov: `allocation.py`, `execution.js`, `assisted.js`, `telegram_calc.py`, `owner_stake.py`, `arb.py`). Sada `1E` porovnáva interval s priamym výpočtom v centoch a výsledkami `allocate` a `verify_fixed`. Pri dodaných účtoch musí mať každá noha kladné celočíselné `rules.stake_max` aj `max_minor`. Chýbajúci alebo neplatný údaj zodpovedá `none` v Leane; typy kontroluje Python. |
| `formal/verify/verify_ledger_invariants.py` | Domain 4 + R35-2 adversarial state-machine verifier against real SQLite BetTracker v1/v2 & `pilot_ledger`, including interrupted refund replay. |
| `formal/verify/verify_subset_identity.py` | Doména 5 – **20 986** kontrol v **3 714** prípadoch. Lean dostáva `secondaryHopSafe`, dotknuté skupiny a jednu voliteľnú krajinu. Python overuje odvodenie zo SQLite a prienik krajín. Sada 7 porovná aj po návrate člena nový výpočet s pôvodným dôkazom v Scanneri a Inspectore a kontroluje najviac tri dopyty do indexu bez opakovania hodnôt kotiev. |
| `formal/verify/verify_execution_state_machine.py` | Domain 6 + R35-1/3/4 adversarial Phase B & pilot verifier against `surebet/execution/` and `phaseb-exec-broker`. |
| `formal/verify/verify_arb_partition_r19.py` | Domain 7 adversarial R19 market-partition & false-arb verifier (**17,043** exact-`Fraction` checks; `--strict-upstream` audits tracked upstream combo bugs). |
| `formal/verify/check_lean_static.py` | Fast (~0.2s) offline Lean 4 static integrity auditor + optional `--lake` machine-check gate (supports multiline `#print axioms` output). |
| `surebet/formal_tests.py` | `unittest` & CLI CI gate integrating both static Lean verification and unweakened `formal/verify/run_all.py`. |

All six `.lean` files use **Lean 4 core (`Init` only)**. `check_lean_static.py --lake` reports the current theorem counts, checks for forbidden constructs, builds the modules and verifies `#print axioms` output for all public theorems. Only the standard core axioms (`propext`, `Classical.choice`, `Quot.sound`) are allowed.

## Ochrana prvej stávky pri dvojici s Tiposom

- `plan_live_legs` v oboch poradiach uprednostní chránenú FortunaSK alebo NikeSK. Tipos môže byť prvý iba s vlastnou platnou ochranou, ak preferovaná stávka ochranu nemá. Bez ochrany na oboch stranách plán nevznikne. Ak preferovanej stávke iba vypršal termín, statické poradie R16 ju stále radí prvú. Pilot pri nesúlade poradia zastaví LIVE pokus (`unsafe_leg_order`, HALT); priamy automat s povinnou ochranou ho zamietne pred prvým pokynom. Každý účet potrebuje vlastné povolenie, Tipos je predvolene vypnutý.
- Automat pred prvou stávkou vyžaduje identitu oboch výberov, začiatky udalostí a platné booleovské príznaky ochrany. Pri prepočte aj pred druhou stávkou musí sedieť kancelária, udalosť, trh, výber, výsledok a budúci čas začiatku podľa plánu. Kontrola porovnáva údaje dodané volajúcim; nepreukazuje nové načítanie začiatku ani identitu výberu na prijatom tikete. Pilot pre čerstvosť používa neskorší čas z prijatia a lokálneho odoslania. Potvrdenie kurzu musí byť aspoň z tohto času, nesmie byť z budúcnosti a musí byť mladšie ako 15 sekúnd. `fresh_hedge` prijíma konečné časy typu `int` alebo `float`.
- `evaluate_storno_window` dáva prednosť termínu na tikete a zahŕňa koncový okamih. Pokyn vyžaduje kladný čas do najskoršieho termínu z plánu, prípravy, potvrdenia, pevného limitu od prijatia podľa kancelárie a začiatku udalosti. Presne po 60 sekundách už ochrana Tiposu nestačí. `confirm_leg1`, `cap_leg1` aj potvrdená rekonciliácia ukladajú účinnú ochranu spolu s prijatím. Vynechané údaje zachovajú predchádzajúce obmedzenia aj pôvodný formát príkazu. Zmenené údaje pri opakovaní rovnakého príkazu sú konflikt. Obnova po zápise nepovolí predĺženie ani opätovnú aktiváciu.
- Lean `tipos_plan_exact` predpokladá známe začiatky. `tipos_expired_order_mismatch` odlišuje plán od poradia R16, `live_fill_limits_leg2` dokazuje časové limity na prechodoch `liveTwoLegStep`. `fill_activation_requires_evidence` vylučuje obnovenie zrušenej aktivácie; `conditional_no_ticket_limit` obmedzuje podmienené storno bez termínu na 30 s od prijatia. `execStep` dostáva výsledok kontroly od volajúceho. Ručné riešenie dvojice s Tiposom vynucuje pilot.
- BetTracker potrebuje samostatné potvrdenie storna a vrátenia prostriedkov k prijatému tiketu. Oba časy musia byť aspoň časom prijatia. Pri rozdiele hodín sa kredit účtuje v neskoršom čase. `refund_replay` overuje pre FortunaSK, NikeSK a Tipos prerušenie po rozhodnutí aj po kredite, opätovné otvorenie SQLite a opakovanie bez dvojitého účtovania. Overuje iba ledger; neoprávňuje pilota na storno s Tiposom.

### Hranice dôkazov a ručné riešenie (`surebet/execution/`)

- **Nerozhodnutá časť tiketu.** `ticketStep_pilot_position_exact` pri platnom kroku `TicketSplit` a zachovanej istine dokazuje, že popri pôvodných ochranách treba zahrnúť každú kladnú nerozhodnutú časť. `partial_verdict_keeps_open_minor` pokrýva aj kredit a automatické vyrovnanie prehry. Lean predpokladá správne rozdelenie súm. SQLite, opravy a opätovné otvorenie porovnáva `verify_ledger_invariants.py` s projekciou BetTrackera; párovanie a `evaluate_pre_submit` skúša `tests_pilot_ledger` offline. Dôkaz nepokrýva vykonanie LIVE.
- **P1-1 — obnova.** `recovered_step_requires_receipt` dokazuje, že oba pokyny z `execStep` s bránou `recoveredGate` vyžadujú pôvodný pokyn, výber, čas prijatia, kladnú aktiváciu a platné časové limity. `missing_protection_no_intents` pokrýva aj zlyhanie prípravy druhej stávky. `recovered_protection` overuje žurnál po páde aj odovzdanie najskoršieho termínu do storna. `recovered_cancel_press_limits` dokazuje hranicu pri každej kontrole pred stlačením vrátane uplynutého času. Pokračovanie po rekonciliácii skúša offline simulácia. Pilot po páde nastaví HALT a vyžaduje ručné riešenie bez opakovania pokynu.
- **Výsledok po obnove.** `reconcileSubmission` odvodzuje prechod z typu odpovede, pokynu, natívneho výberu, času a údajov o prijatí. `reconciled_hedge_requires_bound_fill` a `reconciled_rejection_requires_bound_refusal` pokrývajú druhú nohu a obe zamietnutia. `unbound_refusal_manual_after_reload` pokrýva staré zamietnutia bez väzby. Python overuje `bound_submission_proofs` na skutočných prechodoch žurnálu.
- **Návrat hodín.** `rollback_blocks_first_submit`, `recorded_expiry_blocks_hedge_and_storno` a `recorded_expiry_never_reopens` používajú maximum zaznamenaných časov exekúcie. `recorded_expiry` overuje aj nový prepočet po obnove a zápis so skorším časom.
- **P1-3 — výber.** `submit_selection_exact`, `wrong_submit_receipt_manual` a `multiple_receipts_manual` vyžadujú jediný výsledok a úplnú zhodu výberu pri prijatí aj zamietnutí. `fill_requires_consistent_intent` vylučuje cudzí `intent_id`. `direct_refusal_requires_single_bound_answer` vyžaduje pri zamietnutí tiež pokyn, čas a neprítomnosť údajov o prijatí. Python kontroluje `native_submit_receipt`, `direct_refusal` a `multiple_submit_receipts`.
- **Prevod dôkazu.** `checked_fill_requires_original_evidence` viaže prijatie na pôvodný názov, výber a pozorovanie do miestneho doručenia. Pri druhej nohe vylučuje prijatie pred podaním, pri prvej obmedzuje posun hodín pravidlom storna. `duration_cannot_grant_protection` dovoľuje trvaním iba skrátiť existujúcu ochranu. `unchecked_first_fill_forces_manual` vylučuje dokončenie páru po neoverenej rekonciliácii prvej nohy aj pri obnove druhej.
- **Rozsah dôkazu.** Lean predpokladá verný prevod identifikátorov, príznaku kontroly a časov vrátane okna na spoločné celočíselné jednotky. `receipt_clock`, `receipt_reload` a `receipt_replay_and_refund` kontrolujú [kontrakt](../docs/SHARED_CONTRACTS.md#exekúcia--potvrdenie-tiketu-a-obnova) v Pythone vrátane starého žurnálu. Lean neoveruje SQLite, pravosť odpovede ani obsah DOM. Pri pochybnosti ponechať HALT a ručne overiť tiket aj ochranu.

Offline overenie: `python3 formal/verify/verify_execution_state_machine.py --require-python` a `python3 formal/verify/verify_pilot_r35.py --strict-upstream`. Testy používajú syntetické dáta a neoverujú správanie skutočnej kancelárie.

## 1-Command Local Lean 4 Verification

When Lean 4 (`elan` + `leanprover/lean4:v4.14.0`) is installed locally:

```bash
# Direct Lake machine-check of all theorems + #print axioms output
(cd formal/lean && lake build)
```

Or run the strict combined static + `lake build` + `lake env lean <root>.lean` axiom gate (always re-evaluates `#print axioms` even with a warm `.lake/build` cache, verifies all public theorems emit an axiom report, and rejects `sorryAx` or any non-standard axiom outside `{propext, Classical.choice, Quot.sound}`):

```bash
python3 formal/verify/check_lean_static.py --lake
```

Without Lean installed locally, run the zero-dependency static integrity gate (~0.2s):

```bash
python3 formal/verify/check_lean_static.py
```

## CI Gate & Test-Harness Entry Points

```bash
# 1. Unified adversarial verifier directly (all 6 suites, unweakened)
python3 formal/verify/run_all.py

# 2. Combined formal CI gate (static Lean audit + full unweakened run_all.py)
python3 -m surebet.formal_tests

# 3. Combined formal CI gate WITH live Lean 4 `lake build` + `#print axioms` check
python3 -m surebet.formal_tests --lake

# 4. Fast static Lean + harness gate only (~0.2s)
python3 -m surebet.formal_tests --static-only

# 5. Standard Python unittest runner (both FormalLeanStaticTests & FormalAdversarialGateTests)
python3 -m unittest surebet.formal_tests

# 6. Full repository offline test suite (`surebet.tests`)
python3 -m surebet.tests
```

> Note: `verify_whole_euro_alloc.py` executes `surebet/inspector/static/execution.js` and `assisted.js` via local `node`. `verify_execution_state_machine.py` loads `surebet/execution/` directly when present or cleanly from `git archive 31c16774` into an auto-cleaned temporary directory. `run_all.py` automatically resolves `TMPDIR` symlinks (macOS `/var -> /private/var`) and runs from the repository root regardless of the caller's working directory.

## Verified R35 Totals (`feat/neon-r35-lean-formal-proofs`)

- **Lean 4 kernel (`lake clean && lake build` + `check_lean_static.py --lake`, `leanprover/lean4:v4.14.0`):** **PASS** (**341** public + **146** private = **487** theorems, **341/341** `#print axioms`, 0 errors, 0 warnings, 0 `sorry`/admit/custom axioms).
- **Adversarial verifiers (`formal/verify/run_all.py` / `FormalAdversarialGateTests`):** **PASS** (**192,955/192,955** checks/cases, **0** divergences):
  - `verify_arb_partition.py`: 103,497 checks, **0 divergences**.
  - `verify_whole_euro_alloc.py`: 51,480 cases, **0 divergences**.
  - `verify_ledger_invariants.py`: 5,333 invariant checks (`292` sequences, `4,514` transitions; includes R35-2 `460` checks), **0 divergences**.
  - `verify_subset_identity.py`: 2,662 invariant checks (`660` cases), **0 divergences**.
  - `verify_execution_state_machine.py`: 12,940 invariant checks (`8,803` sequences, `2,144` transitions, `direct_import`; includes R35-1/3/4 `7,595` checks + `verify_pilot_order` `480` checks), **0 divergences**.
  - `verify_arb_partition_r19.py`: 17,043 exact-`Fraction` checks, **0 divergences** (3 tracked upstream `AG-MARKETS` combo bugs audited cleanly).
- **Standalone R34b–R35 parity verifier (`python3 formal/verify/verify_pilot_r35.py --strict-upstream`):** **PASS** (**8,055** invariant checks across `4,600` sequences / `261` transitions, **0 divergences**, **0 tracked upstream findings**; former `UPSTREAM-P1-5-DIRECT-CLEAR` and `UPSTREAM-R34B-CONDITIONAL-WINDOW-NONE` promoted to mandatory unconditional checks).
