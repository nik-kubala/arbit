# Vlastníctvo a produkčné konflikty (`PRODUCTION_PINS.md`)

Kanonický zdroj pre všetko tu: runtime obsah `2abee9d5` plus len-
dokumentačná korekcia `d28d5c5`, na vetve `docs/graph-production-20261209`
(tento worktree): `merge(cf8aed4e inspector-live, 97023a90 automat-last-run)`
+ pins doc. Runtime zdroj korekcia nemení.
`PRODUCTION_PINS.md` v rootе repa je autoritatívny snapshot
(9. 12. 2026 ~15:26–15:30 CET, len čítanie, 7 947-riadková inventúra
zdrojov).

## Mapa vlastníctva

| Oblasť | Vlastnícky kód | Dôkazný dokument (zachovaný) |
|---|---|---|
| Kontrakt/store/bridge príjmu | `surebet/ingestion/{contract,store,bridge,runtime,registry}.py` | `docs/ingestion-architecture.md` |
| CDP brána + stav lokalít | `surebet/cdp_gateway/` | `docs/remote-server-deployment.md` |
| Prehliadačový automat (Node) | `tools/bet365-cdp/*.mjs` | per-lokalita `INTEGRATION.md` |
| Natívni producenti Fortuna / Tipos | `surebet/bookmakers/{fortuna,tipos}/` + `surebet/fortuna*` | `docs/fortuna-runbook.md`, `docs/fortuna-spustenie.md` |
| Tipsport LIVE feed | `surebet/tipsport_feed/` | `docs/tipsport-live-feed.md`, `docs/tipsport-observations.md`, `docs/tipsport-known-issues.md` |
| Inspector (dráhy, arb, história) | `surebet/inspector/` | `docs/odds-inspector.md` |
| Scanner, párovanie, arbitráž | `surebet/{main,matcher,arbitrage,models,markets}.py` | `README.md`, `docs/incremental-engine.md` |
| Overená identita | `surebet/identity*.py`, `match_store.py` | `docs/verified-event-identity.md`, `docs/identity-validation-report.md` |
| Nasadenie / systemd / guard | `deploy/`, `surebet/server/` | `docs/remote-server-deployment.md` |
| Panel (legacy) | `surebet/web.py` | `README.md` (pravidlo UPDATE_ALLOWED_TOP) |
| Postup novej stávkovky | `.omp/skills/bookmaker-integration/` | skill + `check_integration.py` |
| Tento graf + index | `docs/graph-production-20261209/` | tento adresár |

## Konflikty (183 ciest sa líši medzi pinmi; zachovaný kanonický víťaz)

Podľa `PRODUCTION_PINS.md` §Conflicting shared modules — kanonický znamená
„vybraný v merge“, **nie** „čo sa vykonávalo“:

- **Víťazí línia inspector+scanner (22 súborov)** vrátane
  `surebet/arbitrage.py`, `surebet/ingestion/runtime.py`,
  `surebet/inspector/{hub,arb}.py`, `surebet/main.py`,
  `surebet/review_xlsx.py`.
- **Víťazí línia gateway+automat (15 súborov)** vrátane
  `surebet/bookmakers/tipsport/cdp_source.py`, `surebet/cdp_gateway/{gateway,e2e}.py`,
  `tools/bet365-cdp/{main,stake,tipsport*}.mjs`.
- **Len automat (4 súbory)**: `tools/bet365-cdp/tipos.mjs`,
  `tipsport-plan.mjs`, …
- **Len inspector (9 súborov)** vrátane `surebet/inspector/static/app.js`
  (6 známych sha256 variantov medzi pinmi).
- Zvyšok (~116): kanonický (= línia inspectora) sa líši len od guardu
  `d92c2319` a/alebo current `53342a86`. Úplná sha256 matica pin×cesta:
  `/tmp/surebet-reconcile-20261209/conflicts.json` (nie je v repe).

## Zámerné vylúčenia (namiesto ich neobnovuj omylom)

1. **Bindy diag88** (`88d970fd` `gateway.py`/`tipos.mjs`) sú inertné mounty
   nad neaktívnymi rootmi (290a769d / e5ae4804) mimo akejkoľvek import
   cesty — preukázane **nevykonané** (brána bežala bd2dc7ed, automat
   97023a90). Kanonický strom ich vylučuje ako nikdy nevykonaný starší kód;
   ich návrat by zmenil správanie.
2. **Dormantný `5b0c8dd` `cdp_source.py`** — žiadna unity ho nebinduje;
   kanonický používa verzie cf8aed4/97023a9.
3. **Mutovaný `current/53342a86` `app.js`** (= bajty čistého `18da13ee`) —
   current nie je čistý 53342a86.
4. **65d0a4ef** je surebet/-only overlay interpretru (venv Fortuny), nie
   zdrojový pin importov (vyhral PYTHONPATH `c476e06`).

## Živý stav pri snapshot (nezamieňaj s nasadenou pravdou)

Guard STOP 15:24:08 CET (`MemAvailable 7.92 GiB < 8 GiB`); automat/browser/
xvfb/scanner/fortuna/tipos/gateway zastavené; live ostali len inspector
(`cf8aed4e`, PID 1017118) + monitor (`current→53342a86`). Žiadna obnova sa
neskúšala. Konfigurovaný zdroj sa rovná last-run effective zdroju pre každú
jednotku (každý tail drop-in predchádza jej štartu); meškajú len piny
interpretru ExecStart (gateway 290a769d, fortuna 65d0a4ef, tipos 4d406aaa —
venvy nenesú balík surebet). Akýkoľvek reštart/obnova je len pre operátora.
