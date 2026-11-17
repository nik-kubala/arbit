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

- Autonómne so súhlasom používateľa („Môžeš neobmedzene pomocou OMP Browser Relay“): stránka otvorená
  v Chrome používateľa cez browser relay, požiadavky iba z kontextu stránky na verejné endpointy
  (relácia, katalóg, zoznam, detail zápasu).
- Potom priamo z Pythonu (`requests`, bez cookies a prehliadača): `GetLiveInitData`, `GetWebStandardCategories`,
  `GetWebStandardEvents` (všetky športy, so `GameIds` aj bez), `GetWebStandardEventExt`, `GetLiveEventsWL`;
  odstup ≥ 1 s okrem krátkych jednotlivých sond, žiadne 401/403/429. Rovnakou cestou vznikli `fixtures/`
  (44 požiadaviek) a živý beh adaptéra (4 min 27 s, 198 požiadaviek).
- SignalR `livehub` priamo z Pythonu (`websocket-client`, jedno spojenie, protokol zo skriptu stránky a HAR):
  záznam `hub_stream.json.gz` (5 odberov, 63 s), sonda opätovného odberu (nový odber na tom istom spojení
  vráti nové úplné R), dve merania doručenia (12 a 63 odberov, 150 s, zoznam každé 3 s: všetkých 183 resp.
  1 266 zmien kurzov zo zoznamu prišlo aj cez SignalR, detail predbieha zoznam o medián 1,5–1,8 s, ~10 % zmien
  ukáže zoznam skôr, najviac o 2,3 s) a to isté meranie cez vlákno adaptéra (bez zaostávania spracovania:
  `hub_step` s rámcom medián 3 ms).
- Nepreskúmané: limity servera pri dlhom behu (hodiny) a strop počtu odberov; prihlásené funkcie (nie sú potrebné).

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `python -m surebet.bookmakers.tipos.tests` | 3.11.15 | `Tipos adaptér: OK – 17 testov`, 0 |
| `python -m surebet.tests` | 3.11 | `Všetky testy prešli ✅`, 0 (vrátane `Tipos adaptér: OK – 17 testov`) |
| `python -m surebet.tests` | 3.14 | `Všetky testy prešli ✅`, 0 (Python 3.14.9) |
| `python -m surebet.ingestion evidence tipos` | 3.11 | tabuľka 13 záznamov (vrátane `hub_stream.json.gz`), 0; zhodná s `COVERAGE.md` |
| `python .omp/skills/bookmaker-integration/scripts/check_integration.py tipos` | 3.11 | `OK: surebet/bookmakers/tipos passes the integration gate`, 0 (`evidence rows: 13, stale: 0`) |
| izolované demo (`README.md`) | 3.11 | `Zápasov: 4, surebetov: 4, nových správ: 4`, 0 (dočasný adresár, prázdne `TELEGRAM_*`) |
| `capture_summary.py --strict fixtures/*.gz` | 3.11 | „nothing credential-like found“, 0 |
| živý beh `python -m surebet.ingestion serve` (`BOOKMAKERS=tipos`, izolovaný adresár), 15:36:54–15:42:53 | 3.11 | 2 úplné PRE-MATCH prechody, 122 LIVE odpovedí, SignalR 1 470 pushov, `lagging` 0, 0 chýb; čísla v `COVERAGE.md` (skoršie behy 14:18 a 15:10 pred opravami) |
| `python -m surebet.ingestion status` (po behu, rovnaký adresár) | 3.11 | PRE-MATCH a LIVE `použiteľný (ok)`; problémy: 4 trhy chýbajú aj v detaile stávkovky, 1 LIVE zápas bez detailu (odber odmietnutý) |
| `python -m surebet.ingestion explain tipos 2968621 --url http://127.0.0.1:18770` | 3.11 | 109 trhov, napr. `19 Zápas → h2h_regtime 1.48/5.27/5.71`, 0 |
| sledovanie bežiaceho zberača (starý kód) cez `/odds/v1` + `ingest_status.json`, každých 15 s, 16:59:33–17:24:19 | 3.11 | 100 snímok, 1 spojenie: neúplné natrvalo len zápasy bez trhu, ktoré server odmieta a web hlási „Udalosť už nie je aktívna“ (3033578 21 min 45 s, 3026294 13 min a opakovane); nové zápasy neúplné ≤ 1 snímku; 17:03–17:08:40 výpadok Tipos (všetky odbery `null`, session bez tokenu) a samovoľná obnova |
| nový kód iba LIVE (PRE-MATCH vypnutý), 17:12:37–17:16:38 | 3.11 | 16 snímok: `complete=True` 15×, 1× prechodne 1 nový zápas; `no_offer` 2 → 1, zoznam aj na 15 s |

## Pokrytie

- Objavovanie: PRE-MATCH úplné voči deklarácii stávkovky (31/31 športov, 1 839/1 839 zápasov,
  134 964/134 968 trhov); LIVE všetky zápasy (67/67), 66 s úplným SignalR detailom, 1 819/1 819 trhov –
  `COVERAGE.md`.
- Trhy: zbierajú sa všetky (342 typov v behu); 28 pravidiel s dôkazom pokrýva všetky kombinácie, ktoré scanner
  porovnáva a Tipos ponúka; ostatné nesú `note`.
- Aktualizácie: PRE-MATCH a LIVE zoznam – každá odpoveď je úplný stav, delta/confirmed/removed skladá
  `BatchBuilder` (`test_snapshot_delta_removal_resync`, tri LIVE odpovede). LIVE detail – zaznamenaný SignalR
  prúd cez skutočný dekodér a adaptér (`test_update_stream_replay`: delta len zmenených zápasov, duplicitný push,
  pozastavenie, zoznam pred detailom bez falošnej straty, stratená správa, ukončený zápas), odmietnutie/timeout/
  reconnect (`test_hub_refused_timeout_stale_and_reconnect`), odmietnutý zápas bez ponuky
  (`test_hub_refused_event_without_offer`), protokol (`test_signalr_protocol`) a evidencia odberov
  (`test_hub_lost_state_and_subscription_bookkeeping`).
- Obnova po výpadku: `stale` po `max_age`, 401/403 trvalo `blocked` (HTTP aj WebSocket), `Result 3` nový token,
  `resync` nová snímka, spadnuté SignalR spojenie → zápasy hneď zo zoznamu a nové spojenie o 10 s –
  `test_unusable_states`, `test_client_protocol_and_http_post`, `test_hub_refused_timeout_stale_and_reconnect`.
- Falošné arbitráže: prehodené tímy, znamienko handicapu, 3- vs. 2-cestný víťaz, riadny čas vs. predĺženie,
  iná čiara, pozastavený kurz, LIVE vs. PRE-MATCH, starý kurz, polčas – `test_valid_arbitrage_and_false_positives`.
- Zhoda so starším zdrojom: 68 zápasov / 846 kľúčov zhodných s `surebet/providers/tipos.py`
  (`test_equivalence_with_legacy_source`).

## Neoverené predpoklady

- Stávka bez remízy (futbal) vracia vklad pri remíze – len legacy kód; overiť textom pravidiel na tikete
  alebo u podpory Tipos.
- Hokej „vrátane predĺženia a nájazdov“ = význam `totals`/`ah`/`h2h` ostatných zdrojov (z nájazdov len
  rozhodujúci gól, herný plán čl. 14 písm. g) – overiť porovnaním vyhodnotených tiketov.
- Server znesie LIVE zoznam každé 3 s, SignalR so všetkými LIVE zápasmi (~250 MB/h) a celú ponuku každé 3 min
  dlhodobo – overiť niekoľkohodinovým behom (`python -m surebet.ingestion serve`, sledovať `errors`/`blocked`
  a `hub` v `ingest_status.json`).
- Prečo server odber odmieta (`R: null`): overené pri zápasoch, ktoré web označuje „Udalosť už nie je aktívna“
  (zoznam ich ešte nesie); či `null` môže dostať aj aktívny zápas s ponukou, neznáme – taký ide so zoznamovými
  trhmi ako neúplný.
- Zrážky z výhry Tipos (vplyv na zisk) – neznáme, overiť podmienky účtu.
- Scanner so zberom Tipos reálne nájde a pošle upozornenie – neoverené (scanner s PulseScore kľúčom
  agent spúšťať nesmie); overiť na serveri po nasadení.

## Obmedzenia a zostávajúca práca

Integrácia je pripravená na skúšobnú prevádzku na serveri (`BOOKMAKERS=tipos`), nie je overená dlhým behom.

- Strop počtu odberov na spojenie nie je známy (~70 naraz bez plošného odmietnutia); pri raste LIVE ponuky
  sledovať `refused`/`timeouts` v `hub`.
- Nové kľúče scannera pre časté typy (2. polčas, tretiny, basketbal body/handicap, tenis gemy) vyžadujú
  zmenu `markets.py`/`semantics.py` a overenie u všetkých zdrojov.
- Po nasadení: `python -m surebet.ingestion status` (pre Tipos je kód 1 bežný – 3–4 trhy chýbajú aj v detaile
  stávkovky), skontrolovať `hub` (`up`, `refused`, `no_offer`, `lagging`),
  že `ext:tipos` (TIPOS_FEED) sa vypol a Tipos kurzy idú do upozornení.
- Všeobecná zmena mimo balíka: `surebet/ingestion/transport/http.py` dostal `PoliteHTTP.post()` (rovnaké
  správanie ako `get()`); pokrýva ju `test_client_protocol_and_http_post`.
