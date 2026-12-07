# Fortuna – správa o overení integrácie

Dátum: 17. 11. 2026 (pôvodné opravy: `feat/fortuna-ingestion-fix`; offline príprava natívneho handshake: `feat/fortuna-native`, baseline `4f9f63e`) · Adaptér: `surebet/bookmakers/fortuna/` · Kontrakt: `surebet-odds/1`

## Rozsah a vstupy

Overuje sa port Fortuny z vetvy `feat/fortuna-complete` @ 9dd4b90 na adaptér nad kontraktom `surebet-odds/1`, rozšírenie o pravidlá produkčného providera `surebet/providers/fortuna.py` a dokumentácia (`INTEGRATION.md`, `COVERAGE.md`). Vstupy: kód adaptéra (`surebet/bookmakers/fortuna/{__init__,mapping,adapter,hub_source,tests,tests_hub}.py`), natívne balíky (`surebet/fortuna/*`), zberná vrstva (`surebet/ingestion/*`), hub/receiver (`surebet/fortuna_feed/*`), konfigurácia (`surebet/config.py`), záznamy vo `surebet/fortuna/fixtures/` (golden detail 1 706 trhov / 2 796 výsledkov, overview dávky, dve WS session) a architektúra (`docs/ingestion-architecture.md`). Žiadny nový zber z reálnej stránky.

## Spôsob objavovania

Autonómne, čítaním kódu, záznamov a dokumentácie a spúšťaním výhradne offline/localhost príkazov. Protokol a limity boli prevzaté z kódu (`ingestion/transport/http.py`, `fortuna/live.py`, `fortuna/prematch.py`) a z lokálnych záznamov, nie z reálnej premávky. Správanie skutočnej stránky, jej limity a kapacita zostávajú na samostatnom meraní.

## Diagnóza reálneho behu a opravy (17. 11. 2026)

Vstup bez novej premávky na Fortunu: `ingest_status.json` používateľovho behu v procese (`BOOKMAKERS=fortuna`, `FORTUNA_LIVE=1`) a lokálne API bežiaceho inšpektora (127.0.0.1:8790). Príčiny a opravy sú v `INTEGRATION.md`, „Diagnóza reálneho behu“; čísla behu v `COVERAGE.md`, „Čerstvosť a obnova“.

| Nález | Dôkaz | Oprava |
|---|---|---|
| LIVE: handshake WS z Pythonu odmietnutý HTTP 403, runtime sa zastavil | `last_error WebSocketBadStatusException: HTTP 403`, `terminal_reason ws_http_403`, `synced 0 / tracked 178` | neobchádza sa; zdravie teraz `blocked` s dôvodom (predtým skryté za „LIVE runtime nebeží“); LIVE cez browser zber |
| obnova zoznamov vyhladovala detaily | 118 zo 119 požiadaviek poslednej minúty = `matches`; kolo 8: 153 štruktúrnych z 242 | objavovanie vs. obnova podľa TTL, odklad + žetóny (`prematch.py`) |
| deklarované „trhy“ = počet zápasov | `totalMarketCount` je 0/1; deklarované 1 996 = zápasy 1 996 | `declared["markets"]`/`declared_markets` odstránené |
| menovateľ športov/súťaží s LIVE ponukou | 188 zápasov `other_kind` mimo PREMATCH kanála | menovateľ zo známych PREMATCH zápasov |
| „~11 913 zmien/min“ | Fortuna 95,5/min (184 `event_new`, 4 `event_start`, 3 `event_removed`, 0 pohybov kurzu za 120 s); zvyšok globálneho feedu je TIPOS LIVE | žiadna (nie je to chyba Fortuny) |

## Natívny handshake – nové offline overenie (17. 11. 2026)

Zmena: `_default_ws_factory` vynechá Origin a odošle pravdivý UA; `probe.r10` používa tú istú factory. Stav a log neúspešného HTTP upgrade obsahujú iba allowlist verejných hlavičiek a veľkosť tela. Obsah odpovede, cookies, autorizácia a text výnimky sa nezapisujú. Explicitné `CF-Mitigated: challenge` zastaví runtime aj pri HTTP 200. V tejto prípravnej fáze sa limity PREMATCH/LIVE a zber/mapovanie nemenili.

Regresie najprv zlyhali na pôvodnom správaní: automatický Origin, chýbajúca `handshake_failure` a pokračovanie z `info` HTTP 200 challenge na WS. Po oprave prešli. Lokálny HTTP server overuje skutočne odoslané hlavičky, jedno odmietnutie a zákaz opakovania; canary v tele a zakázaných hlavičkách sa nesmie dostať do stavu ani logu. Existujúca regresia stiahnutia cien teraz zahŕňa aj challenge na `info` a handshake.

| Overenie tejto vetvy | Python | Pozorovaný výsledok |
|---|---|---|
| `python -m surebet.tests` | 3.11.15 aj 3.14.9 | rc 0; Fortuna LIVE 22 scenárov, vrátane nových regresií; aj existujúce testy inšpektora |
| `python -m surebet.fortuna_validation.tests` | 3.11.15 aj 3.14.9 | rc 0, všetky offline regresie prešli |
| `python .omp/skills/bookmaker-integration/scripts/check_integration.py fortuna` | 3.11.15 aj 3.14.9 | rc 0, 15 riadkov evidence, stale 0; mapovanie a tabuľka pokrytia sa nemenili |
| izolované `python -m surebet.main --demo --once`, prázdne všetky štyri `TELEGRAM_*` | 3.11.15 aj 3.14.9 | rc 0, 4 zápasy / 4 surebety / 4 správy iba do konzoly |
| `python -m surebet.fortuna.e2e`, HTTP a WS iba na localhost | 3.11.15 aj 3.14.9 | rc 0; PREMATCH 59 zápasov s detailom aj fallbackom; LIVE 41 trhov / 135 výsledkov / 19 suspendovaných, 88 zaznamenaných správ; reconnect vyžaduje novú snímku |
| skutočné CLI `BOOKMAKERS=fortuna FORTUNA_LIVE=1 python -m surebet.ingestion serve` + samostatné `surebet.inspector --only-export`, transporty presmerované iba na `devmock` localhost; oba limity 0,5 s, posunutý iba čas zaznamenaných zápasov | 3.14.9 | PREMATCH použiteľný: 1 šport / 9 súťaží / 59 zápasov / 177 trhov / 472 výsledkov, pending 0, expirované trhy 0, vek potvrdenia medián 16,2 s / max 30,8 s. LIVE použiteľný: 1 zápas / 41 trhov / 135 výsledkov (116 ponúkaných), vek 1,2 s; 30 neklasifikovaných trhov zachovaných. Inšpektor exportuje 59 PREMATCH / 1 LIVE Event, LIVE finálne ceny `{1: 1.2, 2: 3.6}`; WS bez Origin; oba procesy rc 0 |

Z `fortuna/e2e.py` odstránená zastaraná rovnosť `Quote.expires == updated + 120`: most už platnosť skracuje aj lehotou zdravia zdroja (`bridge._event`), preto nejde o všeobecnú záruku. Produkčné správanie expirácie sa nemenilo.

Vyššie uvedená sada je offline/localhost overenie pred živým meraním. R9 v tejto fáze ešte nebola povolená; jej následné samostatné povolenie, výsledok a zmena predvoleného PREMATCH výkonu sú uvedené nižšie.


## Natívny zber – autorizované živé overenie (17.–18. 11. 2026)

Používateľ výslovne povolil reálne testovanie. Žiadne obchádzanie ochrany, Chrome, rozšírenie, browser UA ani prihlasovanie. Odmietnutie 401/403/429 alebo challenge znamená STOP; v tejto úvodnej fáze PREMATCH aj LIVE REST odstup zostal 0,5 s. R9 v nej ešte neprebehla.

- **L1:** jeden `GET https://ws-offer.ifortuna.sk/stomp/info`, HTTP 200, 67,3 ms; verejné metadáta `websocket=true`, `cookie_needed=true`, `origins=["*:*"]`. Samotné `cookie_needed` nedokazuje potrebu prihlásenia.
- **L2:** jeden natívny WS, STOMP `CONNECTED`, dva globálne odbery, prijaté správy. Potom čisté zastavenie bez opakovania či odmietnutia. Zámerne ešte nešlo o dôkaz detailných cien.
- **Celý CLI:** 303,41 s vrátane zastavenia, Python 3.14.9; `BOOKMAKERS=fortuna FORTUNA_LIVE=1 python -m surebet.ingestion serve`, bez športových filtrov, plus samostatný `surebet.inspector --only-export`. Iba lokálne porty exportu/inšpektora boli zvolené voľné; upstreamy boli skutočné Fortuna REST/WS. Oba procesy rc 0.

Posledné odčítanie **inšpektora** v tomto behu (približne t + 299 s; dynamická ponuka):

| Metrika | PREMATCH | LIVE |
|---|---:|---:|
| Použiteľnosť zdroja | áno, degraded | áno, connected |
| Zozbierané / známe zápasy | 172 / 1 979 | 104 / 114 |
| Zozbierané športy / súťaže | 11 / 41 | 10 / 47 |
| Trhy / výsledky | 5 448 / 13 174 | 4 159 / 8 309 |
| Čakajúce zápasy | 1 807 | 2 |
| Expirované trhy | 0 | 0 |
| Vek potvrdenia: medián / maximum | 58,9 / 103,3 s | 1,4 / 1,4 s |
| Event / Quote pre engine cez skutočný most | 156 / 1 211 | 82 / 584 |

Vek LIVE potvrdenia vychádza z kontinuity prijímaného socketu, **nie** z času poslednej zmeny každej ceny ani z merania end-to-end latencie.

Posledná uložená diagnostika runtime bola staršia než odčítanie inšpektora (približne t + 276 s): jeden WS, žiadny reconnect/terminálna chyba, 114 detailných odberov, 248 úspešných LIVE REST snímok a nula chybných; prijatých 44 381 `market_update`, 7 932 `market_delete`, 312 aktualizácií a 9 odstránení zápasu. Parser nehlásil neplatný LIVE trh/výsledok/kurz. Stav zahŕňal aj 10 zápasov `has_markets_false`, preto počet použiteľných nemusí dosiahnuť počet objavených. Neoverené významy zostali v kontrakte: inšpektor mal 3 844 neklasifikovaných LIVE trhov. Transport inšpektora: jedna snímka a 296 delt na zdroj, nula medzier/resyncov.

REST reconciliácia odstránila 64 trhov v 108 obnovách. Nie je to dôkaz bezstratového WS ani presne zmeranej lehoty odstránenia: bez sekvencie trhu zostáva potrebná reconciliácia a konzervatívne blokovanie konfliktu REST/WS.

PREMATCH diagnostika: dopyt 2,67 req/s oproti kapacite 2 req/s; predpoklad samotného prechodu 1 975 detailov 987,5 s **bez** objavovania a obnovy. Posledná minúta 119× HTTP 200, 1,983 req/s, p95 101,4 ms; za dovtedajší beh boli aj dve 404 zoznamov zápasov. Päťminútové meranie nepotvrdilo úplný prvý prechod ani plošnú čerstvosť. Ostatné nezbierateľné typy ponuky a významové medzery naďalej platia podľa `COVERAGE.md`.

**Konkrétne ceny cez celý reťazec (18. 11.):** samostatný 125,73-sekundový CLI/inšpektor beh iba pre stolný tenis zachytil 4 579 zmien ceny rovnakého `(fixture_id, market_id, selection_id)` medzi lokálnymi odčítaniami kontraktu, pri otvorených výsledkoch a novom transporte `WS:ws-market`. Ide o pozorované prechody, nie počet jedinečných výsledkov ani všetkých správ. Napríklad `ufo:mtch:1xt-0w9` / `ufo:mkt:1xt-0w9-03l`: výsledok `ufo:opt:1xt-0w9-03l-00` sa zmenil z 1,75 na 1,95 a opačná strana z 1,95 na 1,75; `/api/raw` samostatného inšpektora potvrdilo nové ceny 1,95 / 1,75 aj WS pôvod. Na konci 128/128 PREMATCH a 15/16 známych LIVE zápasov, 494 LIVE trhov / 1 054 výsledkov, pending 0, žiadne expirované trhy; most dal 15 LIVE Event / 30 Quote. Oba procesy rc 0, žiadne odmietnutie. Toto je športovo ohraničený dôkaz aktualizácie, nie dôkaz plošného pokrytia.

Verejné reporty mimo repozitára: `/tmp/fortuna-native-20261117-live-report.json` a `/tmp/fortuna-native-20261118-price-proof-final.json`. Dva skoršie pomocné price-observer behy používali nesprávny filter reprezentácie stavu/transportu; ich nulový výsledok nie je dôkaz ticha WS. Opravený pozorovateľ používa kontraktové `open` a natívny pôvod `WS:…`; produkčný collector sa kvôli tomu nemenil.

**Záver 403:** nový spoločný variant „bez Origin + pravdivý UA“ fungoval. Historickú príčinu nemožno pripísať jednej z týchto zmien; nebol vykonaný ablačný test ani zopakované odmietnutie. Úplné a celodenné pokrytie zostáva neoverené; PREMATCH R9 následne prešla po samostatnom povolení (nižšie).

## Autorizovaná PREMATCH kapacita – R9 (18. 11. 2026)

Rozpočet bol najviac 20 objavovacích a 240 detailných GET, do 8 req/s / 4 súbežných požiadaviek. Žiadny ďalší collector nebežal. Skutočne 9 + 240 = **249 GET**, všetky HTTP 200, celkom 66,71 s, bez odmietnutia, challenge, timeoutu alebo degradácie p95. Vzorka: 12 zápasov, po štyri z futbalu, tenisu a basketbalu; opakované detaily mali priemer približne 22 kB, teda nejde o záťažový test najväčších detailov.

| Strop req/s | Súbežnosť | Detaily | Nameraná rýchlosť štartov req/s | p50 ms | p95 ms |
|---|---|---|---|---|---|
| 2 | 1 | 60 | 1,987 | 85,863 | 115,622 |
| 4 | 2 | 60 | 3,946 | 75,089 | 114,408 |
| 6 | 4 | 60 | 5,881 | 75,384 | 112,319 |
| 8 | 4 | 60 | 7,782 | 76,205 | 109,911 |

Odporúčanie existujúcej sondy: polovica súbežnosti a dvojnásobný odstup posledného čistého kroku → `FORTUNA_WORKERS=2`, `FORTUNA_MIN_INTERVAL=0.25`, najviac 4 req/s. To sú nové predvolené hodnoty v `config.py`/`.env.example`; existujúca `.env` sa neprepisuje. Čistý posledný krok je strop merania, nie maximum servera ani povolenie automaticky ďalej zrýchľovať. LIVE REST zostáva najviac 2 req/s.

Pred meraním sa opravila sonda: pôvodný `_ramp_step` odoslal celý vopred naplánovaný krok aj po odmietnutí. Deterministická regresia najprv zlyhala (po prvom 401 vykonala šesť volaní), po oprave prešla na oboch Python verziách pre 401/403/429/500/timeout/neplatný JSON. Teraz sa dopĺňa len okno rozbehnutých požiadaviek a po STOP sa fronta už nedopĺňa. Report: `/tmp/fortuna-native-20261118-r9-report.json`.

## Autorizovaný celý natívny CLI – PREMATCH 4 req/s (18. 11. 2026)

Skutočný `python -m surebet.ingestion serve` s `BOOKMAKERS=fortuna FORTUNA_LIVE=1`, bez filtrov športov, a samostatný `python -m surebet.inspector --only-export` bežali **1 172,86 s vrátane ukončenia**. PREMATCH: odstup 0,25 s / 2 workery; LIVE REST: 0,5 s / 2 workery; jeden natívny WebSocket, žiadny prehliadač ani prihlasovacia session. Obe aplikácie skončili riadnym SIGINT s kódom 0.

Rozpočet dodržaný: **6 099 GET z povolených 7 500**, jeden WS upgrade; 6 089 HTTP 200 a 10 HTTP 404 na katalógových cestách športov/turnajov (nie na detailoch). Bez 401/403/429/5xx, challenge, timeoutu alebo iného STOP. Počítanie a okamžitý STOP vynucoval dočasný guard mimo aplikácie; pred behom bol offline overený pre vyčerpanie rozpočtu, odmietnutie/challenge aj druhý upgrade.

Koncový pohľad **Odds Inspector** (`final_diag.sources` v reporte; natívny stavový súbor je o niekoľko sekúnd starší):

| Ukazovateľ | PREMATCH | LIVE |
|---|---|---|
| Zdroj | usable, ok | usable, connected |
| Športy so zozbieranými zápasmi | 24 | 11 |
| Súťaže so zozbieranými zápasmi | 366 | 44 |
| Zozbierané / známe zápasy | 2 125 / 2 125 | 120 / 127 |
| Trhy | 128 462 | 2 167 |
| Výbery | 290 257 | 5 909 |
| Aktuálne ponúkané výbery | 290 029 | 5 387 |
| Čakajúce zápasy | 0 | 3 |
| Expirované zápasy / stale trhy | 0 / 0 | 0 / 0 |
| Vek potvrdenia: medián / maximum | 606,6 / 902,8 s | 1,2 / 1,2 s |
| Neklasifikované, ale zachované trhy | 111 801 | 1 992 |
| Engine: použiteľné Event / Quote | 1 590 / 28 337 | 99 / 332 |
| Snímky / delty na zdroj | 1 / 1 156 | 1 / 1 156 |
| Medzery / resync / nedostupný export | 0 / 0 / 0 | 0 / 0 / 0 |

Prvé pokrytie všetkých vtedy známych PREMATCH zápasov detailom: natívne **807,5 s**, inšpektor ho zachytil po **809,4 s** (približne 13,5 min). Posledný natívny stav: dopyt 3,284 req/s, kapacita 4 req/s, `overloaded=False`; za posledných 60 s 3,9 req/s a p95 HTTP 113,3 ms. Sedem detailov bolo tesne po plánovanom termíne obnovy (najviac 1,8 s), nie po expirácii. Celkové PREMATCH p95 veku detailu bolo 864,3 s; globálny vek je zmes obnovovacích pásiem a úvodného prechodu, nie latencia zmeny ceny.

LIVE: jedno STOMP spojenie, žiadny reconnect, 1 256 úspešných REST snímok / 0 zlyhaní; 147 791 prijatých `market_update`, 15 669 `market_delete` a 39 `fixture_delete`. Ide o počty správ, nie jedinečných zmien cien. Reconcile odstránil ďalších 454 trhov; to **nepotvrdzuje bezstratový upstream** a REST dorovnanie zostáva potrebné. Natívny stav evidoval aj 23 AMBIGUOUS trhov a 6 zápasov s `has_markets_false`; tieto počty sú z iného okamihu než koncový Inspector a nevysvetľujú presným súčtom rozdiel 120/127. LIVE vek potvrdenia je potvrdenie kontinuity socketu, nie nezávisle zmeraná latencia zmeny ceny.

**Rozsah tohto historického behu nebol celá Fortuna.** Katalóg mal 38 položiek športov, z nich 28 s `MATCHES`; vtedajšia cesta nezbierala 10 non-MATCHES športov a 29 non-MATCHES súťaží. PREMATCH 2 125/2 125 znamená objavené oprávnené zápasy, nie outright stávky ani nezávislý menovateľ celého webu. LIVE mal koncovú medzeru 7 položiek; do dnešného auditu sa nezachoval spoločný zoznam natívnych ID z REST a exportu, preto ju nemožno spätne priradiť jednotlivým zápasom.

Report `/tmp/fortuna-native-20261118-capacity-report.json`, počítadlá `/tmp/fortuna-native-20261118-capacity-audit.json`, audit ciest/stavov `/tmp/fortuna-native-20261118-capacity-audit.jsonl`. Collector: 0 warnings / 0 errors; Inspector: 1 warning / 0 errors (text warningu pomocný report nezachoval), koncové transportné počítadlá bez medzery/resync/nedostupnosti. Aktuálna offline matica a historické výsledky baseline sú oddelené v nasledujúcej sekcii.

## Autorizovaná kontrola vetiev PREMATCH (19. 11. 2026)

Dve ohraničené kontroly vykonali spolu 16 GET (12 + 4), všetky HTTP 200, najviac 1 req/s,
bez WebSocketu. Koreň PREMATCH katalógu mal 41 športov: 20 `MATCHES`, 9 `MATCHES`/`OUTRIGHTS`,
1 iba `OUTRIGHTS` a 11 `RACES`. Súčet `fixturesCount` bol 2 579 položiek všetkých režimov,
nie nezávislý počet spracovaných PREMATCH udalostí.

| Odpoveď | Dôkaz |
|---|---|
| `/tournament/{id}/outrights` | `ufo:otrt:22d-000` v outright-only turnaji (1 trh, 15 výberov); `ufo:otrt:1vv-000` v zmiešanom (1 trh, 10 výberov, stále `PREMATCH` aj po čase začiatku). |
| `/sport/{id}/races` | Hierarchia kategórií/súťaží a 2 PREMATCH dostihy v `ufo:sprt:29`; iný šport `ufo:sprt:13` vrátil 11 súťaží a 60 PREMATCH dostihov. |
| `/markets/api/v1_0/fixture/{id}/markets` | Dva dostihové detaily mali 3 trhy/30 výberov a 2 trhy/14 výberov; v oboch boli aj trhy mimo overview. Rovnaká cesta fungovala pre oba outrighty. |
| `/live/sports` | Všetkých 16 vtedy kladných športov (132 deklarovaných položiek) malo iba `MATCHES`. Neoveruje budúce LIVE outrighty alebo dostihy. |

Natívny PREMATCH používa samostatné autoritatívne zoznamy a existujúci scheduler bez zmeny tempa.
Outrighty a dostihy sa exportujú s dostupnosťou a cenami, ale bez sémantiky pre arbitráž.
Offline regresia `test_non_match_catalogue_uses_independent_authoritative_lists` pokrýva aj odstránenie
iba z vlastnej vetvy a bežný detail po čase začiatku. Pri LIVE je REST snímka viazaná na rezerváciu
aktuálnej relácie: neskorý úspech ani chyba z predošlého socketu nemení nové dáta či backoff
(`test_runtime_discards_snapshot_from_previous_session`).

## Autorizovaný prevádzkový audit s nezávislými REST kontrolami (19. 11. 2026)

Natívny PREMATCH aj LIVE runner, `/odds/v1`, samostatný Odds Inspector `5077ff8`, bez prehliadača.
Koniec po 1 193,5 s: 6 797 z povolených 7 200 GET vrátane kontrol (4 616 PREMATCH, 2 181 LIVE;
6 786 × HTTP 200, 11 katalógových 404), dva WS upgrady, najviac jeden súčasne. Bez odmietnutia,
challenge, timeoutu alebo neplánovaného odpojenia. Živé meranie prebehlo **pred** opravou striedania
LIVE katalógu a snímok a sprísnením validácie; druhý audit nižšie meral stav po týchto opravách.

| Nezávislá kontrola | PREMATCH | LIVE |
|---|---:|---:|
| Katalógové GET a udalosti daného režimu | 583; 2 472 (z 2 593 všetkých režimov) | 99; 137 |
| Športy / súťaže s udalosťou daného režimu v referencii | 35 / 462 | 14 / 74 |
| Z referencie v exporte pri porovnaní | 2 457 | 109 |
| Chýbajúce referenčné / navyše v exporte | 15 / 12 | 28 / 2 |
| Detailné vzorky; referenčné trhy / výbery | 17; 367 / 1 181 | 8; 224 / 612 |
| Trhy iba v referencii / iba v Inspectore | 8 / 8 | 5 / 14 |
| Zhoda porovnateľných ponúkaných cien a stavov | 1 163 / 1 173 | 512 / 530 |
| Koncový Inspector: udalosti / športy / súťaže | 2 469 / 35 / 463 | 112 / 13 / 61 |
| Koncový Inspector: trhy / výbery | 183 665 / 412 704 | 2 284 / 6 484 |

Odlišné časy požiadaviek a exportu nie sú simultánny snímok. Nezávislá enumerácia používala rovnaké
verejné rozhrania, nie interný stav collectora; neobíde obmedzenia ani nezistiteľné vetvy týchto rozhraní.
PREMATCH referencia našla aj 121 položiek v LIVE režime, oddelených od menovateľa. Export obsahoval
všetkých 91 outrightov, všetkých 67 dostihov a 35/35 športov s PREMATCH udalosťou; spoločných súťaží
bolo 461/462. Z 15 chýbajúcich udalostí malo 11 katalógový `hasMarkets=false`. Štyri ACTIVE s trhmi:
`ufo:mtch:1xv-1qx` a `ufo:mtch:1xv-1r5` dostali HTTP 200 na detaile (telo v audite nie je,
príčina neznáma). `ufo:mtch:1xv-0n0` medzi čítaním referencie a porovnaním prešiel uvedeným
časom štartu, čo je doklad prechodu v čase, nie dôkaz LIVE zaradenia. Pre `ufo:mtch:1xu-2vo`
collector po 404 na `/tournament/ufo:tour:0x-0ir/matches` pri 116,3 s zoznam do konca znovu
nenačítal; referencia dostala HTTP 200 pri 782 s. Tento prípad má medzeru v obnove katalógu.
Offline regresia `test_positive_tournament_rechecks_empty_matches_on_parent_refresh` reprodukuje
rovnaký rozpor aj bez zmeny počtu turnaja. Oprava po ďalšej kladnej odpovedi nadradeného katalógu
zopakuje `matches` pri zachovaní pôvodného HTTP stropu. Nejde o dôkaz, že 404 sama bola chybná.
Všetkých osem rozdielnych PREMATCH trhov bolo na `ufo:mtch:1xq-0zy`. Deväť kontrolných detailov z
non-MATCHES (6 outrightov, 3 dostihy) malo zhodné ID trhov a výberov. V spoločných trhoch oboch
režimov nechýbalo ID výberu; pri trhoch iba v referencii chýbalo 8 PREMATCH a 10 LIVE výberov.

LIVE collector objavil **137/137** referenčných ID. Na konci nezávislej enumerácie z 28 mimo exportu
boli štyri už odstránené, osem bez kvalifikovanej snímky, štrnásť iba s `hasMarkets=false` a dve
bez snímky aj s týmto príznakom. Deväť zo 74 referenčných súťaží v tomto porovnaní nebolo v exporte.
Kontrolné REST detaily ukázali päť trhov iba v referencii (štyri na `ufo:mtch:1xs-07p`, jeden
na `ufo:mtch:1xu-05m`). Rozdiely nevysvetľujeme automaticky ako chybu mapovania ani ako očakávanú
zmenu ponuky. Krátky beh utiahol špičku **142 súčasných trhových odberov** bez dosiahnutia
konfiguračného stropu; 10 prechodov LIVE katalógu, 1 239 REST snímok pre 184 rôznych ID a 800
reconcile (338 odstránení trhov). Nejde o potvrdenie 500 odberov ani bezstratového streamu.

**Obnova:** úmyselné lokálne odpojenie aktívneho WS pri t+433 s. Collector označil LIVE za
nepoužiteľný do 0,71 s a pozorovaný Inspector do 1,71 s. Nový HTTP 101 po 6,11 s; dve čerstvé
udalosti po 8,75 s v collectore a po 9,76 s v Inspectore. Po 122,6 s bolo v collectore 118
použiteľných udalostí. Trvalá história Inspectora obsahovala 89 331 `price_up`, 83 651 `price_down`,
28 060 `sel_status`, 281 `event_removed`, 14 383 `market_removed`, jeden `src_unusable` a dva
`src_usable`. Počty zahŕňajú zmeny pri opätovnom snímkovaní; nie sú počtami nezávisle
overených pohybov cien u stávkovky.

**PREMATCH plánovanie:** prvý detail začal pri 144,9 s; prvá vzorka bez čakajúceho oprávneného
detailu pri 916,3 s (predošlá pri 886,9 s ešte 31 čakala). Do 916,3 s začalo 2 536 detailov a
761 katalógových GET collectora, vrátane opakovaní. Pri 2 472 položkách je dolná hranica iba
pre detaily 618 s pri 4 req/s. V závere vek detailu p50 573,7 s, p95 875,8 s, max 1 040,2 s,
0 po termíne, 0 expirovaných, dopyt 3,587 req/s. Z 2 499 rôznych detailov sa 443 čítalo aspoň
dvakrát; globálny vek nie je interval obnovy ani priamo porovnateľný s historickými 606,6 s.
Celé opakované PREMATCH prechody, denná špička a 24 hodín neboli preukázané.

**Potvrdená brzda:** v piatich bežných LIVE prechodoch boli medzi štartmi plánovaných snímok
medzery 43,8–74,6 s. Nový plánovač posiela splatné snímky aj medzi katalógovými GET pri spoločnom
strope 2 req/s; pri dvoch workeroch necháva kapacitu pre katalóg. Katalóg začatý pred novšou WS
správou už nezvráti jej dostupnosť ani neodstráni udalosť. Dôkaz: `test_runtime_initial_snapshot_progresses_during_catalogue_refresh`,
`test_older_catalogue_does_not_reverse_live_market_availability`, lokálny E2E a druhý audit pre časovanie.
PREMATCH tempo ani TTL sa kvôli agregovanému mediánu nemenili.

Lokálne dôkazy v ignorovanom `assets/fortuna-operational/20261119-short/`: `operational.jsonl`
(fyzické požiadavky, natívne ID a kontroly pred/po exporte), `inspector_history/FortunaSK.sqlite`
(trvalá história).

## Druhý autorizovaný prevádzkový audit (19. 11. 2026)

Collector `30fad35` a nezmenený Odds Inspector `5077ff8`, bez prehliadača. Za 1 193,3 s bolo
6 928 GET (4 611 PREMATCH, 2 317 LIVE, vrátane kontrol: 6 907 × 200, 21 × 404) a dva plánované
HTTP 101, najviac jeden aktívny WS. Koniec podľa rozpočtu, bez refusal/challenge/timeoutu,
Inspector rc 0. Toto meranie ešte neobsahovalo opravu obnovy pozitívneho MATCHES turnaja `b342fa2`.

| Nezávislá kontrola | PREMATCH | LIVE pred cut | LIVE po cut |
|---|---:|---:|---:|
| Katalógové GET; ID referencie | 587; 2 496 | 111; 136 | 103; 133 |
| Referenčné športy / súťaže s udalosťou daného režimu | 34 / 465 | 14 / 88 | 14 / 80 |
| Spoločné ID v exporte; spoločné športy / súťaže | 2 483; 34 / 465 | 123; 13 / 78 | 118; 13 / 75 |
| Oproti referencii chýba / navyše | 13 / 2 | 13 / 2 | 15 / 3 |
| Kontrolné detaily; trhy / výbery v referencii | 20; 454 / 1 331 | 8; 236 / 586 | 8; 294 / 777 |
| Trhy iba v referencii / iba v Inspectore | 0 / 0 | 0 / 39 | 0 / 0 |
| Zhodná porovnateľná cena a stav | 1 258 / 1 331 | 562 / 562 | 739 / 739 |

- **Rozsah:** export obsahoval 85/85 outrightov a 75/75 dostihov. V kontrolných detailoch nebolo
  chýbajúce referenčné ID výberu. Ide o vzorky, nie dôkaz úplnej zhody všetkých detailov, a
  nezávislá enumerácia nie je simultánny snímok (približne 8–128 s od čítania LIVE udalosti,
  255–440 s pri chýbajúcich PREMATCH ID). Po jednej katalógovej 404 v referencii LIVE po cut aj
  PREMATCH nemožno z uvedených menovateľov odvodzovať neprístupnú ponuku.
- **LIVE medzery:** objavené všetky ID 136/136 a 133/133. Pri kontrolných HTTP 200 bolo prázdnych
  11/13 detailov pred cut a 13/15 po cut. Neprázdne: `ufo:mtch:1xu-2ii` (30 trhov / 64 výberov)
  a `ufo:mtch:1xu-2x6` (27 / 80; pri porovnaní bez kvalifikovanej snímky) pred cut;
  `ufo:mtch:1xu-2uc` (5 / 10; bez kvalifikovanej snímky) a `ufo:mtch:1xu-04f` (17 / 41;
  `hasMarkets=false`) po cut. Prvý, tretí aj štvrtý sa objavili v neskoršom exporte;
  `ufo:mtch:1xu-2x6` nie. Neskoršia dostupnosť nepripisuje stav v okamihu prvého porovnania
  mapovaniu, odberu alebo upstreamu. Historických sedem z behu 120/127 naďalej nemá doložené ID.
- **PREMATCH medzery:** z 13 kontrolovaných chýbajúcich ID bolo 11 detailov HTTP 200 prázdnych
  (deväť už malo `hasMarkets=false` v referencii). `ufo:mtch:1xu-2sp` (6 / 14) bol pri porovnaní
  v natívnom katalógu už LIVE. `ufo:mtch:1xu-01a` (77 / 166) mal skorší natívny PREMATCH detail,
  ale po deklarovanom štarte ho už nemal v PREMATCH zozname a natívny collector čítal LIVE detail.
  Samotný detail endpoint režim vo výsledku neoddeľuje; nejde o dôkaz trvalej chyby objavovania.
  Natívna úplnosť katalógu zostala `false` pre rozpor počtov zmiešaného turnaja `ufo:tour:0w-00i`,
  aj keď súčet prijatých ID v danej vzorke bol 8 a nadradený katalóg tiež hlásil 8.
- **LIVE kapacita a obnova:** vrchol 148 trhových odberov bez overflow (odoslané odbery, nie
  samostatné ACK), 1 076 úspešných REST snímok, 10 katalógových prechodov a 338 odstránení trhov
  podľa REST. V desiatich meraných oknách prechodov už neboli pôvodné 44–75 s medzery: maximum
  medzi štartmi snímok v jednotlivých oknách 1,9–4,0 s; prechody trvali 71–121 s vrátane
  súbežného detailu a kontrol. Po cut pri t+432,1 s collector nepoužiteľný do 0,74 s, Inspector
  do 1,92 s, nový HTTP 101 po 7,65 s, prvá nová udalosť v Inspectore do 9,78 s; 118 v collectore
  po ~153 s. Bez dôkazu 500 odberov, doručenia každej WS zmeny a celodennej špičky.
- **PREMATCH časovanie:** prvý detail ~149 s, medzi 914,7 s a 944,8 s dobehol prvý detail všetkých
  vtedy oprávnených 2 484 ID. Do 944,8 s prebehlo 2 534 požiadaviek na detaily a 768 požiadaviek
  na katalóg collectora. Počas nábehu Inspector vzorkoval až 243 udalostí so starším potvrdením
  než `max_age`; na konci 0, ale collector ešte evidoval 76 po termíne obnovy. Koncový vek detailu
  p50/p95/max 592,5 / 904,8 / 1 042,2 s, dopyt 3,051 req/s pri strope 4.
  Opakovaný detail má 360 z 2 530 načítaných ID; 20 min nestačí na viac úplných cyklov.
- **Inspector na konci:** PREMATCH 2 494 udalostí / 34 športov / 468 súťaží / 195 130 trhov /
  437 447 výberov; LIVE 128 / 13 / 77 / 3 311 / 9 430. LIVE história zapísala 119 187 zvýšení,
  113 337 znížení cien, 29 060 zmien stavu výberu, 352 odstránení udalosti a 15 223 odstránení
  trhu vrátane následkov resnapshotu. Jeden `src_unusable`, dva `src_usable`, história bez diery.

Lokálne dôkazy: `assets/fortuna-operational/20261119-postfix/operational.jsonl` a
`assets/fortuna-operational/20261119-postfix/inspector_history/FortunaSK.sqlite`.

## Prerušený dlhý beh (19. 11. 2026)

Na žiadosť používateľa zastavený po 30 min 4 s; nahrádza ho samostatný hodinový test.
Prerušený úsek nie je výsledok 24-hodinovej skúšky. Záznam má 9 824 dokončených GET
(6 340 PREMATCH a 3 484 LIVE; 9 812 × 200, 12 × 404) a jeden úspešný HTTP 101.
Do zastavenia bez zaznamenaného odmietnutia, challenge alebo timeoutu; plánovaný reconnect
neprebehol. Po zastavení oba lokálne porty prestali počúvať.

Posledná vzorka (t+1 752,4 s): Inspector použiteľný v oboch režimoch, 0 expirovaných.
PREMATCH 2 486 detailov z 2 486 vtedy oprávnených udalostí, ale `discovery_complete=false`
pre rozpor počtov turnaja `ufo:tour:0w-00i`. LIVE 111 udalostí, 118 trhových odberov
(vzorkovaná špička 128), bez lokálneho pretečenia.

Nezávislé katalógové čítanie: PREMATCH v exporte 2 487/2 498 (34/34 športov a 468/468
súťaží, 85/85 outrightov a 75/75 dostihov); 10 z 11 chýbajúcich ID malo neskôr prázdny
detail HTTP 200, `ufo:mtch:1xv-21q` neskôr jeden trh / štyri výbery. LIVE objavených
120/120 ID, v exporte 112/120 (14/15 športov a 66/71 súťaží). Všetkých osem chýbajúcich
LIVE ID malo neskôr prázdny detail HTTP 200. Vzorka 20 PREMATCH detailov (473 trhov /
1 374 výberov) a 8 LIVE (243 / 623) nemala chýbajúce referenčné ID trhu ani výberu. Ceny
a stavy sa pri rôznych časoch čítania zhodovali v 1 365/1 374 PREMATCH a 583/584
porovnateľných LIVE výberoch; 36 trhov bolo iba v LIVE Inspectore.

Lokálne dôkazy: `assets/fortuna-operational/20261119-soak/operational.jsonl` a
`assets/fortuna-operational/20261119-soak/inspector_history/FortunaSK.sqlite`.

## Autorizovaný hodinový test (19. 11. 2026)

Natívny collector vrátane `b342fa2` a neupravený Odds Inspector `5077ff8`. Rozpočet najviac
21 600 GET, 4 PREMATCH + 2 LIVE req/s, najviac dve súbežné GET na režim a jeden aktívny WS.
Koniec podľa plánu po 3 597,4 s: 16 844 GET (10 979 PREMATCH, 5 865 LIVE; 16 803 × 200,
41 × 404, všetky 404 v katalógu), dva HTTP 101, jeden zámerný cut, bez odmietnutia, challenge
alebo timeoutu. Collector aj Inspector rc 0, po skončení bez lokálnych poslucháčov.

| Nezávislá kontrola | PREMATCH | LIVE pred cut | LIVE po cut |
|---|---:|---:|---:|
| Katalógové GET; referenčné ID daného režimu | 588; 2 494 | 87; 101 | 82; 104 |
| Spoločné ID v exporte | 2 477 | 91 | 90 |
| Športy v spoločných ID / v referencii | 34/34 | 15/15 | 12/14 |
| Súťaže v spoločných ID / v referencii | 469/471 | 59/64 | 51/58 |
| Oproti referencii chýba / navyše | 17 / 4 | 10 / 3 | 14 / 1 |
| Kontrolné detaily; trhy / výbery v referencii | 20; 442 / 1 304 | 8; 263 / 687 | 8; 189 / 485 |
| Trhy iba v referencii / iba v Inspectore | 1 / 30 | 11 / 18 | 0 / 7 |
| Výbery iba v referencii | 2 | 24 | 0 |
| Zhodná porovnateľná cena a stav | 1 263/1 302 | 524/578 | 410/410 |

- **PREMATCH objavovanie a export:** všetkých 85 outrightov a 75 dostihov z referencie v exporte.
  Z 17 chýbajúcich zápasov malo 13 pri neskoršej kontrole prázdny detail HTTP 200. Zvyšné štyri:
  `ufo:mtch:1xr-0i1` (5 trhov / 12 výberov) a `ufo:mtch:1xu-0p5` (35 / 96) už boli LIVE;
  `ufo:mtch:1xv-19e` (3 / 8) a `ufo:mtch:1xu-1x5` (1 / 2) chýbali v poslednom natívnom zozname
  svojho turnaja (HTTP 200). Collector ich spracoval po ďalšej obnove, pri konci boli v exporte.
  Dve katalógové 404 vo vlastnom referenčnom prechode obmedzujú jeho menovateľ. Pozitívny
  `ufo:tour:0c-022` po natívnej 404 pri t+691,2 s v ďalšom čítaní vrátil 200 pri t+799,2 s.
- **LIVE objavovanie a export:** collector poznal všetkých 101/101 a 104/104 referenčných ID.
  Pri neskoršej kontrole chýbajúcich ID bolo 8/10 a 12/14 detailov prázdnych (HTTP 200);
  neprázdne `ufo:mtch:1xu-2zd` (1 / 2), `ufo:mtch:1xu-05e` (37 / 127),
  `ufo:mtch:1xr-08v` (18 / 48) a `ufo:mtch:1xu-16f` (1 / 2) sa všetky neskôr objavili
  v Inspectore. `1xu-2zd` a `1xr-08v` v čase následného čítania ešte čakali na použiteľnú
  snímku; ďalšie dve už mali použiteľný obraz. Prázdne čítania nevysvetľujú stav o desiatky
  sekúnd skôr ani pôvodných sedem udalostí z 120/127, ku ktorým chýbajú natívne ID.
- **Hĺbka a ceny:** všetkých 11 chýbajúcich LIVE trhov (24 otvorených výberov) bolo na
  `ufo:mtch:1xu-010`. Boli aj v natívnej REST odpovedi približne 0,2 s pred referenciou;
  v trvalej histórii Inspectora má každé z týchto ID záznam 2,3–11,5 s po porovnaní.
  PREMATCH `ufo:mkt:1xu-004-00h` s dvomi otvorenými výbermi sa v Inspectore objavil o 674,4 s
  neskôr. Toto sú konkrétne odchýlky v čase, nie trvalé straty parsera ani dôkaz zhody celého
  inventára. Nebola zistená chýbajúca voľba v spoločnom trhu v týchto vzorkách.
- **LIVE kapacita a reconnect:** 30 katalógových prechodov, 3 491 úspešných snímok,
  2 854 REST dorovnaní (1 411 odstránených trhov), špička 117 odoslaných trhových odberov,
  0 lokálnych pretečení. Nejde o počet individuálne potvrdených odberov; v kratšom meraní bola
  špička 148. Po cut pri t+1 453,3 s collector nepoužiteľný do 0,33 s, Inspector do 1,38 s,
  nový HTTP 101 po 6,60 s, prvá čerstvá udalosť v Inspectore do 9,62 s; po ~123 s export 97
  LIVE udalostí. História: 278 773 zvýšení a 261 568 znížení ceny, 69 954 zmien stavu výberu,
  537 odstránení udalosti a 38 859 odstránení trhu vrátane následkov obnovy. Jeden
  `src_unusable`, dva `src_usable`, žiadna diera histórie. Napríklad `ufo:opt:1xu-02d-067-00`
  4,10 → 4,15 a `ufo:opt:1xu-02d-07u-01` `open` → `suspended`.
- **PREMATCH nábeh a čerstvosť:** prvý úspešný detail pri t+146,6 s, prvá úplnosť podľa
  collectora pri 818,8 s; vzorka pri 852,4 s mala 2 491/2 491 známych oprávnených udalostí
  s detailom a úplný katalóg (pri 793,2 s ešte nie). Do tej vzorky 2 587 GET na detaily
  a 737 GET na katalóg collectora. Len 2 491 detailov bez navigácie a opakovaní stojí pri
  4 req/s najmenej ~623 s. Na konci dopyt 2,946 req/s pri strope 4, 0 po termíne a 0
  udalostí s expirovaným potvrdením (vzorkované maximum 158 počas nábehu). Vek detailu
  p50/p95/max 2 853,8 / 3 161,4 / 3 445,1 s; medián celej ponuky ovplyvňuje najmä pásmo
  hodinovej obnovy. Toto nie je latencia zmeny ceny ani priame porovnanie s 20-minútovým vekom.
- **Opakovaná obnova rovnakých ID:** od vzorky v 852,4 s po poslednú v 3 591,9 s bolo
  súvisle oprávnených 2 446 z 2 491 udalostí (vzorka približne každú minútu, rovnaké natívne
  ID a prijatie do zberu). 891 dostalo aspoň dve nové aplikované snímky, dve jednu, 1 553
  žiadnu – všetkých 1 553 bolo po celý čas v 3 600 s pásme. V stabilných pásmach 120/300/900 s
  malo aspoň dve nové snímky 9/9, 173/173 a 653/653 ID; mediány pozorovaných medzier
  boli 120,9 / 301,4 / 902,1 s. Tým nie sú overené dva úplné cykly celej ponuky.
- **Posledná vzorka Inspectora:** PREMATCH 2 510 udalostí / 35 športov / 471 súťaží /
  196 418 trhov / 440 588 výberov (všetkých 2 510 vtedy známych oprávnených s detailom);
  LIVE 73 / 12 / 46 / 1 452 / 4 119. Oba zdroje použiteľné, 0 expirovaných; nejde o nezávislé
  simultánne porovnanie celého katalógu. Nad rámec meranej záťaže nie sú overené kapacita
  500 odberov, denná špička, každá WS zmena ani 24-hodinová stabilita.

Lokálne dôkazy: `assets/fortuna-operational/20261119-hour/operational.jsonl` a
`assets/fortuna-operational/20261119-hour/inspector_history/FortunaSK.sqlite`.

## Autorizovaný audit pokrytia a obnovy (20. 11. 2026)

Collector z `af6abdd`, neupravený Odds Inspector `5077ff8`. Nezmenený strop 4 PREMATCH + 2 LIVE GET/s,
najviac dva súbežné GET v každom pruhu vrátane referencie, najviac jeden WS upgrade. Posledná
vzorka bola pri t+2 283,1 s. Neplánovaný `ConnectionResetError` na LIVE spojení spustil dohodnutý
STOP; meranie skončilo pri t+2 286,3 s bez ďalšieho pripojenia či zámerného cutu.
Celkovo 10 798 GET (7 654 PREMATCH, 3 144 LIVE; 10 782 × 200,
16 katalógových × 404), jeden HTTP 101, Inspector rc 0.

### Katalóg a udalosti s kurzami

Nezávislý priechod katalógom a prienik aktívnych ID v OddsStore a Inspectore po jeho skončení.
Katalóg sa číta postupne, nie ako atomická snímka. Druhý menovateľ tvoria HTTP 200 detaily
s aspoň jedným natívnym výberom `OPEN` a kurzom > 1; nie je to počet udalostí vhodných na arbitráž.

| Metrika | PREMATCH | LIVE |
|---|---:|---:|
| Nezávislé katalógové GET (všetky HTTP 200) | 595 | 61 |
| Surové referenčné ID tohto režimu | 2 626 | 87 |
| Natívne známe ID v tom istom režime | 2 622/2 626 | 87/87 |
| ID v aktívnom exporte | 2 613/2 626 | 81/87 |
| Športy / súťaže v exporte oproti referencii | 35/36; 495/498 | 12/12; 40/41 |
| Nezávisle prečítané detaily | 93 (13 chýbajúcich + 80 zo stratifikovanej vzorky exportu) | 87 (všetky referenčné ID) |
| Detaily `[]` / neprázdne bez platného otvoreného kurzu / s kurzom | 9 / 0 / 84 | 9 / 2 / 76 |
| Udalosti s kurzom v pôvodnom exporte a s aspoň jednou zhodnou otvorenou cenou pri kontrole | 80/84 | 76/76 |

- **PREMATCH:** všetkých 86 outrightov a 72 dostihov bolo v exporte. Deväť z 13 chýbajúcich
  zápasov malo `hasMarkets=false`, publikovaný štart v minulosti a pri kontrole HTTP 200 `[]`.
  Žiadny nemal v zachytenom katalógu potvrdený koncový stav; nejde o dôkaz ukončenia.
  Zvyšné štyri (`1xv-0ov`, `1xv-0ve`, `1xv-0xt`, `1xv-0xw`, všetky `ufo:mtch:`) už mali
  LIVE záznam v Inspectore 27,6–95,5 s pred kontrolou detailu. Pri porovnaní v rovnakom režime teda
  80/80 zmeraných PREMATCH udalostí s kurzom; neodpočítavajú sa zo surového katalógu.
  `1xv-0xt` a `1xv-0xw` nezachytil export ako PREMATCH, hoci ich referenčný zoznam vrátil
  ~33 s pred začiatkom; natívny zoznam turnaja bol pri kontrole starý ~361 s.
  Toto je pozorovaná medzera objavovania PREMATCH; nemáme nezávislý detail zo zostávajúceho
  intervalu pred prechodom, preto sa nedá dokázať strata vtedy otvorených cien.
- **LIVE:** šesť chýbajúcich ID bolo známych collectoru a malo `hasMarkets=false`; pri neskoršej
  kontrole všetkých šesť vrátilo `[]`. Dve sa neskôr objavili v exporte; napríklad
  `ufo:mtch:1xv-0zw` vrátil natívny detail `[]` ešte 58,8 s po referenčnom čítaní
  a 45 trhov o 11,1 s neskôr. Prázdna odpoveď opisuje okamih čítania, nie ukončenie ani trvalú absenciu.
- **Trvajúca medzera katalógu:** NHL `ufo:tour:0w-00j` hlásila 32 deklarovaných aj nájdených ID,
  no nezhodu medzi vetvami v každej vzorke od prvého úplného detailového pokrytia známych ID.
  Pri konci Volta `ufo:tour:0c-00h` hlásila 4 deklarované, 0 nájdených. `discovery_complete`
  sa nepozorovalo v žiadnej vzorke; príčina rozporu NHL ani počet chýbajúcich cien sa z týchto
  počtov určiť nedajú.

### Časové odchýlky trhov a výberov

Detail nezávislého čítania má čas začiatku a konca. Porovnané sú tri obrazy Inspectora (pred,
po a pri ďalšom čítaní o ≥1,1 s neskôr) a jeho história rozlišujúca prijatie trhov collectoru
od času zobrazenia. História nemala lokálne diery; to nedokazuje bezstratový upstream.

- **LIVE:** zo 2 542 trhov a 7 522 výberov nebolo v prvom obraze 18 trhov s 42 výbermi.
  Collectoru už 16 dorazilo pred referenčnou požiadavkou: sedem pred prvým obrazom Inspectora
  a deväť medzi ním a referenčnou požiadavkou. Pri týchto rozdieloch referencia zber nepredbehla.
  Pri dvoch ďalších bola prvá zachytená natívna pečiatka až 0,049 s a 52,012 s po referencii,
  v histórii Inspectora o 0,421 s a 52,723 s neskôr. V pomalšom prípade
  (`ufo:mkt:1xv-0uy-002`) sa ID už predtým odstránilo; referenčný detail zachytil jeho prítomnosť
  skôr než collector, no nemáme dôkaz o nepretržitej dostupnosti ani o strate konkrétnej WS správy.
  Alespoň jeden z troch obrazov obsahoval 2 541/2 542 trhov, 7 520/7 522 výberov
  a presne zhodnú cenu a stav 7 002/7 004 otvorených výberov s platnou cenou.
- **PREMATCH:** po oddelení štyroch prechodov (110 trhov, 310 výberov) malo 89 detailov
  2 636 trhov a 6 423 výberov; v prvom obraze chýbalo 96 trhov s 252 výbermi.
  Dva trhy s ôsmimi výbermi `ufo:mtch:1xv-07v` sa získali ďalším natívnym detailom
  6,603 s po referencii a zobrazili o 7,425 s. Pri `ufo:mtch:1xx-05g` (47,2 h do štartu)
  naproti tomu referencia našla 97 trhov oproti 3 v detaile starom 757,3 s. Chýbajúcich
  94 trhov / 244 výberov sa do STOP v Inspectore neobjavilo. Ďalší natívny detail ešte nebol
  pri perióde 3 600 s splatný. Je to nameraná medzera v aktuálnosti snímky, nie dokázaná chyba parsera.
  V žiadnom z oboch režimov nechýbal v prvom obraze samostatný výber v spoločnom trhu.

### PREMATCH čerstvosť a obnovovacie cykly

Vek aplikovaného REST detailu pri t+2 283,1 s (2 611/2 611 vtedy známych oprávnených ID), nie
latencia zmeny ceny. Posledný stĺpec sú opakované pozorovania ID v 18 vzorkách po nábehu
(t+1 213 až 2 283 s), nie počet unikátnych udalostí.

| Čas do štartu | ID na konci | p50 / p95 / max na konci (s) | ≤ 300 s na konci | ≤ 300 s po nábehu |
|---|---:|---:|---:|---:|
| Do 1 h | 33 | 11,3 / 33,7 / 49,2 | 33/33 | 623/623 |
| > 1–6 h | 96 | 100,7 / 141,2 / 194,1 | 96/96 | 1 636/1 785 |
| > 6–24 h | 942 | 499,5 / 883,6 / 899,2 | 463/942 | 5 840/16 798 |
| > 24 h | 1 465 | 1 630,5 / 1 810,4 / 1 829,2 | 0/1 465 | 38/26 394 |
| Štart v minulosti, zber ponechaný (outrighty/dostihy) | 75 | 2 124,4 / 2 132,8 / 2 133,8 | 0/75 | 2/1 359 |

Pri limite 4 GET/s sa 2 611 detailov nedá plošne udržať do 300 s: len detaily by vyžadovali
8,70 GET/s bez katalógu. Predvolené pásma 120/300/900/3 600 s sú dobré pre blízke štarty,
nie na priame oznamovanie vzdialených arbitráží. V jednom procese scanner pri kandidátovi od
120 s môže skúsiť cielené obnovy (predvolene najviac 5 na sken); pri kurze staršom než
300 s odoslanie nepovolí. `INGEST_REMOTE` cielené obnovenie nepodporuje.

Model dopytu: súčet `počet ID / perióda` v existujúcich pásmach + katalóg. S reálnym tempom
natívneho katalógu v 300 s oknách (bez GET nezávislej sondy) bol modelový p95 / max
3,73 / 3,73 GET/s pri aktuálnych pásmach a 3,90 / 3,91 pri **90/240/900/3 600 s**.
Súčasné skrátenie posledného pásma na 2 700 s by dalo maximum 4,05; aj skrátenie tretieho
na 720 s maximum 4,31 GET/s. Prvý variant je kandidát na zrýchlenie blízkych štartov
bez vypúšťania detailov, nie namerané zlepšenie ani dostatočná rezerva pre každú špičku.
Predvolené pásma zostali nezmenené.

Prvá minútová vzorka so všetkými známymi detailmi: t+913,7 s, 2 610/2 610.
Do konca bolo súvisle oprávnených podľa minútových vzoriek 2 578 z nich (rovnaké ID aj generácia).
578 dostalo ≥2 nové aplikované detaily, 469 jeden a 1 531 žiadny (všetkých 1 531
v pásme 3 600 s). Dva úplné obnovovacie cykly ani druhý katalógový priechod nezávislej kontroly
neboli dokončené. LIVE bol `CONNECTED` a použiteľný v 39 vzorkách pred spracovaním ukončenia
relácie, 19 priechodov katalógu, 2 000 úspešných detailov, 1 676 dorovnaní a najviac 92
trhových odberov bez pretečenia. V poslednom čítaní Inspector ešte videl 84 LIVE udalostí /
3 013 trhov / 8 415 výberov; stav po resete sa tým nemeria.

Ďalší beh len s novým súhlasom: oddelene odmerať PREMATCH od úplného nábehu cez dve aplikované
obnovy rovnakých oprávnených ID vrátane 3 600 s pásma, zachytiť vetvy NHL/Volta a trh `1xx-05g`
tesne pred aj po natívnom detaile. Súvislé LIVE pokrytie overiť nezávislými etapami bez
plánovaného prerušenia, nie opakovaním už dokázaného reconnectu.

Lokálne dáta: `assets/fortuna-operational/20261120-two-refresh.h5id0s/` (`operational.jsonl`,
`inspector_history/FortunaSK.sqlite`, `operational-analysis.json`). Toto meranie nebežalo
s následnou zmenou diagnostiky REST detailu; tá je overená offline nižšie.

## Typovaný bočný prehľad – historické porovnanie a produkčné meranie (proxmox2, 30. 11.–1. 12. 2026)

**Podnet:** „príliš staré kurzy Fortuny“. Historické natívne revízie (`6be7154` → `4f9f63e` → `58b10b0` →
`30fad35` → `ca99447` → `53342a8`) a ich merania regresiu nepotvrdili: medián veku detailu 329–339 s je
lepší než každý historický natívny beh (`30fad35` 607 s, ~2,5 tis. zápasov 574–592 s, `b342fa2` 2 854 s).
Zber je viazaný kapacitou – jeden úplný detail na zápas pri autorizovaných 4 req/s, dopyt = kapacita
(`fit_scale` cez deň 0,54). Extrémne maximá v Inspectore (18 612–21 239 s) boli začaté CS2 zápasy, ktoré
Fortuna ďalej listovala ako PREMATCH; hub ich odmieta (`started`), poctivo expirovali a zostali v štatistike.
Lepšie historické čísla má iba browser zber `9dd4b90` (~8 detailov/s cez Chrome používateľa), iný rozpočet.

**Overenie na reálnom webe** (súhlas používateľa, jednorazovo z Macu, ≤1 req/s, 39 GET, všetky 200):
dávky prehľadu 10/20/50 ID vracajú rovnaké trhy aj výsledky ako jednotlivé volania (50 ID: 179 KB, 56–64 ms);
`/markets/api/v1_0/codebook/sport/{sid}/overview-market-types?timeFilter=all` dáva typy prehľadu športu
(futbal 13, hokej 12, tenis 8); prehľad s `marketTypeIds` vracia iba tieto typy, najviac 3 línie na typ,
ID trhov/výsledkov a kurzy zhodné s detailom, no s deterministickým stropom trhov na zápas (12 typov → 18,
13 → 19, 33 → 26) – chýbajúci trh v typovanom prehľade nič nedokazuje. Futbal: prehľad s typmi pokrýva
27 % klasifikovaných trhov (bez typov 7,3 %).

**Zmena** (`4248e08`, `4d1b1fb`; produkcia `5e41968d6129`, `surebet-server-fortuna.service.d/95-fortuna-freshness-release.conf`,
reštart iba Fortuny 30. 11. 21:28:30): bočný kanál – dávka 50 zápasov s typmi z číselníka športu, pásma
prehľadu 30/60/180/600 s, aditívne zlúčenie (nahradí vrátené trhy podľa ID, nič nemaže), čas zápasu
(`markets_at`) ostáva viazaný na detail. Detail, rozpočet 4 req/s, `max_age` ani pokrytie sa nemenia.

**Metóda:** read-only loopback export `/odds/v1/changes` každých 60 s; vek = teraz − pôvodný `confirmed_at`
(trhu, inak zápasu); klasifikované = trhy s kľúčom sémantiky; HTTP z rozdielov `ingest_status.json`;
CPU zo systemd `CPUUsageNSec`. Hodnoty sú priemery percentilov jednotlivých vzoriek.

| Okno | Pred (`53342a8`) 30. 11. 20:14–20:44 | Po – okno 2, 22:11–23:11 | Po – okno 3, 23:12–00:12 | Po – okno 4, 00:18–01:18 |
|---|---|---|---|---|
| Zápasy / športy / súťaže | 1 778 / 33 / 295 | 1 852 / 33 / 304 | 1 889 / 33 / 310 | 1 889 / 32 / 312 |
| Trhy / výbery / klasifikované trhy | 94 766 / 247 039 / 37 636 | 95 125 / 249 354 / 38 251 | 95 732 / 250 892 / 38 448 | 96 131 / 251 725 / 38 484 |
| Úplné / čiastočné / expirované | všetky / 0 / 0 | všetky / 0 / 0 | všetky / 0 / 0 | všetky / 0 / 1 zápas (9 vzoriek), raz 8 trhov |
| Vek detailu zápasu p50/p95/p99 (s) | 328,7 / 839,9 / 893,4 | 350,3 / 827,9 / 900,9 | 330,4 / 837,3 / 897,7 | 329,6 / 837,6 / 898,3 |
| Vek trhu p50/p95/p99 | 369,1 / 837,3 / 891,4 | 384,1 / 724,0 / 819,1 | 348,5 / 772,9 / 863,2 | 342,6 / 791,4 / 878,0 |
| Klasifikovaný trh p50/p95/p99 | 381,9 / 847,0 / 893,8 | 324,8 / 752,6 / 828,2 | 302,3 / 784,5 / 870,7 | 299,6 / 801,0 / 881,0 |
| Klasifikovaný výber p50/p95/p99 | 387,7 / 848,7 / 894,1 | 349,2 / 754,0 / 826,6 | 321,0 / 789,1 / 868,0 | 317,8 / 805,7 / 879,6 |
| Maximum (najvyššia vzorka) | 918,8 | 1 033,5 | 958,2 | 950,6 |
| req/s (detail / bočný prehľad), katalóg | 3,91 (3,36 / –), 14,1 % | 3,75 (3,04 / 0,11), 15,8 % | 3,90 (3,22 / 0,12), 14,4 % | 3,91 (3,25 / 0,13), 13,4 % |
| Úspešnosť, latencia p50/p95 (ms) | 99,9 %, 62 / 126 | 99,9 %, 60 / 114 | 99,88 %, 58 / 116 | 99,85 %, 57 / 134 |
| Potvrdení trhov / výberov na požiadavku | 45,8 / 119,3 | 51,6 / 132,2 | 51,8 / 132,5 | 53,6 / 136,7 |
| Telo kB/požiadavka, MB/h | 58,8 / 833 | 58,9 / 794 | 59,5 / 837 | 64,6 / 909 |
| CPU jadrá / RSS | 0,162 / 581 MB | 0,193 / 398 MB | 0,216 / 405 MB | 0,221 / 404 MB |

Hlavné trhy (Fortuna ich v detaile označuje `overview`, ~22 tis. trhov) podľa začiatku zápasu, p50/p95 (s).
Pred = jedna snímka 30. 11. 17:30 (deň), po = priemer 30 snímok okna 3, resp. okna 4 (noc, viac zápasov):

| Začiatok | Pred | Po – okno 3 | Po – okno 4 |
|---|---|---|---|
| ≤ 1 h | 69,9 / 100,8 | 22,6 / 71,6 | 25,6 / 78,9 |
| 1–6 h | 113,9 / 191,5 | 43,5 / 154,8 | 40,1 / 157,7 |
| 6–24 h | 229,1 / 471,4 | 100,9 / 349,4 | 97,0 / 358,8 |
| > 24 h | 409,7 / 931,0 | 274,2 / 716,5 | 273,8 / 731,9 |
| všetky | 346,6 / 908,4 | 203,1 / 653,1 | 197,5 / 659,5 |

Klasifikované trhy iba z detailu (alternatívne línie, polčasy, kombinácie): 398,1/916,2 → 397,0/809,9 (okno 3)
a 389,5/824,7 s (okno 4).
Simulácia rovnakej záťaže (`schedsim --bands 67,285,198,1114 --hours 4`, posledná hodina) to potvrdzuje:
hlavné trhy 13/26, 26/50, 70/142, 242/462 s namiesto 46/88, 104/195, 232/434, 465/881 s; detail 380/912
namiesto 362/867 s (bočný kanál ~0,15 req/s, −4,9 % detailov).

**Porovnateľnosť:** pred = večer, po = noc (`fit_scale` na dolnej hranici 0,5, časť kapacity voľná), o 6 % viac
zápasov; rovnaké hodiny včera Inspector už nemá (história 24 h). Po reštarte sa termíny obnovy zhlukujú
(prvý prechod ~750 s, ďalší termín = posledné stiahnutie + interval) a vek vlní s periódou ~900 s – rovnako
v simulácii starého enginu. Rozptyl mediánu detailu medzi vzorkami: pred 7,5 s, okno 2 84 s, okno 3 43,5 s,
okno 4 31,3 s; meškanie fronty v okne 2 p50 59 s (pred 9 s). Medzery obnovy na konci okna 4 už sedia s cieľom
(p50 91,9 / 203,1 / 455,9 / 910,7 s pri cieli 90 / 200 / 450 / 900 s; v okne 2 +7–12 %). Ostatné stávkovky
(NikeSK, Synottip, Stake) mali pred aj po rovnaké tempo aj vek.

**Expirácia v okne 4:** jeden zápas a jeden trh boli expirované 9 minút (01:06–01:14) a v jednej vzorke
(01:01) 8 trhov z 96 tisíc; v oknách 2 a 3 nula. Konkrétne ID sa v meraní neukladali. Pravdepodobné (neoverené)
vysvetlenie: zápas po začiatku, ktorý Fortuna listuje do najbližšieho znovunačítania zoznamu (rovnaké poctivé
správanie ako pri starom kóde), a trhy potvrdené iba bočným prehľadom, ktoré ďalší typovaný prehľad pre strop
nevrátil a ich platnosť (2 × interval prehľadu) uplynula pred ďalším detailom. Platnosť sa nepredlžuje.

**Zostáva:** katalóg je 13–16 % požiadaviek (`matches` 0,33 req/s, `tournaments` 0,13 req/s); overený
zoznam športu `structure/api/v1_0/sport/{sid}/matches?pageSize=200` (futbal 5 strán) by ho znížil na ~0,1 req/s,
ale mení objavovanie (posun strán) a nie je implementovaný. Typovaný prehľad obnovuje len typy číselníka
(≤3 línie na typ, strop na zápas); ostatné trhy čakajú na detail. Veľkosť zjednotenia typov v dávke sa neloguje;
v produkcii prešli všetky požiadavky prehľadu bez chyby.

## Spustené overenia

### Typovaný bočný prehľad (30. 11. 2026)

| Príkaz | Interpret | Výsledok |
|---|---|---|
| `python -m surebet.fortuna.tests_prematch` | 3.15 (venv) | `tests_prematch: OK – 42 scenárov offline`, 0; nové testy bočného kanála, stropu typov, zlyhania číselníka, platnosti trhu (pôvodný kód `test_adapter_overview_market_time_and_max_age` zlyhá) a mazania pri netypovanom prehľade |
| `python -m surebet.fortuna.tests`, `python -m surebet.bookmakers.fortuna.tests`, `python -m surebet.ingestion.tests` | 3.15 (venv) | OK, 0 |
| `python -m surebet.tests` na `release/tipos-fortuna-20261130` @ `5e41968` | 3.11 aj 3.14 (`uv run`) | `Všetky testy prešli ✅`, 0; aj serverové testy pri `surebet-release stage` |
| izolované `python -m surebet.main --demo --once` | 3.15 (venv) | `Zápasov: 4, surebetov: 0`, 3 provizórne (Bet365 iba referenčná), Telegram vypnutý |
| `check_integration.py fortuna` | 3.15 (venv) | `OK: surebet/bookmakers/fortuna passes the integration gate`, evidence 15 / stale 0, inspector OK |

### Účtovanie REST detailov (20. 11. 2026)

PREMATCH regresia ide cez platný detail, doslovné `[]`, neprázdny neparsovateľný detail,
HTTP zlyhanie, staršiu oneskorene dokončenú odpoveď a fallback detailu na prehľad.
LIVE regresia overuje prázdnu odpoveď popri trhu z WS, chybný tvar a opätovnú aktiváciu
zápasu. Prázdny detail sa neodpočítava z katalógového menovateľa; stavy sú diagnostika
posledného čítania, nie nezávislé sčítanie ponuky ani pravidlo pre export.

Na 3.11.15 aj 3.14.10 prešli `python -m surebet.tests`, `python -m surebet.fortuna_validation.tests`,
`python -m surebet.fortuna.e2e` cez localhost, brána aktuálneho skillu s `--inspector` na `5077ff8`
(15 riadkov evidence, 0 stale) a izolované `python -m surebet.main --demo --once`
(4 zápasy, 4 surebety, Telegram nenastavený).

### Aktuálna vetva – offline matica (19. 11. 2026)

Na 3.11.15 aj 3.14.10 prešli `python -m surebet.tests`, `python -m surebet.fortuna_validation.tests`,
`python -m surebet.fortuna.e2e`, integračná brána aktuálneho skillu s `--inspector` na `5077ff8`
(15 riadkov evidence, 0 stale) aj izolované `python -m surebet.main --demo --once`
(4 zápasy, 4 surebety, Telegram vypnutý). E2E použil len localhost: PREMATCH 59 udalostí / 177 trhov,
LIVE 41 trhov / 135 výberov / 19 suspendovaných vrátane obnovy v druhej relácii.

### Predchádzajúca offline matica (18. 11. 2026)

| Príkaz | Interpret | Výsledok |
|---|---|---|
| `python -m surebet.tests` | 3.11.15 aj 3.14.9 | rc 0; vrátane Fortuna LIVE regresií handshake, bezpečnej diagnostiky, challenge/STOP a rampy pri 1 aj 4 súbežných požiadavkách |
| `python -m surebet.fortuna_validation.tests` | 3.11.15 aj 3.14.9 | rc 0, offline regresie prešli |
| `python -m surebet.fortuna.e2e` | 3.11.15 aj 3.14.9 | rc 0; HTTP/WS iba localhost, PREMATCH 59 zápasov / 177 trhov, LIVE 41 trhov / 135 výsledkov / 19 suspendovaných, reconnect s novou REST snímkou |
| `python .omp/skills/bookmaker-integration/scripts/check_integration.py fortuna` | 3.11.15 aj 3.14.9 | rc 0, evidence 15 riadkov / stale 0; fixture tabuľky v `COVERAGE.md` sa nemenili |
| izolované `python -m surebet.main --demo --once` | 3.11.15 aj 3.14.9 | rc 0; dočasný CWD, `PYTHONPATH` na repo, prázdne všetky štyri `TELEGRAM_*`; 4 zápasy / 4 surebety / 4 konzolové správy |
| `check_inspector.py fortuna --root <tento strom> --inspector <feat/odds-inspector-history @ 5077ff8>` (skill `feat/bookmaker-skill-inspector @ b1595c2`) | 3.11.15, offline | `OK: fortuna passes the Odds Inspector compatibility check (contract + inspector E2E, …)`, rc 0 |
| `check_integration.py fortuna --root … --inspector …` (rovnaký skill) | 3.11.15 | pred doplnením sekcie `MIGRATION PENDING`, rc 2 (evidence 15 riadkov, stale 0, inspector OK); po doplnení `OK: surebet/bookmakers/fortuna passes the integration gate …`, rc 0 |

### Historické overenia baseline (do 17. 11. 2026)

Nasledujúca tabuľka zachováva staršie výsledky vrátane browser mockov a simulácií; nie je novým overením poslednej verzie tejto vetvy.

| Príkaz | Interpret | Výsledok (posledný riadok výstupu, návratový kód) |
|---|---|---|
| `venv/bin/python -m surebet.tests` (spúšťa aj `ingestion.tests`, `bookmakers.*.tests*`, `fortuna.tests*`, `fortuna_feed.tests`) | 3.11.15 aj 3.14.9 | `Všetky testy prešli ✅`, rc 0 (oba, po opravách 17. 11.) |
| `venv/bin/python -m surebet.fortuna_validation.tests` | 3.11.15 aj 3.14.9 | `Fortuna validation: všetky offline regresie prešli`, rc 0 (oba) |
| `venv/bin/python -m surebet.inspector.tests` | 3.11.15 aj 3.14.9 | `inspector: OK`, rc 0 (oba) |
| `venv/bin/python -m surebet.fortuna.tests_prematch` | 3.14.9 | `tests_prematch: OK – 26 scenárov offline`, rc 0; nové `test_structure_refresh_does_not_starve_markets` a `test_ttl_refresh_waits_behind_due_markets_until_defer` na pôvodnom kóde (`git archive HEAD`) zlyhajú |
| `venv/bin/python -m surebet.bookmakers.fortuna.tests_hub` | 3.14.9 | `OK: fortuna hub export – 10 testov`, rc 0 |
| `PYTHONPATH=<repo> <venv s playwright>/bin/python -m surebet.fortuna_feed.e2e --collector-only` (Chromium iba proti localhost mocku) | 3.14 | `Fortuna collector E2E: PASS; … golden1706/2796, LIVE41 zo zberového WS, … PREMATCH/LIVE export; iba localhost`, 141,7 s, rc 0 (pred opravami 17. 11.; rozšírenie ani hub sa nemenili) |
| `PYTHONPATH=<repo> <venv s playwright>/bin/python -m surebet.fortuna_feed.e2e` (celé, iba localhost) | 3.14 | `Fortuna extension Chrome E2E: PASS; 38 športov, …; iba localhost`, 193,4 s, rc 0 (pred opravami 17. 11.) |
| `venv/bin/python -m surebet.bookmakers.fortuna.tests` | 3.11.15 aj 3.14.9 | `… testy prešli – OK; recorded() pokrýva 15 zachytení`, rc 0 — obsahuje zhodu s dvomi orákulami (referenčná `fortuna/normalize.py`, produkčný `providers/fortuna.py`) na všetkých záznamoch |
| `node surebet/fortuna_feed/chrome_extension/selftest.mjs` | Node | `OK: 47 behavior scénarov`, rc 0 (rozšírenie nezmenené) |
| izolované demo `surebet.main --demo --once` (dočasný adresár, `PYTHONPATH`, prázdne štyri `TELEGRAM_*` podľa README) | 3.11.15 aj 3.14.9 | `Zápasov: 4, surebetov: 4, nových správ: 4`, rc 0 (oba, po opravách) |
| jednorazový loopback test: `/odds/v1` server so zaznamenanými LIVE zápasmi (Tipsport + zrkadlo ×1,25 ako FortunaSK), scanner `--live-once` s `BOOKMAKERS=fortuna,tipsport` a `INGEST_REMOTE` na loopback | 3.11 | `LIVE Zápasov: 11, surebetov: 12`, rc 0 (pred opravami 17. 11.) |
| `venv/bin/python -m surebet.ingestion evidence fortuna` | 3.14.9 | 15 riadkov tabuľky, zhodné s `COVERAGE.md`, rc 0 |
| `venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py fortuna` | 3.14.9 | `OK: surebet/bookmakers/fortuna passes the integration gate …`, `evidence rows: 15, stale: 0`, rc 0 |
| lokálny smoke (iba localhost): `fortuna/devmock` HTTP (zápasy o 30 min) + WS server, ktorý handshake odmietne 403; `surebet.ingestion serve --port 8781` s `BOOKMAKERS=fortuna FORTUNA_LIVE=1 FORTUNA_MIN_INTERVAL=0.05`; `surebet.inspector --only-export --export http://127.0.0.1:8781` | 3.14.9 | `/api/diag?bk=FortunaSK`: PREMATCH `ok`, zozbierané = deklarované {športy 1, súťaže 9, zápasy 59}, čaká 0, `discovery_complete true`, expirované 0, problémy []; LIVE nepoužiteľný s problémami `WS spojenie bolo zastavené (ws_http_403)`, `posledná chyba: WebSocketBadStatusException: HTTP 403`. Feed za ~5,5 min: 59× `event_new` + udalosti zdroja, 455 dávok delta bez jediného falošného záznamu zmeny |
| simulácia plánovača (jednorazový skript, `PrematchEngine` s falošným HTTP, 1 926 zápasov, 360 turnajov, 2 req/s) | 3.14.9 | A (2 h, štarty 3–96 h): štruktúra 2 944 → 2 114 požiadaviek (−28 %), prvý prechod 1 380 → 1 200 s, expirované pri t=1 260 s 423 → 197, ustálene 0 (max 15 → 1). B (3 h, 20 % zápasov 0,3–6 h): štruktúra 4 569 → 3 061 (−33 %), prvý prechod 1 380 → 1 200 s, ustálené expirované medián 92 → 90 (max 200 → 189) = strop kapacity 2 req/s |
| lokálne meranie veľkosti dávok: `tests_hub.Wire` + `tests_hub._golden_hub` + `contract.to_json` | 3.11 | snapshot `1455614` B, prázdna delta `425` B (PREMATCH) / `437`/`431` B (LIVE), rc 0 |

## Pokrytie

- **Objavovanie:** krátky nezávislý REST prechod doložil konkrétny rozsah a rozdiely podľa natívnych ID (audit vyššie). Nepokrýva všetky časy a nepreukazuje úplnosť mimo známych rozhraní.
- **Trhy:** zbierajú sa všetky trhy a výsledky, ktoré parser pozná; `Semantics` má 5 hokejových typov, 10 futbalových typov prenesených z produkčného providera (vyhodnotenie neoverené) a pravidlá podľa presného názvu (`COVERAGE.md`, „Sémantika trhov“). Hokejové handicapy `0w-04`/`0w-0e` zámerne bez sémantiky – produkčné pravidlo na reálnych dátach nikdy nezabralo.
- **Aktualizácie:** PREMATCH detail je autoritatívna plná náhrada, prehľad doplnkový kanál; LIVE WS náhrada celého trhu s oknom a AMBIGUOUS blokovaním (`INTEGRATION.md`, „Úvodný stav a priebežné aktualizácie“).
- **Obnova po výpadku:** `Health.usable=False` pri mŕtvom vlákne, HTTP pauze (401/403/429) a terminálnom WS; strata kontinuity (`epoch`/`after`) vyžaduje novú snímku (testy vymenované v `COVERAGE.md`, „Čerstvosť a obnova“).
- **Falošné arbitráže:** trh bez doloženého významu sa neporovná, dva trhy s rovnakým kľúčom sa vyradia oba (`duplicate_key`); dôkaz je v `bridge.py` a v testoch `bookmakers/fortuna/tests.py`.

## Kompatibilita s inšpektorom kurzov

Príkaz (18. 11. 2026, Python 3.11.15, offline, bez prevádzky k Fortune): `python .omp/skills/bookmaker-integration/scripts/check_inspector.py fortuna --root <tento strom> --inspector <feat/odds-inspector-history @ 5077ff8>` zo skillu `feat/bookmaker-skill-inspector @ b1595c2`. Výsledok rc 0:

```
note: identity FortunaSK family=Fortuna
note: prematch: 62 fixtures, 394 markets (176 unclassified) lossless over /odds/v1
note: live: 5 fixtures, 76 markets (36 unclassified) lossless over /odds/v1
note: contract: no-op delta empty, duplicate/out-of-order ignored, gap -> unusable -> snapshot, restart -> snapshot, suspended/unusable excluded from arbitrage
note: burst: 40 rounds x 65 fixtures settled in 0.3 s
note: inspector E2E: tab/family/sources/tree/event (214 markets, 176 unclassified) ok; price move, suspend, reopen, redefine, stale, removal, unusable, burst, outage, collector restart, inspector restart with history, 0 outbound connections
```

Skript posunul časy záznamov na „teraz“ a ceny menil deterministicky – dokazuje kompatibilitu kontraktu a inšpektora, nie správnosť kurzov Fortuny. Reálne behy 17.–18. 11. používali staršiu verziu; audit 19. 11. použil `feat/odds-inspector-history` @ `5077ff8` a porovnal natívne ID, ceny, stavy, odstránenia a obnovu s nezávislými požiadavkami.

| # | Požiadavka | Stav a dôkaz |
|---|---|---|
| 1 | Karta sa objaví sama; `INFO.bookmaker` jedinečný, `INFO.family` = spoločnosť | overené: E2E tab + family (`FortunaSK`/`Fortuna`) |
| 2 | PREMATCH a LIVE ako samostatné zdroje; nepodporovaný/blokovaný režim hlásený | overené: oba zdroje v E2E; 403 LIVE ako nepoužiteľný s problémom (localhost smoke vyššie), `test_prematch_unusable_when_thread_dies_or_http_is_blocked`, `test_live_coverage_gaps_and_unusable_states` |
| 3 | Športy, súťaže, zápasy, trhy, výbery, ceny, natívne ID iba zo zdroja | overené: bezstratový kontrakt (počty vyššie), E2E strom/detail, reálne vzorky a rozdiely v audite 19. 11. |
| 4 | Pokrytie deklarované/čakajúce/úplné a `Health` po zdrojoch | overené: `test_prematch_coverage_gaps_list_every_restriction`, `test_coverage_reports_pending_detail_and_navigation_queue` |
| 5 | Snímka → delty → epocha/seq → resync | overené: kontrakt + E2E výpadok/reštart; `test_live_snapshot_heartbeat_and_session_loss`, `test_collector_restart_resnapshots_without_duplicates` |
| 6 | Pohyb ceny s predchádzajúcou/aktuálnou hodnotou; bez umelej zmeny | offline no-op delta a E2E; reálne 18. 11. 1,75 → 1,95 cez `/api/raw`, 19. 11. trvalá história a nezávislé vzorky |
| 7 | Pozastavenie, znovuotvorenie, redefinícia, odstránenie, staroba | overené E2E; `test_fixture_leaving_offer_is_removed_on_scanner_side`, `test_prematch_stale_beyond_double_tier_is_reported`, `test_started_prematch_is_rejected_with_reason` |
| 8 | Stav hlásený zdrojom oddelený od odvodenej čerstvosti | overené: E2E stale vs. suspended/unusable |
| 9 | Nezávislé stávkovky a technické zdroje jednej rodiny oddelené | overené: E2E kontrolná stávkovka; natívny (`prematch`/`live`) a browser zber (`browser-prematch`/`browser-live`) majú odlišné zdroje, súbežne sa nespúšťajú |
| 10 | Každý zozbieraný typ trhu zachovaný, neklasifikované s `note` | overené: kontrakt bezstratovo vrátane 212 neklasifikovaných, `test_mapping_keeps_every_market_with_reason` |
| 11 | Trhy bez overeného vyhodnotenia nejdú do arbitráže | overené: kontrola mostu + E2E `key=null`; `duplicate_key` v `bridge.py` |
| 12 | Samostatné pruhy a trvalá história | overené: E2E reštart inšpektora s históriou + pruh kontrolnej stávkovky |
| 13 | Inšpektor nespôsobí žiadnu požiadavku na stávkovku | overené: E2E 0 odchádzajúcich spojení; `surebet/inspector` nevolá `refresh` (`test_verify_before_alert` iba scanner) |
| 14 | Veľký objem, prerušenia, reconnect bez stratených/vymyslených zmien | offline burst 40 × 65 za 0,3 s a E2E; reálny reconnect 19. 11. obnovil zdroj z nových snímok. Bezstratovosť upstreamu ani celodenná záťaž nepreukázané. |
| 15 | Táto tabuľka a výstup skriptu sú vo VERIFICATION.md | overené po doplnení: `check_integration.py fortuna --inspector …` |

## Neoverené predpoklady

- **Dlhodobá záťaž a iné prostredia** – krátke natívne behy aj R9 prešli, ale celodenná stabilita, najväčšie detaily, maximálny počet WS odberov a pravidlá prístupu z inej IP overené nie sú. Ďalšia kapacitná skúška vyžaduje vlastné povolenie a rozpočet.
- **Chromium E2E browser zberu** – výsledok lokálneho behu proti mocku je v tabuľke vyššie; reálny beh browser zberu existuje z 15. 11. 2026 (`docs/fortuna-spustenie.md` §13), nie po týchto opravách.
- **Príčina pôvodného HTTP 403** – nový natívny handshake a dátová cesta fungujú; konkrétne pravidlo historického odmietnutia nebolo izolované. Nebol opakovaný odmietnutý variant ani použitá browser identita/session.
- **Význam neklasifikovaných trhov** (presný výsledok, hráčske trhy, handicap `0w-04`, rozdiel `fixturesCount`/outrighty) stojí na úsudku; overil by ho nový HAR z reálnej stránky a nové pravidlá + testy (probe R4).
- **Plošná úplnosť katalógu** – `complete=True` tvrdí len dokončený prechod tým, čo sa objaviť dalo. Nezávislý prechod 19. 11. našiel konkrétne rozdiely; nie je globálnym ani celodenným menovateľom.
- **Vzdialený režim nemá `refresh`** – platí preň len `INGEST_MAX_SEND_AGE_SEC`; `boost` ide cez `POST /odds/v1/boost` len do `python -m surebet.ingestion serve`.

## Obmedzenia a zostávajúca práca

**Natívny zber, aktualizácie a export do Odds Inspector boli overené proti reálnej stránke.** Nie je to dôkaz 100 % ponuky ani odporúčanie automaticky stávkovať. Zostáva:

1. Celodenná variabilita ponuky a záťaže zostáva neoverená. Prerušený 24-hodinový beh sa neopakuje bez nového povolenia.
2. Samostatné overenie najväčších detailov a vyššieho počtu WS odberov, ak to bude potrebné. R9 potvrdila svoju vzorku do 8 req/s; predvolené tempo má 2× rezervu a nesmie sa svojvoľne zvýšiť.
3. Tieňový beh scannera s prázdnymi `TELEGRAM_*`; porovnať `python -m surebet.ingestion status` s validačným dashboardom.
4. Doklady vyhodnotenia (pravidlá stávkovky) pre trhy prenesené z produkčného providera; potom zmeniť ich `evidence` z „neoverené“.
5. Pred odoslaním tipov s Fortunou skontrolovať `ingest_status.json` (`python -m surebet.ingestion status`) a `python -m surebet.ingestion explain fortuna <ufo:mtch:…>`.

## PREMATCH – plánovanie a alternatívne zdroje (3. 12. 2026)

**Športová stránka je katalóg, nie zdroj cien.** Analýza uloženého autorizovaného záznamu
`tipos-fortuna-20261130/fortuna-real-site-verify/raw.json`, bez nových volaní. Cesta
`GET /structure/api/v1_0/sport/{sid}/matches?timeFilter=all&pageSize=200&page=N`
vracia šport, kategórie, súťaže a natívne ID udalostí. Pri každom športe sa unikátne ID rovnali
`pagingInfo.totalCount`; posledná strana mala `hasNext=false`.

| Šport | Strany | Kategórie / súťaže | PREMATCH / LIVE | Telo (B) | Čas odpovede (ms) |
|---|---:|---:|---:|---:|---:|
| Futbal | 5 | 69 / 126 | 774 / 28 | 807 953 | 63–185 |
| Hokej | 1 | 12 / 19 | 88 / 13 | 105 089 | 68 |
| Tenis | 2 | 8 / 41 | 207 / 35 | 219 815 | 83–110 |

`totalMarketCount`, `hasMarkets` a `marketTypeIds` neobsahujú trhy, výbery ani ceny.
Všetky zachytené udalosti mali `status=ACTIVE`, vrátane niektorých s `hasMarkets=false`.
Nie je doložené, že športové stránky pokryjú všetky ostatné športy, dostihy a outrighty
alebo že z nich možno autoritatívne vyhodnotiť odstránenie pri meniacej sa ponuke.
Nenahrádzajú produkčný strom ani detail. Úplnosť vlastného listu sa nerovná úplnosti webu.

Porovnanie s `export_before.json` (čas exportu o 76 s skôr než začiatok zberu stránok):
z 1 069 PREMATCH ID na stránkach bolo v zberači 1 062. Chýbalo šesť futbalových a jeden
hokejový zápas. Všetky mali `hasMarkets=true` a jeden deklarovaný trh; štyri mali štart
do 21 s od začiatku zberu stránok. Katalóg obsahoval štyri súťaže osamotené oproti exportu;
export obsahoval aj dva zápasy, ktoré na stránkach neboli. Je to dôkaz rozdielu medzi
snímkami, nie dôkaz trvalého výpadku, skutočnej dostupnosti cien ani dôvod mazať položky.

Dávkový prehľad s ID zápasov a typmi trhov je rýchly, ale obmedzený codebookom a stropom
línií (pozri `INTEGRATION.md`); absencia z neho neznamená odstránenie ani pozastavenie.
V záznamoch `raw2.json` a `raw3.json` dávka 40 zápasov vrátila 498 trhov a 1 157 výberov
(586 704 B, 179 ms). Žiadosť o päť typov mimo codebooku vrátila 0 trhov v 10 zápasoch.
Pre ten istý hokejový zápas (odstup 1,3 s) bol prienik 18 trhov: prehľad 18/42 trhov/výberov,
detail 172/428 (227 812 B). Dávka šetrí požiadavky, ale plnú ponuku nenahradí.
Viac-ID úplný detail, športový/súťažný dávkový detail ani PREMATCH delta či stream neboli
preukázané. V historickej vzorke `/fixtures` prenášal LIVE udalosti a PREMATCH `market.{fid}`
bez aktualizácií nepreukázal PREMATCH podporu; REST neposkytol ETag/Last-Modified
(`docs/bookmaker-collection-optimization.md`). HTTP latencia nie je latencia vzniku kurzu.

**Offline:** Python 3.11 a 3.14: `surebet.tests`, `surebet.fortuna_validation.tests` a
`surebet.fortuna.e2e` (localhost); integračná brána 15 záznamov, 0 neaktuálnych; izolované
demo 1 tip bez notifikácií. Deterministický replay s rovnakým vstupom a limitom 4/s:

| Syntetická ponuka | Vek pre výpočet p95 D → nový (s) | Pozorovania použiteľných trhov D → nový |
|---|---:|---:|
| Reprezentatívna | 854 → 776 | 59 902 → 59 952 |
| Väčšia | 1 445 → 838 | 91 091 → 91 038 |

Vo väčšej simulácii sa časť hlavných trhov pred štartom zhoršila. Replay nie je dôkazom
produkčnej čerstvosti ani rozšírenia ponuky.

### Produkcia: D proti `3abdcd27fb4f`

`proxmox2`, iba Fortuna PREMATCH; guard, Gateway, Scanner, Inspector a ostatné
zberače bez reštartu. Tri produkčné exporty každých 5 minút: D `71874057c3c0`
20:47–20:57, nový 21:45–21:55 SEČ. Snímka + kurzorové delty prešli skutočným
`OddsStore` a `bridge.export`. Vek je medián príslušného percentilu z troch
snímok. Nie je to simultánny test; ponuka aj zaťaženie sa menili.

| Vek potvrdenia (s) | D p50 / p90 / p95 / p99 | Nový p50 / p90 / p95 / p99 |
|---|---:|---:|
| Natívne trhy | 366 / 913 / 966 / 1 293 | 511 / 669 / 700 / 1 783 |
| Trhy pripustené do výpočtu | 366 / 1 121 / 1 223 / 1 297 | 260 / 658 / 686 / 832 |

| Pásmo / zdroj | p95 natívny D → nový (s) | p95 pre výpočet D → nový (s) |
|---|---:|---:|
| Do štartu ≤1 h | 105 → 93 | 69 → 82 |
| 1–6 h | 284 → 429 | 271 → 169 |
| 6–24 h | 620 → 426 | 625 → 393 |
| >24 h | 1 144 → 952 | 1 259 → 695 |
| Typy zahrnuté v codebooku prehľadu | 1 129 → 667 | 1 144 → 668 |
| Typy mimo codebooku prehľadu | 966 → 690 | 1 267 → 695 |
| Zápasy s podporovanými trhmi | 966 → 676 | 1 223 → 686 |
| Nepodporovaný šport / trhy | 710 / 1 102 → 1 854 / 1 867 | — |

Codebook určuje typy; hranica dávky znamená, že nie každú líniu podporovaného
typu obnovil prehľad. Na spoločných `(fixture_id, market_id)` pri zhodnom športe
a pásme zostalo všetkých 47 250 / 47 422 / 47 457 predtým použiteľných trhov
použiteľných. Ich natívny p95 klesol z 1 224 / 1 245 / 974 na 688 / 919 / 454 s.
4 648–4 788 natívnych ID bolo len v D, 3 064–3 278 len v nových snímkach.
Spoločná podskupina do 1 h má iba 6–7 trhov na pár; zrýchlenie tesne pred
štartom nie je preukázané. `bridge.export` znamená vstup do výpočtu, nie potvrdenie
zhody s inou stávkovkou alebo nájdený surebet.
V oboch verziách sa pri všetkých trhoch pripustených do výpočtu použil
natívny čas trhu, nie náhradný čas zápasu.

| Pokrytie a prevádzka | D | Nový |
|---|---:|---:|
| Športy / súťaže / PREMATCH udalosti | 35–36 / 409–410 / 2 247–2 251 | 34–36 / 408–410 / 2 248–2 254 |
| Úplné / čiastočné snímky v exporte | 2 247–2 251 / 0 | 2 248–2 253 / 0 |
| Natívne trhy / výbery | 172 859–173 197 / 390 064–391 264 | 171 382–171 626 / 388 217–388 699 |
| Trhy pre výpočet / ceny | 48 183–48 385 / 139 692–140 218 | 48 571–48 588 / 140 429–140 465 |
| Expirované natívne trhy / neklasifikované trhy | 0 / 120 287–120 458 | 1–37 / 118 395–118 518 |
| HTTP celkom (okno ~10 min), štruktúra+codebook / prehľad / detail | 2 360: 335 / 111 / 1 914 | 2 384: 404 / 67 / 1 913 |
| Efektívne / autorizované požiadavky za sekundu | 3,865 / 4 | 3,887 / 4 |
| HTTP 404 / iné chyby / p95 úspešnej odpovede | 9 / 0 / 111,1 ms | 4 / 0 / 108,5 ms |
| Trhy / skutočne vyžiadaný typovaný prehľad | 344 | 427 |
| Zmeny potvrdení trhov / HTTP (dolná hranica zo snímok) | 53,0 | 76,2 |
| Potvrdenia udalosti / HTTP: prehľad / detail (dolná hranica) | 0,94 / 0,63 | 0,57 / 0,66 |
| TCP RX / dekomprimované telá, MiB/h | 90,5 / 1 117 | 107,2 / 1 405 |
| CPU Fortuna (jadro) / pamäť Fortuna (MiB) | 0,232 / 605 | 0,233 / 624 |
| Špička hostiteľského PSI CPU / RAM, swap-out | 2,98 % / 0 %, 0 | 3,33 % / 0 %, 0 |

Limit objavovania: `discovery_complete=false` v oboch oknách. Nový zber v
šiestich teplých odberoch hlásil 2–3 rozpory medzi deklarovaným počtom a stavom
zoznamu; čiastočné zoznamy 0. Na konci 2 253 z 2 254 udalostí malo detail, nový
zápas ešte čakal. Počet športov, súťaží ani natívnych trhov nedokazuje rovnakú
alebo úplnú ponuku webu. Ochrana čiastočných odpovedí je pokrytá regresiami.

| Plánovanie po zohriatí (21:30–21:55, 5 765 HTTP) | Udalosti na konci | Pokusy o detail | Pozorovaný odstup p50 / p95 (s) | Max. vek detailu (s) |
|---|---:|---:|---:|---:|
| Podporované | 1 556 | 4 504 | 479 / 965 | 1 268 |
| Nové/neznáme | 1 | 15 | — | — |
| Nepodporovaný šport | 508 | 156 | 1 802 / 1 816 | 2 261 |
| Nepodporované trhy | 189 | 130 | 1 801 / 1 805 | 2 253 |

Súčet pokusov je 4 805: 4 804 skončilo, jeden bol ešte rozbehnutý. Sedem udalostí
prešlo z pozadia do podporovanej skupiny. D nemal tieto počítadlá; rovnakou
klasifikáciou exportu mal 1 554–1 557 podporovaných, 505–507 nepodporovaných
športom a 185–190 nepodporovaných trhom. Odstup pozorovaných detailov D v
podporovanej skupine p50 približne 663–666 s, p95 1 324–1 332 s; päťminútové
vzorky môžu preskočiť obnovu. Vo vzorkách D najviac 174 detailov po termíne
(106 s), nový v širšom okne najviac 240 (320 s), bez detailu na pozadí po
termíne. Nový plán sa rozhoduje podľa reálnej kapacity, nie vyššieho stropu.

**Celé kolo:** D mal najstarší detail 1 322–1 329 s, keď všetky známe
udalosti mali detail. V dvoch doplnkových deltoch nového zberača malo detail
2 251/2 251 a 2 249/2 249 známych udalostí, s najstarším detailom 2 477 a 1 334 s.
Ide o vek snímky v danom okamihu, nie nameraný interval kola. Najvyšší vek
pozadia vrátane doplnkových odberov bol 2 477 s, bez pozorovaného omeškania
pozadia nad 2 700 s. Od 21:30 do 22:04 sa overila aspoň jedna nová detailná
snímka po začiatku okna u všetkých 1 840 z 2 178 pôvodných udalostí s
nepretržitým dôkazom v rovnakom štartovom pásme (najneskôr za 2 031 s).
U ďalších 338 nie je dôkaz súvislý (napr. zmena pásma alebo chýbajúci
potvrdený detail v medzisnímke). Úplné kolo celej meniacej sa ponuky ani
neprítomnosť dlhodobého vyhladovania sa z tohto okna nedajú potvrdiť.

Technický strop `FORTUNA_PREMATCH_MAX_RPS=10` sám tempo nezvyšuje. Na serveri
štart, adaptívna hranica aj tvrdý strop 4/s, existujúci `native_rate.json` zachovaný.
Nová povolená hranica nad 4/s nebola doložená. Bez dodatočných prieskumných volaní
do Fortuny, bez pozorovaného `ACCESS-STOP` Fortuny alebo zásahu guardu;
Tipos `ACCESS-STOP` ostal.

**Návrat na D (iba pri rozhodnutí vrátiť verziu):** na `proxmox2` ako `root`
spúšťaj kroky po jednom; pri chybe nepokračuj. `99-zz-fortuna-isolated-experiment.conf`
ostáva na mieste. Nepouži `surebetctl collection off` (zastavilo by ostatných).

```bash
systemctl stop surebet-server-fortuna.service
backup=$(mktemp -d /root/fortuna-intelligence-rollback.XXXXXXXX)
mv /etc/systemd/system/surebet-server-fortuna.service.d/99-zzz-fortuna-prematch-intelligence.conf "$backup/"
systemctl daemon-reload
systemctl show -p Environment --value surebet-server-fortuna.service | tr ' ' '\n' | grep -Fx PYTHONPATH=/opt/surebet-server/releases/fortuna-variant-corrected
systemctl is-active surebet-server-collection-guard.service
surebetctl collection check
test -f /run/surebet-server/live-approved && test ! -e /var/lib/surebet-server/fortuna/ACCESS-STOP && test -f /var/lib/surebet-server/tipos/ACCESS-STOP
systemctl start surebet-server-fortuna.service
systemctl show -p ActiveState -p MainPID -p NRestarts surebet-server-fortuna.service
```

Po štarte over `FORTUNA_LIVE=0`, načítaný pin D, zdravý export a nezmenený
limit 4/s. `ACCESS-STOP` pri návrate nemaž. Stav regulátora ani databázy sa
nemenia.

## PREMATCH – súbežné overenie ponuky a prenosu (3. 12. 2026)

**Metóda.** Na `proxmox2` sme tesne pred pozastavením iba Fortuny uložili export podľa
natívnych ID. Potom 101 sekvenčných verejných GET skončilo HTTP 200 v 40,07 s
(odstup štartov ≥0,4 s). Sonda bola viazaná na collection guard a nebežala súčasne
so zberačom. Nie je to jedna atómová snímka; každý riadok má vlastný čas odpovede.

### Objavovanie

| Vetva | Pozorovanie |
|---|---|
| Koreň športov | 41 športov, z toho 33 zoznamov súťaží a 8 vetiev `RACES` |
| Strom súťaží | 428 riadkov, 421 unikátnych súťaží a 207 kategórií |
| Dostihy | 40 udalostí v 20 súťažiach samostatnou cestou `sport/{sid}/races` |
| `structure/api/v1_0/sport/{sid}/matches` | 38 strán v 32 neprázdnych športoch; 409 súťaží a 201 kategórií, všetky už v strome |
| Bežné udalosti PREMATCH, deduplikované globálne | 2 173 export, 2 174 športové stránky, 2 161 spoločných |

Športová cesta v tomto behu vrátila `pageNumber`, `pageSize`, `pageCount`, `totalCount`,
`hasPrevious` a `hasNext`; prvý prechod sedel s vlastnými počtami vo všetkých 32
neprázdnych športoch. Futbal mal 921 riadkov na piatich stranách po najviac 200.
Opakované strany tenisu zmenili množinu ID aj v rámci jednej sondy. Prvý prechod
preniesol 202 900 B na linke (2 215 246 B po rozbalení), bez kurzov. Športové stránky
nepriniesli novú súťaž ani kategóriu. Ostatné vetvy (`RACES`, súťažné `OUTRIGHTS`)
nemožno odvodzovať z výsledku `MATCHES`.

- **13 iba na športovej stránke:** všetky boli `ACTIVE` s `hasMarkets`. Desiatim
  potvrdil ID aj existujúci súťažný endpoint o približne 2–33 s; osem bolo aj na
  opakovanej športovej stránke. Zvyšné tri sa cielene neoverili. Nenašiel sa potvrdený
  trvalý prípad, ktorý vie objaviť iba športová cesta.
- **12 iba v exporte:** jedenásť bolo pri štarte alebo už v LIVE. Budúci tenisový
  `ufo:mtch:1y9-1rv` na športových stránkach chýbal, hoci ho stále vracal
  `tournament/ufo:tour:0x-67j/matches`. Športová cesta teda nesmie určovať odstránenie.
- **Sedem rozdielov z 30. 11.:** ID už neboli v aktuálnej ponuke. Bez vtedajšej súbežnej
  snímky súťažných odpovedí nevieme odlíšiť trvalé vynechanie od časového posunu.
- **`ufo:tour:00-03m`:** strom deklaroval 22. `matches` deklarovalo 22, dodalo
  21 (20 PREMATCH, 1 LIVE); `outrights` deklarovalo 21, dodalo jednu PREMATCH
  udalosť. Únia má 22 ID, deklarácie sa nezhodujú. Rozpor ponechávame.
- **`ufo:tour:0c-022`:** v stave existoval rozpor 2 v strome a 0 v zozname; cielený
  GET neskôr vrátil 2/2. Ak novší nadradený zoznam znova potvrdí chýbajúce položky
  neúplnej jedinej vetvy `MATCHES`, lokálna oprava umožní nové načítanie pred
  uplynutím jej TTL 900 s, nie skôr ako 60 s od neúplnej odpovede. Neúplný
  zoznam zostáva iba aditívny; zmiešané vetvy, platnosť cien ani plánovač detailov sa nemenia.

**Rozhodnutie:** športové stránky ponechať ako nezávislý diagnostický zdroj,
nepridávať pravidelné dopyty do zberača. `discovery_complete=false` v produkcii
zodpovedá otvoreným rozporom; tieto merania nedokazujú úplnosť všetkých udalostí.

### Služby, identita a potvrdenie kurzov

Verejný bootstrap `/` a `/stavkovanie` a ich statické moduly ukazujú
`APIGW_URL=https://api.ifortuna.sk`; `IN_APP_STOMP_URL` je služba upozornení,
nie potvrdený odds stream. Archív natívneho klienta ukazuje REST `structure` pre
strom a identitu, `markets` pre ceny, stav, výbery a údaje trhu a `offer/markets`
codebook pre typy podporované typovaným prehľadom. Detail nesie ceny aj metadáta
trhu naraz. Nie je doložený samostatný cenník, ktorým by šlo potvrdiť celý detail.

Manifest `OfferApplication` verejne odkazuje na `apiCalls-BaRF9rUI.js`, klienty
`fixtures-*`, `tournaments-*`, `markets-*` a `websocketSubscriptions-Do2QwH5U.js`.
Manifest a 19 JS súborov sme stiahli bez vykonania kódu. Klient používa oddelené
volania pre identitu, ceny, vyhľadávanie, výsledky, štatistiky a video. GraphQL
volania v skúmanom module patria predikčným trhom a návrhom akumulovaných stávok,
nie úplnej ponuke. Personalizované, interné a používateľské rozhrania sa nevolali.

V druhej sonde skončilo 13 sekvenčných verejných GET výsledkom 200 za 6,07 s
(odstup štartov ≥0,5 s). Nasledujúce údaje sú z tej istej dvojice futbal/tenis;
latencia je čas odpovede, nie čas od vzniku ceny.

| Cesta pozorovaná v klientovi | HTTP | Výsledok | B na linke / rozbalené | Čas odpovede |
|---|---:|---|---:|---:|
| Natívny detail v `markets` | 2 | 46 trhov / 142 výberov | 5 464 / 63 207 | 52–63 ms |
| `structure/…/fixture/{id}?markets=true` | 2 | 2 správne ID; žiadne ceny ani trhy | 891 / 1 699 | 62–66 ms |
| `structure/…/fixtures?fixtureIds=…` | 1 | 2 správne ID; žiadne ceny ani trhy | 633 / 1 715 | 57 ms |
| `structure/…/tournaments?tournamentIds=…` | 1 | 2 správne ID súťaží; bez udalostí a cien | 399 / 827 | 58 ms |
| `structure/…/prematch/tournament/list/{ids}` | 1 | Tie isté 2 súťaže; počet 9/8 oproti 9/9 na všeobecnej ceste | 388 / 802 | 96 ms |
| `structure/…/sport/{sid}/categories` | 2 | Futbal 84, tenis 9; rovnaké ID ako `tournaments?categories=true` | 3 018 / 25 336 | 75–107 ms |

Tenisový súťažný zoznam obsahoval 8 PREMATCH a 1 LIVE položku, čo zodpovedá
rozdielu medzi oboma počtami. Dávky metadát vyžadujú vopred známe ID a nemôžu
doplniť chýbajúci katalóg ani potvrdiť kurz. Ani `totalMarketCount=1` v štruktúre
nie je deklarácia veľkosti úplného detailu: detaily vrátili 40 a 6 trhov.
Opakovaný futbalový detail po približne 5 s bol rovnaký; latenciu cenovej zmeny
z toho nemožno odvodiť.

| Tri rovnaké udalosti | HTTP | Trhy / výbery v odpovedi | B na linke / rozbalené | Čas odpovede |
|---|---:|---:|---:|---:|
| Úplný detail | 3 | 287 / 887 | 30 278 / 412 606 | 60–155 ms |
| Typovaný prehľad, dávka | 1 | 55 / 127 | 5 151 / 67 959 | 60 ms |
| Bežný prehľad, dávka | 1 | 9 / 22 | 1 703 / 12 703 | 55 ms |

Detail potvrdil v tejto vzorke 95,7 trhu na požiadavku, typovaný prehľad 55.
Spoločné natívne ID trhov aj výberov, ceny a stavy sa zhodovali pri odstupe
odpovedí do 2,8 s. Ide o zhodu snímok, nie o meranie oneskorenia cenovej zmeny.
Platný detail je úplná náhrada; dávka s typmi potvrdzuje len vrátené trhy,
neprítomnosť nie je pozastavenie ani odstránenie.

| Alternatíva | Dôkaz a hranica |
|---|---|
| Agregácia a iné verzie | Verejný klient a záznamy doložili multi-ID prehľad a otestované dávky štruktúry bez cien, nie multi-ID úplný detail ani širší PREMATCH športový/súťažný výstup s cenami. Vyhľadávanie má vyhľadávací výraz, typy a veľkosť stránky; nepreukazuje úplný feed. Varianty výsledkov, odporúčaní a LIVE sa netestovali ako PREMATCH API. |
| Podmienené REST | 93 štruktúrnych odpovedí nieslo `Last-Modified` a `s-maxage=5`. Koreň a futbalový zoznam súťaží vrátili pri `If-Modified-Since` v rámci okna cache HTTP 304/0 B tela. Koreň po približne 6 s vrátil 200. Ceny ani codebook nemali v skúmaných odpovediach validátor. 304 z cache nepotvrdzuje kurzy a neznižuje počet požiadaviek. |
| Push a delta | Modul trhov spracúva vytvorenie, aktualizáciu aj zmazanie a podmieňuje odber príznakom; podľa pohľadu používa detailný alebo prehľadový kanál. Historický fixture stream: 2 501 LIVE správ za 25 min, žiadna PREMATCH. PREMATCH odber trhov v pozorovaných 21–26 min nedodal správu, hoci REST ceny sa menili. `v2` scoreboard nie je zdroj cien. To nepreukazuje, že na inej podporovanej zmluve PREMATCH push neexistuje. Bez dôkazu spojitosti a obnovy nemožno správami predlžovať platnosť PREMATCH cien. |
| Oficiálne rozhrania | [Mobilná ponuka](https://www.ifortuna.sk/mobilne-stavkovanie) a [Fortuna Affiliates](https://fortuna-affiliates.com/) nedokumentujú verejný kurzový kontrakt pre tento zber. Pre súkromné/mobilné API alebo priamy feed treba od Fortuny písomné oprávnenie na použitie, rozsah dát, dokumentáciu a rozpočet. |
| Licencovaní dodávatelia | [PulseScore](https://api.pulsescore.net/api/fortuna-sk/doc) dokumentuje 17 PREMATCH športov, strany do 30 udalostí, obnovu 2/5/10/20 min a push iba pre LIVE. [Dino](https://dino.markets/sources/fortuna-slovakia/) dokumentuje užší rozsah. Bez licencie/oprávnenia, kľúča a porovnania natívnych ID, pozastavení, úplnosti a oneskorenia ich nemožno použiť ako náhradu. Žiadne dátové volania. |

**Rozhodnutie:** ponechať úplný detail + aditívny typovaný prehľad s existujúcim
arbitrážnym plánovaním. Nebol potvrdený podporovaný zdroj, ktorý by v tejto
architektúre zlepšil čerstvosť bez straty trhov alebo pravidiel potvrdenia.

### Technický strop

Drop-in `99-zzzz-fortuna-technical-rate.conf` na `proxmox2` explicitne nastavuje
`FORTUNA_PREMATCH_MAX_RPS=10`. Bežiaci release ostal `3abdcd27fb4f`, `FORTUNA_LIVE=0`;
pracovné/adaptívne maximum ostalo na autorizovaných 4/s (pozorované 3,999/s).
Pri výskume bol zachovaný stav `native_rate.json` (kontrola SHA-256 počas
odstávky a rovnaké posledné rozhodnutie regulátora po štarte). Guard a ostatné
jednotky neboli reštartované. Zmena neoprávňuje posielať viac než 4/s.

Lokálne dôkazy: `fortuna-discovery.octv5D8Z` v adresári merania
`production-recovery-20261201.eAPWWC` (`before.json`, `live.jsonl`, `comparison.json`,
oba `*_client_trace.jsonl`, `bundle-trace.jsonl`, `services-trace.jsonl`,
`alternative-trace.jsonl` a snímky jednotiek). Surové telá nie sú súčasťou repozitára.

### Inspector a nasadenie opravy objavovania

`degraded` znamená, že natívny zberač hlási konkrétny nedostatok pokrytia; neznamená
automaticky nečerstvé alebo nepoužiteľné kurzy. Pred nasadením opravy po štarte
chýbalo 1 145 prvých snímok trhov a súťaž `ufo:tour:0c-01o` vrátila 0 z deklarovaného
1 zápasu. Prijaté výbery boli podľa Inspectora čerstvé. Presné dôvody sú v
`bookmakers.fortuna.adapter.prematch.reasons` v `ingest_status.json`; Inspector
zobrazuje stav, postup objavovania a počet čakajúcich prvých snímok v samostatných poliach.

V Inspectore `Tempo /s` číta z `prematch.http.adaptive_rate`: `current_rps` je
aktuálny prevádzkový limit, `observed_rps` meraná rýchlosť, `adaptive_ceiling_rps`
naučená horná hranica a `hard_max_rps` účinný autorizovaný strop. Hodnota 4/s
je správna; konfiguračných 10/s nie je povolené prevádzkové tempo.

Oprava má vlastný pin `99-zzzzz-fortuna-prematch-discovery.conf`, len pre Fortunu.
Návrat k `3abdcd27fb4f`: zastav iba Fortunu, odlož iba tento drop-in a vykonaj
`systemctl daemon-reload`. Over pôvodný `PYTHONPATH`, aktívny guard, `surebetctl
collection check`, schválenie zberu a neprítomnosť Fortuna `ACCESS-STOP`; potom
spusti len Fortunu. Technický drop-in, `native_rate.json` a ostatné služby ponechaj.

## Wave 1 – offline overenie a benchmarky (5. 12. 2026)

Základná revízia: `5b377907e7624d69e6031f7f9f26220c5308bc7f` (`feat/shared-core-contracts`), vetva `feat/fortuna-v2-acquisition` (`/tmp/surebet-ws-fortuna`). **Všetky overenia prebehli výhradne offline (0 živých požiadaviek na Fortunu, 0 zmien na `proxmox2` ani `surebet_miro`, Tipos `ACCESS-STOP` nedotknutý).**

### Spustené testovacie sady

| Príkaz | Runtime | Výsledok |
|---|---|---|
| `python -m surebet.fortuna.tests` | Python 3.11 (`uv`), 3.14 (`uv`), 3.15 (`venv`) | OK |
| `python -m surebet.fortuna.tests_prematch` | Python 3.11 (`uv`), 3.14 (`uv`), 3.15 (`venv`) | OK – 60 scenárov offline (vrátane 4 nových Wave 1) |
| `python -m surebet.bookmakers.fortuna.tests` | Python 3.11 (`uv`), 3.14 (`uv`), 3.15 (`venv`) | OK – 15 zachytení + 4 nové Wave 1 sady |
| `python -m surebet.ingestion.tests_shared_contracts` | Python 3.11 (`uv`), 3.14 (`uv`), 3.15 (`venv`) | OK – 11 konformančných scenárov |
| `python -m surebet.tests` | Python 3.15 (`venv`) | Všetky testy prešli ✅ |
| `node tools/bet365-cdp/test-shared-contracts.mjs` | Node.js | OK – všetky JS Wave 0 testy |
| Izolované `python -m surebet.main --demo --once` (temp CWD, prázdne `TELEGRAM_*`) | Python 3.15 (`venv`) | OK (`events: 1`, zapísaný `state.json`) |

### Reprodukovateľné offline porovnanie pred/po

1. **CPU a pamäť (`detail_1xn-014.json.gz` + syntetický workload 2 371 zápasov × 80 trhov, Python 3.15):**
   - `parse_markets(detail_1xn-014.json.gz)` medián (5 behov): `26,62 ms → 23,67 ms` (−11,1 %).
   - `FortunaAdapter.collect()` prvý snapshot: `4 531,69 ms → 3 775,79 ms` (−16,7 %), peak `tracemalloc` `166,05 → 164,62 MiB`.
   - `FortunaAdapter.collect()` ustálený stav (medián 10 behov, 0 zmien): `13,97 ms → 6,50 ms` (−53,5 %, 2,15× rýchlejšie).
   - Voliteľné závislosti: `orjson` ani `brotli`/`brotlicffi` nie sú v prostredí nainštalované (`urllib3 2.8.0` posiela `Accept-Encoding: gzip, deflate, zstd`).
2. **Offline mock plánovač (600 reálnych zápasov naprieč 4 športmi, simulovaný deterministický strop 18 trhov/zápas v prehľade):**
   - **Rovnaký rozpočet 4 req/s (Pred `5b37790` → Po Wave 1):** užitočné trhy na prehľad `0,0/892,5 (0,0 %) → 410,2/410,2 (100,0 %)`; veľkosť prehľadu `756,4 → 369,8 KB/req` (−51,1 %); `main_age` p50/p95 `51,0/222,3 s → 3,6/132,0 s`; `status.overview_age_sec` p95 `244,2 s → 132,0 s` (anomália odstránená).
   - **Úspora SRL pri 4 req/s (600 reálnych + 120 SRL zápasov, Pred → Po):** zozbierané zápasy `720 → 600` (`excluded_tournaments: 2`, 0 požiadaviek na SRL), detaily `1 398 → 1 211` (−13,4 %), celkový JSON `39,58 → 30,95 MB` (−21,8 %), `detail_age` reálnych zápasov p50/p95 `148,5/398,4 s → 95,4/222,0 s`.
   - **Modelovaný cieľ 20 req/s (offline mock, 600 reálnych zápasov):** `detail_age` p50 `30,4 s` / p95 `57,3 s` / p99 `59,7 s`, `main_age` p50 `10,4 s` / p95 `37,3 s`. C4 cielená obnova (`force_fresh=True`): `status="refreshed"`, potvrdenie za `+0,1 s` (@ 20 req/s) / `+0,3 s` (@ 4 req/s).

### Hranice dôkazu a čakajúca integrácia

- Offline mock nepreukazuje reálne chovanie produkčnej siete ani skutočnú latenciu pri 20 req/s; aktiváciu `unified_300s` a vyššieho stropu riadi Shared Core až po spoločnom integračnom teste.
- Chýbajúce zdieľané moduly z Wave 0 (`surebet/ingestion/proxy.py`, `surebet/ingestion/conformance.py`, `ReviewQueue.submit`, posun C6 metadát cez `PoliteHTTP`, e-športové periódy/metriky v `semantics.py`) ostávajú zaznamenané ako zmenové požiadavky pre Shared Core a Matching.

## Produkčná čerstvosť PREMATCH (6. 12. 2026)

**Nasadená revízia: `9f07d0b8810770f4a24ab6c10938788506b46394`, 10:04:04 CET.** Východisko `d92c2319832380c4dddc34cca5c19be5692f28ba`, medzivariant `3f8c296` (09:45:53). Iba reštarty `surebet-server-fortuna.service` (PID 1862428 → 2303552 → 2319432). Guard ostal aktívny, PID 1862372; bez našich zásahov do Gateway, Inspectora, Scannera a iných zberačov. Spoločný `current`, konfigurácia stávkoviek, `ExecCondition`, stav regulátora, limity hostiteľa, matching, settlement ani publikačný kód sa nemenili. `healthz` po oboch reštartoch `ok`; nie je to dôkaz naplnenia ponuky.

**Príčina:** v aktívnom `unified_300s` dostávali ceny 300 s, ale skutočný rad úplných detailov relevantných zápasov nepoužíval intervaly tejto politiky. Medián cieľa 450 s, p95 900 s, pri reálnom meškaní radu p50/p95 len 0,3/2,8 s. Potvrdenia vedľajšieho prehľadu sa netýkajú celého detailu. Obnova preto už podľa plánu prichádzala po expirácii; samotné zvýšenie stropu pri dosiahnutej minimálnej mierke 0,5 neriešilo termíny. Regulátor nebol zaseknutý na 6,5: pred zásahom už dosiahol 8. Na zvýšenie o najviac 0,5 potrebuje dve zdravé 900 s okná, využitie ≥ 80 %, úspech ≥ 98 % a príznak splatnej práce pri ≥ 50 % požiadaviek. Vstupom nie je počet expirovaných trhov. Brzdenie pri chybe alebo rastúcej latencii má prednosť.

**Prečo dva varianty:** prvé nasadenie pripojilo politiku k radu detailov. Po 12 minútach však malo plný detail len 1 700 z 1 989 udalostí; približne za štyri minúty prešla len jedna typovaná dávka. Nízke percento expirácií na tejto čiastočnej ponuke nebolo porovnateľné. Splatné obnovenia relevantných trhov mali absolútnu prednosť pred prvým detailom a typovanou dávkou aj pri veľkom meškaní. Finálna zmena ich radí do spoločného poradia podľa splatnosti; prvý detail od objavenia, ostatné podľa svojich intervalov. Nezvyšovala sa súbežnosť a nebol vynútený skok na 20 req/s. Kontrola: regresie poradia vo fronte, úplné `python -m surebet.tests` na 3.11 a 3.14 a izolované demo s jedným zápasom, bez odoslania správy.

**Menovatele:** v nočnom zázname 01:46:44 CET bolo 41 830 expirovaných otvorených ponúkaných trhov v Inspectore, nie 41 830 expirovaných klasifikovaných trhov. `coverage.expired` adaptéra má inú jednotku (zápasy). V 76 nočných vzorkách kolísal pomer `expired / markets` od 8,8 % po 65,3 % (medián 29,3 %); percentily Inspectora sú histogramové. Nezávislá kontrola začína úplnou dávkou `/odds/v1/changes` na loopbacku: čas skutočného potvrdenia každého trhu, vlastný TTL, otvorený kurz, význam a rozhodnutie produkčného `bridge`. Pred zmenou druhá snímka: 151 519 trhov skontrolovaných oproti kontraktu, nulový nesúlad kľúča, dostupnosti a proveniencie. Žiadny trh bez známeho veku. Pri porovnávaní rôznych snímok sa mení ponuka aj zoznam overených dvojíc.

**Meranie na proxmox2, nie replay.** Pred: natívne snímky 09:36:50 a 09:44:30 CET. Po: štyri snímky v 45., 51., 55. a 60. minúte od nasadenia (strop 8,5); potom štyri v 66., 70., 75. a 80. minúte (strop 6,375). Rozsahy sú minimum–maximum podielov alebo percentilov jednotlivých snímok, nie percentil zo zlepených cien. Nejde o kontrolovaný A/B: menili sa udalosti i počet overených dvojíc počas obnovy ostatných zdrojov.

| Čerstvosť otvorených ponúkaných trhov | Pred | Po, 8,5 req/s | Po brzdení, 6,375 req/s |
|---|---:|---:|---:|
| Natívne, expirované | 34,87 % (09:36) | 3,04–5,90 % | 6,19–27,57 % |
| Natívne, vek p50 / p95 (s) | 162 / 525 (09:36) | 85–147 / 223–311 | 147–225 / 315–380 |
| Klasifikované, expirované | 13,28–31,92 % | 0,02–5,27 % | 3,40–22,33 % |
| Klasifikované, vek p95 (s) | 889 (09:44) | 220–301 | 293–374 |
| Klasifikované na overených spoločných udalostiach, expirované | 0,72–4,82 % | 0 % vo všetkých štyroch | 1,15–4,64 % |
| Trhy spĺňajúce podmienky výpočtu okrem veku, expirované | 6 426 / 48 396 (09:44) | 0–5,27 % | 3,39–22,34 % |

Prvý úplný prechod 329,5 s. V 60. minúte detaily 1 971/1 971, 348 483 natívnych výberov; 5 742/153 699 otvorených trhov po TTL. Z 47 809 klasifikovaných bolo po TTL osem a ani jeden zo 47 801 inak použiteľných; 17 144 klasifikovaných na overených udalostiach bez expirácie. V 80. minúte detaily 2 011/2 012, 154 548 natívnych trhov a 349 628 výberov; 2 660/47 912 klasifikovaných a 695/14 992 na overených udalostiach po TTL. V posledných ôsmich kontrolách exportnej dostupnosti nebol nesúlad kľúča, proveniencie ani dostupnosti. Jedna skoršia kontrola v 30. minúte porovnala dva trhy už začatého zápasu iba s rozhodnutím o trhu; produkčný `bridge._event` najprv zamieta celý zápas. Opravený iba porovnávač v dôkazoch, nie rozhodovanie ani počítanie veku. Pri prázdnom zdroji párovania v 24., 30. a 36. minúte sa nepripisuje nulová expirácia overeným párom.

| Intervalové rozdiely počítadiel | Pred (458 s) | Po zahriatí, min. 12–60 (2 883 s) | Po brzdení, min. 66–80 (860 s) |
|---|---:|---:|---:|
| Požiadavky/s; úspešné/celkom | 6,120; 2 802/2 805 | 7,652; 22 043/22 059 | 5,754; 4 939/4 946 |
| Úspešné plné detaily/min | 283,5 | 419,7 | 298,0 |
| Trhy vrátené typovaným prehľadom na požiadavku | 415,4 | 415,9 | 422,9 |
| Potvrdenia z typovaných dávok/min (vrátane opakovaní) | 7 776 | 3 766 | 1 181 |
| Prenos TX+RX / dekódované telo (MiB/h) | 162,7 / 2 012 | 222,6 / 2 798 | 154,7 / 1 874 |
| CPU (% jedného jadra) / pamäť cgroup na konci (MiB) | 42,3 / 740 | 42,4 / 760 | 55,9 / 779 |

Čerstvosť sa nezlepšila rastom všetkých počítadiel: pribudli úplné detaily (aj trhy mimo dávok), klesla frekvencia dávok. Odlišný ukazovateľ: počet **rôznych** klasifikovaných trhov s vlastným potvrdením za posledných 60 s bol pred zásahom 18 695 (3 602 na overených udalostiach), pri strope 8,5 medián 15 089 (4 009 overených) a pri strope 6,375 medián 9 979 (2 429 overených). Nie sú to zmeny cien ani záruka použiteľnosti páru.

**Hranica po brzdení:** o 10:34:04 `freshness_pressure` zvýšil limit 8 → 8,5. O 11:04:04 regulátor zistil zvýšenú latenciu (vedro p95 350 ms) a znížil ho na 6,375. Brzda ostala účinná. Na konci nižšieho okna bol dopyt plánu 8,88 req/s; pri 1 660 relevantných udalostiach potrebuje len jediný plný detail za 300 s aspoň 5,53 detailu/s, bez zrýchlenia overených zápasov a bez objavovania. Skutočnosť: 4,97 úspešného detailu/s vrátane pozadia. Typovaná dávka úplný detail nenahradí. V najhoršej nižšej snímke preto expirovalo 22,33 % klasifikovaných, hoci na overených zápasoch v tej istej snímke iba 2,55 %. Toto nie je garancia SLA ani dôvod zvyšovať TTL či ignorovať latenciu. V meraných vzorkách nebol aktívny arbitrážny signál; úspešné odoslanie tipu sa nepreukazovalo.

Surové agregované dôkazy: `~/Projekty/surebet-scanner-evidence/fortuna-production-freshness-h3ryr9ut/` (`metrics-before-earlier.json`, `metrics_before.json`, `final-*-native.json`, `final-*.json`, `*-resources.txt`, `ops-final-*.json`). `native` = ponúkané trhy zo samostatnej čerstvej snímky, nie všetky riadky alebo kumulatívne počty HTTP.

**Návrat:** najprv skontrolovať, že stále beží práve táto revízia, súbor má uvedenú kontrolnú sumu a predchádzajúci drop-in stále smeruje na `d92c23198`. Pri neskoršom nasadení tieto príkazy nepoužiť. Návrat tiež vyprázdni pamäťovú cache Fortuny.

```sh
ssh proxmox2 'systemctl show surebet-server-fortuna.service -p ExecStart -p DropInPaths'
ssh proxmox2 'set -eu; f=/etc/systemd/system/surebet-server-fortuna.service.d/zzzzz-fortuna-unified-detail.conf; echo "04a87388ea571905a885132b68b41ad7e1e22d0547ba340af1ed8c4eb6e1fd03  $f" | sha256sum -c -; rm -- "$f"; systemctl daemon-reload; systemctl restart surebet-server-fortuna.service'
ssh proxmox2 'systemctl is-active surebet-server-collection-guard.service surebet-server-fortuna.service && curl -fsS http://127.0.0.1:8770/healthz'
```
