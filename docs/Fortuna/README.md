# Fortuna PREMATCH

## Rozpor v katalógu (13. 12. 2026, lokálna zmena, nenasadená)

`DEGRADED` nemusí znamenať zastavenie zberu. Pri rozpore súpisov zostáva `discovery_complete=false`; tok ostatných trhov kontroluj cez ich vlastné potvrdenia, nie čas poslednej dávky.

- Pri prvej 404 `tournaments` v sérii skontroluj `/sports` najskôr 60 s od jeho posledného úspechu. Ak už čas uplynul, kontrola môže nasledovať hneď. Samotná 404 neodoberie šport. Ďalšie 404 tej istej série neskracujú interval `/sports`.
- Pri prvej 404 `matches` pre čisto zápasový turnaj s kladným počtom naplánuj jednu kontrolu `tournaments` po 60 s (pri kratšom TTL zápasov už po ňom). Zdieľa ju šport. Ak rodič turnaj drží, opýtaj sa znova na `matches`, nie však okamžite po chybe. Prázdna vetva prestane poskytovať zápasy, ale rozpor nie je dôkaz definitívneho vyradenia. Úplnosť sa posúdi z ďalšej odpovede.
- Skoré kontroly neodkladajú pôvodnú obnovu. Platia rovnaké limity a odklad po chybe. Neobnovujú čas kurzov. V hodinovej simulácii s jedným trvalým rozporom pribudlo buď jedno `/sports` (12 → 13), alebo jedna dvojica `tournaments` a `matches` (20/16 → 21/17). Nie je to limit pri viacerých nezávislých rozporoch.

## História nasadení

**Nasadenie 6. 12. 2026 13:55 CET:** `surebet-server-fortuna.service` na proxmox2 bežala na `65d0a4efc8ed3d271658fb628ca4c63da0af551d` (vetva `perf/fortuna-sustainable-prematch`). Oproti `9f07d0b` typovaná dávka môže prijať aj zápas so splatným detailom, bez dvojitého pridelenia. GC má iba v procese Fortuny prah 10 000/10/10. Politika `unified_300s`, 8 workerov, pôvodný štart 4 req/s, už naučené tempo sa pri reštarte zachováva; povolené aj technické maximum 20 req/s. Rozhoduje `/etc/surebet-server/wave2b-bookmakers.json`; historické limity 4/10 nižšie nie sú aktuálnym povolením. Regulácia, Retry-After, prístupové ochrany a pravidlá publikácie bez zmeny. LIVE vypnutý.

**Výsledok posledného 96-minútového behu:** v zahriatom okne 9,02 požiadavky/s, 8,22 plného detailu/s, 6 070 skutočných potvrdení z typovaných dávok/min. Regulátor skončil na 10,375 req/s; posledná minúta 9,883 req/s. Medián expirácie klasifikovaných trhov klesol z 4,05 % na 0,02 % (maximum 0,05 %); na overenom prekryve 0 expirácií v 20 snímkach s dostupným signálom. Na konci 1 647/1 647 známych PREMATCH zápasov malo detail. To nie je nezávislý dôkaz celej ponuky: zdroj ešte hlásil chybu vedľajšej vetvy a nekonzistentné počty jednej súťaže. Ponechať automatické tempo, nie pevné maximum. [Výsledky, kohorty, zdroje a kontrolovaný rollback](</tmp/fortuna-prod-freshness-20261206/surebet/bookmakers/fortuna/VERIFICATION.md#rozhodnutie-ponechať-q--96-minút-bez-profilera>).

### Predchádzajúca revízia `9f07d0b` (10:04 CET)

**Produkčný výsledok po 80 minútach merania:** pôvodných 41 830 expirácií bolo 30,63 % celej otvorenej natívnej ponuky, nie 87 % klasifikovaných trhov. Plánovač obnovoval relevantné detaily v termínoch p50/p95 450/900 s pri platnosti 300 s. Teraz používa produkčnú politiku, overený prekryv a spoločné poradie termínov pre prvé detaily a typované dávky. Medzi 45. a 60. minútou expirovalo 0,02–5,27 % klasifikovaných (predtým dve snímky 13,28–31,92 %), na overených spoločných udalostiach 0 %. Po autonómnej latencijnej brzde 8,5 → 6,375 req/s bolo v ďalších štyroch snímkach expirovaných 3,40–22,33 % klasifikovaných a 1,15–4,64 % overeného prekryvu. Na konci 2 011/2 012 úplných detailov. TTL, exportné podmienky ani rozsah natívnej ponuky sa nezmenili. Dôkazy, vyčíslenie prenosu/CPU a kontrolovaný rollback: `surebet/bookmakers/fortuna/VERIFICATION.md`, časť **Produkčná čerstvosť PREMATCH** na vetve `fix/fortuna-prod-freshness-20261206`.

## Odkiaľ prichádzajú dáta

- REST `api.ifortuna.sk/offer`: športy → súťaže → zápasy a outrighty. Dostihy majú vlastnú vetvu. Objavovanie beží aj pre športy, ktoré výpočet nepodporuje.
- Dávkový prehľad rýchlo potvrdí vybrané hlavné trhy. Chýbajúci trh z typovanej dávky sa nemaže: typy aj počet línií sú obmedzené.
- Detail jedného zápasu vracia celú ponuku trhov vrátane tých mimo prehľadu. Platný detail nahrádza starú ponuku; poškodený detail a čiastočný katalóg známe položky neodstránia.

Stránkovaný športový katalóg slúži na nezávislú kontrolu, nie na odstránenie udalostí. Pri audite 41 športov bolo 2 161 spoločných natívnych ID z 2 173 zápasov v exporte a 2 174 v katalógu. Katalóg vynechal aj budúci zápas, ktorý súťažný zoznam stále vracal. Sedem historických rozdielov bez súbežnej snímky nemožno klasifikovať. Hromadný plný detail ani spoľahlivý PREMATCH stream sa nepotvrdili.

## Čo dostáva prednosť

| Skupina | Obnova |
|---|---|
| Nový alebo neznámy zápas | Prvý kompletný detail zistí, čo ponúka. Prehľad ho môže povýšiť, ak už ukázal podporovaný trh. |
| Aspoň jeden podporovaný trh | Pravidelný kompletný detail. Rozhoduje termín, čas štartu a vek trhov, ktoré prehľad nepotvrdil. |
| Nepodporovaný šport alebo trhy | Detail využíva voľnú kapacitu po 30 min. Po 45 min. dostane termín v rade. Nie je to garantovaný interval. |

Priorita používa rovnakú klasifikáciu športu a trhu ako export. Po jej rozšírení netreba meniť druhý zoznam športov. Stará cena, chýbajúce párovanie, neoverená identita ani nulový zisk prioritu neznižujú.

## Štart a ochrana kurzov

Po plánovanom štarte sa bežný zápas už neposiela do PREMATCH výpočtu ani opakovane neobnovuje detailom. Zberač preverí nadradený zoznam; stav LIVE z hodín neodvodzuje. Keď zdroj potvrdí neskorší štart a otvorený PREMATCH, načíta nový detail. Zrušený/uzavretý zápas sa neobnovuje. Bez potvrdeného nového času ostáva odložený zápas mimo výpočtu.

Čas potvrdenia patrí jednotlivému trhu. Prehľad ho mení len tam, kde trh skutočne vrátil. Stará odpoveď novšiu neprebije a 404 nepredĺži platnosť nepotvrdeného trhu. Zmena priority nemení stanovenú platnosť; expirovaný kurz do výpočtu nejde.

Pri neúplnom zozname iba s vetvou `MATCHES` zberač neodstráni známe udalosti. Ak novší nadradený zoznam znova potvrdí nedostatok, zberač zopakuje kontrolu skôr než po bežných 900 s, nie skôr ako 60 s od neúplnej odpovede.

## Historické nastavenia na proxmox2 pred Wave 2

| Kľúč | Použitá hodnota | Čo riadi |
|---|---|---|
| `FORTUNA_MODE` / `FORTUNA_MARKETS` | `balanced` / `detail` | Plánovanie a úplné detaily. |
| `FORTUNA_OVERVIEW_REFRESH` / `FORTUNA_SIDE_BATCH` | `1` / `50` | Dávková obnova hlavných trhov; do 50 ID v typovanej dávke. |
| `FORTUNA_WORKERS` / `FORTUNA_MIN_INTERVAL` | `2` / `0.25` s | Súbeh a základný odstup. |
| `FORTUNA_INITIAL_RPS` / `FORTUNA_ADAPTIVE_CEILING_RPS` | efektívne `4` / `4` | Štart a počiatočné pásmo regulátora; bezpečný naučený stav má prednosť. |
| `FORTUNA_PREMATCH_MAX_RPS` / `FORTUNA_HARD_MAX_RPS` | technicky `10` / efektívne `4` | Nad 4/s len s doloženým povolením a explicitným nastavením. |
| `FORTUNA_LIVE` | `0` | LIVE ostáva vypnutý. |

Nastavenia: `/etc/surebet-server/fortuna.env`; technický strop `10` explicitne nastavuje drop-in `99-zzzz-fortuna-technical-rate.conf`. Stav regulátora: `/var/lib/surebet-server/fortuna/native_rate.json`. Regulátor pri chybách alebo vysokej latencii spomalí; návrat závisí od zdravých odpovedí. Rešpektuje `Retry-After`, zákaz prístupu aj hostiteľský guard.

Inspector v **Kvalita zberu → Tempo /s** ukazuje aktuálny limit a merané tempo osobitne, tiež adaptívny a tvrdý strop. Tvrdý strop 4/s je správny: 10/s je len technická hranica konfigurácie. `degraded` a čerstvá vzorka sa nevylučujú: zdroj ešte nemusí mať všetky prvé snímky alebo súťažný zoznam nedodal deklarované položky. Presné dôvody číta prevádzka z `bookmakers.fortuna.adapter.prematch.reasons` v `ingest_status.json`.

## Historické nasadenie `ebca28049a42`

Na `proxmox2` bol nasadený `ebca28049a42` z vetvy `feat/fortuna-ingestion` (worktree `/tmp/surebet-fortuna-ingestion`). Oprava objavovania nadväzovala na plánovač `3abdcd27fb4f`; reštart dostala len Fortuna.

V prvej ponasadzovacej vzorke s detailmi bolo objavovanie `421/421` bez hláseného rozporu, 2 300 udalostí ešte čakalo na prvú snímku a všetkých 2 022 výberov v Inspectore bolo čerstvých. Preto `degraded` počas štartu ostal. Inspector aj Fortuna namerali 3,994/s pri aktuálnom limite 4/s; naučený stav sa zachoval. Úplnosť objavovania v tejto vzorke platí voči deklarovanému katalógu, nie ako dôkaz úplnosti webu.

| Predchádzajúce produkčné meranie plánovača, tri zohriate snímky | D (`71874057c3c0`) | `3abdcd27fb4f` |
|---|---:|---:|
| Vek trhov pre výpočet p95 | 1 223 s | 686 s |
| Vek typov trhov mimo prehľadu pre výpočet p95 | 1 267 s | 695 s |
| Trhy pre výpočet | 48 183–48 385 | 48 571–48 588 |
| Udalosti s detailom | 2 247–2 251 | 2 248–2 253 |
| Požiadavky/s; príjem dát MiB/h | 3,865; 90,5 | 3,887; 107,2 |

Na rovnakých natívnych ID zlepšenie nevzniklo vyradením trhov. Pozadie je staršie (najstarší detail v meraní 41 min); do hodiny pred štartom sa zlepšenie nepotvrdilo. Úplnosť ponuky webu sa nepotvrdila ani pred, ani po zmene.

[Integrácia a konfigurácia](https://github.com/miroslavmacko9-dev/surebet-scanner/blob/feat/fortuna-ingestion/surebet/bookmakers/fortuna/INTEGRATION.md) · [Merania, Inspector a rollback](https://github.com/miroslavmacko9-dev/surebet-scanner/blob/feat/fortuna-ingestion/surebet/bookmakers/fortuna/VERIFICATION.md) · [Súkromný porovnávací výstup](../../surebet-scanner-evidence/production-recovery-20261201.eAPWWC/fortuna-intelligence-live.fxazc23z/comparison.json)

Návrat k `3abdcd27fb4f`: zastaviť iba Fortunu, odložiť iba `99-zzzzz-fortuna-prematch-discovery.conf`, vykonať `systemctl daemon-reload` a overiť pôvodný pin, schválenie zberu, `surebetctl collection check` a aktívny guard. Potom spustiť iba Fortunu. Pri `ACCESS-STOP` obnovu nespúšťať. Stav regulátora a technický drop-in ponechať.

## Wave 1 – offline implementácia (`feat/fortuna-v2-acquisition`, zatiaľ nenasadené)

Základ: nemenný Wave 0 commit `5b377907e7624d69e6031f7f9f26220c5308bc7f` (`feat/shared-core-contracts`); pracovná vetva `feat/fortuna-v2-acquisition` (worktree `/tmp/surebet-ws-fortuna`). **Tieto zmeny sú overené iba offline na produkčných snímkach a lokálnych mockoch; na `proxmox2` zatiaľ naďalej beží `ebca28049a42` pri strope 4 req/s a LIVE/Telegram ostávajú vypnuté.**

### Implementované zlepšenia

1. **Rozšírenie klasifikácie trhov (`surebet/bookmakers/fortuna/mapping.py`)** – pridané a overené `TYPE_RULES` bez nezhôd na dvoch produkčných snímkach (0 nezhôd čiar, 0 neštandardných variantov):
   - **Basketbal (`ufo:sprt:0i`)**: 18 typov (1X2 riadny čas `0i-00`, víťaz vrátane OT `0i-04`, handicap OT `0i-06`, total points OT `0i-07`, tímové totals OT `0i-08`/`0i-09`, 1. polčas 1X2/DNB/HC/totals/tímové totals `0i-0h..0m`, 1. štvrtina 1X2/totals/HC/tímové totals `0i-0b`/`0c`/`1b`/`0o`/`0p`, HT/FT `0i-0g`).
   - **Hádzaná (`ufo:sprt:0y`)**: 15 typov v riadnom čase (60 min, Herný plán § 14.11/§ 15.2) – 1X2, dvojtip, DNB, handicap, total goals, tímové totals, HT/FT, 1. polčas 1X2/DC/DNB/HC/totals, 2. polčas 1X2/DNB (`0y-00..0j`).
   - **Tenis (`ufo:sprt:0x`)**: 11 typov – víťaz `0x-01`, handicap gemov/setov `0x-02`/`0x-03`, total gemov/setov `0x-04`/`0x-0i`, hráčske gemy `0x-05`/`0x-06`, 1. set víťaz `0x-0e` aj alternatívny `0x-3o` (0 súbežných výskytov), 1. set HC/total gemov `0x-0f`/`0x-0g`. Špeciálny typ `0x-3t` (vrátenie vkladu pri prehre 1:2) je explicitne v `KNOWN_UNMAPPED`.
   - **Volejbal (`ufo:sprt:0m`) & stolný tenis (`ufo:sprt:0j`)**: `TYPE_RULES` (zápas, sety/body HC a totals, 1. set).
   - **E-športy (`ufo:sprt:02`/`03`/`04`/`08`/`23`)**: pridaný Overwatch (`08`) a Valorant (`23`), CS2 `02-00` s tímovými názvami výberov (`TEAM_NAMES`, fail-closed), kanonické `Fixture.extra["esport_game"]` (`cs`, `lol`, `dota`, `ow`, `valorant`).
   - **Futbal (`ufo:sprt:00`)**: `00-00` povýšený z `NAME_RULES` do `TYPE_RULES`, aby ho dynamický prehľad vždy zahŕňal.
   - **Oddelenie klasifikácie od vyhodnotenia**: úspešná kanonická klasifikácia nemení `settlement.settlement_status()` – neoverené športy/rozsahy ostávajú `UNVERIFIED`.
   - **Zoskupené dôkazy pre zdieľanú Review Queue**: `mapping.review_evidence()` / `adapter.review_evidence(limit=200)` agreguje neznáme trhy podľa `(sport_id, type_id, period, reason)` s počtom výskytov, reprezentatívnymi kurzami a popiskami (400 zápasov = 1 záznam).
2. **Dynamický typovaný prehľad a oprava anomálie `overview_age_sec` (`surebet/fortuna/prematch.py`)**:
   - `mapping.useful_overview_types(sport_id, codebook_types)` dynamicky filtruje `marketTypeIds` iba na klasifikované a výpočtom podporované typy z `TYPE_RULES` (žiadny paralelný hardcoded zoznam). `_fill_group()` preferuje rovnaký šport, aby dávka nepálila strop 18–26 trhov/zápas na neklasifikované trhy.
   - **Príčina `overview_age_sec` p95 = 41 652 s**: plánovač `_side_prio()` plánoval podľa `max(overview_at, detail_at)`, zatiaľ čo `status()` hlásil surové `now - st.overview_at` aj pre zápasy udržiavané detailom alebo zosadené po prvom detaile do `BACKGROUND`. Opravené: `overview_age_sec` meria efektívny vek hlavných trhov (`max(overview_at, detail_at)`) iba pre oprávnené zápasy; surový vek ostáva oddelene v `overview_raw_age_sec` spolu s počítadlami `overview_covered_by_detail` a `overview_ineligible_stale`.
3. **Skoré vylúčenie SRL (`surebet/fortuna/model.py`, `prematch.py`, `mapping.py`)**:
   - Explicitná výnimka z „Collect all, classify few“: `is_srl_tournament()` a `is_srl_fixture()` detegujú frázu `simulated reality` a samostatný token `SRL` (chránia skutočné e-športy `ESPORT_SPORT_IDS`, právnu formu `S.r.l.` aj podreťazce ako `Isrl`).
   - SRL turnaje a zápasy sú vyradené už v `_apply_tournaments` / `_apply_listing` (0 detail/overview/matches požiadaviek), existujúce sa automaticky odstránia cez `_gc_fixtures()` bez rozbitia `discovery_complete`. Ako hĺbková ochrana nastavuje `mapping.fixture()` príznak `extra["srl"] = True`, ktorý `bridge.export` odmietne dôvodom `srl_excluded`.
4. **Optimalizácia CPU, pamäte a HTTP (`parse.py`, `prematch.py`, `adapter.py`, `api.py`)**:
   - `FortunaAdapter._prematch_batch()`: `Same((view.fixture, view.markets), ...)` namiesto rozbalenia 190 tis. objektov `Market` a `O(1)` `_ages()` cez predpočítané príznaky `FixtureView.has_overview`/`has_side_overview` s kešovaným `FixtureView`.
   - `parse.ValuePool.value()`: čistý Python `_key()` namiesto `json.dumps()` na každom dict/list kontajneri.
   - `FortunaHTTP`: predvolene `redirects=False` (3xx = fail-closed `blocked` + `ACCESS-STOP`, rovnaká ochrana ako Tipos).
   - `orjson` a `brotli`/`brotlicffi` nie sú v `requirements.txt` ani vo `venv` (`urllib3 2.8.0` posiela `Accept-Encoding: gzip, deflate, zstd`); žiadna nová závislosť sa nepridala.
5. **Napojenie na Wave 0 kontrakty (`adapter.py`, `prematch.py`)**:
   - **C7 (`bookmaker_config.py`)**: `build()` konzumuje `BookmakerEffectiveConfig` (legacy režim 4 req/s zachovaný; centrálny režim podporuje až `technical_max_rps = 20.0`, `operator_attested_unrestricted`, `interval = 0.0` bez skrytého 4 RPS stropu).
   - **C2 (`freshness.py`)**: `PrematchFreshnessPolicy` (`legacy` predvolene, `unified_300s` voliteľné centrálnou konfiguráciou).
   - **C3 (`overlap.py`)**: `OverlapConsumer` skracuje cieľový interval obnovy (`_interval(..., hot=True)`) pre prekrývajúce sa zápasy bez skrátenia `max_age` TTL.
   - **C4 (`refresh.py`)**: `adapter.refresh(..., market_ids, deadline_ms, force_fresh)` vracia `RefreshResult` s `extract_market_confirmations`, rešpektuje aktívny `STOP`/pauzu, deadliny, `force_fresh=True` a single-flight deduplikáciu. Spätná kompatibilita 1-argumentového `refresh(fid) -> bool` zachovaná.
   - **C5 (`transport/pool.py`)**: `adapter.capabilities() -> SourceCapabilities`.
   - **C13 (`deeplink.py`)**: `adapter.deep_link_capabilities()` (`Level 1` event URL validované voči `www.ifortuna.sk`/`ifortuna.sk`; `market_link=False`, `prefill_betslip=False` explicitne nepodporované) + `adapter.resolve_link()`.

### Offline porovnanie pred/po (oddelené od produkčných meraní)

| Meranie (offline) | Pred (`5b37790`) | Po (Wave 1) | Poznámka |
|---|---:|---:|---|
| Produkčná snímka `export_before.json` (1 717 záp., 95 359 natív. trhov / 246 498 výb.) | 35 935 trhov (37,68 %) / 105 499 výb. | **39 515 trhov (41,44 %) / 113 372 výb.** | +3 580 trhov, +7 873 výberov; výpočtovo oprávnených 39 507 trhov |
| — z toho Basketbal (89 záp., 3 639 natív. trhov) | 135 trhov / 335 výb. | **1 673 trhov / 3 814 výb.** | 12,4× viac klasifikovaných trhov |
| — z toho Tenis (210 záp., 3 049 natív. trhov) | 200 trhov / 400 výb. | **1 839 trhov / 3 678 výb.** | 9,2× viac (`settlement` ostáva `UNVERIFIED`) |
| — z toho Hádzaná (51 záp., 402 natív. trhov) | 0 trhov / 0 výb. | **348 trhov / 1 006 výb.** | 0 → 348 trhov v riadnom čase |
| — z toho Volejbal (21 záp.) / E-športy (23 záp.) | 73 / 0 trhov | **98 / 22 trhov** | vrátane CS2 tímových názvov a `esport_game` |
| `parse_markets(detail_1xn-014.json.gz)` medián | 26,62 ms | **23,67 ms** | −11,1 % bez novej závislosti |
| `FortunaAdapter.collect()` ustálený stav (2 371×80) | 13,97 ms | **6,50 ms** | −53,5 % (2,15× rýchlejšie); úvodný 4 532 → 3 776 ms (−16,7 %) |
| Mock replay 600 záp. @ 4 req/s – užitočné trhy/prehľad | 0,0 / 892,5 (0,0 %) | **410,2 / 410,2 (100,0 %)** | neklasifikované typy predtým naplnili 18-trhový strop |
| Mock replay 600 záp. @ 4 req/s – JSON / prehľad | 756,4 KB/req | **369,8 KB/req** | −51,1 % dekomprimovaného JSON |
| Mock replay 600 záp. @ 4 req/s – `overview_age_sec` p95 | 244,2 s (celý beh) | **132,0 s** | anomália vyriešená; `main_age` p50 51,0 → 3,6 s |
| Mock replay 600 reálnych + 120 SRL @ 4 req/s | 720 záp., 1 398 detailov, 39,58 MB | **600 záp., 1 211 detailov, 30,95 MB** | 0 požiadaviek na SRL; reálny `detail_age` p95 398,4 → 222,0 s |
| Modelovaný strop 20 req/s (offline mock, 600 záp.) | — | `detail_age` p50 **30,4 s** / p95 **57,3 s** | iba offline model; aktivácia patrí do centrálneho nasadenia |

### Handoff a požiadavky na zmeny pre Shared Core / Matching

Centrálne súbory (`ARCHITECTURE.md`, `SHARED_CONTRACTS.md`, `IMPLEMENTATION_PLAN.md`, `requirements.txt`) neboli v tejto vetve upravované. Pre integračného vlastníka (Shared Core / Matching):

1. **CR-SC-1 (Proxy transport C8):** `surebet/ingestion/proxy.py` zatiaľ vo Wave 0 (`5b37790`) neexistuje; `FortunaAdapter.build()` preto pri `proxy.mode != "direct"` zlyhá fail-closed (`RuntimeError`). Po doplnení `proxy.py` do `PoliteHTTP` sa kontrola nahradí odovzdaním transportu.
2. **CR-SC-2 (`PoliteHTTP` → `AdaptiveRate` metadáta C6):** `PoliteHTTP.__init__` zatiaľ nepreposiela `authorization_kind`, `operator_desired_max_rps`, `technical_max_rps` do `AdaptiveRate`. Adaptér metadáta uchováva v `effective_config` a `status()`; po doplnení parametrov v `PoliteHTTP` ich stačí odovzdať v `adapter.build()`.
3. **CR-SC-3 (Voliteľné `orjson` / `brotlicffi`):** pridať iba po schválení Shared Core do `requirements.txt` a `PoliteHTTP`. `FortunaHTTP` neprepisuje `Accept-Encoding`, takže `br` prevezme automaticky po inštalácii `brotlicffi`.
4. **CR-SC-4 (`surebet/ingestion/conformance.py`):** chýba vo Wave 0 (existuje len `tests_shared_contracts.py` s 11 testami); po dodaní vo Vlne 2 napojiť `FortunaAdapter`.
5. **CR-MA-1 (E-športy v `semantics.py` a Review Queue):** `semantics.SPORTS["esports"]` momentálne nemá žiadne periódy/metriky (povoľuje iba `winner/2/match/na`), preto mapové a kolové trhy ostávajú v natívnych dátach a v `adapter.review_evidence()`. Po dodaní `ReviewQueue.submit` (Matching) napojiť periodický zber z `adapter.review_evidence()`.

**Poradie integrácie, dotknuté služby a rollback:** integrovať vetvu `feat/fortuna-v2-acquisition` nad `5b37790` do integračného balíka Shared Core; dotknutá je iba služba `surebet-server-fortuna.service` (bez migrácie stavu – `native_rate.json` ostáva kompatibilný; `unified_300s` aj `20 req/s` sa aktivujú až centrálnou konfiguráciou `bookmakers.json`). Rollback = vrátiť drop-in na `ebca28049a42`, `systemctl daemon-reload`, reštartovať iba `surebet-server-fortuna.service`.
