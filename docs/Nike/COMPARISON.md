# Porovnávací audit integrácie Niké: `surebet-scanner` vs. `surebettester`

**Dátum auditu:** 4. 12. 2026 (21:50–22:15 CET)  
**Rozsah:** výlučne read-only výskum oboch implementácií Niké (zdrojový kód + nasadená produkčná konfigurácia a telemetria). Bez zásahu do kódu, služieb alebo stávkovej kancelárie.

**Označenia dôkazov:** `[PROD]` = živé/predvýpadkové produkčné meranie z 4. 12. 2026 · `[HIST]` = historické meranie z dôkazového archívu · `[KÓD]` = statické overenie v nasadenom zdrojovom kóde · `[INFERENCIA]` = odvodený záver.

---

## 1. Exekutívne zhrnutie

**Hlavný verdikt:** Kamarátov `surebettester` skutočne zbiera detaily Niké efektívnejšie (**~7,6 detail/s** oproti našim **~4,57 detail/s** pri podobnom strope) a drží lepšiu čerstvosť vzdialených zápasov (**medián 117 s pre 3–24 h a 157 s pre >24 h** oproti nášmu mediánu **498 s** na úrovni všetkých zápasov). Jeho zdanlivo „100 % čerstvé“ pokrytie však tvoria **dva oddelené faktory**:

1. **Skutočná efektivita zberu (+66 % detailového tempa):** súbežných **8 workerov** (náš `priorityDetails` beží sériovo a zarezáva reálne tempo na ~6,15 req/s napriek cieľu 7,95 req/s), úsporné listovanie bez denného rozseku (**0,43 req/s = 5,3 %** požiadaviek oproti našim **1,59 req/s = 25,8 %**) a preskakovanie detailu pri `betCount <= 1`.
2. **2,5× benevolentnejšie TTL (300 s vs. 120 s):** pri našom prísnom **120 s TTL** je aj u kamaráta (napriek 8,1 req/s) **približne polovica detailov v pásme 3–24 h a nadpolovičná väčšina nad 24 h expirovaná** (`p90` 238–266 s). Žiadny per-event zberač pod stropom 10 req/s matematicky neudrží 1 600+ zápasov pod 120 s TTL (`1 600 / 120 = 13,3 detail/s` teoretické minimum).

**Kde sme silnejší my:** zmluvná bezpečnosť a korektnosť — zásada *Collect all, classify few* (30 športov, 115 728 natívnych trhov), striktná ochrana pri presunoch termínu (`schedule_pending` veto), per-market časové značky, formálne vyhodnocovacie dôkazy (Herný plán), presná telemetria prenosu dát a tvrdá brzda pri 403/429.

**Čo odporúčame prevziať (Top 3):**
1. **Zparalelniť `priorityDetails` pod `AdaptiveRate`** (`nike.mjs:325–341`) — okamžite odstráni sériové úzke hrdlo (~6,15 → ~8,5–9,0 req/s v rámci už schváleného stropu 10 req/s).
2. **Zredukovať réžiu zoznamov z ~26 % pod ~6 %** — neiterovať každý deň osobitne (`date=` prázdne tam, kde to neohrozí sweep autoritu), zlúčiť nízkoobjemové menu a obmedziť frekvenciu zoznamov neklasifikovaných športov bez ich vyradenia.
3. **Preskakovať zbytočný detail pre `betCount <= 1` a upraviť plánovanie pre horizont >6 h** — využiť pomerové skórovanie `age / goal(horizon)` s rezervou pre blízke zápasy, aby vzdialené zápasy nehladovali, a pridať 1X2↔DC krížovú kontrolu pri miešaní listu s detailom.

> **Prevádzková poznámka (`proxmox2`) [PROD]:** Dňa 4. 12. o **21:57:48 CET** zastavila zber jednotka `surebet-server-collection-guard.service` pre jedinú vzorku **CPU PSI `some avg10 = 25,24 % ≥ 20 %`** (po 11 h 37 min behu). Jednotka má `Restart=no` — zber vyžaduje ľudské obnovenie (`surebetctl collection on`). Všetky naše produkčné dáta nižšie sú z posledného stabilného okna tesne pred zastavením (21:00–21:57 CET).

---

## 2. Porovnanie architektúr

Obidva systémy používajú **rovnaký fundamentálny transport: `fetch()` vykonávaný v kontexte otvorenej karty `www.nike.sk` v Chrome cez CDP**. Ani jeden v produkcii nepoužíva samostatný natívny HTTP klient — Cloudflare blokuje holé HTTP požiadavky mimo prehliadača (`[KÓD]` `nike.mjs:54–60`, `nike.js:514–526`). Rozdiel nie je v tajnom alebo priamom API, ale v organizácii procesu, súbežnosti a alokácii rozpočtu požiadaviek.

| Dimenzia | `surebet-scanner` (náš, `proxmox2`) | `surebettester` (kamarát, `surebet_miro`) |
|---|---|---|
| **Nasadený kód [PROD/KÓD]** | `8055adb783da` (`feat/nike-prematch-freshness`, drop-iny `99-zzzz-nike-freshness.conf` pre `gateway` a `automat@prematch`); `inspector`/`scanner` na `6776d710485e` | Pracovný strom z 4. 12. 2026 nad jediným git commitom `ac5a921` (23. 11. 2026); parita s `assets/surebettester` overená bodovo |
| **Transport [KÓD]** | Chrome for Testing na Xvfb `:92` (zdieľaný 6 stávkovkami), Node `automat@prematch` (`Runtime.evaluate(fetch)`) → gzip upload na Python `gateway` → `OddsStore` `/odds/v1` → `scanner` + `inspector` | Dedikovaný Chrome port `9304` (profil `chrome-nike`, s VPN rozšírením a prihláseným účtom) ← Puppeteer `page.evaluate(fetch)` priamo v jedinom Node procese `src/server.js` |
| **Autentifikácia / IP [PROD/KÓD]** | Neprihlásený verejný prístup, bez VPN rozšírenia (`INTEGRATION.md`) | Prihlásený účet (kvôli bilancii a `betMode: auto`), VPN rozšírenie na SK IP (`nike-open.js`, `/api/status`) |
| **Blokovanie pozadia karty [KÓD]** | Neimplementované (`page_rx ≈ 0 MB/h` po načítaní, `ws_rx ≈ 45–415 KB/h` `[PROD]`) | Aktívna CDP `Fetch.enable` vrstva (`nike.js:390–455`): blokuje obrázky/médiá/písma a vlastný `/api-gw/nikeone/` polling stránky (prepúšťa 1/30 s; `X-Scraper` hlavička odlíši zberač a pred odoslaním sa zmaže) |
| **PREMATCH súbežnosť [KÓD]** | **Sériová** v `priorityDetails` (`nike.mjs:325–341`); `K = ceil(rate)` ostalo len v neaktívnej legacy vetve `details()` (`nike.mjs:371`) | **8 paralelných workerov** (`RUN.workers = 8`, `nike.js:44, 621–632`) riadených spoločným `paceWait()` |
| **LIVE podpora [PROD/KÓD]** | Žiadna (`INFO.live = False`, `LIVE_ENABLED = 0`; natívny WS CBOR existuje len na nezlúčenej vetve `feat/nike-ingestion`) | Aktívna (`includeLive: true`, každých 15 s): `GET https://push.nike.sk/snapshot?format=v2&path=…` (bulk na šport, 88–94 live zápasov, 86–130 ms/cyklus `[PROD]`) |
| **Perzistencia a kontrakt [KÓD]** | Kontrakt `surebet-odds/1`, surové telá (`collect_all: true`), atómové delta epóchy, samostatná história (`NikeSK.sqlite`, `collection-quality.sqlite`) | In-memory `st.events` Map v `server.js`, ukladá iba klasifikované kurzy + diagnostický súpis neznámych trhov `data/nike-markets.json` |

---

## 3. Porovnanie endpointov a efektivity hromadných prehľadov

### 3.1 Endpointy a parametre `[KÓD]`

Obe implementácie volajú **tie isté dva verejné NikeOne PREMATCH endpointy** pod `https://www.nike.sk/api-gw/nikeone/v1/`:

| Účel | `surebet-scanner` (`nike.mjs:28–31`) | `surebettester` (`nike.js:552, 575, 709–724`) | Praktický dopad |
|---|---|---|---|
| **Katalóg športov** | `GET /init-data/portal?live=false&prematch=true&results=false` (každých 600 s → 30–31 koreňových menu) | **Nevolá** — fixná mapa 8 športov (`SPORTS`, `nike.js:27–37`) | My objavujeme všetky športy (30 vs. 8), ale platíme za ne zoznamami aj pozadím |
| **Hromadný zoznam (overview)** | `GET /boxes/search/portal?date=<YYYY-MM-DD>&limit=100&live=false&menu=<1_slug>&minutes&order=<maxBoxOrder>&prematch=true&results=false` | `GET /boxes/search/portal?betNumbers&date&live=false&menu=<1..6_slugov>&minutes&order=<maxBoxOrder>&prematch=true&results=false&limit=100` | **Kľúčový rozdiel:** prázdne `date=` + multi-`menu=` pre esport dá kamarátovi **celých 7 dní v 26 stranách/60 s (0,43 req/s)**; my delíme podľa `date` × 31 menu a míňame **1,59 req/s** |
| **Detail zápasu** | `GET /boxes/extended/sport-event-id?sportEventId=<id>` | `GET /boxes/extended/sport-event-id?sportEventId=<id>` | Identický endpoint aj JSON štruktúra (`sportEvents`, `markets`, `bets`, `selectionGrid`) |
| **Paginácia** | `order=maxBoxOrder`, limit 100 (>100 → HTTP 400), strop 40 strán; koniec `hasMoreBets === false` + kontrola cyklov kurzora a konzistencie `boxes↔bets` (`nike.mjs:197–205`, `cdp_source.py:399–404`) | `order=maxBoxOrder`, limit 100, strop 40 strán; koniec `!hasMoreBets \|\| maxBoxOrder == null \|\| repeat` (`nike.js:564`); maže len pri `L.complete && found.size > 0` | Obe sú chránené proti truncation; naša kontrola konzistencie stránky a kontinuity strán `0..N` je prísnejšia |
| **LIVE bulk snapshot** | Nepoužíva (zamietne ako `unknown_url`) | `GET https://push.nike.sk/snapshot?format=v2&path=/n1/overview/sports/` a `/n1/overview/<slug>/bets/<marketId>/` + `/n1/match/<id>/scoreboard/` | 1 request = hlavný trh všetkých live zápasov športu (nulové live detail requesty) |

### 3.2 Efektivita hromadných prehľadov (overview vs. detail)

- **Čo prehľad reálne vracia `[KÓD/PROD]`:** `boxes/search/portal` vracia spravidla len **~1 hlavný trh na zápas** (1X2 / víťaz zápasu). V HAR analýze (`har-list-definition-overlap.json` `[HIST]`) bolo na stranu 1–50 zápasov a len 1–61 stávok. Detail oproti tomu vráti všetky trhy zápasu naraz (medián **57 vhodných trhov** v našom teplom okne `[HIST]`; **~61–79 klasifikovaných výberov** u kamaráta `[PROD]`).
- **Kedy prehľad skutočne potvrdí trh:**
  - **U nás (`mapping.py:325–395`):** `merge_catalogue()` preceňuje existujúci trh len pri **presnej zhode `_definition`** (vrátane `type_id`, sady `(selection_id, name)`, `params`, `special` a OT/team-total rozsahu). Preceňovaný trh si zachová pôvodný `detail_confirmed_at`, takže **prehľad nikdy neoddiali ďalší detail** (`cdp_source.py:120–122, 671`). Preto kolísavý praktický výnos: v audite 3. 12. 9 prehľadov potvrdilo **842 vhodných trhov**, no v teplom okne 4. 12. 7 prehľadov potvrdilo **57 natívnych a 0 vhodných trhov** (`[HIST]` `cohort-warm-all-deltas.json`), a v 16 HAR stranách bolo **0** potvrdených klasifikovaných kľúčov.
  - **U kamaráta (`nike.js:635–656`):** `oddsOf()` merguje na úrovni kľúča `market|point|sel` a vyhrá novší timestamp z `{detail, list}`. Hlavný trh `h2h` (1X2 / víťaz) všetkých ~1 642 zápasov je teda **čerstvý každých 60 s priamo z 26-stranového listu** bez čakania na detail. Pri nesúlade 1X2 vs. dvojtipov z rôznych časov (tolerancia 0,04 na implikované pravdepodobnosti) zahodí staršiu trojicu pri rozdiele >30 s, inak všetkých 6 výberov (`threeWayConsistent`, `nike.js:159–164, 648–654`).
- **Úspora detailových požiadaviek:** Ani jeden systém neodkladá detail viac-trhových zápasov na základe prehľadu. Kamarát však **úplne preskakuje detail pre zápasy s `betCount <= 1`** (`nike.js:607`) — napr. všetkých 31 zápasov stolného tenisu a časť tenisu/volejbalu (`1 682` hier → len `1 617` potrebuje detail `[PROD]`). Náš `cdp_source.plan()` (`cdp_source.py:698–741`) `betCount <= 1` nekontroluje a opakovane plánuje aj 1-trhové zápasy.
- **Alokácia požiadaviek (meraná 4. 12. večer) `[PROD]`:**
  - **Náš zberač (21:50–21:57 CET, `automat.log`):** z +2 591 požiadaviek za 7 min šlo **669 na zoznamy (1,59 req/s = 25,8 %)** a **1 921 na detaily (4,57 req/s = 74,2 %)**.
  - **Kamarátov zberač (22:10 CET, `/api/status`):** pri 482 req/min (8,03 req/s) ide **26 strán/60 s na zoznamy (0,43 req/s = 5,3 %)** a zvyšných **~7,60 req/s (94,7 %) na detaily** `[INFERENCIA z lists.pages a perMin]`.

---

## 4. Porovnanie tempa požiadaviek a konfigurácie

| Parameter | `surebet-scanner` (`proxmox2`) | `surebettester` (`surebet_miro`) |
|---|---|---|
| **Konfiguračný súbor [PROD]** | `/var/lib/surebet-server/automat/prematch/config.json` + stav `/var/lib/surebet-server/automat/prematch/nike-state.json` | `/Users/richdotcom/surebet/surebettester/data/settings.json` + stav `data/nike-state.json` |
| **Štartovacie tempo [PROD/KÓD]** | `nike_initial_rps: 3` (po reštarte začal z naučeného `1/s`) | `bookmakers.nike.rps: 9` (default v kóde `RUN.rps: 5`) |
| **Konfigurovaný prevádzkový strop [PROD]** | `nike_adaptive_ceiling_rps: 10`, `nike_hard_max_rps: 10` | `bookmakers.nike.rps: 9` (`rpsMax: 9`) |
| **Technické maximum [KÓD]** | `nike_technical_max_rps: 10` (`nike.mjs:84`) | `10` (`nike.js:43, 709`) |
| **Doložené oprávnenie zdroja** | Operátor 4. 12. potvrdil e-mailové oprávnenie od Niké pre 3–10 req/s (samotný e-mail nebol sprístupnený `[HIST]` `docs/adaptive-bookmaker-rates.md`) | **Nedoložené** — nulové 403/429 za 5,5 h nie je dôkazom oprávnenia |
| **Namerané reálne tempo [PROD]** | **6,15 req/s** pri adaptívnom cieli **7,95 req/s** (21:55–21:57 CET; využitie cieľa len **77 %**); skôr 0,90/s @ strop 1/s a 2,61/s @ strop 3/s | **8,0–8,1 req/s** (`477–486 req/min`) pri strope **9 req/s** (využitie stropu **~90 %**) |
| **Riadenie tempa [KÓD]** | Adaptívne (`adaptive-rate.mjs`): `margin 1,1`, okná `900 s`, rast `+15 %` (max `+0,5/s`) pri `freshness_pressure` v 2 po sebe idúcich oknách; brzda `×0,75` pri p95 latencii `> max(1,8×baseline, baseline+150 ms)` alebo ≥5 % chýb | Adaptívne (`nike.js:327–360`): `paceWait` `1000/rps` ms bez marže; na 403/429 okamžitá pauza `60 × 2^(fails−1)` s (cap 1 800 s, rešpektuje `Retry-After`) + `rps / 2` (min 1); po 10 min bez bloku `+1/s` späť po `rpsMax` |
| **Súbežnosť [KÓD]** | **1 (sériová)** v `priorityDetails` (`nike.mjs:328–341`) | **8 workerov** (`RUN.workers = 8`, `nike.js:44`) |
| **Chybovosť [PROD]** | **12 chýb / 96 959 req = 0,012 %** za 7,4 h (0× 403/429/backoff) | **8 chýb (status 0 „Failed to fetch“) / 27 055 req = 0,030 %** od 21:13 CET (0× 403/429 za 5,5 h) |
| **Ochrana 403/429 / STOP [KÓD]** | **Fail-closed terminálny STOP:** `restrict()` pošle `/__surebet_blocked` → brána trvalo zakáže Niké v `sites.json` až do ručného zásahu operátora (`nike.mjs:131–144`, `gateway.py:41–45`) | **Dočasná pauza s auto-obnovou:** exponenciálny backoff do 30 min + perzistencia `until` v `nike-state.json`, po uplynutí pokračuje automaticky |
| **Pozadie prehliadača [PROD]** | `page_rx = 0,00 MB/h` po otvorení karty (`0,05–0,15 MB` pri štarte), `ws_rx = 45–415 KB/h` (`traffic_min`) | Aktívne blokované cez CDP Fetch (`blockedCount: 1` za 56 min od reštartu) |

### Kľúčové zistenie: príčina rozdielu tempa (efektivita vs. objem)

Kamarátov náskok nie je len vyšší strop (`9` vs. aktuálne dosiahnutých `7,95`):
- **Naše úzke hrdlo v `nike.mjs:328–341`:** Pri `current = 7,95/s` chce regulátor medzeru `1,1 / 7,95 = 138 ms`. Keďže `priorityDetails` čaká sériovo na `await this.detail()` (HTTP RTT baseline **181,4 ms** + CDP serializácia + `JSON.parse` + `await upload`), jeden sériový loop fyzicky neprekročí **~5,5–6,2 req/s**. Zároveň regulátor videl trvalý `freshness_pressure`, a preto 8× po sebe zdvihol `current` až na `7,95/s` (`nike-state.json` `[PROD]`), pričom sériový loop toto zvýšenie nedokázal reálne využiť.
- **Rozdiel čistej detailovej priepustnosti:** Keby náš zberač mal paralelných workerov a kamarátov podiel listovania (~5,3 % namiesto 25,8 %), pri **rovnakom** celkovom tempe **6,15 req/s** by stúpol tok detailov z **4,57 → ~5,82 detail/s (+27 % bez jedinej požiadavky navyše)**. A pri plnom využití schváleného stropu **9–10 req/s** by dosiahol **~8,5 detail/s** (viac než kamarátových ~7,6 detail/s).

---

## 5. Porovnanie čerstvosti a TTL

### 5.1 Politika TTL a sémantika expirácie `[KÓD]`

- **`surebet-scanner`:** Fixné **`PRE_MAX_AGE = 120 s`** na úrovni jednotlivého trhu (`mapping.py:16`), cieľ obnovy `60 s` (`PRE_MAX_AGE / 2`). Časová značka je `confirmed_at` z času zachytenia konkrétnej odpovede, ktorá trh priniesla; neúplný detail obnoví len prítomné trhy s rovnakou definíciou (`merge_incomplete`). Expirovaný trh sa do výpočtu nedostane (`bridge.py:81–91`).
- **`surebettester`:** Fixné globálne **`maxOddsAgeSec = 300 s`** v produkčnom `settings.json:32` (default v kóde `180 s`; live `20 s`). Časová značka `updated` je per-selection, ale v rámci jedného detailu jednotná (`parseDetail(now)`). Funkcia `maxAgeFor()` (`arb.js:285`) **už nerozlišuje horizont** — komentár `arb.js:284` uvádza, že dlhší limit pre vzdialené zápasy bol 30. 11. 2026 zrušený po falošnom +4,22 % surebete na 515 s starom Niké DNB. Namiesto premenlivého TTL používa **premenlivé ciele obnovy** podľa času do štartu (`<1 h: 20 s`, `<3 h: 40 s`, `<12 h: 120 s`, `≥12 h: 240 s`), pričom všetky ciele sú pod 300 s (`test/fresh.test.js:5–6`).

### 5.2 Produkčný vývoj našej čerstvosti s rastom tempa (`proxmox2`, 4. 12. 2026) `[PROD]`

Z `collection-quality.sqlite` (`samples`, hodinové priemery vybraných hodín pri raste adaptívneho tempa z `1,0 → 7,95 req/s`):

| Hodina (CET) | Cieľ `current_rps` | Reálne `observed_rps` | Medián veku (`p50`) | `p95` veku | Expirované výbery (`>120 s`) | `overdue` zápasov | Zmeny/min |
|---|---:|---:|---:|---:|---:|---:|---:|
| 14:00 | 1,15 | 0,91 | 3 055 s | 6 616 s | 87,9 % | 1 442 | 47,4 |
| 16:00 | 3,00 | 2,36 | 1 224 s | 3 698 s | 78,7 % | 1 562 | 187,4 |
| 17:00 | 3,95 | 3,13 | 840 s | 3 025 s | 70,1 % | 1 598 | 269,6 |
| 18:00 | 4,95 | 3,83 | 296 s | 2 393 s | 57,1 % | 1 528 | 365,7 |
| 19:00 | 5,95 | 4,53 | 131 s | 1 870 s | 49,6 % | 1 400 | 443,8 |
| 20:00 | 6,95 | 5,27 | 98 s | 1 467 s | 42,5 % | 1 267 | 332,8 |
| **21:56 (tesne pred STOP)** | **7,95** | **6,15** | **83 s** | **1 230 s** | **34,0 %** | **1 187** | **233,0** |

Na konci behu o 21:57 CET (`scanner/state.json`, `ingest_status.json` `[PROD]`):
- Kurzy vstupujúce do výpočtu (`books.NikeSK`): **47 624 čerstvých quotes**, medián veku **89 s**, `p90` **122 s** (v `market_families` spolu 56 481 záznamov).
- Na úrovni všetkých 1 706 natívnych zápasov: `confirmed_age.median = 498,1 s`, `max = 35 702,6 s`, `pending = 1 208` zápasov (detail starší než 120 s alebo chýba), `expired = 1 282` zápasov.

### 5.3 Porovnanie horizontov: `surebettester` vs. `surebet-scanner`

| Horizont do štartu | `surebettester` 22:10 CET @ 8,03 req/s (`n` / med / `p90`) `[PROD]` | `surebettester` pod vlastným TTL 300 s `[INFERENCIA]` | `surebettester` pod naším prísnym TTL 120 s `[INFERENCIA]` | Náš historický teplý beh 4. 12. @ 0,91 req/s (`8055adb`, `cohort-warm`) `[HIST]` |
|---|---|---|---|---|
| **< 1 h** | 13 záp. · **17 s** / **25 s** (cieľ 20 s) | ~100 % čerstvé | **>90 % čerstvé** (`p90` 25 s) | 62,9 % (591 / 940 trhov; med repeat 109 s) |
| **1–3 h** | 63 záp. · **29 s** / **43 s** (cieľ 40 s) | ~100 % čerstvé | **>90 % čerstvé** (`p90` 43 s) | *(v pásme 1–6 h: 36,9 % = 2 604 / 7 055; med 111 s, p95 202 s)* |
| **3–24 h** | 964 záp. · **117 s** / **238 s** (cieľ 120/240 s) | **>90 % čerstvé** | **~50 % čerstvé** (medián tesne pri 120 s) | *(6–24 h: 4,38 % = 536 / 12 244; med 4 216 s)* |
| **> 24 h** | 578 záp. · **157 s** / **266 s** (cieľ 240 s) | **>90 % čerstvé** | **<50 % čerstvé** (medián 157 s > 120 s) | 1,52 % (294 / 19 327; med 1 487 s) |

> **Poznámka k referenčným číslam zo zadania `[HIST]`:** V lokálnom dôkazovom archíve (`surebet-scanner-evidence/nike-prematch-freshness-20261204/`) sa **nenachádza** presná dvojica „12 460 čerstvých trhov pri 2,948 req/s“ ani „96,6 % / 89,5 % / 5,6 % / 9,3 %“. Overené historické čísla zo 4. 12. (`8055adb` pri 0,91 req/s) sú **4 300,4** exportovaných trhov (5-bodový priemer) a horizonty v tabuľke vyššie; naše najnovšie produkčné meranie z 21:57 CET pri **6,15 req/s** vykazuje **47 624 čerstvých quotes** a len **34,0 %** expirovaných výberov (pokles z 88,8 % pri 0,90 req/s).

**Zásadný záver o čerstvosti:** Kamarát má skutočne **výrazne nižšie veky detailov na vzdialených horizontoch** (medián 117–157 s a `p90` 238–266 s oproti našim 1 230 s `p95` aj pri 6,15 req/s a >4 000 s pri 1 req/s), pretože do detailov posiela ~7,6 req/s a plánuje všetky horizonty cieľom ≤240 s. **Zároveň však platí, že jeho „takmer nulová expirácia“ je z veľkej časti dôsledkom 300 s TTL** — pri rovnakom 120 s TTL by mu vypadla približne polovica ponuky nad 3 h.

---

## 6. Porovnanie pokrytia, plánovania, klasifikácie a korektnosti

### 6.1 Pokrytie ponuky a klasifikácia (4. 12. 2026, 21:57 vs. 22:10 CET) `[PROD]`

| Metrika | `surebet-scanner` (21:57 CET, 32 h config) | `surebettester` (22:10 CET, 168 h config) | Poznámka |
|---|---:|---:|---|
| **Objavené športy** | **30** (7 klasifikovaných + 2 esporty neklasif. + 21 nemapovaných) | **8** (fixný zoznam vrátane esportu) | Nemapované športy u nás = 249 zápasov / 2 591 trhov |
| **Súťaže / ligy** | 406 (deklarovaných) | dynamicky z `boxes[].name` (počet neexportovaný) | — |
| **Zápasy celkom (prematch)** | **1 706** (1 434 v scannery) | **1 682** (`collectorInfo.bySport`, 1 617 s detailom = 100 % potreby) | Kamarát pokrýva až 167 h (futbal) / 142 h (hokej) |
| **Natívne trhy** | **115 728** (259 347 výberov, 258 059 offered) | Nezbiera neklasifikované (eviduje len **190 neznámych typov** v `nike-markets.json`) | My plníme *Collect all, classify few* |
| **Klasifikované trhy** | **42 927** natívnych trhov (37,1 %); v scannery **47 624 čerstvých quotes** (56 481 záznamov v `market_families`) | **23 674** trhových inštancií (`nike-markets.json`), **97 642–100 860 výberov** (`/api/marketcov`, `/api/status`) | Kamarátov vyšší počet čerstvých výberov = 300 s TTL + viac rodín v basketbale/volejbale/esporte + 7-dňový horizont |

**Porovnanie klasifikovaných rodín trhov per šport (4. 12. večer) `[PROD/KÓD]`:**

| Šport | `surebet-scanner` (zápasy / klasif. trhy / rodiny v scannery) | `surebettester` (zápasy / výbery `/api/marketcov` / rodiny) | Kľúčové rozdiely klasifikácie |
|---|---|---|---|
| **Futbal** | 607 / 28 132 / **20** (35 814 zázn.) | 773 / 59 406 / **23** | Kamarát navyše: `oddeven` (FT/1H/2H), `1h_btts`, `2h_btts`, `corners_totals` |
| **Hokej** | 208 / 8 954 / **27** (17 744 zázn.) | 216 / 21 390 / **28** | Kamarát navyše: `ot_h2h`, `ot_totals`, `oddeven`, `p1/p2/p3_btts` (my máme `p1_ah`) |
| **Basketbal** | 340 / 4 349 / **17** (1 926 zázn.) | 367 / 11 895 / **22** | Kamarát navyše: `rt_h2h`, `rt_dnb`, `1h_dnb`, `q1_dnb`, `q4_h2h` (obaja zámerne vynechávajú 2. polčas 174/10320/183 pre nejasné OT!) |
| **Hádzaná** | 65 / 959 / **14** (523 zázn.) | 68 / 2 151 / **13** | Porovnateľné (kamarát má `oddeven`, my `1h/2h_dc`) |
| **Volejbal** | 130 / 254 / **2** (264 zázn.) | 143 / 2 190 / **8** | Kamarát má navyše `sets_totals`, `sets_spreads`, `points_totals`, `points_spreads`, `set1_totals`, `set1_spreads` |
| **Tenis** | 59 / 251 / **10** (152 zázn.) | 58 / 488 / **11** | Podobné (kamarát má navyše `set1_spreads`, ale časť cez `BY_NAME` regexy) |
| **Stolný tenis** | 28 / 28 / **1** (58 zázn.) | 31 / 62 / **1** | Identické (`h2h`), ale kamarát naň míňa **0 detailov** (`betCount <= 1`) |
| **Esport** | 20 / **0** / **0** | 26 / 60 / **6** | Kamarát mapuje cez `BY_NAME` regexy (`h2h`, `map_totals`, `map_spreads`, `map1/2/3_h2h`) bez live overenia `marketId` |

### 6.2 Porovnanie plánovania (najmä udalosti > 6 h) `[KÓD]`

| Mechanizmus | `surebet-scanner` (`cdp_source.py:679–741`, `nike.mjs:300–324`) | `surebettester` (`nike.js:593–619`) |
|---|---|---|
| **Skórovacia funkcia** | 3 pruhy v rotácii `turn % 5`: `fair` (1/5, najstarší detail ≥120 s), `first` (1/5, `keys=null`), `useful` (3/5, `due_keys × (6 do 1h \| 3 do 6h \| 1 nad 6h)`). Voľné sloty sa požičiavajú. | Zoznamy prvé (60 s/šport), potom jednotný `score = vek / cieľ(horizont)` (`score ≥ 1`, nový zápas `= 3`). Ciele: `<1h: 20s`, `<3h: 40s`, `<12h: 120s`, `≥12h: 240s`. |
| **Ochrana vzdialených (>6 h) vs. blízkych** | Váha `×1` oproti `×6`/`×3` + len 20 % `fair` pruh spôsobuje, že pri nedostatku tempa vzdialené zápasy čakajú desiatky minút až hodiny (`p95 = 1 230 s` aj pri 6,15 req/s; `>4 000 s` pri 1 req/s). | **Pomer `vek / cieľ` prirodzene zabráni vyhladovaniu** (zápas >12 h po 480 s má score 2,0 a predbehne čerstvejší blízky zápas so score 1,2), pričom **75 % far-cap** na posledných 100 výberoch (`pickLog`) bráni tomu, aby vzdialené vytlačili blízke. |
| **Podporované vs. nepodporované športy** | `useful` pruh automaticky preferuje klasifikované zápasy (`due_keys > 0`), ale nemapované športy stále čerpajú `first` (20 %) a `fair` (20 %) pruh + zoznamy! | Nemapované športy vôbec nesťahuje (0 % kapacity). |
| **Opakované neúplné detaily** | Ostávajú s `keys=null` v `first` pruhu (nerozlíšiteľné od nových `[HIST]`). | Neúplnosť sa nekontroluje (`validDetail` overí len prítomnosť `sportEvents`). |
| **Cross-bookmaker overlap** | **Nepoužíva** (`peers` v `plan()` ignorované; `hot = 0`). | **Nepoužíva** pre Niké (na rozdiel od iných kníh cez `detailQueue.js`). |
| **Minimálny cooldown detailu** | `REFRESH_SEC = 60 s` (úspech), `RETRY_SEC = 5 s` (chyba). | `score < 1` (teda 20 s pre <1 h, až 240 s pre >12 h), `5 s` po chybe. |

### 6.3 Korektnosť a ochrany `[KÓD]`

- **Presunuté zápasy (reschedule):** My máme explicitné `schedule_pending` veto, ktoré blokuje export, kým termín nepotvrdí úplný detail so zhodnou identitou (`cdp_source.py:476–498`). Kamarát prepíše `cur.start = ev.start` priamo zo zoznamu (`nike.js:560`) bez identitného veta.
- **Začaté zápasy a suspendácie:** Obe implementácie filtrujú `isLive` a `start <= now` (my s 2 s rezervou), vyžadujú `bettingState === 'RUNNING'` a otvorené/nezamknuté výbery. Kamarát navyše v `parseBets` (`nike.js:225–227`) deteguje špecifický prípad Niké prepočtu (zamknutá bunka dvojtipu s kurzom >1 → zahodí celý 1X2 trh) a vylučuje `minMultiple > 1` (AKU podmienky).
- **Verifikácia výberov a marže:** Kamarát overuje text výberu proti `betParams` (meno tímu + znamienko handicapu `H == betParams, A == -betParams`, `menej ako/viac ako <čiara>`, marža páru `1,00–1,25`, dvojtip `1,98–2,60`, 1X2↔DC konzistencia `0,04` — `nike.js:153–164, 238–256`). Na druhej strane pre tenis/esport používa neoverené `BY_NAME` regexy, zatiaľ čo my vyžadujeme dôkaz z Herného plánu a nepovoľujeme klasifikáciu bez overenej sémantiky.

---

## 7. Zdrojová efektivita, silné a slabé stránky

### 7.1 Meranie zdrojov a hardvérový kontext `[PROD]`

Priame porovnanie celoserverových čísel by bolo zavádzajúce — ide o odlišný hardvér aj odlišné zloženie záťaže:

| Zdroj | `proxmox2` (`Intel i5-8500`, 6 jadier, 32 GiB RAM) | `surebet_miro` (`Apple M4`, 10 jadier, 16 GiB RAM) |
|---|---|---|
| **Chrome pre Niké** | `browser@prematch` (zdieľaný 6 stávkovkami, Niké ~95 % req): **~41 % 1 jadra**, **1 270 MB RSS** (cgroup 1 332 MB) | Dedikovaný `chrome-nike` (port 9304, 10 procesov): **~11,9 % 1 jadra**, **1 297 MB RSS**; memwatch reloaduje kartu pri >1 200 MB každé ~1,5–2 h (`[HIST]` logy) |
| **Node zberač** | `automat@prematch` (6 stávkoviek): **~9,7 % 1 jadra**, **165 MB RSS** | `node src/server.js` (5 stávkoviek + scanner + bettor + web): **~14,5 % 1 jadra**, **783 MB RSS** |
| **Ďalšia pipeline réžia** | `gateway` (~40 % CPU, 1 426 MB) + `scanner` (~98 %, 3 462 MB) + `inspector` (~99 %, 4 092 MB) — zdieľané všetkými stávkovkami; celkový host load 3,6–4,2, **CPU PSI 25,24 % zastavil zber o 21:57:48** | Všetko v jedinom Node procese + 5 Chrome okien (~6,0–6,3 GB RAM spolu, swap 0 MB) |
| **Šírka pásma (Niké)** | Pri 6,05 req/s (21:00–21:57 CET): **243,0 MB/h wire** (**11,4 KB/req**), **4,05 GB/h dekomprimované** (pomer ~17×), interný gzip `217 MB/h`, `ws_rx = 203 KB/h` (`traffic_min`) | **Nemerateľné** (aplikácia nemá byte counters; odhad pri 8,0 req/s rovnakých endpointov ~300–330 MB/h wire `[INFERENCIA]`) |
| **Latencia** | Baseline **181,4 ms** (EMA z p95 pri 6,15 req/s; pri 1–3 req/s p50/p95 ≤50/100 ms `[HIST]`) | Prematch nemeraná (komentár v kóde uvádza ~800 ms cez VPN); live snapshot cyklus **86–130 ms** `[PROD]` |
| **Potvrdené trhy / požiadavka** | Detail: medián **57 vhodných trhov** (`[HIST]`), ~68 natívnych priemer (115,7k / 1 706); prehľad: ~1 stávka/zápas, 0–842 vhodných/stranu | Detail: priemer **~61–79 výberov** (~15–20 klasifikovaných trhov/detail); prehľad: ~1 hlavný trh/zápas (~63 zápasov/stranu pri 1 642/26) |

### 7.2 Silné a slabé stránky oboch implementácií

**`surebet-scanner` (náš):**
- **Silné:** prísne *Collect all, classify few* (30 športov, 115,7k natívnych trhov), 120 s per-market TTL, reschedule veto, truncation-safe sweep s kontrolou konzistencie strán, dôkazová klasifikácia podľa Herného plánu, presný byte/traffic meter, `AdaptiveRate` s latenčnou brzdou a fail-closed STOP na 403/429.
- **Slabé:** (1) **sériová slučka `priorityDetails`** umelo brzdí reálne tempo na ~6,15 req/s pod cieľom 7,95–10/s; (2) **25,8 % požiadaviek minutých na zoznamy** (`date` × 31 menu); (3) sťahovanie detailov aj pre `betCount <= 1` a pravidelné míňanie 20 % `fair`/`first` slotov na neklasifikované športy; (4) tvrdá prioritná priepasť pre zápasy >6 h; (5) chýbajúci LIVE; (6) vysoká CPU náročnosť celého servera (Python pipeline na i5-8500 tripuje 20 % CPU PSI guard).

**`surebettester` (kamarát):**
- **Silné:** 8 paralelných workerov (90 % využitie rps stropu), ultratenké listovanie bez `date=` + multi-`menu=` (**0,43 req/s = 5,3 %** požiadaviek pre 7 dní!), preskakovanie `betCount <= 1`, kontinuálne pomerové plánovanie `age/goal` so 75 % far-capom (žiadne hladovanie >6 h), 1X2↔DC konzistenčná poistka, verifikácia názvov/znamienok výberov a detekcia prepočtu dvojtipu, funkčný bulk LIVE cez `push.nike.sk/snapshot`.
- **Slabé:** (1) **300 s TTL** maskuje reálne starnutie vzdialených kurzov (pri 120 s vypadá >50 % ponuky >3 h); (2) fixný allowlist 8 športov (porušuje *Collect all*); (3) neoverené `BY_NAME` regexy pre tenis/esport; (4) chýba reschedule identitné veto a kontrola neúplnosti detailu (`betCount`); (5) prihlásený Chrome + auto-obnova po 403/429 (riziko pokračovania po odmietnutí) + plaintext prihlasovacie údaje v `settings.json`; (6) nulové meranie bandwidthu a latencie prematch; (7) Chrome RAM leak >1,2 GB vyžadujúci reloady každé 1,5–2 h.

---

## 8. Mechanizmy hodné prevzatia z `surebettester`

| # | Mechanizmus | Ako funguje u kamaráta a rozdiel oproti nám | Dôkaz a očakávaný prínos | Riziká korektnosti, zložitosť a overenie |
|---|---|---|---|---|
| **M1** | **Paralelný pool detailových workerov pod zdieľaným pacerom** | 8 workerov (`nike.js:44, 621–632`) volá `paceWait()` a drží viac `fetch()` naraz, kým náš `priorityDetails` (`nike.mjs:328–341`) robí `await this.detail()` sériovo (preto 6,15 vs. 7,95 req/s). | `[PROD]` 21:56 CET: sériovosť strácala ~1,8 req/s (až ~3 req/s pri strope 10). Očakávaný zisk: **+30–45 % priepustnosti detailov** v rámci už schváleného stropu (4,57 → ~6,5–8,5 detail/s), bez zmeny stropu. | **Riziko:** súbežné `nextPriority()` nesmú vybrať rovnaké `id` (už chránené `pending`/`tried`) a pri 403/429 musia rozbehnuté odpovede zahodiť upload (už existuje `if (this.blocked()) return null`, `nike.mjs:164`). **Zložitosť:** nízka (~30 riadkov). **Overenie:** unit test `test-nike.mjs` s umelou 200 ms latenciou + produkčný test CPU PSI. |
| **M2** | **Zoznamy bez `date=` rozseku + multi-`menu=` dávkovanie** | `boxes/search/portal` bez hodnoty `date` a s viacerými `menu=` naraz (`nike.js:547–552`) prejde 8 športov / 7 dní v **26 stranách/min (0,43 req/s)** namiesto našich **1,59 req/s** (`date` × 31 menu). | `[PROD]` U nás zoznamy berú 25,8 % tempa, u kamaráta 5,3 %. Očakávaný zisk: **úspora ~1,0–1,2 req/s** okamžite presunuteľná do detailov (+20–25 % detailov zadarmo) + pokrytie až 7 dní namiesto 32 h. | **Riziko:** bez `date=` sa mení rozsah `_settle()` mazania — nutnosť overiť, že pri veľkých športoch (futbal >40 strán? kamarát mal 11 strán pre 7 dní!) nenastane `cap` a že prázdny `date` vracia kompletnú ponuku. Pre zachovanie *Collect all* ponechať všetkých 30 menu z `init-data/portal`, ale nízkoobjemové nemapované menu spájať do multi-`menu=` dávok alebo rotovať s nižšou kadenciou. **Zložitosť:** stredná (`nike.mjs` + `cdp_source.py`). **Overenie:** HAR/live test multi-`menu=` a `hasMoreBets:false` na všetkých 30 menu + regresný test `_settle()`. |
| **M3** | **Preskakovanie zbytočného detailu pre `betCount <= 1`** | `nike.js:607` neposiela detail, keď `betCount <= 1`, lebo zoznam už nesie jediný trh. Náš `cdp_source.plan()` plánuje všetko. | `[PROD]` Úspora 100 % detailov stolného tenisu (28–31 záp.) a časti malých športov (~4–8 % zbytočných detailov). | **Riziko:** ak list nevrátil trh so zhodnou `_definition` alebo ak `betCount` nesedí s realitou, zápas by ostal bez klasifikácie. Bezpečný variant: preskakovať iba keď zoznam už potvrdil ≥1 trh a `declared_markets == 1`, plus občasný overovací detail (napr. raz za 15 min) pre detekciu pridaných trhov. **Zložitosť:** nízka. **Overenie:** offline replay + porovnanie `betCount == 1` vs. reálny detail v produkčnom logu. |
| **M4** | **Pomerové skórovanie `age / goal(horizon)` + far-cap** | `score = (now - detail_at) / goal(horizon)` s `pickLog` far-capom 75 % (`nike.js:602–618`) zaručuje, že aj zápasy >6 h dostávajú predvídateľné okná bez toho, aby vytlačili `<1h`/`1–6h`. | `[PROD]` Kamarát dosahuje medián 117 s (3–24 h) a 157 s (>24 h) pri p90 238–266 s; u nás pri 1 req/s mali 6–24 h medián 4 216 s a aj pri 6,15 req/s ostalo `p95 = 1 230 s`. | **Riziko:** pri prísnom 120 s TTL nesmie vzdialená ponuka znížiť čerstvosť `<6 h`, ak celkové tempo nestačí na všetko. Kombinácia: zachovať náš **classification-aware** princíp (`due_keys > 0` má prioritu pred neklasifikovanými športmi!), ale vnútri klasifikovaných zápasov nahradiť hrubé násobky `6/3/1` plynulým pomerovým skóre s pevným podielom pre blízke zápasy (<6 h). **Zložitosť:** stredná. **Overenie:** deterministický `replay-reservations.mjs` na rovnakých epóchach (cieľ: nezhoršiť `<6 h`, radikálne znížiť p95 pre `6–24 h` a `>24 h`). |
| **M5** | **1X2 ↔ dvojtip konzistenčná poistka a detekcia prepočtu** | `threeWayConsistent()` (tolerancia 0,04, `nike.js:159–164, 648–654`) pri miešaní listu a detailu + detekcia zamknutej bunky dvojtipu s kurzom >1 (`nike.js:225–227`) + vylúčenie `minMultiple > 1` (`nike.js:195`). | `[KÓD]` Zabraňuje falošným arbitrážam z časového nesúladu medzi prehľadom a detailom a z prepočítavaných/AKU stávok. | **Riziko:** nízke (fail-closed — podozrivý trh zahodí). Treba overiť v `mapping.py`, či `validationRules.minMultiple > 1` a zamknutá DC bunka už nie sú pokryté. **Zložitosť:** nízka. **Overenie:** jednotkové testy na syntetických a nahratých Niké odpovediach. |
| **M6** | **Verifikácia výberov (názov tímu + znamienko) a rozšírenie overených trhov** | `parseBets` krížovo kontroluje znamienko handicapu a text `menej/viac` proti `betParams` (`nike.js:238–256`) a eviduje 190 neklasifikovaných trhov. Zároveň pokrýva viac volejbalových/hokejových/basketbalových rodín. | `[PROD]` Znižuje riziko tichého prehodenia strán a vysvetľuje časť rozdielu v počte použiteľných výberov (volejbal 8 vs. 2 rodiny, basketbal 22 vs. 17). | **Riziko:** nové rodiny (`ot_h2h`, `ot_totals`, volejbalové body/sety, esport) smú ísť do nášho `mapping.py` **až po formálnom overení Herného plánu** — nikdy nie cez neoverené `BY_NAME` regexy! **Zložitosť:** nízka pre verifikáciu, stredná pre dôkazové pravidlá. **Overenie:** `python -m surebet.ingestion evidence nike` + `check_integration.py nike`. |
| **M7** | **Bulk `push.nike.sk/snapshot` pre budúci LIVE** | Jedna GET požiadavka na šport pre všetky live hlavné trhy (`nike.js:709–782`, 86–130 ms/cyklus `[PROD]`). | `[PROD]` Nulové live detail requesty, pokrytie 88–94 live zápasov každých 15 s. | **Riziko:** neoverená kontinuita/stale sémantika a chýbajúce vedľajšie trhy; do nášho projektu len ako samostatný výskum LIVE adaptéra po súhlase operátora. **Zložitosť:** vysoká (nový LIVE zdroj). |

**Mechanizmy, ktoré výslovne NEPREBERAŤ:**
- **Zvyšovanie TTL na 300 s bez dôkazov o volatilite:** maskuje zastarané kurzy a zvyšuje riziko falošných surebetov. (Ak by sa niekedy zvažoval odstupňovaný TTL pre vzdialené zápasy >6 h, jedine po vlastnom meraní volatility Niké na >10 000 pároch — nie skopírovaním 300 s.)
- **Fixný allowlist 8 športov:** porušuje pravidlo *Collect all, classify few* a skrýva zmeny ponuky.
- **Automatický návrat po 403/429 a prihlásený účet:** v našej produkcii ostáva fail-closed STOP na 403/429 a neprihlásený verejný zber.
- **Blokovanie stránky (`blockPagePolling`) ako priorita:** u nás `traffic_min` dokázal `page_rx = 0,00 MB/h` po otvorení karty — prínos by bol takmer nulový oproti riziku interferencie s Cloudflare.

---

## 9. Prioritizované odporúčania a cieľová architektúra

**Cieľová kombinovaná architektúra:** Zachovať našu čistú viacvrstvovú, auditovateľnú pipeline (`surebet-odds/1`, *Collect all, classify few*, 120 s per-market TTL, reschedule veto, `AdaptiveRate` s latenčnou brzdou a fail-closed STOP), a **doplniť ju o výkonnostné jadro zo `surebettester`** (paralelný detail pool, tenké listovanie bez denného rozseku, preskakovanie 1-trhových detailov a pomerový plánovač s ochranou proti hladovaniu vzdialených zápasov).

### Prioritizovaný plán (P0 → P3)

1. **P0 — Odstrániť sériové úzke hrdlo v `nike.mjs` (`priorityDetails`) + sledovať CPU PSI**
   - Nahradiť sériový `for` loop (`nike.mjs:328–341`) paralelným poolom (`K = min(8, ceil(rate))`) s jedným spoločným `AdaptiveRate.pace()` a atomickým výberom `nextPriority()` (vyradením `pending` ID).
   - **Prečo prvé:** Najmenšia zmena (~30 riadkov), nulové riziko pre dátovú sémantiku, okamžite odblokuje už schválené tempo (z ~6,15 na ~8,5–9,0 req/s) a zvýši detailový výkon o +30–45 %.
   - **Pozor na CPU PSI (`proxmox2`):** Keďže 21:57:48 CET padol `collection-guard` pri **CPU PSI 25,24 %**, vyššie tempo Niké zvýši aj CPU záťaž `browser@prematch` + `gateway` + `inspector`. Paralelne s P0 overiť profil CPU (alebo oddeliť bottleneck v `scanner`/`inspector`, ktoré brali po ~99 % jadra).

2. **P1 — Optimalizovať zoznamy (`boxes/search/portal`) z ~26 % pod ~6 % rozpočtu**
   - Overiť v riadenom teste bez `date=` parametra (a s multi-`menu=` pre nízkoobjemové športy), koľko strán vráti Niké pre všetkých 30 koreňových menu pri horizonte 32 h vs. 168 h.
   - Rozlíšiť kadenciu zoznamov: klasifikované športy každých 60–120 s (zachová svieži `h2h` + rýchle objavovanie), neklasifikované športy každých 5–10 min (zachová *Collect all* bez míňania 25 % rozpočtu).
   - Pridať bezpečné preskakovanie detailu pri `betCount <= 1` (ak list už potvrdil trh) + pravidelný kontrolný refresh.
   - **Očakávaný dopad:** uvoľní ~1,1–1,3 req/s do detailov + zníži réžiu Chrome/gateway bez zmeny celkového tempa voči Niké.

3. **P2 — Zlepšiť plánovanie vzdialených zápasov (>6 h) a bezpečnostné poistky**
   - V `nike.mjs` + `cdp_source.py` otestovať v offline `replay-reservations.mjs` prechod na pomerové skórovanie `age / goal(horizon)` (len pre klasifikované zápasy; nemapované do nižšieho `fair` rozpočtu) s rezervou pre `<6 h`.
   - Overiť a doplniť do `mapping.py`: vylúčenie `validationRules.minMultiple > 1`, detekciu zamknutej DC bunky s kurzom >1 a 1X2↔DC krížovú kontrolu pri miešaní listu a detailu.
   - Zvážiť (až po P0+P1): ak ostane 120 s TTL pre 1 600+ zápasov fyzicky nedosiahnuteľné (matematický strop `1 600 / 120 = 13,3 detail/s > 10 req/s`), jedinou korektnou cestou k vyššiemu pokrytiu vzdialených zápasov je **cross-bookmaker overlap prioritizácia** (detailovať častejšie zápasy, ktoré reálne existujú aj na Fortune/Synottipe/Tipsporte — po overení dôveryhodného párovania v bráne) alebo dôkazovo podložená analýza volatility pre horizont >6 h.

4. **P3 — Rozšírenie klasifikácie (dôkazovo) a výhľad na LIVE**
   - Spracovať Herný plán pre najhodnotnejšie chýbajúce rodiny, ktoré kamarát už úspešne používa: hokej `ot_h2h`/`ot_totals`, volejbalové sety/body, basketbal `rt_h2h`/`rt_dnb`/`q4`.
   - Samostatne vyhodnotiť `push.nike.sk/snapshot` ako nízkonákladový kandidát pre budúci Niké LIVE zdroj.

---

## 10. Zostávajúce neistoty a limity merania

1. **Presné percento čerstvosti `<120 s` u kamaráta (`3–24 h` a `>24 h`):** `/api/status` exportuje len `med` a `p90` veku detailu per horizont; `data/nike-odds.json` bol starý (28. 11.). Podiely pod 120 s sú preto odvodené z mediánov a `p90` (`[INFERENCIA]`), nie spočítané per trh.
2. **Presný horizontový rozpad našej ponuky pri 6,15 req/s (21:57 CET):** Zber na `proxmox2` zastavil `collection-guard` o 21:57:48 CET (tesne pred odberom živého snapshotu z brány), takže z 21:57 CET máme celkové metriky (`p50 = 83 s`, `p95 = 1 230 s`, `expired = 34,0 %`, `47 624 quotes`), zatiaľ čo detailný rozpad po horizontoch `<1h / 1–6h / 6–24h / >24h` pochádza z teplého archívneho merania pri 0,91 req/s (`[HIST]`).
3. **Šírka pásma a prematch latencia v `surebettester`:** Aplikácia nemeria wire bajty ani prematch HTTP latenciu; na read-only SSH chýba `nettop`/`ss` profilovanie.
4. **Pôvod historických čísel „12 460 trhov @ 2,948 req/s“ a „96,6 % / 89,5 % / 5,6 % / 9,3 %“:** V lokálnom dôkazovom priečinku `nike-prematch-freshness-20261204` neboli nájdené — pravdepodobne pochádzajú z iného meracieho okna alebo skriptu mimo tohto archívu.
5. **Reálny dopad na arbitrážny výnos (overlap):** Ani jeden systém nevyužíva pre Niké cross-bookmaker overlap signál a v našom poslednom zohriatom okne nebol zachytený verifikovaný peer feed, takže nie je empiricky doložené, koľko reálnych surebetov pochádza z horizontu >6 h.
6. **Právne a limitné hranice Niké:** E-mailové oprávnenie na 3–10 req/s nebolo predmetom auditu; ostáva otvorené právne riziko §13.3 bod 5 Herného plánu (kombinácia vrátenia vkladu a istej výhry).
7. **Príčina CPU PSI špičky 25,24 % na `proxmox2` (21:57:48 CET):** Vyžaduje samostatné prešetrenie záťaže `scanner`/`inspector` (oba ~98–99 % 1 jadra) pred zvyšovaním priepustnosti Niké na 8–10 req/s.
