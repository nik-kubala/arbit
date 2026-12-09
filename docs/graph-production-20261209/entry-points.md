# Entry points — processes, modules, ports, units

All paths relative to repo root (runtime `2abee9d5` + correction `d28d5c5`;
runtime unchanged). Units in `deploy/systemd/` (15 `.service` + target/timer).
"Configured ≠ running": at the 2026-12-09 15:24 guard stop, collection units
were inactive; inspector + monitor stayed live (`PRODUCTION_PINS.md`).
Configured source equals last-run effective source; a restart reuses it.

| Unit (`surebet-server-*`) | Module / binary | Port | Role |
|---|---|---|---|
| `scanner` | `python -m surebet.main` (`main.main` L3463) | — | scan loop: providers → `matcher.merge_sources` → `arbitrage.find_surebets` → publication guard → Telegram |
| `inspector` | `python -m surebet.inspector` (`__main__.main` L147) | 8790 | per-source lanes (`hub.Hub`/`hub.Lane`), history SQLite, arb search, SSE |
| `gateway` | `python -m surebet.cdp_gateway serve` (`__main__.main` L25, `Gateway` L513) | 8780 | CDP upload intake, `sites.json` states, `/odds/v1` export |
| `fortuna` | `python -m surebet.ingestion serve` (`__main__.main` L181) | 8770 | native Fortuna producer (`FortunaAdapter` L75) |
| `tipos` | `python -m surebet.ingestion serve` | 8772 | native Tipos producer (`TiposAdapter` L105) |
| `automat@prematch` | `node tools/bet365-cdp/main.mjs` (+ `stake.mjs`, `tipos.mjs`) | CDP | browser collector; `SUREBET_REQUIRE_PLAN=1` gate in ExecStartPre |
| `browser@prematch` / `browser@tipsport-live` / `browser@bet365` | `deploy/bin/surebet-browser %i` | CDP | Chromium launcher (profile only, no extension for prematch) |
| `monitor` | `python -m surebet.server.monitor` | — | CPU/RAM/disk → `status.json`/`history.json` |
| `collection-guard` | `python -m surebet.server.collection_guard` | — | fail-closed STOP on low `MemAvailable` (exited 1 at snapshot) |
| `tipsport-receiver` | `surebet.tipsport_feed.receiver` | 8765 | Tipsport LIVE hub (`hub_source`) — disabled at snapshot |
| `bet365-receiver` | `surebet/bookmakers/bet365/receiver.py` | — | Bet365 browser collector — never started at snapshot |
| `xvfb@*`, `vnc@*`, `housekeeping`, `firewall` | system/display/hygiene | — | Xvfb/VNC for browsers, log rotation, nftables |

Local/dev entry points (same modules, no systemd):
`python -m surebet.main --demo --once` (isolated CWD, empty `TELEGRAM_*`),
`python -m surebet.inspector [--export URL]`, `python -m surebet.web` (panel),
`python -m surebet.ingestion {list,status,explain,evidence,serve}`,
`python -m surebet.cdp_gateway {serve,sites,...}` (`sites enable/disable/resume`
is operator-only; a denied site never self-recovers).

Graph check: `outline`/`def` resolve all five `__main__` modules above;
`chain surebet/main.py:main → find_surebets` traverses
`main → scan_once → classify_opportunities → find_surebets`.
