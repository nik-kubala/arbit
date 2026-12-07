# NikeSK – správa o overení integrácie

Dátum: 24. 11. 2026 · Adaptér: `surebet/bookmakers/nike/` · Kontrakt: `surebet-odds/1`
Kolo rozšírenia sémantiky: 26. 11. 2026 (offline, bez siete; čísla v tabuľke behov sú z tohto kola)

## Rozsah a vstupy

Zadané: prevádzkovať Niké v tejto vetve (`feat/remote-server-deployment`) cez existujúce CDP zberače
z main (`tools/bet365-cdp/nike.mjs` → `surebet/cdp_gateway`), s mapovaním a pravidlami z vetvy
`feat/nike-ingestion`. Použité vstupy: commitnuté súbory vetvy `feat/nike-ingestion`
(`mapping.py`, `prematch.py`, `tests_prematch.py`, `fixtures/prematch.json.gz` – HAR z 18. 11. 2026)
a rozhranie brány (`surebet/cdp_gateway/gateway.py`, formát položky `{url, host, body, data, captured_at, via}`).

Nič sa nesťahovalo z reálneho webu: žiadne požiadavky na nike.sk, žiadne cookies, žiadny PulseScore.
Všetky čísla pochádzajú zo záznamu alebo zo syntetických položiek v testoch.

## Spôsob objavovania

Autonómne, offline. Objavovanie protokolu: čítanie záznamu `fixtures/prematch.json.gz` (telo odpovedí
`boxes/search/portal` a `boxes/extended/sport-event-id`), existujúceho zberača `tools/bet365-cdp/nike.mjs`
a rozhrania brány. Browser-assisted výskum (otvorená karta, CDP) sa v tejto práci **nerobil** – nebolo
trafiku na nike.sk. Produkčná architektúra je browser-dependent podľa zadania tejto vetvy (Chrome + Xvfb +
CDP), takže „natívna“ aj „browser“ prevádzka sú posudzované oddelene (tabuľka nižšie).

Reálny beh tejto stávkovky v tejto práci: **žiadny**. Záznam z 18. 11. 2026 je jediný vstup.

**Kolo zberu (25. 11. 2026, offline).** Objavovanie katalógu a stránkovanie sa prepracovalo podľa dvoch
zdrojov, ktoré sa len čítali: archív kolegu
(`assets/scrapery-porovnavac-20261124/src/providers/browser/nike.js`: zoznam menu, `limit=100`,
kurzor `maxBoxOrder`, strop strán, `push.nike.sk` snímky) a vetva `feat/nike-ingestion`
(`git show`: `prematch.py` – katalóg z `init-data/portal`, pravidlá kurzora a `MAX_PAGES=50`; `push.py`,
`live.py` – WS protokol). Z archívu sa prevzali **len techniky získavania** (endpointy, telá, stránkovanie,
ukončenie), nie jeho model trhov ani heuristiky. Syntetické v testoch je len to, čo je tak označené:
strany zoznamu v `test-nike.mjs` (`page(...)`, `catOf(...)`) a dve strany v `test_incomplete_pass_no_removals`;
katalóg menu v `test_catalogue_declares_menus` a v `menuSlugs` je **reálny záznam**
(`fixtures/prematch.json.gz`, časť `catalogue`).

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `venv/bin/python -m surebet.tests` | Python 3.11.15 | `Všetky testy prešli ✅` (rc 0, 70,9 s). Prvý beh padol na `TypeError: '>' not supported between instances of 'NoneType' and 'int'` v `surebet/inspector/hub.py:669` (`ops_view`, cudzí súbor); poruchu opravil vlastník inšpektora a druhý beh prešiel |
| `python -m surebet.tests` (3.14) | 3.14 | NEPOUŽITÉ – `/opt/homebrew/bin/python3.14` nemá `requests`/`yaml`; do prostredia sa v tejto práci nič nedopĺňalo |
| `venv/bin/python -c "from surebet.ingestion import registry; …"` | Python 3.11.15 | `RemoteAdapter NikeSK live= False`, `families: Nike`, `replaced: ['ext:nike', 'pulsescore:nike-sk']` (rc 0) – registrácia a `replaces` sedia s `main.build_providers` |
| `node tools/bet365-cdp/test-nike.mjs` | Node 22.23.4 | `nike: všetky testy prešli ✅` (rc 0) – katalóg menu z init-data (32 koreňových menu z reálneho záznamu), záložný zoznam, rotácia okien, konce reťazcov `done`/`no-cursor`/`repeat`/`cap`, chyba = reťazec bez `end`, značky `pass`/`page`/`chains`/`end` len v uploade |
| `node tools/bet365-cdp/test-flush.mjs`, `test-plan.mjs`, `test-fortuna.mjs`, `test-doxx.mjs` | Node 22.23.4 | všetky OK (rc 0) – základná trieda sa zmenila, podtriedy (DOXXbet, Fortuna) a fronta uploadov sú bez zmeny správania |
| `venv/bin/python -m surebet.bookmakers.nike.tests_prematch` | Python 3.11.15 | `NikeSK prematch klient: OK – 26 testov` (rc 0) |
| `venv/bin/python -m surebet.bookmakers.nike.tests` | Python 3.11.15 | `Niké CDP: záznamy, plan, odmietnutia, čerstvosť a arbitráž cez bránu OK` (rc 0), 18 testov – pribudli `test_catalogue_declares_menus`, `test_pass_termination_and_diagnostics`, `test_incomplete_pass_no_removals`, `test_unknown_sport_collected`, `test_half_team_and_whole_line_rules_reach_engine`, `test_new_markets_pair_only_with_the_same_key`, `test_look_alike_period_side_and_sign_never_share_a_key`, `test_mutations_never_gain_semantics` |
| `venv/bin/python -m surebet.ingestion evidence nike` | Python 3.11.15 | tabuľka `prematch | 4 (0) | 1 | 2 | 178 | 54 | 575 (573) | 90 (18) | 4 / 87 / 196` (rc 0) |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_inspector.py nike --inspector .` | Python 3.11.15 | `OK: nike passes the Odds Inspector compatibility check (contract + inspector E2E, …)` (rc 0) |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py nike --inspector .` | Python 3.11.15 | viď `check_integration` beh nižšie: 3 chýbajúce dokumenty pred zápisom; po zápise OK (rc 0) |
| izolované demo (`README.md`) | – | NEPOUŽITÉ – vyžaduje Chrome a Node zberač; v tejto práci sa nespúšťal |

**Kolo 26. 11. 2026 – čo sa zmenilo (offline).** Doplnené pravidlá `374` (1X2 2. polčasu), `657`/`658`
(bez remízy po polčasoch), `508` (góly 2. polčasu), `4393`/`4396`/`4395`/`4397` (góly tímu po polčasoch)
a povolené celé čiary pri `totals`/`handicap`; sémantika sa už neodopiera podľa promo boxu
(`boxes[].special` = prezentácia), iba podľa poľa betu (`extras`). Dôkaz každého pravidla je v
`mapping.RULES` a v `COVERAGE.md` „Sémantika trhov“; nové testy `test_half_team_and_whole_line_rules_reach_engine`,
`test_new_markets_pair_only_with_the_same_key`, `test_look_alike_period_side_and_sign_never_share_a_key`,
`test_mutations_never_gain_semantics` (pozitív aj negatív pre každé pravidlo). Zmenil sa tým aj
`cdp_source._Detail.mark_special` (neskorší promo príznak už nezruší sémantiku ani nezahodí odvodený
dvojtip; `classified_bets` zanikol) – jediný zásah mimo `mapping.py`/testov, hlásený ako potenciálny
konflikt so Sol. `tools/bet365-cdp/*.mjs` ani `prematch.py` sa nemenili.

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEPOUŽITÉ | Táto vetva natívny adaptér neobsahuje (`live.py`/`push.py` sa sem nez transplantovali); natívna vetva `feat/nike-ingestion` je nezlúčený WIP s otvorenou otázkou §13.3 bod 5. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | Kód cesty je hotový a testovaný offline; reálny beh (Xvfb + Chrome + `tools/bet365-cdp/main.mjs` + brána + scanner) sa v tejto práci nespúšťal. Overiť: štart automatu, `GET /api/status` brány, rast `sites.nike.accepted`, export do arbitráže. |
| Offline implementačná správnosť | OVERENÉ | `surebet.bookmakers.nike.tests` (rc 0): záznamy, katalóg menu, prechod katalógom a odstraňovanie, plan, odmietnutia, čerstvosť, arbitráž cez `RemoteAdapter`; `node tools/bet365-cdp/test-nike.mjs` (rc 0): katalóg, rotácia okien, konce reťazcov; `check_inspector.py nike` (rc 0) – kontrakt aj E2E inšpektora. |
| Reálny PREMATCH zber | NEOVERENÉ | Záznam z 18. 11. 2026 dokazuje tvar odpovedí a mapovanie, nie živý zber; žiadne požiadavky na nike.sk v tejto práci. |
| Reálny LIVE zber | NEPOUŽITÉ | `INFO.live=False`; CDP zberač číta len PREMATCH endpointy; test overuje, že `bridge.export(..., live=True)` je prázdny. |
| Komplexné pokrytie dostupnej ponuky | NESPLNENÉ | `Coverage.complete=False` a `complete=True` len pri zhode `betCount`; zberač prechádza menu z katalógu stránky (32 koreňových v zázname, okno `ceil(rate)` = 5 menu za kolo), ale ponuka nebola porovnaná s nezávislým zdrojom a úplnosť jedného menu nie je dokázaná. Čísla: `COVERAGE.md`. |
| Zostávajúce neoverené správanie (živý zber, obnova po 403/429, úplnosť katalógu, riziko §13.3) | NEOVERENÉ | Offline testy obnovy (`resync` → snapshot, expirácia po 120 s) **nie sú** dôkazom reálnej obnovy; riziko vyrovnania je právne, nie technické – pozri `INTEGRATION.md`. |

## Kompatibilita s inšpektorom kurzov

`check_inspector.py nike --inspector .` → rc 0, posledný riadok:
`OK: nike passes the Odds Inspector compatibility check (contract + inspector E2E, /…/feat/remote-server-deployment)`.
Poznámky behu: `identity NikeSK family=Nike`; `live not supported (INFO.live=False) – the inspector shows no
live source`; `prematch: 4 fixtures, 178 markets (88 unclassified) lossless over /odds/v1`; `contract: no-op
delta empty, duplicate/out-of-order ignored, gap -> unusable -> snapshot, restart -> snapshot, suspended/
unusable excluded from arbitrage`; `burst: 40 rounds x 3 fixtures settled in 0.2 s`; `inspector E2E:
tab/family/sources/tree/event (95 markets, 38 unclassified) ok; price move, suspend, reopen, redefine, stale,
removal, unusable, burst, outage, collector restart, inspector restart with history, 0 outbound connections`.
(Poznámka k behu: prvý beh gate padol na `OSError: [Errno 48] Address already in use` – port 8791 držal
predošlý E2E beh; po uvoľnení portu prešiel `check_integration.py` na rc 0.)

Kontrolný zoznam `references/inspector.md` (15 bodov):

| # | Požiadavka | Stav a dôkaz |
|---|---|---|
| 1 | Karta sa objaví sama, `INFO.bookmaker` unikátne, `family` = spoločnosť | OVERENÉ – E2E `tab/family`; `INFO.bookmaker='NikeSK'`, `family='Nike'` |
| 2 | PREMATCH a LIVE ako oddelené zdroje; nepodporovaný režim hlásený, nie prázdny | OVERENÉ – `live=False` + `Coverage.gaps`; inšpektor vypíše `live not supported`, žiadny prázdny LIVE zdroj |
| 3 | Športy, súťaže, zápasy, trhy, výbery, kurzy, natívne ID, `extra` zachované | OVERENÉ – `lossless over /odds/v1`, E2E `tree/event` (27 trhov) |
| 4 | `Coverage` declared/pending/complete a `Health` na zdroj | OVERENÉ – `collect()` skladá `Coverage` s pending detailmi; testy kontrolujú `coverage` |
| 5 | Snapshot → delty → epochy/seq → resync | OVERENÉ – kontrakt (`gap -> unusable -> snapshot`, `restart -> snapshot`) + `test_freshness_stale_and_resync` |
| 6 | Zmena ceny s predošlou/novou hodnotou a časom, žiadna umelá zmena | OVERENÉ – `no-op delta empty`, E2E `price move` |
| 7 | Suspendácia, otvorenie, redefinícia, odstránenie, stagnácia ako vlastné stavy | OVERENÉ – E2E `suspend, reopen, redefine, stale, removal` |
| 8 | Stav hlásený zdrojom oddelený od odvodenej čerstvosti | OVERENÉ – E2E `stale vs suspended`; `confirmed_at`/`max_age` vs `Health` |
| 9 | Nezávislé stávkovky a viac zdrojov jednej rodiny oddelene, rodina nikdy proti sebe | OVERENÉ – E2E kontrolná stávkovka, `family='Nike'`; `replaces` nemení rodinu |
| 10 | Každý zozbieraný typ trhu zachovaný, neklasifikované s `note` | OVERENÉ – 178 trhov, 88 `unclassified` (+ 3 `engine_unsupported`) s dôvodom; `recorded_problems` prázdne |
| 11 | Trhy bez overenej sémantiky nikdy do arbitráže | OVERENÉ – kontrakt `key=null`; E2E `0` falošných kľúčov, `test_real_engine_through_remote_adapter` overuje PREMATCH-only export |
| 12 | Prúdy po stávkovkách a trvalá história (reštart zachová, cudzie nevymaže) | OVERENÉ – E2E `inspector restart with history` + kontrolná jazda |
| 13 | Inšpektor nespôsobí požiadavku na stávkovku | OVERENÉ – E2E proxy pasca `0 outbound connections`; adaptér na čítanie nič nesťahuje |
| 14 | Veľký objem, výpadky, reconnecty bez straty/výmyslu zmien | OVERENÉ – E2E `burst` 40 kôl × 3 zápasy, `outage`, `collector restart` |
| 15 | Táto tabuľka aj výstup skriptu sú vo `VERIFICATION.md` | OVERENÉ – tento dokument |

Režim, ktorý stávkovka v tejto ceste nemá: **LIVE** – nepodporovaný (`INFO.live=False`), inšpektor ho
zobrazí ako nepodporovaný zdroj, nie ako prázdny.

## Neoverené predpoklady

- **Živý zber cez CDP** – že Chrome na serveri naozaj vráti rovnaké JSON tvary ako záznam; overiť jedným
  behom `node tools/bet365-cdp/main.mjs` so `sites: ["nike"]` a porovnaním `Captures` s `nike.mjs`.
- **`menu` parametre** – že `/futbal`, `/tenis`, `/volejbal`, `/hokej` sú stabilné slugy a že `menu`
  v zoznamovej URL je vždy koreň športu. Dôkaz: 4 zápasy jedného menu v zázname.
- **`betCount`** – že naozaj znamená počet stávok v detaile (zhoda 92/92, 25/25, 24/24 v zázname je
  zhoda, nie dôkaz sémantiky). Overiť na zápase s viac ako jednou stránkou detailu.
- **Čerstvosť 120 s** – zvolená z natívnej vetvy pre ten istý NikeOne API; reálne oneskorenie zberača
  (CDP fetch + upload) nebolo zmerané.
- **Riziko §13.3 bod 5** – právny predpoklad, nie meranie: bez písomného potvrdenia Niké sa produkčná
  arbitráž nepredpokladá.
- **`nike_rps` 5/s a 30-min stop pri 403/429** – prevzaté z main, v tejto práci sa netestovalo.

## Obmedzenia a zostávajúca práca

**Integrácia nie je pripravená na ostrú prevádzku**: chýba reálny beh na serveri a úplnosť ponuky nie je
dokázaná. Ďalšie kroky:

1. Server: `CDP_INGEST_TOKEN=… python -m surebet.cdp_gateway serve --sites nike --port 8780 --state-dir …`,
   `SUREBET_NAME=prematch node tools/bet365-cdp/main.mjs`, potom `GET /api/status` – očakávať rast
   `sites.nike.accepted` a `source.fixtures > 0`.
2. `BOOKMAKERS=nike INGEST_REMOTE=nike=http://127.0.0.1:8780 python -m surebet.main` a kontrola
   `python -m surebet.ingestion status`.
3. Zmerať obnovu detailu naživo (koľko zápasov stihne 120 s) a správanie pri 403/429.
4. Rozšíriť menu v `nike.mjs` (chýba `/basketbal`, `/hadzana`, `/stolny-tenis`, esporty) alebo zdôvodniť,
   prečo nie – zmena patrí do `tools/bet365-cdp/nike.mjs` (vlastník `Automat`).
5. Doriešiť §13.3 bod 5 písomne s Niké pred zapnutím arbitráže.

## Rozšírenie PREMATCH podľa herného plánu z 1. 12. 2026

Implementácia mení iba kontraktové mapovanie Niké v Gateway. Automat, Scanner a Inspector
nevyžadujú novú revíziu. Natívny zber, čerstvosť a pravidlá identity sa nemenia.
Nové typy a dôvody odložených rodín sú v [ledgeri](CLASSIFICATION-LEDGER-317.md).

| Overenie | Výsledok |
|---|---|
| `python -m surebet.tests` (3.11.15 / 3.14.10) | oba behy OK |
| `python -m surebet.bookmakers.nike.tests` + `node --test tools/bet365-cdp/test-nike.mjs` | OK; fixtures šiestich športov, scope a orientácia, nezmenený futbal |
| `check_integration.py nike --inspector .` | kontrakt a Inspector E2E OK |
| Lokálne natívne uploady cez HTTP Gateway → `RemoteAdapter` a Inspector `Hub` | 12 zápasov, 91 kontraktových trhov, 76 klasifikovaných; oba odberatele dostali rovnakých 11 exportovateľných zápasov s rovnakou identitou, cenou a čerstvosťou |
| Oddelené demo bez Telegramu | 1 zápas, 0 tipov, 0 správ |

Rovnaké zachytené PREMATCH vstupy (žiadne dodatočné požiadavky stávkovkám):
49 093 natívnych trhov, 117 609 výberov a 1 049 zápasov Niké pred aj po.
Natívna klasifikácia 10 466 → 20 800; exportovateľné zápasy Niké 246 → 840.
Diagnostický prekryv rovnakých kľúčov a čiar na spárovaných udalostiach: Fortuna
1 684 → 3 247; SYNOTtip 1 338 → 2 147; Stake 433 → 539. Nejde o schválené
vyrovnanie. V tomto vstupe bolo 0 diagnostických a 0 overených tipov s Niké pred aj po.

Lokálny replay prevádzkového profilu (päť prechodov): p50 výpočtu arbitráže Scannera
0,551 → 0,578 s; Inspector výpočet a validácia 1,923 → 1,908 s. Široký rozptyl
exportu a párovania; nejde o produkčný benchmark ani o dôkaz nulového dopadu.

## Čerstvosť PREMATCH – december 2026

Základ produkčnej revízie: `94223a52ead0` (Gateway) a `d92968c29c8e` (automat). Vetva
`feat/nike-prematch-freshness` nemení mapovanie, 120 s TTL ani overovanie identity a vyrovnania.

Regresie overujú, že bez natívneho `hasMoreBets: false`, súvislých strán a platných odkazov na
stávky nemožno odstrániť zápas. Presun štartu sa odblokuje až po aktuálnom úplnom detaile s
rovnakou natívnou identitou. Starší capture, neúplný detail ani iní účastníci túto podmienku
nespĺňajú. Rozpis detailov sa riadi skutočným potvrdením jednotlivých trhov, nie zmenou ceny.

Replay produkčnej snímky (1 454 kandidátov, pevný tok 0,86 detailu/s, rovnaké odpovede a 120 s TTL):

| Priemer po zahriatí | 45 min, pred → po | 3 h, pred → po |
|---|---:|---:|
| Natívne čerstvé trhy | 6 703 → 30 346 | 6 836 → 31 433 |
| Čerstvé trhy použiteľné podľa mosta | 2 566 → 4 806 | 2 628 → 4 938 |
| Z nich štart do 6 h | 133 → 1 390 | 94 → 1 034 |

Replay predpokladá úspešný detail s rovnakou sadou trhov. Nevypovedá o skutočných cenách,
overených pároch ani o pokrytí celého webu. Zámerná výmena: pri 3 h replay klesol medián obnovy
kandidátov z 1 633 na 106 s, ale p95 rozpisu pozadia narástol z 1 688 na 7 517 s. Podiel na pozadí
je garantovaný pre požiadavky pri fungujúcom zbere, nie pre úspešné potvrdenia napriek výpadkom.

## Wave 1 – `feat/nike-v2-acquisition` (5. 12. 2026, offline)

Základ: Wave 0 `5b377907e7624d69e6031f7f9f26220c5308bc7f` · Worktree: `/tmp/surebet-ws-nike` · Žiadne živé požiadavky na `www.nike.sk` ani zmeny na produkcii.

### Spustené overenia (Wave 1)

| Príkaz | Interpret | Výsledok |
|---|---|---|
| `node tools/bet365-cdp/test-nike.mjs` | Node 22.23.4 | `nike: všetky testy prešli ✅` (rc 0) — vrátane 7 nových Wave 1 testov (pool, pacing, multi-menu/no-date + fallback, `singleOk`, incomplete backoff, `age/goal` + overlap, `verifyFixture` + `attachVerifyPoller`) |
| `node tools/bet365-cdp/test-{shared-contracts,adaptive-rate,plan,flush,doxx,fortuna}.mjs` | Node 22.23.4 | všetky 6 sád OK (rc 0) — nulová regresia na podtriedach `doxx`/`fortuna` a Wave 0 kontraktoch |
| `uv run --no-project --python 3.11 --with-requirements requirements.txt python -B -m surebet.bookmakers.nike.tests && ... ingestion.tests_shared_contracts && ... surebet.tests` | Python 3.11 | `Niké CDP: všetky regresie a Wave 1 v2 testy prešli ✅`, `ingestion.tests_shared_contracts: OK`, `Všetky testy prešli ✅` (rc 0, 107,2 s) |
| `uv run --no-project --python 3.14 --with-requirements requirements.txt python -B -m surebet.bookmakers.nike.tests && ... ingestion.tests_shared_contracts && ... surebet.tests` | Python 3.14 | `Niké CDP: všetky regresie a Wave 1 v2 testy prešli ✅`, `ingestion.tests_shared_contracts: OK`, `Všetky testy prešli ✅` (rc 0, 101,7 s) |
| `venv/bin/python -B .omp/skills/bookmaker-integration/scripts/check_integration.py nike --inspector .` | Python 3.15 (venv) | `OK: surebet/bookmakers/nike passes the integration gate` (rc 0, `evidence rows: 1, stale: 0`, Inspector E2E OK) |
| `node .../nike-v2-20261205/benchmark.mjs` | Node 22.23.4 | rc 0 (77,9 s) — uložené v `/Users/nkubala/Projekty/surebet-scanner-evidence/nike-v2-20261205/benchmark-results.json` a `BENCHMARK.md` |

### Zhrnutie offline benchmarku (baseline `5b37790` → Wave 1 `feat/nike-v2-acquisition`)

- **Zoznamy (`boxes/search/portal`, 30 športov, 3 plné prechody):** `114 → 28` požiadaviek na ustálený plný prechod (**-75,4 %**; režim `date` ostáva identických `114`).
- **Súbežnosť (reálny čas, RTT ~220 ms, `AdaptiveRate`):** pri 8 req/s `4,44 → 7,08 req/s` (+59,5 %, `maxInflight=3`); pri 20 req/s `4,46 → 16,22 req/s` (+263,7 %, `maxInflight=5`), limit neprekročený.
- **3 h replay (`replay-input.json`, rovnaký rozpočet 7,95 req/s):**
  - Pri 120 s TTL: čerstvé vhodné trhy `23 798 → 29 329` (**67,1 % → 82,7 %**, expirované `-47,5 %`), `<1h: 71,9 → 100 %`, `1–6h: 84,3 → 99,0 %`, `6–24h: 59,7 → 94,6 %`, vek p95 `844,6 → 140,0 s` (-83 %), `first` sloty `1 377 → 30`.
  - Pri 300 s TTL (jednotná politika): `26 326 (74,3 %) → 35 429 (99,96 %, 15 expirovaných)`.
  - S `plan.overlap` (300 spárovaných zápasov): overlap čerstvosť **100 %** aj pri 120 s TTL (interval p50 `105,5 s`).
  - Model 20 req/s: **100 %** čerstvých vhodných trhov na všetkých horizontoch aj pri 120 s TTL (vek p95 `92,6 s`, cyklus `76,5 s`, modelový prenos `801,6 MB/h` wire / `12,98 GB/h` decoded).
- **Zostáva pred nasadením (mimo Wave 1):** napojenie `CR-1` (`main.mjs:360` `attachVerifyPoller`), centrálna aktivácia 300 s TTL, postupné overenie CPU PSI na `proxmox2` pred zvýšením stropu na 20 req/s, reálny beh proti `www.nike.sk` po schválení integrácie.

## 7. 12. – životný cyklus, generácia a meranie času

Základ pred úpravou: automat `d2cc86902435`, Gateway `035327a59e4b`. Zdieľané meranie transportu
pochádza zo Stake; `adaptive-rate.mjs` nemá zmenu Niké. V produkčnom okne 338,9 s pred nasadením
kandidáta bolo 253 úspechov (240 detailových požiadaviek a 13 objavovacích), 0 chýb a 0,747 pož./s.
Histogram času do hlavičiek mal p50/p95 25/100 ms; čakanie na povolenie bolo na oboch percentiloch
v poslednom koši 20 000 ms. Vek trhov, čas do hlavičiek ani počet jedinečných udalostí nie sú tá istá metrika.

Lokálny `python -m surebet.cdp_gateway.e2e --sites nike --keep` (Python 3.11, skutočný Chrome, server na
loopbacku): vynútená dočasná odpoveď 503 zachovala totožný target a generáciu 1, počas pauzy neprišla
žiadna požiadavka. Zber sa obnovil na pôvodnej karte. Po zatvorení jej targetu vznikla generácia 2,
Inspector zaznamenal príjem a Scanner exportoval 4 zápasy. Po 403 odišlo 0 ďalších požiadaviek.
Test overuje rozlíšenie pauzy od straty relácie; nemeria hodinovú dostupnosť ani produkčný prírastok čerstvosti.

`python -B -m surebet.tests` prešiel na 3.11 aj 3.14; po sprísnení kontroly poškodeného čísla generácie
na oboch prešiel aj celý `surebet.cdp_gateway.tests`. Prešli Node sady `test-nike`, `test-doxx`,
`test-fortuna`, `test-plan`, `test-shared-contracts` a `test-flush`, integračná kontrola Niké s Inspectorom
a izolované demo (1 udalosť, 1 predbežný tip s referenčnou stávkovkou, 0 správ).

Lokálny HTTP experiment: rovnakých 14 rôznych detailov, rovnaké 25 ms oneskorenie odpovede a rozpočet
0,75/s. Aktívni pracovníci 8 → 1, p95 čakania na povolenie 10 650 → 1 308 ms, tempo 0,749/s v oboch
verziách. Vo výbere 60 detailov zo zmrazených produkčných údajov bez signálu prekrytia sa podiel
blízkych udalostí nezmenil (43 do 6 h). Žiadny z týchto testov nedokazuje počet čerstvých trhov po nasadení.
