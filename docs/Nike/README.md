# Niké PREMATCH

## Zber a ponuka

Chrome otvára bežnú stránku Niké. Automat cez CDP číta jej JSON rozhranie: `init-data/portal` dá menu športov, `boxes/search/portal` dá stránkovaný prehľad a `boxes/extended` úplný detail jedného zápasu. Brána zhromažďuje natívne trhy aj v športoch, ktoré výpočet nepodporuje. Nepotvrdil sa hromadný plný detail ani PREMATCH stream.

Katalóg rotuje koreňové menu a dni v nastavenom časovom okne. Známy zápas môže odstrániť len neprerušený reťazec toho istého dňa a menu s explicitným `hasMoreBets: false` a konzistentnými údajmi. Chybná odpoveď, opakovaný kurzor, limit strán ani výpadok na odstránenie nestačia. Úplnosť celej ponuky webu nie je overená; ďalšie dni a nezávislý katalóg ostávajú otvorené.

## Obnova

| Skupina | Priorita |
|---|---|
| Podporované trhy | Počet kľúčov, ktorým do 15 s vyprší potvrdenie, × 6 do 1 h, × 3 do 6 h, inak × 1. |
| Nový/neznámy zápas | Vlastná pätina výberov detailu, ak čaká. Prvý detail zistí ponuku. |
| Pozadie | Pätina výberov pre najstarší známy detail, ak čaká; voľné miesta si skupiny požičiavajú. Čas závisí od počtu zápasov a dostupného tempa. |

Priorita vychádza z existujúcich pravidiel klasifikácie, nie z ďalšieho zoznamu športov. Stará cena, neoverená identita ani chýbajúci druhý zdroj zápas z obnovy nevyradia; pre výpočet naďalej platia všetky ochrany. Prehľad vie v jednej odpovedi potvrdiť vybrané trhy mnohých zápasov. Potvrdí len vrátené kompatibilné trhy; pri ostatných platí ich vlastný čas potvrdenia detailom.

## Čerstvosť a životný cyklus

TTL je **120 s od potvrdenia jednotlivého trhu**. Je to interná politika, nie doložená platnosť Niké. Rovnaký čerstvo prijatý kurz je potvrdenie; chybová odpoveď ho nepredĺži. Začiatok zápasu zastaví export PREMATCH, neznamená ale stav LIVE. Pri dôveryhodnom presune potvrdí nový čas až zodpovedajúci úplný detail. Rozpor účastníkov ostáva konflikt. Čiastočný detail potvrdí len to, čo nesie; stará odpoveď neprebije novší stav.

Klasifikované rodiny sú vo futbale, hokeji, basketbale, tenise, hádzanej, volejbale a stolnom tenise. Nie všetky línie a podmienky sú podporované. Celočíselné hokejové, vybrané volejbalové a futbalové kombinácie ostali bez nových pravidiel, kým sa neoverí vyhodnotenie na oboch stranách.

## Nastavenia na proxmox2

`/var/lib/surebet-server/automat/prematch/config.json`:

| Niké | Súbor na disku | Naposledy overené v bežiacom procese |
|---|---:|---:|
| Cieľová štartovacia hodnota / aktuálne tempo po reštarte | 3/s | 3/s / 1/s z naučeného stavu |
| Adaptívny / tvrdý strop | 10/s / 10/s | 3/s po obnove stavu / 10/s |
| Technické maximum | 10/s | 10/s |
| `nike_rate_window_sec`, `collect_all` | `900`, `true` | `900`, `true` |

Operátor 4. 12. potvrdil, že má oprávnenie od Niké e-mailom; samotný e-mail nebol sprístupnený. Po cielenom reštarte automatu je nový tvrdý strop načítaný. Regulátor začal z naučeného 1/s a tempo môže zvýšiť až podľa zdravia odpovedí a dopytu. Zákazy prístupu a hostiteľská stráž ostali bez zmeny.

## Produkcia 4. 12. po zahriatí

| Ukazovateľ | Pôvodný audit → zahriaty `8055adb` |
|---|---:|
| Natívne trhy v poslednej porovnanej snímke | 93 842 → 97 232 |
| Trhy odovzdané výpočtu, priemer piatich bodov | 2 548 → 4 300 (+69 %) |
| Vhodné čerstvé trhy na rovnakých 31 206 natívnych ID | 2 697 → 3 822 |
| Vek týchto vhodných trhov, p95 | 1 613 → 3 972 s |
| Príjem dát Niké (CDP, prepočet na hodinu) | 21,95 → 29,18 MB/h |

Na konci šesťminútovej vzorky bolo čerstvých **3 195 / 7 995** vhodných trhov do 6 h; v prvom bode auditu **0 / 1 762**. Ponuka aj čas dňa sa líšili. Starne aj vhodná ponuka po 6 h, nielen pozadie. Pozadie sa opakovalo typicky po ~70 minútach; nejde o časovú garanciu. Po 14:06 malo detail všetkých 1 575 vtedy evidovaných zápasov, nie nutne celej ponuky webu. Výstup do výpočtu ešte nepreukazuje overenú dvojicu ani surebet.

## Nasadenie a návrat

`8055adb783da` z [feat/nike-prematch-freshness](https://github.com/miroslavmacko9-dev/surebet-scanner/tree/feat/nike-prematch-freshness), worktree `/tmp/surebet-nike-prematch-freshness`. Zmenili sa iba Nike časti brány a zberača: bezpečnejšie mazanie, potvrdenie presunov a plánovanie podľa trhov. Baseline brány `94223a52ead0`; baseline procesu automatu `d92968c29c8e`.

**Stav:** `8055adb783da` ostáva nasadený. Stráž 4. 12. o 02:56 (CET) zastavila zber pri CPU PSI 20,07 % (limit 20 %); pôvodca sa z retencie nedá určiť. Operátor obnovil schválenie a zber beží od 10:20. Po obnovení bolo maximum CPU PSI 4,0 % a nevznikol nový swap. Prah, tempo ani rezervy sa nemenili. Tipos `ACCESS-STOP` ostal, Stake, LIVE a Telegram sú vypnuté. Po ďalšom STOP obnovuje schválenie operátor cez `surebetctl collection on`. Nepoužiť `surebetctl apply`: `sources.conf` obsahuje aj vypnutý Stake.

Rollback na `proxmox2`: odstrániť iba drop-in `99-zzzz-nike-freshness.conf` v `surebet-server-gateway.service.d` a `surebet-server-automat@prematch.service.d` pod `/etc/systemd/system/`. Spustiť `systemctl daemon-reload` a overiť pôvodné revízie cez `systemctl show` (`Environment` pre bránu, `WorkingDirectory` pre automat). Iba pri aktívnej stráži a úspešnom `surebetctl collection check` reštartovať bránu a automat PREMATCH. Pri STOP nespúšťať služby. Nemeniť ručné nastavenia tempa, naučený stav, výber zdrojov ani STOP markery.

[Porovnanie s referenciou (Phase 0)](./COMPARISON.md) · [Integrácia](https://github.com/miroslavmacko9-dev/surebet-scanner/blob/feat/nike-v2-acquisition/surebet/bookmakers/nike/INTEGRATION.md) · [Pokrytie](https://github.com/miroslavmacko9-dev/surebet-scanner/blob/feat/nike-v2-acquisition/surebet/bookmakers/nike/COVERAGE.md) · [Overenie](https://github.com/miroslavmacko9-dev/surebet-scanner/blob/feat/nike-v2-acquisition/surebet/bookmakers/nike/VERIFICATION.md)

[Incident CPU PSI a porovnanie rezerv detailov (4. 12.)](../../surebet-scanner-evidence/nike-prematch-freshness-20261204/STABILIZATION.md) · [Wave 1 benchmark a replay (5. 12.)](../../surebet-scanner-evidence/nike-v2-20261205/BENCHMARK.md)

---

## Wave 1 implementácia (`feat/nike-v2-acquisition`, 5. 12. 2026 — offline, nenasadené)

> **Stav:** Implementované a overené **výhradne offline** na izolovanej vetve `feat/nike-v2-acquisition` (`/tmp/surebet-ws-nike`) zo schváleného základu Wave 0 `5b377907e7624d69e6031f7f9f26220c5308bc7f`. Produkcia na `proxmox2` (`8055adb783da`), Tipos `ACCESS-STOP`, LIVE, Telegram a zdieľané rozpočty ostali **nezmenené**.

### Architektúra zmien (návrh sekcie pre centrálnu `ARCHITECTURE.md`)

1. **Paralelný zber detailov (`tools/bet365-cdp/nike.mjs`):** sériové `priorityDetails()` nahradené spoločným Wave 0 `createWorkerPool` (`pool.mjs`) s Little's Law dimenzovaním (`1..8` workerov podľa `ewmaRtt × rate`). Všetky workery zdieľajú jeden `AdaptiveRate.pace()` v `get()` — súbežnosť nemôže prekročiť rozpočet, obísť backoff ani poslať duplicitný in-flight detail. Technický strop pre `nike` je `20 req/s` (operátorom deklarovaný strop v `source_budgets.json`; podtriedy `doxx`/`fortuna` ostávajú na `10 req/s`).
2. **Zníženie réžie objavovania (`boxes/search/portal`):** predvolený režim `nike_list_mode: 'optimized'` používa bez-dátumové dopyty (`date=`, upload `&scope=all`) a dynamické zoskupovanie jednostránkových športov do multi-`menu=` po 6 (`MULTI_MENU_GROUP_SIZE=6`). Pri `cap`/chybe sa kategória automaticky vráti na `date=` (`1800 s`), každý 10. prechod je autoritatívny dátumový. `_settle()` v `cdp_source.py` ostáva fail-closed pre dátumové aj bez-dátumové reťazce.
3. **Úspora 1-trhových detailov a oddelenie neúplných detailov:** pri `declared_markets == 1` s overeným úplným detailom a čerstvým potvrdením zo zoznamu sa detail preskakuje až do 900 s periodickej kontroly (`single_ok`). Opakovane neúplné detaily (`incomplete_count > 0`) majú vlastnú linku s exponenciálnym backoffom (`60..600 s`) a neblokujú linku `first` pre nové zápasy.
4. **Plánovanie `age / goal(horizon)`, overlap a C4 overenie:** ciele `<1h: 30s`, `1–6h: 60s`, `6–24h: 120s`, `>24h: 180s`, pozadie `240s`, vážené cez `overlap.mjs` (`plan.overlap`). Cielené obnovenie `verifyFixture()` + `attachVerifyPoller(api)` zdieľa rovnaké pacing a honoruje `deadline`.
5. **Jednotná politika čerstvosti (TTL):** duplicitné TTL autority nahradené `PrematchFreshnessPolicy` (`120 s` v režime `legacy`, `300 s` v `unified_300s`). Produkčná aktivácia `unified_300s` ostáva v rukách Shared Core.
6. **Defenzívna validácia, klasifikácia, SRL a deep-linky (`mapping.py`, `adapter.py`):**
   - `validationRules.minMultiple > 1` → `Market.extra["min_multiple"]` (bridge odmietne ako `combo_only`); zamknuté bunky s `odds > 1` sú vždy `offered=False`; čiastočne zamknutý 1X2/DC suspenduje postihnutú stranu (`dc_recalc_locked`); rozpor 1X2↔DC pri posune `> 30 s` (`tol=0,04`) suspenduje staršiu polovicu (`dc_1x2_contradiction`).
   - 11 nových doložených pravidiel (Herný plán 000836/2026): futbal `168`/`169` (1H/2H BTTS), hokej `3184`/`4131`/`4132` (P1/P2/P3 BTTS), basketbal `10321`/`656`/`10324` (FT/1H/Q1 DNB), hádzaná `5241` (FT DNB), volejbal `230`/`3140` (body 1. setu — imunné voči zlatému setu). Nejasné typy (zlatý set `228/229/4289/5492`, OT/SO `174/178/183/422/10320/2510`) ostali neklasifikované a agregujú sa do `status()["market_review"]`.
   - **SRL:** v 1 049 uchovaných produkčných zápasoch bolo **0 SRL**; defenzívny filter `is_srl_event()` chráni bez zásahu do 8 e-športových hier (`sport="esports"`, `extra["esport_game"]`).
   - **Deep-linky:** `NikeAdapter.deep_link_capabilities()` (`event_url=True` len s overenou doménou `www.nike.sk`/`nike.sk`, nikdy generický root; `market_url`/`selection_url`/`prefill_betslip=False`).

### Offline merania pred / po (`benchmark.mjs`, `replay-input.json`, 1 454 zápasov)

| Ukazovateľ | Baseline `5b37790` | Wave 1 (rovnaký rozpočet 7,95 req/s) | Wave 1 (model 20 req/s) |
|---|---:|---:|---:|
| Zoznamy na 1 plný 30-športový prechod (ustálený) | 114 req | **28 req (-75,4 %)** | 28 req (-75,4 %) |
| Reálny výkon detailov pri RTT ~220 ms (8 / 20 req/s) | 4,44 / 4,46 req/s | **7,08 req/s (+59,5 %)** | **16,22 req/s (+263,7 %)** |
| Efektívny tok detailov / podiel zoznamov (3 h replay) | 4,56/s / 25,8 % | **7,43/s / 6,5 %** | 19,0/s / 5,0 % |
| Čerstvé vhodné trhy pri **120 s TTL** (exp.) | 67,1 % (11 646) | **82,7 % (6 116, -47,5 %)** | **100,0 % (0)** |
| Horizonty pri 120 s TTL (`<1h / 1-6h / 6-24h / >24h`) | 71,9 / 84,3 / 59,7 / 71,6 % | **100 / 99,0 / 94,6 / 72,9 %** | 100 / 100 / 100 / 100 % |
| Čerstvé vhodné trhy pri **300 s TTL** (exp.) | 74,3 % (9 118) | **99,96 % (15)** | **100,0 % (0)** |
| Vek vhodných trhov `p50 / p95` | 82,2 / 844,6 s | **66,2 / 140,0 s (-83 % p95)** | 65,4 / 92,6 s |
| Sloty `first` (30 nových + 15 neúplných) / p95 latencia | 1 377 / 6,4 s | **30 / 1,3 s (-80 %)** | 30 / 0,1 s |
| Model prenosu dát (wire / decoded) | 246,5 MB/h / 3,99 GB/h | 318,6 MB/h / 5,16 GB/h | **801,6 MB/h / 12,98 GB/h** |

### Handoff a požiadavky na zmeny pre Shared Core

- **CR-1 (`tools/bet365-cdp/main.mjs:360`):** odovzdať `api` helper do `nike.attachVerifyPoller(api)` v `nikeLoop()` pre aktiváciu C4 cieleného overovania.
- **CR-2 (`tools/bet365-cdp/blocked.mjs`):** zjednotiť typ `status` v `reportBlocked()` (číslo vs. reťazec voči `test-flush.mjs:197` a `test-nike.mjs:261`).
- **CR-3 (proxy transport):** pri aktivácii per-bookmaker proxy riešiť Chrome proxy profil na strane Shared Core / systemd (zberač ide cez CDP kartu).
- **Dotknuté služby pri budúcej integrácii:** `surebet-server-gateway.service` (Python `surebet/bookmakers/nike/`), `surebet-server-automat@prematch.service` (`tools/bet365-cdp/nike.mjs`). Žiadna migrácia SQLite/stavu; spätná kompatibilita `plan.detail` (6-prvkové aj 8-prvkové riadky) aj `legacy` 120 s TTL zachovaná. Rollback = odstránenie release drop-inu + `daemon-reload` + reštart iba týchto dvoch jednotiek. Pred zvýšením `hard_max_rps` z 10 na 20 req/s postupne sledovať CPU PSI na `proxmox2` (modelový nárast prenosu ~3,25×).

## Niké PREMATCH: plán detailov a prenos CDP (13. 12. 2026, kandidát)

`NikeCollector` používa pri zápasoch s použiteľným kľúčom ciele 30 s do hodiny, 60 s do šiestich hodín a 120 s neskôr. Bez kľúča ostáva cieľ 240 s. Overené prekrytie a požiadavky na presné overenie majú naďalej vlastné zvýhodnenie. Pri výbere splatného detailu rozhoduje aj počet použiteľných kľúčov, nielen počet práve expirujúcich. Váha veku rastie s druhou mocninou pomeru veku k polovici TTL. Každý piaty slot je pre najstarší splatný detail od polovice TTL alebo opakovaný neúplný detail po odstupe. Rezerva pre prvé detaily ostáva.

Po plnej úspešnej dávke v režime `networkPaced` riadi ďalší štart sieťový rozpočet bez ďalšej sekundovej prestávky. Neúplné a prázdne kolá čakajú. CDP vracia objekt s pôvodným textom odpovede cez `returnByValue`, nie druhý JSON reťazec. Úspora sa týka spojenia Chrome → Node, nie HTTP od Niké. Pravidlá potvrdenia jednotlivých trhov, limity, STOP ani publikácia sa nemenia.

`node tools/bet365-cdp/test-nike.mjs` overí spracovanie odpovede, prestávky a priority. Pri nasadení porovnať rovnaké horizonty, overené prekrytia a pozadie oddelene. Viac využitých slotov môže zvýšiť celkový objem dát aj CPU, hoci spracovanie jednej odpovede zlacnie.

### R2: prenos veľkých tiel a voľné miesto po riadnom priechode

Od 32 768 jednotiek UTF-16 sa stránka pokúsi preniesť telo cez CDP ako gzip v Base64. Ak by to nebolo menšie, pri nepodporovanej kompresii alebo chybe balenia vráti pôvodný text bez nového `fetch`. Node rozbalí dáta pred kontrolou odpovede. Nejde o nový formát pre Gateway ani o zmenu HTTP od Niké.

Len ak v danom výbere nečaká žiadny splatný detail ani prvé načítanie, môže Niké obnoviť použiteľný zápas s čerstvým signálom kompatibilných rodín: overené prekrytie do hodiny pred štartom alebo aktívny signál arbitráže. Platí spoločný rozpočet, minimálny odstup 5 s a bežné obmedzenia. Pri vyťažení na túto vrstvu nemusí ostať žiadna kapacita. Nejde o garanciu päťsekundovej čerstvosti ani potvrdenie kompatibility vyhodnotenia.
