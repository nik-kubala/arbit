# Persistence, operations, testing

## Persistence (all runtime state is gitignored, never fixtures)

| Data | Owner | Location / mechanism |
|---|---|---|
| Gateway site states + generations | `cdp_gateway/gateway.SiteStates` | `<state-dir>/sites.json`, atomic replace under flock; bad JSON ⇒ refuse writes until operator fixes |
| Inspector history / collections quality | `inspector/history.py`, `hub.py` | SQLite under `inspector_history/` (per-lane DBs, `*.sqlite`); read endpoints aggregate in SQL (one row out — GIL convoy rule, see AGENTS.md) |
| Verified identity registry | `match_store.py` | `match_registry.sqlite3` (+ daily backups/overrides, gitignored) |
| Scanner dedup/history | `main.py` | `state.json`, `sent.json`, `surebets_history.jsonl` in CWD; atomic temp+`os.replace` |
| Bandwidth counters | `inspector/bandwidth.py` | `collection-quality.sqlite` (`traffic_min/q/src`) |
| Monitor series | `server/monitor.py` | `/var/lib/surebet-server/monitor/{status,history}.json` |
| Operator config | `bookmaker_config.py` | `bookmakers.json` (no secrets) + `secrets.env` (never in repo) + runtime `native_rate.json`, `<site>-state.json` |
| Ingest status | ingestion runtime | `ingest_status.json` (coverage + drop reasons) |

Panel "update from GitHub" writes only `UPDATE_ALLOWED_TOP`
(`surebet/web.py:227`: `surebet/`, `README.md`, `requirements.txt`,
`.env.example`, `fortuna_tournaments.txt`, `.gitignore`, `CLAUDE.md`) — new
top-level runtime dirs need an allowlist change. Anything tests must read on
the server lives under `surebet/` (e.g. `surebet/tipsport_feed/fixtures`).

## Operations (proxmox2, operator-only)

Deploys are systemd drop-in pins (backup + rollback, restart only affected
units): `deploy/bin/surebet-release`, `surebetctl` (sites/sources),
`deploy/install.sh`. Units/ports: see entry-points.md. Collection guard is
fail-closed: on `MemAvailable < 8 GiB` it STOPs collection (2026-12-09
15:24 CET snapshot); only a human removes STOPPED / resumes denied sites.
Never restart/redeploy/collect from an agent without explicit approval;
verify live revision/PIDs before assuming the configured pin is running
(configured source = last-run effective source, but units may be stopped —
see `PRODUCTION_PINS.md`). Diag88 binds over inactive roots were proven
not-executed; do not describe them as executing code.

## Testing

- Runner: plain `assert` in `run()` functions, no pytest.
  `python -m surebet.tests` aggregates core + all adapter packages
  (`registry.test_modules()`) + feed suites. 121 tracked test files at
  `2abee9d5`; 208 test-ish source files appear in the graph.
- Versions: verify on **Python 3.11 and 3.14** locally (AGENTS.md); CI for
  both lives only on PR #1 branch — never claim GitHub CI from local runs.
- Offline by construction: deterministic `Event`/`Quote` data, recorded
  fixtures under `surebet/bookmakers/<key>/fixtures` + `surebet/fixtures`
  (excluded from the graph, still the evidence on disk). No real APIs,
  no secrets in tests.
- Demo is not a sandbox: run in a temp CWD with `PYTHONPATH=<root>` and
  empty `TELEGRAM_TOKEN/CHAT_ID/LIVE_*` (README recipe); `--once` can exit 0
  even on a caught scan error — check `state.json`.
- Graph checks: `verify_graph.py` in this directory (offline, exit 0/1);
  rebuild with `build_graph.py`. Full test-suite execution was **not** run
  for this docs/graph change (no code changed); run
  `python -m surebet.tests` on 3.11+3.14 before merging any code change.
