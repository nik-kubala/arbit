# MonacoBetSK – správa o overení integrácie

13. 12. 2026, CET · `surebet/bookmakers/monacobet/` · `surebet-odds/1`

## Tretie kolo – offline oproti `9c5a9dc`

Rovnaké snímky a slovník pred zmenou aj po nej: 4 → 36 klasifikovaných trhov z 54 v prehľade, 0 → 94 zo 107 v ďalších športoch a 4 → 52 zo 158 v každom z dvoch detailov. Pôvodné ID, názvy, špecifikátory, stavy výberov, ceny a natívne bunky sa zhodujú. Porovnanie celých ponúk nižšie patrí R2, nejde o nové meranie.

Model výpadku: 943 zaznamenaných identít a štartov, 17 časov prioritných volaní R2, 20 boostov, rovnaký počiatočný vek a zámerne prázdne odpovede bez bežného prechodu. Zo 167 priorít základ skúsil 66 rôznych ID, nový výber všetkých 167 už po dvoch dávkach. Po doplnení ďalších 133 skutočných ID do skúšobnej priority (nie overené zhody) všetkých 300 po štyroch. Samostatný test `test_absent_rotation` používa 193 priorít a 129 doplnkových ID; po 121 s zostane vo výpočte len jediný znovu prijatý detail. Nie je to dôkaz tempa ani dostupnosti u prevádzkovateľa.

## Druhé kolo – delta na `0e64bf6972495ca850277debc6f7075fb0010d56`

Údaje nižšie od „Rozsah a vstupy“ sú historický stav prvého kola. Druhé kolo: izolovaná kópia vydania, 3.11 a 3.14 `surebet.tests` aj `check_integration.py monacobet` vrátane Inspector E2E, striktná kontrola záznamov a izolované demo prešli. Aktuálne počty na záznamoch sú v [COVERAGE.md](COVERAGE.md).

13. 12., exkluzívne okno, dva postupné natívne zbery so stropom **1/s**. Prvý úplný cyklus + približne 56 s; mediány snímkových p50/p95 veku trhov v sekundách. Runner → OddsStore → lokálny wire → druhý OddsStore. Rovnakých 20 futbalových zápasov cez `boost`, všetky v Mainovom overenom zozname z prehrania Matcheru. Nie sú to výsledky automatického plánovania celého prieniku.

| Ukazovateľ | A 18:27:03 | B 18:28:47 |
|---|---:|---:|
| Športy; udalosti prvého cyklu | 20; 1 204/1 204 | 20; 1 204/1 204 |
| Klasifikované / natívne trhy | 1 522 / 65 839 | 22 599 / 65 840 |
| Všetky lokálne | 14,781 / 28,425 | 7,633 / 15,924 |
| Všetky v druhom úložisku | 14,856 / 29,615 | 8,250 / 15,963 |
| Priorita v druhom úložisku | 3,172 / 4,524 | 2,313 / 2,464 |
| HTTP 200; req/s | 96; 0,937 | 97; 0,963 |
| Prenos / rozbalené B | 13 144 172 / 92 691 952 | 20 085 054 / 138 242 439 |
| Vzorkované maximum RSS MiB | 494,22 | 542,48 |

Studený štart B: 44,525 s, prioritné p95 pri prvej snímke 40,276 s. Dlhší beh B vrátane tejto vzorky stále pri 1/s: 205/205 HTTP 200, maximum 709,27 MiB v jednom procese s oboma úložiskami. C4 `513778294/552:NULL/1` potvrdené 2,25 za 1,652 s, neexistujúci výber `not_found`. Samostatná krátka sonda 1,15/s (24/24) nie je dôkaz udržateľného stropu. Rozpočet sa nemení.

`br, gzip` vrátil gzip, filtre aj pokus o deltu celý výber. Z 500 ID sa vrátilo 488, 18 147 435 B po rozbalení. SSE `/offer/subscribe/4`: 200 `text/html`, okamžitý STOP bez čítania tela a bez opakovania. Príčina neznáma. Žiadne potvrdenia zo streamu. Počet dostupných trhov server nedeklaruje spoľahlivo. Identita, kompatibilita vyhodnotenia protistrany a čerstvosť sú tri rôzne podmienky; meranie nedokazuje publikovateľnosť.

## Rozsah a vstupy

Verejná ponuka https://kurzy.monacobet.sk/kurzy a iframe DualSoft. Samostatná vetva `feat/monacobet-ingestion` od `c281bfde659e4410fc6120aa5a3439d399d6989b`. Bez nasadenia, účtu, zapisovania do iného projektu alebo úpravy spoločného enginu. Východisko neobsahovalo MonacoBet ani starý zdroj na porovnanie.

## Spôsob objavovania

Autonómne: HTTPS GET cez curl, verejný JS, JSON, pravidlá PERIX a natívny Python klient. Stránka aj iframe HTTP 200. Pri prieskume nefungovalo overenie certifikátu v samostatnom urllib 3.15, použité systémové curl a projektový klient bez vypnutia TLS kontroly. Jeden zberač, bez Chrome. Podrobnosti ciest a pravidla: [INTEGRATION.md](INTEGRATION.md). Sanitizované odpovede: [fixtures](fixtures/README.md).

## Spustené overenia

27. 12. 2026, izolované offline testy `BaseHttpAdapter`: `python -m surebet.bookmakers.monacobet.tests`
na Pythone 3.13, rc 0 (22 testov vrátane vypnutia pre lokálny štart aj explicitný export).
Pred doplnením testu vypnutia prešlo 21 testov aj na 3.11 a 3.15. `python -m surebet.ingestion evidence monacobet`
na 3.13: rc 0, 4 riadky. Oproti `aadd8eda` sa zhoduje všetkých 547 575 B zo 4 záznamov (9 zápasov)
aj 653 530 B z prvých 5 dávok `test_poll` vrátane oneskorenej odpovede a resyncu. Test porovnáva
`contract.iter_json` s pevnou epochou a hodinami. Resync iného prúdu už neresetuje PREMATCH.
Pri ACCESS-STOP ostáva zdroj blokovaný aj po resyncu, bez volania klienta.
`check_integration.py --all` s opravou Stake z #53: `TOTAL 10/10 passed`, rc 0 vrátane Inspector E2E.
Pred #53 prešiel MonacoBet tiež, celkový výsledok bol 9/10 (rc 1 iba pre Stake).

Python cez `uv run --no-project --python <verzia> --with-requirements requirements.txt python`. Skripty pod `.opencode/skills/bookmaker-integration/scripts/`. Večerná verzia B je delta na `prematch-1213-913470f981fa`, nie samostatná verzia pre staré API `c281bfd`. Testovaná v izolovanej kópii `2218f84` s 39 súbormi overenými podľa manifestu nasadenia, oboma deltami a vlastným Inspectorom.

| Príkaz | Python | Výsledok |
|---|---|---|
| `-m surebet.bookmakers.monacobet.tests` | 3.11 a 3.14 | 0, HTTP 503 je simulácia |
| `capture_summary.py --strict surebet/bookmakers/monacobet/fixtures/*.json` | 3.11 | 0, sanitizované telá |
| `-m surebet.tests` | 3.11 | 0, Všetky testy prešli |
| `-m surebet.ingestion evidence monacobet` | 3.11 | 0, tri záznamy v COVERAGE.md |
| `check_inspector.py monacobet --inspector <worktree>` | 3.11 | 0, contract + inspector E2E |
| `check_integration.py monacobet --root <kópia> --inspector <kópia>` | 3.11.15 a 3.14.11 | oba exit 0 vrátane Inspector E2E, 3 riadky, stale 0 |
| `-m surebet.tests` | 3.14.11 | 0, Všetky testy prešli |
| `-m surebet.main --demo --once` | 3.11.15 | 0, samostatný adresár bez Telegramu, 1 predbežná príležitosť 4,16 %, 0 overených, 0 správ |

## Pokrytie

| Oblasť | Verdikt | Dôkaz, rozsah a medzery |
|---|---|---|
| Natívna prevádzková pripravenosť | OVERENÉ pre krátky samostatný beh | 17:21:41–17:23:26 reálny zber a prenos, 17:24:34–42 samostatne CLI `serve` s C4. Nie dlhodobá produkcia. |
| Browser-dependent prevádzková pripravenosť | NEPOUŽITÉ | Žiadna prehliadačová závislosť. |
| Offline implementačná správnosť | OVERENÉ v testovanom rozsahu | Replay, reálna arbitráž so syntetickým súperom; zámok, chýbajúca remíza, iný šport, zmena významu a expirácia sú vylúčené. |
| Reálny PREMATCH zber | OVERENÉ | Večer B: 17/17 športov, 1 343/1 343 udalostí. Ranný základ: [COVERAGE.md](COVERAGE.md). |
| Reálny LIVE zber | NEPOUŽITÉ | Iba PREMATCH, `INFO.live=False`. |
| Komplexné pokrytie dostupnej ponuky | NEOVERENÉ | Úplný prechod koreňa nie je dôkazom všetkých trhov ani iných príloh. |
| Zostávajúce neoverené správanie | reálny výpadok a výdrž | Na schválenom behu sledovať viac cyklov, čas obnovy a vek po jednotlivých trhoch. |

### A/B na reálnej ponuke

A = pred zmenou, B = po zmene. V oboch prípadoch jediný lokálny zberač, `Runner` → `OddsStore` → `/odds/v1` → `RemoteAdapter` → druhý `OddsStore` v tom istom procese. Po prvom prechode ďalších 66 s, snímky približne po 4 s. Mediány percentilov zo 17 a 16 snímok vrátane prvého prechodu, vek od potvrdenia jednotlivého trhu. Priorita: tých istých 24 reálnych zápasov s testovacím boostom, nie dokázaný prienik 24 udalostí s inou stávkovkou.

| Metrika | A 17:11:34–17:13:38 | B 17:21:41–17:23:26 |
|---|---:|---:|
| Prvý prechod | 58,292 s, 56 GET | 38,786 s, 38 GET |
| Zápasy pri prvom prechode | 1 349/1 349 | 1 343/1 343 |
| Klasifikované / natívne trhy | 438 / 74 113 | 1 618 / 73 917 |
| Ponúkané / všetky výbery | 260 786 / 268 498 | 259 811 / 267 570 |
| Trhy p50 / p95 s | 34,611 / 53,138 | 11,434 / 22,948 |
| Druhý store p50 / p95 s | 34,652 / 54,625 | 12,516 / 22,997 |
| Priorita p50 / p95 s | 35,777 / 36,751 | 2,854 / 2,854 |
| HTTP 200 / GET; req/s | 112/112; 0,898486 | 102/102; 0,969729 |
| Prenos / rozbalené B | 8 056 346 / 60 160 821 | 18 329 383 / 131 421 208 |
| CPU v % jadra; špička RSS MiB | 8,236; 532,06 | 12,480; 557,92 |

B: najkratší odstup štartov 1,000024 s. V priorite 369 zmien cien pri 175 760 porovnaniach zhodných výberov. Ďalší cyklus pri ukončení neúplný (431 čakajúcich z 1 344). CPU a RSS zahŕňajú meranie, nie produkčné služby. 100× sa nedosiahlo. Pri 160 ID na dávku treba na 1 343 detailov aspoň 9 požiadaviek bez katalógu. Sonda 400/400 trvala 2,830 s, 16 438 180 B pri limite klienta 16 777 216 B. Maximum servera nie je známe.

### C4 a blokovanie

Lokálny POST bez tokenu vrátil 403 z `wire`, nie od stávkovky. Následne CLI so zhodným tokenom a reálnym detailom `513779066/552:NULL`: súbežné `force_fresh` pre výber `1` vrátilo `refreshed` (3,77, 744 ms), pre `999999999` `not_found` (740 ms). Cena a čas `1797179080.637698` sa zhodovali v druhom úložisku. Nejde o overenie publikácie arbitráže. Samostatný štart CLI s existujúcim `ACCESS-STOP`: 0 požiadaviek, `blocked`, `usable=false`.

## Kompatibilita s inšpektorom kurzov

`OK: monacobet passes the Odds Inspector compatibility check (contract + inspector E2E)` s Inspectorom izolovanej verzie B. Kontrola na záznamoch, nie na produkčnom Inspectore.

- Identita MonacoBetSK, PERIX, karta, zdroj, strom a detail PREMATCH overené; žiadny zdroj LIVE. Cez `/odds/v1` bez straty 3 zápasy, 172 trhov, 168 neklasifikovaných. Detail 158 trhov, z nich 154 bez sémantiky.
- Zmena ceny, uzamknutie, otvorenie, predefinovanie, expirácia, odstránenie a nepoužiteľný zdroj overené. Prázdna delta, duplicita, opačné poradie, medzera → nepoužiteľný → snapshot. Pozastavené a nepoužiteľné mimo arbitráže.
- Séria 40 × 2 udalostí, výpadok, reštart zberača, reštart Inspectora so zachovaním histórie. Žiadne externé spojenia z Inspectora. Žiadna úprava jeho kódu.

## Neoverené predpoklady

Dlhodobá stabilita endpointov, skutočný limit servera, živý výpadok, dostupnosť každého typu a pravidlá mimo zdokumentovaného výsledku neboli preukázané. Overovať porovnaním detailov a oficiálnych pravidiel, nie podobnosťou kurzov. Reštart pri 429 a pri 503 Retry-After 90 s po 20 s (zvyšných 70 s), chýbajúci detail a neúplná stránka boli skúšané iba offline.

## Obmedzenia a zostávajúca práca

V samostatnej zmene `source_budgets.json` a `bookmaker_config.py` je pevný strop 1 req/s a predvolený režim native. V centrálnej konfigurácii chýbajúca položka aj `enabled=false` zakážu zber, požiadavka na 20 req/s sa obmedzí na 1. Bez súbežného zberača alebo zmien regulátora. Pred aktiváciou treba overiť centrálny plán a zaťaženie na cieľovej zostave; produkcia sa nemenila.
