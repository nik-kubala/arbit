# Synottip – správa o overení integrácie

Dátum: 2026-11-24 · Adaptér: `surebet/bookmakers/synottip/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

Synottip (sport.synottip.sk) – CDP prematch cesta na vetve `feat/remote-server-deployment`.
Vstupy: natívna vetva `feat/synottip-ingestion` (`mapping.py` celé, fixture
`prematch_ext_3925289` – Bodo Glimt – LASK Linz z HAR 17. 11. 2026, pravidlová časť testov) a
zberač `tools/bet365-cdp/tipos.mjs` (`SITES.synottip`, `TiposCollector`, `tiposLoop`
v `main.mjs` synottip standalone via `sites`). LIVE/Hub vetva sa nepreberá (pozri Prečo táto
stratégia v INTEGRATION.md).

## Spôsob objavovania

S pomocou používateľa (história ветve a HAR záznamy) – žiadny nový výskum voči reálnej stránke.
Žiadny síťový ruch do SynotTipu v tejto práci (offline).

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `venv/bin/python -m surebet.bookmakers.synottip.tests` | 3.11 (2026-11-26) | `Synottip adaptér: OK – 19 testov` |
| `python -m surebet.bookmakers.synottip.tests` (venv 3.14 v `review/other-scrapers`) | 3.14 (2026-11-27) | `Synottip adaptér: OK – 21 testov` – nové: `test_cdp_source_page_without_declared_count_never_removes` (stránka bez `UnpaginatedEventCount` dávku neuzatvára a nič neodstraňuje; explicitná 0 naopak odstráni) a `test_cdp_source_mixed_pass_needs_count_on_closing_page` (počet na prvej strane, kratšia uzatváracia stránka bez neho – nič sa neodstraňuje). Pred opravou oba padajú: dávka bez poľa 3 zmazala zápasy 102/103, ktoré v nej neboli; zmiešaná dávka zmazala 104. |
| `pageEvents`/`eventCount` (tipos.mjs) na **reálnych** záznamoch `tipos/fixtures/events_{28,31,2,41,54}` | node 22 + 3.14 | 20 zápasov v stránke Top 20 a deklarované počty 543/182/193/57/85 sedia s `api.walk`/`decode` na bajt – JS a Python sa zhodujú na postupe `Skip` (predtým overené len na syntetických bajtoch) |
| `venv/bin/python -m surebet.tests` | 3.11 | `Všetky testy prešli ✅`, návrat 0 (25. 11. 2026) |
| `venv314/bin/python -m surebet.tests` | 3.14 | `Všetky testy prešli ✅`, návrat 0 (25. 11. 2026) |
| `venv/bin/python -m surebet.ingestion evidence synottip` | 3.11 (2026-11-26) | 1 záznam, `100 (21)` trhov so sémantikou, 331 kurzov do arbitráže |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py synottip --inspector .` | 3.11 (2026-11-25, po stránkovaní) | `OK: surebet/bookmakers/synottip passes the integration gate`, návrat 0 |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_inspector.py synottip --inspector .` | 3.11 | OK |
| `node --check tools/bet365-cdp/tipos.mjs && node tools/bet365-cdp/test-tipos.mjs` | Node 22 (2026-11-25) | `tipos: všetky testy prešli ✅` (vrátane stránkovania SynotTipu a `pageEvents`) |
| `node tools/bet365-cdp/test-e2e-tipos.mjs` | Chrome for Testing 149 (2026-11-25) | `tipos e2e: prešlo ✅ (požiadaviek na stránku 11, z toho odmietnutých 3, načítaní stránky 2, trvanie 36 s)` – spustené z dočasnej kópie mimo repo (skript hľadá len linuxové cesty k Chrome), `SITES=tipos`: požiadavky Tiposu nezmenené (`Top 1000`, `Skip 0`, telo na server `{CategoryID}`) |
| `venv/bin/python -m surebet.cdp_gateway.e2e --sites synottip` | automat `tipos.mjs` (`SITES.synottip`, Chrome for Testing) → brána → Inspector → scanner, mock na localhost (2026-11-25, po stránkovaní) | `E2E OK – mock, brána aj zberače spolu fungujú (offline)`: 4 uploady (1 stránka na šport, záznam má 20 zápasov < Top 500), 80 zápasov, 39 684 výberov s cenou, Inspector `ingesting` (68 eligible), scanner 68 udalostí (12 bez účastníkov), 403 test `denied` |
| izolované demo (`README.md`) | 3.11 | návrat 0 – demo nepoužíva Synottip; nič neodoslalo |
| `node tools/bet365-cdp/test-tipos.mjs` (všetky `test-*.mjs` + `test.mjs`) | Node 22 (2026-11-29, `fix/synottip-session-401` 7e7c2c4e) | `tipos: všetky testy prešli ✅` – nové testy SynotTip 401: ojedinelá 401 overenej relácie sa preskočí (bez zákazu, bez načítania, tempo bez zmeny), úspech nuluje počítadlo, tretia 401 po sebe obnoví reláciu, odmietnutá obnovená relácia aj 6 obnov/h = terminálny stop, 403/407/429/challenge terminálne aj po ojedinelej 401; Tipos 401 ostáva terminálne |
| `venv/bin/python -m surebet.cdp_gateway.e2e --sites synottip` | mock (2026-11-29) | `E2E OK`, 403 test `denied`, `hits_after_denial` 0 |
| `python -m surebet.tests` | 3.11 (13948492) a 3.14 (7e7c2c4e), 2026-11-29 | `Všetky testy prešli ✅`; `surebet-release stage` na proxmox2 tiež `Všetky testy prešli ✅` |
| `venv/bin/python -m surebet.bookmakers.synottip.tests` | 3.14 (2026-11-29, po pridaní katalógových testov) | `Synottip adaptér: OK – 34 testov` |
| `node tools/bet365-cdp/test-tipos.mjs` | Node 22 (2026-11-29) | `tipos: všetky testy prešli ✅` – nový test „401 v strede stránkovanej dávky“ (brána dostane len prvú stránku, fail closed; ďalšia dávka nový pass) |
| `node tools/bet365-cdp/test-*.mjs` | Node 22 (2026-11-29) | všetky súbory exit 0 |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py synottip` | 3.14 (2026-11-29) | `OK: surebet/bookmakers/synottip passes the integration gate` |
| `python -m surebet.tests` | 3.11 (2026-11-30) | `Všetky testy prešli ✅` (86,5 s) |
| `venv/bin/python -m surebet.cdp_gateway.e2e --sites synottip` | mock (2026-11-30) | `E2E OK`, 403 test `denied`, `hits_after_denial` 0 (93 požiadaviek na mock) |

## Produkčné overenie 29. 11. 2026 (HTTP 401, proxmox2)

Pasívny CDP pozorovateľ karty (druhý klient, `Network.enable`, bez vlastných požiadaviek; kľúče ani cookies sa
nezapisovali) a log automatu. Príčina a riešenie: INTEGRATION.md „HTTP 401 = ojedinelé odmietnutie“.

| Okno | Výsledok |
|---|---|
| 19:04:57–19:21:28 (pôvodný kód) | 864 požiadaviek bez chyby, potom jedna 401 → `auth_required` v bráne. Natívne `GetWebHomeData` (19:04:51) a `getServerTime` (19:06:03) dostali 401 s tým istým kľúčom; kľúč platil (natívne `Result` 1) ešte o 20:02–20:05, stránka sa medzitým nenačítala. |
| 20:16–20:54 (13948492: obnova pri každej 401) | obnova 20:17:32 → nový `GetLiveInitData` 200 `Result` 1 → zber pokračoval o 13 s; spolu 3 obnovy za 25 min a natívny `getServerTime` 401 2 z 55 → zbytočné načítania, limit 6/h by sa vyčerpal |
| 20:54–21:16 (7e7c2c4e) | 930 požiadaviek, 3 ojedinelé 401 (vždy 1/2, nikdy dve po sebe), 0 načítaní stránky, 0 zákazov; 401 z oboch backendov (`nsw` 1 aj 2). Inspector: 1 153 zápasov, 24 805 trhov, 51 781 výberov, 8 športov / 200 súťaží, 24 693 trhov s vekom < 30 s, 1 122 eligible; scanner sťahuje 1 122 zápasov Synottipu. Úspešnosť 99,3 %, 0,73 požiadavky/s pri strope 0,75 (uložený stav z 401 o 19:21). |

Neoverené naživo: terminálny stop po odmietnutej obnovenej relácii a po 6 obnovách/h (len offline testy).

## Produkčné overenie 29. 11. 2026 (úplnosť ponuky, proxmox2)

Sonda: 12 vlastných požiadaviek v karte zberača (5 s od seba, tá istá relácia, celkové tempo pod 1/s), odpovede
v `surebet-scanner-evidence/synottip-coverage-20261129/probe1`. Zoznam s `GameIds = GAME_IDS ∪ AvailableGames`:
každý z 923 zápasov (8 športov, futbal prvých 500 zo 781) mal presne `DetailCount` trhov; detail
`GetWebStandardEventExt` štyroch zápasov (futbal, hokej, tenis, basketbal) mal tú istú množinu trhov aj výberov.
Katalóg športov: pasívne zachytená natívna odpoveď `GetWebStandardCategories` (`cats/`), 27 športov s podkategóriami
(s LIVE); vlastný katalóg bez LIVE vrátil 24. Nasadené: automat a brána na `f549143` (inspector, scanner ostávajú
na `c5cc0ed`), merané 21:57–22:08.

| Metrika | Pred (7e7c2c4e, 21:32) | Po (f549143, 22:05) |
|---|---|---|
| Športy / súťaže / zápasy | 8 / 198 / 1 126 | 24 / 274 / 1 365 |
| Trhy / výbery | 24 745 / 51 660 | 99 918 / 370 532 |
| Žiadané z ponúkaných typov (`AvailableGames`) | ~28 z 357 (8 športov) | 450 z 450 (24 športov) + hlavné typy |
| Úplné / neúplné zápasy (Inspector) | 0 / 1 126 | 1 351 / 14 (overená vzorka: začatý zápas, ktorý zoznam už nevracia; ostatné 13 nekontrolované jednotlivo) |
| Úplné dávky zoznamov (7 min) | futbal sa neukončoval | 255 / 255 |
| Obnova každého športu | ~12 s (odhad: 9 požiadaviek pri 0,73/s) | 44,5 s p50, max 46,6 s (27 požiadaviek) |
| Trhy podľa veku < 30 / < 120 / < 600 s / vypršané | 24 629 / 0 / 5 / 113 (111 ≥ 600 s) | 51 088 / 48 781 / 49 / 22 |
| Požiadavky, chyby | 0,73/s | 0,63/s, 1 ojedinelá 401 preskočená (obnova relácie 0) |
| CPU brány / pamäť | 38,4 % / 364 MiB | 30,8 % / 851 MiB |
| CPU / pamäť inspector, scanner | 83 % / 1 307 MiB, 98 % / 1 883 MiB | 86 % / 1 636 MiB, 98 % / 2 086 MiB |
| CPU automat, prehliadač | 5,0 %, 99 % | 7,1 %, 83 % |
| Cyklus scannera p50 / p95 | 3,24 / 4,54 s | 3,68 / 5,14 s |

CPU je podiel jedného jadra za 300 s (pred) a 420 s (po) z `CPUUsageNSec` služieb. Detail zápasu sa nežiada
(požiadavky na zápas by pri 1 365 zápasoch a 0,75/s trvali 30 min na jeden obeh).

Druhé okno na `59889c1` (brána; automat bez zmeny), 22:17:30–22:28: 1 368 zápasov / 276 súťaží / 98 767 trhov /
368 334 výberov, Inspector úplné 1 357 / neúplné 11 (99,2 %), trhy podľa veku 91 123 / 7 641 / 3 / 0, vypršané 3;
obnova športu p50 55,4 s, max 110,9 s; 23 z 24 športov 11/11 úplných dávok, futbal 10/12. Regulátor tempa
dvakrát pribrzdil pre latenciu (p95 5 000 ms; 0,75 → 0,56 → 0,42/s), úspešnosť 99,8 %. CPU (600 s): brána 24,6 %
/ 833 MiB, inspector 85,7 % / 1 659 MiB, scanner 98,2 % / 2 168 MiB, automat 5,6 % / 124 MiB, prehliadač 72,3 % /
1 289 MiB. Cyklus scannera p50 3,68 s, p95 5,07 s.

## Produkčné overenie 30. 11. 2026 (stránka 100, E-športy, proxmox2)

Do 00:37 regulátor tempa uviazol na podlahe 0,25/s: siedmy raz za sebou brzdil pre latenciu (p95 okna 5 000 ms),
lebo prvé dve stránky futbalu po 200 zápasoch trvali 2,6–3,6 s (7,3/6,7 MB, pasívne CDP Network) a tvorili > 5 %
požiadaviek okna. Obeh všetkých 24 športov trval ~110 s (pasívne CDP: prvá stránka futbalu 00:19:12, 00:21:03,
00:22:53). Nasadené `c6c4d6f` (automat + brána, 00:37:19): stránka 100 zápasov, `E-športy` → `esports`.
Prvá stránka futbalu má stále TTFB 1,4–2,2 s (výpočet celej kategórie na serveri, nezávislý od `Top`); ďalšie
stránky 0,2–0,9 s. Regulátor potom dvakrát rástol (`healthy_recovery` 0,25 → 0,29 → 0,33/s, 00:52 a 01:07).

| Metrika (01:13–01:23, 600 s) | Hodnota |
|---|---|
| Športy / súťaže / zápasy (scanner športy) | 24 / 268 / 1 339 (8: soccer, icehockey, tennis, basketball, handball, volleyball, tabletennis, esports) |
| Trhy / výbery | 94 728 / 355 528 |
| Úplné / neúplné zápasy (Inspector) | 1 326 / 11 (99,2 %) |
| Úplné dávky zoznamov | 152 / 152 (futbal 6/6, 8 strán) |
| Obnova každého športu | p50 95,3 s, max 98,4 s pri 0,29–0,33 požiadavky/s |
| Vek trhov v bráne (`confirmed_at`, 01:24) | < 30 s 39 049 · < 120 s 55 614 · ≥ 360 s 65 (držané trhy 2 zápasov) |
| CPU / pamäť (600 s do 01:07) | automat 4,9 % / 124 MiB, prehliadač 73,8 % / 1 237 MiB, brána 21,4 % / 619 MiB, inspector 85,7 % / 1 505 MiB, scanner 98,8 % / 2 194 MiB |

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NESPLNENÉ | Natívna vetva skončila denied – prevádzka ide CDP cestou, nie natívne (INTEGRATION.md „Prečo táto stratégia“). |
| Browser-dependent prevádzková pripravenosť | OVERENÉ (PREMATCH) | Produkcia proxmox2 29. 11. 2026: automat → brána → Inspector → scanner (sekcia Produkčné overenie). |
| Offline implementačná správnosť | OVERENÉ | `tests.py` 29 testov (okrem pôvodných: úplnosť zápasu zo zoznamu podľa `DetailCount` a odstránenie stiahnutého trhu, bežiaca dávka po úplnej nehlási neúplné pokrytie) + `test-tipos.mjs` (GameIds = GAME_IDS ∪ AvailableGames ∪ hlavné typy, katalóg športov, stav cez nové načítanie stránky) + gate evidence + mock E2E (s katalógom). Stránky zoznamu v testoch sú SYNTETICKÉ (telo zápasu z reálneho záznamu, obal a počty vymyslené). |
| Reálny PREMATCH zber | OVERENÉ | Produkcia 29. 11. 2026 22:05: 24 športov, 1 365 zápasov, 99 918 trhov, 370 532 výberov; detaily vypnuté (nepotrebné). |
| Reálny LIVE zber | NESPLNENÉ | LIVE sa vedome nezbiera (`info.live=False`) – pre CDP cestu neponúkaný; natívny LIVE hub zostáva na vetve. |
| Komplexné pokrytie dostupnej ponuky | OVERENÉ (PREMATCH, okamih merania) | Všetkých 24 športov katalógu bez LIVE, 450/450 ponúkaných typov trhov, 255/255 úplných dávok za 7 min, 1 351 z 1 365 zápasov s počtom trhov = `DetailCount`; 14 neúplných (vzorka: začatý zápas). Platí pre katalóg a filter ponuky stránky – typ trhu, ktorý stávkovka nehlási ani v `AvailableGames`, ani v `DetailCount`, by sa nezistil. |
| Zostávajúce neoverené správanie | NEOVERENÉ | Správanie pri 401/403/429/challenge naživo (terminálny zákaz zatiaľ len offline); obnova relácie po 401 je z kódu odstránená (5. 12. 2026). |

## Kompatibilita s inšpektorom kurzov

`check_inspector.py synottip --inspector W`: OK (kontrakt + inspector E2E) – PREMATCH zdroj
`prematch` s `ensure`-schválanými trhmi (h2h, totals, handicap, 1h), bez LIVE.
`check_integration.py synottip --inspector W` taktiež prechádza (contract + inspector E2E).

## Neoverené predpoklady

- Tempo bez blokovania stránkou nad 1 req/s – neoverené; kľúč z vlastnej prevádzky stránky je overený naživo (29. 11. 2026).
- `UnpaginatedEventCount` sedí s počtom zápasov v dávke (255/255 úplných dávok 29. 11. 2026) – ostáva hornou hranicou.
- Stránka 100 zápasov futbalu so všetkými typmi je pod stropom 16 MB odpovede (merané: 200 zápasov = 7,3 MB, 500 = 16,5 MB).
- `max_age = 360 s` postačuje: obnova každého športu 45–98 s podľa tempa regulátora (0,33–0,56/s).

## Obmedzenia a zostávajúca práca

PREMATCH zber je v prevádzke a úplnosť ponuky je zmeraná. Obmedzenia: obnova každého športu je viazaná na tempo
regulátora (95 s pri 0,33/s, 55 s pri 0,56/s); prvá stránka futbalu (TTFB 1,4–2,2 s) môže p95 okna opäť posunúť nad
latenčnú brzdu, takže rast tempa nie je zaručený. Prvá dávka nového športu je neúplná; 16 športov bez kľúča
scannera ide do kontraktu bez športu scannera a nové typy trhov sú bez `Semantics`. 11 zápasov (Americký futbal,
Box) má typy trhov, ktoré šport neohlasuje v `AvailableGames`. LIVE sa nezbiera.

## F2 – P1 a offline overenie (1. 12. 2026)

Dve schválené požiadavky v rovnakej anonymnej relácii: futbal `CategoryID=28`, 163 rovnakých
`GameIds`, `Top=100`, `Skip=0`, bez filtra a s oknom 1. 12. 17:19:45.872 UTC až 2. 12. v rovnakom čase.
Obe HTTP 200 / `Result=1`, bez kompresie a bez opakovania.

| Prvá stránka | Bez dátumov | S `From/To` |
|---|---:|---:|
| `UnpaginatedEventCount` | 884 | 188 |
| Zápasy v okne / mimo | 22 / 78 | 100 / 0 |
| Trhy / výbery | 10 403 / 41 039 | 9 016 / 34 865 |
| Bajty odpovede | 2 862 648 | 2 394 213 |
| Čas požiadavky (ms) | 3 606 | 691 |

Všetkých 22 spoločných zápasov malo rovnaké časy začiatku, počty aj typy trhov; `DetailCount`
sedel pri 100/100 zápasoch oboch stránok. Rozdiel 468 435 B (16,36 %) platí len pre túto dvojicu
prvých stránok, nie celý zber. P1 nepreukazuje filtrované viacstránkové kolo, 72-hodinové hranice
na serveri ani ďalšie športy.

Offline prešli `node --check tools/bet365-cdp/tipos.mjs`, `node tools/bet365-cdp/test-tipos.mjs`,
`python -m surebet.tests` a izolované demo na Pythone 3.11 a 3.14 a integračná brána
`check_integration.py synottip --inspector .`. Lokálny smoke prepojil Node zberač, HTTP ingest,
`/api/ingest-wanted`, `/odds/v1/changes` a scanner bridge: plné → filtrované → plné kolo
(2 + 2 + 2 strany). Brána potvrdila iba plné kolá. Filter pridal zápas a preniesol
pozastavenie trhu bez odstránenia zápasu. Úplné kolo odstránilo chýbajúci zápas. Pri 361 s
bez potvrdenia zostal vzdialený zápas v natívnom kontrakte, ale jeho staré kurzy už
neboli exportovateľné cez scanner bridge.

Offline model všetkých športov (899 odpovedí, 829,8 MB): −29,1 % objemu pri zachovaní 37 962
z 38 119 pozorovaných cenových prechodov. Pri vzdialených zápasoch sa p50/p95/p99 obnovy mení
z 49/52/92 s na 97/135/142 s. Model vynecháva každé druhé pozorovanie vzdialeného zápasu;
nepredpovedá objem futbalového pilotu ani vplyv zmenenej latencie na regulátor.

Rozšírenie na všetky kategórie má dve nezávislé poistky: zberač overuje duplicity, rozsah UTC,
stránkovanie a časovú rezervu, brána navyše rozsah trhov, `DetailCount` a očakávané zápasy.
`full_pass` a `filtered_pass` v pláne patria presne jednej kategórii a jednému kolu. Filtrované
stránky sa zverejnia atomicky až po uzavretí dôkazu; nemenia deklarované pokrytie.
`test-tipos.mjs` – alternácia pre 28/31/2/5/43 v rámci jedného kolektora, HTTP 400 → per-category
sticky fallback bez stopu, neoverená kategória bez opt-in ostáva plná; `tests.py` –
`test_filtered_pages_all_categories_independent_and_full_pass_per_category` (28+31 nezávisle, filtre
neodstraňuje, `full_pass` len po plnom kole). Pasívne full captures z `cdp/run1/bodies` (899 správnych
odpovedí, 1040 s) pokrývajú 26 kategórií s dátumami pri 100 % zápasov a 0 bezdátumových (viď analýza
`bg_3`); to dokazuje, že dátumový stĺpec existuje v zozname, nie že server filter rešpektuje.
P1 dôkaz pre 24-hodinové okno existuje len pre futbal 28. Žiadne ďalšie športy si dnes nemôžu tvrdiť
kompatibilitu; ich overenie prebehne len substitúciou bežných slotov po schválení (žiadne nové sondy).
Prvý pilot má merať celé kolá pre každú povolenú kategóriu: počty strán a unikátnych zápasov, zhodu
s plným kolom a `DetailCount`, bajty/h, čerstvosť, TTL expirácie, odstránenia a tempo. Pri odmietnutí
platia pôvodné STOP pravidlá; pri nezhode rozsahu alebo zhoršení čerstvosti vypnúť filter (prázdny
`synottip_f2_sports` + reštart automatu), nie zvyšovať TTL ani limity.

Overenie rozšírenia: plná offline sada na Python 3.11 a 3.14, integračná brána a izolované
demo (1 zápas, 0 správ), Node regresie vrátane viac kategórií a localhost CDP → Gateway →
Inspector/Scanner (124 exportovateľných zápasov, 0 upstream požiadaviek po mock 403).
Samostatný localhost HTTP smoke: plné kolo s dvoma zápasmi; dve filtrované stránky zvýšili
počet na tri až po druhej stránke a nezmenili čas mimo okna; ďalšie plné kolo vzdialený
zápas odstránilo. Samostatný Chrome test Tipos padá na rovnakom asserte „žiadne iné
adresy“ aj na produkčnom základe `6776d710485e`; zmena F2 ho nemení.

## Wave 2B – pasívny vstup a spoločný kontrakt (5. 12. 2026)

Na štyroch uložených detailoch zo štyroch športov brána prijala 4/4 odpovedí. Po `pump()` vrátil `OddsStore` 4 zápasy, 223 trhov a 556 výberov. Z toho istého statusu prešiel súhrn Inspectora do SQLite (13 návrhov klasifikácie) a do exportu XLSX. Piaty, starší futbalový detail overuje ďalších 194 trhov a 754 výberov. Počty patria nahrávkam, nie dnešnej ponuke.

Na `proxmox2` boli pri kontrole v aktívnej konfigurácii iba stránky Niké. Stav SYNOTtipu: `silent`, `accepted=0`, `last_accept_at=null`, bez počítadiel prenosu. Preto neuvádzame odhad pokrytia, expirácie, req/s, GB/h, spotreby procesu ani úspešnosti revalidácie. Žiadny dopyt na stávkovku ani skúška náhradnej trasy.

### Regresia kadencie F2: ktorých zápasov sa týkala

`python -m surebet.bookmakers.synottip.cadence_audit CAPTURE_DIRECTORY` číta iba lokálny záznam. Na 899 odpovediach `synottip-bandwidth-20261201/cdp/run1` výpočet reprodukoval historické p95 intervalu medzi pozorovaniami zápasu:

| Horizont pri prvom pozorovaní | Zápasy | Plné kolá | Model F2 |
|---|---:|---:|---:|
| <24 h | 748 | 52,39 s | 52,39 s |
| 1–3 dni | 428 | 52,52 s | 52,52 s |
| ≥3 dni | 800 | 52,39 s | 135,03 s |

Príčinou je definícia pôvodného modelu: vo vzdialenej skupine počíta rozdiel dvoch intervalov namiesto jedného, vrátane už dlhších medzier. Nie je to dôkaz vyčerpaného regulátora. Zo vzdialených zápasov bolo 527 futbalových, 64 šípok a 54 boxu. Aspoň raz sa na nich objavilo 203 natívnych typov: 19 na 554 zápasoch, 20 a 21 na 527, 25 na 502. Skript vypíše aj presné natívne ID. Prítomnosť typu na zápase nedokazuje rovnaký interval každej čiary ani zmenu ceny. Tieto percentily **nie sú vekom trhu** v čase použitia.

Štyri uložené `Ext` odpovede cielia presne jeden `EventID`. Base64 pole `ReturnValue` má 2 840–15 120 B, t. j. 2 130–11 339 B samotného protobuf, nie účtovaný prenos HTTP. Medián lokálneho CPU pre kopírovanie dekódovanej obálky, dekódovanie protobuf a mapovanie bol na štyroch detailoch 0,15–0,91 ms (25 opakovaní, Python 3.11). Nejde o latenciu servera. `GameIds` v zozname filtruje **typy trhov**, nie zápasy. V týchto detailoch nie je filter trhu ani výberu.

### Rovnaký vstup a rozpočet: A/B/C (offline)

Prvé úplne dostránkované kolo každej z 26 kategórií bolo zmrazené. Každý variant dostal **2 100 slotov za 2 100 s** (1 req/s), zahrievanie 300 s, potom vzorku veku každých 5 s. Zápasy po štarte sa neobnovujú. Model nepredstiera nové historické ceny: simuluje okamžitú odpoveď a opätovné potvrdenie trhov statickej ponuky. B strieda úplné a 72-hodinové kolo len pre 22 kategórií bez zamietnutej projekcie v uloženom validačnom reporte; nejde o emulátor produkčnej latencie, chýb ani regulátora. C má každý piaty slot dostupný na detail; inak pokračuje v plnom kole. Do výberu vstupuje len časovo platná potvrdená identita s kompatibilnou rodinou a klasifikovaným trhom. O poradí rozhoduje spoločný plánovač podľa veku, cieľového intervalu a kandidáta. Nepoužívame nový matcher.

S časom tohto záznamu nemáme zosúladený historický `surebet-overlap/1`. **Osem prioritných ID je hypotetická záťaž** v spoločnom formáte. `--overlap FILE` umožní použiť skutočnú uloženú snímku. Údaje z 29. novembra neprehlasujeme za dôkaz identity 1. decembra. Počas A/B/C neboli požiadavky od arbitrážnych kandidátov, aby bol rozpočet porovnateľný; obsluha kandidátov sa testuje samostatne.

| Metrika | A: plné | B: F2 | C: plné + detail |
|---|---:|---:|---:|
| Pridelenie slotov | 2 100 plných | 1 285 plných + 815 filtrovaných | 1 683 plných + 417 detailov |
| Vek všetkých trhov p50/90/95/99 (s) | 19/34/36/37 | 24/57/64/69 | 24/43/45/47 |
| Vek prioritných p50/90/95/99 (s) | 19/34/36/37 | 25/59/65/69 | 15/38/43/47 |
| Vek neprioritných p95 (s) | 36 | 64 | 45 |
| Vek klasifikovaných p95 (s) | 36 | 65 | 45 |
| Interval všetkých trhov p50/90/95 (s) | 38/38/38 | 38/71/71 | 47/48/48 |
| Odhad MB/h (desiatkové) | 3 384 | 2 579 | 2 733 |
| CPU simulácie po načítaní (s) | 0,37 | 0,35 | 0,34 |

| Horizont | A: p95 vek / interval (s) | B | C |
|---|---:|---:|---:|
| <24 h | 36 / 38 | 34 / 38 | 45 / 48 |
| 1–3 dni | 36 / 38 | 33 / 38 | 45 / 48 |
| ≥3 dni | 36 / 38 | 67 / 71 | 45 / 48 |

Všetky tri stratégie dosiahli tú istú zaznamenanú ponuku: 1 957 zápasov, 136 191 trhov, 496 931 výberov, 51 680 trhov so sémantikou. Pri 42 zápasoch počet trhov nebol potvrdený zhodou s `DetailCount`; úplnosť celého webu netvrdíme. Klasifikovaný trh nie je automaticky publikovateľná arbitráž. Po zahriatí 0 % pozorovaní trhu po TTL 300 s vo všetkých troch modeloch. Najmenej 44 kompletných kôl každej kategórie pri C. Prenos filtrovaných strán a detailov je odhad (podiel veľkosti udalostí), nie zachytené bajty týchto hypotetických odpovedí. Peak RSS celého replayu na macOS 331 MiB, nie spotreba zberača v produkcii.

**Rozhodnutie:** C znižuje prioritný p95 oproti F2 (65 → 43 s) aj vzdialený interval, ale za vyšší prenos; oproti A je prioritný p95 horší (36 → 43 s) a oproti F2 sú blízke zápasy pomalšie. Nepovýšiť C na predvolenú stratégiu; chýba overený prekryv z tej istej epochy, dynamická ponuka a doba obsluhy na povolenom vstupe. Žiadne nasadenie.

Reprodukcia: `python -m surebet.bookmakers.synottip.budget_replay "$RUN" --validated "$EVIDENCE/f2-retained-category-check.json"`, kde `EVIDENCE` je adresár `synottip-bandwidth-20261201` a `RUN="$EVIDENCE/cdp/run1"`.

**C4 (iba offline).** `node tools/bet365-cdp/synottip-replay-slots.mjs` vygeneruje sloty cez spoločný AdaptiveRate s virtuálnymi hodinami. `python -m surebet.bookmakers.synottip.revalidation_replay --slots-file SLOTS.json` spotrebuje tie isté sloty; nevytvára druhý regulátor. Rezerva v demonštračnom scenári je 50 %, nevyužitá časť je k dispozícii druhej vrstve. Z 30 slotov bolo 21 pre pozadie, 1 pre detail a 8 bez práce. Dvaja čakatelia na trh `478806894` zdieľali jeden detail: čerstvé pozorovanie potvrdilo výber dlhšiemu po 2,667 s, krátky skončil po 1,200 s bez potvrdenia. Toto nie je prepočet ani potvrdenie viacnohej arbitráže. Aktívny transport nie je zapojený a produkčná C4 ostáva pasívna. Na skutočný cutover treba povolený dátový vstup, časovo zosúladené signály prekryvu a overenie celého prepočtu Scannerom.

Samostatný offline test posiela požiadavku z `ArbRevalidator` do replayu a nechá Inspector znovu načítať všetky tri výbery 1X2. Pri kurzoch 3,30 / 3 / 3 potvrdil +3,125 %, pri 2,40 / 3 / 3 zamietol −7,692 %. ID pochádzajú zo záznamu, druhá stávkovka a ceny sú simulované. Test odhalil aj neexistujúce volanie politiky pri prepočte zo záznamu bez objektu `Surebet`; používa sa existujúci `high_profit_threshold_pct`.

## Aktívna C4 v zberači a terminálna 401 (5. 12. 2026, vetva `fix/six-synot-verify`, iba offline)

Zmena prístupovej politiky: HTTP 401 je pre Synottip terminálny zákaz rovnako ako 403/407/429/overovacia
stránka – bez preskočenia, obnovy relácie, nového načítania stránky či opakovania (rozhodnutie prevádzky).
Predchádzajúca výnimka (`on401`/`renew`/`SKIP_401`/`renewals`/`fresh401`) je z `tipos.mjs` odstránená;
vypršanie anonymnej relácie pri bežnej odpovedi (`Result != 1`) nie je prístupové odmietnutie a správanie
sa nemení. Sekcia „HTTP 401 = ojedinelé odmietnutie“ vyššie a produkčné merania z 29.–30. 11. 2026 ostávajú
v dokumente ako história merania, nie ako aktuálne pravidlo.

Aktívna cielená revalidácia: zberač obsluhuje položky `GET /api/ingest-verify` cez zdieľaný
`createVerifyPoller` (plan.mjs); detail zápasu ide cez ten istý regulátor a sériový rozpočet ako bežný
zber (dedup letu podľa `EventID`), výsledok na `POST /api/ingest-verify-result`. Bez zverejnených položiek
brány (hardcoded pasívny režim) a bez `api` z `main.mjs` je poller nečinný – nasadenie je gateway-first.

| Príkaz | Interpret | Výsledok |
|---|---|---|
| `node --check tools/bet365-cdp/tipos.mjs && node tools/bet365-cdp/test-tipos.mjs` | Node 22 (2026-12-05) | `tipos: všetky testy prešli ✅` – nové: verify happy path cez poller (by_site položka → detail → upload → `ok: true`), `missing_markets`/`mismatched_fixture`/`invalid_request`/`timeout`/`fetch_failed` vetvy, `fresh_enough` bez novej požiadavky a `force_fresh` znova, dedup letu detailu (2 čakatelia = 1 upstream + 1 upload), odstup verify požiadaviek drží limiter 1/s, blokovaný zdroj nepoluje ani nežiada, `stat.requests` počíta vlastné požiadavky a force_fresh odstup drží regulátor; terminálna 401: prvá 401 overenej relácie = trvalý zákaz bez obnovy, 401 pred prvou odpoveďou rovnako, 401 v strede stránkovanej dávky preruší dávku a nič sa nežiada, staré kľúče `renewals`/`fresh401` sa ignorujú |
| `detailContents` na bajtovo reálnych záznamoch `fixtures/probe_ext_*` a `prematch_ext_3925289` | Node 22 (offline, bez siete) | presné natívne `Event.Id` (3925289/3906268/3966550/3990278/3993929) a počty trhov/výberov: 194/754, 74/202, 72/185, 65/141, 12/28 |
| `node tools/bet365-cdp/test-plan.mjs` · `test-shared-contracts.mjs` | Node 22 (2026-12-05) | `test-plan.mjs: OK` · `OK – všetky JS Wave 0 konformančné testy prešli` |

Neoverené naživo (žiadny sieťový ruch v tejto práci): obsluha reálnych verify položiek brány end-to-end,
správanie terminálnej 401 v produkcii a vplyv verify detailov na čerstvosť pozadia. Integračné predpoklady
mimo tohto balíka sú zapísané v INTEGRATION.md „Revalidácia (C4)“.

Doplnenie follow-up (bez siete): krytie verify je striktne per-trh – žiadaný výber musí patriť žiadanému
trhu (`selectionsByMarket` v `detailContents`, negatívny krížový test trh 111/výber z 222), poškodený
alebo cudzí detail ruší predchádzajúce čerstvé potvrdenie, `captured_at` je čas prijatia pred frontou
uploadu, cache posledných detailov je ohraničená (128, LRU) a protobuf sa parzuje raz na skutočnú prácu
dedupu. Capture detailu je v upload fronte hotový ešte pred `POST /api/ingest-verify-result` (regresia
poradia). `networkPaced`: sieťový permit karty drží tempo, kolektor potom vlastné pace() nevolá a učenie
z výsledkov beží; `stat.requests` sa počíta rovnako ako nike/stake/tipsport (po wrong-host kontrole).
`goal(i, id)` akceleruje wanted detaily kanonickým overlap faktorom brány (verified-only multiplier);
kým overlap.mjs v tejto vetve nemá `overlapFactor`, je neutrálne ×1.
