# TipsportSK – správa o overení integrácie

## Optimalizácia `2afa641` – 7. 12. 2026 večer, proxmox2

Vydanie `2afa64174d95bb2ed8be264cd9ac73dc34308d5e`, vetva `feat/market-confirmations`. Scanner → Inspector → brána → `automat@prematch` sa reštartovali postupne 20:44–20:46. Guard, prehliadač, Fortuna a Tipos si ponechali PID. Stake mal platné rozhodnutie operátora `disabled`, SYNOTtip `auth_required`: žiadny grant ani obnovovací príkaz na živom stave. Aktívny príjem preukázaný pre Fortuna, Niké, Tipos a Tipsport, nie pre všetkých šesť. Neskoršia výmena čitateľov na `81b9738` (21:56–21:57) mení identitu futbalových klubov s lomkou a nie je súčasťou nasledujúceho porovnania.

**Zápis stavu zdrojov.** Integračný test s reálnym CLI a oddelenou kópiou stavu v privátnom mount namespace: `df4ed90` vybral `290a769` namiesto bežiaceho `2afa641` a vymazal neznáme pole. Nainštalovaný `70e3848` na tom istom teste zvýšil iba testovaciu generáciu Tipsport 18 → 19; všetky ostatné polia zostali rovnaké. Zápis kópie obsahujúcej novšiu sekciu `claims` starým runtime bol odmietnutý bez zmeny súboru. SHA-256 živého `sites.json` pred a po výmene aj skúške zhodný; živé generácie `synottip: 1`, `stake: 1`. Tento test ani výmena CLI nereštartovali žiadnu službu.

**Cena distribúcie.** Dve okná po 180,5 s na reálnej bráne, pred nasadením a 21:39–21:42 po ňom. MB sú desiatkové; ide o dekódovanú odpoveď `/odds/v1/changes` pre jedného čitateľa, nie o prenos od stávkovky.

| Tipsport alebo služba | Pred | Po |
|---|---:|---:|
| MB/min na čitateľa | 98,76 | 11,58 |
| Celé zápasy/min | 1 465 | 515 |
| Trhy v celých zápasoch/min | 55 647 | 7 808 |
| Celé zápasy iba kvôli potvrdeniu/min | 1 197 | 0 |
| Samostatné potvrdenia trhu/min | 0 | 21 476 |
| Brána: CPU (% jedného jadra) / pamäť jednotky | 29,7 / 530 MiB | 28,8 / 608 MiB |
| Scanner: CPU / pamäť | 99,8 / 4 272 MiB | 99,8 / 2 534 MiB |
| Inspector: CPU / pamäť | 90,9 / 5 269 MiB | 89,4 / 1 898 MiB |

Prenos klesol o **88,3 %**. Veľký pokles CPU z týchto produkčných okien nevyplýva: počet trhov v snímke Tipsportu bol 45 391 → 36 254, súbežný prenos Niké 8,27 → 38,61 MB/min a čitatelia sa reštartovali. Kontrolovaný benchmark s rovnakou prácou (1 400 zápasov, 42 trhov na zápas, dvaja čitatelia) dal 141,3 → 8,7 MB/min a CPU brány 9,3 → 3,5 % jedného jadra. To je offline porovnanie, nie druhý odhad produkčnej úspory.

**Zber a čerstvosť.** O 21:40 mala relácia vek 3 224 s; v2 52/52, v3 pohľady 712/712, detaily 1 064/1 066 (dve 404). Žiadna 401, 403, 429, výzva ani timeout. V poslednom 523-sekundovom okne skutočne 0,591 req/s. Uložený strop 0,563 narástol na 0,592 bez resetu; nová brzda 0,9× sa v tomto okne nemala aktivovať. Pohľad priniesol priemerne 782 otvorených buniek na požiadavku (pred úpravou 595); detail 111 (predtým 125). Brána 1 421 zápasov, 36 708 trhov, 100 355 výberov, 0 konfliktov identity. Inspector 1 420 / 36 542 / 99 746, bez odmietnutia. Scanner v päťminútovej vzorke 799–930 zápasov s ponukou Tipsportu.

| Otvorené trhy otvorených zápasov | p50 pred → po (s) | p95 pred → po (s) | Do 300 s pred → po |
|---|---:|---:|---:|
| Všetky | 221 → 314 | 2 293 → 2 826 | 52,5 → 49,5 % |
| Klasifikované | 82 → 137 | 2 263 → 2 612 | 68,5 → 60,9 % |
| Neklasifikované | 247 → 361 | 2 293 → 2 837 | 51,4 → 48,7 % |
| Pohľad v3 | 103 → 66 | 134 → 182 | 99,9 → 99,3 % |
| Detail v3 | 1 072 → 1 209 | 2 431 → 2 962 | 17,7 → 25,1 % |
| Klasifikované s označením detail v3 | 984 → 495 | 2 401 → 2 797 | 19,2 → 43,2 % |
| Začiatok za 3–12 h (všetky trhy) | 1 809 → 286 | 2 247 → 809 | 13,3 → 50,6 % |

Do **30 s** bolo 28,3 → 45,2 % klasifikovaných trhov. Nejde o zlepšenie celej ponuky: oproti prvému meraniu priberal export detailné trhy a triedenie podľa `extra.partial_source` vidí kanál pri poslednom plnom prenose, nie nevyhnutne pri poslednej trojici. „Detail v3“ nepreukazuje, že trh nemôže prísť pohľadom. Samostatný výpočet produkčným `bridge.export` nad aktuálnou snímkou o 21:47 dal 933 udalostí, 1 305 skutočne exportovateľných trhov a 3 626 cien: vek p50 12,5 s, p95 86,4 s, do 15 s 938 trhov, do 30 s 943. Vyradených 947 zastaraných trhov. Kohorta s overenou identitou bola prázdna – jej percentily nemajú hodnotu.

**Kontrola po naplnení exportu, 23:27.** V 1 487 zápasoch bolo 53 656 otvorených trhov otvorených zápasov. Zo všetkých bolo do 300 s 31,2 % (p50/p95 1 532/5 869 s); z 3 310 klasifikovaných 49,8 %, ale do 30 s 45,9 %. Pri horizonte 3–12 h bolo do 300 s už len 17,9 %: prvých 50,6 % nevystihuje ustálený zber. Pri poslednom plnom prenose označenom ako pohľad v3 bolo do 300 s 98,4 % trhov, pri detaile 24,8 %. Trvalé zlepšenie čerstvosti celej ponuky sa nepotvrdilo. `ws5-cohorts-warm.json` je snímka z brány, bez dopytu na stávkovku.

**Identita.** V audite 1 157 zápasov Tipsportu nemalo externú kotvu. Aspoň jedného kandidáta malo 804. Pri 501 sa kotvy aspoň dvoch *iných* stávkoviek zhodli, pri 0 si odporovali. To nie je nezávislý štítok pre Tipsport. Pri skóre ≥ 0,8, odstupe ≥ 0,15 a časovej odchýlke ≤ 60 s kontrola medzi knihami s kotvami dala Niké–Fortuna 749 TP / 0 FP, Niké–Tipos 694 / 0, Fortuna–Tipos 688 / 0; recall 90,8 %, 86,9 %, 88,1 %. Audit má tiež 25 príkladov s pôvodnými menami, súťažami, poradím strán a časmi. Žiadne automatické overenie Tipsportu; jeho presnosť pre overené páry nemožno pri nule odhadnúť. V `/api/overlap/v1` o 21:41 bolo 425 `diagnostic_candidate` a 7 `diagnostic_high`.

**Ručná kontrola identity v Inspectore.** Zo vzorky 25 zápasov v 8 športoch má 83 najlepších párov rovnaký čas aj poradie strán. Auditovým pravidlom prešlo 80 z 83; neznamená to 80 správne spárovaných zápasov. `route_review.py` odovzdal cez `/api/review/submit` všetkých 25 návrhov `identity/event_match` s natívnymi ID, alternatívami a dôvodom. V produkčnom `/api/review/queue` bolo následne 25 zodpovedajúcich `pending`; opakovaný náhľad by vytvoril 0 a preskočil 25. Žiadny návrh nevytvoril overenú väzbu. Toto je spätné spracovanie vzorky z 11:30, nie 804 nezávislých rozsudkov.

**Priebežný zápis:** po nasadení Inspectora `5adefd9` a obnovení hľadania s pôvodnými parametrami vzniklo v prvom cykle osem nových návrhov `TipsportSK/prematch-cdp`, všetky `pending`. Všetkých 25 pôvodných položiek ostalo nezmenených. Napríklad `rq_bd1b1966ce045144`: zápas `8787984`, alternatívy Fortuna `ufo:mtch:1yb-05b`, Niké `1016526483`, Tipos `3008843`; dôkaz má `verified: false`. Regresia s reálnou SQLite frontou overila limit 8, druhú várku po minúte, nemenný počet pozorovaní a zachovanie zamietavého rozhodnutia. Sady na Pythone 3.11 a 3.14 prešli.

**Kolízie, 8. 12. 00:01–00:03:** pri dvoch kandidátoch tej istej stávkovky spoločný matcher správne odmietol výpočet, ale dovtedy neuložil ani alternatívy na posúdenie. Inspector `ea0db46` ich zachováva bez automatického overenia. Offline skúška so skutočným matcherom a SQLite: zmena dôkazov pri už známom zápase vytvorila jeden nový `pending` návrh s oboma natívnymi ID, žiadnu výpočtovú skupinu, opakovanie žiadny duplikát. Obe Python sady prešli. Na produkcii po reštarte ostalo nezmenených **209/209** sledovaných návrhov vrátane rozhodnutí, SHA-256 `sites.json` sa nezmenil a hľadanie opäť bežalo s `min_profit=null`, `stake=100`. V krátkom kontrolnom okne neprišla prirodzená nová kolízia; jej zápis je dokázaný regresiou, nie produkčným príkladom. O 00:03 bola brána na 6 885 prijatých dávkach Tipsportu, 1 496 zápasoch / 65 246 trhoch / 194 127 výberoch; Inspector prijímal 1 496 / 65 196 / 193 998. Skutočné tempo 0,619 req/s; 193/193 zoznamov, 2 599/2 599 pohľadov, 4 076/4 168 detailov (92× HTTP 404). Guard aktívny, zostali štyri zdravé zdroje. Doklady: `ws3/collisions-after.json`, `ws3/collision-feed-status.json`.

Bez kandidáta bolo 353 z 1 157 zápasov. Zo súčtu 2 293 najlepších porovnaní Tipsport–druhá kniha nesplnilo diagnostické pravidlo (skóre 0,8, odstup 0,15, odchýlka do 300 s) 221: 65 s Niké, 42 so Stake, 63 s Fortunou a 51 s Tiposom. Nejde o 221 dokázaných nesprávnych párov ani o 2 072 dokázaných správnych.

**Overenie na bráne po nasadení.** `operator_controlled_test_ws4`, zápas `8780441`, trh `2309302218`: výber `2801073401` vrátil 11,0 a nové potvrdenie po dispatchi za 3 517 ms. Následne `fresh_enough` za 0 ms; neexistujúci výber `999999999999` vrátil `selection_not_offered`, bez ceny. Dva súbežné ciele `2801073399` a `2801073401` dostali samostatné potvrdenia 9,4 a 11,0. Pohľadový trh zápasu `8780442` vrátil 2,15 za 3 353 ms. Tieto pokusy overujú C4 → zberač → úložisko; samotný úspech na bráne nedokazuje prepočet Scannera.

**Kde v Scanneri nestačila kontrola veku.** Offline sa kandidát s ROI 5 % a kurzom starým 20 s po `selection_not_offered` vrátil z prepočtu: bol dosť mladý na hranicu 30 s, no nesplnil povinnú revalidáciu. Scanner `0b7aa6c` túto regresiu odmietne. V izolovanom prepočte s úspešným dôkazom a zmenou ceny 2,10 → 2,20 sa ROI prepočítalo z 5,00 % na 7,44 %. Obe Python sady (3.11/3.14) prešli. Nasadený Scanner o 22:38 načítal 960 zápasov Tipsportu; tento počet sám osebe nedokazuje revalidáciu. Pred úspešnou výmenou chybná okamžitá kontrola prostredia pri štarte `Type=simple` vyvolala návrat na `81b9738`; záznam procesu ukázal, že nový kód sa už importoval. Výmena po ohraničenom čakaní na nové prostredie prešla.

V účinnom prostredí Scannera (`0b7aa6c`) `check_publish_freshness` prijal 30,0 s pri ROI 5 % a odmietol 30,1 s; pri ROI 10 % prijal 15,0 s a odmietol 15,1 s. Skratka nevyžadovala nový dopyt pri 15,0 s, vyžadovala ho pri 15,1 s. Pri ROI 20 % je povinná kontrola po detekcii. Globálny režim Scannera má názov `legacy`, ale jeho brána tieto publikačné hranice uplatňuje; maximálny vek kandidáta je 300 s. Tipsport používa `unified_300s`. Oddelene prešli offline prípady čiastočného v3, staršej odpovede po novšej, expirovaného detailu a okamžitého odovzdania potvrdeného trhu. Nešlo o simulovanie chyby u stávkovky.

**Celá cesta Scannera, 23:47–23:49 CET.** Izolovaný proces spustil kód nasadeného Scannera `0b7aa6c` s jeho 4-sekundovou lehotou, cez reálny export, plán, zberač a bránu. Súperove kurzy a väzba identity boli simulované iba v lokálnom úložisku skúšky. Detekcia, natívne ID Tipsportu, odpoveď zdroja, OddsStore, prepočet a rozhodnutie o publikácii boli skutočné. Žiadne upozornenie, stávka ani zápis do produkčného registra identity.

| Zápas / trh / výber | Výsledok C4 | Čo urobil Scanner |
|---|---|---|
| `8852004 / 2308755876 / 2799708443` | `verify_deadline_exceeded` po 4 001 ms | Prepočítal raz; z kandidáta s ROI 4,00 % nezostala žiadna publikovateľná príležitosť. Nešlo o HTTP zákaz od Tipsportu. |
| `8860101 / 2309397382 / 2801307946` | `refreshed` za 3 823 ms; rovnaká cena 2,05, nový čas **po** žiadosti | OddsStore a noha Scannera mali identický kurz aj čas. Jeden prepočet, ROI 3,44 % pred aj po, publikačná kontrola povolila testovací výsledok. Nič sa neodoslalo. |

Prvá prípravná selekcia nenašla vhodný vstup a neposlala žiadnu žiadosť. Doklady: `ws4-selector-no-dispatch.json`, `ws4-scanner-timeout.json`, `ws4-scanner-matchview.json`. Tento test odlišuje potvrdenie ceny od overenia identity a nezaručuje splnenie lehoty pri každom dopyte. Skutočnú zmenu ceny v tomto kladnom produkčnom pokuse sme nevideli; prepočet zmenenej ceny je doložený oddelene offline.

Prenos **medzi Tipsportom a prehliadačom**, oddelene od JSON medzi bránou a čitateľmi: počítadlo `browser:tipsport:prematch` od štartu automatu ukázalo za 4 559,6 s 2 632 požiadaviek, príjem 165,24 MB (130,47 MB/h) a odoslanie 5,08 MB (4,01 MB/h).

O 23:40, po samostatnej výmene čitateľov, brána vykazovala 6 024 prijatých dávok bez odmietnutia. V epizóde uspelo 170/170 v2 dopytov, 2 285/2 285 v3 pohľadov a 3 551/3 634 detailov (83× HTTP 404; žiadny timeout, 401, 403, 429 ani výzva). Skutočné tempo v posledných 497 s bolo 0,621 req/s; rast na túto hodnotu nastal bez resetu. Brána mala 1 491 zápasov / 60 458 trhov / 177 989 výberov, Inspector 1 490 / 60 316 / 177 437. Guard bol aktívny, CPU PSI `some avg10=2.98`, pamäťové PSI `0.00`, dostupných 16,51 GiB. Snímka vrátane účinných revízií: `ws2/rollout-observed.json`.

Posledná kontrola 23:52 (`ws2/final-source-status.json`): po vyše troch hodinách od nasadenia v bráne 1 494 zápasov, 63 361 trhov a 187 376 výberov, v Inspectore 1 493 / 63 361 / 187 376. Úspešné požiadavky: 182/182 v2, 2 451/2 451 pohľadov, 3 823/3 912 detailov; všetkých 89 neúspešných detailov boli HTTP 404. V epizóde neprišla ďalšia HTTP 429; to nedokazuje dlhodobé maximum. Štyri zdroje `healthy`; Stake zostáva vypnutý operátorom, SYNOTtip `auth_required`. Balíkový `check_integration.py tipsport` prešiel (9 riadkov dôkazov, 0 neaktuálnych); izolované `--demo --once` skončilo s jedným predbežným výsledkom a bez odoslania správy.

**Regresie.** `surebet.tests` prešiel na Pythone 3.11 a 3.14; localhost Chrome E2E Tipsportu prešiel vrátane overenia. Samostatný šesťzdrojový replay poslal reálne formáty fixture cez oba režimy čítania; oba dostali zhodnú cenu a identitu pri zmene (Stake: syntetická balíková fixture). Široké Chrome E2E nebolo zelené: na novom aj porovnávacom strome rovnaký nesúlad atráp pre Niké, SYNOTtip a Stake. Nezamieňať šesť offline replayov za šesť aktívnych produkčných zdrojov.

Merania: `~/Projekty/surebet-scanner-evidence/tipsport-optimization-20261207/` (súbory `ws2-*`, `ws5-cohorts-*`, `ws4-revalidate-*`, podadresáre `ws2` a `ws3`). Postup návratu je v [INTEGRATION.md](INTEGRATION.md#prevádzka-na-proxmox2-a-návrat).

## Súvislý zber po oprave brány `5b0c8dd` – 7. 12. 2026 00:33–06:05 CET

Brána reštartovaná s opravou 00:32:29 (PID 3770723), Tipsport znova zapnutý 00:33:48. Jedna relácia `/kurzy` bez prerušenia do konca merania (5 h 31 min, v `automat.log` žiadne nové otvorenie karty, žiadny `last_session_expired`). Za celé obdobie: 10 248 úspešných požiadaviek do 05:22 (discovery 280, pohľady 4 813, detaily 5 155), 206 × HTTP 404 na detail (zápas už nie je v ponuke – záporný dôkaz len pre čakajúce overenia), 1 × HTTP 429 `API_RATE_LIMIT_REACHED` o 01:34:52 pri tempe 0,76 req/s: pauza 60 s, naučený strop 0,608 req/s, bez zákazu v bráne; 03:35:59 strop uvoľnený na 0,639 (+5 % po 2 h). Formálne okno: vzorkovač 60 s, 40 vzoriek 05:25:48–06:04:48 (39 min), `verify/samples-postfix.jsonl`, `verify/analysis-postfix.txt`.

| Veličina | Nameraná hodnota (39 min, 05:25–06:04) |
|---|---|
| Požiadavky | 1 425 = 0,609 req/s; discovery 38/38, pohľady 629/629, detaily 704/758 (54 × 404 a 1 × prechodná chyba siete); žiadna 401, 403, výzva ani nový 429 |
| AdaptiveRate | aktuálne 0,608 req/s (merané 0,57–0,61), naučený limit 0,639, využitie 99,9 %, úloha `pending` ~1 012, `overdue` ~545 – zber je obmedzený tempom, ktoré Tipsport toleruje |
| Brána | `enabled`, prijaté dávky 10 358 → 11 727, odmietnuté 0; 1 105 zápasov (všetky s detailom), 55 887 trhov, 169 100 výberov, 0 konfliktov identity |
| Snímka exportu `/odds/v1` (05:23) | 1 099 zápasov, 174 súťaží, 55 726 trhov, 168 788 výberov (167 519 s cenou), všetky trojice `(matchId, eventId, oppId)` jedinečné; stav zápasu: 765 otvorených, 270 pozastavených (nejasná fáza), 64 uzavretých |
| Inspector | `TipsportSK/prematch-cdp` `ok`/`healthy`, 1 105 zápasov, 55 886 trhov, 169 098 výberov, 8 športov kontraktu, 0 odmietnutých dávok; Review Queue 25 návrhov `market_classification` (1 724 pozorovaní) |
| Scanner | `TipsportSK PREMATCH: stiahnuté` 548–551 zápasov s oprávnenými trhmi; priemerný cyklus Scannera 3,42 s (21:00–22:20 pred Tipsportom 3,18 s) |
| Vek trhu (brána) | p50 1 806 s (1 699–1 959), p95 12 354 s; expirovaných (> 300 s) 43 519 z 55 887 (78 %), oprávnených trhov 1 041–1 195 |
| Vek podľa zdroja (snímka 05:23) | výbery posledne potvrdené pohľadom v3: 25 411, p50 131 s, 94 % do 300 s; posledne potvrdené detailom: 143 294, p50 3 135 s, 6 % do 300 s; discovery v2 bola posledným potvrdením len pri 83 výberoch (hokej, basketbal, stolný tenis, e-šport; pri futbale nie – príčina nezistená) |
| Prenos (CDP meter, 22:24–06:05) | 860,7 MB prijatých za 7 h 41 min = 112 MB/h, odoslané 29,5 MB, dekódovaný JSON 10,1 GB; 15 169 požiadaviek, 0 WebSocketov, 84 dokumentových/stránkových požiadaviek (otvorenia `/kurzy`) |
| CPU/RAM (1 jadro = 100 %) | brána 29,8 % (817–841 MiB; pred opravou 65–100 %), automat 5,2 % (148–175 MiB), `browser@prematch` 4,2 % (459–562 MiB), Scanner 91 %, Inspector 83 %; PSI CPU avg10 max 2,2 %, pamäť 0; MemAvailable 11,5–12,0 GiB; guard bez zásahu |

Ostatné zdroje brány: Niké zbiera vo vlastnom 15/5-min cykle karty (rovnaký vzor ako pred nasadením, preto striedavo `silent`), Stake od obnovy generácie 05:24:13 zbiera (prijaté 10 → 323 v okne), SYNOTtip ostáva v `auth_required` zo 16:37. Aktívne overenie (C4) za celé obdobie nedostalo žiadnu požiadavku (`verify` 0/0): identita Tipsportu voči iným stávkovkám je stále iba diagnostická (359 udalostí s 2–5 stávkovkami, 0 overených).

## Produkčný zber po nasadení `8ecae66` – 6. 12. 2026 22:24–23:10 CET

Nasadené 22:24:13 (`automat@prematch` PID 3562088, release `8ecae66bd10d…`, priama trasa, `initial_rps 0.5`, `workers 1`); `surebetctl resume tipsport` o 22:24:5x. Relácia pripravená 22:24:49, do 23:13 žiadne nové otvorenie (`last_session_expired` ani `rate_limits` v `tipsport-state.json` nevznikli). Vzorkovač každých 60 s, 45 vzoriek 22:26:25–23:10:25 (44 min); surové dáta a súhrn `verify/samples.jsonl`, `verify/analysis.txt` v adresári dôkazov.

| Veličina | Nameraná hodnota (44 min) |
|---|---|
| Požiadavky | discovery 42/42, pohľady v3 803/803, detaily 379/379 × 200; 0 zlyhaní, 0 odmietnutí, 0 timeoutov, 0 neplatných tiel, žiadna 401/429/výzva |
| Tempo | 1 224 požiadaviek = 0,464 req/s; AdaptiveRate 0,42 → 0,485 (22:39:50) → 0,5 (23:04:50), oba kroky `healthy_recovery`; strop 10, naučený limit žiadny; úloha `pending` ~1 046, `overdue` 810–1 036 (zber je obmedzený tempom) |
| Brána | stav `enabled`, prijaté dávky 40 → 1 264, odmietnuté 0; balík 1 073 zápasov, 26 491 trhov, 68 409 výberov, 386 s detailom, 0 konfliktov identity |
| Riadky | discovery 44 597 riadkov zápasov; pohľady 143 221 riadkov / 377 151 buniek; detaily 6 012 riadkov / 50 905 buniek |
| Inspector | `TipsportSK/prematch-cdp` stav `ok`/`healthy`, 1 073 zápasov, 26 336 trhov, 67 884 výberov, 8 športov (basketbal, e-šport, hádzaná, hokej, futbal, stolný tenis, tenis, volejbal), 20 natívnych športov a 181 súťaží, 0 odmietnutých dávok; Review Queue 17 návrhov `market_classification` (vytvorené 22:25–22:28) |
| Scanner | `TipsportSK PREMATCH: stiahnuté` 724 → 736 zápasov (export s oprávnenými trhmi), 567 cyklov |
| Vek trhu (`market_confirmed_age`, brána) | p50 vo vzorkách medián 124 s (55–229 s), p95 medián 1 055 s (90–2 277 s); na konci p50 229 s, p95 2 277 s, expirovaných 12 946 z 26 491 (48,9 %) |
| Prenos | CDP meter `browser:tipsport:prematch`: prijaté 94,0 MB za 44 min (128 MB/h), odoslané 2,4 MB; dekódovaný JSON v zberači 1,12 GB (pohľady 1 041 MB) |
| CPU/RAM (1 jadro = 100 %) | automat 5,5 % (128–153 MiB, aj Niké/Stake), `browser@prematch` 4,6 % (404–534 MiB, celý prehliadač), brána 7,2 % (91 s pred nasadením) → 65,3 %, Scanner 59 → 87 %, Inspector 65 → 90 %; RSS brány 846 → 1 103 MiB s rastom počtu trhov; PSI CPU avg10 max 4,8 %, pamäť 0; MemAvailable 11,9–12,3 GiB; guard bez zásahu |

Vek: trhy z pohľadov sa obnovujú viackrát za 300 s, trhy z detailov iba ďalším detailom (379 detailov na 1 073 zápasov za 44 min). Expirované trhy ostávajú v kontrakte bez oprávnenia (fail closed), Scanner ich nepočíta. Prekryv (`/api/overlap/v1`, 22:33): 366 udalostí Tipsportu s 2–5 stávkovkami, všetky diagnostické (356 `diagnostic_candidate`, 10 `diagnostic_high`), 0 overených – Tipsport neposiela externú kotvu (napr. sportradar ID) a register nemá overené väzby. Aktívne overenie (C4) za okno nedostalo žiadnu požiadavku (`verify` 0/0); v produkcii teda nebolo vykonané. Ostatné zdroje: Niké sa po reštarte vrátilo 22:29:14 po vlastnej 5-min pauze AdaptiveRate, Stake hneď, SYNOTtip ostal v `auth_required` zo 16:37, samostatná služba Tipos má v Scanneri každých 15 min pokles na 0 aj pred nasadením (21:48, 22:03, 22:18).

## Relácia z karty `/kurzy` – produkčné experimenty, 6. 12. 2026 21:36–22:00 CET

Experimenty bežali na `proxmox2` pod účtom `surebet-server` jednorazovým skriptom mimo repozitára (vlastný Chromium s vlastným profilom, CDP 9311, displej `:92`; produkčný `browser@prematch` ani automat sa nemenili). Endpointy a telá požiadaviek boli z nasadeného `tipsport.mjs` (`listBody`, `viewBody`, `detailPath`). Surové výsledky (bez cookies a tiel) sú v `~/Projekty/surebet-scanner-evidence/tipsport-prematch-20261206/`.

| Prístup | Podmienky | Výsledok |
|---|---|---|
| A natívne priamo, bez relácie | `node:https`, poctivý UA, s/bez `platform: WEB` | 401 `application/json`, `errorCode: SESSION_DOES_NOT_EXIST`, cf-ray `a65e1520a92446d5-BTS` |
| B natívne priamo, relácia z prehliadača | cookies z kontextu D, Chrome zatvorený, 0,6 req/s × 300 s | 181/181 × 200 (5 discovery, 112 pohľadov p50 208 ms, 64 detailov p50 78 ms) |
| B' natívna inicializácia | `GET /kurzy` priamo | Cloudflare výzva (`cf-mitigated: challenge`, cf-ray `a65e18211db42915-BTS`) – cesta zastavená |
| C natívne cez proxy Tipsportu, bez relácie | `v2` limit 20 | Cloudflare výzva (cf-ray `a65e18288e83daa6-BTS`) – cesta zastavená, s cookies sa neskúšalo |
| D karta `/kurzy` priamo, skripty vypnuté | 0,6 req/s × 600 s | 361/361 × 200: discovery 10 (p50 379 ms), pohľady 200 (p50 326, p95 420 ms; 178 783 riadkov zápasov), detaily 151 (p50 103, p95 207 ms); relácia stabilná 10 min |
| E karta `/kurzy` cez proxy Tipsportu, skripty vypnuté | 1,0 req/s | dokument 200 bez výzvy; 4 discovery, 78/79 pohľadov, 122 detailov × 200, potom po ~205 s 429 `API_RATE_LIMIT_REACHED`, `Retry-After: 0` – beh zastavený |

Karta so zakázanými skriptami: 1 dokument, 3 štýly, 3 zablokované skripty, 0 WebSocketov, 0 vlastných `/rest` požiadaviek stránky. S povolenými skriptami by stránka urobila ~296 požiadaviek (4,3 MB), 14 vlastných `/rest` pollov a jeden socket.io WebSocket. Celý samostatný skúšobný prehliadač mal PSS 0,5–0,56 GB (v produkcii sa karta otvára v existujúcom `browser@prematch`).

Offline/localhost pokrytie zvolenej cesty: `node tools/bet365-cdp/test-tipsport.mjs` (diagnostika `fetchExpression` v stránke, vypršaná relácia vs. 401 na čerstvej relácii, 429 `API_RATE_LIMIT_REACHED` – súbežnosť, pauza, naučený strop, tretí limit za hodinu → zákaz), `test-adaptive-rate.mjs` (naučený strop, perzistencia, uvoľnenie), `python -m surebet.cdp_gateway.e2e --sites tipsport` (skutočný Chrome for Testing proti localhost atrape, ktorá bez cookie z `/kurzy` vracia 401 `SESSION_DOES_NOT_EXIST`).

**Priamy režim – offline kontrola, 6. 12. 2026.** Výslovná priama trasa (`proxies.json`: `enabled: false` + `mode: "direct"`): resolver vydá `chromeProxyServer: 'direct://'` bez použitia uloženého hosta, portu a poverení; `assertTipsportRoute()` ju prijme len s explicitným súborom a zamietne holé vypnutie proxy, chýbajúcu položku aj konflikt `enabled: true`. Kontext sa vytvára cez `Target.createBrowserContext` so schémou `direct://` (podporované proxy URI Chromiumu) a pri zlyhaní sa karta neotvorí. Kontrolná lišta: produktový tvar záznamu (host/port/credentials zachované, nepoužité) v `node tools/bet365-cdp/test-proxy.mjs`, povolenia aj zamietnutia v `test-tipsport-gateway.mjs`. Presmerovanie REST endpointu (3xx) sa skracuje pred follow hopom (`redirect: 'manual'`) a je dôkaz odmietnutia (`status: 'redirect'`), nie transientná chyba – regresia v `node tools/bet365-cdp/test-tipsport.mjs`. Kontext `direct://` proti reálnemu tipsport.sk overil experiment D vyššie.

**Wave 2B – offline overenie, 5. 12. 2026.** Lokálna C4 Gateway + JS + nahraný hádzanársky detail: pre trojicu `8424987/2295367321/2766116577` Gateway vrátila novú testovaciu cenu 2,75; pri neexistujúcom výbere toho istého otvoreného trhu kontrola neuspela. Príkaz: `python -m surebet.bookmakers.tipsport.tests_gateway_wave`. CDP odpoveď je prehraná, Gateway a jej HTTP protokol sú skutočné. Nepotvrdzuje to ostrú publikáciu ani produkčnú dostupnosť zdroja.

`python -m surebet.bookmakers.tipsport.replay_eval surebet/bookmakers/tipsport/fixtures/replay`: v uložených dátach sa dá porovnať v2 ponuka s v3 **detailom**, nie s reálnym v3 **pohľadom**. V dvoch úplných detailoch jedného zápasu sa za 558 s nezmenila cena žiadnej zo 413 spoločných buniek. Zhodné natívne ID nie sú dôkazom zhody cien mimo času pozorovania. Prenesené bajty upstreamu sú neznáme. Neoverené: výkon v3 v produkcii, oprávnenie na nový zber a spoločné publikačné podmienky po koordinovanom zlúčení.

**Historický protokol pred Wave 2B – ďalej už len záznam z 24. 11. 2026.** Odkazy na starý plánovač, limit 1/s, alternatívnu značku a návrhy na spustenie nižšie nepopisujú aktuálnu implementáciu. Aktuálny režim je vypnutý a jeho podmienky popisuje `INTEGRATION.md`.

## Rozsah a vstupy

Zadaním bolo pridať predzápasový CDP zdroj (`prematch-cdp`, uploady z `tools/bet365-cdp/tipsport.mjs` a `chance.mjs`), overiť, že jeho identity sú tie isté ako v natívnej vetve receivera, a doplniť zámok producenta LIVE do `surebet/tipsport_feed/receiver.py`. Vstupy: záznamy vo `surebet/tipsport_feed/fixtures` (5. 11. 2026), kód receivera a parsera, `tools/bet365-cdp/*.mjs`, kontrakt `ingestion/`. Žiadne reálne požiadavky na Tipsport ani na Chance nešli; všetko je offline nad záznamami. Nemenné ostali: natívna LIVE/PREMATCH vetva receivera (`hub_source.py`), mapovanie (`mapping.py`) a celý zvyšok balíka okrem nových súborov nižšie.

## Spôsob objavovania

Autonómne, iba nad záznamami a kódom – bez prehliadača a bez siete. Tvary uploadov sú z `tools/bet365-cdp/tipsport.mjs` (GET `v2/offer` s telom ako JSON text, GET `v3/matches/{id}`), proveniencia Chance z `chance.mjs` (`via: "chance"`). Reálny beh tejto stávkovky v tejto práci nebol.

## Spustené overenia

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `python -m surebet.bookmakers.tipsport.tests` | 3.11 (`./venv/bin/python`) | `TipsportSK adaptér: OK – 12 testov`, rc 0 |
| `python -m surebet.bookmakers.tipsport.tests_cdp` | 3.11 (`./venv/bin/python`) | `TipsportSK CDP zdroj: OK – 22 testov`, rc 0 |
| `python -m surebet.bookmakers.tipsport.tests_cdp` | 3.14 (`./venv314/bin/python`) | `TipsportSK CDP zdroj: OK – 22 testov`, rc 0 |
| `node tools/bet365-cdp/test-tipsport.mjs` | Node 22 | `tipsport: všetky testy prešli`, rc 0 (zoznamy, detail, bulk pohľady, 1 req/s, 429, orezanie) |
| `python -m surebet.tipsport_feed.tests` | 3.11 | `Tipsport live parser: testy prešli ✅`, rc 0 |
| `python -m surebet.tests` | 3.11 | `Všetky testy prešli ✅`, rc 0 (72 s) |
| `python -m surebet.tests` | 3.14 | `Všetky testy prešli ✅`, rc 0 (68 s) |
| `python -m surebet.ingestion evidence tipsport` | 3.11 | 9 riadkov tabuľky bez zmeny (`evidence rows: 9, stale: 0` v gate), rc 0 |
| `python .omp/skills/bookmaker-integration/scripts/check_integration.py tipsport --inspector .` | 3.11 | `OK: surebet/bookmakers/tipsport passes the integration gate (still required: python -m surebet.tests on 3.11 and 3.14, isolated demo)`, rc 0 |
| `python .omp/skills/bookmaker-integration/scripts/check_inspector.py tipsport --inspector .` | 3.11 | `OK: tipsport passes the Odds Inspector compatibility check (contract + inspector E2E, …)`, rc 0 |
| izolované demo (`README.md`, dočasný CWD, prázdne štyri `TELEGRAM_*`) | 3.11 aj 3.14 | `Zápasov: 4, surebetov: 0, nových správ: 0`, rc 0 – tipy s nohou Bet365 sú v `state.json` pod `provisional` (pozri nižšie); s `REFERENCE_ONLY_BOOKS=` `surebetov: 3` |

### Zistená odchýlka dema (mimo balíka Tipsport)

Demo prebehne (`Zápasov: 4`), ale `surebetov: 0`. Príčina je politika základu, nie táto vetva: od `d7e1d38` (pravidlá vyhodnotenia) platí `REFERENCE_ONLY_BOOKS=bet365`, takže ukážkové tipy s nohou Bet365 idú do `state.json` pod `provisional` (README, sekcia demo). Rovnaký výsledok dáva čistý `d7e1d38`; s `REFERENCE_ONLY_BOOKS=` dáva tento strom `surebetov: 3` ako nasadená revízia `7bdd292` (overené 25. 11. 2026). Balík Tipsportu sa na demo dátach neuplatní (`--demo` nevytvára adaptéry `BOOKMAKERS`).

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | NEOVERENÉ | Receiver LIVE cesty je hotový a testovaný offline (`tipsport_feed/tests.py`), ale proti reálnej stránke nešiel ani jeden beh. |
| Browser-dependent prevádzková pripravenosť | NEOVERENÉ | CDP zdroj aj receiver vyžadujú Chrome kartu; rozsah zberu je nad záznamami, nie na živej stránke. |
| Offline implementačná správnosť | OVERENÉ | 34 offline testov (12 natívnych + 22 CDP vrátane bulk pohľadov) a node testy zberača pokrývajú mapovanie, kontinuitu, čerstvosť, odmietnutia, most, arbitráž, zámok producenta aj poradie/tempo bulk požiadaviek; `check_integration.py tipsport --inspector .` rc 0. |
| Reálny PREMATCH zber | NEOVERENÉ | Záznamy dokazujú tvary a počty (detail 14/40, ponuky 16–105 buniek), nie kontinuitu ani živé ceny. |
| Reálny LIVE zber | NEOVERENÉ | Dve zaznamenané LIVE relácie (35/104/215 a 67/209/429 kurzov do arbitráže), žiadny živý beh. |
| Komplexné pokrytie dostupnej ponuky | NESPLNENÉ | LIVE snímka LMEG má 2–6 trhov z desiatok deklarovaných `countEventTables`; CDP zoznam je len prvý tab a prvá stránka; bulk pohľady nesú ceny, ale bez sémantiky a bez `complete`. Medzery sú vykázané v `gaps`. |
| Zostávajúce neoverené správanie | kontinuita predzápasových detailov, `pagination.nextPage`, význam `count`, prechod PREMATCH→LIVE s tým istým `matchId` | Overí sa dvoma po sebe idúcimi detailmi toho istého zápasu proti živej stránke a porovnaním `matchId` medzi zdrojmi. |

## Kompatibilita s inšpektorom kurzov

`python .omp/skills/bookmaker-integration/scripts/check_inspector.py tipsport --inspector .` → `OK: tipsport passes the Odds Inspector compatibility check (contract + inspector E2E, …)`, rc 0. Reálny inšpektor bežal offline nad záznamami (`tests.recorded()`) plus kontrolnou stávkovkou; proti živej stránke nešiel a žiadnu požiadavku na Tipsport nevykonal (proxy pasca: 0 odchádzajúcich spojení). Poznámky skriptu: `prematch: 112 fixtures, 166 markets (95 unclassified) lossless over /odds/v1`; `burst: 40 rounds x 243 fixtures settled in 0.4 s`; `inspector E2E: tab/family/sources/tree/event (7 markets, 1 unclassified) ok; price move, suspend, reopen, redefine, stale, removal, unusable, burst, outage, collector restart, inspector restart with history, 0 outbound connections`.

| # | Požiadavka | Stav |
|---|---|---|
| 1 | Tab a rodina | overené – E2E našiel tab `TipsportSK` s `family=Tipsport` a kontrolná stávkovka rodinu nedostala |
| 2 | PREMATCH a LIVE ako samostatné zdroje, blokovaný režim hlásený | overené pre LIVE (`live`); natívny predzápas je zámerne `usable=False` a je taký aj v E2E. `prematch-cdp` ako druhý producent je overený offline v `tests_cdp` (dve adresy `INGEST_REMOTE`, `RemoteAdapter` vidí LIVE aj `prematch-cdp`), v E2E inšpektora nevystupuje, lebo `recorded()` CDP zdroj neobsahuje |
| 3 | Športy, súťaže, zápasy, trhy, výbery, ceny, natívne ID, `extra`, `url` | overené – kontrakt lossless (rovnaké počty pred/po `wire`), E2E strom a detail udalosti sedia s `Fixture` |
| 4 | `Coverage` declared/pending/complete a `Health` na zdroj | overené – `Coverage` sa posiela z `collect()` (`declared` zoznam + `pending`), E2E Diagnostics ich zobrazí |
| 5 | Snímka → delty → epoch/seq → resync | overené – kontrakt: prázdna delta, duplicita, správa mimo poradia, strata delty (nepoužiteľný zdroj), reštart zberača = snímka |
| 6 | Zmena ceny s pôvodnou/novou hodnotou, žiadna umelá zmena | overené – no-op publish dáva prázdnu deltu, E2E price move nesie predchádzajúcu aj novú cenu |
| 7 | Pozastavenie, obnovenie, redefinícia, odstránenie, zostarnutie ako vlastné stavy | overené – E2E suspend/reopen/redefine/removal/stale; natívne signály (`market.suspended`, `removed`, nová verzia) majú testy v `tests.py` |
| 8 | Stav hlásený zdrojom oddelený od odvodenej čerstvosti | overené – `Health` vs. `confirmed_at` + `max_age` (30 s LIVE, 300 s CDP) |
| 9 | Nezávislé stávkovky a viac technických zdrojov jednej rodiny oddelene | overené – `TipsportSK/live` a `TipsportSK/prematch-cdp` sú dva zdroje, rodina `Tipsport` sa proti sebe nearbitruje (`test_two_producers_merge`) |
| 10 | Každý zbieraný typ trhu zachovaný, neklasifikované s `note` | overené – 166 trhov lossless, 95 neklasifikovaných nesie dôvod |
| 11 | Trhy bez doloženej sémantiky sa nedostanú do arbitráže | overené – most exportuje len trhy so `Semantics` z použiteľných zdrojov; E2E `key=null` pri neklasifikovanom trhu |
| 12 | Vlastná história na stávkovku, prežíva reštart | overené – E2E reštart inšpektora zachová epochu histórie a kontrolnej stávkovke nič nemení |
| 13 | Inšpektor nespôsobí požiadavku na stávkovku | overené – proxy pasca 0 spojení, `refresh`/`boost` čítajú len export |
| 14 | Veľký objem a výpadky bez straty alebo vymyslených zmien | overené – burst 40 kôl × 243 zápasov za 0,4 s, výpadok exportu `src_unreachable`/`src_reachable`, reštart zberača bez falošných pohybov |

Režim PREMATCH v inšpektore: natívna vetva je zámerne nepoužiteľná (kontinuita nepotvrdená), takže inšpektor ju zobrazí ako nepoužiteľný zdroj, nie ako prázdnu ponuku. Živé PREMATCH dáta (CDP zdroj) sa v tomto worktree v inšpektore neukázali, lebo E2E používa iba `recorded()`; overí sa behom proti nasadenému serveru (`tools/dashboard_fleet.py --check`).

## Bulk pohľady (nové, synteticky overené)

- **Čo je hotové:** `tipsport.mjs` pýta jeden `matchView` pre všetky športy naraz (`POST /rest/offer/v3/offer?limit=3000`, telo z archívneho zberača), len pri pláne brány alebo `collect_all`; poradie overenie → zoznamy → bulk → horúce → ostatné detaily, v tom istom 1 req/s a jednom-vláknovom tempe. `cdp_source` z odpovede skladá trhy s identitou pohľadu a buniek, `semantics=None` + `note`, `confirmed_at = captured_at`; novší detail je autoritatívny pre celý zápas, novšia odpoveď pohľadu bez riadku trh zruší a starší capture neprepíše novší. Testy: `tests_cdp.py` (7 nových testov), `test-tipsport.mjs` (orezanie, telo a tempo, brána/collect_all/starý panel, 429).
- **Čo je syntetické:** všetky bulk dáta v testoch (`tests_cdp._bulk`, pohľad `SYNTH_ASIAN_TOTAL_25`; `test-tipsport.mjs` `bulkRaw`). Tvar je prevzatý z archívneho zberača (`tipsport.js:377-398` `trimBulk`, `:876-940` `refreshBulkView`), nie z reálnej odpovede.
- **Reálne pohľady (6. 12. 2026):** v produkcii prešlo 803/803 pohľadov z katalógu v2 (`tabs[].matchView`), Gateway ich prijala bez odmietnutia (sekcia vyššie). Pohľad `ASIAN_TOTAL_25` v katalógu nie je. Sanitizovaný záznam reálneho pohľadu v repozitári stále chýba; testy `tests_cdp` používajú syntetický tvar.
- **Tempo na živej stránke:** 0,6 req/s 15 min bez chyby (experiment D+B), 1,0 req/s → 429 `API_RATE_LIMIT_REACHED` po ~205 s (E). Presné okno a kľúč limitu nie sú známe.

## Neoverené predpoklady

- **CDP detail = úplný cenový stav.** Predpoklad stojí na tom, že `GET v3/matches/{id}` vráti celý zoznam trhov zápasu; záznam `8424987` to potvrdzuje (9 tabuliek, 14 trhov, 40 buniek). Overilo by sa porovnaním s počtom `countEventTables` v ponuke toho istého zápasu (v zázname 9 vs. 9).
- **Kontinuita predzápasových detailov.** Nevieme, či server medzi dvoma detailmi mení ceny bez záznamu; preto `max_age` 300 s. Overilo by sa dvoma detailmi po 60 s a porovnaním `odd`/`active`.
- **Chance je len potvrdenie.** Predpoklad, že `chance.mjs` posiela tie isté zápasy a trhy; overené len tvarovo (rovnaká URL a `match.id`). Overilo by sa paralelným behom oboch kanálov a porovnaním `eventId`.
- **Orezané uploady.** Predpoklad, že `trimList`/`trimDetail` sú jediné transformácie; package to deteguje (`trimmed_detail`, `parse_error`) namiesto tichého mapovania.
- **Poradie `plan.wanted`.** Predpoklad, že `tipsport.mjs` berie `plan.wanted.tipsport` a filtruje číselné ID; overené čítaním kódu, nie behom.

## Obmedzenia a zostávajúca práca

Stav k rannému meraniu 7. 12. o 06:05 (historický): aktívne overenie C4 ešte nebolo vyskúšané a potvrdenia bez zmeny čakali až 60 s na prenos celého zápasu. Večerná sekcia `2afa641` vyššie tieto dva závery nahrádza produkčným testom C4 a meraním trhu v spoločnom delta kontrakte. Stále platí: presný limit tempa nepoznáme, detailné trhy väčšinou nestíhajú TTL 300 s, chýba nezávislá identita Tipsportu aj sanitizovaný záznam reálneho pohľadu v3 v `fixtures/`. Demo `surebetov: 0` nie je dôkazom ani vyvrátením produkčnej príležitosti.
