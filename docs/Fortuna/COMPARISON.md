# Porovnávací audit integrácie Fortuna: `surebet-scanner` vs. `surebettester`

**Pozorovacie okno (synchronizované, čisto read-only):** `2026-12-04 20:52–21:09 UTC` (`21:52–22:09 CET`), plus historické logy `15:33–21:06 UTC` (`surebet_miro`) a 11,6 h ustálený beh `10:20:53–20:57:50 UTC` (`proxmox2`).
**Nasadzované verzie overené priamo na produkcii:**
- **Náš systém (`proxmox2`):** `surebet-server-fortuna.service`, release `/opt/surebet-server/releases/fortuna-prematch-ebca28049a42` = commit `ebca28049a428d30075eda5eded6cb96495d0a57` (zhodný s lokálnym worktree `/tmp/surebet-fortuna-ingestion`, vetva `feat/fortuna-ingestion`; lokálny koreň repo na `feat/tipsport-dashboard` má len starý legacy provider).
- **Kamarátov systém (`surebet_miro` / `http://127.0.0.1:8080/`):** `/Users/richdotcom/surebet/surebettester` nad commitom `ac5a9212de9c6188d23040e0844c06f7e9300666` s necommitnutým pracovným stromom. Oproti lokálnej kópii `assets/surebettester/src/providers/browser/fortuna.js` sa produkčný `fortuna.js` líši výlučne pridaním mapy `ESPORT_GAME` (`ufo:sprt:02→cs`, `03→lol`, `04→dota`, `08→ow`) a wrappera `withGame()` v `collect()`/`collectLive()`.

---

## 1. Manažérske zhrnutie (Executive summary)

**Kamarát nenašiel žiadny efektívnejší hromadný endpoint ani PREMATCH stream.** Oba systémy volajú presne tú istú päticu verejných REST endpointov `https://api.ifortuna.sk/offer` vrátane hromadného prehľadu `batch=50` a individuálneho detailu `GET /markets/api/v1_0/fixture/{fid}/markets`.

**Zdanlivo vyššia čerstvosť u kamaráta (cyklus p50 `70,8 s` vs. náš relevantný detail p50 `344,8 s` / p95 `989,3 s`) nevzniká lepšou architektúrou, ale ~6–8× vyšším nebrzdeným tempom požiadaviek** (`[INFERENCIA]` ~25–30 RPS, 15 paralelných detailov s 50 ms pauzou, `everySec: 0`, nulová ochrana proti 429/403) a zúžením ponuky na 8 športov (5 s detailmi). Daňou je **2,40 GB RAM a 53,6 % CPU len pre `chrome-fortuna`** (+ 1,07 GB / 19,8 % CPU zdieľaný Node), pravidelné zabíjanie skenovacej karty cez `memwatch` pri prelezení 1,2 GB (17 zásahov za 5,5 h → 16× pád športu a návrat na starú cache), tiché zahadzovanie chýb a akceptovanie až 5-minútových kurzov.

**Náš zberač je jednoznačne lepší v architektúre, korektnosti, úplnosti, ochrane zdroja aj efektivite zdrojov** (natívny Python bez Chrome, 767,5 MB RSS, 28,6 % jadra, 31 športov / 2 371 zápasov / 100 % detail coverage, striktné `confirmed_at` per trh, fail-closed, adaptívny regulátor, 0× 403/429 za 159 808 volaní).

**Kamarát má však jedno zásadné a okamžite využiteľné víťazstvo: šírku klasifikovaných trhov mimo futbalu a hokeja.** Na `proxmox2` zbierame všetkých **188 724 natívnych trhov**, no výpočtovo klasifikujeme len **54 503 (28,9 %)** – a z toho **97,9 %** je futbal + hokej. V našom produkčnom exporte má **hádzaná 0**, **e-športy 0**, **basketbal iba 492** a **tenis iba 93** klasifikovaných trhov, kým kamarát v tom istom okne z Fortuny vyťažuje **7 rodín trhov v basketbale (7 355 výberov), 7 v hádzanej (937), 6 v tenise (414) a 4 v e-športoch (126 + tagovanie hry `cs/lol/dota/ow`)**. Tieto dáta už na `proxmox2` máme v pamäti – ich klasifikácia nestojí **ani jednu dodatočnú HTTP požiadavku**.

> **Prevádzkové upozornenie z auditu `proxmox2`:** O `2026-12-04 20:57:48 UTC` (`21:57:48 CET`) zastavil `surebet-server-collection-guard.service` celú sadu zberačov pre **`CPU PSI some avg10 25.24% ≥ 20%`** (zmaže `/run/surebet-server/live-approved`). Fortuna sama mala 0 chýb a čistý stop. Snímka `ingest_status.json` o `20:57:50 UTC` je plne validná pre porovnanie; zníženie JSON/CPU záťaže Fortuny (~1,38 GB/h dekomprimovaného JSON, 28,6 % jadra) priamo znižuje tlak na hostiteľský guard.

---

## 2. Porovnanie architektúry

| Oblasť | Náš `surebet-scanner` (`ebca280`) | Kamarátov `surebettester` (`ac5a921` + dirty) | Víťaz |
|---|---|---|---|
| **Transport** | Natívny Python `requests`/`PoliteHTTP` (`surebet/fortuna/api.py`, `surebet/ingestion/transport/http.py`), bez prehliadača | In-page `fetch()` cez Puppeteer `page.evaluate` v bežiacom debug Chrome (`port 9303`, `src/providers/browser/fortuna.js:112-279`) | **My** |
| **Procesný model** | Izolovaná systemd služba `surebet-server-fortuna` (`python -m surebet.ingestion serve :8770`), export `/odds/v1` pre Scanner + Inspector | Všetky knihy v jednom Node procese (`src/server.js`) + dedikovaná inštancia Chrome pre Fortunu (`chrome-fortuna`, 10 procesov) | **My** |
| **Model dát** | **Collect all, classify few**: zber 100 % natívnych športov/trhov do `OddsStore`, sémantika až cez overené `TYPE_RULES` (`mapping.py`), zvyšok viditeľný v pokrytí | **Filter at fetch**: zber len 8 povolených športov a len trhov v hardcoded slovenskej mape `MARKETS` (`fortuna.js:55-105`); zvyšok sa ani nežiada alebo zahodí | **My** (zber) / **Kamarát** (šírka klasifikácie mimo futbal/hokej) |
| **Objavovanie katalógu** | Dynamické: `sports` → `tournaments` → `matches` + `outrights` + `races`; stráženie neúplných zoznamov (`partial_listing`) | Hardcoded tabuľka 16 športov (`fortuna.js:22-41`), z toho 8 zapnutých v `settings.json`; žiadne `sports` volanie, žiadne outrighty/dostihy | **My** |
| **Plánovač obnovy** | Prioritná fronta s pásmami podľa štartu, `fit_scale`, oddelením `relevant` vs. `unsupported` (pozadie 30/45 min), boost sloty (`HOT_SHARE=0,25`), bočný typovaný prehľad (`side_batch=50`) | Sériová slučka cez 8 športov: v každom športe odznova všetky turnaje → overview dávky po 50 → detaily pre všetky zápasy 5 športov; `everySec: 0` = okamžité opakovanie | **My** |
| **LIVE podpora** | Kód existuje (`fortuna/live.py`: SockJS/STOMP push + REST snímky), v produkcii vypnuté (`FORTUNA_LIVE=0`) | Aktívny REST polling `collectLive()` (`timeFilter=live`, bez detailov, každých ~15 s) | **Kamarát** (v produkcii aktívne) / **My** (architektonicky – push vs. polling) |
| **Kontinuita a fail-closed** | `OddsStore` tombstones, per-trh `confirmed_at` + `max_age`, `Health.usable`, `ACCESS-STOP` marker | Replace cache per šport, pri páde športu reuse starej cache až 5 min (`index.js:198-201`), žiadny fail-closed na HTTP chyby | **My** |

---

## 3. Porovnanie endpointov

Oba systémy komunikujú výlučne cez `GET` na `https://api.ifortuna.sk/offer`. Žiadny z nich nepoužíva GraphQL, skrytý hromadný detail ani PREMATCH WebSocket.

| Endpoint (`/offer/...`) | Náš zberač (`prematch.py:41-49`) | Kamarátov zberač (`fortuna.js:127-264`) | Čo skutočne potvrdzuje za 1 požiadavku | Rozdiel v praxi |
|---|---|---|---|---|
| `GET /structure/api/v1_0/sports?timeFilter=all` | Áno (TTL 300 s, `prematch.py:41,1566`) | **Nie** (športové ID hardcoded) | Autoritatívny zoznam všetkých športov | My objavíme nové/neštandardné športy automaticky |
| `GET /structure/api/v1_0/sport/{sid}/tournaments?categories=true&timeFilter={all\|live}` | Áno (TTL 180 s, `prematch.py:42,1568`) | Áno (`fortuna.js:237`), cap 400 prematch / 150 live, každý cyklus odznova | Zoznam súťaží športu + `fixturesCount` | Kamarát volá turnajový strom každých ~70 s pre všetkých 8 športov bez cache |
| `GET /structure/api/v1_0/tournament/{tid}/matches?timeFilter={all\|live}` | Áno (TTL 900 s, 404 = prázdny, retry ≥60 s pri partial, `prematch.py:43,1571`) | Áno (`fortuna.js:246`), `.catch(() => null)` ticho preskočí zlyhaný turnaj | Zápasy turnaja (bez kurzov) | My chránime pred stratou zápasov pri čiastočnej odpovedi; kamarát turnaj ticho zahodí |
| `GET /structure/api/v1_0/tournament/{tid}/outrights?timeFilter=all` | Áno (`prematch.py:44,46`) | **Nie** | Dlhodobé stávky turnaja | Zbierame pre úplnosť (41 outrightov); bez sémantiky |
| `GET /structure/api/v1_0/sport/{sid}/races?timeFilter=all` | Áno (`prematch.py:45,1574`) | **Nie** | Dostihy športu | Zbierame pre úplnosť (28 dostihov); bez sémantiky |
| `GET /markets/api/v1_0/codebook/sport/{sid}/overview-market-types?timeFilter=all` | Áno (TTL 6 h, `prematch.py:49,1576`) | Áno (TTL 1 h, `fortuna.js:123,127`, 404 cachované ako `{}`) | Zoznam typov trhov podporovaných v typovanom prehľade | **Kľúčový rozdiel:** my posielame až 64 codebook typov; kamarát filtruje len na chcené typy z `MARKETS` |
| `GET /markets/api/v1_0/fixtures/markets/overview?fixtureIds=...&marketTypeIds=...` | Áno (`side_batch=50`, fallback netypovaný `batch=2`, `prematch.py:48,1984-2053`); aditívne | Áno (`batch=50`, `fortuna.js:262-264,448`); len pre vybrané `marketTypeIds` | Vybrané hlavné trhy do 50 zápasov naraz (server-side strop ~18–26 trhov/zápas, ≤3 línie/typ) | Kamarát nemrhá serverovým stropom na neklasifikované typy; naše typované overview má 574 KB/volanie dekomprimovaného JSON |
| `GET /markets/api/v1_0/fixture/{fid}/markets` | Áno (`prematch.py:47,2003`), úplná náhrada všetkých trhov zápasu | Áno (`fortuna.js:204`), len pre 5 `DETAIL_SPORTS` (futbal, hokej, basketbal, hádzaná, volejbal), 15 paralelne / 50 ms delay | Kompletná ponuka všetkých trhov 1 zápasu | Rovnaký endpoint; u nás autoritatívny zdroj s `replace=True`, u kamaráta len doplnok k overview (dedup „first wins“) |
| LIVE WebSocket / STOMP (`wss://ws-offer.ifortuna.sk/stomp/...`) | Implementované (`fortuna/live.py:57-61,1509`), v produkcii vypnuté (`FORTUNA_LIVE=0`) | **Nie** (LIVE rieši REST pollingom s `timeFilter=live`) | Push delty LIVE trhov a skóre | Náš navrhnutý LIVE transport je výrazne šetrnejší, ale zatiaľ nenasadený |

**Kľúčový záver k endpointom:** Kamarát **nemá** žiadny neznámy endpoint. Jediná praktická výhoda v práci s endpointmi je **cielený výber `marketTypeIds` v `fixtures/markets/overview`** (žiadanie iba overených typov trhov namiesto všetkých až 64 typov z codebooku), čo znižuje objem odpovede a zvyšuje podiel užitočných trhov pod serverovým stropom na zápas.

---

## 4. Porovnanie konfigurácie a tempa požiadaviek

### Konfiguračné cesty a nasadené hodnoty

- **Náš systém (`proxmox2`):**
  - `/etc/surebet-server/fortuna.env`: `BOOKMAKERS=fortuna`, `INGEST_REMOTE=`, `FORTUNA_LIVE=0`, `INGEST_LOCK_DIR=/var/lib/surebet-server/locks`
  - Drop-iny `/etc/systemd/system/surebet-server-fortuna.service.d/`:
    - `97-bandwidth-release.conf` (`ExecStart` venv z `6c70d5184ddc`)
    - `99-zzzz-fortuna-technical-rate.conf` (`FORTUNA_PREMATCH_MAX_RPS=10`)
    - `99-zzzzz-fortuna-prematch-discovery.conf` (`PYTHONPATH=/opt/surebet-server/releases/fortuna-prematch-ebca28049a42`)
  - Defaulty z `surebet/config.py:91-120` a `surebet/bookmakers/fortuna/adapter.py:362-387`: `FORTUNA_MODE=balanced`, `FORTUNA_MARKETS=detail`, `FORTUNA_OVERVIEW_REFRESH=1`, `FORTUNA_SIDE_BATCH=50`, `FORTUNA_OVERVIEW_BATCH=2`, `FORTUNA_SIDE_TYPE_CAP=64`, `FORTUNA_WORKERS=2`, `FORTUNA_MIN_INTERVAL=0.25`, `FORTUNA_MAX_AGE_FACTOR=2`, `FORTUNA_RATE_WINDOW_SEC=900`.
  - Stav regulátora: `/var/lib/surebet-server/fortuna/native_rate.json`; STOP marker: `/var/lib/surebet-server/fortuna/ACCESS-STOP` (neexistuje).
- **Kamarátov systém (`surebet_miro`):**
  - `~/surebet/surebettester/data/settings.json`: `bookmakers.fortuna = { enabled: true, source: "browser", port: 9303, everySec: 0, maxStakePerBet: 5 }` (bez `sportsParallel`, bez `fortunaMaxTournaments`/`fortunaMaxDetail`), `pollSeconds: 5`, `waitForBooks: false`, `maxOddsAgeSec: 300`, `liveSeconds: 15`, `liveMaxAgeSec: 20`, `scanSports`: 8 športov.
  - Hardcoded v `src/providers/browser/fortuna.js`: `maxTournaments: 400`, `detailBudget: 9999` (`:445,450`), turnaje `concurrency: 3, delayMs: 150` (`:446-447`), overview `batch: 50` (`:448`), detail `concurrency: 15, delayMs: 50` (`:468`), LIVE `maxTournaments: 150, concurrency: 8, delayMs: 0` (`:503`).

### Porovnanie riadenia tempa a meraného správania

| Parameter | Náš `proxmox2` (`ebca280`) | Kamarátov `surebet_miro` |
|---|---|---|
| **Počiatočné tempo** | `4,0 RPS` (`FORTUNA_MIN_INTERVAL=0.25`) | Bez RPS stropu; pevné chunky (`3` turnaje / 150 ms; `15` detailov / 50 ms; `8` LIVE / 0 ms) |
| **Riadenie tempa** | Adaptívny regulátor (`ingestion/transport/rate.py`, okno 900 s, perzistentný `native_rate.json`) + centrálny `RateLimiter` naprieč workermi | **Pevné, neadaptívne** — žiadny rate controller, žiadne meranie RPS ani latencie |
| **Technické maximum** | `10 RPS` (`FORTUNA_PREMATCH_MAX_RPS=10`) | Neobmedzené (viazané len počtom chunkov a Chrome/sieťovou latenciou) |
| **Prevádzkový / tvrdý strop** | Efektívne **`4,0 RPS`** (`FORTUNA_HARD_MAX_RPS` nenastavený → `min(4.0, ceiling)` v `adapter.py:368-369`) | Žiadny (`everySec: 0` okamžite spúšťa ďalší cyklus) |
| **Autorizovaný rozpočet (doložený)** | **`4,0 RPS`**, 2 workery (R9 rampa 18. 11. 2026: 2/4/6/8 RPS čisté 200 → polovica čistého stropu = 4/s; `docs/adaptive-bookmaker-rates.md:11`, `VERIFICATION.md:80-93`) | **Nedoložený / neexistuje** (úspešné odpovede nie sú dôkazom autorizácie) |
| **Skutočne namerané RPS** | **`3,82 RPS`** (okno 408 s: `3,819/s`, využitie `95,5 %`; 1 h: `3,83/s`; 60 s: `3,73/s`; 159 808 req / 11,6 h = `3,82/s`) | **Nedostupné** (nemeria sa). `[INFERENCIA]` z rozmeru ponuky: ~1 800–2 100 detailov + ~60–100 štruktúr/prehľadov za ~70,8 s ≈ **`25–30 RPS` prematch** + LIVE pulzy každých 15 s |
| **Súbežnosť a pacing** | `2` workery, `max_in_flight=2`, globálne serializované štarty `≥0,25 s` | `1` sériový prúd cez športy, vnútri **`3`** (turnaje), **`15`** (detaily), **`8`** (LIVE) paralelných `fetch()` naraz; žiadna koordinácia medzi prematch a live slučkou |
| **Burst správanie** | Žiadne burstané nárazy (token/interval pacing na pruh) | Silné bursty: 15 súčasných detailových GET každých 50 ms + 8 súčasných LIVE GET bez pauzy |
| **Backoff a `Retry-After`** | `brake()` = −25 %, exponenciálny backoff do 300 s (429/503 do 900 s s jitterom), rešpektuje `Retry-After` (sekundy aj HTTP dátum); zotavenie po 2 zdravých oknách | **Žiadny** (`fortuna.js` neobsahuje `429`, `403`, `Retry-After`, `backoff` ani retry; pauza v `detailQueue.js` sa na Fortunu nevzťahuje) |
| **Spracovanie chýb / STOP** | `401/403/407`, CF challenge a (so STOP súborom) `429` = **terminálny STOP** + `ACCESS-STOP` marker (maže len človek), `Health.usable=False`. Pozn.: `FortunaHTTP` zatiaľ dedí `redirects=True` (na rozdiel od Tipos `redirects=False`). | Turnaj/detail chyba = `.catch(() => null)` (tiché vynechanie); chyba overview/tournaments zabije šport → 5 min reuse cache → ďalší cyklus plnou rýchlosťou bez brzdy |

**Rozlíšenie príčiny výkonu:** Rozdiel v čase cyklu je **úplne vysvetlený rozdielom objemu požiadaviek (~3,82 RPS vs. `[INFERENCIA]` ~25–30 RPS) a menším počtom športov/detailov (5 vs. 31)**, nie vyššou efektivitou endpointov. Pri rovnakom strope 4 RPS by kamarátova architektúra (každý cyklus nanovo všetky turnaje + žiadna prioritizácia podľa štartu + žiadny fit-plánovač) bola výrazne pomalšia a strácala by dôležité zápasy pred štartom.

---

## 5. Porovnanie pokrytia a čerstvosti

### A. Kompletnosť ponuky (synchronizované okno `2026-12-04 20:56–21:09 UTC`)

| Metrika | Náš `proxmox2` (`20:57:50 UTC`, `ingest_status.json`) | Kamarátov `surebet_miro` (`20:56–21:09 UTC`, `/api/coverage` + `/api/marketcov` + `surebet.db`) |
|---|---|---|
| **Objavené športy** | **31 / 31** (zo 37–38 listovaných; 6 bez zápasov) | **8** skenovaných (16 hardcoded v `fortuna.js`, 8 vypnutých v `settings.json`) |
| **Súťaže** | **449 / 449** (479 turnajov ok, 0 failed; 2 esports turnaje mali nesúlad počtu 0/2 a 0/4) | **Nedostupné** (cap 400/šport prematch, 150 live; nad cap tiché odstrihnutie) |
| **PREMATCH zápasy** | **2 371** (100 % detail `2 371/2 371`) + **41 outrightov** + **28 dostihov** (2 528 známych) | **1 970–2 034** raw parse (5,5 h p50 `2 062`, p95 `2 152`); **1 784** v zgrupovanom `/api/coverage`; 0 outrightov, 0 dostihov, SRL filtrované |
| **Natívne trhy / výbery** | **188 724** natívnych trhov / **425 824** výberov (`425 485` offered) | Raw natívne sa neukladajú; iba filtrované: **~66 545** výberov p50 (5,5 h; rozsah 45 601–69 962) / **64 714** v `/api/marketcov` |
| **Klasifikované / výpočtovo oprávnené** | **54 503 trhov** (28,9 % natívnych) | **100 %** zozbieraných (~64,7–66,5 tis. výberov), vstup do arbu len ak sa spárujú s 2.+ knihou (~280–290 Fortuna zápasov/cyklus sa nepáruje) |
| **Úplnosť detailov** | **100,0 %** (`2 371/2 371`), kompletné natívne trhy | Len **5 športov** (`football, hockey, basketball, handball, volleyball`); tenis, stolný tenis, e-športy a 8 ďalších bez detailu; pri chybe detailu tichý fallback na overview |
| **LIVE ponuka** | **0** (`FORTUNA_LIVE=0`) | **97–207** zápasov (5,5 h p50 `179`), iba overview bez detailu |

#### Porovnanie po športoch v rovnakom okne (`20:56–21:09 UTC`)

| Šport (`native ID`) | Naše zápasy | Kamarátove zápasy (`/api/coverage`) | Naše natívne trhy | **Naše klasifikované trhy** | **Kamarátove klasifikované výbery (rodiny)** |
|---|---:|---:|---:|---:|---|
| Futbal (`00`) | 1 103 | 1 013 | 162 189 | **43 899** | **45 220** (14 rodín: h2h, totals, spreads, dnb, btts, 1h/2h, home/away totals…) |
| Hokej (`0w`) | 186 | 186 | 10 769 | **9 448** | **9 656** (12 rodín: h2h, ot_h2h/totals, spreads, btts, dnb, p1/p2/p3…) |
| Basketbal (`0i`) | 265 | 255 | 6 402 | **492** *(iba víťaz!)* | **7 355** (7 rodín: h2h, totals, spreads, 1h_h2h/totals, q1_h2h/totals) |
| Volejbal (`0m`) | 111 | 108 | 982 | **537** | **948** (5 rodín: h2h, set1_h2h/totals, points_totals, sets_totals) |
| Tenis (`0x`) | 97 | 90 | 608 | **93** *(iba víťaz!)* | **414** (6 rodín: h2h, set1_h2h/totals, sets_spreads/totals, games_totals) |
| Hádzaná (`0y`) | 68 | 68 | 956 | **0** | **937** (7 rodín: h2h, totals, spreads, 1h_h2h/totals, 2h_h2h/dnb) |
| Stolný tenis (`0j`) | 34 | 34 | 34 | **34** | **58** (1 rodina: h2h) |
| E-športy (`02/03`) | 43 | 30 | 504 | **0** | **126** (4 rodiny: h2h, map1_h2h/totals, map_totals + tag hry) |
| Zvyšných 22+ športov | **457** | **0** | **12 693** | **0** | **0** *(ticho ignorované)* |

*Poznámka k jednotkám:* náš `ingest_status.json` vykazuje klasifikované **trhy** (priemer ~2,5–3 výbery/trh), kamarátov `/api/marketcov` vykazuje **výbery (selections)**. Napriek tomu rozdiel pri basketbale (492 trhov vs. 7 rodín / 7 355 výberov), hádzanej (0 vs. 7 rodín), tenise (93 trhov = len winner vs. 6 rodín) a e-športoch (0 vs. 4 rodiny) je nespochybniteľne obrovský. Naopak vo futbale a hokeji máme hlbšiu klasifikáciu vrátane 3-way európskych handicapov, multigólov, tímových polčasov/tretín a combo trhov (`mapping.py:154-385`).

### B. Čerstvosť, plánovanie a TTL

| Metrika čerstvosti | Náš `proxmox2` (`20:57:50 UTC`, merané) | Kamarátov `surebet_miro` (`15:33–21:06 UTC`, merané / `[INFERENCIA]`) |
|---|---|---|
| **Vek potvrdenia p50 / p90 / p95 / p99 (všetky)** | Detail: **444,1 s / nedostupné / 2 064,3 s / 2 168,5 s** (max 2 617,6 s) | Per-trh percentily: **nedostupné**. Proxy cache age pri polle (`n=159`): **p50 37 s / p90 67 s / p95 69 s / p99 82 s** |
| **Relevantné (podporované) zápasy** | 1 746 fx: **p50 344,8 s / p95 989,3 s / p99 1 045,1 s** (max 1 154,6 s; target 549–1 099 s) | Nerozlišuje podporované vs. nepodporované (nepodporované nezbiera) |
| **Nepodporované trhy / športy** | `unsupported_markets` (161 fx): **p50 873,3 s / p95 2 165,9 s**; `unsupported_sport` (464 fx): **p50 1 424,4 s / p95 2 162,9 s** (target 2 700 s) | Nezbiera |
| **Hlavné (overview) vs. detail-only** | `overview_age_sec` (2 368 fx): **p50 213,9 s**, ale **p95 41 652,4 s (11,6 h!)** – časť zápasov nedostáva obnovu typovaným prehľadom; detail pokrýva všetko | Percentily **nedostupné**. Spot check `/api/odds?q=coachella` (21:00 UTC): hlavné 25 s, detail-only 22 s. `[INFERENCIA]` detail je v jednom cykle o 10–40 s mladší než overview (beží po ňom) |
| **Čerstvosť podľa času do štartu (refresh gap)** | `≤1 h` (263 fx): **p50 123,9 s / p95 313,7 s / p99 354,8 s**; `≤6 h` (674 fx): **p50 251,7 s / p95 2 701,5 s**; `≤24 h`: **p50 555,0 s**; `rest`: **p50 1 114,8 s** | **Nedostupné** (neprioritizuje podľa štartu okrem zoradenia pre `detailBudget`, ktorý je fakticky neobmedzený `9999`) |
| **Dĺžka úplného cyklu** | Est. detail pass `592,8 s`; reálny plný priechod vrátane pozadia `2 617,6 s` (43,6 min); `first_complete_sec = 934,6 s` | Prematch `scanMs` (`n=159`): **p50 70,8 s / p90 72,8 s / p95 74,5 s / p99 89,2 s** (max 111,4 s). LIVE (`n=407`): **p50 3,41 s / p95 4,71 s** |
| **Prioritizácia a dynamika** | 4 priority (`classification`, `relevant`, `unsupported_markets`, `unsupported_sport`), `fit_scale=0,762` (`queue_fit_scale=0,61`), overdue relevant pred novými snímkami; `boost()` pre hot arby existuje (`HOT_SHARE=0,25`), ale v produkčnej snímke `schedule.hot=0` (nebol aktívne posielaný) | Žiadna dynamická prioritizácia; všetky povolené športy idú sériovo rovnakým cyklom |
| **TTL, expirácia a staré ceny vo výpočte** | `max_age = 2 × interval kanála` (min 60 s), zamknuté pri prijatí; **43 expirovaných zápasov** je tvrdo vyradených v `bridge.py`; starý kurz do výpočtu nevstúpi | Plošne **`maxOddsAgeSec = 300 s`** prematch (`20 s` live) v `arb.js:552`. Pri zlyhaní športu (napr. `memwatch` reload) vracia starú cache do 5 min → **akceptuje ceny staré až 5 min** |

**Rozlíšenie skutočnej čerstvosti od dlhšieho TTL:** Kamarát dosahuje kratší skutočný vek kurzov pre 8 športov (~37–71 s v zdravom cykle, nie len dlhým TTL), no **výlučne za cenu ~6–8× vyššieho tempa požiadaviek**; pri 16 výpadkoch športov spôsobených `memwatch` reloadom však jeho dlhé 300 s TTL pustí do arbitráže až 5-minútové neaktuálne ceny. Náš systém má pri 4 RPS dlhší vek (`p50 345 s` relevant, `124 s` pre `≤1 h`), ale prísne oddeľuje čerstvosť od TTL a expirované kurzy nikdy nevypočíta.

### C. Korektnosť, efektivita a zdroje (merané vs. inferencie)

| Rozmer | Náš `proxmox2` | Kamarátov `surebet_miro` |
|---|---|---|
| **Čiastočná vs. úplná odpoveď** | Prísne oddelené: detail = `replace=True`; netypovaný prehľad maže len vlastné jednolíniové typy; typovaný bočný prehľad je čisto aditívny a neobnovuje `markets_at`; `Market.overview_request=(started_at, side)` bráni predĺženiu TTL po 404 alebo oneskorenom detaile | Zmiešané bez indikácie: detail zlyhanie = tichý fallback na overview; pri kolízii `seen` key vyhráva **prvý (starší overview)** namiesto novšieho detailu (`fortuna.js:383,472-486`) |
| **Časové pečiatky** | Skutočne per-trh (`Market.received_at` → `confirmed_at` + vlastný `max_age`) | Per-batch (overview 50 zápasov) / per-chunk (15 detailov) uložené na výber (`o.updated`) |
| **Out-of-order odpovede** | Monotónne `Result.started_at` + `request_floor`; staršia odpoveď sa zahodí (`outdated_skips: 0` v snímke) | Žiadna ochrana (spolieha sa na sériový beh v jednom športe; pri `collectLive` súbežne s `collect` nechránené) |
| **Suspenzie, zrušenia, štart** | Ne-ACTIVE / `has_markets=false` → `SUSPENDED`; po štarte stop obnovy detailu + kontrola nadradeného zoznamu; zmena `start_ms` resetuje stav; bez potvrdeného posunu mimo výpočet | Ne-ACTIVE zmizne, non-OPEN handicap vyhodí celý trh (`fortuna.js:302`), no žiadny špeciálny lifecycle pre posunuté/začaté zápasy (spolieha sa na `includeLive: false` a 20 min–3 h párovacie okno) |
| **RAM** *(merané)* | **`767,5 MB` RSS** (cgroup peak `764,1 MB`, 5 vlákien, 7 FD) | **`chrome-fortuna`: `2 396,3 MB` RSS (2,40 GB, 10 procesov)** – samotný renderer `1 726,7 MB`, pravidelne lezie k `2 025 MB` pred kill/reloadom; + zdieľaný `node src/server.js` `1 070,4 MB` |
| **CPU** *(merané)* | **`28,6 %` 1 jadra** (`3 h 19 min 18 s` za 11,6 h behu) | **`chrome-fortuna`: `53,6 %` CPU** (renderer `36,6 %` / 17 min CPU za 50,5 min, GPU `20,7 %` / 8 min 50 s, NetworkService `2 min 30 s`); + zdieľaný Node `19,8 %` |
| **Prenos dát (bandwidth)** *(merané)* | **103,7 MiB/h wire RX** (6 h: 109,5 MiB/h; 11,6 h: 1 230,3 MB wire / **16 162,5 MB dekomprimovaného JSON** = **~1,38 GB/h JSON**). Detail: 79,1 % req, 950,6 MB wire / 12,18 GB JSON; overview: 4,2 % req, 218 MB wire / **3,84 GB JSON** (**574 KB JSON/volanie!**) | **Nedostupné** (nemeria sa; Chrome natívne podporuje brotli, ale pri ~6–8× vyššom RPS je celkový dekomprimovaný objem rádovo vyšší – aj preto renderer žerie 1,7–2,0 GB RAM) |
| **Latencia a chybovosť** *(merané)* | Latencia 60 s: **p50 72,1 ms, p95 168,0 ms, p99 244,0 ms** (408 s: p50 100 / p95 175 ms). Chybovosť **0,13–0,25 %** (z 159 808 volaní len 356 `404 not_found` na turnajoch/zápasoch; **0× 403, 0× 429, 0× 5xx**) | Latencia a HTTP statusy: **nedostupné**. Logy `surebet.db` (5,5 h): **17× `memwatch` zásah**, **16× `reused` pád športu** (`Execution context was destroyed`), 0 zalogovaných 429/403 (v detailoch/turnajoch sa ale ticho zahadzujú) |
| **Redundantné požiadavky a práca** | Štruktúra obmedzená TTL (len 16,7 % volaní); najväčšia réžia je JSON parsing (1,38 GB/h), `overview` s 64 typmi (3,84 GB JSON, hoci 95 % cien je neklasifikovaných), a kópie v `views()`/`status()`/`store.sources()` každé 2 s | Každých ~70 s nanovo celá pyramída turnajov + overview pre 5 športov, ktorých detaily vzápätí sťahuje znova (duplicitné trhy sa zahodia až v `parse()`), plus `memwatch` stráca rozbehnuté športy |

---

## 6. Silné a slabé stránky oboch riešení

### Náš `surebet-scanner` (`ebca280`)
- **Silné stránky:**
  - Natívny Python transport bez prehliadača (3× menej RAM a ~2× menej CPU než `chrome-fortuna`, žiadne úniky pamäte ani `Execution context destroyed`).
  - Stopercentné dodržanie „Collect all, classify few“: 31 športov, 449 súťaží, 2 371 zápasov so 100 % detail coverage, outrighty aj dostihy, viditeľné medzery.
  - Špičková sémantická korektnosť: per-trh `confirmed_at`/`max_age`, aditívny bočný prehľad s väzbou na požiadavku, out-of-order ochrana, striktný PREMATCH start lifecycle, fail-closed, 0× 403/429.
  - Dospelý adaptívny regulátor tempa (`rate.py`), meranie latencie, bandwidth a rozkladu po endpointoch.
  - Značne hlbšia overená sémantika vo futbale a hokeji (európske handicapy, multigóly, tímové polčasy/tretiny, combo trhy).
- **Slabé stránky:**
  - **Veľká medzera v klasifikácii mimo futbalu a hokeja:** 0 klasifikovaných trhov v hádzanej a e-športoch, len základný víťaz v basketbale (492) a tenise (93) – napriek tomu, že natívne dáta už zbierame!
  - **Nevyužitý potenciál bočného typovaného prehľadu:** posielame až 64 typov z codebooku → narážame na serverový strop trhov/zápas a sťahujeme 3,84 GB JSON (574 KB/volanie), pričom `overview_age_sec p95` je `41 652 s` (11,6 h).
  - **Nízka frekvencia obnovy vzdialenejších relevantných zápasov pri 4 RPS** (`relevant` p50 `345 s`, p95 `989 s`; `schedule.hot=0` – dynamický arb boost nebol v produkcii aktívne kŕmený).
  - **Vysoká CPU réžia JSON parsingu a kopírovania** (`28,6 %` 1 jadra, `1,38 GB/h` dekomprimovaného JSON, `views()`/`status()` pod lockom, chýba `brotli` vo venve → `gzip`).
  - **`FORTUNA_LIVE=0`** (LIVE zber vypnutý v produkcii) a drobný detail: `FortunaHTTP` nemá `redirects=False`.

### Kamarátov `surebettester`
- **Silné stránky:**
  - **Vynikajúca šírka klasifikovaných trhov naprieč 8 športmi** (basketbal 7 rodín, hádzaná 7, tenis 6, e-športy 4 vrátane `ESPORT_GAME` tagovania `cs/lol/dota/ow`, futbal 14, hokej 12).
  - **Cielený filter `marketTypeIds` v `fixtures/markets/overview`**: pýta si len typy, ktoré vie využiť → neplýtva serverovým stropom na neklasifikované typy.
  - **Jednoduchý, funkčný LIVE REST zber (`timeFilter=live`)** s p50 cyklom 3,4 s.
  - Praktické doménové guardy: detekcia **SRL** (`\bSRL\b`) a overround kontrola párov (`0,95 ≤ Σ1/p ≤ 1,15`).
- **Slabé stránky:**
  - **Kritické prevádzkové riziko:** žiadna 403/429 detekcia, žiadny `Retry-After`, žiadny backoff, neautorizovaných ~25–30 RPS v burstoch po 15 paralelných detailov.
  - **Ťažký a nestabilný Chrome transport:** `chrome-fortuna` žerie 2,40 GB RAM a 53,6 % CPU; `memwatch` opakovane zabíja kartu (17× / 5,5 h) a uprostred skenu ničí kontext (16× pád športu na starú cache).
  - **Tiché straty a porušenie „Collect all“:** 22+ športov ignorovaných, cap 400 turnajov, zlyhané turnaje/detaily ticho zahodené, 5 športov má detail a zvyšok nie.
  - **Korektnostné diery:** pri kolízii overview vs. detail vyhráva starší overview; 300 s plošné TTL púšťa po výpadku až 5-minútové ceny; žiadne metriky RPS, latencie, chybovosti ani čerstvosti; ~280–290 nespárovaných Fortuna zápasov/cyklus.

---

## 7. Mechanizmy hodné prevzatia (a čo NEPREBERAŤ)

**Čo jednoznačne NEPREBERAŤ:** Chrome in-page fetch, odstraňovanie rate limitu / 15-násobné bursty bez backoffu, hardcoded zoznam športov, zahadzovanie neklasifikovaných trhov pri zbere, 300 s plošné TTL ani tiché `.catch(() => null)`.

### M1. Rozšírenie klasifikácie (`TYPE_RULES`) na basketbal, hádzanú, tenis, volejbal a e-športy
- **Ako funguje u kamaráta:** `fortuna.js:55-105, 133-191` mapuje konkrétne slovenské názvy trhov a `marketTypeId` pre 16 športov (vrátane basketbalu s rozlíšením „vrátane predĺženia“ vs. riadny čas 1. polčas/štvrtina, tenisu gemy/sety, hádzanej 1H/2H/spreads/totals a e-športov mapy/kolá).
- **Čo robíme inak:** Zbierame všetky natívne trhy všetkých 31 športov, ale v `surebet/bookmakers/fortuna/mapping.py:154-415` máme `TYPE_RULES` iba pre futbal a hokej; basketbal a tenis majú len `NAME_RULES` na víťaza zápasu, hádzaná a e-športy nemajú nič.
- **Oporný dôkaz:** Produkčné porovnanie `20:56–21:09 UTC` – basketbal `492` klasifikovaných trhov (zo `6 402` natívnych) vs. `7 355` výberov u kamaráta; hádzaná `0 / 956` vs. `937`; tenis `93 / 608` vs. `414`; e-športy `0 / 504` vs. `126`.
- **Očakávaný prínos:** **+5 000 až +10 000 výpočtovo oprávnených výberov pri 0 dodatočných HTTP požiadavkách**, a súčasne automatické povýšenie basketbalových, tenisových, hádzanárskych a e-športových zápasov z `unsupported_markets` do `relevant` v našom plánovači!
- **Riziká korektnosti:** Vysoké pri neoverenom kopírovaní – napr. v basketbale musí byť prísne oddelené „vrátane predĺženia“ (`OVERTIME`) od 1./2. polčasu (`REGULATION` vs. `ot_2h_h2h`), v tenise/stolnom tenise pravidlá skreču (`fortuna_retirement` v `docs/arbitrage-market-coverage.md:126`), v hádzanej riadny čas. Každé pravidlo v `mapping.py` musí niesť dôkaz (`syntheticGroupKey` + herný plán + uložený detail fixture podľa `/skill:bookmaker-integration`).
- **Náročnosť:** Stredná (čisto v `mapping.py` + fixtures + `tests.py` + `evidence`).
- **Požadované overenie:** Uložené produkčné detail fixtures pre basketbal/hádzanú/tenis/e-športy → overenie `syntheticGroupKey` a cien voči hernému plánu ÚRHH `000884/2025` → `python -m surebet.ingestion evidence fortuna` + `check_integration.py fortuna` + falošné arbitráže cez `testkit`.

### M2. Cielené filtrovanie `marketTypeIds` pre bočný typovaný prehľad (`overview`)
- **Ako funguje u kamaráta:** `marketTypes()` (`fortuna.js:132-140`) z codebooku vyberie len `marketTypeId` zodpovedajúce klasifikovaným trhom a len tie pošle do `/fixtures/markets/overview?fixtureIds=...&marketTypeIds=...`.
- **Čo robíme inak:** `prematch.py` posiela z codebooku až `FORTUNA_SIDE_TYPE_CAP=64` typov bez ohľadu na to, či sú klasifikované. Server uplatní per-fixture strop (~18–26 trhov/zápas), čím časť slotov zaplnia neklasifikované typy, zatiaľ čo odpoveď nafúkne na **574 KB JSON/volanie** (`3,84 GB` za 11,6 h) a `overview_age_sec p95` ostáva `41 652 s`.
- **Oporný dôkaz:** `ingest_status.json` (`overview`: `6 688` req = `3 842 MB` dekomprimovaného tela; `overview_age_sec p95 = 41 652,4 s`) + `INTEGRATION.md:30` (deterministický server-side cap 12→18, 13→19, 33→26).
- **Očakávaný prínos:** Menšie JSON odpovede o ~50–70 % v overview kanáli (nižšie CPU/JSON parsovanie), vyššia hustota výpočtovo použiteľných hlavných trhov potvrdených na 1 request (50 zápasov), a viac kapacity pre včasnú obnovu hlavných trhov. **Zachováva „Collect all, classify few“**, pretože kompletný detail (`fixture/{fid}/markets`) naďalej zbiera 100 % natívnych trhov!
- **Riziká korektnosti:** Nízke – typovaný bočný prehľad je už dnes čisto aditívny (`_merge_additive`) a chýbajúci trh nemaže. Treba zabezpečiť, aby zoznam typov odvodzoval dynamicky z `mapping.py` (`TYPE_RULES` / `TYPE_NAME_RULES`), nie z duplicitnej ručnej tabuľky.
- **Náročnosť:** Nízka (zmena filtrovania codebooku v `prematch.py` / `adapter.py`).
- **Požadované overenie:** Offline replay + simulácia `schedsim.py` (počet klasifikovaných trhov/req, objem JSON, bez regresie v `overview_request` TTL sémantike).

### M3. Identifikácia konkrétneho e-športového titulu z Fortuna sport ID (`ESPORT_GAME`)
- **Ako funguje u kamaráta:** Produkčný `fortuna.js:21-23` mapuje `ufo:sprt:02→cs`, `03→lol`, `04→dota`, `08→ow` a pripája `game` ku každému e-športovému eventu, aby matcher nespároval rovnaký klub (napr. NAVI, G2) z CS2 s LoL/Dota2.
- **Čo robíme inak:** `by_sport` mapuje `ufo:sprt:02` aj `ufo:sprt:03` na spoločný šport `esports` bez rozlíšenia titulu v metadátach pre párovanie.
- **Oporný dôkaz:** Skutočná produkčná zmena na `surebet_miro` (jediný diff proti lokálnej kópii `assets/surebettester`!).
- **Očakávaný prínos:** Eliminácia rizika krížového falošného spárovania dvoch rôznych e-športových hier rovnakých organizácií hneď po zapnutí klasifikácie e-športov (M1).
- **Riziká korektnosti:** Takmer nulové, pokiaľ neznáme e-športové ID zostane neoznačené (neblokuje zber, len bráni neoverenému párovaniu).
- **Náročnosť:** Nízka (zachovanie/export natívneho `sport_id` alebo pod-športu z `mapping.py` do existujúcej identity/metadát).
- **Požadované overenie:** Regresný test v `mapping.py`/`tests.py` + kontrola párovania rovnakého mena tímu v dvoch e-športoch.

### M4. Explicitné označovanie SRL (Simulated Reality League) udalostí (bez tichého zahadzovania)
- **Ako funguje u kamaráta:** `fortuna.js:358` vyhadzuje zápasy obsahujúce `\bSRL\b` v názve ligy alebo tímov, aby sa simulované ligy nespárovali s reálnym futbalom.
- **Čo robíme inak:** Zbierame ich ako bežný futbal (pravdepodobne vysvetľuje časť rozdielu `1 103` vs. `1 013` futbalových zápasov v rovnakom okne).
- **Oporný dôkaz:** `fortuna.js:358` + živý rozdiel počtu futbalových zápasov `1 103` vs. `1 013`.
- **Očakávaný prínos:** Ochrana pred falošnou arbitrážou medzi reálnym a simulovaným zápasom rovnakých klubov, bez porušenia „Collect all“ (zápas zbierať ďalej, ale označiť príznakom / izolovať v identite a párovaní).
- **Riziká korektnosti:** Nízke, ak sa SRL nikdy nemaže zo zberu, len sa zabráni spárovaniu s ne-SRL zápasom.
- **Náročnosť:** Nízka.
- **Požadované overenie:** Kontrola výskytu `SRL` v produkčnej snímke Fortuny + test izolácie v matcherovi.

### M5. Náš vlastný nevyužitý potenciál (inšpirované kontrastom, bez preberania kamarátových chýb)
1. **Zníženie CPU/JSON záťaže nášho Fortuna procesu (priama reakcia na `CPU PSI 25,24 %` STOP):**
   - Dôkaz: Fortuna dekomprimuje **1,38 GB/h JSON** a berie **28,6 % jadra**; `docs/bookmaker-collection-optimization.md:29` potvrdzuje, že serverový venv nemá `brotli` (z 1,86 MB na 67 KB br vs. väčší gzip), a `OurFortunaCode` potvrdil opakované kopírovanie `views()`/`status()`/`store.sources()` pod lockom.
   - Opatrenie: `orjson` pre parsovanie HTTP odpovedí Fortuny + `brotli` vo venve (šetrí prenos) + odstránenie zbytočného celého `views()`/`status()` prechodu v každom 2 s tiku keď sa zmenila len malá časť zápasov.
2. **Aktivácia existujúceho `POST /odds/v1/boost` zo Scannera/Inspectora + overenie `schedule.hot`:**
   - Dôkaz: V produkcii `schedule.hot = 0`, hoci plánovač má rezervovaných 25 % kapacity (`HOT_SHARE=0,25`, `hot_interval=30 s`) práve pre zápasy blízke arbitráži! Zapojenie boostu zlepší čerstvosť reálnych kandidátov na ~30 s **bez zvýšenia 4 RPS stropu**.
3. **Hardening `FortunaHTTP(redirects=False)`:**
   - Dôkaz: `fortuna/api.py:13-15` neposiela `redirects=False` (na rozdiel od Tipos po incidente s 302 údržbou). Jednoriadková ochrana proti tichému nasledovaniu presmerovaní.
4. **LIVE zber Fortuny (ak je cieľom LIVE arbitráž):**
   - Nepreberať kamarátov 8-paralelný 0-ms REST polling; ak sa rozhodneme zapnúť `FORTUNA_LIVE=1`, použiť náš existujúci SockJS/STOMP push + REST snímky (`fortuna/live.py`) s oddeleným `FORTUNA_LIVE_MIN_INTERVAL=0.5` a overiť ho podľa runbooku.

---

## 8. Prioritizované odporúčania a cieľová architektúra

### Odporúčaná kombinovaná architektúra (zachováva „Collect all, classify few“)
Ponechať **100 % nášho natívneho Python jadra** (`PoliteHTTP` + `AdaptiveRate` + `PrematchEngine` + `OddsStore` + per-trh `confirmed_at`/`max_age` + `ACCESS-STOP`) a doplniť ho o:
1. **Širokú, dôkazmi podloženú klasifikáciu v `mapping.py`** (basketbal, hádzaná, tenis, volejbal, e-športy + `ESPORT_GAME`),
2. **Cielený filter `marketTypeIds` v aditívnom bočnom prehľade `overview`** (len klasifikované typy v `batch=50`, zatiaľ čo detail naďalej zbiera všetko),
3. **Aktívne napojenie `boost()` pre zápasy s kandidátmi na arbitráž** (čerstvosť ~30 s pri zachovaní 4 RPS),
4. **Optimalizáciu CPU/JSON cesty (`orjson`, menej kópií v `views()`/`status()`, `brotli`)**, aby Fortuna nezvyšovala hostiteľský CPU PSI.

### Prioritizovaný poriadok krokov

| Priorita | Krok | Očakávaný dopad | Náročnosť | Riziko |
|---|---|---|---|---|
| **P0 (okamžite)** | **Rozšíriť `TYPE_RULES` v `mapping.py` na basketbal, hádzanú, tenis a e-športy (+ `ESPORT_GAME` tag)** s dôkazmi z uložených detail fixtures a herného plánu | Najväčší nárast reálnych arbitrážnych príležitostí (+tisíce výpočtovo oprávnených výberov pri **0 extra RPS**) a lepšie plánovanie pre tieto športy | Stredná | Stredné (vyžaduje prísne overenie OT/regulation/retirement pravidiel) |
| **P1 (rýchly zisk)** | **Filtrovať `marketTypeIds` v bočnom typovanom prehľade `overview` len na klasifikované typy** (odvodené z `mapping.py`) + preveriť, prečo `overview_age_sec p95` drží 11,6 h | Zníženie JSON objemu prehľadu o ~50–70 %, lepšie využitie serverového stropu na zápas, čerstvejšie hlavné trhy pre `≤6 h` zápasy bez porušenia „Collect all“ | Nízka | Nízke |
| **P1 (stabilita hosta)** | **Znížiť CPU/JSON réžiu (`orjson`, obmedzenie kópií v `views()`/`status()`, `brotli`, `redirects=False`)** | Zníženie CPU z ~28,6 % jadra a prevencia výpadkov cez `collection-guard` (`CPU PSI ≥ 20 %`) | Nízka–stredná | Nízke |
| **P2 (čerstvosť arbu)** | **Napojiť aktívne posielanie `POST /odds/v1/boost` zo Scannera/Inspectora** pre zápasy blízke arbitráži (využiť existujúcich `HOT_SHARE=0,25`) | Čerstvosť kľúčových zápasov na ~30 s bez zvyšovania 4 RPS stropu | Stredná | Nízke |
| **P3 (hygiena + LIVE)** | **Izolácia SRL v metadátach/párovaní**; a až po stabilizácii CPU PSI samostatné rozhodnutie o riadenom zapnutí nášho **natívneho STOMP LIVE (`FORTUNA_LIVE=1`)** | Prevencia falošného párovania SRL; LIVE pokrytie bez agresívneho REST pollingu | Nízka (SRL) / Stredná (LIVE) | Nízke (SRL) / Stredné (LIVE záťaž + pravidlá) |

---

## 9. Zostávajúce neistoty a nedostupné merania

Nasledujúce hodnoty neboli dostupné pri prísne read-only audite a neboli domýšľané:

1. **Kamarátov skutočný RPS, latencia, bandwidth a HTTP status rozklad (429/403/5xx):** `fortuna.js` nemá počítadlá (`info()`/`detailInfo()`) a chyby v detailoch/turnajoch zahadzuje cez `.catch(() => null)`. Uvedených `25–30 RPS` je `[INFERENCIA]` z počtu zápasov a `scanMs`.
2. **Kamarátove percentily veku kurzov (p50/p90/p95/p99), rozpad hlavné vs. detail-only a podľa času do štartu:** web API ani SQLite ich neexportujú (k dispozícii bola len `age` celej cache pri polle a spot check 1 zápasu).
3. **Kamarátov počet súťaží a počet ticho zahodených turnajov/detailov:** neexistuje telemetria nad cap 400 ani počítadlo zlyhaných `fetch()`.
4. **Náš p90 veku potvrdenia (detail aj výpočtovo oprávnené trhy v Inspectore):** `ingest_status.json` exportuje `p50/p95/p99/max`, nie `p90`; v `/var/lib/surebet-server/inspector/` sa `collection-quality.sqlite` na tomto nasadení nenachádzal (Inspector beží na `6776d710485e`).
5. **Príčina extrémneho `overview_age_sec p95 = 41 652 s` (11,6 h) na `proxmox2`:** fakt nameraný v `ingest_status.json`, ale bez zásahu/profilovania za behu ostáva otvorené, aká presná časť z tých 2 368 zápasov pochádza z nepodporovaných športov vs. vynechaných kľúčov v bočnom prehľade.
6. **Presná príčina špičky `CPU PSI some avg10 25.24%` o `20:57:48 UTC` na `proxmox2`:** log guardu potvrdil prah a koordinované zastavenie zberačov, no per-procesový profil v sekunde špičky nie je spätne dostupný.
7. **Súčasný stav a autorizácia vyššieho tempa Fortuny (>4 RPS):** úspešný beh kamarátových ~25–30 RPS v Chrome ani náš R9 test do 8 RPS **nie sú dôkazom autorizácie** od Fortuny; akékoľvek zvyšovanie nad 4 RPS na `proxmox2` by vyžadovalo samostatné zdokumentované rozhodnutie a súhlas operátora.
