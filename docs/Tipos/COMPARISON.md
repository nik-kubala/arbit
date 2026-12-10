# Porovnávací audit integrácie Tipos: `surebet-scanner` vs. `surebettester`

Dátum auditu: 4. 12. 2026 · Režim: výhradne read-only (bez zmien kódu, bez požiadaviek na Tipos, `ACCESS-STOP` zachovaný)

**Značenie dôkazov:** **OVERENÉ** = priamo z nasadeného kódu, produkčných DB/logov alebo zachovaných záznamov; **ODHAD** = aritmeticky odvodené z overených meraní a kódu; **HYPOTÉZA** = nepotvrdené predpoklady vyžadujúce dodatočné overenie.

---

## 1. Executive summary (Zhrnutie)

**Hlavný verdikt:** Náš natívny Python adaptér (`surebet/bookmakers/tipos/`, nasadený release `6c70d5184ddc`) je architektonicky, dátovo aj prevádzkovo vyspelejší než kamarátov prehliadačový kolektor (`surebettester`, `src/providers/browser/tipos.js`), ale kamarátov systém ukazuje **dve zásadné praktické zistenia**:

1. **Čerstvosť vs. rozsah:** Kamarát dosahuje reálnu čerstvosť hlavných PRE-MATCH trhov **1–7 s** (cyklus **5,54 s p50** pre 7 športov a 1 807–1 882 zápasov, 4. 12. 2026) oproti našim **52–74 s** (cyklus 180 s, 17.–30. 11. 2026). Nie je to spôsobené lepším endpointom ani kompresiou — oba projekty volajú ten istý WCF endpoint `GetWebStandardEvents` — ale tým, že kamarát posiela iba **10–14 vybraných `GameIds` (~13,3 % výberov, ~30,1 % trhov)** v **1 požiadavke na šport (`Top: 5000`)** v nepretržitej slučke.
2. **Príčina incidentu 30. 11. 2026:** V presnom čase, keď náš produkčný server `proxmox2` (`77.234.240.248`) dostával od 12:28 CET presmerovanie `HTTP 302 → offline.etipos.sk`, kamarátov kolektor na macOS (`surebet_miro`) spracoval **8 649 pollov** (30. 11.) a medzi 18:26–18:41 UTC aktívne komunikoval s `tipkurz.etipos.sk` — napriek tomu, že generuje **6,5–11× viac HTTP požiadaviek za hodinu** než náš zberač (~5 000–8 400 req/h vs. našich 774 req/h). To silne podporuje **hypotézu IP/sieťovej brány na datacenter IP**, nie celoplošnú údržbu ani jednoduchý limit počtu požiadaviek.

**Čo odporúčame prevziať a čo NIE:**
- **Prevziať (pri zachovaní `Collect all, classify few` a fail-closed):** (1) krížovú detekciu oneskoreného sesterského feedu Tipos ↔ Synottip (`staleSister`), (2) kontrolu koherencie a monotónnosti rebríka (`dropIncoherent` / `dropLadderBreaks` / periodický `market audit`), (3) dvojvrstvový PRE-MATCH refresh (rýchly okruh kľúčových `GameIds` + pomalý plný katalogizačný prechod s per-market `confirmed_at` ako pri Fortune), (4) bezpečné zväčšenie stránky `PAGE` (100 → 200–300 s overením `UnpaginatedEventCount`), (5) upozornenie na výpadok zdroja po 10 min.
- **Neprevziať:** prehliadačový zber (1,36 GB RAM len pre `chrome-tipos` + 17 vynútených reloadov za 5,5 h), `Top: 5000` bez paginácie, 30 % „safety net“ vypínajúci filter pozastavených kurzov, tiché recyklovanie 5-minútovej cache pri chybe, ani odstraňovanie `redirects=False` / `ACCESS-STOP`.

---

## 2. Porovnanie architektúry

```mermaid
flowchart LR
  subgraph OUR["surebet-scanner (proxmox2, release 6c70d5184ddc)"]
    O1["Native Python PoliteHTTP<br/>redirects=False + ACCESS-STOP"] -->|POST JSON / base64 protobuf| O2["TiposAdapter<br/>31 športov, PAGE=100, všetky GameIds"]
    O3["SignalR livehub WS<br/>(vypnuté: TIPOS_LIVE_SEC=0)"] -.-> O2
    O2 -->|BatchBuilder + confirmed_at + max_age| O4["/odds/v1 export :8772<br/>(momentálne STOPnuté)"]
    O4 --> O5["Inspector + Scanner<br/>OddsStore + bridge + arbitrage"]
  end

  subgraph FR["surebettester (surebet_miro, Darwin arm64)"]
    F1["Dedicated Chrome :9306<br/>(prihlásená karta, 1,36 GB RAM)"] -->|page.evaluate fetch| F2["browser/tipos.js<br/>7 športov, Top=5000, 10–14 GameIds"]
    F2 -->|každý šport + redundantný LIVE call| F3["browser/index.js paced()<br/>everySec=0, waitForBooks=false"]
    F3 -->|Date.now pri parse + 5 min fallback cache| F4["scanner.js (5s) + liveLoop (15s)<br/>arb.js + auto-bettor"]
  end
```

| Dimenzia | `surebet-scanner` (náš, nasadený `6c70d5184ddc`) | `surebettester` (kamarát, `surebet_miro`) |
|---|---|---|
| **Stav 4. 12. 2026** | **STOPnutý (`inactive/dead` od 1. 12. 18:06 CET)**, aktívny `/var/lib/surebet-server/tipos/ACCESS-STOP` (OVERENÉ) | **Aktívne beží**, 1 807–1 882 zápasov, ~78 103 kurzov, 14 769 pollov dňa 4. 12. (OVERENÉ) |
| **Prostredie nasadenia** | Linux server `proxmox2` (datacenter IP `77.234.240.248`), systemd jednotka `surebet-server-tipos.service` | macOS `Darwin 27.0.0 arm64` (`/Users/richdotcom/surebet/surebettester`), lokálny Mac s desktop Chrome |
| **Akvizičný transport** | Priamy Python (`requests` cez `PoliteHTTP`), žiadny prehliadač, žiadne cookies, žiadny login (`adapter.py:677-697`) | `page.evaluate(fetch(...))` v prihlásenom debug Chrome okne na porte `9306` (`tipos.js:232-250`) |
| **Kódová základňa (overenie parity)** | Nasadený release `6c70d5184ddc` na `proxmox2` má identické SHA-256 všetkých `.py` súborov ako worktree `/tmp/surebet-production-recovery-20261201`. **Pozor:** lokálny `HEAD` (`feat/tipsport-dashboard` @ `72cdd8e`) natívny adaptér neobsahuje (len legacy CDP). | Nasadené `tipos.js`, `platformMarkets.js`, `browser/index.js` na `surebet_miro` majú identické SHA-256 ako lokálny archív `assets/surebettester/` (mierne sa líši len `scanner.js`). |
| **Filozofia dát** | **Collect all, classify few** — všetky športy/trhy do kontraktu `surebet-odds/1`, `Semantics` len s dôkazom z herného plánu (`mapping.py`) | **Collect only mapped** — 7 napevno zadaných športov a 10–14 `GameIds`, zvyšok sa nepýta ani neukladá |
| **LIVE architektúra** | `GetLiveEventsWL` + SignalR 2 `livehub` WS (plné detaily 11–119 trhov/zápas), v produkcii vypnuté (`TIPOS_LIVE_SEC=0`) | `GetLIPEvtsDsk` JSON snapshot (len hlavný trh 1X2/12 cez `mainOdds`), bez SignalR; v produkcii aktívne (`liveSeconds: 15`) |
| **Integrácia so skenerom** | Oddelený producent na `127.0.0.1:8772/odds/v1`, stavový `OddsStore` v Inspectore a Scanneri | In-process pamäť (`scanner.state.events`) zdieľaná s HTTP serverom `:8080` a auto-bettorom |

---

## 3. Porovnanie endpointov

Oba projekty cielia na rovnakú WCF/ASP.NET platformu `https://tipkurz.etipos.sk/WebServices` a oba posielajú `Accept: application/json, text/plain, */*` (bez toho server vracia XML).

| Účel | `surebet-scanner` (`api.py:19-28`) | `surebettester` (`tipos.js:255-305`) | Rozdiel a dopad |
|---|---|---|---|
| **Inicializácia relácie** | `POST /ApiSession/SportsBettingSessionService.svc/GetLiveInitData`<br/>`{Version:"SK-I", LanguageID:17, AppType:1\|0, CanGetRightBanner:false, RecaptchaResponse:null}` | Rovnaký endpoint a telo, vždy len `AppType: 1` (`tipos.js:255-256`) | My rozlišujeme `AppType=1` (PREMATCH) a `AppType=0` (LIVE); kamarát používa token z `AppType=1` aj pre LIVE. Obnova: u nás raz pri `Result 0/3` (`api.py:197`), u kamaráta raz pri `Result !== 1` (`tipos.js:268`). |
| **Objavovanie športov** | `POST /Api/SportsBettingService.svc/GetWebStandardCategories` `{}` (každý cyklus, 31–32 reálnych športov, filtruje `IsVirtual`) | **Nevyužíva sa** — hardcoded 7 športov v `SPORTS` (`tipos.js:31-40`: 28, 31, 2, 5, 54, 41, 43) | Naša cesta automaticky zachytí nové športy aj deklarované počty; kamarát má nulový overhead katalógu (~24 KB), ale fixný zoznam 7 športov. |
| **Objavovanie typov trhov (`GameIds`)** | Sonda `GetWebStandardEvents` s `Top: 1` bez `GameIds` raz za beh na šport → `AvailableGames` + hlavné typy, zjednotenie naprieč športami (`adapter.py:184-192`, `api.py:139-149`) | **Nevyužíva sa** — statická mapa `GAME_IDS` (`platformMarkets.js:26-33`: 5–14 ID na šport; `tabletennis` chýba úplne) | Zásadný zdroj rozdielu veľkosti odpovede aj pokrytia. U kamaráta absencia `tabletennis` v `GAME_IDS` znamená len hlavný trh (7,1 % trhov). |
| **PRE-MATCH ponuka (bulk)** | `POST /Api/SportsBettingService.svc/GetWebStandardEvents`<br/>`{CategoryID, Top:100, Skip, IncludeLiveCategories:false, GameIds:[všetky]}` (stránkované, `adapter.py:216-245`) | Ten istý endpoint:<br/>`{LanguageID:17, CategoryID, Top:5000, IncludeLiveCategories:true, GameIds:[10–14]}` bez `Skip` (`tipos.js:283-284`) | **Zoznam = detail:** na Tipose `GetWebStandardEvents` vracia celú požadovanú ponuku zápasu bez samostatných detail requestov. Kamarátov `Top: 5000` šetrí počet requestov, ale nemá pagináciu ani kontrolu orezania (`UnpaginatedEventCount` ignoruje). |
| **Detail jedného zápasu** | `POST /Api/SportsBettingService.svc/GetWebStandardEventExt` `{EventID, UseLongPolling:false, TimeStamp:0}` — len na `refresh()` pred upozornením | **Nevyužíva sa** (pred stávkou auto-bettor otvára stránku zápasu v Chrome) | Žiadny prínos pre hromadný zber; `GetWebStandardEventExt` podporuje `TimeStamp/NoChange`, ale len pre 1 zápas. |
| **LIVE zoznam** | `POST /Api/webapi/GetLiveEventsWL` + hlavička `Verify: sport <LIVE token>`, `{ActualEvents:true, UseLongPolling:true, TimeStamp:0}` (JSON, 82–107 KB; v produkcii vypnuté) | `POST /Api/SportsBettingService.svc/GetLIPEvtsDsk` `{ActualEvents:true, LanguageID:17, UseLongPolling:false, TimeStamp:0}` (JSON, 1 call všetky športy, 26–108 ms p50–p95) | **Jediný endpoint, ktorý kamarát používa a my nie:** `GetLIPEvtsDsk` beží bez `Verify` hlavičky a vracia JSON pre všetky LIVE športy (38 ms p50 na 82–159 zápasov). Oba endpointy ale nesú len hlavné/zoznamové trhy; na plné LIVE detaily je nutný náš SignalR. |
| **LIVE inkrement / streaming** | SignalR 2 `livehub` (`GET /Api/signalr/negotiate`, `wss://…/Api/signalr/connect`, `subscribeToEventDetail`) — plný zápas 11–119 trhov (`signalr.py`, `adapter.py`) | **Žiadny** — len plný snapshot `GetLIPEvtsDsk` | Naša SignalR vrstva je výrazne bohatšia (11–119 trhov vs. 1 hlavný trh u kamaráta). |
| **Zápasov / trhov na požiadavku** | PRE-MATCH: max 100 zápasov / ~2 470–4 941 trhov (futbal) na stránku; 100 % ponuky v ~37–70 req/cyklus | PRE-MATCH: 45–862 zápasov / až ~23 600 trhov (futbal) v 1 req/šport; 7 prematch req/kolo (+ **7 redundantných LIVE req** — pozri nižšie) | Kamarát potvrdí celý futbal (862 zápasov, 23,6 tis. trhov z 10 typov) v 1 požiadavke; za cenu straty ~81 % futbalových trhov a nulovej kontroly úplnosti. |

### Overená anomália v kamarátovom kóde: 7× redundantné `GetLIPEvtsDsk` v PRE-MATCH kole

Pri čítaní `assets/surebettester/src/providers/browser/index.js:187-192` a `tipos.js:275-296` (identické na nasadenom `surebet_miro`) sa odhalila výrazná neefektivita:
- `collectAll()` volá `mod.collect(s, [sk])` **osobitne pre každý šport** (`queue.shift()` → 7 volaní pre 7 podporovaných športov Tiposu).
- Vnútri `tipos.collect()` však na konci **každého** volania beží `if (settings.tiposLive !== false) call(..., 'GetLIPEvtsDsk', ...)` (`tipos.js:289-295`).
- Výsledok: každé PRE-MATCH kolo (trvajúce ~5,5 s) zavolá `GetLIPEvtsDsk` **7-krát navyše**, hoci `scanner.js:243` v hlavnom skene nastavuje `includeLive: false` (LIVE udalosti z hlavného skenu ignoruje) a `livePollOnce()` volá `collectLive()` samostatne!

---

## 4. Porovnanie tempa požiadaviek a konfigurácie

| Parameter | `surebet-scanner` (nasadené na `proxmox2`) | `surebettester` (nasadené na `surebet_miro`) |
|---|---|---|
| **Konfiguračné súbory** | `/etc/surebet-server/tipos.env`, `surebet/config.py:155-175`, `/var/lib/surebet-server/tipos/native_rate.json`, drop-in `97-bandwidth-release.conf` | `/Users/richdotcom/surebet/surebettester/data/settings.json`, `src/config.js:33-43, 98`, `src/providers/browser/tipos.js:277, 287` |
| **Nasadené hodnoty** | `BOOKMAKERS=tipos`, `TIPOS_LIVE_SEC=0`, `TIPOS_CYCLE_SEC=180` (default), `TIPOS_MIN_INTERVAL=1.0` (default), `SUREBET_NATIVE_STOP_FILE=/var/lib/surebet-server/tipos/ACCESS-STOP` | `pollSeconds: 5`, `waitForBooks: false`, `maxOddsAgeSec: 300`, `liveSeconds: 15`, `liveMaxAgeSec: 20`, `liveConfirmPolls: 2`, `bookmakers.tipos.everySec`: **nenastavené (0)**, `tiposTop`: default `5000`, `sportsParallel`: default `1` |
| **Počiatočné tempo** | `1,0 req/s` (`min_interval = 1.0 s`, `native_rate.json`: `initial_rps: 1.0`) | Žiadny RPS strop; iba fixný `await sleep(400)` po každom `GetWebStandardEvents` (`tipos.js:287`) |
| **Riadenie tempa** | **Adaptívne (iba brzda bez explicitného envelope)** — `AdaptiveRate` (`transport/rate.py`): bez `TIPOS_ADAPTIVE_CEILING_RPS` nerastie nad `1,0 req/s`, ale pri latencii (>1,8× baseline `389 ms`) alebo chybe spomalí o −25 % (`1.0 → 0.75` zaznamenané v `native_rate.json` 30. 11.) a zotavuje sa späť k `1.0` | **Pevné / bez adaptivity** — s `waitForBooks: false` a `everySec=0` (`browser/index.js:63-75`) štartuje nové kolo hneď po dokončení predchádzajúceho pri najbližšom `pollOnce()` tiku (každých ~5,1 s) |
| **Technické maximum / strop** | `hard_max_rps: 1.0`, `adaptive_ceiling_rps: 1.0`, `max_in_flight: 1` (prísne sériové) | Teoreticky limitované iba `7 × 400 ms` + sieťovou latenciou (~5,5–6,0 s/kolo) → **~2,3–2,5 req/s** prematch+redundantný live; žiadny hard cap |
| **Autorizovaný rozpočet** | Nie je zmluvne dohodnutý (verejné čítanie, interný strop 1 req/s, `robots.txt: Disallow: /`) | Nedokumentovaný |
| **Skutočne namerané tempo** | **0,215 req/s = 774 req/h** (OVERENÉ: produkcia `proxmox2`, 28.–30. 11. 2026, 40 h beh, 30 943 požiadaviek: 30 108 `events` + 805 `categories` + 1 `session`; `research-offline.md` §2) | **~1,4–2,3 req/s ≈ 5 000–8 400 req/h** PRE-MATCH (ODHAD z overených runtime dát 4. 12.: 14 769 pollov/deň ≈ 1 poll/5,1 s, trvanie kola p50 = 5,54 s, 14 req/kolo = 7× `GetWebStandardEvents` + 7× redundantný `GetLIPEvtsDsk`) + LIVE slučka **~47–240 req/h** (logovaný gap p50 = 77 s, min 18,2 s, `liveSeconds: 15`) |
| **Súbežnosť & bursty** | `max_in_flight=1` (nulový burst) | Prematch sériovo (`sportsParallel=1`), ale súbežne s nezávislým `liveLoop` → max 2 in-flight requesty naraz |
| **Backoff & ochrany** | Exponenciálna pauza po 5 zlyhaniach `min(300, 5·2^(n-5))·jitter`; 429/503 `Retry-After` alebo `30·2^(hits-1)` max 900 s; **trvalý `ACCESS-STOP`** na 3xx/401/403/407/429 | **Žiadny HTTP backoff, žiadny `Retry-After`, žiadny `ACCESS-STOP`**; iba CDP freeze recovery (60 s → zavretie tabov → reštart Chrome) |

**Vyžaduje kamarátova architektúra menej požiadaviek pre ekvivalentné pokrytie?**
- **Za hodinu dnes NIE:** kamarát posiela **6,5–11× viac požiadaviek/h** než my, pretože beží bez `everySec` podlažia každých ~6–10 s a kvôli chybe v `tipos.collect()` posiela 7 redundantných LIVE požiadaviek v každom PRE-MATCH kole.
- **Na jeden prechod ÁNO (s podmienkou):** pre rovnakých 7 športov urobí 1 požiadavku na šport (`Top: 5000`) namiesto našich ~30–40 stránok (`PAGE=100`). Na ekvivalentné **úplné** pokrytie (31 športov, všetky `GameIds`, ~40 MB) by však `Top: 5000` narazil na obrie odpovede (>15–25 MB pre futbal bez paginácie a bez detekcie orezania).

---

## 5. Porovnanie pokrytia ponuky a čerstvosti

### 5.1 Pokrytie ponuky (účtujúc odlišný čas zberu a zloženie ponuky)

| Metrika | `surebet-scanner` (historická produkcia / overenie) | `surebettester` (živý stav 4. 12. 2026 21:01 UTC) |
|---|---|---|
| **Športy v zbere** | **28–31 športov** z katalógu (`Tipos.sqlite` 30. 11.: 28 športov; živý beh 17. 11.: 31/31 športov); 7 mapovaných do arbitráže + zvyšok zozbieraný s `sport=None` (`Collect all`) | **7 športov** napevno (`football`, `hockey`, `tennis`, `basketball`, `handball`, `volleyball`, `tabletennis`; `esports` vypnuté lebo Tipos má len e-futbal 164) |
| **Súťaže** | Všetky zo stromu `GetWebStandardCategories` / `EventTree` vrátane `competition_id` | Všetky v rámci vrátených zápasov ako text `region / league` (`tipos.js:141`), bez ID ligy |
| **Zápasy (PRE-MATCH)** | 17. 11. živý beh: **1 839/1 839** (`UnpaginatedEventCount`); 30. 11. `p0–p3`: **1 510–1 525 complete** (+2–3 partial); 30. 11. `Tipos.sqlite`: 1 763 unikátnych zápasov | 4. 12. `/api/coverage`: **1 758** (futbal 862, basketbal 379, hokej 196, volejbal 151, hádzaná 69, tenis 56, stolný tenis 45); spolu s LIVE **1 807–1 882** (iné dátumy/kalendár — vyšší počet sám osebe nedokazuje lepšie pokrytie) |
| **LIVE zápasy** | 0 v produkcii (`TIPOS_LIVE_SEC=0`); v teste 17. 11. **66/67 s plným SignalR detailom** (1 819/1 819 trhov) | **82–159** živých zápasov (4. 12. 20:00–21:00 UTC), ale **len hlavný trh 1X2/12** (`mainOdds`) |
| **Natívne trhy a výbery** | 17. 11. živý beh: **134 964 / 134 968 trhov (342 typov)**, **579 413 výberov** | 4. 12. `/api/coverage`: **78 103 kurzov** v 26 interných kľúčoch (z ~10–14 `GameIds`/šport; ostatné natívne typy sa vôbec nežiadajú) |
| **Klasifikácia & trhy do výpočtu** | **154 evidovaných pravidiel `RULES`** v 7 športoch (`mapping.py`); na 155 fixture zápasoch 17. 11.: **6 014 / 10 764 trhov (55,9 %)** klasifikovaných s dôkazom (vrátane 2. polčasu, 2./3. tretiny, 2.–4. štvrtiny, európskeho handicapu, intervalov, marginov, combo trhov, hráčskych gemov) | **~26 kľúčov** v `platformMarkets.js:60-153` (h2h/dc, dnb, totals, spreads, btts, 1h_*, p1_*, q1_*, ot_*, set1_*, home/away totals, tennis games, volleyball sets/points). Chýba 2. polčas, 2./3. tretina, 2.–4. štvrtina, európsky handicap, combo/margin/range aj **všetky doplnkové trhy stolného tenisu** (`GAME_IDS` nemá kľúč `tabletennis`!). |
| **Offline porovnanie na rovnakých 155 zápasoch** (`surebet/bookmakers/tipos/fixtures/events_*.json.gz`) | Zozbieraných **10 764 trhov / 50 459 výberov**; klasifikovaných **6 014 trhov (55,9 %)** | Kamarátove `GAME_IDS` pokrývajú iba **3 241 trhov (30,1 %)** a **6 689 výberov (13,3 %)**! Futbal: iba 18,7 % trhov / **5,5 % výberov**; stolný tenis: iba **7,1 % trhov**. |
| **Úplnosť paginácie / chýbajúce segmenty** | Overuje `UnpaginatedEventCount`, deteguje ignorovanie `skip` (`adapter.py:237`), pri zmene počtu blokuje mazanie; hlási `declared` vs `collected` a `gaps` | **Bez kontroly úplnosti.** Ak počet zápasov športu prekročí `Top: 5000` (alebo server limituje `Top` potichu nižšie), zvyšok ponuky zmizne bez varovania. Chýba 21–24 menších športov (šípky, snooker, baseball, squash…). |

### 5.2 Čerstvosť a architektúra obnovy

| Metrika čerstvosti | `surebet-scanner` (historické dáta 17. a 30. 11. 2026) | `surebettester` (živé dáta 4. 12. 2026 20:04–21:01 UTC) |
|---|---|---|
| **Vek potvrdenia p50 / p90 / p95 / p99** | 30. 11. okno `p0` (11:34–11:44 CET, 1 525 zápasov): **p50 = 73,0 s, p95 = 73,6 s, expired = 0,0 %** (`p0-old-Aonly.json`). 17. 11. živý beh: **medián 51,7 s**. *p90 a p99 sa pre Tipos nezachovali.* | Logované `age` pri skene (50 vzoriek, 56,7 min): **p50 = 1 s, p90 = 1 s, p95 = 1 s, max = 2 s**. Priamy odber `/api/odds?q=real` (438 kurzov v 10 futbalových zápasoch): všetky **7 s** (`min=7 s, max=7 s`). *Pri zlyhaní športu (napr. memwatch reload) sa recykluje stará cache až do 300 s.* |
| **Dĺžka úplného cyklu** | **43–74 s** na stiahnutie všetkých 28–31 športov; nový cyklus štartuje raz za **`TIPOS_CYCLE_SEC = 180 s`** | **p50 = 5,54 s, p90 = 5,92 s, p95 = 6,08 s, max = 6,27 s** pre 7 športov; nové kolo štartuje **ihneď** po dokončení (`waitForBooks: false`, `everySec = 0`) |
| **Čerstvosť podľa času do výkopu / prioritizácia** | **Žiadna prioritizácia** — všetky zápasy idú v jednom rovnomernom 180 s prechode | **Žiadna prioritizácia** — všetky zápasy v športe idú v jednej `Top: 5000` odpovedi |
| **Hlavné vs. detail-only trhy** | Rovnaká čerstvosť (všetky trhy prichádzajú spolu v jednom 180 s prechode) | Iba 10–14 kľúčových `GameIds` má čerstvosť ~1–10 s; zvyšných ~70 % trhov sa nezbiera vôbec |
| **TTL a expirácia** | `prematch_max_age = 2 × TIPOS_CYCLE_SEC = 360 s` (jeden zmeškaný cyklus = tvrdá expirácia v `OddsStore` aj `bridge.py`; `live_max_age = 12 s`) | Globálny `maxOddsAgeSec = 300 s` v `arb.js` (default 180 s v kóde, 300 s v `settings.json`), `liveMaxAgeSec = 20 s` + `liveConfirmPolls = 2`. Pri chybe čítania športu recykluje starú cache do **5 min (300 s)** (`browser/index.js:198-202`). |

**Skutočná čerstvosť vs. predĺžené TTL:** Kamarátov systém má pre svojich 7 športov a 10–14 trhov **skutočne 7–10× lepšiu čerstvosť** (~1–10 s oproti našim ~52–74 s), nie iba dlhšie TTL — dosahuje to menším záberom (`13,3 %` výberov) v 1 requeste/šport a nepretržitým cyklovaním. Jeho TTL (300 s) je dokonca kratšie než naše (360 s), ale pri výpadkoch tabu ho maskuje 5-minútová cache reuse.

---

## 6. Prevádzková spoľahlivosť a riešenie prístupu

| Aspekt | `surebet-scanner` (nasadené `6c70d5184ddc`) | `surebettester` (nasadené `surebet_miro`) |
|---|---|---|
| **Presmerovania (3xx)** | `PoliteHTTP(..., redirects=False)` (`adapter.py:685`): **akékoľvek 3xx na API = brána prístupu → `blocked` + `ACCESS-STOP`** (`http.py:497-500`) | `fetch()` v prehliadači predvolene **ticho nasleduje 302** (`redirect: "follow"`), výsledkom je len generická chyba `non-JSON response` bez zastavenia (`tipos.js:242-248`) |
| **Údržba / offline stránka** | Diagnostika tela cez `body_hint` (`http.py:70-97`: content-type, redirect hops, `<title>`, začiatok tela); 302 → `offline.etipos.sk` okamžite zastaví zber | Žiadna detekcia údržby ani 302; pokračuje v slučke a po 10 min pošle Telegram alert „no odds read“ |
| **401 / 403 / 407 / CF challenge** | Fail-closed `blocked`, zastaví všetky vlákna a zapíše trvalý `ACCESS-STOP` (`http.py:285-310, 500-516`) | Iba string `HTTP 403` → výnimka → opakuje každých ~5–10 s bez zastavenia |
| **429 / 503 / Retry-After** | Rešpektuje `Retry-After` (sekundy aj HTTP dátum); pri `SUREBET_NATIVE_STOP_FILE` je 429 tiež trvalý `ACCESS-STOP`; inak pauza `30·2^(n-1)` max 900 s | **Ignoruje 429 aj `Retry-After`**, žiadny backoff |
| **Expirácia relácie / login** | Anonymný token z `GetLiveInitData`, žiadne cookies ani login; pri `Result 0/3` 1× obnova tokenu (`api.py:197`) | Prihlásená relácia (kvôli auto-bettingu). Trpí reálnymi odhláseniami: `daily login time limit` alerty, `logout-rg` (zodpovedné hranie) redirect slučky (`chrome.js:143-167`), stale balance header. Má auto-login (`auto login: tipos logged in` 2× za 5,5 h dňa 4. 12.) a auto-dismiss dialógov (`guardDialogs`). |
| **Zamrznuté karty / timeouty** | Natívne HTTP timeouty (30 s prematch, 10 s live), žiadny prehliadač = žiadne zamrznuté karty | Prepracované ošetrenie CDP timeoutov (60 s): `recoverFrozen` swapne tab (`browser/index.js:98-110`), `noteFreeze` po 60 s striedavo zatvára všetky taby a reštartuje Chrome okno (`browser/index.js:118-145`) + `memwatch` pri >1 200 MB reloaduje scan tab (**17× za 5,5 h** 4. 12. → 4× `Execution context was destroyed`, 1× `Failed to fetch`). |
| **Alerting pri výpadku** | Stav v `ingest_status.json` / Inspectore; **chýba automatický Telegram alert na dlhý výpadok** | **Telegram alert po 10 min bez dát** (`DOWN_ALERT_MS`), opakovanie každú hodinu + recovery správa (`browser/index.js:148-172`). |
| **Perzistentný stop & obnova** | `/var/lib/surebet-server/tipos/ACCESS-STOP` prežije reštart; maže len človek po overení legálneho prístupu | Žiadny perzistentný stop súbor; reštart vždy obnoví polling |

### Dôkazy k nášmu incidentu z 30. 11. 2026 vs. prevádzka kamaráta

| Pozorovanie | Status dôkazu | Zdroj |
|---|---|---|
| `proxmox2` bežal 40 h bez jedinej `invalid_json` (28. 11. 20:13 → 30. 11. 12:28 CET); o 12:28:44 začali 302 presmerovania | **OVERENÉ** | `journalctl -u surebet-server-tipos.service`, `VERIFICATION.md:159-165` |
| `body_hint` po diagnostickom nasadení `b0a07ea`/`072c9a4` zaznamenal reťazec `302 302 → blog.etipos.sk/odstavka-pracujeme-na-vylepseniach/` (141 KB HTML) a 4 schválené GETy (16:44 a 19:04 GMT) potvrdili `tipkurz.etipos.sk/` aj `tipkurzm.etipos.sk/` → `302 https://offline.etipos.sk`, zatiaľ čo `moj.etipos.sk` vrátil `200` | **OVERENÉ** | `VERIFICATION.md:165-167`, `tipos-fortuna-20261130/tipos-consented-gets/h1..h4` |
| O 20:21:37 CET 30. 11. release `ba4c5a230d56` zapísal `/var/lib/surebet-server/tipos/ACCESS-STOP` (`HTTP 302 presmerovanie -> offline.etipos.sk`) a zastavil zber (1. 12. po štarte 0 požiadaviek na Tipos) | **OVERENÉ** | `proxmox2:/var/lib/surebet-server/tipos/ACCESS-STOP`, `ingest_status.json`, `journalctl` |
| **V ten istý deň (30. 11.) kamarátov Mac zaznamenal 8 649 Tipos pollov** (6 902 012 event-čítaní) a v čase 18:26–18:41 UTC aktívne čítal a skúšal podávať stávky na `tipkurz.etipos.sk` | **OVERENÉ** | `surebet_miro: data/surebet.db` (`book_cov`), `data/telegram-sent.log` |
| Kamarátov Tipos mal na druhý deň (1. 12. 01:18–06:19 UTC) vlastný **310+ minútový výpadok** (`no odds read for 310 min ... Last error: no matches read`) | **OVERENÉ** | `surebet_miro: data/telegram-sent.log` |
| Presný spúšťač zaradenia našej IP (`77.234.240.248`) do brány (datacenter ASN vs. 24/7 anonymný vzor bez cookies vs. 644 MB/h) | **HYPOTÉZA (nepreukázané)** | Prístupové logy eTIPOS nie sú dostupné. Fakt, že kamarát na domácom Macu s 6,5–11× vyšším req/h nebol 30. 11. blokovaný, však výrazne oslabuje hypotézu „čistý limit req/s“ a ukazuje na **rozdiel prostredia/IP (datacenter vs. rezidenčná SK IP + prihlásená browser session)**. |

---

## 7. Prenos dát a efektivita zdrojov

### Prečo náš Tipos prenášal 644 MB/h (všetky príčiny OVERENÉ)

1. **Server IIS 10 nekomprimuje odpovede** (`Content-Encoding` chýba aj pri `Accept-Encoding: gzip, br`; produkčné `bytes_wire 25 766 178 913 B ≈ bytes_body` za 40 h, `research-offline.md` §2–§3). Na našich fixtures by gzip dal **3,76–4,02×** (644 → ~160 MB/h) a brotli **6,07–6,42×**, ale na strane klienta je úspora **0 %**.
2. **Base64 obálka nafukuje protobuf o +33 %** (`events_28`: 1 605 378 B binárne → 2 140 504 znakov base64).
3. **Opakované texty pravidiel v protobufe:** **45,3 %** bajtov futbalovej odpovede tvoria opakujúce sa textové popisy pravidiel trhov pri každom zápase (`research-offline.md` §6.3).
4. **Žiadny PRE-MATCH delta kanál:** `GetWebStandardEvents` nepodporuje `TimeStamp`/`NoChange` (`app.min.js`), takže každých 180 s sťahujeme celú 31-športovú ponuku so všetkými `GameIds` (~37 stránok × 833 KB ≈ **31,7 MB/cyklus** × 20 cyklov/h ≈ **634–644 MB/h**).

### Porovnanie efektivity zdrojov

| Ukazovateľ | `surebet-scanner` (natívny Python) | `surebettester` (Chrome CDP + Node.js) |
|---|---|---|
| **Veľkosť 1 PRE-MATCH cyklu** | **~31,7–40 MB** (31 športov, ~37–70 stránok, všetky `GameIds`, priemer **833 KB/odpoveď**, futbal strana 2,14–5 MB) — OVERENÉ | **~4–8 MB/kolo** (ODHAD: iba 7 športov a 10–14 `GameIds` = ~13,3 % výberov / 30,1 % trhov; bez byte counterov nemerané na drôte) + **~700 KB/kolo** v 7 redundantných `GetLIPEvtsDsk` volaniach |
| **Prenos za hodinu** | **644 MB/h** (OVERENÉ, 28.–30. 11., 20 cyklov/h, ~25,8 GB / 40 h) | **Nemerané (žiadne byte countery).** Pri 360–600 kolách/h (každých ~6–10 s) × ~4,7–8,7 MB/kolo je hrubý **ODHAD ~1,7–5 GB/h** — napriek oveľa užšej ponuke môže pri nepretržitej slučke preniesť **viac** než my! |
| **Prenos na 1 potvrdený trh** | ~31,7 MB / ~135 000 trhov ≈ **~235 B/trh** na cyklus (OVERENÉ/ODHAD) | 10–14 trhov bez player-props a opakovaných textov pravidiel môže mať nižší B/trh na 1 kolo, ale 18–30× častejšie opakovanie bez zmeny zvyšuje plytvanie |
| **Kompresia** | Server nekomprimuje (0 % úspora) | Rovnaký IIS 10 server → rovnaký limit (browser `Accept-Encoding` server ignoruje — HYPOTÉZA na základe rovnakého endpointu) |
| **Browser overhead** | **0 MB** (žiadny prehliadač) | **1 364,4 MiB RSS** (13 procesov `chrome-tipos`, 1,1 % CPU, 4. 12. OVERENÉ); navyše každých **19–32 min** prekračuje 1 200 MB a `memwatch` reloaduje tab (17× za 5,5 h) |
| **Aplikačné CPU a RAM** | Aktívny zber (28.–30. 11.): **2,4–3,0 % 1 jadra, 758–775 MiB RAM** (peak 929 MiB pri štarte 28. 11.); v `ACCESS-STOP`: **0,15–0,26 % CPU, 22–23 MiB RAM** (OVERENÉ) | Zdieľaný `node src/server.js` (všetky stávkovky + arb + bettor): **98,6 % CPU, 908 MiB RSS** (OVERENÉ 4. 12.); samostatný podiel Tiposu v Node nie je oddelený |
| **HTTP latencia** | Baseline `389 ms` (`native_rate.json`), 30 s timeout | Celý 7-športový cyklus p50 **5 536 ms** (z toho 2 800 ms `sleep(400)` → ~2,7 s na 14 req ≈ **~190 ms/req**); `GetLIPEvtsDsk` p50 **38 ms**, p95 **108 ms** (OVERENÉ 4. 12.) |

---

## 8. Silné a slabé stránky oboch implementácií (vrátane korektnosti a klasifikácie)

### Korektnosť, životný cyklus a riziká falošnej arbitráže

| Oblasť | `surebet-scanner` | `surebettester` | Riziko falošnej arbitráže |
|---|---|---|---|
| **Čiastočné odpovede** | Zoznam = detail (kompletný); neúplný šport ostáva v `pending` a nezmazáva zápasy (`adapter.py:245-268`). LIVE bez SignalR označený `complete=False` + gap. | Pri chybe športu ticho recykluje 5 min starú cache (`browser/index.js:198-202`). Chýba detekcia orezania `Top: 5000`. | U kamaráta tiché miešanie čerstvých a až 5-minútových kurzov pri reloadoch `memwatch`. |
| **Časové pečiatky** | `confirmed_at = r.finished_at` (čas prijatia odpovede), pri nezmenenom obsahu sa neposiela zmena ceny, len `confirmed` (`adapter.py:282-288`); `bridge.py` vyradí `clock_ahead > 5 s` aj `expired`. | Jediné `Date.now()` v čase parsovania celej odpovede (`tipos.js:179`), rovnaké pre všetky trhy všetkých zápasov športu. | Pri pomalom spracovaní alebo recyklácii chýba oddelený vek trhu od veku zápasu. |
| **Pozastavenie a odstraňovanie** | `OfferItemState` z `app.min.js`: `0/2` otvorený, `1/3` pozastavený, `4` uzavretý (`mapping.py:30-31`) na úrovni zápasu, hry, detailu, `Suspended` aj výberu; `Rate ≤ 1` → `None`. | Game `f11` akceptuje `1` aj `2` (`tipos.js:156`), Detail `f9/f10` a Odd `f6` filtruje, **ALE má 30 % safety net** (`tipos.js:127`): ak by filter vyradil >30 % položiek, **filter sa pre celú odpoveď VYPNE**! | **Vysoké riziko u kamaráta:** pri hromadnom pozastavení trhov prejdú pozastavené kurzy do arbitráže. Navyše v live logoch 4. 12. (4×) a 30. 11. (12×) auto-bettor zlyhal na `market "Zápas"/"Handicap" not found on the match page` (jeden prípad nechal 1 nohu nepokrytú!). |
| **Presun výkopu & out-of-order** | `refresh()` novší `confirmed_at` nesmie byť prepísaný starším cyklom (`adapter.py:278`); kontinuita `(epoch, after, seq)` v `OddsStore`. | Žiadna kontrola out-of-order ani zmeny výkopu; posledný `publish(sk, evs)` prepíše cache. | Stredné riziko pri súbehu pomalého a rýchleho čítania. |
| **Natívna identita & normalizácia** | Zachováva `Event.Id`, `Detail.ID`, `Game.ID` (`type_id`), `TipID`, `StatisticsExternalId`, `competition_id`; dlhodobé bez ` - ` idú bez `home/away`. | Zachováva `tiposId` a `link`, bez `Detail.ID`/`TipID`/`StatisticsExternalId`; SRL filter regexom `\bSRL\b` (`tipos.js:148`). | Naša natívna identita umožňuje presné párovanie a deduplikáciu; u kamaráta sa `pairingDoubts` (`arb.js:22-48`) a `audit.js` snažia zachytiť chyby párovania a posuny významu až post-hoc. |
| **Pravidlá vyhodnotenia (settlement)** | 154 pravidiel s citáciami herného plánu (`hp.etipos.sk/kurzove-stavky` čl. 11/14) + overenie cenovej konzistencie (`test_combo_price_consistency`); polovičný AH má `tipos_ah_half` (provisional); neisté trhy sú `semantics=None`. | Žiadna dokumentácia herného plánu; polové čiary `.5` (`half()`, `platformMarkets.js:46`) eliminujú push; `cleanForSport` prísne oddeľuje `2way` vs `3way` (`browser/index.js:33-45`). | **Výhoda kamaráta v arbitrážnej vrstve:** má navyše **kontrolu sesterského feedu Tipos ↔ Synottip (`staleSister`, `arb.js:598-607`)**, kontrolu koherencie pod 100 % (`dropIncoherent`), monotónnosti vlastného rebríka (`dropLadderBreaks`, `selfLadderBreak`) a krížový `market audit` (`audit.js`). |

### Zhrnutie silných a slabých stránok

**`surebet-scanner` (náš):**
- **Silné stránky:** bezprehliadačový natívny Python (0 MB Chrome RAM); 100 % pokrytie katalógu (31 športov, 135 tis. trhov, 154 evidovaných pravidiel); plný SignalR LIVE detail; prísna paginácia s overením `UnpaginatedEventCount`; fail-closed `redirects=False` + trvalý `ACCESS-STOP` + `body_hint`; adaptívna brzda tempa; per-market/per-fixture `confirmed_at`, `max_age` a kontinuita `OddsStore`.
- **Slabé stránky:** dlhý 180 s cyklus (vek 52–74 s) bez rýchleho pruhu pre hlavné trhy; vysoká RAM Python procesu pri plnom grafe (~760–929 MiB); 644 MB/h nekomprimovaných plných prechodov bez rozlíšenia priorít; chýbajúci automatický outage alert (Telegram) pri dlhom výpadku; chýbajúca kontrola sesterského feedu Tipos ↔ Synottip (`staleSister`) a chýbajúci krížový `market audit`; kód natívneho adaptéra chýba v hlavnej vetve (`HEAD`).

**`surebettester` (kamarát):**
- **Silné stránky:** veľmi rýchla obnova 7 športov × 10–14 trhov (5,5 s cyklus, reálny vek 1–7 s); jednoduchý 1-call LIVE endpoint `GetLIPEvtsDsk` (38 ms p50); veľmi zrelé arbitrážne sanity-checky (`staleSister` Tipos ↔ Synottip, `dropIncoherent`, `dropLadderBreaks`, `selfLadderBreak`, `audit.js`, `pairingDoubts`, `liveConfirmPolls`); automatický Telegram outage alert po 10 min; robustné ošetrenie prihláseného Chrome (`guardDialogs`, `logout-rg`, `noteFreeze`, `memwatch`).
- **Slabé stránky:** masívna réžia Chrome (1,36 GB RAM, 17 reloadov za 5,5 h); nulová ochrana proti 302/403/429 a chýbajúci `ACCESS-STOP`; nebezpečný 30 % safety net vypínajúci filter pozastavených kurzov; chyba 7× redundantného `GetLIPEvtsDsk` v každom PRE-MATCH kole; nekontrolovaný `Top: 5000` bez paginácie a len 7 športov / 13,3 % výberov (stolný tenis 7,1 %); nepretržitý unpaced loop (~5–8,4 tis. req/h, nemeraný vysoký prenos); žiadne SignalR LIVE detaily.

---

## 9. Mechanizmy z kamarátovho projektu hodné prevzatia

### 1) Krížová kontrola sesterského feedu Tipos ↔ Synottip (`staleSister`)
- **Ako funguje:** V `arb.js:598-607` každá noha na Tipose porovnáva svoju cenu s rovnakým výberom na Synottipe (a naopak). Ak je cena Tiposu o >5 % vyššia než **novšia** cena sesterského Synottipu (`l.price > sis.price * 1.05 && sis.updated > l.updated`), noha dostane príznak `staleSister` a surebet je označený ako `suspect` (nepublikuje sa ako akčný tip).
- **Ako sa líši od nášho:** Naše `arbitrage.book_family()` bráni arbitráži *medzi* stávkovkami jednej rodiny, ale **nerieši prípad** „Tipos (starší o 40 s) vs. Fortuna (nová)“, keď novší Synottip už ukazuje, že eTIPOS feed cenu zmenil.
- **Podporný dôkaz:** Overené v kóde oboch projektov: Tipos a Synottip používajú rovnakú eTIPOS platformu, rovnaké `GameIds` a rovnaký cenový základ (`platformMarkets.js:1`, `research-offline.md` §1); v kamarátovom projekte zavedené po reálnom falošnom surebete `Horoya - Pyramids` (`arb.js:598`).
- **Očakávané zlepšenie:** Výrazné zníženie falošných / mŕtvych arbitráží na Tipose (aj Synottipe) pri rozdiele veku cyklov (najmä ak Tipos beží na 180 s a Synottip na ~40–60 s).
- **Riziká pre korektnosť:** Pri lokálnej odchýlke marže medzi Tiposom a Synottipom môže prísny prah (napr. 5 %) označiť legitímny tip ako `suspect` — preto implementovať ako `provisional`/diagnostický príznak alebo prah kalibrovať na historických dátach, nie slepo mazať dáta z `OddsStore`.
- **Implementačná zložitosť:** Nízka (**S** — ~20–30 riadkov v arbitrážnom/inšpektorovom post-filteri + offline testy).
- **Prístup a autorizácia:** **Žiadne** — 100 % offline, nad existujúcimi exportovanými kurzami.
- **Potrebné overenie:** Offline replay na zachovaných historických snapshotoch `Tipos` + `Synottip` z 28.–30. 11. 2026 (`arb-confidence-20261129`, `surebets_history.jsonl`).

### 2) Dvojvrstvový PRE-MATCH refresh (rýchly okruh kľúčových `GameIds` + plný katalogizačný cyklus)
- **Ako funguje:** Inšpirované kamarátovým `GAME_IDS` (ktorý znižuje počet výberov o ~87 % a skracuje 7-športový prechod na ~5,5 s), ale navrhnuté rovnako bezpečne ako náš nasadený bočný prehľad Fortuny (`recovery/production-2026-12-01`):
  - **Pomalá plná vrstva (napr. každých 180–300 s):** nezmenený plný prechod všetkých 31 športov so všetkými `GameIds` (`Collect all, classify few`, úplná paginácia, odstraňovanie zrušených zápasov).
  - **Rýchla vrstva kľúčových trhov (napr. každých 45–60 s pre 7 arbitrážnych športov):** dotaz na `GetWebStandardEvents` len s množinou `GameIds`, ktoré majú `Semantics` v `mapping.RULES` (alebo top likvidné typy), s **aditívnym zlúčením a per-market `confirmed_at`** (podobne ako Fortuna `Market.overview_request`).
- **Ako sa líši od nášho:** Dnes robíme iba jeden pomalý 180 s prechod so všetkými 342 typmi (vrátane neklasifikovaných hráčskych štatistík tvoriacich ~55–80 % objemu futbalu).
- **Podporný dôkaz:** Offline meranie na našich 155 fixture zápasoch (`events_*.json.gz`): kamarátove `GAME_IDS` nesú len **13,3 % výberov** (vo futbale **5,5 %**) a na `surebet_miro` trvá 7 športov **5,54 s p50**.
- **Očakávané zlepšenie:** Zníženie p50 veku hlavných arbitrážnych trhov z **~73 s na ~20–35 s** (2–3× lepšia čerstvosť) bez straty jediného trhu z plného zberu.
- **Riziká pre korektnosť:** **Kritické ponaučenie z Fortuna recovery (`71874057c3c0`):** rýchla vrstva NESMIE prepísať chýbajúce trhy (nesmie mazať nežiadané trhy) ani predlžovať `confirmed_at`/TTL trhom, ktoré nevrátila! Každý trh musí držať vlastný `confirmed_at` a rovnakú ochranu proti predčasnému tombstone zápasu ako po oprave Nike (`6776d710485e`).
- **Implementačná zložitosť:** Stredná (**M** — vyžaduje aditívne zlúčenie na úrovni trhov v `TiposAdapter`, per-market TTL a kontrolu rozpočtu bajtov).
- **Prístup a autorizácia:** Kód a testy offline; živé meranie veľkosti odpovede a tempa **až po vyriešení `ACCESS-STOP` a so súhlasom používateľa**.
- **Potrebné overenie:** Offline replay testy (čiastočný vs. plný prechod, expirácia nepokrytého trhu po `max_age`, out-of-order neskorá plná odpoveď, nulový false tombstone v `OddsStore`), potom obmedzený živý test po legálnom obnovení prístupu.

### 3) Bezstavové arbitrážne sanity-checky (`dropIncoherent`, `dropLadderBreaks`, periodický `market audit`)
- **Ako funguje:** Pred publikáciou surebetu overuje: (a) koherenciu súčtu pravdepodobností jedného trhu u jednej stávkovky (`sum(1/p) < 1.0` = neúplný/chybný stav, `arb.js:136`), (b) monotónnosť kurzov naprieč susednými `.5` čiarami tej istej stávkovky (`dropLadderBreaks`, `selfLadderBreak`, `arb.js:293, 354`), (c) periodický štatistický audit systematickej odchýlky trhu jednej stávkovky voči mediánu ostatných (`audit.js`, v kamarátovej produkcii 4. 12. odhalil 3 anomálne trhy Tipsportu a 0 na Tipose).
- **Ako sa líši od nášho:** Naša klasifikácia kontroluje konzistenciu v offline testoch (`test_combo_price_consistency`), ale nemá online krížový detektor posunu významu trhu naprieč stávkovkami ani runtime kontrolu monotónnosti rebríka.
- **Podporný dôkaz:** Overené na živej aplikácii `http://127.0.0.1:8080/api/audit` (4. 12.) a v testoch `assets/surebettester/test/ladder.test.js`.
- **Očakávané zlepšenie:** Automatické zachytenie budúcich tichých zmien významu trhu na Tipose (napr. zmena OT vs. riadny čas) a eliminácia rozbitých čiar pred upozornením.
- **Riziká pre korektnosť:** Nízke, ak `market audit` ostane report-only (ako u kamaráta) a `dropLadderBreaks` použije konzervatívnu toleranciu (`tol = 0,02`).
- **Implementačná zložitosť:** Nízka až stredná (**S–M** — spoločná vrstva `surebet/arbitrage.py` / Inspector, nie v `surebet/bookmakers/tipos/`).
- **Prístup a autorizácia:** **Žiadne** (100 % offline).
- **Potrebné overenie:** Deterministické regresné testy + offline beh nad historickými exportmi z `proxmox2`.

### 4) Bezpečné zväčšenie stránky `PAGE` (100 → 200–300 s pagináciou a overením `UnpaginatedEventCount`)
- **Ako funguje:** Inšpirované kamarátovým `Top: 5000`, ale bez odstránenia paginácie: zvýšenie `PAGE` (`adapter.py:36`) z `100` na napr. `200` (pri zachovaní `max_bytes = 16 MiB` v `PoliteHTTP` a overenia `UnpaginatedEventCount`).
- **Ako sa líši od nášho:** Dnes `PAGE = 100` vygeneruje ~37 stránok na cyklus (z toho 9–10 len pre futbal).
- **Podporný dôkaz:** V `events_28.json.gz` (20 futbalových zápasov) = 2,14 MB (107 KB/zápas); v `research-offline.md` §7 bod 10 odhadované zníženie počtu požiadaviek o ~30–40 % a drobné zníženie hlavičkovej réžie (~1–2 % bajtov). Pozor: pri špičkovom futbale s plnými `GameIds` môže 100 zápasov dosiahnuť až ~5 MB (`adapter.py:36`), takže 200 zápasov (~10 MB) sa ešte zmestí do 16 MiB stropu, ale 5 000 nie!
- **Očakávané zlepšenie:** Kratší cyklus (menej `TIPOS_MIN_INTERVAL` čakaní medzi stránkami, napr. z ~43–74 s na ~30–50 s) a menej HTTP požiadaviek.
- **Riziká pre korektnosť:** Ak by špičkový futbal prekročil 16 MiB strop `PoliteHTTP`, stránka by zlyhala. Bezpečnejšie je použiť väčšiu stránku len pre menšie športy alebo pre rýchlu vrstvu s úzkymi `GameIds` (kde je odpoveď ~6–8× menšia).
- **Implementačná zložitosť:** Triviálna (**S** — konštanta/parameter + test).
- **Prístup a autorizácia:** Offline príprava; overenie veľkosti špičkovej futbalovej stránky až po legálnom obnovení prístupu.
- **Potrebné overenie:** Offline test paginácie + neskoršie meranie `max_bytes` na 1 schválenej futbalovej stránke.

### 5) Automatický outage alert (Telegram po 10 min bez dát) a `liveConfirmPolls` (ak sa niekedy zapne LIVE)
- **Ako funguje:** `trackHealth()` (`browser/index.js:148-172`) sleduje čas bez použiteľných dát a po 10 min odošle Telegram upozornenie (opakovane raz za hodinu + správu o obnove). Pre LIVE `scanner.js:320-335` vyžaduje prežitie príležitosti aspoň `liveConfirmPolls = 2` po sebe idúce čítania.
- **Ako sa líši od nášho:** Náš Inspector ukazuje stav v UI, ale 30. 11. sme výpadok Tiposu od 12:28 nezachytili automatickým alertom (potvrdený auditný dlh v projekte).
- **Podporný dôkaz:** Kamarátov `telegram-sent.log` z 1. 12. 01:18 UTC presne po 10 min oznámil výpadok Tiposu.
- **Očakávané zlepšenie:** Rýchla reakcia operátora na `ACCESS-STOP` / výpadok namiesto hodín tichého zlyhávania.
- **Riziká pre korektnosť:** Žiadne (čisto prevádzková telemetria; pri vedomom `ACCESS-STOP` by alert mal zaznieť raz pri vzniku, nie spamovať každú hodinu).
- **Implementačná zložitosť:** Nízka (**S** — v Inspectore/monitore nad existujúcim `Health.usable`).
- **Prístup a autorizácia:** **Žiadne** (100 % offline/interné).
- **Potrebné overenie:** Offline test prechodu `ok → blocked/stale` a späť bez reálnych Telegram tokenov.

### Čo výslovne NEPREVZIAŤ z `surebettester`
- **Browser-based zber (`chrome-tipos`):** 1,36 GB RAM, 17 tab-reloadov za 5,5 h, zamrznuté taby, `logout-rg` slučky — pre náš read-only zber zbytočná záťaž a nestabilita (natívne HTTP je prísne lepšie, ak IP nemá sieťovú bránu).
- **`Top: 5000` bez paginácie a bez `UnpaginatedEventCount`:** tiché orezanie ponuky, nemožnosť bezpečne mazať zrušené zápasy.
- **30 % safety net (`tipos.js:127`):** pri hromadnom pozastavení vypne filter stavov a pustí neplatné kurzy do arbitráže.
- **Recyklovanie starej 5-minútovej cache bez zhoršenia čerstvosti (`browser/index.js:198`):** porušuje náš fail-closed princíp.
- **Nepretržitá slučka bez `everySec` + 7× redundantný `GetLIPEvtsDsk` v prematch kole:** zbytočne generuje ~5 000–8 400 req/h a vysoký nekomprimovaný prenos.
- **Ignorovanie HTTP 3xx/403/429 a chýbajúci `ACCESS-STOP`:** pri presmerovaní by zberač opakovane bombardoval offline bránu.

---

## 10. Prioritizované odporúčania implementácie

### Optimálna kombinovaná architektúra

Zachovať náš **natívny Python základ** (`PoliteHTTP` s `redirects=False`, `ACCESS-STOP`, `body_hint`, adaptívnou brzdou, plným katalógom 31 športov, 154 evidovanými pravidlami a `OddsStore` kontinuitou) a doplniť ho o **najcennejšie mechanizmy z kamarátovho projektu**:
1. **Arbitrážna vrstva:** sesterská kontrola `Tipos ↔ Synottip` (`staleSister`) + kontrola koherencie/monotónnosti rebríka + periodický `market audit`.
2. **Prevádzková vrstva:** automatický outage alert pri prechode zdroja do `blocked`/`stale` (>10 min) a zjednotenie kódu do hlavnej vetvy repozitára (dnes `HEAD` adaptér neobsahuje).
3. **Akvizičná vrstva (až po vyriešení prístupu):** dvojvrstvový PRE-MATCH (rýchly okruh klasifikovaných `GameIds` + pomalý plný prechod s per-market `confirmed_at`) a zníženie pamäťovej špičky Python procesu (~775 MiB → optimalizácia držaných raw protobuf dictov v `_items`).

### Rozdelenie na fázy (prísne oddelenie offline vs. autorizovaná prevádzka)

#### Fáza A — Pripraviť a overiť OFFLINE už teraz (0 požiadaviek na Tipos, `ACCESS-STOP` ostáva)

| Priorita | Úloha | Dopad | Zložitosť |
|---|---|---|---|
| **P1** | **Zjednotiť `surebet/bookmakers/tipos/` z `recovery/production-2026-12-01` (`6c70d5184ddc`) do hlavnej integračnej vetvy** (dnes `HEAD` obsahuje len starý CDP kód) | Odstráni riziko náhodného regresného nasadenia bez `redirects=False` / `ACCESS-STOP` | S |
| **P2** | **Implementovať `staleSister` kontrolu (Tipos ↔ Synottip) + `dropLadderBreaks` / periodický `market audit`** v arbitrážnej/inšpektorovej vrstve a overiť na replay dátach z 28.–30. 11. | Priama ochrana proti falošným arbitrážam z lag-artefaktov eTIPOS platformy (pomáha aj dnes pre Synottip) | S–M |
| **P3** | **Doplniť automatický outage alert** (prechod zdroja do `blocked`/`stale` > 10 min, bez spamovania pri známom `ACCESS-STOP`) | Koniec tichých viac-hodinových výpadkov zberačov | S |
| **P4** | **Navrhnúť a otestovať offline dvojvrstvový PRE-MATCH adaptér** (rýchly okruh klasifikovaných `GameIds` s väčšou stránkou + pomalý plný katalogizačný prechod, prísne per-market `confirmed_at`, bez predlžovania TTL ostatných trhov) + znížiť RAM `_items` | Pripravený kód na 2–3× lepšiu čerstvosť hlavných trhov bez straty `Collect all` a pri kontrolovanom prenose | M |

#### Fáza B — Až po legálnom vyriešení prístupového problému a s výslovným súhlasom používateľa

> **Záväzná podmienka:** **Neobnovovať `surebet-server-tipos.service` ani nemazať `/var/lib/surebet-server/tipos/ACCESS-STOP`**, kým nebude prístupová brána (`302 → offline.etipos.sk` zo servera `proxmox2`) riadne preverená a legálne vyriešená (bez obchádzania blokácie, proxy či rotácie IP).

1. **Overenie prístupu a príčiny brány:** Legálne overenie stavu prístupu z `proxmox2` (resp. dopyt na podmienky/kompresiu u poskytovateľa eTIPOS — ak by IIS/edge podporil gzip/br, prenos klesne o 75–83 % bez zmeny čerstvosti).
2. **Autorizovaný kontrolovaný štart:** Po ľudskom odstránení `ACCESS-STOP` spustiť najskôr krátke meranie s overením:
   - veľkosti odpovede rýchlej vrstvy (klasifikované `GameIds`) vs. plnej vrstvy na `bytes_wire` (`traffic_q` v `collection-quality.sqlite`),
   - vplyvu `PAGE=200` na špičkovú futbalovú stránku (strop 16 MiB),
   - reálneho p50/p95/p99 veku hlavných aj vedľajších trhov v Inspectore.
3. **Vyhodnotenie LIVE režimu (voliteľne neskôr):** Ak bude prístup dlhodobo stabilný, zvážiť porovnanie `GetLiveEventsWL` vs. `GetLIPEvtsDsk` pre objavovaciu slučku (v kombinácii s naším SignalR detailom, nie namiesto neho) spolu s `liveConfirmPolls`.

---

## 11. Zostávajúce neistoty

1. **Príčina blokácie `proxmox2` z 30. 11. 2026 nie je definitívne preukázaná:** Pozorovanie, že kamarátov Mac 30. 11. normálne zbieral pri 6,5–11× vyššom req/h, silno naznačuje IP/datacenter bránu (alebo rozdiel anonymný natívny klient vs. prihlásená browser relácia), ale bez logov poskytovateľa ide stále o **hypotézu**.
2. **Skutočný hodinový prenos dát (MB/h) kamarátovho Tiposu nie je meraný:** `surebettester` nemá žiadne počítadlá bajtov; číslo ~1,7–5 GB/h je len architektonický odhad na základe počtu kôl/h a pomeru výberov.
3. **Príčina 310-minútového výpadku Tiposu u kamaráta 1. 12. (01:18–06:19 UTC):** `surebet.db` rotuje/drží detailné debug logy len za posledné hodiny (4. 12. 15:33–21:03 UTC), takže presná chyba z noci 1. 12. (údržba vs. session/freeze vs. prázdna odpoveď) sa nezachovala.
4. **Chýbajúce historické p90/p99 metriky nášho Tiposu:** `collection-quality.sqlite` uchováva minútové `samples` len 24 h (3.–4. 12.) a `traffic_q` vzniklo až po `ACCESS-STOP` (1. 12.). Z produkcie 30. 11. máme zachované len p50 a p95 (`p0-old-Aonly.json`).
5. **Kompletný obsah odpovede `GetLIPEvtsDsk`:** Z kamarátovho kódu je overené, že parsuje len `mainOdds`; bez zachytenej surovej odpovede `GetLIPEvtsDsk` nie je overené, či tento endpoint vracia viac trhov než náš `GetLiveEventsWL` (predpoklad: oba nesú len hlavné/zoznamové trhy).
6. **Presný objem dát pri žiadaní iba našich 154 klasifikovaných `GameIds`:** Na našich 155 fixture zápasoch predstavujú klasifikované trhy 55,9 % detailov (oproti 30,1 % pri kamarátových 10–14 `GameIds`), ale presný počet bajtov po vynechaní hráčskych štatistík a neklasifikovaných typov na strane servera nemožno odmerať bez autorizovanej požiadavky na Tipos.
7. **Príčina chýb `market not found on the match page` u kamaráta (30. 11. a 4. 12.):** Či išlo o oneskorenie/zrušenie trhu medzi `GetWebStandardEvents` a otvorením stránky zápasu, alebo o rozdiel stavových polí `f9`/`f10`/`f6` (ktoré v logu 4. 12. boli prázdne `{}`), nebolo možné z pasívnych logov jednoznačne rozhodnúť.
