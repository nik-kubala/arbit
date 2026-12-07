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
| `check_inspector.py tipos --root <feat/tipos-ingestion> --inspector <feat/odds-inspector-history @ 5077ff8>` (skill `feat/bookmaker-skill-inspector @ b1595c2`), 18. 11. 2026 | 3.11.15, offline | `OK: tipos passes the Odds Inspector compatibility check (contract + inspector E2E, …)`, 0 |
| `check_integration.py tipos --root … --inspector …` (rovnaký skill), 18. 11. 2026 | 3.11.15 | pred doplnením sekcie `MIGRATION PENDING`, 2 (evidence 13 riadkov, stale 0, inspector OK); po doplnení `OK: surebet/bookmakers/tipos passes the integration gate …`, 0 |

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

## Kompatibilita s inšpektorom kurzov

Príkaz (18. 11. 2026, Python 3.11.15, offline, bez prevádzky k Tipos): `python .omp/skills/bookmaker-integration/scripts/check_inspector.py tipos --root <feat/tipos-ingestion> --inspector <feat/odds-inspector-history @ 5077ff8>` zo skillu `feat/bookmaker-skill-inspector @ b1595c2`. Výsledok: návrat 0. Poznámky skriptu:

```
note: identity Tipos family=Tipos
note: prematch: 155 fixtures, 10730 markets (9396 unclassified) lossless over /odds/v1
note: live: 66 fixtures, 421 markets (283 unclassified) lossless over /odds/v1
note: contract: no-op delta empty, duplicate/out-of-order ignored, gap -> unusable -> snapshot, restart -> snapshot, suspended/unusable excluded from arbitrage
note: burst: 40 rounds x 213 fixtures settled in 1.6 s
note: inspector E2E: tab/family/sources/tree/event (552 markets, 492 unclassified) ok; price move, suspend, reopen, redefine, stale, removal, unusable, burst, outage, collector restart, inspector restart with history, 0 outbound connections
```

Časy záznamov skript posunul na „teraz“ a ceny menil deterministicky: dokazuje kompatibilitu kontraktu a inšpektora, nie správnosť ani aktuálnosť kurzov Tipos. Skutočný zber Tipos v tomto inšpektore (`feat/odds-inspector-history`) zatiaľ spustený nebol; živé behy 17. 11. sú v tabuľke vyššie.

| # | Požiadavka | Stav a dôkaz |
|---|---|---|
| 1 | Karta sa objaví sama; `INFO.bookmaker` jedinečný, `INFO.family` = spoločnosť | overené: E2E tab + family (`Tipos`/`Tipos`) |
| 2 | PREMATCH a LIVE ako samostatné zdroje; nepodporovaný/blokovaný režim hlásený | overené: oba zdroje v E2E; `blocked`/`stale`/vypnutý LIVE cez `Health` (`test_unusable_states`) |
| 3 | Športy, súťaže, zápasy, trhy, výbery, ceny, natívne ID, `extra`, `url` iba zo zdroja | overené: kontrakt bezstratovo (počty vyššie) + E2E strom/detail; športy z katalógu (`test_sports_come_from_catalogue`) |
| 4 | Pokrytie deklarované/čakajúce/úplné a `Health` po zdrojoch | overené: `test_coverage_reports_declared_pending_and_gaps` |
| 5 | Snímka → delty → epocha/seq → resync | overené: kontrakt + E2E výpadok/reštart; `test_snapshot_delta_removal_resync`, `test_update_stream_replay` |
| 6 | Pohyb ceny s predchádzajúcou/aktuálnou hodnotou a časom; bez umelej zmeny | overené offline: no-op delta prázdna, duplicitný push (`test_update_stream_replay`) + E2E price move |
| 7 | Pozastavenie, znovuotvorenie, redefinícia, odstránenie, staroba ako samostatné stavy | overené E2E; natívne pozastavenie a ukončený zápas v `test_update_stream_replay`, odmietnutý zápas bez ponuky (`test_hub_refused_event_without_offer`) |
| 8 | Stav hlásený zdrojom oddelený od odvodenej čerstvosti | overené: E2E stale vs. suspended/unusable |
| 9 | Nezávislé stávkovky a technické zdroje jednej rodiny oddelené | overené: E2E kontrolná stávkovka v tom istom exporte; rodina `Tipos` |
| 10 | Každý zozbieraný typ trhu zachovaný, neklasifikované s `note` | overené: kontrakt bezstratovo vrátane 9 679 neklasifikovaných + `test_recorded_is_valid_and_keeps_everything` |
| 11 | Trhy bez overeného vyhodnotenia nejdú do arbitráže | overené: kontrola mostu + E2E `key=null`; `test_valid_arbitrage_and_false_positives` |
| 12 | Samostatné pruhy a trvalá história | overené: E2E reštart inšpektora s históriou + pruh kontrolnej stávkovky |
| 13 | Inšpektor nespôsobí žiadnu požiadavku na stávkovku | overené: E2E 0 odchádzajúcich spojení; `refresh` adaptéra volá iba scanner (`_verify_ingest`), `surebet/inspector` nie |
| 14 | Veľký objem, prerušenia, reconnect bez stratených/vymyslených zmien | overené offline: burst 40 × 213 zápasov za 1,6 s + E2E burst/outage, `test_hub_refused_timeout_stale_and_reconnect`; dlhodobý beh neoverený |
| 15 | Táto tabuľka a výstup skriptu sú vo VERIFICATION.md | overené po doplnení: `check_integration.py tipos --inspector …` |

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

## Doplnenie 26. 11. 2026 – ďalšie klasifikované trhy (offline, bez siete)

Overené iba na zaznamenaných odpovediach z 17. 11. 2026 (`fixtures/`), žiadna požiadavka na Tipos,
žiadny živý beh. Nové pravidlá: hokej 430/431/438/439/441/442 (tímové góly v tretine), basketbal 194/195
(body tímu v 1. štvrtine) a 497 (rozdiel 1. štvrtiny), tenis 170/171 (gemy hráča) a 350 (počet setov),
futbal a hádzaná 46 („1. polčas / zápas“). Dôkazy a čísla v `COVERAGE.md` „Sémantika trhov“.

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `python -m surebet.bookmakers.tipos.tests` | 3.11 | `Tipos adaptér: OK – 24 testov`, 0 |
| `python -m surebet.bookmakers.tipos.tests` | 3.14 | `Tipos adaptér: OK – 24 testov`, 0 |
| `python -m surebet.ingestion evidence tipos` | 3.11 | tabuľka 13 záznamov, 0; 6 615 trhov so sémantikou (+231) a 17 764 kurzov do arbitráže (+700) oproti 17. 11. 2026 |
| `python .omp/skills/bookmaker-integration/scripts/check_integration.py tipos` | 3.11 | `OK: surebet/bookmakers/tipos passes the integration gate`, 0 (`evidence rows: 13, stale: 0`) |

Nové testy: `test_period_team_totals_and_htft` (pozitívne kľúče všetkých nových pravidiel a negatívne
prípady: meno druhého tímu pri type domácich, jednosmerný počet, polčasový vs. štvrtinový názov, presný
počet setov, neznámy token kombinácie, basketbalové „1. polčas / zápas“) a rozšírenie
`test_valid_arbitrage_and_false_positives` (tímové góly v tretine sa spárujú len s tou istou tretinou
a stranou). `test_semantics_rules` naďalej vyžaduje reálny trh pre každé pravidlo v `mapping.RULES`.

## Prevádzkový incident 30. 11. 2026 – API presmerované na stránku mimo prevádzky (proxmox2)

Symptóm: od 12:28:44 `categories: invalid_json 200` každé 3–6 min, PRE-MATCH nepoužiteľný, 0 zápasov.
Proces (`53342a8`) bežal od 28. 11. 20:13 bez reštartu a 40 h nemal jedinú `invalid_json` – nejde
o regresiu repozitára ani nasadenia.

| Krok | Dôkaz |
|---|---|
| Popis tela 200, ktoré nie je JSON (`b0a07ea`, `072c9a4`, `http.body_hint`) | `text/html; charset=UTF-8`, gzip, `presmerovanie 302 302 -> blog.etipos.sk/odstavka-pracujeme-na-vylepseniach/`, titulok „Pracujeme na vylepšeniach - blog.etipos.sk“; `requests` presmerovanie nasledoval (POST → GET), každý pokus = 3 požiadavky a ~141 KB HTML |
| 4 GET zo servera so súhlasom používateľa (1 req/s, bez cookies) | `www.etipos.sk` → 302 `moj.etipos.sk` (200, eTIPOS beží); `tipkurz.etipos.sk/` aj `tipkurzm.etipos.sk/` → 302 `https://offline.etipos.sk` |
| Kontrola používateľa | v rovnakom čase mobil so slovenskou SIM otvoril kurzy na `tipkurzm.etipos.sk` |

Záver: brána prístupu viazaná na IP/sieť servera, nie celoplošná údržba. Dôvod zaradenia nepoznáme
(hypotéza: ~0,6–0,8 GB/h nekomprimovaných odpovedí).

Oprava (`4a48870`, `ba4c5a2`): Tipos `PoliteHTTP(redirects=False)`; 3xx je brána prístupu → `blocked`,
terminálny stav a `ACCESS-STOP` s cieľom presmerovania, nový proces bez požiadavky (fail closed). Produkcia:
`ba4c5a230d56` cez `surebet-server-tipos.service.d/95-tipos-invalid-json-release.conf` od 20:15:36; 20:21:37
`Trvalý STOP: HTTP 302 presmerovanie -> offline.etipos.sk`, odvtedy 1 požiadavka celkom (stav 1. 12. 00:20).
Obnova: človek overí prístup zo servera (napr. s Tipos), zmaže `/var/lib/surebet-server/tipos/ACCESS-STOP`
a reštartuje `surebet-server-tipos`. Proxy, VPN ani iná IP sa nepoužívajú.

| Príkaz | Interpret | Výsledok |
|---|---|---|
| `python -m surebet.bookmakers.tipos.tests` | 3.15 (venv) | `Tipos adaptér: OK – 31 testov`, 0 (`test_client_protocol_and_http_post`: 302 → blocked, bez druhej požiadavky, marker prežije reštart) |
| `python -m surebet.ingestion.tests` | 3.15 (venv) | `OK – 42 scenárov offline`, 0 |
| `python -m surebet.tests` (integračná vetva `release/tipos-fortuna-20261130` @ `5e41968`) | 3.11 aj 3.14 (`uv run`) | `Všetky testy prešli ✅`, 0; aj serverové testy pri `surebet-release stage` |
| `check_integration.py tipos` | 3.15 (venv) | `OK: surebet/bookmakers/tipos passes the integration gate`, evidence 13 / stale 0, inspector OK |

## Doplnenie 5. 12. 2026 – Wave 1 offline overenie (`feat/tipos-v2-offline`)

Základ: schválený Wave 0 commit `5b377907e7624d69e6031f7f9f26220c5308bc7f` (`feat/shared-core-contracts`), pracovný strom `/tmp/surebet-ws-tipos`.
Všetky testy a benchmarky bežali **výhradne offline** (0 požiadaviek na Tipos, blokovaný `socket.connect` v hlavnom behu, `ACCESS-STOP` a produkčné servery nedotknuté).

| Príkaz | Interpret | Výsledok |
|---|---|---|
| `python -m surebet.bookmakers.tipos.tests` (s blokovaným `socket.connect`) | 3.15 (venv) | `Tipos adaptér: OK – 37 testov`, 0 |
| `python -m surebet.bookmakers.tipos.tests` | 3.11 (`uv run`) | `Tipos adaptér: OK – 37 testov`, 0 |
| `python -m surebet.bookmakers.tipos.tests` | 3.14 (`uv run`) | `Tipos adaptér: OK – 37 testov`, 0 |
| `python -m surebet.ingestion.tests_shared_contracts` | 3.11 / 3.14 / 3.15 | `ingestion.tests_shared_contracts: OK – 11 konformančných scenárov offline`, 0 |
| `python -m surebet.tests` | 3.15 (venv) | `Všetky testy prešli ✅`, 0 |
| `check_integration.py tipos` | 3.15 (venv) | `OK: surebet/bookmakers/tipos passes the integration gate` (evidence 13 / stale 0), 0 |
| `python -m surebet.main --demo --once` (izolovaný `/tmp`, bez Telegramu) | 3.15 (venv) | exit 0, `state.json` 4 068 B |

Nové offline testy Wave 1 (6 testovacích funkcií, 31 → 37 testov):
- `test_wave1_dynamic_fast_layer_and_per_market_timestamps` – dynamické `GameIds`, aditívny merge bez obnovy iných trhov, ochrana proti oneskoreným odpovediam, anti-starvation úplnej vrstvy.
- `test_wave1_pagination_server_capped_and_large_page` – `PAGE=200` aj serverom orezané odpovede (`len(rows) < page`), posun `skip` o `len(rows)`, konzistentné `UnpaginatedEventCount`.
- `test_wave1_expanded_classification_and_settlement_safeguards` – 4 nové pravidlá (`57`, `755`, `756`, `692`), negatívne prípady (basketbal `319`, `46`, tenis `12`), automatický vstup do `classified_game_ids()`.
- `test_wave1_srl_exclusion_and_withdrawal` – reálne SRL zápasy z `live_1.json.gz` → `srl_excluded`, ochrana ligy `1. SRL` a e-športov, stiahnutie predtým uloženého SRL zápasu.
- `test_wave1_shared_contracts_ttl_overlap_refresh_access_stop_proxy_deeplink_review` – C2 (300 s TTL), C3 (overlap/capacity), C4 (`refresh` + okamžitý fail-closed `ACCESS-STOP` s 0 volaniami), C8 (proxy fail-closed s 0 volaniami), C10 (zoskupená review evidencia), C13 (deep-link + validácia URL).
- `test_wave1_compression_readiness_and_game_info_dropped` – `Accept-Encoding`, vypustené `Game.Info` pri zachovaní 4 941/4 941 trhov v `events_28`, prísny `OfferItemState` (`closed`/`suspended` s číselným kurzom).

Podrobné porovnávacie merania pred/po (`5b37790` vs. Wave 1), 1-hodinové simulácie tempa/čerstvosti/prenosu a plán budúceho autorizovaného nasadenia sú uložené v `/Users/nkubala/Projekty/surebet docs/Tipos/README.md` a `BENCHMARKS.md`.

## Latencia na minimálnom tempe a cielený refresh (7. 12. 2026)

Na minime Tipos PREMATCH ponechá po celom pomalom, ale úspešnom okne tempo aj meranie p95 bez ďalšej päťminútovej pauzy. Nad minimom ostáva pôvodná brzda; chyby, prístupové obmedzenia a už uložené pauzy majú prednosť. Samostatné základne pre `events` a `categories` by vyžadovali dostatok vzoriek oboch operácií; táto oprava ich nezavádza.

Cielený refresh číta `SourceView.usable` a `SourceView.state`; cenu z nepoužiteľného prúdu nepoužije. Pri nedostupnom zdroji vráti `source_unavailable` pred kontaktovaním zdroja.
