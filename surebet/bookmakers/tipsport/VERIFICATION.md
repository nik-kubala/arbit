# TipsportSK – správa o overení integrácie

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
- **Čo chýba:** po opätovnom schválení jeden reálny záznam pohľadu `ASIAN_TOTAL_25`, následne samostatné overenie každého ďalšieho výslovne zvoleného pohľadu. Overiť: (1) `tabs[].matchView` sa zhoduje s požadovaným pohľadom (alebo chýba a treba ho brať z tela), (2) `offerCompetitionAnnuals[].oppHeaders` a `matches[].oppRows[].oppsTab[].{id,eventId,label,odd,bettingEnabled}` majú ten istý tvar ako v ponuke, (3) `match.id`/`oppsTab[].id` sedia s tým istým zápasom v `v3/matches/{id}`, (4) správanie pri pohľade bez zápasov a (5) veľkosť odpovede voči stropu `4e7`. Sanitizovaná odpoveď patrí do `surebet/tipsport_feed/fixtures/prematch/bulk/` s popisom v `fixtures/README.md`.
- **Overené nebolo ani poradie/tempo na živej stránke:** node testy používajú atrapu stránky; reálne trvanie jedného bulk pohľadu a správanie 401/403/429 na `v3/offer` nie je odmerané (kód chyby spracúva `get()` rovnako ako pri zozname a detaile).

## Neoverené predpoklady

- **CDP detail = úplný cenový stav.** Predpoklad stojí na tom, že `GET v3/matches/{id}` vráti celý zoznam trhov zápasu; záznam `8424987` to potvrdzuje (9 tabuliek, 14 trhov, 40 buniek). Overilo by sa porovnaním s počtom `countEventTables` v ponuke toho istého zápasu (v zázname 9 vs. 9).
- **Kontinuita predzápasových detailov.** Nevieme, či server medzi dvoma detailmi mení ceny bez záznamu; preto `max_age` 300 s. Overilo by sa dvoma detailmi po 60 s a porovnaním `odd`/`active`.
- **Chance je len potvrdenie.** Predpoklad, že `chance.mjs` posiela tie isté zápasy a trhy; overené len tvarovo (rovnaká URL a `match.id`). Overilo by sa paralelným behom oboch kanálov a porovnaním `eventId`.
- **Orezané uploady.** Predpoklad, že `trimList`/`trimDetail` sú jediné transformácie; package to deteguje (`trimmed_detail`, `parse_error`) namiesto tichého mapovania.
- **Poradie `plan.wanted`.** Predpoklad, že `tipsport.mjs` berie `plan.wanted.tipsport` a filtruje číselné ID; overené čítaním kódu, nie behom.

## Obmedzenia a zostávajúca práca

Integrácia nie je pripravená na ostrú prevádzku bez živého behu: chýba overenie proti reálnej stránke, meranie kontinuity a E2E inšpektora s reálnymi dátami. Demo `surebetov: 0` je očakávané (Bet365 len na porovnanie, pozri vyššie). Ďalšie kroky: (1) spustiť bránu s Chrome kartou (`python -m surebet.cdp_gateway serve --state-dir … --sites tipsport` + `tools/bet365-cdp/main.mjs` s `collect_all: true`), (2) porovnať dva po sebe idúce detaily toho istého zápasu, (3) `tools/dashboard_fleet.py --check` proti nasadenému serveru, (4) doplniť záznamy z reálneho behu do `surebet/tipsport_feed/fixtures` a obnoviť tabuľku v `COVERAGE.md`.
