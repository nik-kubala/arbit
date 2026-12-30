# Execution, Settlement and Phase B Guide

Applies to `surebet/execution/`, `surebet/settlement*.py`, `deploy/phase-b/` and `formal/`. This code can place
real-money bets. Root rules in `AGENTS.md` also apply.

## 1. Core invariants

- **LIVE off by default:** `PHASE_B_LIVE_EXECUTION=0` and `live_enabled=0`. `PilotStore` resets `live_enabled` on boot
  (`reset_live_on_boot=True`); a deploy or restart must never arm LIVE. Only the owner enables it.
- **DRY-RUN never submits.** Its overrides (`allow_unverified_pilot`, diagnostic identity, durable marks) must never
  reach LIVE, where verified identity and verified settlement are always required.
- **`SYNOTtip` is Leg 2 only:** no online cancellation. `pilot_contracts.permits_leg()` requires both `EITHER`
  and verified online cancellation for Leg 1. Apply the ceiling to new DRY/LIVE plans, submits and ledger entries;
  preserve idempotent replay, reconciliation, refunds and crash recovery for existing claims.
- **`Stake` is permanently forbidden from LIVE.** Its adapter is a simulator/preparation only. Never add it to
  `LIVE_CAPABILITIES`, policy defaults or a LIVE toggle.
- **Uncertain means HALT:** an unclear submit or cancel becomes `*_UNCERTAIN` and latches HALT. Never blindly resubmit
  or blindly cancel. Leave the state only with definitive provider proof or manual intervention.
- **Balance delta alone proves nothing.** A cancellation needs both `CancellationProof` and an independent
  `LedgerRefundConfirmation`.
- **Crash recovery:** a submit in flight at restart becomes uncertain, never retried. Only a bound `Leg1ReceiptProof`
  can establish reconciled protection. Check the maximum journal timestamp before either submit or storno;
  a backdated transition must never restore expired protection. Pass the effective `begin_storno` deadline
  unchanged to the adapter and recheck it at both the trigger and confirmation. No retry after an uncertain press.
  Leg 2 acceptance and both reconciled rejections require `SubmissionProof` for the exact intent and selection.
  Match the original bookmaker spelling as well as the canonical route. Reconciled protection and refusals
  without `legN_receipt_checked=true` require manual handling, as do missing provider records. Check the first
  intent before either Leg 2 completion path. Preserve both tickets even when a pair cannot be marked hedged.
- **Submit identity:** both pilot legs require the receipt's exact bookmaker, fixture, market, selection and outcome.
  Verify `receipt_binding_verified` on both legs before LIVE and recheck prepared native IDs at submit.
  Require positive Unix seconds representable in Bratislava. Bound observation by independent local receipt time;
  never advance the pilot clock from a reply. The broker requires one press. Leg 2 acceptance cannot predate
  dispatch or press. A slower first clock may only shorten the rule window. A duration can only narrow protection.
  Apply exact bookmaker spelling and time checks to both cancellation and refund proofs.
  Multiple receipts, a conflicting fill intent or an unbound fill or refusal are uncertain. A direct refusal requires the observed intent,
  timely observation and no ticket, fill or storno terms. Never infer receipt fields from the prepared slip or request.
- **Ownership-verified clearing:** remove a betslip leg only when it is the single leg and proven ours, re-checked
  right before the click. Otherwise leave the slip intact and quarantine the slot. LIVE never accepts a DRY-RUN mark.
- **Fresh barrier before submit:** re-check HALT, kill switch, policy, reservation, identity, odds and limits.
  Keep partially decided tickets in direction checks; pending credits still count toward financial exposure.
  See the [ticket contract](../../docs/SHARED_CONTRACTS.md#exekúcia--potvrdenie-tiketu-a-obnova).
- **Proxy fails closed:** a missing or broken route never falls back silently to `DIRECT`. `DIRECT` is valid only as an
  explicit configured mode. Never expose a clear route outside the execution broker.
- **Redaction:** no balances, proxy data, cookies, tokens or PII in logs, audit, Telegram, screenshots or the UI. Store
  rich diagnostics redacted, for agents only.
- Money is integer cents and exact `Fraction`/`Decimal`, never float. Never raise a hard cap to make a test pass.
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
