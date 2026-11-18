# Tipos – správa o overení integrácie

Dátum: 17. 11. 2026 · Adaptér: `surebet/bookmakers/tipos/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

- Zadanie: `bookmaker-integration Tipsport https://www.tipsport.sk ~/bookmaker-captures/tipsport/`.
  Zachytenia v adresári sú však z TIPOS (`tipkurz.etipos.sk-hokej.har`, `tipkurz.etipos.sk-hokej-live.har`,
  `TIPOS_HAR_analyza_pre_agenta.md`), nie z Tipsportu; používateľ potvrdil cieľ **TIPOS (tipkurz.etipos.sk)**.
  Tipsport má adaptér `surebet/bookmakers/tipsport/` a nebol menený.
- Použité: obe HAR (endpointy, telá, skript stránky `reactw/js/app.min.js` so schémou protobufu), analýza
  pre agenta, starší kód `surebet/providers/tipos.py`, `tools/bet365-cdp/tipos.mjs`, poznámky v `CLAUDE.md`,
  herný plán https://hp.etipos.sk/kurzove-stavky. HAR obsahujú session parametre (`sid`, `connectiontoken`,
  `ecsid`) – do repozitára nešli; `fixtures/` sú nové odpovede bez tokenov.

## Spôsob objavovania

- Autonómne cez OMP Browser Relay: stránka otvorená
  v Chrome používateľa cez browser relay, požiadavky iba z kontextu stránky na verejné endpointy
  (relácia, katalóg, zoznam, detail zápasu).
- Potom priamo z Pythonu (`requests`, bez cookies a prehliadača): `GetLiveInitData`, `GetWebStandardCategories`,
  `GetWebStandardEvents` (všetky športy, so `GameIds` aj bez), `GetWebStandardEventExt`, `GetLiveEventsWL`;
  odstup ≥ 1 s okrem krátkych jednotlivých sond, žiadne 401/403/429. Rovnakou cestou vznikli `fixtures/`
  (44 požiadaviek) a živý beh adaptéra (4 min 27 s, 198 požiadaviek).
- Nepreskúmané: SignalR `livehub` (LIVE detail) – iba zo skriptu stránky a HAR, nepripájal som sa;
  limity servera pri dlhom behu; prihlásené funkcie (nie sú potrebné).

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `python -m surebet.bookmakers.tipos.tests` | 3.11.15 | `Tipos adaptér: OK – 12 testov`, 0 |
| `python -m surebet.tests` | 3.11 | `Všetky testy prešli ✅`, 0 (vrátane `Tipos adaptér: OK – 12 testov`) |
| `python -m surebet.tests` | 3.14 | `Všetky testy prešli ✅`, 0 (Python 3.14.9) |
| `python -m surebet.ingestion evidence tipos` | 3.11 | tabuľka 12 záznamov, 0; zhodná s `COVERAGE.md` |
| `python .omp/skills/bookmaker-integration/scripts/check_integration.py tipos` | 3.11 | `OK: surebet/bookmakers/tipos passes the integration gate`, 0 (`evidence rows: 12, stale: 0`) |
| izolované demo (`README.md`) | 3.11 | `Zápasov: 4, surebetov: 4, nových správ: 4`, 0 (dočasný adresár, prázdne `TELEGRAM_*`) |
| `capture_summary.py --strict fixtures/*` | 3.11 | „nothing credential-like found“, 0 |
| živý beh `python -m surebet.ingestion serve` (`BOOKMAKERS=tipos`, izolovaný adresár) | 3.11 | 2 úplné PRE-MATCH prechody, 81 LIVE odpovedí, 0 chýb; čísla v `COVERAGE.md` |
| `python -m surebet.ingestion explain tipos 2968621 --url http://127.0.0.1:18770` | 3.11 | 109 trhov, napr. `19 Zápas → h2h_regtime 1.48/5.27/5.71`, 0 |

## Pokrytie

- Objavovanie: PRE-MATCH úplné voči deklarácii stávkovky (31/31 športov, 1 801/1 801 zápasov,
  132 975/132 978 trhov); LIVE všetky zápasy, len hlavné trhy (158/1 639) – `COVERAGE.md`.
- Trhy: zbierajú sa všetky (333 typov); 28 pravidiel s dôkazom pokrýva všetky kombinácie, ktoré scanner
  porovnáva a Tipos ponúka; ostatné nesú `note`.
- Aktualizácie: každá odpoveď je úplný stav, delta/confirmed/removed skladá `BatchBuilder`; overené
  záznamom troch LIVE odpovedí a testom `test_snapshot_delta_removal_resync`.
- Obnova po výpadku: `stale` po `max_age`, 401/403 trvalo `blocked`, `Result 3` nový token, `resync`
  nová snímka – `test_unusable_states`, `test_client_protocol_and_http_post`.
- Falošné arbitráže: prehodené tímy, znamienko handicapu, 3- vs. 2-cestný víťaz, riadny čas vs. predĺženie,
  iná čiara, pozastavený kurz, LIVE vs. PRE-MATCH, starý kurz, polčas – `test_valid_arbitrage_and_false_positives`.
- Zhoda so starším zdrojom: 68 zápasov / 846 kľúčov zhodných s `surebet/providers/tipos.py`
  (`test_equivalence_with_legacy_source`).

## Neoverené predpoklady

- Stávka bez remízy (futbal) vracia vklad pri remíze – len legacy kód; overiť textom pravidiel na tikete
  alebo u podpory Tipos.
- Hokej „vrátane predĺženia a nájazdov“ = význam `totals`/`ah`/`h2h` ostatných zdrojov (z nájazdov len
  rozhodujúci gól, herný plán čl. 14 písm. g) – overiť porovnaním vyhodnotených tiketov.
- Server znesie LIVE zoznam každé 3 s a celú ponuku každé 3 min dlhodobo – overiť niekoľkohodinovým behom
  (`python -m surebet.ingestion serve`, sledovať `errors`/`blocked` v `ingest_status.json`).
- Zrážky z výhry Tipos (vplyv na zisk) – neznáme, overiť podmienky účtu.
- Scanner so zberom Tipos reálne nájde a pošle upozornenie – neoverené (PulseScore kľúč patrí
  produkčnému serveru); overiť na serveri po nasadení.

## Obmedzenia a zostávajúca práca

Integrácia je pripravená na skúšobnú prevádzku na serveri (`BOOKMAKERS=tipos`), nie je overená dlhým behom.

- LIVE detail cez SignalR `livehub` (`subscribeToEventDetail`) – samostatná práca; najprv zmerať limity
  odberov na jednom zápase.
- Nové kľúče scannera pre časté typy (2. polčas, tretiny, basketbal body/handicap, tenis gemy) vyžadujú
  zmenu `markets.py`/`semantics.py` a overenie u všetkých zdrojov.
- Po nasadení: `python -m surebet.ingestion status` (pre Tipos kód 1 je očakávaný – LIVE čiastočné trhy
  a známa medzera), skontrolovať, že `ext:tipos` (TIPOS_FEED) sa vypol a Tipos kurzy idú do upozornení.
- Všeobecná zmena mimo balíka: `surebet/ingestion/transport/http.py` dostal `PoliteHTTP.post()` (rovnaké
  správanie ako `get()`); pokrýva ju `test_client_protocol_and_http_post`.
