# Ownership and production conflicts (`PRODUCTION_PINS.md`)

Canonical source for everything here: runtime content of `2abee9d5` plus the
docs-only correction `d28d5c5`, on branch `docs/graph-production-20261209`
(this worktree): `merge(cf8aed4e inspector-live, 97023a90 automat-last-run)`
+ pins doc. Runtime source is unchanged by the correction.
`PRODUCTION_PINS.md` at repo root is the authoritative snapshot
(2026-12-09 ~15:26–15:30 CET, read-only, 7,947-line source inventory).

## Ownership map

| Area | Owning code | Evidence doc (preserved) |
|---|---|---|
| Ingestion contract/store/bridge | `surebet/ingestion/{contract,store,bridge,runtime,registry}.py` | `docs/ingestion-architecture.md` |
| CDP gateway + sites state | `surebet/cdp_gateway/` | `docs/remote-server-deployment.md` |
| Browser automat (Node) | `tools/bet365-cdp/*.mjs` | per-site `INTEGRATION.md` |
| Native Fortuna / Tipos producers | `surebet/bookmakers/{fortuna,tipos}/` + `surebet/fortuna*` | `docs/fortuna-runbook.md`, `docs/fortuna-spustenie.md` |
| Tipsport LIVE feed | `surebet/tipsport_feed/` | `docs/tipsport-live-feed.md`, `docs/tipsport-observations.md`, `docs/tipsport-known-issues.md` |
| Inspector (lanes, arb, history) | `surebet/inspector/` | `docs/odds-inspector.md` |
| Scanner, matching, arbitrage | `surebet/{main,matcher,arbitrage,models,markets}.py` | `README.md`, `docs/incremental-engine.md` |
| Verified identity | `surebet/identity*.py`, `match_store.py` | `docs/verified-event-identity.md`, `docs/identity-validation-report.md` |
| Deploy / systemd / guard | `deploy/`, `surebet/server/` | `docs/remote-server-deployment.md` |
| Panel (legacy) | `surebet/web.py` | `README.md` (UPDATE_ALLOWED_TOP rule) |
| New bookmaker procedure | `.omp/skills/bookmaker-integration/` | skill + `check_integration.py` |
| This graph + index | `docs/graph-production-20261209/` | this directory |

## Conflicts (183 paths differ across pins; canonical winner kept)

From `PRODUCTION_PINS.md` §Conflicting shared modules — canonical means
"chosen in the merge", **not** "what executed":

- **Inspector/scanner line wins (22 files)** incl. `surebet/arbitrage.py`,
  `surebet/ingestion/runtime.py`, `surebet/inspector/{hub,arb}.py`,
  `surebet/main.py`, `surebet/review_xlsx.py`.
- **Gateway/automat line wins (15 files)** incl.
  `surebet/bookmakers/tipsport/cdp_source.py`, `surebet/cdp_gateway/{gateway,e2e}.py`,
  `tools/bet365-cdp/{main,stake,tipsport*}.mjs`.
- **Automat-only (4 files)**: `tools/bet365-cdp/tipsport.mjs`, `tipsport-plan.mjs`, …
- **Inspector-only (9 files)** incl. `surebet/inspector/static/app.js`
  (6 known sha256 variants across pins).
- Remainder (~116): canonical (= inspector line) differs from guard
  `d92c2319` and/or current `53342a86` only. Full per-pin sha256 matrix:
  `/tmp/surebet-reconcile-20261209/conflicts.json` (not in repo).

## Deliberate exclusions (do not "restore" by accident)

1. **diag88 binds** (`88d970fd` `gateway.py`/`tipos.mjs`) are inert mounts over
   inactive roots (290a769d / e5ae4804) on no import path — proven
   **not executed** (gateway ran bd2dc7ed, automat ran 97023a90). Canonical
   excludes them as never-executed older code; re-adding would change behaviour.
2. **Dormant `5b0c8dd` `cdp_source.py`** — no unit binds it; canonical uses
   cf8aed4/97023a9 versions.
3. **Mutated `current/53342a86` `app.js`** (= clean `18da13ee` bytes) —
   current is not clean 53342a86.
4. **65d0a4ef** is a surebet/-only interpreter overlay (fortuna venv), not an
   import source pin (PYTHONPATH `c476e06` won).

## Live state at snapshot (do not mistake for deployed truth)

Guard STOP 15:24:08 CET (`MemAvailable 7.92 GiB < 8 GiB`); automat/browser/
xvfb/scanner/fortuna/tipos/gateway stopped; only inspector (`cf8aed4e`,
PID 1017118) + monitor (`current→53342a86`) stayed live. No recovery was
attempted. Configured source equals last-run effective source for every unit
(every tail drop-in predates its start); only ExecStart interpreter pins lag
(gateway 290a769d, fortuna 65d0a4ef, tipos 4d406aaa — venvs carry no surebet package).
Any restart/recovery is operator-only.
