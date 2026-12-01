# iFortuna.sk – kompletný zdroj kurzov

Zbiera všetky športy, PRE-MATCH aj LIVE zápasy a všetky trhy/výsledky z verejného offer API webu
(`https://api.ifortuna.sk/offer`, `wss://ws-offer.ifortuna.sk/stomp`). Bez prihlásenia: pri 403 sa sťahovanie zastaví (`block_pause` 15 min), pri 429/503 sa čaká podľa `Retry-After`.

## Vrstvy

| Modul | Úloha |
|---|---|
| `model.py` | nemenné `Fixture`, `Market`, `Outcome` (`slots`), `Sport`, `Tournament`; neznáme polia v `extra` |
| `parse.py` | JSON (REST aj WS) → model; neplatný kurz = `odds=None`, problémy v `Issues` (nič sa nestratí potichu); opakujúce sa hodnoty zdieľa `ValuePool` (pamäť) |
| `normalize.py` | overené trhy → kľúče scannera; ostatné ostávajú v surovej vrstve s dôvodom (`Diagnostics`) |
| `api.py` | HTTP: keep-alive pool, strop súbežných požiadaviek, spoločný `providers.RateLimiter` na pruh, adaptívne spomalenie, `Retry-After`, strop veľkosti odpovede, metriky (req/s, MB/s, latencia p50/p95/p99) |
| `prematch.py` | objavovanie Športy → Turnaje → Zápasy → Trhy, priebežný plánovač s trvalým poolom, kontrola počtov, pokrytie a čerstvosť |
| `../ingestion/transport/stomp.py`, `live.py` | SockJS/STOMP, `LiveSync` (snímka + WS, okná nejednoznačnosti, STALE), runtime s reconnectom |
| `../bookmakers/fortuna/` | adaptér zbernej vrstvy pre scanner: `adapter.FortunaAdapter` (PRE-MATCH engine + LIVE runtime) a `mapping.py` (kontrakt `surebet-odds/1`) |
| `probe.py` | kontrolované overenie na reálnom webe |
| `har_extract.py` | z HAR vytiahne len telá odpovedí a WS rámce do `fixtures/` |
| `benchmock.py`, `bench.py` | offline benchmark stratégií proti škálovateľnému mocku (syntetických 2 500 zápasov z HAR šablón) a kapacitný model |

## PRE-MATCH

1. `sports?timeFilter=all` (5 min) → pre kladný `fixturesCount` a `MATCHES`/`OUTRIGHTS`
   `sport/{id}/tournaments?categories=true&timeFilter=all` (3 min). Podľa `features` turnaja
   sa načíta `tournament/{id}/matches` a/alebo `tournament/{id}/outrights` (15 min alebo zmena počtu).
   `RACES` sa objavujú cez `sport/{id}/races` (3 min), aj s hierarchiou súťaží.
2. Šport sa berie zo zápasu (`ufo:sprt:35` eHokej v hokejovom turnaji ostáva eHokej). Mapovanie na
   šport scannera je podľa ID (nie `type` – Kriket má `baseball`); ostatné športy `fortuna-<seo>`.
3. Kontrola počtov: deklarované `fixturesCount` vs. zjednotenie zoznamov turnaja. Vetvy sa obnovujú
   samostatne, takže zmena v `/matches` neodstráni outright. Chyby alebo nesúlad sú viditeľné v stave.
   Outright/dostih s minulým časom štartu zostáva v ponuke, kým ho zdroj ešte uvádza ako PREMATCH.
4. Trhy majú dva kanály s vlastným časom snímky:
   - **detail** `fixture/{id}/markets` – všetky trhy zápasu, nahradí celú sadu (PRE-MATCH overené: 166, 214
     aj 1 704 trhov); pri 404/neplatnej odpovedi automatický prechod na prehľad,
   - **prehľad** `fixtures/markets/overview?fixtureIds=a,b,…` – hlavné trhy viacerých zápasov jednou
     požiadavkou (`FORTUNA_OVERVIEW_BATCH`). Ako hlavný kanál (mód overview / fallback po 404 detailu)
     je autoritatívny pre trhy z prehľadu a pre jednočiarové typy, ktoré prehľad pozná (zmena čiary
     = nové ID, chýbajúci trh hneď zmizne); ostatné trhy z detailu ostanú so svojím časom a vypadnú
     vekom. Starší detail neprepíše novší prehľad.
   - **typovaný vedľajší prehľad** `fixtures/markets/overview?fixtureIds=…&marketTypeIds=…` – popri
     detailoch (`FORTUNA_SIDE_BATCH`, overené dávky 10/20/50 na webe) žiadané len typy z codebooku
     `GET /offer/markets/api/v1_0/codebook/sport/{sportId}/overview-market-types?timeFilter=all`
     (štruktúrna úloha na šport s PREMATCH zápasom, obnova `FORTUNA_CODEBOOK_TTL` 6 h; futbal 13 typov,
     hokej 12, tenis 8). `marketTypeIds` je zoradená únia typov športov dávky, najviac
     `FORTUNA_SIDE_TYPE_CAP` (64) typov – zápas, ktorého šport by strop prekročil, sa do dávky nepridá
     a bez úspešného codebooku vedľajší kanál nemá (detail beží ďalej, zlyhanie nerozbije cyklus).
     Zlúčenie je **aditívne**: nahradia sa len vrátené trhy podľa ID (kurzy, výsledky, čas = koniec
     odpovede, endpoint overview), chýbajúci trh sa nikdy nemaže – typovaný prehľad má na zápas
     deterministický strop (~3 línie na typ), takže absencia nič nehovorí. Fixture-level `markets_at`
     (čas detailu) ani `detail_at` sa vedľajším kanálom neobnovujú: export a úplnosť stále viažu detail,
     obnovené trhy nesú vlastný čas a `max_age` = 2 × max(60 s, interval prehľadu ich pásma); trh, ktorý
     bol aj v poslednom detaile (`FixtureView.detail_ids`), nikdy neexpiruje skôr než po tomto detaile
     (`adapter._map_prematch`) – žiadny limit sa tým nepredlžuje.
     Simulácia ustáleného stavu (`schedsim --bands 67,285,198,1114 --hours 4`, posledná hodina, 4 req/s):
     hlavné trhy (min detail/side) p50/p95 13,1/25,5 s v pásme <1 h, 26/50 s 1–6 h, 70/142 s 6–24 h
     a 242/462 s >24 h namiesto 46/88, 104/195, 232/434 a 465/881 s pôvodného detailu (53342a8);
     detailové veky sú o ~5 % horšie (380/912 vs 362/867 s; side kanál ~0,15 req/s, −4,9 % detailov).
     Produkčné meranie: `surebet/bookmakers/fortuna/VERIFICATION.md`, 30. 11. 2026.
   Ak dávka vynechá zápas, ten sa hneď overí samostatne; dávka sa zmenší na polovicu, len keď samostatná
   požiadavka zápas vráti (zmiznutý zápas dávku nezmenší, spustí obnovu zoznamu turnaja).
5. Plánovač (`run_cycle`): trvalý pool `FORTUNA_WORKERS` vlákien, posuvné okno bez bariér, jedna fronta
   pre štruktúru aj trhy, rozpracovaný zápas sa neplánuje druhýkrát. Interval podľa času do začiatku
   (`balanced` detail: ≤1 h 3 min, ≤6 h 6:40 min, ≤24 h 15 min, inak 30 min – pri `fit` len pomer;
   prehľad 0,5/1/3/10 min). Do 27. 11. 2/5/15/60 min: simulácia (`schedsim`) dala vek p95 ~3 000 s oproti
   ~1 400–1 500 s pri novom tvare (rovnaké 4 req/s).
   Pri `fit` (predvolene) sa pásma detailu násobia jedným spoločným faktorom `schedule.fit_scale`, aby
   plán využil celý rozpočet (kapacita − štruktúra − prehľad/boost): pri veľkej ponuke sa všetky intervaly
   natiahnu (bez trvalého preťaženia a hodinového čakania vzdialených zápasov), pri malej skrátia najviac 2×.
   Natiahnutie je najviac 4× (`FIT_MAX_SCALE`; nad tým `overloaded` ako pri pevných pásmach) a počíta sa z
   nominálneho tempa `FORTUNA_MIN_INTERVAL` a latencie úspešných čítaní, nie z adaptívneho spomalenia po
   429/503 ani z timeoutov: výpadok nesmie predĺžiť platnosť starých kurzov. `max_age` detailu = 2 ×
   aktuálne pásmo × mierka uložená pri jeho potvrdení
   (najmenej 1) a odovzdaná v tej istej snímke ako trhy (`FixtureView.detail_scale`): boost iných zápasov
   ani nové zápasy už potvrdený kurz neoživia ani nezmenia token exportu a rýchlejšia obnova pri malej ponuke
   platnosť nesprísni pod pevné pásmo. Zápas bez potvrdeného detailu má pevné pásmo (mierka 1). Pomer pásiem
   ostane, bližší zápas je vždy obnovovaný častejšie.
   Poradie: zápasy bez snímky (podľa začiatku), potom najväčšie normalizované meškanie
   `(teraz − snímka)/interval − 1` → pri preťažení sa všetci spomalia rovnomerne, nikto nehladuje.
   Zápas zo surebetu dostane na `hot_sec` interval `hot_interval` (`boost`), najviac pre 25 % kapacity
   (pri 4 req/s 30 zápasov, ostatné boosty sa zrušia od najstarších). Začatý zápas sa ďalej
   neobnovuje (prechádza do LIVE) a jeho turnaj sa načíta znova. `FORTUNA_ADAPTIVE=1` mení interval
   detailu 0,5–2× podľa nameranej rýchlosti zmien (benchmark: bez merateľného prínosu, preto vypnuté).
   `light` = len prehľad a 2× dlhšie intervaly, `max` = dokola všetko podľa reálnej kapacity.
   Detail 404/neplatná odpoveď → jednorazovo prehľad, detail sa skúsi znova po `detail_reprobe_sec`
   (30 min) jedným pokusom; zlyhaný pokus vráti zápas na prehľad na ďalších 30 min (prehľad je jeho
   hlavný kanál s vlastným pásmom). Oneskorený výsledok detailu 404 neprepne kanál po novšom
   úspešnom detaile. Platnosť každého trhu prehľadu sa ráta z role požiadavky, ktorá ho potvrdila
   (`Market.overview_request`): nepotvrdený trh nepreberie dlhšiu ani kratšiu platnosť iného trhu.
   Typovaný bočný prehľad je aditívny; pri oneskorenom detaile vyhrajú iba trhy z prehľadu
   vyžiadané po začiatku detailu. Typovaný prehľad nenahrádza autoritatívny netypovaný prehľad.
6. Kurz pre scanner: len do `FORTUNA_MAX_AGE_FACTOR` × interval kanála, z ktorého trh pochádza; čas =
   odpoveď, ktorá ho priniesla. Pred odoslaním surebetu so starším kurzom (`INGEST_VERIFY_AGE_SEC`)
   1 request na čerstvé trhy (len pri adaptéri v procese; vzdialený export `INGEST_REMOTE` nemá `refresh`,
   boost zápasov surebetu však posiela producentovi cez `POST /odds/v1/boost`).

Úplnosť a aktuálnosť sú oddelené. `complete` = objavovanie bez chýb a nesúladov **a** každý PRE-MATCH
zápas má aspoň jednu snímku trhov; čiastočný beh je vždy `complete=False` s dôvodom. `status()` ďalej hlási
`coverage` (objavené, so snímkou, s detailom, `first_complete_sec`), `freshness` (vek detailu/prehľadu
p50/p95/p99/max, meškanie, nameraný čas plného prechodu detailov; z posledných 4 096 udalostí
`refresh_gap_sec` = čas medzi úspešnými detailmi podľa pásma, `queue_delay_sec` = oneskorenie výberu za
splatnosťou, `first_detail_wait_sec` = čakanie nového zápasu na prvý detail) a `schedule` (dopyt vs.
kapacita req/s, `overloaded`, `fit_scale`, odhad plného prechodu) + `http.metrics` (req/s, MB/s, latencia,
429/5xx).

### Výkon a kapacita

Priepustnosť = min(strop rýchlosti `1/FORTUNA_MIN_INTERVAL`, `FORTUNA_WORKERS`/latencia, CPU parsera
≈ 300 detailov/s na jedno jadro). Po autorizovanej R9 rampe 18. 11. 2026 sú predvolené hodnoty adaptéra
`FORTUNA_MIN_INTERVAL=0.25`, `FORTUNA_WORKERS=2`: najviac 4 req/s, polovica čistej rampy 8 req/s.
Samotných 2 500 detailov tak potrebuje najmenej 625 s, bez objavovania a obnovy. Existujúca `.env` môže
ponechať staré tempo; ďalšie zvýšenie alebo väčšia dávka prehľadu potrebujú vlastné meranie R9/R2.
Výsledky reálneho zberu sú v `surebet/bookmakers/fortuna/VERIFICATION.md`. Nasleduje starší syntetický
kapacitný model (`python -m surebet.fortuna.bench model`, 2 500 zápasov, mix 60 % malých / 35 % stredných /
5 % veľkých detailov); nie nameraná kapacita Fortuny:

| rýchlosť | plný prechod detailov | prechod prehľadu, dávka 10 | preťaženie `balanced` (dávka 10) |
|---|---|---|---|
| 2 req/s | 1 250 s | 125 s | 2,7× |
| 5 req/s | 500 s | 50 s | 1,1× |
| 10 req/s | 250 s | 25 s | 0,54× |
| 20 req/s | 125 s | 12,5 s | 0,27× |

Jeden prechod: ≈ 500 MB JSON, ≈ 47 MB po kompresii, ≈ 8 s parsovania, objekty ≈ 230 MB (zdieľané
hodnoty `ValuePool` + `slots`). Preťaženie > 1 znamená, že všetky intervaly sa rovnomerne natiahnu
približne tým faktorom; s `fit` je to priamo `schedule.fit_scale` > 1 a `schedule.overloaded` hlási len
preťaženie nad rámec toho (napr. bez `fit` alebo keď na detail ostáva menej než 10 % kapacity).
Benchmark stratégií proti mocku: `python -m surebet.fortuna.bench run --scenario fast
--strategy new-default` (scenáre `fast`/`strict`/`harsh`; `legacy*` = pôvodné nastavenia, porovnanie
pred/po sa spúšťa v kópii pôvodného kódu s `FORTUNA_BENCH_FIXTURES` na tieto fixtures).
Plánovač vo virtuálnom čase (skutočný `PrematchEngine`, syntetická ponuka ~2 700 zápasov kalibrovaná na
živý test 27. 11., 4 req/s, príchody/odchody/posuny začiatkov, Poissonove zmeny kurzov podľa pásma):
`python -m surebet.fortuna.schedsim --hours 3 --policy baseline,current,max` (`--bands far` = ťažisko >24 h
ako 19. 11., `--outage od,trvanie` = výpadok 503; pred/po v kópii pôvodného kódu cez `git archive`).

## LIVE

Poradie: SUBSCRIBE `market.{fid}` → buffer → REST snímka `fixture/{fid}/markets` → zlúčenie.
WS nemá poradové číslo trhu, preto: správa doručená po `t_req − margin` má prednosť pred snímkou;
ak sa obsah líši, trh je **nejednoznačný** a do scannera nejde, kým nepríde ďalšia správa alebo
dorovnanie (`FORTUNA_LIVE_RECONCILE_SEC`). `MARKET UPDATE` = celý trh, `DELETE` = trh preč, zmena čiary
= nové ID trhu. DELETE na topicu prehľadu sa ignoruje (neznamená zatvorený trh). `hasMarkets=false`
alebo status ≠ ACTIVE = bez kurzov, po návrate nová snímka. Ticho na spojení > `FORTUNA_LIVE_STALE_SEC`,
koniec session alebo chyba = žiadne kurzy; nová session = nové odbery aj snímky. Jednorazový sken
(`--live-once`) čaká na objav, odbery a snímky všetkých odoberaných zápasov (`FortunaLive.wait_ready`).

REST snímky bežia súbežne (`FORTUNA_LIVE_SNAPSHOT_WORKERS`, trvalý pool, zápas nikdy dvakrát naraz):
najprv prvé snímky (športy z `LIVE_SPORTS`, potom podľa času odberu), potom dorovnania od najstaršieho.
Pod stropom `FORTUNA_LIVE_MAX_FIXTURES` sa odoberané zápasy nemenia (žiadny churn); voľné miesta dostanú
najprv športy z `LIVE_SPORTS`, potom najskorší štart. Zápas nad stropom nemá kurzy (REST polling LIVE
kurzov sa zámerne nepoužíva) a je v `ws.subscriptions.overflow`. Metriky `status()['sync']['metrics']`:
latencia snímky, čas odberu → použiteľné kurzy, správy/min podľa typu, reconnecty/h, ticho na spojení,
opravy pri dorovnaní (= stratené WS správy).

## Offline testy

```
python -m surebet.tests                                    # všetko vrátane Fortuny
python -c "from surebet.fortuna.tests import run; run()"   # parser, normalizácia, HTTP, provider, scanner
python -c "from surebet.fortuna.tests_prematch import run; run()"
python -c "from surebet.fortuna.tests_live import run; run()"
python -m surebet.fortuna.e2e                              # runtime proti lokálnemu mocku (HTTP + WebSocket)
python -m surebet.fortuna.bench run --help                 # benchmark stratégií proti škálovateľnému mocku
```

Fixtures (`fixtures/`) sú len telá odpovedí z `assets/*.har` (hokej, 12. 11. 2026) bez hlavičiek a cookies;
`user-name` zo STOMP CONNECTED je vynulované. Obnova: `python -m surebet.fortuna.har_extract --pre … --live …`.

## Overené vs. neoverené

Overené na HAR (offline): štruktúra a polia REST/WS, 41 trhov / 135 výsledkov detailu, OPEN/SUSPENDED,
STOMP (escaping, `content-length` v bajtoch), prehratie WS nad snímkou, hokejové ID trhov a ich význam.

Overené na reálnom webe (HAR z 12. 11. 2026, `fixtures/detail_1xn-022.json`, `detail_1xn-027.json`,
`detail_1xn-014.json.gz`, `overview_batching.json`):
- PRE-MATCH detail `fixture/{id}/markets`: NHL 166 trhov / 418 výsledkov, futbal 214 / 612 aj 1 704 / 2 790
  (1,8 MB JSON, po brotli 66 KB),
- prehľad pre 2 ID: `fixtureIds=a,b`, opakovaný parameter aj `fixtureIds[]` dávajú rovnakú odpoveď ako
  samostatné požiadavky (2 zápasy, 6 trhov, 16 výsledkov); odpoveď je slovník podľa ID zápasu,
- LIVE `market.{id}`: UPDATE/DELETE všetkých typov trhov vrátane `overview=false` (307 UPDATE, 2 DELETE / 4 min),
- web na stránke PRE-MATCH zápasu `market.{id}` neodoberá; vlastný odber PRE-MATCH zápasu nedostal
  za 21 min ani jednu správu, hoci sa kurzy v REST zmenili → PRE-MATCH ide len cez REST,
- `/topic/offer/sk/fixtures` a `sport/{id}/overview-markets` nesú len LIVE zápasy,
- frontend nemá hromadný endpoint úplných detailov (iba `fixture/{id}/markets`).

Neoverené (vyžaduje reálny web alebo nový HAR):
- maximálna veľkosť dávky prehľadu (30. 11. overené 10/20/50 ID bez rozdielu voči jednotlivým volaniam;
  50 ID + 64 typov naraz nie; pri vynechanom zápase sa dávka sama zmenší),
- bezpečná súbežnosť a rýchlosť REST (bez hlavičiek limitov; postupné meranie R9),
- kapacita WebSocketu (počet odberov `market.*` na spojenie, R10), správanie heartbeatov servera pri tichu,
- ID typov trhov a pravidlá vyhodnotenia mimo hokeja (futbal/tenis/basketbal/st. tenis: názov z produkcie),
- `0w-04` handicap (riadny čas?), vyhodnotenie outrightov a dostihov, skóre futbalu v miniscoreboarde.

## Kontrolované overenie na reálnom webe

Každý krok má uvedený počet požiadaviek a pri 403/429 okamžite končí. Limity platia len v jednom procese.

| Krok | Príkaz | Požiadavky | Rozhodnutie |
|---|---|---|---|
| R1 objavovanie | `python -m surebet.fortuna.probe r1 --top 5 --out /tmp/fortuna-r1.json` | ≈ 11 | kontrola počtov zápasovej vetvy (staršia sonda, nie audit všetkých vetiev) |
| R2 batching | `python -m surebet.fortuna.probe r2 --n 20 --out /tmp/fortuna-r2.json` (+ `--max-batch 50`) | ≈ 25 | dávky 2/10/20 vs. samostatné; `recommendation.overview_batch` → `FORTUNA_OVERVIEW_BATCH` |
| R3 inventár | `python -m surebet.fortuna.probe r3 --top 5 --out /tmp/fortuna-r3.json` | ≈ 20 | typy trhov naprieč športmi (PRE-MATCH detail je už overený) |
| R4 nové HAR | ručne v Chrome: detail zápasu futbal, tenis, basketbal, st. tenis, volejbal, hádzaná (PRE-MATCH aj LIVE) | – | `probe har súbor.har` → nové pravidlá + testy |
| R5 LIVE | `python -m surebet.fortuna.probe r5 --minutes 10 --sports ufo:sprt:0w --max-fixtures 10 --out /tmp/fortuna-r5.json` | ≈ 15 + snímky | CONNECTED, snímky OK, `reconcile_diffs` ≈ 0; vypnúť sieť → STALE → obnova |
| R9 kapacita REST | `python -m surebet.fortuna.probe r9 --per-step 6 --out /tmp/fortuna-r9.json` | ≤ 60 | rampa (súbežnosť, odstup) 1/0,5 s → 2/0,25 → 4/0,125 → 8/0,0625; stop pri 429/403/5xx/timeout alebo p95 > 2× prvý krok; odporúčanie = polovica posledného čistého kroku → `FORTUNA_WORKERS`, `FORTUNA_MIN_INTERVAL` |
| R10 kapacita WS | `python -m surebet.fortuna.probe r10 --sports ufo:sprt:0w --hold 60 --max-subs 200 --out /tmp/fortuna-r10.json` | 1 spojenie | 10/25/50/100/200 odberov na jednom spojení; stop pri ERROR/odpojení/tichu → `FORTUNA_LIVE_MAX_FIXTURES` |
| R7 tieňový režim | scanner s prázdnymi `TELEGRAM_*`, `FORTUNA_LIVE=1`, 1–2 h | bežná | surebety s Fortunou ručne overiť na webe |
