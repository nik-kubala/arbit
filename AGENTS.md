# Agent Guide: `nik-kubala/arbit` (surebet-scanner)

Collects bookmaker PREMATCH odds, matches events, normalizes markets, evaluates arbitrage and feeds
Scanner, Inspector and BetTracker. Architecture: `docs/ARCHITECTURE.md`, contracts:
`docs/SHARED_CONTRACTS.md`, deployment: `deploy/production/README.md`.
Trvalá RAM história a reader-memory telemetria: kontrakt **C14** v `docs/SHARED_CONTRACTS.md`,
implementácia `surebet/server/ram_history.py` + `surebet/ingestion/reader_memory.py`.
Obnovu po krátkom zápise a hranice lokálnych dní (23/25 h) over cez `python -m surebet.server.tests_ram_history`.
Stromy služieb a okná HTTP 403/429: `surebet/server/monitor.py` + `http_status.py`, kontrakt C14.
Pri [zmene vlastníka exportu](docs/ARCHITECTURE.md#opakované-čítanie-prematch) v `surebet/inspector/hub.py`
zachovaj poradie zámkov tracker → Hub. Nový vlastník začína úplnou snímkou bez starého kurzora a vektorov.
Prázdne detaily Niké: [lokálne počty pre agentov](docs/bookmakers/nike/INTEGRATION.md#prázdne-detaily-v-automate), bez histórie a zásahu do fronty.
SYNOTtip: [lokálne počty plných pokusov](docs/bookmakers/synottip/INTEGRATION.md#plné-pokusy-v-automate) vrátane kategórií mimo F2.
Operátorská diagnostika (`#server`, `GET /api/resources`): `surebet/inspector/redesign/resources.py`,
`resource_files.py`, `resource_backup.py`. HTTP číta iba hotový súhrn; overenie obnovy patrí
do izolovaného procesu. Cesty, protokoly overenia a surové profily ostávajú lokálne.

**Read the subsystem guide before touching its area, even if your tool did not load it:**

| Area | Guide |
|---|---|
| Collection, ingestion, matching, odds freshness: `surebet/bookmakers/`, `surebet/ingestion/`, `surebet/cdp_gateway/`, `tools/bet365-cdp/` | `surebet/bookmakers/AGENTS.md` |
| Kooperatívny PREMATCH, prenájmy, pauza a trvalý STOP `coop/3` pri chybe zápisu | `surebet/coop/AGENTS.md` |
| Bet execution, settlement, Phase B brokers: `surebet/execution/`, `surebet/settlement*.py`, `deploy/phase-b/`, `formal/` | `surebet/execution/AGENTS.md` |

**Precedence:** the owner's explicit task → this file and the subsystem guides → other docs. Verified code and
runtime state beat stale documentation; report conflicts, do not guess. **LIVE execution** means real-money bet
submission; **in-play** means odds during a match.

## 1. Declare the audience first

Before implementing any feature, log, metric or UI panel, state its audience in the plan and the PR:

| Audience | Rule |
|---|---|
| **User UI** | Clean, scannable, human-first views in the `:18798` Obsidian design system. Never raw machine logs, verbose skip receipts, DOM predicate traces or unstyled form dumps. |
| **Agent / AI telemetry** | Rich history in SQLite, structured JSON or API endpoints: every detected arb, every dispatcher/gate skip reason, per-leg DOM/odds diagnostics, redacted post-submit page/network captures, collection internals. Must allow retroactive debugging without cluttering the UI. |
| **Both** | Aggregated summaries/KPIs in the UI; raw records stay in backend storage/API. |

## 2. One canonical bookmaker registry

- Every bookmaker is registered **once**, in the backend: canonical key, display name, enabled capabilities,
  proxy policy, execution leg constraints.
- Registration alone MUST populate: Collector Proxy tab, Chrome Execution Proxy list, BetTracker LIVE
  toggles/limits, EUR Ledger accounts, Analytics/Stats and dispatchers.
- Never add a hardcoded per-screen or per-module bookmaker list. Backend consumers derive from the registry;
  the UI reads it through the API.
- Permanent constraints: `SYNOTtip` is **Leg 2 only**; `Stake` is **permanently forbidden from LIVE execution**.
- Registered does not mean enabled: new bookmakers start with collection and LIVE execution off.
- **Current state:** `surebet/ingestion/registry.py` discovers `INFO` in `surebet/bookmakers/<key>/__init__.py`.
  Extend its `collector_mode` and optional `SessionInfo` metadata. `surebet/bookmaker_registry.py` projects
  session, proxy and execution constraints; verified cancellation and runtime gates narrow them further.
  `account_access_stopped()` gates account navigation independently of PREMATCH and saved logins.
  Migrate remaining legacy lists when touched. Check all packages with `check_integration.py --all`.

## 3. Production and security invariants

- **LIVE stays off:** `PHASE_B_LIVE_EXECUTION=0` and `live_enabled=0` on every deploy unless the owner explicitly
  changes them. Never weaken a gate, limit, HALT or kill switch to make a test or deploy pass. Unbound submit
  receipts (including refusals and conflicting intent IDs) require HALT. LIVE requires verified receipt binding on
  both legs, one delivered press per intent and a cancellation reserve (5 s in `pilot_policy/v2`, unset in legacy).
  V2 requires a fresh page balance, independent ticket reread and proven refund support on Leg 1.
  Keep the [reservation reader](deploy/phase-b/README.md#pilot-v2) isolated from broker profiles and account data.
  Bind both stakes to their selections. Keep the earliest deadline through both clicks and recovery.
  Never treat a missing provider record as a rejection
  (see the execution guide).
- **DRY-RUN:** stav pripojenia a dispečera over cez `automation` v `/api/pilot/status`.
  Uložený režim sám nepotvrdzuje beh. Over cez `surebet.inspector.tests_pilot_routes`.
  Oddelenie platobného tlačidla Fortuny od LIVE over cez `surebet.execution.adapters.tests_r36_submit`.
- **Prefill:** `stake_prefill.filled=false` does not prove the field is empty. If `typing_started=true` and
  verification fails, warn the operator to check the stake manually and avoid submission. Never clear or retry.
  For external BetTracker tickets, HUD `event_name` is native and `outcome` follows Inspector order.
  Keep home, away and outcome manual when the canonical pair is absent.
- **Secrets:** never print, log, commit or show unmasked in the UI numeric account balances, proxy
  hosts/IPs/ports/credentials, cookies, session tokens, passwords, API keys, chat IDs or PII. This includes
  reports, screenshots, fixtures, diffs and delegated prompts. Raw HAR files and production state never enter Git.
- **Deploy** only with owner authorization. Before: identify the deployed revision per service, back up config and
  learned state, require `rollback.py --check` rc=0. Restart only affected units.
- **BetTracker:** pri [bežnom nasadení](docs/redesign-bettracker-api.md#zálohy-pred-nasadením) zastav časovač,
  počkaj na dobeh zálohy a odstav všetkých čitateľov aj zapisovačov vrátane Inspectora, zberu a LIVE.
  Over výlučnosť, studenú kópiu aktuálneho stavu, integritu SQLite a návrat na pôvodné vydanie.
  Pred rotáciou aj po nej vyžaduj nad tou istou kópiou `rollback.py --check` rc=0 a nad cieľom aj
  archívom `verify-latest` a `status --strict --verify-all`. Predeploy musí vrátiť `created=true`,
  `verified=true` a zhodné meno i SHA-256. Pri chybe alebo limite zastav postup. Zachovaj počítadlá aj sidecary.
  [Historická snímka v3](tools/ops/recovery/README.md#studená-snímka-v3) patrí do samostatného auditu.
  Pri bežnom nasadení sa nevyžaduje rekonštrukcia celej histórie, pevné historické počty ani zhoda
  identity starých zdrojových súborov. Preskočené zálohy zachovaj a nahlás. V1/v2 nemeň.
- **Staršie tikety:** pri [znovuotvorení vyrovnaného importu](docs/redesign-bettracker-api.md#kontá-a-účtovanie)
  over pôvod dokladov po `correct`, obe poradia verdiktov, odmietnutie pri neúplnom krytí,
  `invalid_ticket_split` a pôvodný `as_of_seq` cez `python -m surebet.inspector.tests_bettracker_legacy_reopen`.
- **After deploy:** verify running code by SHA-256 through `/proc/<pid>/root`, then real data flow. An active
  systemd unit is not proof of collection.
- **Collection guard:** over účinné prahy podľa bežiacej verzie `surebet/server/collection_guard.py`.
  Po ochrannom STOP ulož dôkazy, diagnostikuj príčinu a over, že pominula. Po úspešnom
  `surebetctl collection check` môže agent bez ďalšieho súhlasu vlastníka obnoviť zber cez
  `surebetctl collection on` a spustiť iba predtým povolené zdroje. Over guard a nové potvrdenia trhov.
  Rešpektuj ručné odstavenie, pauzy, ACCESS-STOP, zákazy zdrojov a HALT. Obnova zberu nepovoľuje LIVE
  ani štart exec brokera. Pri opakovanom STOP znovu diagnostikuj, nikdy nespúšťaj slepú slučku.
  Zmena prahov, watchdogu alebo mechanizmu obnovy vyžaduje súhlas vlastníka.

## 4. Git, PR and testing discipline

- One focused task per worktree thread, branched from `origin/main`, merged back by PR.
- Keep the diff scoped: no drive-by refactors, never overwrite another session's work. Coordinate changes to shared
  components (Gateway, Scanner, Inspector, scheduler, config) with the thread that owns them.
- Never commit scratch files, temporary agent plans or working notes (e.g. `docs/superpowers/...`).
- Living docs: structure, module layout, entrypoint, API/data-contract or workflow changes update the affected docs
  (`README.md`, `docs/ARCHITECTURE.md`, `docs/SHARED_CONTRACTS.md`, runbooks) and root/scoped `AGENTS.md` in the
  same PR. Anti-bloat: keep docs short, accurate, punchy — edit lines in place, delete dead references, no changelogs.
- High-impact PRs automatically get the cross-model review loop (section 5) before being declared ready to merge.
  Exempt: pure UI/styling (backend safety/contracts untouched), trivial isolated fixes, docs-only or tests-only
  edits — unless the owner asks for review.
- Research/review tasks do not edit. Implementation tasks do not deploy or contact bookmakers unless told to.
- For bugs, preserve evidence and find the root cause before fixing or restarting. Trace every path that can cause
  the state; separate proof from hypothesis.
- Run proportionate targeted tests first; required safety and formal checks are in `surebet/execution/AGENTS.md`.
- Pri [obnove po páde](docs/SHARED_CONTRACTS.md#exekúcia--potvrdenie-tiketu-a-obnova) over aj pád
  pred PLAN a storno bez zámeru druhej nohy cez `surebet.execution.tests_broker_financial` a `surebet.execution.tests_pilot_crash_injection`.
- Pri zmenách vyhodnotenia over výnimky tenisu a stolného tenisu v Inspectore aj v texte Telegramu (`surebet.settlement_tests`, `test_format_settlement_exceptions`, `preview_arb`, `arbitrage_model` a `proof_badges` v Node).
- Test runtimes: Python 3.11, 3.13 (production) and 3.15 (MacBook default). Tests write runtime JSON into the current
  directory: run them from a temp directory with `PYTHONPATH` set (see `README.md`), never against production state.
- For offline test isolation and CI evidence, see [offline-verification](.opencode/skills/offline-verification/SKILL.md).
  Pri [offline hodnotení párovania](README.md#offline-kontrola-anotácií-párovania) over jednoznačnosť
  anotácií a rozpis podľa zdroja cez `python -m unittest tools.test_pair_consistency`.
  Pri [rozklade overených identít](README.md#offline-rozklad-podielu-overených-identít) over súčty
  aj prienik športov cez `python -m unittest tools.test_identity_mix tests.analytics.test_cli_and_report`.
  Pri neznámom prekryve epizód opisuj iba snímky.
  For PREMATCH serialization, run `python -m surebet.ingestion.tests` for byte parity, vector references and memory bounds.
  Keep `TMPDIR` short and outside the test cwd. Follow each runner's cwd requirements in an isolated copy.
  `python -m surebet.tests` isolates each suite (default up to 6 workers); use `--jobs 1` for serial
  diagnostics and `--list` for the same manifest. Keep the release self-test serial, including older launchers.
  Test the runner via `python -m unittest surebet.tests_runner`.
- [Rozpory vo výpise BetTrackera](docs/redesign-bettracker-api.md#kontá-a-účtovanie) aj pri chybnom kurze,
  časy tiketu a spätne účinné pohyby over cez `python -m unittest surebet.inspector.tests_bettracker_accounting surebet.inspector.redesign.tests_bettracker_statements`.
- Pri zmene [uzavretia BetTrackera](docs/redesign-bettracker-api.md#kontá-a-účtovanie) over ponuku aj zápis
  medzi opravami, jedinečnosť dokladu pri `reopens_seq`, blokovanie revízie aj uzavretia pri rozpore po vratke
  a zachovanie identity aj `as_of_seq` pri zápise na druhej nohe či vo výpise
  cez `python -m surebet.inspector.tests_bettracker_close`, `python -m surebet.inspector.tests_bettracker_history`
  a `node --test surebet/inspector/static/bettracker_conflict.test.mjs`.
- [Kurzor kanála Inspectora](docs/SHARED_CONTRACTS.md#prematch--výpočet-a-história-r5): pri zmenách histórie
  over SIGKILL, SIGTERM a súbeh zatvárania cez `python -m unittest surebet.inspector.tests_history_lifecycle`.
- Pri zmene `/recent` over zhodu stránok, prerušenia a vlastníctvo WAL snímky cez `python -m surebet.inspector.tests_history_recent`.
- [Profiling](tools/profiling/README.md): only an authorized operator may sample production; keep redacted profiles in a private directory outside Git.
- Report tests as passed / failed / not run / blocked. Match each claim to the revision, command, exit code and
  actual test count; green CI alone does not establish Lean coverage. A mock does not prove real provider behavior.
- Owner-facing reports and operational docs are in Slovak: root cause, changes, commit, tests actually run,
  limitations; for deploys also revision per service, restarts, production evidence and rollback.

## 5. T3 Code environments and delegation

**Environments (T3 Connect):** coding, UI, git and fast targeted tests run in `MacBook Air` worktrees. `proxmox2`
is strictly read-only during investigation and deployed only from clean merged `main`, one agent at a time.
`oracle-test` (on-demand OCI ARM64 VM, 12 OCPU / 72 GB RAM, Ubuntu 24.04 + Docker via Tailscale SSH) is for heavy
Docker builds, full/parallel test suites and compute-heavy offline runs via `oracle-exec "<cmd>"` (auto-starts
the VM, one-way `rsync`s the current worktree into an isolated remote directory and holds a busy lock; pull back
generated artifacts explicitly via `scp`). Reserve `oracle-test` for heavy runs only to stay within the 220 h/month
free cap (`oracle-vm usage`); never sync secrets, raw HARs or production state to it, and never stop it with
`poweroff`/`shutdown` (the watchdog sends OCI `SOFTSTOP` after 20 min idle, or run `oracle-vm stop`).


**Tools**
- Prefer T3 Code `delegate_task` over OpenCode's built-in `subagent`, so routing and tracking stay in T3 Code.
- Call `orchestrator_capabilities` before the first `delegate_task`; providers differ per machine. `proxmox2` lacks
  Mistral Vibe and Antigravity: skip to the next available `opencode` model.
- `delegate_task`, `create_threads` and `tools.opencode.session.create` may be used autonomously when genuinely
  helpful, without asking the owner first. UI design may be delegated too.
- `isolation: "shared"` for read-only exploration and review, `isolation: "worktree"` for parallel edits.
- Delegated agents get no parent history: include the goal, scope, constraints and required checks in the task.
- **Flagship fan-out:** flagship (Astra/Opus/Neon) task touching >3 files, broad repo/log inventory or repetitive
  test/migration scaffolding → delegate read-only discovery (`shared`) and mechanical scaffolding/tests (outside the
  hard-boundary zones below) to Mistral (fallback DeepSeek TR), both `max`; flagship keeps architecture, core logic,
  integration and final verification.
- **Hard write boundary:** never delegate write/code edits in `surebet/execution/`, `formal/` (Lean 4), `proxmox2`
  production deploys or complex visual UI design to Mistral/DeepSeek TR; read-only exploration, log triage and
  `proxmox2` diagnostics on them stay encouraged (DeepSeek TR on `proxmox2`, no Mistral Vibe there).

**Worker chain** (always in this order): Mistral `max` → DeepSeek TR `max`. Fall back only when Mistral Flash is
unavailable (e.g. `proxmox2`) or fails/hits a provider limit. Models by alias:

| Alias | `providerInstanceId` | Model | Effort option |
|---|---|---|---|
| Mistral | `acpRegistry_mistral_vibe` | `mistral-5-0-flash` | `thinking` |
| DeepSeek TR | `opencode` | `tokenrouter/deepseek/deepseek-v4.1-flash-1214-free` | `variant` |
| Astra | `opencode` | `openai/gpt-6.3-astra` | `variant` |
| Opus | `opencode` | `anthropic/claude-opus-5-6` | `variant` |
| Neon | `antigravity` | `gemini-pro-orchestrator-neon` | none |

| Work | Use |
|---|---|
| Exploration, code reading, extraction, routine implementation, bugfixes, unit tests, scripts | Worker chain: Mistral `max`, fallback DeepSeek TR `max`. Never Astra, Opus or Neon. |
| UI design, media/video (`assets/ui`, local and gitignored), large logs/PDFs | Astra `high`/`xhigh` or Neon (fallback `gemini-4-neon`) |
| Heavy architecture, `surebet/execution`, Lean/formal, critical bugs | Astra `high`/`xhigh`, Opus `high` or Neon |
| Cross-model read-only review, adversarial audit (`shared`) | Default cheap dual screen DeepSeek + Mistral; escalate to Neon (blocking/P1) or Opus (contracts/P2) on risk/triggers; always a different model family than the author |

**Automated cross-model PR review loop** — evaluated at most **once per complete PR** by the top-level orchestrator;
delegated subagents never run it (they implement, test, report back). Exploratory runs, experiment branches and Draft
PRs skip review until the owner promotes the branch to a ready-to-merge PR into `main`. The orchestrator chooses the
reviewer pair from the diff and cheap-screen result; default is an always-on cheap dual screen:
- **Default cheap dual screen (every ready non-trivial PR):** **DeepSeek + Mistral** in parallel on the same SHA.
  DeepSeek = broad P1/P2 recall; Mistral = low-volume P2/precision. It is cheap triage, not the only gate on
  high-risk changes: Mistral + DeepSeek alone caught only ~48 % of blocking tasks in the study.
- **High-risk pair, known from the diff (2×, parallel):** replace the cheap screen with **Neon + DeepSeek** for
  blocking/P1 sensitivity (20/22 blocking tasks on the dual set; 28 TP / 1 FP / 2 FN on Neon's 77 tasks) or
  **Opus + DeepSeek** for broad contracts/P2/all-finding recall. High-risk = touches `surebet/execution/`,
  `deploy/` (systemd, Phase B, proxy probe), `formal/`, proxy/security/redaction, SQLite schemas/migrations, LIVE
  gates, the bookmaker registry, public API contracts, or >10 files. Use **Opus + Neon** only for critical/incident/
  LIVE-adjacent changes or owner request; this list overrides the 0-extra-review exemptions below.
- **Escalate from cheap screen:** add/replace with **Neon** when the cheap screen returns any `P0`/`P1` or
  `CHANGES_REQUESTED`, cheap reviewers disagree on blocking, or blocking/P1 risk dominates. Add/replace with **Opus**
  when the diff is contract/architecture-heavy, >10 files, or broad P2/all-finding coverage matters. On low-risk PRs
  with cheap dual `APPROVE` and no `P0`/`P1`, merge without premium (CI suffices).
- **Never:** Mistral alone as blocking gate, Mistral + DeepSeek alone on high-risk changes, same model family as
  author, or a third reviewer by default. Do not escalate just because the cheap screen reports many P2; triage P2
  first. Skip review for docs, UI/CSS, test-only, renames and small low-risk diffs unless owner asks.
- **Flagship orchestrator** (Opus/Astra/Neon) + Flash/DeepSeek subagents (≤10 files, non-critical): 0 extra review
  — orchestrator inspects child output at integration; CI covers regressions.
- **Standalone Flash/DeepSeek PR:** 0 review for docs/`AGENTS.md`/tests/lint/fixtures/dead-code removal (CI
  suffices); 1× read-only flagship review (`antigravity` → `gemini-pro-orchestrator-neon`, fallback `opencode` →
  `anthropic/claude-opus-5-6` or `openai/gpt-6.3-astra` `high`) for production runtime code.

1. **Dispatch:** call `orchestrator_capabilities` first; choose the pair by risk/triggers above, then launch strictly
   read-only reviewers via `delegate_task` (`isolation: "shared"`, `mode: "wait"`). Author Claude (Opus/Sonnet) or
   GPT (Astra/Sol) → `antigravity` → `gemini-pro-orchestrator-neon` (fallback `gemini-4-neon`, or the opposite
   family on `opencode` when `antigravity` is unavailable). Author Gemini (Neon) → `opencode` →
   `anthropic/claude-opus-5-6` (`high`) or `openai/gpt-6.3-astra` (`high`). Reviewer inspects the diff against
   `origin/main`, checks AGENTS.md compliance (no scratch files like `docs/superpowers/...`), security/contract/
   migration invariants and targeted tests; returns `APPROVE` or `CHANGES REQUESTED` with `P0`/`P1`/`P2`/`P3`
   findings (`file:line`; P0/P1 block, P2/P3 non-blocking). The brief must request P0–P3 counts explicitly. For
   dual review, launch both reviewers in the same turn on the same SHA with the same brief; each must return
   `APPROVE` or `CHANGES REQUESTED`. If the cheap screen triggers premium escalation, start the premium reviewer
   on the same SHA without waiting for edits, blind to the cheap findings unless adjudicating a specific contested
   finding. A reviewer who later disproves a finding retracts it in a follow-up; use corrected counts and verdicts.
2. **Fix & delta re-verify:** on `CHANGES REQUESTED` (any `P0`/`P1`), the author fixes all `P0`/`P1` (and
   worthwhile `P2`), re-runs affected tests, commits/pushes, then requests a delta-only re-verification on the
   reviewer's thread (`t3_thread_send` + `t3_thread_wait` if available, else a delta `delegate_task` over
   `prev_sha..new_sha`).
3. **Hard cap:** max 3 rounds (1 initial + up to 2 delta re-verifications). Unresolved `P0`/`P1` after round 3 →
   stop and escalate the exact findings to the owner; never loop indefinitely.
4. **Owner handoff:** on `APPROVE` (0 `P0` / 0 `P1`) from every required reviewer, finalize/push the PR; the final
   Slovak report lists reviewer model(s), rounds, final verdict(s), P0–P3 counts, findings caught and resolved, and
   any findings retracted after follow-up.

---
Older code references: §5.2 → proxy rules in both subsystem guides; §9 → section 3 (Collection guard);
§13 → section 3 (Secrets).
