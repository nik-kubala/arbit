# Execution, Settlement and Phase B Guide

Applies to `surebet/execution/`, `surebet/settlement*.py`, `deploy/phase-b/` and `formal/`. This code can place
real-money bets. Root rules in `AGENTS.md` also apply.

## 1. Core invariants

- **LIVE off by default:** `PHASE_B_LIVE_EXECUTION=0` and `live_enabled=0`. `PilotStore` resets `live_enabled` on boot
  (`reset_live_on_boot=True`); a deploy or restart must never arm LIVE. Only the owner enables it.
- **DRY-RUN never submits.** Its overrides (`allow_unverified_pilot`, diagnostic identity, durable marks) must never
  reach LIVE. Fortuna's `ZAPLATIŤ A STAVIŤ` requires a disarmed rehearsal and an exact stake through the last read.
  Never reuse that preparation for LIVE. Legacy requires verified identity and settlement. For `pilot_policy/v2` check identity ≥60%,
  both native selections and complete market coverage; keep missing rules and postponement warnings advisory.
- **`SYNOTtip` is Leg 2 only:** no online cancellation. `pilot_contracts.permits_leg()` requires both `EITHER`
  and verified online cancellation for Leg 1. Apply the ceiling to new DRY/LIVE plans, submits and ledger entries;
  preserve idempotent replay, reconciliation, refunds and crash recovery for existing claims.
- **`Stake` is permanently forbidden from LIVE.** Its adapter is a simulator/preparation only. Never add it to
  `LIVE_CAPABILITIES`, policy defaults or a LIVE toggle.
- **Uncertain means HALT:** an unclear submit or cancel becomes `*_UNCERTAIN` and latches HALT. Never blindly resubmit
  or blindly cancel. Leave the state only with definitive provider proof or manual intervention.
- **Balance delta alone proves nothing.** A cancellation needs both `CancellationProof` and an independent
  `LedgerRefundConfirmation` ([`refund_credit/v1`](../../docs/SHARED_CONTRACTS.md#exekúcia--potvrdenie-tiketu-a-obnova)).
  Bracket online, delayed and read-only proof reads with `require_clear_refund_view`. Losing a selected
  alert vetoes both proofs. Only the rejection scan may skip a proven empty slot. Recheck hidden ancestors,
  descendants and typographic pseudo-elements. Reject embedded contexts and generated proof text.
  Verify both presses, zero-click queries and both engine paths offline with
  `python3 -m unittest surebet.execution.tests_ticket_status_bridge`.
- **Crash recovery:** a submit in flight at restart becomes uncertain, never retried. Only a bound `Leg1ReceiptProof`
  can establish reconciled protection. Check the maximum journal timestamp before either submit or storno;
  a backdated transition must never restore expired protection. Pass the effective `begin_storno` deadline
  unchanged to the adapter and recheck it at both the trigger and confirmation. No retry after an uncertain press.
  Leg 2 acceptance and both reconciled rejections require `SubmissionProof` for the exact intent and selection.
  Missing provider records and legacy unbound rejections require manual handling.
- **Submit identity:** both pilot legs require the receipt's exact bookmaker, fixture, market, selection and outcome.
  Verify `receipt_binding_verified` on both legs before LIVE and recheck prepared native IDs at submit.
  Require one delivered press, one `provider_receipt/v1` and explicit matching intent on both decisions.
  No ticket, fill or storno terms on refusal. Never synthesize provider times or infer identity from the request.
  A pending ticket permits one read after HALT. Replay requires the journaled delivery and typed proof.
- **Ownership-verified clearing:** remove a betslip leg only when it is the single leg and proven ours, re-checked
  right before the click. Otherwise leave the slip intact and quarantine the slot. LIVE never accepts a DRY-RUN mark.
- **Fresh barrier before submit:** re-check HALT, kill switch, policy, reservation, identity, odds and limits.
  `press_deadline/v1` binds both clocks after SQL/RPC. Use the fixed 5 s reserve only for v2. An unset
  `APPROVED_STORNO_RESERVE_S` blocks even Leg 1 on the legacy path.
  Keep partially decided tickets in direction checks; pending credits still count toward financial exposure.
  See the [ticket contract](../../docs/SHARED_CONTRACTS.md#exekúcia--potvrdenie-tiketu-a-obnova).
- **Proxy fails closed:** a missing or broken route never falls back silently to `DIRECT`. `DIRECT` is valid only as an
  explicit configured mode. Never expose a clear route outside the execution broker.
- **Redaction:** no balances, proxy data, cookies, tokens or PII in logs, audit, Telegram, screenshots or the UI. Store
  rich diagnostics redacted, for agents only.
- Money is integer cents and exact `Fraction`/`Decimal`, never float. Never raise a hard cap to make a test pass.
  Bind both pilot stakes to the selections. Reprice a full fill with the journaled ROI floor and fresh limits;
  keep generic minimax and legacy replay independent.
- Settlement: require the exact signed handicap (TIPOS 182: never round). Verified completion must retain warnings
  for unverified retirement, non-start and minimum duration in tennis and table tennis.
- Legacy LIVE requires ordered `settlement_proof/v1` through `pilot_settlement.py`, PLAN and both policy checks.
  Keep broker-local `financial_approval/v1` independent of RPC and WARM. Neither admission nor readiness
  replaces the final veto. Missing evidence must never prevent safe cancellation or reconciliation.
- V2: broker reads `pilot_authorization/v2` via `pilot_authority.py` on each check. Never expose the DB
  to `surebet-exec`. Require the same ordered pair across broker, policy, account, session and STOP checks.
  Only the committed attempt may continue under automatic Guard STOP. Keep emergency STOP effective.
  Require both independent acceptance proofs; a missing or ambiguous reread latches HALT without retry.
- Mikrorežim: `pilot_micro.py` viaže plán a náklady na jedinú rezerváciu. Kontroluj disponibilitu
  a čisté centy až po stisk. Zachovaj poradie BetTracker → žurnál → PilotStore, trvalú generáciu
  aj po ACK, celé externé plnenie a OFF. Skutočná autorita a sadzby zostávajú nenastavené.
  Pred zámerom druhej nohy znovu over súhlas a knihu, aby bolo pri zamietnutí ešte možné
  bezpečné storno. Po zámere a pri stisku zachovaj ďalšie kontroly. Over pády od zapnutia
  cez každý trvalý zápis a stisk až po výslovné zosúladenie. Pred PLAN vyžaduj pôvodný
  záznam `admission_witnesses`; pri storne bez zámeru LEG2 aj dôkaz zákazu pred podaním.
  Over cez
  `python3 -m unittest surebet.execution.tests_pilot_crash_injection` (krátky `TMPDIR`).
- Logout, 2FA, CAPTCHA, WAF or proxy failure stops the flow. Never automate around them.
- Recheck `bookmaker_registry.account_access_stopped()` before dispatch, broker handoff, direct navigation,
  WARM reuse, DRY preparation and route reopening. A keeper, prior login or validated route cannot lift an account
  STOP. LIVE activation requires a policy pair without STOP through the final transaction check. Preserve all
  freshness checks, mitigation, local diagnostics and teardown.
- Serialize manual and keeper session I/O with `PilotStore.session_action()` or `session_io()`; keep SQLite
  transactions short. Manual VNC stop needs a fresh matching stop receipt and an independent inactive status under
  the same lock. Recovery requires fresh inactivity. Check authentication separately. Never redate imported evidence.
  Validate each positive session reason independently; emit only bounded session codes in RPC, logs and alerts.

## 2. Key files

| File | Role |
|---|---|
| `surebet/execution/state_machine.py`, `surebet/execution/journal.py` | 16-state lifecycle, crash-safe journal |
| `surebet/execution/pilot_engine.py`, `surebet/execution/pilot_store.py` | orchestration, HALT latch, durable config |
| `surebet/execution/pilot_contracts.py`, `surebet/execution/live_policy.py` | hard bounds, capabilities, LIVE limits |
| `surebet/execution/storno.py`, `surebet/execution/pilot_ledger.py` | cancellation rules, ledger bridge |
| `surebet/execution/adapters/`, `surebet/execution/chrome_routes.py` | bookmaker DOM adapters, execution routes |
| `surebet/execution/readers/` | strictly read-only readers |
| `deploy/phase-b/pilot-broker/` | privileged execution, session, audit and route brokers |

Exec socket installation, explicit recovery and rollback use `phaseb-exec-units` (see
`deploy/phase-b/README.md`). Never pull the guard into an exec start or rearm exec on collection recovery.
After operator activation check broker health, dispatcher attachment and a real decision separately.
Check `pids.events` for thread exhaustion even when the memory guard is healthy.

## 3. Required checks

All are offline. Never run them against production state or a real bookmaker. Setup, from the repository root:

```bash
export REPO="$PWD" PYTHONPATH="$PWD"; cd "$(mktemp -d)"
```

**Always, for any change in this scope:**

```bash
python3 -m unittest surebet.execution.readers.tests_safety_ast
python3 -m unittest surebet.execution.tests_pilot_exit surebet.execution.tests_pilot_safety surebet.execution.tests_state_machine
python3 "$REPO/formal/verify/verify_pilot_r35.py" --strict-upstream
python3 "$REPO/formal/verify/run_all.py"
```

**Additionally, by area:**

| Changed | Run |
|---|---|
| LIVE policy, submit path | `python3 -m unittest surebet.execution.tests_r45_live surebet.execution.adapters.tests_r36_submit` |
| Pilot v2 | `python3 -m unittest surebet.execution.tests_pilot_entry_v2 surebet.execution.tests_pilot_limits_v2 surebet.execution.tests_pilot_v2_policy surebet.execution.tests_pilot_authority surebet.inspector.tests_pilot_dispatch_v2 surebet.inspector.tests_pilot_routes surebet.execution.readers.tests_historical_receipts surebet.execution.readers.tests_accepted_ticket_reread surebet.execution.adapters.tests_history_reread formal.verify.test_pilot_v2` |
| Pilot proof and financial preflight | `python3 -m unittest surebet.execution.tests_settlement_gate surebet.execution.tests_live_settlement surebet.execution.tests_broker_financial surebet.execution.adapters.tests_provider_receipts surebet.execution.tests_press_deadline` and broker discovery below |
| Execution routes / proxy | `python3 -m unittest surebet.execution.tests_r46_routes` |
| One adapter | `python3 -m unittest surebet.execution.adapters.tests_<book>` where it exists, plus its `tests_r*` files |
| Phase B brokers | `python3 -m unittest discover -s "$REPO/deploy/phase-b/pilot-broker" -p 'test_*.py'` and `python3 -m unittest surebet.execution.tests_r31c_exec_broker_resilience` |
| Phase B units, scripts, env | `python3 -m unittest discover -s "$REPO/deploy/phase-b" -p 'test_*.py'` and `(cd "$REPO" && bash deploy/phase-b/verify-offline.sh)` (needs the repo root) |
| Settlement | `python3 -m surebet.settlement_tests` and `python3 -m surebet.settlement_rules_tests` |
| Lean models or the invariants they describe | `python3 "$REPO/formal/verify/check_lean_static.py" --lake` (runs `lake build` in `formal/lean`) |

- `check_lean_static.py` without `--lake` is only a fast static audit; it does not check the proofs.
- `python3 -m surebet.formal_tests --lake` combines the static audit, `lake build` and `run_all.py`.
- If behavior covered by a Lean model changes, update the model and its Python verifier together. Never weaken a
  theorem, verifier or safety test to get a pass.
- Before merge, a different model family must do a read-only review (root section 5).
