# Architektúra surebet-scanner

## Register a rozhranie zberu

`surebet/bookmakers/<key>/__init__.py` obsahuje ľahké `INFO: BookmakerInfo`.
`surebet/ingestion/registry.py` objaví balíky bez spustenia zberačov. Neplatné
metadáta aj kolízie identít, aliasov a `top_origin_hosts` izoluje; dôvody zobrazí
`python -m surebet.ingestion list`. Zdieľaná rodina je dovolená, zabraňuje
arbitráži medzi vlastnými kanálmi. `registry.build(key)` načíta `adapter.build()`
a overí identitu, režimy a implementáciu `collect()` a `resync(source)`.
Chýbajúci alebo poškodený adaptér sa preskočí s chybou. `serve` bez použiteľného
adaptéra skončí s chybou. Pri zlyhaní `start()` Runner uvoľní vlastné zdroje,
zapíše `start_failed` aj pri oneskorenej chybe a štart neopakuje. Dávku s cudzou
identitou alebo zápasom mimo povolených režimov odmietne celú pred zápisom.

`ingestion.fragments` kóduje JSON, NDJSON aj vektory po blokoch najviac
64 trhov. Drží rozpracovaný riadok jedného zápasu, medzi odpoveďami
neuchováva projekcie ani bajty trhov. Pre bežné hodnoty používa `orjson`,
pri nekompatibilnom vstupe alebo chýbajúcej knižnici pôvodný `json`.
Základy jednotlivých čitateľov spravuje `ingestion.vectors`.

- **HTTP:** `ingestion.adapter.BaseHttpAdapter` poskytuje oddelené `BatchBuilder`
  a resync PREMATCH a prípadného in-play prúdu. MonacoBet používa iba PREMATCH.
  Klienta, mapovanie, plánovanie a životný cyklus vlákien riadi príslušný adaptér.
- **Chrome/CDP:** `ingestion.wire.BaseChromeAdapter.from_config(INFO)` číta
  `/odds/v1` z explicitného exportu alebo Gateway. Niké pridáva deklaráciu odkazov.
  Prehliadač vlastní oddelený kolektor. Pri explicitnom `INGEST_REMOTE`
  použije Runner `registry.build_remote()` bez volania lokálneho `build()`.
  Čítačom je `RemoteAdapter` alebo trieda z `REMOTE_ADAPTER`. Chance aj Tipsport
  tu používajú `BaseChromeAdapter`. Bez presmerovania Tipsport číta prijímač rozšírenia.
  Prázdny export pre daný kľúč zablokuje aj použitie existujúceho producenta.
- **Povolenie:** registrácia ani `BOOKMAKERS` neprebijú centrálnu konfiguráciu.
  Explicitný `mode` v `bookmakers.json` má prednosť pred `INFO.collector_mode`.
  Chýbajúci rozpočet, zákaz zdroja, STOP, neplatná povinná trasa a guard ostávajú
  samostatné prekážky. V starom režime bez `bookmakers.json` môže Scanner čítať
  explicitný vzdialený export `reference_only`; tým sa nepovoľuje producent.
  Gateway vynechá chýbajúci alebo chybný CDP zdroj aj zdroj bez rozpočtu.
  Neplatná globálna konfigurácia a konflikt zámkov stále zastavia štart.
- **Monitor:** `server/monitor.py` meria stromy služieb podľa cgroup. `server/http_status.py`
  číta okná odpovedí z lokálneho stavu aktívnych zberačov podľa `INFO.collector_mode`.
  Obsidian Server dostáva cez `GET /api/resources` iba [súhrny a platnosť meraní](SHARED_CONTRACTS.md#diagnostika-servera).
- **Relácie:** `INFO.session` určuje poradie, názvy, aliasy, politiku explicitnej
  priamej trasy a najvyššiu povolenú rolu. Pohľady v `surebet/bookmaker_registry.py`
  používajú proxy, relácie prehliadača, Ledger, Analytics a pilot. Nová SK relácia
  bez schválenej exekúcie je v štatistikách s rolou `FORBIDDEN`. Rola `LEG2_ONLY`
  vylučuje prvú nohu aj pri dostupnom storne. SYNOTtip je iba druhá noha,
  Stake je trvalo zakázaný. `INFO.live` označuje kurzy počas zápasu.
  LIVE exekúcia má samostatné brány a ostáva vypnutá. `account_access_stopped()`
  kontroluje zákaz z `INFO.session` aj aktuálny zákaz účtu pred odoslaním požiadavky
  a znova v oboch brokeroch aj priamych nástrojoch. Na zapnutie LIVE musí politika obsahovať prípustnú
  dvojicu bez zákazu aj tesne pred potvrdením transakcie. Kontroly čerstvosti všetkých povolených relácií
  zostávajú v platnosti. Zber PREMATCH má vlastné obmedzenia.
- **Analytika a exekúcia:** oba extraktory SQLite zachovajú súhrny registrovaných
  SK relácií. Párové štatistiky, odporúčania a alokácie vychádzajú z `PILOT_DRY_PAIRS`.
  `permits_leg()` vyžaduje na prvú nohu `EITHER` a overené online storno.
  Ak je prípustné len opačné poradie, plán sa otočí; bez prípustného poradia
  sa pár vyradí. Ledger po sprísnení roly odmietne nové podanie, zachová však
  kontrolu zhody pri opakovaní zápisu, vyrovnanie, refundáciu a obnovu neistého
  podania po páde bez opätovného podania. Broker a pilot vyžadujú pred LIVE overenú
  väzbu dokladu na výber, pokyn a jediný doručený stisk. Po HALT smie pilot prečítať
  históriu pôvodného tiketu. Žurnál pri obnove overí uložený stisk aj podmienky dokladu.
  `pilot_micro.py` viaže plán a čisté výsledky na jednu rezerváciu. Mikrorežim má jediný
  súhlas. [Pilot v2](../deploy/phase-b/README.md#pilot-v2) vydáva povolenie pre každý pokus.
  Broker overuje aktuálnu rezerváciu a zámer cez `pilot_authority.py` pod účtom `surebet-server`.
  Čítač odpovedá cez systémový Unix socket. Broker ani jeho prehliadače nedostanú prístup k DB.
  Pri kontrole po páde je poradie zámkov BetTracker → žurnál → PilotStore. Pokus a spotreba
  kvóty sú atómové. Pred ich zápisom pilot uloží do žurnálu dôkaz pre prípad pádu pred PLAN.
  Samotný dôkaz nepovoľuje podanie. Do zosúladenia trvá zákaz. ACK neobnoví kvótu.
  Broker pred stiskom znova kontroluje zámer, generáciu, STOP, UTC aj monotónny limit.
  V2 má rezervu 5 s. Termín storna platí až po potvrdenie
  v prehliadači podľa [kontraktu tiketu](SHARED_CONTRACTS.md#exekúcia--potvrdenie-tiketu-a-obnova).

Kontrola `check_integration.py --all` prejde fyzické balíky aj zdroje
s neobmedzeným záznamom rozpočtu. Porovná kontrakt, dokumenty, tabuľku
`evidence` a správanie Inspectora nad lokálnym exportom. [Postup](../README.md#vývoj).

## Historický audit a návrh inkrementálneho toku

Nasledujúce snímky revízií, služieb a prahov opisujú uvedené dátumy.
Aktuálny stav vyžaduje samostatné prevádzkové overenie.

**Dátum:** 2026-12-05  
**Stav dokumentu:** Aktualizované po dokončení **Vlny 2A (Shared Core Integration)** — všetky štyri workstreamy Vlny 1 (`Matching & Arbitrage`, `Fortuna`, `Nike`, `Tipos`) sú zlúčené, prepojené cez zdieľané kontrakty a otestované offline na jednej integračnej vetve.  
**Zdroje pravdy:**
- Produkčný server `proxmox2` (read-only audit 2026-12-04/05 — produkcia ostala **nedotknutá**, `ACCESS-STOP` Tiposu nedotknutý).
- Zjednotený Git základ: `integration/unified-baseline-2026-12` @ `f7d4a0a397c46cf84692ece9e0dee552eee94121` (`f7d4a0a`).
- Zdieľané kontrakty Vlny 0: `feat/shared-core-contracts` @ `5b377907e7624d69e6031f7f9f26220c5308bc7f` (`5b37790`).
- **Integrovaná vetva Vlny 2A:** `integration/wave2a-shared-core` @ **`6c7f0aa11bffbd9064e8b395cbc32c4b1376c145`** (`6c7f0aa`, worktree `/tmp/surebet-wave2a`), obsahujúca všetky štyri commity Vlny 1 (`f9eeb6e`, `e754789`, `03d434d`, `aea91c5`).
- Porovnávacie audity a implementačné reporty v `/Users/nkubala/Projekty/surebet docs/{Matching,Fortuna,Nike,Tipos}/`.

---

## 1. Legenda stavu komponentov

V celom dokumente rozlišujeme šesť stavov, aby lokálne integrované ani plánované časti nikdy nevyzerali ako už nasadené v produkcii:

| Značka | Význam |
|---|---|
| **[NASADENÉ]** | Reálne beží alebo je nakonfigurované v produkcii na `proxmox2` (k 2026-12-05; nebolo menené). |
| **[INTEGROVANÉ VO VLNE 2A]** | Implementované vo Vlne 0/1, zlúčené a krížovo prepojené na `integration/wave2a-shared-core` (`6c7f0aa`), otestované offline (Python 3.11, Python 3.14, Node 22); **zatiaľ nenasadené v produkcii**, predvolene zachováva legacy správanie. |
| **[NEAKTÍVNE V KÓDE]** | Existuje v repozitári alebo na produkcii, ale je vypnuté konfiguráciou (`legacy` TTL, `MATCH_STORE=0`, prázdny register) alebo `ACCESS-STOP`. |
| **[NAVRHOVANÉ — VLNA 2B]** | Zostávajúca zdieľaná funkcionalita (fail-closed proxy transport, 10-min outage alerting, Inspector tlačidlo na nahlásenie zlého párovania, zobrazenie neistého settlementu, ROI ≥ 20 % review flag, `surebetctl config`, plná C12 telemetria) plánovaná na Vlnu 2B pred priamym nasadením vo Vlne 3. |
| **[VLNA 3 — NASADENIE]** | Nasadenie jedného čistého releasu na `proxmox2` a priame praktické testovanie v produkčnom Inspectore (samostatná Vlna 2C bola zrušená). |
| **[ODLOŽENÉ]** | Zmysluplné zjednotenie odložené na budúci veľký refaktoring (zvyšných 6 stávkoviek, plný SDK, prepis JS↔Python). |
---

## 2. Architektúra produkcie k 2026-12-05

### 2.1 Produkčný dátový tok a procesy (`proxmox2`)

Systém je rozdelený na štyri samostatné vrstvy komunikujúce cez lokálne HTTP rozhrania (`127.0.0.1`):

```mermaid
flowchart LR
  subgraph Native["Natívne Python kolektory"]
    F["surebet-server-fortuna :8770<br/>(venv 6c70d51 + kód ebca280)<br/>[NASADENÉ]"]
    T["surebet-server-tipos :8772<br/>(6c70d51) — ACCESS-STOP<br/>[NASADENÉ / STOPNUTÉ]"]
  end

  subgraph Browser["Browser / CDP zber"]
    XVFB["Xvfb :92 + Chromium :9223<br/>[NASADENÉ]"]
    AUTO["automat@prematch (Node 22)<br/>tools/bet365-cdp @ 8055adb<br/>[NASADENÉ]"]
    GW["surebet-server-gateway :8780<br/>(venv 94223a5 + kód 8055adb)<br/>OddsStore + sites.json<br/>[NASADENÉ]"]
    XVFB --> AUTO
    AUTO -->|POST /api/ingest gzip<br/>GET /api/ingest-wanted| GW
  end

  subgraph Consumers["Spracovanie a kontrola"]
    SCAN["surebet-server-scanner<br/>(6776d71) RemoteAdapter + OddsStore<br/>Telegram OFF, MATCH_STORE=0<br/>[NASADENÉ]"]
    INSP["surebet-server-inspector :8790/:8791<br/>(6776d71) Hub + 8× OddsStore + SQLite<br/>ArbSearch A/B + Kvalita + Prenos<br/>[NASADENÉ / AKTÍVNE]"]
    MON["surebet-server-monitor<br/>(53342a8) cgroup + PSI -> status.json<br/>[NASADENÉ / AKTÍVNE]<br/>+ trvalá RAM história (C14)"]
    GUARD["collection-guard (53342a8)<br/>CPU PSI ≥20 % = STOP<br/>[FAILED 4.12. 21:57]"]
  end

  F -->|GET /odds/v1/changes| SCAN
  T -.->|GET /odds/v1/changes| SCAN
  GW -->|GET /odds/v1/changes| SCAN
  F -->|GET /odds/v1/changes| INSP
  GW -->|GET /odds/v1/changes| INSP
  MON -->|status.json| INSP
  GUARD -.->|BindsTo + live-approved| F
  GUARD -.->|BindsTo + live-approved| AUTO
  GUARD -.->|BindsTo + live-approved| GW
  GUARD -.->|BindsTo + live-approved| SCAN
```

### 2.2 Skutočný stav nasadenia a zjednotenie Git rodokmeňa

Produkcia na `proxmox2` dnes **nebeží z jedného commitu**, ale zo skladačky systemd drop-in súborov (až 7 vrstiev na službu). Lokálny hlavný checkout `/Users/nkubala/Projekty/surebet-scanner` ostáva nedotknutý na vetve `feat/tipsport-dashboard` (`72cdd8e`).

| Služba na `proxmox2` | Efektívna binárka (venv) | Efektívny kód (`PYTHONPATH` / `WorkingDirectory`) | Stav k 2026-12-05 (bez zmeny) |
|---|---|---|---|
| `surebet-server-collection-guard` | `current` (`53342a8`) | `current` (`53342a8`) | **failed** od 4.12. 21:57:48 CET (`CPU PSI some avg10 25,24 % ≥ 20 %`) |
| `surebet-server-fortuna` | `6c70d5184ddc` | `fortuna-prematch-ebca28049a42` (+ `FORTUNA_PREMATCH_MAX_RPS=10`) | inactive/dead (zastavené guardom) |
| `surebet-server-tipos` | `6c70d5184ddc` | `6c70d5184ddc` | inactive/dead + trvalý **`ACCESS-STOP`** (`302 → offline.etipos.sk`, nedotknuté) |
| `surebet-server-gateway` | `94223a52ead0` | `8055adb783da` | inactive/dead (zastavené guardom); `sites.json`: chance `denied`, tipsport `rate_limited`, doxxbet/stake `disabled` |
| `surebet-server-automat@prematch` | Node 22 | `8055adb783da/tools/bet365-cdp` | inactive/dead (zastavené guardom) |
| `surebet-server-scanner` | `6776d710485e` | `6776d710485e` | inactive/dead (zastavené guardom) |
| `surebet-server-inspector` | `6776d710485e` | `6776d710485e` | **active/running** (`:8790` UI/API, `:8791` push ingest; 4 GB RSS) |
| `surebet-server-monitor` | `current` (`53342a8`) | `current` (`53342a8`) | **active/running** (`surebet-host-status/1`) |

**Zjednotený integračný stav (hotové po Vlne 2A):**
- Vetva `integration/unified-baseline-2026-12` (`f7d4a0a`) spája všetky produkčné opravy (`8055adb` + `d92968c` + `7187405` + `3abdcd2` + `e588cf5` + `ebca280`).
- Vetva `feat/shared-core-contracts` (`5b37790`) doplnila kontrakty Vlny 0 (C1–C7, C13, `RouteRegistry`, JS foundation).
- **Integračná vetva `integration/wave2a-shared-core` (`6c7f0aa`, `/tmp/surebet-wave2a`)** čistým `--no-ff` zlúčením bez jediného konfliktu spája všetky 4 vetvy Vlny 1 (`feat/matching-identity-review` @ `f9eeb6e`, `feat/fortuna-v2-acquisition` @ `e754789`, `feat/nike-v2-acquisition` @ `03d434d`, `feat/tipos-v2-offline` @ `aea91c5`) a rieši všetky integračné CR závislosti.

---

## 3. Inventár duplikácií a stav po Vlne 2A

| Oblasť | Stav v produkcii (`proxmox2`) | Stav na `integration/wave2a-shared-core` (`6c7f0aa`) | Čo ostáva na Vlnu 2B / Vlnu 3 |
|---|---|---|---|
| **Kontinuita, `CLOCK_AHEAD_SEC`, `esport_game`** | `CLOCK_AHEAD_SEC` v 3 súboroch; `esport_game` bez kanonického prenosu | **[INTEGROVANÉ VO VLNE 2A]** `contract.py` + optimalizované `_as_map()` / `_availability_at()` v `bridge.py`; `Event.esport_game` kanonicky tečie z Fortuny/Niké cez `bridge.py` do `matcher.py` / `confidence.py` / `match_store.py`; SRL filter v adaptéroch aj bridge | Nasadenie vo Vlne 3 |
| **PREMATCH TTL (`max_age`)** | 7 rôznych TTL (120 s / 300 s / 360 s / 600 s / >2000 s) | **[INTEGROVANÉ VO VLNE 2A]** `PrematchFreshnessPolicy` (300 s / `legacy` default) napojené vo Fortune, Niké, Tipose aj `publication.py` | Aktivácia `unified_300s` až po nasadení a schválení vo Vlne 3 |
| **Boost a revalidácia (C4)** | Gateway bez `/odds/v1/boost`; `/api/ingest-verify` stub | **[INTEGROVANÉ VO VLNE 2A]** Natívne `refresh()` (Fortuna/Tipos), Gateway `/odds/v1/{boost,refresh}` + `/api/ingest-verify`, `main.mjs` → `NikeCollector.attachVerifyPoller(api)`, Scanner `_verify_ingest()` s `force_fresh` | Kalibrácia timeoutov na produkcii vo Vlne 3 |
| **Overlap prioritizácia (C3)** | Žiadny signál z Matchingu do kolektorov | **[INTEGROVANÉ VO VLNE 2A]** Producent `inspector/overlap_export.py` (`GET /api/overlap/v1` + atomický JSON) ↔ `OverlapConsumer` (súbor aj loopback HTTP URL cez `default_overlap_consumer()`) zapojený v Gateway, Fortune, Niké a Tipose | Zapnutie `--overlap-file`/`--overlap-url` v systemd jednotkách vo Vlne 3 |
| **Worker pool a blokácie (C5)** | Sériové slučky, 5× duplikovaný `blockedUntil` | **[INTEGROVANÉ VO VLNE 2A]** `PacedWorkerPool` (Python), `pool.mjs` (`K <= 8` v Niké), `blocked.mjs` s jednotnými numerickými HTTP kódmi (`401`/`403`/`407`/`429`) a `'challenge'` | Aktivácia `K > 1` po overení CPU PSI vo Vlne 3 |
| **Adaptívne tempo a konfigurácia (C6–C7)** | 6 fragmentovaných vrstiev + 7 systemd drop-inov | **[INTEGROVANÉ VO VLNE 2A]** `bookmaker_config.py`, `source_budgets.json` (vrátane operátorom atestovanej proxy autorizácie Tiposu), propagácia `authorization_kind`/`operator_desired_max_rps`/`technical_max_rps` cez `PoliteHTTP` → `AdaptiveRate`, Tipos `capabilities_override` (`fast_cycle_sec`, `page`, `exclude_srl`) | `surebetctl config` a konsolidácia systemd drop-inov vo Vlne 2B/3 |
| **Matching, Review Queue, `staleSister`, Deep Links** | Prázdny register (`recall 0 %`), 6 FP dier, bez Review Queue | **[INTEGROVANÉ VO VLNE 2A]** `wave1` profil, Sportradar kotvy, adaptívne učenie + karanténa, `sister_feeds.py`, `consistency.py` (20 pp), `review_queue.py` + `review_xlsx.py` + `Adapter.review_evidence()` + `submit_adapter_review_evidence()`, `/review.js` + `/api/review/*`, Deep Links L1 (Fortuna/Niké/Tipos) + Inspector UI | **Vlna 2B:** tlačidlo „Nahlásiť zlé párovanie“ v Inspectore, zobrazenie neistého settlementu s varovaním (teoretický ROI), ROI ≥ 20 % review flag |
| **Proxy (C8) a 10-min Outage Alerting (C11)** | Chýba proxy transport aj outage alerting | **[NEAKTÍVNE / PRIPRAVENÉ ROZHRANIE]** Konfiguračná schéma a fail-closed validácia tajomstiev v `bookmaker_config.py`; Tipos proxy autorizácia zaznamenaná (`operator_attested_proxy_authorized`), `ACCESS-STOP` zachovaný | **Vlna 2B:** plný fail-closed proxy transport (Python `PoliteHTTP` + izolácia browser/CDP), centrálny 10-min outage detektor (bez Telegramu) |
---

## 4. Cieľová inkrementálna architektúra

### 4.1 Princípy a rozsah prvej iterácie

1. **Prvá iterácia migruje výhradne 3 stávkovky: Fortuna, Niké a Tipos (Tipos 100 % offline).** Ostatné stávkovky (SynotTip, Tipsport, Chance, Stake, DOXXbet, Bet365) si v tejto iterácii zachovávajú doterajšie správanie bez redizajnu; architektúra ostáva otvorená ich migrácii v ďalšej iterácii.
2. **Zachovať `Collect all, classify few`** — zbierame všetky športy, zápasy, trhy a výbery; klasifikujeme len doložené trhy.
3. **Schválená výnimka SRL:** udalosti *Simulated Reality League* sa nezbierajú a na hranici kontraktu sú vyradené (`srl_excluded`).
4. **Žiadna migrácia jazyka ani plný SDK teraz:** Python a Node/JS ostávajú; v rámci runtimu zdieľame kód priamo, naprieč runtimami zdieľame presné kontrakty, schémy a offline konformančné testy.
5. **Čo ostáva bookmaker-špecifické:** endpointy, akvizičná stratégia, transportná špecifika, natívny parser a ID, klasifikácia trhov a settlement sémantika, zdrojové schopnosti a generovanie deep linkov.

### 4.2 Cieľový tok (zdieľané kontrakty nad existujúcou infraštruktúrou)

Voliteľný [kooperatívny PREMATCH](COOPERATIVE_PREMATCH.md) pridáva `surebet.coop` medzi lokálny export producenta a Scanner.
V základnom režime `coop/3` prideľuje výhradné prenájmy a spoločný rozpočet iba proxmox2, Mac mini má prednosť. Voliteľné prevzatie pri výpadku
delí prednosť po stávkovkách a pri strate spojenia necháva každému uzlu iba jeho podiel rozpočtu.
`surebet/coop/pause.py` obnovuje spoločné časovače podľa stávkovky a pôvodcu. `surebet/coop/stop.py` uchováva
trvalé zákazy oddelene. Aj pri chybe zápisu autorita odvolá prenájom a hlási STOP. Každý Scanner číta vlastný lokálny
OddsStore; význam trhu vyžaduje miestnu šablónu. Predvolene vypnuté, overené offline.

```mermaid
flowchart TB
  CFG["Centralizovaná konfigurácia<br/>bookmakers.json + source_budgets.json<br/>(vrátane Tipos operator_attested_proxy_authorized)<br/>[INTEGROVANÉ VO VLNE 2A — legacy default]"]
  CFG -.-> COL_PY
  CFG -.-> GW
  CFG -.-> SCAN
  CFG -.-> INSP

  subgraph Acquisition["Zber dát (1 rozpočet + AdaptiveRate + PacedWorkerPool / pool.mjs)"]
    COL_PY["Natívne adaptéry: Fortuna v2 + Tipos v2 (offline)<br/>PoliteHTTP (rate metadata) + PacedWorkerPool + refresh()<br/>+ OverlapConsumer + Adapter.review_evidence() + Deep Links L1<br/>[INTEGROVANÉ VO VLNE 2A; Tipos ACCESS-STOP zachovaný]"]
    AUTO_JS["CDP Automat: Niké v2 (ostatní bezo zmeny)<br/>adaptive-rate.mjs + pool.mjs (K<=8) + blocked.mjs (numeric HTTP)<br/>+ main.mjs -> attachVerifyPoller(api)<br/>[INTEGROVANÉ VO VLNE 2A]"]
    GW["CDP Gateway :8780<br/>OddsStore + /odds/v1/{boost,refresh} + /api/ingest-verify<br/>+ /api/ingest-wanted (OverlapConsumer file/URL)<br/>[INTEGROVANÉ VO VLNE 2A]"]
    AUTO_JS <-->|ingest + wanted + verify| GW
  end

  subgraph Core["Matching, Arbitráž, Review Queue a Deep Links"]
    SCAN["Scanner<br/>OddsStore (per-market TTL 300s / legacy) -> bridge (Event.esport_game)<br/>-> wave1 Matching (kotvy + učenie + karanténa) -> Arbitráž<br/>-> 20pp anomália + staleSister -> Revalidácia (C4) -> publication.validate()<br/>[INTEGROVANÉ VO VLNE 2A]"]
    INSP["Inspector :8790 (RouteRegistry + /review.js)<br/>Kvalita + Prenos + Review Queue (3 kategórie) + XLSX<br/>+ Deep Links UI + Overlap Export (/api/overlap/v1)<br/>[INTEGROVANÉ VO VLNE 2A]<br/>---<br/>Vlna 2B: Nahlásiť zlé párovanie + Neistý settlement UI +<br/>ROI ≥20% flag + 10-min Outage Alerting + Proxy C8"]
  end

  COL_PY -->|GET /odds/v1/changes| SCAN
  GW -->|GET /odds/v1/changes| SCAN
  COL_PY -->|GET /odds/v1/changes| INSP
  GW -->|GET /odds/v1/changes| INSP

  SCAN -->|POST /odds/v1/refresh & /boost<br/>(v rámci toho istého rate rozpočtu)| COL_PY
  SCAN -->|POST /odds/v1/refresh & /boost| GW

  INSP -->|surebet-overlap/1 (JSON / loopback HTTP)| COL_PY
  INSP -->|surebet-overlap/1 (JSON / loopback HTTP)| GW
```

Súbežné `GET /api/ingest-wanted` zdieľajú jeden výpočet a čas jeho začiatku (`at`).
Pred odoslaním brána znova načíta `sites.json`, vynechá zakázané stránky a neprenesie
fragment plánu do inej generácie. Výpočet nepredlžuje platnosť plánu: po 30 s bez
platného plánu automat zber zastaví. `GET /api/ingest-verify` nečaká na skladanie
plánov zdrojov. Štatistika ponúkaných výberov sa ráta zo snímky mimo zámku brány.

### 4.3 Kľúčové architektonické rozhodnutia (vrátane schválených úprav)

1. **Jednotné PREMATCH TTL = 300 s s trojstupňovou čerstvosťou `[IMPLEMENTOVANÉ VO VLNE 0 — režim legacy default]`:**
   - **Candidate freshness TTL (`300 s`):** maximálny vek per-market potvrdenia pre generovanie kandidátov.
   - **Collection refresh targets (`<< 300 s`):** horizontové ciele zberu chápané ako **kapacitne závislé ciele**, nie nepodmienené záruky (plánovač chráni background pred hladovaním, hlási zmeškané ciele a `capacity_insufficient`, nikdy neporušuje rate rozpočet).
   - **Publication verification freshness:** konfigurovateľné počiatočné hodnoty (`15 s` bez revalidácie, `30 s` max vek po revalidácii, `15 s` pre vysoko ziskových kandidátov, `4 000 ms` počiatočný refresh timeout — vyžaduje kalibráciu podľa architektúry zdroja).
     Vek nohy sa pri publikácii aj revalidácii počíta z aktuálneho potvrdenia trhu v OddsStore (`market.confirmed_at`, kontinuita, deadline zdroja), nie zo zamrznutého `quote.updated`/`expires` z času výpočtu kandidáta; offline validácia bez `current` ostáva na zamrznutých hodnotách.
   - **Prísna sémantika `confirmed_at`:** trh bez vlastného `confirmed_at` **nesmie automaticky zdediť `fixture.confirmed_at`**, pokiaľ nie je doložené, že dané pozorovanie tento trh skutočne potvrdilo (`header_only_confirm=True` blokuje dedenie; nepotvrdený trh nemôže byť publikovaný ako `VERIFIED`).
   - **Rekalkulácia z čerstvých dát:** samotný stav `status="refreshed"` nestačí; odpoveď musí obsahovať potvrdenie žiadaných trhov/výberov a Scanner vždy prepočíta arbitráž z aktualizovaných pozorovaní.

2. **Cenové anomálie, 3-stavový settlement a ručné opravy párovania `[INTEGROVANÉ VO VLNE 2B]`:**
   - **Nesúhlas favorita (`favourite_disagreement_pp = 20.0`):** konfigurovateľný signál anomálie, **nie trvalé zamietnutie** — príležitosť ostáva viditeľná v Inspectore, vyvolá čerstvú revalidáciu (`force_fresh=True`) a nevyriešené prípady idú do `odds_anomaly` Review Queue.
   - **ROI ≥ 20 % (`high_roi_review_threshold_pct = 20.0`):** samostatný príznak `"high_roi_review"` (oddelený od 20 p. b. nesúhlasu favorita a od 10 % `high_profit_recheck`). Príležitosť ostáva viditeľná s odznakom, automaticky sa zapíše do Review Queue (`category="odds_anomaly"`) a vynúti čerstvú revalidáciu (`force_fresh=True`). **Stále neexistuje žiadny maximálny povolený ROI limit.**
   - **3-stavová kompatibilita vyhodnotenia (`settlement_status`):** `compatible` (pri riadnom dohraní; v tenise a stolnom tenise zostáva upozornenie na neoverené pravidlá pri skreči), `unknown` (zostáva viditeľná s výrazným upozornením **„Potentially incompatible settlement rules“** a konkrétnym dôvodom; `actionable=False`) a `incompatible` (nikdy nie je akčný surebet; `actionable=False`).
   - **Ručné nahlásenie zlého párovania („Incorrect match“):** tlačidlo na každej karte príležitosti v Inspectore (`POST /api/arb/incorrect-match`) uloží celý prípad do `ReviewQueue`, zapíše `pair` override `verdict="different"` do `MatchStore` (blokuje okamžité znovuvytvorenie auto-učením v `observe_cross_book_events` bez zneplatnenia nesúvisiacich mapovaní) a okamžite zneplatní príležitosť.
   - **End-to-end revalidácia kurzov (`ArbRevalidator` + `Hub.refresh_market` + `Runner.refresh`):** pri objavení príležitosti (alebo po kliku „Overiť kurzy“) vyžiada cielený refresh postihnutých trhov cez `POST /odds/v1/refresh`, po potvrdení stiahne čerstvé kurzy, prepočíta profit a v UI jasne rozlišuje stavy `detected` → `refreshing` → `confirmed` / `invalidated` (s deduplikáciou, `fresh_enough` skratkou a 15 s ochranou pred slučkami).

3. **Zdieľaný 5-vrstvový model tempa a autorizácie `[INTEGROVANÉ VO VLNE 2A]`:**
   - Prísne oddeľujeme: (1) **autorizáciu zdroja** (Fortuna a Niké: `operator_attested_unrestricted`; Tipos: `offline_bulk_restricted` + **`proxy_authorization_kind: "operator_attested_proxy_authorized"`** na základe e-mailového súhlasu operátora, s aktívnym `ACCESS-STOP` zachovaným do Vlny 3), (2) **operátorský cieľový strop** (`desired_max_rps`: Fortuna/Niké `20.0`, Tipos `2.0`), (3) **technický strop** (`technical_max_rps`), (4) **naučené adaptívne tempo** (`current_rps` z `AdaptiveRate`) a (5) **skutočne namerané tempo** (`observed_rps`).
   - Žiadne vyššie tempo ani proxy sa neaktivuje v produkcii počas Vlny 2A; `AdaptiveRate`, pacing, backoff, `Retry-After`, `ACCESS-STOP` a host ochrany ostávajú povinné.
4. **Zdieľané bookmaker deep linky (3-úrovňový kontrakt `surebet-deeplink/1`) `[IMPLEMENTOVANÉ VO VLNE 0]`:**
   - Jednotný kontrakt (`surebet/ingestion/deeplink.py`) recyklujúci `Fixture.url` a natívne ID (`fixture_id`, `market_id`, `selection_id`) v troch úrovniach:
     - **Úroveň 1 — Odkaz na zápas (primárna požiadavka):** priame otvorenie zápasu v Inspectore bez ručného hľadania.
     - **Úroveň 2 — Odkaz na trh/výber:** kde ho stávkovka preukázateľne podporuje.
   - **Úroveň 3 — Predvyplnený tiket (betslip prefill):** overený import patrí iba akčnej arbitráži. Nezávislý pokus v klasickom Inspectore nie je overený import. Ani jedna cesta neprihlasuje používateľa a nepodáva stávky.
   - Povinná validácia HTTPS schémy, povolených domén stávkovky a odstránenie/zamietnutie akýchkoľvek tokenov, session ID či prihlasovacích údajov. Žiadne hádané URL; nepodporované úrovne sú explicitne označené.
   - **Klasický Inspector (`/#/arb`, PREMATCH):** `ArbSearch._record` číta aktuálnu natívnu udalosť podľa stávkovky, zdroja, zápasu a trhu. `deep_link.event_url` patrí iba konkrétnemu výberu v tomto trhu. `Lane.view` odkaz odoberie pri strate akčnosti. Karta kontroluje aj zhodu všetkých ID, potvrdenie, kompatibilitu vyhodnotenia a platnosť kurzu i identity pri kliknutí. Bez spoľahlivej trasy odporučí ručné hľadanie podľa tímov a času.
   - Na Macu použi tunel `ssh -N -L 127.0.0.1:18790:127.0.0.1:8790 proxmox2` (iba raz), v koreni projektu `uv run --no-project --python 3.13 --with playwright python tools/prefill.py` a otvor `http://127.0.0.1:18790/#/arb`. Pomocník počúva iba na `127.0.0.1:18791`, prijíma požiadavky z uvedeného pôvodu. Nie je súčasťou servera. Bez neho fungujú samostatné odkazy na zápasy.
   - **Kontrola v profile** (`/hud`) otvorí presne overený detail v podpísanom Google Chrome pre macOS. Profil na stávkovku: `~/.config/surebet-private/prefill/<book>` (0700), bez TCP ladiaceho portu. Prihlásenie, výber aj podanie robíš sám. Prehliadač môže uchovať reláciu do jej expirácie. Pomocník nekliká do tiketu ani ho nevymaže. Po prihlásení alebo navigácii môže byť potrebné zavrieť okno a znova overiť ponuku. Pri odmietnutí prístupu nepokračuj.
   - **R9: ručná kontrola.** Filter zhody začína na 0 %. Aktívne príležitosti rozlišujú overenie identity a pravidiel. Čakajúce a iba zachytené kandidáty nie sú potvrdené. `estimated` s čerstvou alokáciou do `manual_review_until` nie je garancia. PREMATCH Telegram predvolene varuje pri každej neoverenej osi (`TELEGRAM_MANUAL_REVIEW=0` ponechá iba plne overené). Vyžaduje úspešnú revalidáciu, nezmenené ceny, platné časy a kladnú alokáciu; nekompatibilné pravidlá sú zakázané. Deduplikácia v procese: 60 minút na kľúč a natívne nohy. Pri ROI od 10 % najviac 15 s, od 20 % aj nové potvrdenie po požiadavke.
   - **R10: vklad PREMATCH.** Na serveri Inspector aj Scanner čítajú `SUREBET_OWNER_STAKE_FILE=/var/lib/surebet-server/inspector/owner-stake.json` (`total_stake`, prvé nastavenie 50 €). Pri spustení hľadania uloží Inspector zadaný vklad 1 až 1 000 000 € atómovo. Pri obnove vynechať parameter `stake`, neprepisovať súbor starou konfiguráciou. Scanner načíta hodnotu raz na sken. Neplatný alebo chýbajúci nastavený súbor neznamená návrat na 100 €. Bez tejto premennej je predvolená hodnota z `config.TOTAL_STAKE`. LIVE má pôvodné nastavenia.
   - **R10: výnimka z deduplikácie.** `TELEGRAM_ROI_JUMP_DELTA_PCT` je prírastok v percentuálnych bodoch (predvolene 3; neplatná alebo nekladná hodnota vypne výnimku). Základom je posledná úspešne odoslaná ROI, nie predchádzajúci sken. Počas 60 minút treba nové potvrdenie každej nohy po odoslaní, novšiu revalidáciu a rovnaký kľúč aj natívne výbery. V režime `TELEGRAM_MANUAL_REVIEW` platí výnimka aj pre kladný prepočítaný odhad so správnym rozdelením aktuálneho vkladu. Správa naďalej varuje pred neoverenými pravidlami alebo zápasom. Nekompatibilné pravidlá výnimku vylučujú. `telegram` v stave hľadania počíta pokusy, úspechy, chyby, potlačenia a dôvody odmietnutia počas behu procesu.
   - **R12: dve otázky o vyhodnotení.** `settlement_tiers.completed` porovnáva pravidlá pri normálnom dohraní v pôvodnom formáte. Potrebuje doložený šport, zdroj, typ, periódu, výber a čiaru. Napríklad 1X2 v riadnom čase je iný trh než víťaz vrátane predĺženia. `postponement` samostatne porovnáva odklad a prerušenie. Pri `different` môže jedna stávkovka vrátiť vklad a druhá započítať prehru. Zhoda jednej lehoty nepotvrdzuje celé pravidlá. Aktívna karta, nové záznamy Inspectora a Telegram ukazujú obe osi; pri chýbajúcich dôkazoch zostáva príslušná os neoverená. Plná garancia potrebuje okrem doterajších podmienok obe osi overené; preukázaný rozpor v dohranom trhu blokuje aj ručnú výstrahu.
   - **R12: neúspešné overenie.** Trvanie volania zberača ani čas dokončenia nie sú časom potvrdenia ceny. Pri zlyhaní sa vek počíta od poslednej skutočnej pečiatky. Ďalší sken môže zachovať úspešný dôkaz iba pri pôvodnej snímke alebo presnej zmene času potvrdenej týmto overením, s nezmenenou epizódou, rozpočtom, pravidlami, natívnymi nohami a cenami. Obdobie platnosti sa tým nepredlžuje.
   - **R10: meranie.** Čas `check_ms` v denníku Inspectora končí pred čítaním kontrolnej snímky. Dvojice `wall/cpu_ms` sú uplynutý čas a CPU daného vlákna, nie dva sčítateľné intervaly. Obsluha žurnálu a synchronizácia prevádzkových údajov prebiehajú pred odberom vstupnej snímky.
   - Hodnotenie pravidiel a zápasu na aktívnej karte aj v histórii pridáva záznam do `arb_feedback.sqlite3` vedľa aktívnej histórie. Poznámka je voliteľná, bez tajomstiev. Nezapisuje do registra ani do pravidiel. `scan_combination_absent` znamená, že kombinácia už nebola v skene, nie dôkaz konkrétnej zmeny kurzu. Revalidácia meria čakanie, volanie zberača a celok v ms; čakanie nohy môže zahŕňať predošlú nohu.
   - **Otvoriť obe nohy naraz** (`/hud-pair`) kontroluje obe nohy jednej aktuálnej epizódy a spúšťa okná súbežne bez klikania do tiketu. Neoverené pravidlá alebo tímy skontroluj v oboch oknách. Chýbajúcu trasu hľadaj ručne. Na rozdiel od overeného importu sa tým nežiada vynútená revalidácia.
   - Pre otvorenie profilu, `/hud` aj `/hud-pair` platí voliteľný `~/.config/surebet-private/prefill/proxy.json` (vlastník používateľ, `chmod 600`, adresár 0700). Napríklad `{"default":"https://USER:PASS@proxy.example:443","Tipos":8899,"Stake":"direct"}`. `default` alebo `_default` nahradí trasu pre všetkých šesť profilov, kým ju neprepíše `FortunaSK`, `NikeSK`, `Tipos`, `Synottip`, `Stake` či `TipsportSK`. `null` alebo `"direct"` znamená bežnú trasu. Číslo je už bežiaci lokálny port. URL (špeciálne znaky kóduj percentami) môžeš nahradiť objektom `{"type":"https","host":"proxy.example","port":443,"username":"USER","password":"PASS"}`. Pri `http` nie je Basic na ceste k proxy šifrovaný. Chrome dostane iba port 127.0.0.1. Chybnú konfiguráciu alebo spojenie oprav, neexistuje priama záloha. Po nastavení vypni alebo odstráň FoxyProxy. Pred ukončením pomocníka zavri okná.
   - Na podporovanom trhu zobrazuje karta návrh z overenej alokácie aj ostatné nohy. Číta viditeľný tiket bez odosielania účtu alebo kurzu serveru. Pri zmene kurzu, nezhode, nejasnosti či uplynutí platnosti nevychádzaj z pôvodného návrhu. **Ručný záznam v BetTrackeri** prenesie cez fragment natívne údaje vybranej nohy. Domácich, hostí a výsledok doplň v poradí Inspectora alebo cieľovej operácie. Stávkovka môže uvádzať opačné poradie. Pred potvrdením skontroluj obe mená aj výsledok. Skutočný kurz, sumu a prijatie zadávaj iba podľa dokladu. Otvorenie nezapisuje tiket. Pri nepodporovanej trase vrátane MonacoBet vyhľadaj zápas ručne.
   - Po súhlase pomocník vyžiada `POST /api/arb/revalidate` s `force=true`. Porovná epizódu, generáciu overenia, identitu a kurzy všetkých nôh s potvrdenou alokáciou. Pri zmene alebo expirácii obnovte zoznam. Overená akcia je dostupná len pri podporovaných trhoch. Nepoužíva importný odkaz na nahradenie tiketu.
   - **Arbitráže → Profil Chrome → Otvoriť profil** funguje aj pri nule príležitostí. Lokálny `/profile` otvorí iba pevnú domovskú stránku vybranej stávkovky. Prihláste sa ručne a pred kontrolou tiketu zatvorte okno. **Test HUD (ukážka)** otvorí cez `/preview` v samostatnom dočasnom Chrome lokálnu kartu s vymyslenými údajmi. Odkaz na BetTracker zobrazí formulár len na čítanie, bez odomknutia účtu či zápisu.
   - Historické kurzy sú iba na čítanie. **Skúsiť predvyplniť tiket** ostáva mimo histórie pri aktuálnych kandidátoch. Po súhlase volá lokálne `/attempt`. Pomocník číta iba `GET /api/arb/leg` (aktuálna natívna ponuka). Nevolá revalidáciu, nemení stav ani históriu. Ak chýba identita, otvorí iba zápas alebo ponuku na ručné hľadanie. Pri LIVE otvorí iba ponuku.
   - Starý kurz nebráni pokusu. Ak zápas, trh a výber jednoznačne sedia, pomocník môže použiť zobrazený kurz aj po zmene oproti snímke. Ak sa cena zmení medzi odčítaním a kliknutím, neklikne. Výsledok odlíši cenu na stránke, potvrdený obsah tiketu a neistý výsledok. Pôvodný výpočet už nemusí platiť. **Otvoriť zápas** nikdy nepridáva výber.
   - **Predvyplniť ako hosť** (`/prefill`) a `/attempt` používajú pre šesť zdrojov Chrome for Testing v novom dočasnom profile. Predvolená verzia je 159.0.8154.59 v súkromnom adresári pomocníka, inú zvolíš cez `CHROME_FOR_TESTING` (absolútna cesta k binárke). Iba hosťovské okná Stake a Tipsport používajú lokálny port CDP s kontrolou procesu, ostatné okná používajú súkromné spojenie cez Playwright. Nepoužíva vaše karty. Pred ďalším pokusom na rovnakej stávkovke zatvorte jeho okno. Obe akcie čakajú na konkrétny kurz a prázdny tiket. Výber kliknú najviac raz. Úspech vyžaduje viditeľný riadok so správnym zápasom, trhom, výberom a cenou aj dostupné pole vkladu. Pri neistom výsledku skontrolujte otvorené okno. Odmietnutie ponuky alebo tiketu pokus zastaví. Samotná 403 obrázkov z `/imgproxy/` na Tipsporte a 401 overenia prihlásenia či detailov účtu hosťa na Fortune nie sú odmietnutím ponuky.
   - **Niké a Tipos:** pri jednoznačnom zápase, trhu, hranici, výbere a živom kurze môže hosť pridať aj handicap alebo súčet. Na Tipose sa môže prepnúť sekcia Handicap, Góly alebo Body. V hosťovskom okne môže pomocník odmietnuť nepovinné cookies. Karta pri pokuse porovná pôvodný kurz Inspectora s tiketom. Cena na stránke sama o sebe neznamená pridaný výber. Pokus bez overenej alokácie neponúka vklad ani záznam do BetTrackera.
   - Pri zapnutom predvyplnení vkladu (`prefill_stake_input=true`) môže pomocník na overenom tikete zadať sumu. V odpovediach `/prefill`, `/hud` a pri jednotlivých nohách `/hud-pair` znamená `stake_prefill.typing_started=true`, že sa zápis začal. Ak zároveň platí `filled=false`, suma môže byť v poli. Vklad skontrolujte ručne a tiket nepodávajte. Rovnaké upozornenie nesie aj `message`, ktorú zobrazuje hlavná karta.
   - Pomocník **neprihlasuje ani nepodáva stávku**. Skontrolujte aj prípadný predvolený vklad a po prihlásení opäť výber aj kurz. Hosť používa rovnaké pravidlá `proxy.json` ako profil. Iba pri priamej trase Tiposu môže `TIPOS_TEST_CONNECT_PORT` určiť lokálny testovací port. Limit pre odpoveď proxy na CONNECT je 7 s, na úvodné načítanie detailu Niké a Tiposu 12 s. Pri chybe načítania sa okno uvoľní. Zatvorením hosťovského okna zanikne dočasná relácia. Pred ukončením pomocníka zatvorte jeho okná. Konfigurácia produkčných zberačov sa nepoužíva.
   - Spúšťajte iba na dôveryhodnom Macu. Kontrola pôvodu chráni pred inými webmi, neoveruje identitu lokálnych procesov.

   | Stávkovka | Priamy zápas | Trh na stránke | Predvyplnenie | Anonymný test 12. 12. 2026 |
   |---|---|---|---|---|
   | Fortuna | SEO cesta + `?filter=all&tab=offer` | Počet setov v zápase | Natívne ID udalosti, trhu a výberu, kontrola ID na tikete | Corinthians Guarulhos – S.Jose dos Campos, viac ako 4,5 za 2,90 |
   | Niké | `/tipovanie/zapas/{sportEventId}` | Zápas | Detail ponuky, Bet ID a kód výberu aj v riadku tiketu | Nemecko – Francúzsko, remíza 8,00 |
   | Tipos | `/zapas/{Id}c{CategoryId}` | Zápas (19) | Natívny kľúč v DOM | Namiesto zápasu stránka údržby `blog.etipos.sk`; bez kliku, tiket neoverený |
   | SYNOTtip | `/zapas/{Id}c{CategoryId}` | Zápas (19) | Odmietnutie voliteľných cookies, presný `oddKey` | Nemecko – Francúzsko, remíza 9,17 |
   | Stake | Vyhľadávanie Sportsbook, presná cesta ligy a zápasu | Total Sets (314) | Jednoznačný názov trhu, strana a hranica, pri odlišnom mene aj odkaz z tiketu | Volei Guarulhos – Sao Jose Dos Campos, Under 4.5 za 1,57 |
   | Tipsport | Vyhľadávanie tímu, `match.url` + `/co-sa-tipuje` | Výsledok zápasu | ID výberu, trhu a zápasu v `content\|\|ODD` a `oppRow` | Nemecko Ž – Francúzsko Ž, Francúzsko Ž 1,67 |

   Tabuľka zachytáva konkrétne pokusy cez **Skúsiť predvyplniť tiket** v klasickom Inspectore, nie všetky trhy ani záruku arbitráže. Na Stake používa tiket meno Corinthians/Guarulhos, overené odkazom na rovnaký zápas. Vklad môže byť prednastavený stávkovkou. Zachovanie výberov po prihlásení nie je overené.

5. **Overlap signál, Refresh/Boost, `staleSister`, Review Queue + XLSX, Proxy a Outage Alerting `[INTEGROVANÉ VO VLNE 2B]`:**
   - **Overlap (`surebet-overlap/1`):** Inspector (`overlap_export.py`) posiela Fortune, Tiposu a Gateway priority jednotlivých zápasov cez súbor alebo lokálne HTTP. C3 neuvádza členov skupiny ani fázu zápasu.
   - **Poradie neklasifikovaných trhov** (`market_prioritizer.py`): `verified` vyžaduje overenú skupinu zo spoločného resolvera alebo explicitne dodanú overenú skupinu. Heuristické zhody aj samostatné zápasy s príznakom C3 ostávajú `ambiguous`. Overené prekrytie vyžaduje danú rodinu trhov aspoň v dvoch nezávislých rodinách stávkoviek v tej istej overenej skupine. Zhoda názvov nepotvrdzuje pravidlá vyhodnotenia.
   - **Refresh/Boost (`/odds/v1/boost`, `/odds/v1/refresh`, `/api/ingest-verify`):** plne prepojené z Inspectora (`ArbRevalidator` → `Hub.refresh_market`), Scannera (`main._verify_ingest` → `Runner.refresh`), Gateway a zberačov (Fortuna, Niké, Tipos).
   - **`staleSister` (C9) & Review Queue + XLSX (C10):** `ReviewQueue` prijíma hlásenia „Incorrect match“, vysoké ROI ≥ 20 % aj `market_review` dôkazy z Fortuny, Niké a Tiposu (`sync_ops_review_evidence`, `POST /api/review/ingest-evidence`); XLSX export/import s náhľadom, validáciou, ochranou proti vzorcom a audit logom.
   - **Per-bookmaker fail-closed proxy (C8):** centrálne uložené v `proxies.json` (0644) + `proxy_secrets.json` (0600, redigované vo všetkých logoch a API), konfigurovateľné v Inspectore pod kartou **`#/proxy`** (`GET /api/proxies`, `POST /api/proxies/save`, `POST /api/proxies/test`), vynútené fail-closed v `PoliteHTTP` (`trust_env=False`) aj v Node/CDP (`Target.createBrowserContext` + `Fetch.authRequired`). Tipos má zaznamenané operátorom poskytnuté e-mailové oprávnenie na proxy (`operator_attested_proxy_authorized`) pri zachovaní `ACCESS-STOP`.
   - **Centrálne notifikácie výpadkov iba v Inspectore (C11):** `OutageMonitor` (`surebet/inspector/outages.py`, `/api/outages`, `/api/outages/ack`, horná lišta `#outage-bar`) — 10-minútový prah (600 s), deduplikácia, trvalý `ACCESS-STOP` bez spamu, notifikácia obnovy s trvaním, **žiadny Telegram**.
---

## 5. Klasifikácia inkrementality a aktuálny stav komponentov

| Komponent | Klasifikácia | Stav po Vlne 2A |
|---|---|---|
| Zjednotený základ (`integration/unified-baseline-2026-12` @ `f7d4a0a`) | **Zlúčenie existujúcich opráv** | **[INTEGROVANÉ VO VLNE 2A]** (`6c7f0aa`) |
| `surebet-odds/1` (`contract.py`, `store.py`, `bridge.py` + `Event.esport_game` + `_as_map()` optimalizácia) | **Rozšíriť existujúce** | **[INTEGROVANÉ VO VLNE 2A]** (`6c7f0aa`) |
| `PrematchFreshnessPolicy` (`freshness.py`) + napojenie v Fortune, Niké, Tipose, `publication.py` | **Extrahovať malý komponent** | **[INTEGROVANÉ VO VLNE 2A]** (`legacy` default) |
| Centralizovaná konfigurácia (`bookmaker_config.py`, `source_budgets.json`, `bookmaker-config.mjs`) + `PoliteHTTP` rate metadata + Tipos proxy autorizácia | **Migrovať postupne** | **[INTEGROVANÉ VO VLNE 2A]** (legacy fallback default) |
| Overlap producent (`overlap_export.py`) ↔ konzument (`overlap.py` file + loopback HTTP, `overlap.mjs`) | **Extrahovať malý komponent** | **[INTEGROVANÉ VO VLNE 2A]** (`6c7f0aa`) |
| Refresh & Boost (`refresh.py`, `wire.py`, `cdp_gateway`, `main.mjs` → `NikeCollector.attachVerifyPoller`, Fortuna/Tipos `refresh()`) | **Rozšíriť existujúce** | **[INTEGROVANÉ VO VLNE 2A]** (`6c7f0aa`) |
| Worker pool & blokácie (`transport/pool.py`, `pool.mjs`, `blocked.mjs` numerické HTTP kódy) | **Extrahovať malý komponent** | **[INTEGROVANÉ VO VLNE 2A]** (`6c7f0aa`) |
| Matching `wave1`, Sportradar kotvy, adaptívne učenie/karanténa, `staleSister`, 20 pp anomaly, Review Queue + XLSX + `Adapter.review_evidence()`, `/review.js`, Deep Links L1 + UI | **Rozšíriť / extrahovať** | **[INTEGROVANÉ VO VLNE 2A]** (`6c7f0aa`) |
| Fortuna v2, Niké v2, Tipos v2 (offline) akvizičné vylepšenia | **Rozšíriť adaptéry** | **[INTEGROVANÉ VO VLNE 2A]** (`6c7f0aa`; Tipos 100 % offline) |
| **Vlna 2B:** E2E revalidácia (`revalidator.py`, `Hub.refresh_market`, `Runner.refresh`), „Incorrect match“ + Review Queue sync (`fortuna`/`nike`/`tipos`), 3-stavový settlement + ROI ≥ 20 % review, stupňovaná Niké 1X2/DC konzistencia, fail-closed per-bookmaker proxy (`proxy.py`, `proxy.mjs`, `#/proxy`), Inspector-only 10-min outage alerting (`outages.py`, `#outage-bar`) | **Rozšíriť (Vlna 2B)** | **[INTEGROVANÉ VO VLNE 2B]** (`integration/wave2b-shared-core`) |
| **Vlna 3:** Jeden čistý release na `proxmox2` a priame praktické testovanie v produkčnom Inspectore | **Nasadenie** | **[PRIPRAVENÉ NA VLNU 3]** (po schválení operátorom) |
| Migrácia zvyšných 6 stávkoviek (SynotTip, Tipsport, Chance, Stake, DOXXbet, Bet365), `surebetctl config` CLI, plná C12 telemetria, prepis JS↔Python, odstránenie legacy `providers/` | **Odložiť na neskôr** | **[ODLOŽENÉ]** |

### Opakované čítanie PREMATCH

V Inspectore číta pár `(stávkovka, zdroj)` prvý export, ktorý ho ohlásil.
Kým ho ponúka viac exportov, `duplicate_producer` blokuje použitie kurzov.
Po odobratí z úspešného katalógu, odstránení exportu alebo zabudnutí zdroja
`Hub` pridelí čítanie prvému dostupnému nástupcovi v poradí konfigurácie.
Pri odovzdaní zahodí staré duplicity nedostupných exportov. Ak niet nástupcu,
pár zostane voľný do ďalšej úspešnej ponuky. Do prijatia úplnej snímky slúžia
pôvodné dáta iba na diagnostiku a kontrolu LIVE zápasov. Pri nedostupnom
vlastníkovi prúdov `prematch` a `prematch-cdp` sa hodinová lehota na zabudnutie
ráta od poslednej dávky. Ak po zabudnutí predchodcu ešte neprišla prvá dávka,
rozhoduje posledný úspešný katalóg vlastníka. Dostupnému vlastníkovi zostáva
pár aj bez prvej dávky. Oneskorené dáta, chyby aj zabudnutie kontrolujú
vlastníka a počet jeho odobratí pod zámkom trackera.

Scanner a Inspector majú oddelené úložiská aj pamäte výpočtov. Pri čítaní vektora
`vectors.decode` vytvorí z hlavičky každého riadka nový `Fixture`. Po úspešnom
dekódovaní všetkých trhov riadka ich doň vloží a rovnakú n-ticu uloží ako
základ ďalšej delty. Predtým odovzdané zápasy nemení.

`Hub` Inspectora otvára jednu `History` na stávkovku. Pred zverejnením zmien zapíše `History`
do SQLite `meta.active`. Pri vypínaní Hub zastaví príjem a pod zámkom trackera počká na rozpracovanú dávku.
Po dopísaní fronty sa `issued`, prípadné diery pri diskovej pauze a odstránenie značky potvrdia naraz.
Ak značka ostala, štart zmení epochu a v rovnakej transakcii uloží do `meta.breaks` posledné známe
číslo pred prerušením. `since` oddelí dávky aj po ďalšom čistom reštarte. Zápis, retencia aj zatvorenie
overujú vlastníka priamo v transakcii. Staršie súbory bez značky pokračujú s pôvodnou epochou.
[Kontrakt kurzora](SHARED_CONTRACTS.md#prematch--výpočet-a-história-r5).

Pri prijatí obsahu `OddsStore` priradí zápasu lokálnu revíziu spolu s epochou a poradím dávky
producenta (rovnako po vektorovom prenose). Potvrdenie ju mení, prázdny heartbeat
nie. `bridge` oddelí nemenné riadky cien od času, dokedy zdroj smie mlčať.
Zmena tejto hranice nemení pôvodný pohľad ani neobnovuje potvrdenie trhov.
Zlúčená skupina číta tie isté objekty kurzov ako pôvodné zdroje, pri úprave
zoznamov sa od nich oddelí. Zmiešané alebo meniteľné dáta idú plným porovnaním.

Scanner počíta `books` z konečných riadkov kurzov bez tvorby objektov `Quote`.
Každý kurz má vlastnú váhu aj pri rovnakom čase. Pri výmene strán, vnorenej
skupine alebo prvej knihe v skupine použije zlúčený pohľad, aby zachoval
poradie kníh aj prípadné kolízie pri prevode kľúčov.

Pri nezmenenej projekcii `ArbMemo` kontroluje poradie a orientáciu zdrojov,
revíziu registra, hranicu každého zdroja, každú expiráciu aj každý vekový limit.
Rovnosť je ešte platná. Prechod jednej hranice ani krok času späť nesmie zakryť
zmenu ďalšej. Nová projekcia má vlastné číslo aj po čiastočnom vypršaní ponuky.

Po zmene člena jednoduchej skupiny sa podpisy čítajú priamo z riadkov cien
v poradí zdrojov. Výmena strán, vnorené pohľady a prázdne riadky vyžadujú
zlúčený pohľad. Čítače zdieľajú najviac 2 048 nemenných jednoduchých významov
trhov, nie ich identifikátory, kurzy ani časy potvrdenia.

Pri diagnostických skupinách Inspectora platia rovnaké pravidlá prepočtu.
Zdieľajú nemenné ceny, nie dôkaz identity. Diagnostika zostáva neoverená
aj pri zásahu do pamäte a nohy odkazujú na kurzy aktuálneho pohľadu.

Pri výpočte počtu spoločných rodín trhov číta Inspector knihy priamo
z natívnych riadkov. Pri výmene strán alebo vnorených skupinách používa
zlúčený pohľad. Výsledok určuje prioritu, nie platnosť kurzu.
Pri `no_offered_selection` a `combo_only` po kontrole času môže `bridge`
znovu použiť prehľad len do najbližšej expirácie vrátane zamietnutých trhov.
Táto hranica neskracuje platnosť iných kurzov. `clock_ahead` sa prepočíta vždy.

Pre každú dráhu Inspectora `ArbMemo` porovnáva obsah a aktuálnu platnosť
kurzov, nie samotný posun času potvrdenia. Výsledok vždy viaže na aktuálne
nohy. Zmena rodín ruší pamäť výpočtu. Samostatný zdroj s datovanými kurzami
sa preskočí len v numerickom hľadaní; evidencia identity a jej veto zostávajú.
`modes.last_batch` používa čas z aktívnej dráhy, nie staršiu vzorku kvality.

**Inspector → Server** (`#server`, Obsidian): pri `--operator-origin` zbiera
`ResourceDiagnostics` na pozadí stav hosta, služby a profily. `BackupMonitor`
nezávisle sleduje zmeny archívu a v izolovanom procese overuje najnovšiu zálohu.
`GET /api/resources` vráti poslednú vzorku aj pri viacerých otvorených kartách.
Panel obnovuje údaje iba počas zobrazenia. [Kontrakt a konfigurácia](SHARED_CONTRACTS.md#diagnostika-servera).

### 5.1 Aktívne arbitráže vs. História (Inspector, záložka Arbitráž)

- **Overené:** príležitosti dráhy A Inspectora (`/api/arb` → `opportunities`), so stavom overenia, vkladmi a akciami ako doteraz.
- **Čaká na overenie:** `/api/arb` → `pending` (`ArbSearch._pending`). `ArbHistory.active_records` vyberie najviac 200 najnovších aktívnych epizód Scannera v TTL (`MAX_ODDS_AGE_MIN`, inak 300 s). Pred limitom vylúči skupiny (`group_key`) z pamäte dráhy A aj z histórie Inspectora v rovnakom okne, vrátane zamietnutých. Každá noha musí byť práve teraz v natívnej ponuke za rovnaký kurz v TTL. LIVE sa vynecháva. Karta je bez vkladov a akcií, s upozornením na neoverené párovanie a pravidlá.
- **Read-only čítanie:** `GET /api/arb/pending` vracia `{now, running, pending}` rovnakým výpočtom, ale bez revalidácie a bez zápisu histórie (`ArbSearch.pending_view`). `GET /api/arb` nie je read-only – proxy a redizajn majú pre čakajúce používať `/api/arb/pending`. `pending[].actionable` aj `publication_verified` sú vždy `false`.
- **Scanner životný cyklus** (`surebet/scanner_arb_history.py` `_apply`): kandidát, ktorého sken našiel, ale overenie/publikačná kontrola ho zatiaľ nepotvrdila, ostáva **aktívny** (`publication_verified=false`, dôvod „Čaká na overenie…“), nie `rejected`. Koniec (`ended`) nastane až keď ho ďalší sken nenájde. Riadny quiesce cez control socket (`_quiesce_and_drain` → po dokázanom draine `interrupt_run_history`) uzavrie aktívne epizódy **iba vlastného behu** ako `interrupted` (novší beh nedotknutý, opakovanie no-op). Pri páde/holom SIGTERM ich uzavrie až štartová recovery ďalšieho Scannera; dovtedy kandidát po TTL (300 s) zmizne z Aktívnych a v Histórii sa objaví až po reštarte – nikdy však nie je akčný. Publikačné rozhodnutia Scannera sa nemenia.
- **systemd stop Scannera** (`deploy/systemd/surebet-server-scanner.service`): `ExecStop` zavolá `surebet.scanner_control` s 80 s na dobeh skenu a zápisu; klient overuje PID, čas štartu, `INVOCATION_ID` a `SO_PEERCRED`. Chýbajúci alebo nulový PID či chýbajúci socket sa preskočí. `/usr/bin/timeout` ohraničuje klienta na 90 s (+2 s na ukončenie). Pri neúspechu stop pokračuje cez `SIGINT`; systemd má na ukončenie po signáli 120 s. Kontrola histórie pri uzatváraní používa dôkaz o už dokončenom draine, nespúšťa ďalší drain. **SIGKILL/pád:** živý proces už nemožno zastaviť cez socket. Zotavenie pri ďalšom štarte uzatvorí osirotené epizódy Scannera; predpokladá jedinú inštanciu Scannera pre danú databázu. Ochrana novšieho behu v riadnom `ExecStop` je samostatná: uzatvára iba identifikátor vlastného behu.
- **Redizajn** (`surebet/inspector/redesign`, typovaný proxy): sekcia „Čaká na overenie Inspectorom“ číta výhradne `GET /api/arb/pending` (bez fallbacku na `/api/arb`), mimo zoznamu overených, bez vkladov/odkazov/akcií, LIVE nikdy; štítok „Neoverené“ a varovania pri `settlement != verified` alebo `identity_verified != true`. Archív číta `/api/arb/history/browse` (ukončené skupiny).
- **História:** predvolený filter `state=terminated` = skupiny bez práve aktívnej epizódy (ukončené aj prerušené). Ostatné filtre: `all`, `active`, `invalid`, `interrupted`. `GET /api/arb/history/episode` číta metadáta, počet a stranu prechodov z jednej snímky SQLite. Ďalšia požiadavka pokračuje za kurzorom `[at, id]` a môže už vidieť nové zápisy.
- **`/api/arb/history/recent`:** na samostatnom spojení `mode=ro` vo WAL sa posledné terminálne prechody vypočítajú raz pre počet aj stránku. TEMP tabuľka s dvojicami ID patrí jedinému čítaniu; pri chybe ju odstráni rollback alebo zatvorenie spojenia. Zdieľané spojenie, `:memory:`, režim mimo WAL a transakcie volajúceho používajú dva pôvodné dotazy bez dočasnej tabuľky.

---

## 6. Čo úmyselne NEZAVÁDZAME (ochrana proti over-engineeringu)

- **Žiadny nový message broker (Redis/Kafka/RabbitMQ) ani nová mikroslužba.**
- **Žiadny prepis Node/CDP do Pythonu ani naopak** a **žiadny redizajn zvyšných 6 stávkoviek** v tejto iterácii.
- **Žiadny maximálny povolený ROI limit ani slepé zahadzovanie pri nesúhlase favorita.**
- **Žiadne automatické podávanie stávok, prihlasovanie ani hádané deep-link URL.**
- **Žiadne automatické obnovenie `ACCESS-STOP`, žiadna zmena produkcie, žiadne živé požiadavky na stávkovky a žiadna aktivácia 300 s TTL ani 20 RPS v produkcii.**

## R16 · Ručná príprava tiketu

Scanner aj Inspector čítajú `total_stake` z toho istého `SUREBET_OWNER_STAKE_FILE`. Vlastník v Inspectore uloží cez `POST /api/arb/start` vklad a celé `execution` naraz. Zmena samotného vkladu zachová pravidlá. Počiatočné nastavenie: 25 € spolu, 15 € na nohu, 4 prijaté tikety denne, 08:00–22:00 Europe/Bratislava, bez denného stropu v EUR a odstupu (0), iba dve nohy. Vypnutie filtra ukáže aj trojice. Reštart nie je reset.

V BetTrackeri sa každý prijatý tiket počíta raz. Dvojica potrebuje dve voľné miesta. Denný, obrat podľa prijatých vkladov, nie rezervácií. Čas posledného prijatia sa nepreruší polnocou. Na tom istom zápase sa porovnáva smer na tej istej stávkovke. Opačný smer blokuje prípravu, neporovnateľný vyžaduje kontrolu. Bez sprístupnenej účtovnej knihy nemožno overiť osobné čerpanie ani vystavenie. `--bettracker-backups` zostáva podmienkou ostrého zápisu.

Ledger, časovač a CLI zdieľajú `bettracker_backup._locked_snapshot`. `bettracker_backup_limits` uchováva
pokusy pri zdroji a samostatný doklad pre každý cieľ (zariadenie a inode adresára). Nový Ledger drží
výlučný `.writer.lock` a spolu so zálohami zdieľaný `.lock`, ktorý vylučuje starý Inspector. Pri výmene
dokladu Ledger pod zámkami overí jeho zhodu so zdrojom a najnovšou kópiou bez ďalšej publikácie.
[Limity a prechod zo starej verzie](redesign-bettracker-api.md#zálohy-pred-nasadením).

Alternatíva s rôznymi stávkovkami musí prejsť vlastným overením. Poradie podľa `static/assisted.js` vyjadruje podmienky storna, nie záruku. `static/execution.js` je spoločná kalkulačka pre Inspector a lokálny HUD. Strop 4,13 € dovolí navrhnúť najviac 4 celé eurá. Už prijatú sumu nemení. Pri zmene kurzu skontroluj oba scenáre vrátane najhoršieho výsledku. Záporný alebo nulový výsledok nie je surebet. Podanie, overenie prijatia a prípadné storno robí človek.

`GET /api/arb-analytics` číta históriu na vyžiadanie bez spúšťania revalidácie. ROI príležitostí nie je účtovný zisk. Súkromný denný prehľad používa samostatné rozhranie BetTrackera; nezverejňuje zostatky v stave arbitráží.

## Pilot · história revalidácie PREMATCH

`GET /api/pilot/history?status=DETECTED` zobrazuje detekcie dráhy A. `repeats` počíta
snímky, `first_at` a `last_at` ohraničujú ich interval. Mikrorežim počas `refreshing`
stiahne predchádzajúci dôkaz a čaká na nový pre oba výbery. V2 odovzdá aktuálny nález
priamo dispečerovi. Revalidácia pre Inspector a históriu pokračuje nezávisle.
V `DETECTED` a `SKIP` sa pri rovnakej cene, poradí, smere a konfigurácii za každú
nohu zachová najnovšie skutočné potvrdenie. Oneskorená snímka ho neprepíše.
`AUTO · ENDED` označuje zmenu ceny, `CENSORED` administratívny koniec a `INTERRUPTED`
prerušenie bez preukázanej zmeny ceny. `DRY_RUN_COMPLETE` a `HEDGED` sa vyhodnocujú
oddelene. `ended_before_submit` počíta všetky tri druhy ukončenia raz za epizódu
bez podania alebo dokončeného DRY. Výsledok pokusu a jeho čas ukončenia určuje `result` a
`finished_at`; ďalšia obnova kurzov ho nemení.

Diagnostiku sprístupní iba parameter `include_revalidations=1`. Každých 256 zápisov
sa odstránia úlohy staršie ako 30 dní a ponechá sa najviac 100 000 najnovších úloh.
Pole `revalidations` pri detekcii obsahuje posledných 20 úloh tej istej epizódy
od najnovšej (`revalidations_more` označuje staršie). Všetky uložené úlohy sú
v `pilot_state.sqlite3` v tabuľke `pilot_revalidations` podľa `episode_id`,
`requested_at` a `generation`. `timings` obsahuje časy požiadavky, prevzatia a
dokončenia, čakanie vo fronte, čas zberačov a celkové trvanie. `legs` obsahuje
stav a časovanie každého výberu, `reason` dôvod výsledku. Úloha, ktorú počas
spracovania nahradila novšia generácia, končí ako `superseded`. Aj oneskorený výsledok
patrí pôvodnej epizóde a sám osebe neoprávňuje vykonanie pokusu. Staršie záznamy
`AUTO · SKIP · revalidation_pending` ostávajú bez spätnej rekonštrukcie.
