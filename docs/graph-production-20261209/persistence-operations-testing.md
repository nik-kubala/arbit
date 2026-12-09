# Persistencia, prevádzka, testy

## Persistencia (všetok runtime stav je gitignored, nikdy fixtures)

| Dáta | Vlastník | Umiestnenie / mechanizmus |
|---|---|---|
| Stavy lokalít brány + generácie | `cdp_gateway/gateway.SiteStates` | `<state-dir>/sites.json`, atómový prepis pod flock; zlý JSON ⇒ odmietni zápisy, kým operátor neopraví |
| História inspectora / kvalita zberu | `inspector/history.py`, `hub.py` | SQLite pod `inspector_history/` (DB per dráha, `*.sqlite`); čítacie endpointy agregujú v SQL (jeden riadok von — pravidlo GIL konvoja, viď AGENTS.md) |
| Register overených identít | `match_store.py` | `match_registry.sqlite3` (+ denné zálohy/overrides, gitignored) |
| Dedup/história scannera | `main.py` | `state.json`, `sent.json`, `surebets_history.jsonl` v CWD; atómovo temp+`os.replace` |
| Počítadlá šírky pásma | `inspector/bandwidth.py` | `collection-quality.sqlite` (`traffic_min/q/src`) |
| Série monitora | `server/monitor.py` | `/var/lib/surebet-server/monitor/{status,history}.json` |
| Operátorská konfigurácia | `bookmaker_config.py` | `bookmakers.json` (bez tajomstiev) + `secrets.env` (nikdy v repe) + runtime `native_rate.json`, `<site>-state.json` |
| Stav príjmu | ingestion runtime | `ingest_status.json` (pokrytie + dôvody vyradenia) |

Panel „aktualizácia z GitHubu“ zapisuje len `UPDATE_ALLOWED_TOP`
(`surebet/web.py:227`: `surebet/`, `README.md`, `requirements.txt`,
`.env.example`, `fortuna_tournaments.txt`, `.gitignore`, `CLAUDE.md`) — nové
runtime adresáre na vrchnej úrovni potrebujú zmenu allowlistu. Všetko, čo
testy musia čítať na serveri, žije pod `surebet/` (napr.
`surebet/tipsport_feed/fixtures`).

## Prevádzka (proxmox2, len operátor)

Nasadenia sú piny systemd drop-inov (záloha + rollback, reštart len
dotknutých unitov): `deploy/bin/surebet-release`, `surebetctl`
(lokality/zdroje), `deploy/install.sh`. Unity/porty: viď entry-points.md.
Stráž zberu je fail-closed: pri `MemAvailable < 8 GiB` zastaví zber
(snapshot 9. 12. 2026 15:24 CET); STOPPED odstraňuje / odmietnuté lokality
obnovuje len človek. Nikdy nereštartuj/nenasaď/nezberaj z agenta bez
výslovného schválenia; pred predpokladom, že konfigurovaný pin beží, over
živú revíziu/PIDy (konfigurovaný zdroj = last-run effective zdroj, ale unity
môžu byť zastavené — viď `PRODUCTION_PINS.md`). Bindy diag88 nad neaktívnymi
rootmi boli preukázane nevykonané; neopisuj ich ako vykonávaný kód.

## Testy

- Runner: obyčajný `assert` vo funkciách `run()`, nie pytest.
  `python -m surebet.tests` agreguje jadro + všetky balíky adaptérov
  (`registry.test_modules()`) + feed sady. 121 sledovaných test súborov
  pri `2abee9d5`; v grafe je 208 testovacích zdrojových súborov.
- Verzie: lokálne over na **Python 3.11 aj 3.14** (AGENTS.md); CI pre obe
  žije len na vetve PR #1 — nikdy netvrď GitHub CI z lokálnych behov.
- Offline konštrukciou: deterministické dáta `Event`/`Quote`, zaznamenané
  fixtures pod `surebet/bookmakers/<key>/fixtures` + `surebet/fixtures`
  (z grafu vylúčené, na disku ostávajú dôkazom). Žiadne reálne API,
  žiadne tajomstvá v testoch.
- Demo nie je sandbox: spúšťaj v dočasnom CWD s `PYTHONPATH=<root>`
  a prázdnymi `TELEGRAM_TOKEN/CHAT_ID/LIVE_*` (recept v README); `--once`
  môže skončiť exitom 0 aj pri zachytenej chybe skenu — skontroluj
  `state.json`.
- Kontroly grafu: `verify_graph.py` v tomto adresári (offline, exit 0/1);
  prestavba `build_graph.py`. Plné spustenie test suity pre túto
  docs/graf zmenu **nebolo** vykonané (žiadny kód sa nemenil); pred mergom
  akejkoľvek code zmeny spusti `python -m surebet.tests` na 3.11+3.14.
