# Vstupné body — procesy, moduly, porty, unity

Všetky cesty relatívne k rootu repa (runtime `2abee9d5` + korekcia `d28d5c5`;
runtime nezmenený). Unity v `deploy/systemd/` (15 `.service` + target/timer).
„Konfigurované ≠ bežiace“: pri guard STOPe 9. 12. 2026 15:24 boli zberové
unity neaktívne; live ostali inspector + monitor (`PRODUCTION_PINS.md`).
Konfigurovaný zdroj sa rovná last-run effective zdroju; reštart ho znovu
použije. Tabuľka nižšie je šablóna/spôsobilosť, nie živý stav.

| Unity (`surebet-server-*`) | Modul / binárka | Port | Úloha |
|---|---|---|---|
| `scanner` | `python -m surebet.main` (`main.main` L3463) | — | skenovacia slučka: providery → `matcher.merge_sources` → `arbitrage.find_surebets` → publikačný guard → Telegram |
| `inspector` | `python -m surebet.inspector` (`__main__.main` L147) | 8790 | per-zdrojové dráhy (`hub.Hub`/`hub.Lane`), history SQLite, arb search, SSE |
| `gateway` | `python -m surebet.cdp_gateway serve` (`__main__.main` L25, `Gateway` L513) | 8780 | príjem CDP uploadov, stavy `sites.json`, export `/odds/v1` |
| `fortuna` | `python -m surebet.ingestion serve` (`__main__.main` L181) | 8770 | natívny producent Fortuna (`FortunaAdapter` L75) |
| `tipos` | `python -m surebet.ingestion serve` | 8772 | natívny producent Tipos (`TiposAdapter` L105) |
| `automat@prematch` | `node tools/bet365-cdp/main.mjs` (+ `stake.mjs`, `tipos.mjs`) | CDP | prehliadačový zberač; brána `SUREBET_REQUIRE_PLAN=1` v ExecStartPre |
| `browser@prematch` / `browser@tipsport-live` / `browser@bet365` | `deploy/bin/surebet-browser %i` | CDP | spúšťač Chromium (len profil, pre prematch bez rozšírenia) |
| `monitor` | `python -m surebet.server.monitor` | — | CPU/RAM/disk → `status.json`/`history.json` |
| `collection-guard` | `python -m surebet.server.collection_guard` | — | fail-closed STOP pri nízkom `MemAvailable` (pri snapshot exit 1) |
| `tipsport-receiver` | `surebet.tipsport_feed.receiver` | 8765 | Tipsport LIVE hub (`hub_source`) — pri snapshot vypnutý |
| `bet365-receiver` | `surebet/bookmakers/bet365/receiver.py` | — | prehliadačový zberač Bet365 — pri snapshot nikdy štartovaný |
| `xvfb@*`, `vnc@*`, `housekeeping`, `firewall` | systém/displej/hygiena | — | Xvfb/VNC pre prehliadače, rotácia logov, nftables |

Lokálne/dev vstupné body (rovnaké moduly, bez systemd):
`python -m surebet.main --demo --once` (izolované CWD, prázdne `TELEGRAM_*`),
`python -m surebet.inspector [--export URL]`, `python -m surebet.web` (panel),
`python -m surebet.ingestion {list,status,explain,evidence,serve}`,
`python -m surebet.cdp_gateway {serve,sites,...}` (`sites enable/disable/resume`
je len pre operátora; odmietnutá lokalita sa sama neobnoví).

Kontrola grafu: `outline`/`def` rozlíšia všetkých päť modulov `__main__`
vyššie; `chain surebet/main.py:main → find_surebets` prechádza
`main → scan_once → classify_opportunities → find_surebets`.
