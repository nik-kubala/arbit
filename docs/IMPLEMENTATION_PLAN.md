# Koordinačný a implementačný plán (`IMPLEMENTATION_PLAN.md`)

**Verzia:** 2.0 — aktualizované po dokončení **Vlny 2A (Shared Core Integration)** (2026-12-05)  
**Nadväzuje na:** `ARCHITECTURE.md` a `SHARED_CONTRACTS.md` (v `/Users/nkubala/Projekty/surebet docs/`).  
**Aktuálny stav:** Vlna 0, všetky štyri workstreamy Vlny 1 aj integrácia **Vlny 2A sú dokončené a otestované offline**. Nasleduje **Vlna 2B** (dokončenie zdieľanej funkcionality) a **Vlna 3** (nasadenie a priame testovanie v produkčnom Inspectore; samostatná Vlna 2C bola zrušená).

---

## 1. Dokončené základy: Vlna 0, Vlna 1 a Vlna 2A — **HOTOVO**

| Fáza / Workstream | Vetva | Nemenný Commit SHA | Worktree adresár | Stav a overenie |
|---|---|---|---|---|
| **Vlna 0 — Zjednotený základ** | `integration/unified-baseline-2026-12` | `f7d4a0a397c46cf84692ece9e0dee552eee94121` | `/tmp/surebet-unified-baseline` | HOTOVO — všetky produkčné opravy zlúčené |
| **Vlna 0 — Kontrakty C1–C7, C13** | `feat/shared-core-contracts` | `5b377907e7624d69e6031f7f9f26220c5308bc7f` | `/tmp/surebet-shared-core` | HOTOVO — základ pre Vlnu 1 |
| **Vlna 1 — Matching & Arbitrage** | `feat/matching-identity-review` | `f9eeb6e6c978e8c99e6ad3ce97003f9fbcd53b11` | `/tmp/surebet-ws-matching` | HOTOVO a zlúčené do Vlny 2A |
| **Vlna 1 — Fortuna** | `feat/fortuna-v2-acquisition` | `e754789ddbc7857fded6e664f9cabec36201d11d` | `/tmp/surebet-ws-fortuna` | HOTOVO a zlúčené do Vlny 2A |
| **Vlna 1 — Nike** | `feat/nike-v2-acquisition` | `03d434db85c885c817720f3e6b1a36541045b166` | `/tmp/surebet-ws-nike` | HOTOVO a zlúčené do Vlny 2A |
| **Vlna 1 — Tipos (offline)** | `feat/tipos-v2-offline` | `aea91c59a4990e425ebdec33612c3b7583c6edc8` | `/tmp/surebet-ws-tipos` | HOTOVO a zlúčené do Vlny 2A (100 % offline) |
| **Vlna 2A — Integrácia (ZÁKLAD PRE VLNU 2B)** | **`integration/wave2a-shared-core`** | **`6c7f0aa11bffbd9064e8b395cbc32c4b1376c145`** | **`/tmp/surebet-wave2a`** | **HOTOVO** — čistý `--no-ff` merge bez konfliktov + vyriešené CR + Python 3.11/3.14 + Node 22 + izolované demo zelené |

- Lokálny checkout `/Users/nkubala/Projekty/surebet-scanner` (`feat/tipsport-dashboard` @ `72cdd8e`) ostal **nedotknutý**.
- Produkcia `proxmox2` aj `surebet_miro` ostali **striktne read-only**; `/var/lib/surebet-server/tipos/ACCESS-STOP` ostal **nedotknutý**; nebola vygenerovaná **žiadna** živá požiadavka na stávkovky.

## 2. Matica vlastníctva (Workstream Ownership Matrix)

**Tvrdé pravidlo:** Žiadny mutovateľný súbor nesmie mať dvoch paralelných vlastníkov. **Prvá migrácia adaptérov sa týka iba Fortuny, Niké a Tiposu (offline); SynotTip, Tipsport, Chance, Stake, DOXXbet a Bet365 sa v tejto iterácii neredizajnujú.**

| Workstream | Výlučne vlastnené moduly / súbory | Zdieľané kontrakty (vlastníctvo) | Závislosti a hranice |
|---|---|---|---|
| **0. Shared Core & Integration** | **Vlna 0 (HOTOVÉ @ `5b37790`):** `surebet/bookmaker_config.py`, `surebet/source_budgets.json`, `surebet/ingestion/{contract,adapter,store,bridge,wire,runtime,freshness,overlap,refresh,deeplink,tests_shared_contracts}.py`, `surebet/ingestion/fixtures/{adaptive_rate_vectors,overlap_signal_fixture}.json`, `surebet/ingestion/transport/{rate,pool}.py`, `surebet/cdp_gateway/gateway.py`, `surebet/inspector/server.py` (`RouteRegistry`), `tools/bet365-cdp/{bookmaker-config,pool,blocked,overlap,plan,test-shared-contracts}.mjs`. **Vlna 2 (ODLOŽENÉ po Vlne 1):** `transport/proxy.py`, `http.py` proxy, `inspector/outage.py`, `surebetctl config`, plná C12 telemetria. | Vlastní C1, C2 (politika/store/bridge), C3 (konzument), C4 (wire/gateway/RemoteAdapter/JS poller), C5, C6, C7, C8 (Vlna 2), C11 (Vlna 2), C12, C13 (schéma/validátor) | Jediný smie meniť `surebet/ingestion/*`, `surebet/bookmaker_config.py`, `surebet/source_budgets.json`, `surebet/cdp_gateway/gateway.py`, `tools/bet365-cdp/{main,plan,adaptive-rate,pool,blocked,overlap,bookmaker-config,traffic,cdp}.mjs` |
| **1. Matching & Arbitrage** | `surebet/matcher.py`, `surebet/identity.py`, `surebet/match_store.py`, `surebet/match_profiles.py`, `surebet/incremental_match.py`, `surebet/arbitrage.py`, `surebet/publication.py`, `surebet/consistency.py`, `surebet/settlement*.py`, `surebet/sister_feeds.py` `[NOVÉ]`, `surebet/review_queue.py` `[NOVÉ]`, `surebet/review_xlsx.py` `[NOVÉ]`, `surebet/inspector/{arb,compare,confidence,arb_history,overlap_export}.py`, `surebet/inspector/static/*` (Review Queue + Deep-Link UI), `surebet/main.py` (iba `_verify_ingest` / revalidácia + `_resolve`) | Vlastní C2 (`publication.py` 30 s + anomaly gate), C3 (producent `surebet-overlap/1`), C4 (Scanner orchestrácia), C9 (`staleSister`), C10 (`Review Queue + XLSX`), C13 (zdieľané Inspector UI pre deep linky) | Registruje svoje Inspector endpointy cez `RouteRegistry` z Vlny 0 (bez úpravy dispatch jadra v `server.py`); nezasahuje do `surebet/bookmakers/*`, `gateway.py` ani JS |
| **2. Fortuna** | `surebet/bookmakers/fortuna/*` (`adapter.py`, `mapping.py`, `tests.py`, `INTEGRATION.md`, `COVERAGE.md`, `VERIFICATION.md`) a `surebet/fortuna/*` (`prematch.py`, `model.py`, `tests_prematch.py`) | Konzumuje C1–C7, C13; vlastní Fortuna endpointy, `TYPE_RULES`, cielený overview, `esport_game`, SRL filter, `refresh()`, CPU/JSON optimalizáciu, Fortuna Deep Links (L1, voliteľne L2/L3) | Zmeny zdieľaných závislostí (`requirements.txt`, `semantics.py`) koordinovať so Shared Core; nesmie meniť `surebet/ingestion/*` |
| **3. Nike** | `surebet/bookmakers/nike/*` (`mapping.py`, `cdp_source.py`, `adapter.py`, `tests.py`, `INTEGRATION.md`, `COVERAGE.md`, `VERIFICATION.md`), `tools/bet365-cdp/nike.mjs`, `tools/bet365-cdp/test-nike.mjs` | Konzumuje C1–C7, C13; vlastní paralelný detail pool (`pool.mjs`), ne-dátumové listovanie, `betCount<=1`, `age/goal` + `overlap`, `min_multiple`, `esport_game`, SRL filter, C4 `verify` handler, Niké Deep Links (L1, voliteľne L2/L3) | **Nesmie meniť `gateway.py` ani `tools/bet365-cdp/{main,plan,adaptive-rate,pool,blocked,overlap,tipos,stake,doxx,tipsport}.mjs`** |
| **4. Tipos (STRIKTNE OFFLINE)** | `surebet/bookmakers/tipos/*` (`adapter.py`, `client.py`, `mapping.py`, `tests.py`, `INTEGRATION.md`, `COVERAGE.md`, `VERIFICATION.md`, offline fixtures) | Konzumuje C1–C7, C13; vlastní dvojvrstvový PREMATCH plánovač (`GameIds` + full s aditívnym zlúčením a per-market `confirmed_at`), `PAGE 100→200–300`, `refresh()` cez `GetWebStandardEventExt`, RAM `_items`, SRL filter, Tipos Deep Links (L1 z uchovaných dôkazov, 100 % offline) | **100 % OFFLINE**; **`ACCESS-STOP` nedotknutý**; nesmie implementovať `staleSister` (Matching) ani outage alert (Shared Core) |

---

## 3. Sekvencovanie vĺn (Vlna 2A → Vlna 2B → Vlna 3)

```mermaid
flowchart LR
  W0["Vlna 0: Shared Core [HOTOVO @ 5b37790]"]
  W1["Vlna 1: Matching + Fortuna + Nike + Tipos [HOTOVO]"]
  W2A["Vlna 2A: Integrácia [HOTOVO @ 6c7f0aa]<br/>čistý merge 4 vetiev + CR +<br/>Python 3.11/3.14 + Node 22 zelené"]
  W2B["Vlna 2B: Dokončenie zdieľanej funkcionality<br/>(základ: 6c7f0aa)<br/>Proxy C8 + Outage C11 + Inspector UI<br/>(mismatch button, neistý settlement, ROI ≥20%)"]
  W3["Vlna 3: Nasadenie a priame testovanie<br/>v produkčnom Inspectore<br/>(1 release bez drop-inov, Tipos proxy po schválení,<br/>kalibrácia 300s TTL; bez Vlny 2C)"]

  W0 --> W1 --> W2A --> W2B --> W3
```

---

## 4. Vlna 2A — Zhrnutie integrácie (DOKONČENÉ @ `6c7f0aa`)

- **Zlúčenie bez konfliktov:** Všetky štyri vetvy Vlny 1 boli zlúčené cez `--no-ff` do `integration/wave2a-shared-core` (`/tmp/surebet-wave2a`) bez jediného git konfliktu (`064a304`, `09d7888`, `df2c2f6`, `9c91797`).
- **Vyriešené integračné CR a rozhrania (`6c7f0aa`):**
  1. `Event.esport_game` + kanonická propagácia cez `bridge.native_event()` do `matcher.py` / `match_store.py` / `confidence.py` (Fortuna CR-MA-1).
  2. Hot-path optimalizácia `contract.py` + `bridge.py` (`_as_map()`, jedno `_availability_at()` namiesto dvojitého volania) (Matching CR-1).
  3. `OverlapConsumer` rozšírený o loopback HTTP URL (`GET /api/overlap/v1`) + `default_overlap_consumer()`, napojený v Inspectore, Gateway (`--overlap-file`/`--overlap-url`), Fortune a Tipose (Matching CR-5).
  4. `tools/bet365-cdp/main.mjs` odovzdáva `api` do `nikeLoop()` → `NikeCollector.attachVerifyPoller(api)` aktívne obsluhuje `/api/ingest-verify` (Nike CR-1).
  5. `tools/bet365-cdp/blocked.mjs` normalizuje HTTP status kódy na numerické `int` (`401`/`403`/`407`/`429`) a `'challenge'` ako reťazec (Nike CR-2).
  6. `PoliteHTTP` propaguje `rate_authorization_kind` / `rate_operator_desired_max_rps` / `rate_technical_max_rps` do `AdaptiveRate` (len pri centrálnej konfigurácii; zachováva legacy snapshot kľúče) (Fortuna CR-SC-2).
  7. `source_budgets.json` + `bookmaker_config.py` evidujú Tipos operátorom atestovanú proxy autorizáciu (`operator_attested_proxy_authorized`) pri zachovaní `ACCESS-STOP`; `tipos/adapter.py:build()` číta `capabilities_override` (`fast_cycle_sec`, `page`, `exclude_srl`) (Tipos CR-1/CR-2).
  8. `Adapter.review_evidence()` + `TiposAdapter.review_evidence()` + `submit_adapter_review_evidence()` v `review_queue.py`; `inspector/server.py` servuje `/review.js` (Matching CR-3, Fortuna CR-SC-4, Tipos CR-3).
  9. `surebet/tests.py` registruje `wave1_matching_tests.run()` a `wave2a_integration_tests.run()` (Matching CR-2).

---

## 5. Vlna 2B — Dokončenie zdieľanej funkcionality (základ: `6c7f0aa`)

Základná vetva pre Vlnu 2B: `integration/wave2a-shared-core` @ **`6c7f0aa11bffbd9064e8b395cbc32c4b1376c145`**.
Nasledujúce aktualizované požiadavky nahrádzajú akékoľvek staršie konfliktné návrhy:

### 5.1 Aktualizované produktové požiadavky (záväzné pre Vlnu 2B)

1. **Ručné nahlásenie zlého párovania v Inspectore:**
   - Na každej relevantnej arbitrážnej príležitosti v Inspectore pridať tlačidlo **„Nahlásiť zlé párovanie“**.
   - Kliknutie zavolá nový endpoint (cez `RouteRegistry`, napr. `POST /api/review/report-mismatch`) a vytvorí perzistentný záznam v `Review Queue` (`category="identity"`) s natívnymi ID, názvami zápasov, matching dôkazmi a kontextom.
   - Nahlásené mapovania prechádzajú existujúcim životným cyklom karantény a review a musia byť opraviteľné cez existujúci **XLSX export/import**.
   - **ZRUŠENÉ:** Neplánovať samostatný manuálny audit všetkých automaticky naučených aliasov.

2. **Viditeľnosť neistej kompatibility settlementu v Inspectore:**
   - Matematicky ziskoví kandidáti s neistou kompatibilitou pravidiel vyhodnotenia musia ostať **viditeľní v Inspectore** (nie ticho skrytí).
   - Zobraziť jasné varovanie, že pravidlá vyhodnotenia môžu byť nekompatibilné a že vypočítaný **ROI je teoretický**.
   - Zahrnúť dôkazy neistoty a trhov do Review Queue workflow.
   - Jasne ich odlíšiť od overených (`VERIFIED`) akčných arbitráží.
   - **Zachovať vylúčenie** preukázateľne nekompatibilných kombinácií z akčných arbitráží.

3. **Cenové anomálie — prah ROI ≥ 20 %:**
   - Podozrivé príležitosti ponechať viditeľné na kontrolu a revalidáciu (nikdy automaticky nemazať).
   - Vypočítaný **ROI ≥ 20 %** musí vyvolať dodatočnú kontrolu / review signál (samostatný dôvod, napr. `roi_ge_20pct`).
   - **Zachovať striktné oddelenie** tohto prahu ROI ≥ 20 % od 20-percentuálno-bodového signálu nesúhlasu favorita (`favourite_disagreement_pp = 20.0`). Stále neexistuje žiaden maximálny povolený ROI limit.

4. **Skutočná fail-closed proxy transportná integrácia (C8) vrátane Tiposu:**
   - Tipos má operátorom atestovanú e-mailovú autorizáciu prístupu cez proxy (`proxy_authorization_kind: "operator_attested_proxy_authorized"` v `source_budgets.json`).
   - Vo Vlne 2B implementovať reálny proxy transport (`surebet/ingestion/transport/proxy.py`, napojenie do `PoliteHTTP` s `trust_env=False`, HTTP/SOCKS5, fail-closed bez tichého fallbacku na direct, redakcia tajomstiev v logoch/diagnostike, izolácia browser/CDP kontextu pre nezávislé smerovanie per stávkovka).
   - **Všetky testy proxy vo Vlne 2B sú offline (loopback mock proxy).** Reálna konfigurácia proxy, obnova prístupu Tiposu a odstránenie `ACCESS-STOP` patria až do Vlny 3.

### 5.2 Zvyšné zdieľané komponenty Vlny 2B

5. **Centrálne prevádzkové stavy a 10-min Outage Alerting (C11):** `surebet/inspector/outage.py` + `GET /api/outages` (stavy `HEALTHY`/`DEGRADED`/`STALE`/`BACKOFF`/`BLOCKED`/`ACCESS_STOP`/`DISABLED`, alert po ~10 min neočakávaného výpadku, deduplikácia, recovery, potlačenie pre `ACCESS-STOP` a `DISABLED`, rozlíšenie prázdnej ponuky od stale; Telegram ostáva vypnutý).
6. **`surebetctl config` a zjednotená telemetria (C7 / C12):** `export-current`/`validate` + `/api/telemetry/summary` (odlíšenie počtov trhov a výberov, atribúcia zdieľaných zdrojov).
7. **Konzistencia `book_family()` a drobný dlh z Vlny 1:** prípadné doplnenie `orjson`/`brotli` ak sa potvrdí potreba v profile, finálna kontrola `book_family()` proti arbitráži v rámci tej istej stávkovej skupiny.

---

## 6. Vlna 3 — Nasadenie a priame testovanie v produkcii (bez Vlny 2C)

- **Samostatná Vlna 2C (rozsiahly offline benchmark / dlhodobý shadow) bola zrušená.** Primárne praktické vyhodnotenie prebehne priamo nad bežiacim produkčným Inspectorom po dokončení Vlny 2B.
- **Postup nasadenia vo Vlne 3 (vyžaduje explicitné schválenie operátorom):**
  1. Zjednotenie 7-vrstvových systemd drop-inov na `proxmox2` do jedného čistého releasu (`surebet-release`).
  2. Konfigurácia `SUREBET_OVERLAP_FILE` / `SUREBET_OVERLAP_URL` medzi Inspectorom, Gateway, Fortunou a Tiposom.
  3. Aktivácia profilu `wave1`, inicializácia/migrácia perzistentného registra a overenie CPU PSI na `proxmox2` pred zvýšením paralelného Niké poolu (`K > 1`).
  4. Samostatné schválenie a aktivácia proxy konfigurácie pre Tipos + ľudské odstránenie `/var/lib/surebet-server/tipos/ACCESS-STOP`.
  5. Riadené prepnutie `prematch_policy_mode = "unified_300s"` a priebežná kalibrácia timeoutov revalidácie priamo v Inspectore.
  6. **Rollback:** jediný symlink/release návrat bez straty dát v `match_registry.sqlite3` a `collection-quality.sqlite`.

---

## 7. Register odloženého refaktoringu (budúce iterácie mimo Vlny 2B/3)

1. Migrácia zvyšných 6 stávkoviek (SynotTip, Tipsport, Chance, Stake, DOXXbet, Bet365) na nové kontrakty a prípadné Tipsport deep linky po vyriešení 429.
2. Plný interný Bookmaker SDK, odstránenie legacy `surebet/providers/*`, port `feat/inspector-redesign`, Niké/Fortuna LIVE aktivácia, čistenie starých worktrees.

---

## 8. Archív: Handoffy Vlny 1 (DOKONČENÉ a zlúčené v `6c7f0aa`)
---

### Handoff 1: Matching & Arbitrage

- **Presný otestovaný základný commit:** `5b377907e7624d69e6031f7f9f26220c5308bc7f` (vetva `feat/shared-core-contracts`).
- **Vetva a worktree:** `git worktree add -b feat/matching-identity-review /tmp/surebet-ws-matching 5b377907e7624d69e6031f7f9f26220c5308bc7f`
- **Súbory vlastnené týmto workstreamom:**
  - `surebet/matcher.py`, `surebet/identity.py`, `surebet/match_store.py`, `surebet/match_profiles.py`, `surebet/incremental_match.py`
  - `surebet/arbitrage.py`, `surebet/publication.py`, `surebet/consistency.py`, `surebet/settlement*.py`
  - `surebet/sister_feeds.py` `[NOVÉ]`, `surebet/review_queue.py` `[NOVÉ]`, `surebet/review_xlsx.py` `[NOVÉ]`
  - `surebet/inspector/{arb,compare,confidence,arb_history,overlap_export}.py` (`overlap_export.py` `[NOVÉ]`), `surebet/inspector/static/*` (Review Queue + Deep-Link UI)
  - `surebet/main.py` (výlučne `_verify_ingest` / revalidácia + `_resolve`)
- **Zdieľané rozhrania DOSTUPNÉ HNEĎ (implementované vo Vlne 0 @ `5b37790`):**
  - `surebet/ingestion/contract.py`: `CLOCK_AHEAD_SEC`, `market_confirmed_at()`, `market_confirmation_trusted()`, `market_min_multiple()`, `selection_min_multiple()`, `is_srl_fixture()`.
  - `surebet/ingestion/freshness.py`: `PrematchFreshnessPolicy` (`candidate_ttl_sec=300`, `publish_fresh_without_reval_sec=15`, `publish_max_age_sec=30`, `high_profit_publish_max_age_sec=15`, `refresh_timeout_ms=4000`, `favourite_disagreement_pp=20.0`), `requires_fresh_confirmation(force_fresh, anomaly_reasons)`, `check_publish_freshness()`.
  - `surebet/ingestion/refresh.py` + `wire.py` (`RemoteAdapter.refresh_request()` / `.refresh()`): `RefreshRequest(force_fresh=..., anomaly_reasons=...)`, `RefreshResult(matched_markets, matched_selections, fresh_confirmation_obtained, markets)`.
  - `surebet/ingestion/overlap.py`: schéma `surebet-overlap/1` (`SCHEMA = "surebet-overlap/1"`, `OverlapEntry`, `OverlapConsumer`, fixture `surebet/ingestion/fixtures/overlap_signal_fixture.json`).
  - `surebet/ingestion/deeplink.py`: `DeepLinkCapabilities`, `DeepLinkTarget`, `DEFAULT_CAPABILITIES`, `validate_bookmaker_url()`, `resolve_deep_link(bookmaker, fixture, market=..., selection=..., verified=...)`.
  - `surebet/inspector/server.py`: `server.routes` (`RouteRegistry.add_get()` / `add_post(..., raw_body=True)` s podporou XLSX uploadov do 16 MiB) — registruj nové `/api/review/*` a `/api/overlap/v1` routy bez prepisovania jadra `server.py`.
  - `surebet/bookmaker_config.py`: `load_bookmaker_config()` (globálne nastavenia `freshness`, `revalidation`, `overlap_priority`).
- **Zvyšné implementačné požiadavky (VŠETKY povinné — zachovaný plný rozsah):**
  1. **Validované externé kotvy identity a oprava 6 FP dier (P1–P2):**
     - Tvrdé veto `unknown vs B/reserve/youth/women` pre team kind, `RIVAL`/`CITY` vetá, a tvrdá dimenzia `esport_game` (`Fixture.extra["esport_game"]`) — zachovať všetkých 31 B-only TRUE párov.
     - Rozšíriť `_AUDITED_SPORTRADAR` o `NikeSK` (`nike-betradar`) a `Synottip` (`synottip-statistics`) s trojstavovou `dt` logikou; pridať bootstrap pre 4 386 kotiev (`dt=0 s`) cez `import_verified_bindings()`.
  2. **Perzistentné identity účastníkov a súťaží, bezpečné učenie a karanténa (P4–P7):**
     - **Overené párovanie aj BEZ externých event ID** (nikdy neobmedzovať `verified` párovanie len na udalosti s externou kotvou; zároveň **nikdy nepovoliť samotnú fuzzy podobnosť** na vytvorenie overenej identity!).
     - Bezpečné automatické učenie (`learn_alias_from_corrob` v2: `K >= 2` časovo oddelených zápasov proti rôznym súperom + nezávislá koroborácia; žiadny auto-publish pre unseen účastníkov).
     - **Karanténa konfliktov a revokácia mapovaní** (okamžitá karanténa pri 1. konflikte + čistá revokácia).
     - **Kamarátových ~619 aliasov výlučne ako bootstrap návrhy** (do Review Queue / návrhovej tabuľky, **NIKDY nie ako automaticky dôveryhodné mapovania**).
     - **Športovo a kontextovo viazaný rozsah aliasov** (žiadne globálne cross-sport aliasy; negatívne testy `Lokomotiv≠Lokomotiva`, `Sparta≠Spartak`, `Kolín≠Köln`, nikdy nepárovať live `start == null`).
  3. **Nesúhlas favorita (20 p. b.) a politika cenových anomálií (SCHVÁLENÁ ÚPRAVA):**
     - Konfigurovateľný prah **20 percentuálnych bodov** porovnateľnej no-vig implikovanej pravdepodobnosti (`PrematchFreshnessPolicy.favourite_disagreement_pp = 20.0`) ako **signál anomálie**, nie bezpodmienečné zamietnutie.
     - Pri dosiahnutí/prekročení (aj pri iných cenových anomáliách): ponechať príležitosť viditeľnú v Inspectore, označiť ju ako **čakajúcu na dodatočné overenie** (jasne odlíšenú od `VERIFIED`), vyvolať cielenú čerstvú revalidáciu s **`force_fresh=True`** (obchádza 15 s `fresh_enough` skratku!), zaznamenať dôkazy anomálie a poslať pretrvávajúce/nevyriešené prípady do **Odds Anomaly Review Queue**.
     - Ak čerstvé zdrojové pozorovania ceny potvrdia a prejdú všetky povinné kontroly identity, settlementu a publikácie, príležitosť **ostáva platná napriek cenovému rozporu**. **Nezavádzať žiaden maximálny povolený ROI arbitráže.**
  4. **Revalidácia a finálna validácia publikácie (C2 + C4):**
     - Prepojiť Scanner `_verify_ingest()` na `RemoteAdapter.refresh_request()` (`POST /odds/v1/refresh`), overiť zhodu `matched_markets`/`matched_selections` a **vždy prepočítať arbitráž z reálne aktualizovaných pozorovaní** (nie len zo `status="refreshed"`).
     - V `publication.py` vynútiť `check_publish_freshness()` (dôveryhodné per-market `confirmed_at`, 30 s / 15 s pri aktivácii, žiadna publikácia pri neoverenej alebo nepotvrdenej nohe), `kickoff-span`, settlement kompatibilitu a kontinuitu. Zachovať `legacy` režim ako predvolený.
  5. **Zdieľaný `staleSister` a konzistencia cien (C9):**
     - Implementovať `surebet/sister_feeds.py` (prvý pár `Tipos ↔ Synottip`, konfigurovateľné vzťahy bez hardcodovania, len pri overenej identite zápasu/trhu a časovom zarovnaní; vyvolá `force_fresh` revalidáciu, nikdy slepo nezamieta). Integrovať s `consistency.py`, `arbitrage.py` a `publication.py`.
  6. **Zdieľaná Review Queue (3 kategórie) + XLSX Export/Import (C10):**
     - Migrácia `match_store.py` v29 (kategórie `identity`, `market_classification`, `odds_anomaly`, stabilné `review_id` + `revision`, `dedup_key`, `impact_score`, ohraničený `raw_excerpt <= 2 KB`), `surebet/review_queue.py` (`submit()`, dedup, retencia) a `surebet/review_xlsx.py` (čiastočné vyplnenie, preview + dry-run A/B dopad, conflict/dedup detekcia, explicitné potvrdenie, transakčná idempotentná aplikácia, audit história, prísna sanitizácia vzorcov/makier, **tvrdý zákaz prepisu `observed_odds`**).
     - Pripojiť endpointy `/api/review/*` cez `RouteRegistry` a pridať jednotnú kartu v Inspector UI.
  7. **Overlap Priority Export (C3):**
     - Implementovať `surebet/inspector/overlap_export.py` publikujúci `surebet-overlap/1` (atomický JSON + `GET /api/overlap/v1` cez `RouteRegistry`), `bookmaker_count` podľa `book_family`, `identity_confidence`, `identity_provenance`, `compatible_market_families`, `active_arb_candidate`.
  8. **Zdieľané Inspector Deep-Link UI (C13):**
     - Integrovať `resolve_deep_link()` do Inspector arb modelu a pridať jedno zdieľané vykreslenie odkazov na nohách arbitráže (Level 1 otvoriť zápas, Level 2 ak podporovaný, Level 3 betslip prefill výlučne pre `VERIFIED` príležitosti; nepodporované úrovne explicitne označené; žiadne hádané URL).
  9. **Profilovanie CPU Inspectora:**
     - Diagnostikovať a znížiť p50 8,17 s (6,85 s CPU) pri spracovaní vstupu v Inspectore (dodržať SQLite `json_group_array` pravidlo pre všetky nové endpointy).
- **Odložené závislosti:** Plné proxy C8 a 10-min outage alert C11 (Vlna 2 Shared Core); `esport_game` z Fortuny/Niké (dovtedy testovať syntetickými fixtures); aktivácia `unified_300s` v produkcii.
- **Vlastnené inými workstreamami (NESMIE meniť ani duplikovať):** `surebet/bookmakers/*`, `surebet/fortuna/*`, `surebet/ingestion/*`, `surebet/bookmaker_config.py`, `surebet/cdp_gateway/gateway.py`, `tools/bet365-cdp/*`, proxy, outage alerting; nesmie zapínať `MATCH_TIER3`.
- **Povinné testy:** Python 3.11 + 3.14 (`python -m surebet.tests`, `surebet.inspector.tests`, `tests_shared_contracts`) + nové offline testy pre: 6/6 FP opráv bez straty 31 B-only TRUE párov, verified matching bez externých ID, zákaz fuzzy-only verified, 619 aliasov ako proposals, karanténa/revokácia, 20 pp anomaly → `AWAITING_VERIFICATION` + `force_fresh` + valid po čerstvom potvrdení (bez max ROI), `staleSister` offline replay, XLSX round-trip/partial/conflict/idempotency/formula-macro sanitization/zákaz prepisu kurzov, `overlap_export` (overenie `OverlapConsumer`), Inspector Deep-Link render (Level 3 blokovaný pri `verified=False`).
- **Obmedzenia nasadenia:** Len lokálna vetva/worktree; žiadny push/merge/deploy; produkcia `proxmox2` a `surebet_miro` read-only; žiadne živé dotazy; `MATCH_TIER3=false`; Telegram vypnutý.

---

### Handoff 2: Fortuna

- **Presný otestovaný základný commit:** `5b377907e7624d69e6031f7f9f26220c5308bc7f` (vetva `feat/shared-core-contracts`, už obsahuje `7187405`, `3abdcd2`, `e588cf5`, `ebca280` aj `6776d71`).
- **Vetva a worktree:** `git worktree add -b feat/fortuna-v2-acquisition /tmp/surebet-ws-fortuna 5b377907e7624d69e6031f7f9f26220c5308bc7f`
- **Súbory vlastnené týmto workstreamom:**
  - `surebet/bookmakers/fortuna/*` (`adapter.py`, `mapping.py`, `tests.py`, `INTEGRATION.md`, `COVERAGE.md`, `VERIFICATION.md`)
  - `surebet/fortuna/*` (`prematch.py`, `model.py`, `tests_prematch.py`)
- **Zdieľané rozhrania DOSTUPNÉ HNEĎ (implementované vo Vlne 0 @ `5b37790`):**
  - `surebet/bookmaker_config.py`: `load_bookmaker_config().get("fortuna")` (režim `legacy` default, `desired_max_rps=20.0`, `source_authorization.authorization_kind="operator_attested_unrestricted"`, `technical_max_rps=20.0`, konfigurovateľný `workers` a `capabilities_override`).
  - `surebet/ingestion/freshness.py`: `PrematchFreshnessPolicy` (`effective_candidate_ttl()`, `target_for_horizon()`).
  - `surebet/ingestion/overlap.py`: `OverlapConsumer`, `select_capacity_aware_batch()`, `CapacityAssessment`, fixture `surebet/ingestion/fixtures/overlap_signal_fixture.json`.
  - `surebet/ingestion/transport/pool.py`: `SourceCapabilities`, `PacedWorkerPool`, `merge_partial_and_authoritative()` (zachováva `7187405` out-of-order invariant).
  - `surebet/ingestion/adapter.py` + `refresh.py` + `runtime.py`: rozšírené `Adapter.refresh(fixture_id, market_ids=None, selection_ids=None, deadline_ms=4000, force_fresh=False)`, `Adapter.capabilities()`, `Adapter.deep_link_capabilities()`.
  - `surebet/ingestion/contract.py`: `market_confirmed_at()`, `header_only_confirm`, `esport_game`, `srl`, `min_multiple`.
  - `surebet/ingestion/deeplink.py`: `DeepLinkCapabilities`, `validate_bookmaker_url()`, `resolve_deep_link()`.
- **Zvyšné implementačné požiadavky:**
  1. **Rozšírenie `TYPE_RULES` (M1 — P0):** klasifikovať doložené trhy v `surebet/bookmakers/fortuna/mapping.py` (basketbal, hádzaná, tenis, volejbal, e-športy; cieľ +5 000 až +10 000 výberov pri 0 extra RPS) výlučne s hernoplánovými citáciami (`syntheticGroupKey` + ÚRHH `000884/2025`, prísne OT vs regulation / skreč).
  2. **Cielený `marketTypeIds` bočný overview (M2 — P1):** odvodiť z klasifikovaných typov v `mapping.py`, zachovať `Collect all` v autoritatívnom detaile a prísnu aditívnu/per-market `confirmed_at` ochranu z `7187405` (čiastočný overview nesmie nikdy obnoviť `confirmed_at` iných trhov!).
  3. **`ESPORT_GAME` + SRL vylúčenie (M3–M4):** `Fixture.extra["esport_game"]` z `ufo:sprt:02/03/04/08`; filtrovať SRL udalosti na vstupe s počítadlom `filtered_srl_events_count`.
  4. **CPU / JSON optimalizácia a vyšetrenie `overview_age_sec` p95 (M5):** znížiť kopírovanie v `views()`/`status()`, zistiť príčinu `overview_age_sec` p95 = 41 652 s (ak treba `orjson`/`brotli` v `requirements.txt`, vyznačiť ako koordináciu so Shared Core).
  5. **Napojenie na zdieľané kontrakty (C2–C7):**
     - načítať nastavenia z `bookmaker_config.py` (legacy fallback zachovaný) a `PrematchFreshnessPolicy` (`legacy` aj `unified_300s`),
     - pripojiť plánovač na `OverlapConsumer` + `select_capacity_aware_batch()` (kapacitne závislé ciele, reportovanie `missed_targets` a `capacity_insufficient`, konfigurovateľný `background_reserve_share`),
     - implementovať `FortunaAdapter.refresh(...)` cez `fixture/{fid}/markets` pod zdieľaným `AdaptiveRate`/`PacedWorkerPool` (žiadne obchádzanie `ACCESS-STOP`/backoff),
     - zapnúť `redirects=False` v `PoliteHTTP`.
  6. **Bookmaker Deep Links (C13):** overiť a znormalizovať Level 1 `Fixture.url` (`https://www.ifortuna.sk/...` validované cez `validate_bookmaker_url`), deklarovať presné `DeepLinkCapabilities` v `FortunaAdapter.deep_link_capabilities()` (Level 2/3 len ak preukázateľne podložené existujúcimi dátami bez živých dotazov; inak explicitne `False` s `limitations`).
- **Odložené závislosti:** Plné proxy C8 a outage alert C11 (Vlna 2 Shared Core); produkčná aktivácia `unified_300s` a vyššieho RPS.
- **Vlastnené inými workstreamami (NESMIE meniť ani duplikovať):** `surebet/ingestion/*`, `surebet/bookmaker_config.py`, `surebet/arbitrage.py`, `surebet/matcher.py`, `surebet/publication.py`, `surebet/inspector/*`, `surebet/cdp_gateway/*`, `tools/bet365-cdp/*`; nesmie písať vlastný rate limiter, proxy, overlap kalkulátor, outage alert ani Review Queue.
- **Povinné testy:** Python 3.11 + 3.14: `python -m surebet.tests`, `surebet.bookmakers.fortuna.tests`, `surebet.fortuna.tests_prematch`, `surebet.ingestion.tests_shared_contracts`, `check_integration.py fortuna`, nové offline testy pre `TYPE_RULES`, cielený overview + `7187405` per-market `confirmed_at`, SRL filter, `refresh()` (aj pri `ACCESS-STOP`), overlap/capacity overload, a Fortuna Deep-Link Level 1 validáciu.
- **Obmedzenia nasadenia:** Striktne offline; žiadne živé požiadavky na `ifortuna.sk`; žiadne zmeny v produkcii; `legacy` freshness default; žiadna aktivácia 20 RPS v produkcii.

---

### Handoff 3: Nike

- **Presný otestovaný základný commit:** `5b377907e7624d69e6031f7f9f26220c5308bc7f` (vetva `feat/shared-core-contracts`, už obsahuje `94223a5`, `8055adb` aj `6776d71`).
- **Vetva a worktree:** `git worktree add -b feat/nike-v2-acquisition /tmp/surebet-ws-nike 5b377907e7624d69e6031f7f9f26220c5308bc7f`
- **Súbory vlastnené týmto workstreamom:**
  - `surebet/bookmakers/nike/*` (`mapping.py`, `cdp_source.py`, `adapter.py`, `tests.py`, `INTEGRATION.md`, `COVERAGE.md`, `VERIFICATION.md`)
  - `tools/bet365-cdp/nike.mjs`, `tools/bet365-cdp/test-nike.mjs`
- **Zdieľané rozhrania DOSTUPNÉ HNEĎ (implementované vo Vlne 0 @ `5b37790`):**
  - JS (`tools/bet365-cdp/`):
    - `pool.mjs`: `createWorkerPool({ concurrency, paceAcquire, maxQueue })` s in-flight deduplikáciou a jediným zdieľaným `paceAcquire`.
    - `blocked.mjs`: `createBlockedTracker()` (nahrádza kopírovanú `blockedUntil` logiku).
    - `bookmaker-config.mjs`: `loadBookmakerConfig()` / `getBookmakerConfig("nike")` (legacy fallback, konfigurovateľné `workers`, `freshness`, `overlap_priority`).
    - `overlap.mjs`: `overlapMultiplier()`, `capacityAwarePick()` (detekcia `capacityInsufficient`, `missedTargets`, konfigurovateľný `backgroundReserveShare`).
    - `plan.mjs`: `createVerifyPoller({ fetchVerify, postResult, onVerify })` napojený na Gateway `GET /api/ingest-verify` a `POST /api/ingest-verify-result`.
    - `adaptive-rate.mjs` (vektorovo overené proti Pythonu).
  - Python: `surebet/bookmaker_config.py`, `surebet/ingestion/freshness.py`, `surebet/ingestion/contract.py` (`market_confirmed_at`, `header_only_confirm`, `min_multiple`, `esport_game`, `srl`), `surebet/ingestion/deeplink.py`, `surebet/cdp_gateway/gateway.py` (už smeruje `POST /odds/v1/boost`, `POST /odds/v1/refresh` a `plan.overlap`).
- **Zvyšné implementačné požiadavky:**
  1. **Paralelný detail worker pool (M1 — P0):** nahradiť sériovú slučku `priorityDetails` v `tools/bet365-cdp/nike.mjs` cez `pool.mjs` s konfigurovateľným `K` (počiatočný návrh `min(8, ceil(rate))`, nikdy fixne natvrdo) pod **jediným** zdieľaným `AdaptiveRate.pace()` (súbežnosť nikdy nenásobí rozpočet).
  2. **Efektívne listovanie bez `date=` + multi-`menu=` (M2 — P1):** listovanie bez dátumového štiepenia + multi-`menu=` pre e-športy pri plnom zachovaní `Collect all` pre všetkých 30+ športov; offline overiť `hasMoreBets:false` a `_settle()` v `nike/cdp_source.py`.
  3. **Skip detailu pri `betCount <= 1` (M3):** preskočiť detail iba ak zoznam potvrdil ≥ 1 trh a `declared_markets == 1`, plus periodický kontrolný detail (~15 min).
  4. **Pomerové plánovanie `age/goal` + Overlap + kapacitné hlásenie (M4 + C3):** nahradiť `turn % 5` cez `overlap.mjs` (`plan.overlap` z Gateway) s konfigurovateľným `background_reserve_share`, bez hladovania a s hlásením zmeškaných cieľov/`capacityInsufficient` bez prekročenia rozpočtu.
  5. **Korektnosť, prísny `confirmed_at` a pokrytie trhov (M5–M6):**
     - `Market.extra["min_multiple"]` z `validationRules.minMultiple > 1` (`bridge.py` už vyradí `combo_only`),
     - uzamknuté DC bunky a 1X2↔DC konzistencia, `esport_game` tag, SRL filter s `filtered_srl_events_count`,
     - prísne per-market `confirmed_at` (čiastočný zoznam nesmie obnoviť `confirmed_at` detailových trhov — `header_only_confirm`),
     - len doložené nové rodiny trhov s hernoplánovým dôkazom (nikdy `BY_NAME` regexy).
  6. **Cielený `verify` handler (C4):** prijať požiadavky z `plan.mjs` `createVerifyPoller()` a vykonať 1 cielený `boxes/extended/sport-event-id` detail v rámci `AdaptiveRate.pace()` a `pool.mjs` (rešpektujúc `force_fresh`, vracajúc presné potvrdenia žiadaných trhov/výberov cez `POST /api/ingest-verify-result`).
  7. **Odstránenie lokálnej duplikácie (C2/C7):** odstrániť hardcodované `PRE_MAX_AGE = 120` a lokálny `blockedUntil`; čítať z `bookmaker-config.mjs`/`bookmaker_config.py` (`legacy` aj `unified_300s`) a `blocked.mjs`.
  8. **Bookmaker Deep Links (C13):** v `nike/mapping.py` a `cdp_source.py` generovať validný Level 1 `Fixture.url` iba keď existuje skutočný event `slug` (ak `slug` chýba, nastaviť `url=None` namiesto generického rootu `https://www.nike.sk/tipovanie`!); deklarovať presné `DeepLinkCapabilities` (Level 2/3 len ak podložené bez hádania a bez živých požiadaviek).
- **Odložené závislosti:** Browser proxy izolácia C8 a outage alert C11 (Vlna 2 Shared Core); produkčná aktivácia vyššieho paralelizmu až po znížení CPU PSI Inspectora/Fortuny.
- **Vlastnené inými workstreamami (NESMIE meniť ani duplikovať):** `surebet/cdp_gateway/gateway.py`, `surebet/ingestion/*`, `tools/bet365-cdp/{main,plan,adaptive-rate,pool,blocked,overlap,bookmaker-config,tipos,stake,doxx,tipsport,chance,traffic,cdp}.mjs`, `surebet/bookmakers/synottip/*`, `surebet/inspector/*`; nesmie zavádzať 8-športový allowlist ani auto-obnovu po 403/429.
- **Povinné testy:** Node (`node tools/bet365-cdp/test-nike.mjs`, `test-shared-contracts.mjs`, `test-plan.mjs`) + Python 3.11/3.14 (`surebet.bookmakers.nike.tests`, `surebet.tests`, `check_integration.py nike`) — vrátane overenia, že paralelný `pool.mjs` neprekračuje `AdaptiveRate`, verify round-trip s `force_fresh`, `min_multiple`, prísny `confirmed_at` bez predĺženia detail trhov z listu, a Level 1 deep link bez root fallbacku.
- **Obmedzenia nasadenia:** Striktne offline; žiadne živé dotazy na `nike.sk`; žiadne zmeny produkcie ani zvyšovanie RPS; `legacy` freshness default.

---

### Handoff 4: Tipos (STRIKTNE OFFLINE)

- **Presný otestovaný základný commit:** `5b377907e7624d69e6031f7f9f26220c5308bc7f` (vetva `feat/shared-core-contracts`, už obsahuje `6c70d51`, `ba4c5a2` `redirects=False` + `ACCESS-STOP`, aj `6776d71`).
- **Vetva a worktree:** `git worktree add -b feat/tipos-v2-offline /tmp/surebet-ws-tipos 5b377907e7624d69e6031f7f9f26220c5308bc7f`
- **TVRDÉ BEZPEČNOSTNÉ OBMEDZENIE:** **100 % OFFLINE.** **0 sieťových požiadaviek na `tipkurz.etipos.sk` / `etipos.sk`.** `/var/lib/surebet-server/tipos/ACCESS-STOP` nesmie byť zmenený ani zmazaný. Žiadne proxy ani obchádzanie 302.
- **Súbory vlastnené týmto workstreamom:**
  - `surebet/bookmakers/tipos/*` (`adapter.py`, `client.py`, `mapping.py`, `tests.py`, `INTEGRATION.md`, `COVERAGE.md`, `VERIFICATION.md`, offline fixtures)
- **Zdieľané rozhrania DOSTUPNÉ HNEĎ (implementované vo Vlne 0 @ `5b37790`):**
  - `surebet/bookmaker_config.py` + `surebet/source_budgets.json` (Tipos: `enabled=False`, `authorization_kind="offline_bulk_restricted"`, `authorized_budget_rps=1.0`, `operator_desired_max_rps=2.0`, `technical_max_rps=2.0`, `active_restriction="ACCESS-STOP"`).
  - `surebet/ingestion/freshness.py` (`PrematchFreshnessPolicy` — `legacy` default aj `unified_300s`).
  - `surebet/ingestion/overlap.py` (`OverlapConsumer`, `select_capacity_aware_batch()`, `CapacityAssessment`).
  - `surebet/ingestion/transport/pool.py` (`SourceCapabilities`, `PacedWorkerPool`, `merge_partial_and_authoritative()` — presný out-of-order merge vzor z Fortuny `7187405`!).
  - `surebet/ingestion/adapter.py` + `refresh.py` (`Adapter.refresh(...)`, `Adapter.capabilities()`, `Adapter.deep_link_capabilities()`).
  - `surebet/ingestion/contract.py` (`market_confirmed_at`, `header_only_confirm`, `is_srl_fixture`, `esport_game`).
  - `surebet/ingestion/deeplink.py` (`DeepLinkCapabilities`, `validate_bookmaker_url`, `resolve_deep_link`).
- **Zvyšné implementačné požiadavky (Fáza A — 100 % offline):**
  1. **Dvojvrstvový PREMATCH plánovač:**
     - **Rýchla vrstva (`fast_game_ids`):** `GetWebStandardEvents` pre klasifikované `GameIds` ako **striktne aditívna** aktualizácia (`authoritative=False`) s vlastným per-market `confirmed_at` (cez `merge_partial_and_authoritative()`).
     - **Pomalá plná vrstva (`full_offer`):** plný priechod všetkých športov a `GameIds` (`Collect all`) ako autoritatívna snímka (`authoritative=True`) s ochranou proti out-of-order prebehnutiu a bez predĺženia TTL nepotvrdených trhov.
  2. **Konfigurovateľná veľkosť stránky `PAGE` (100 → 200–300):** cez `capabilities_override.page_size` (default 100 do online overenia v Fáze B), s kontrolou `UnpaginatedEventCount` a ochranou 16 MiB stropu (automatické zmenšenie stránky pri prekročení, nikdy `Top: 5000` bez paginácie).
  3. **Cielený `refresh()` pre C4:** napojiť `TiposAdapter.refresh(...)` na `GetWebStandardEventExt` pod zdieľaným `AdaptiveRate` s okamžitým fail-closed `source_unavailable` (0 sieťových pokusov) pri prítomnom `ACCESS-STOP`.
  4. **Pamäťová optimalizácia `_items` a SRL vylúčenie:** znížiť pamäťovú stopu v `tipos/adapter.py` (z 758–775 MiB), filtrovať `IsVirtual` / SRL udalosti na vstupe (`filtered_srl_events_count`) a emitovať `esport_game` ak je v dátach.
  5. **Integrácia C2/C3/C5/C6/C7:** `bookmaker_config.py`, `PrematchFreshnessPolicy` (`legacy` aj `unified_300s`), `OverlapConsumer` + `select_capacity_aware_batch()` (kapacitne závislé ciele, reportovanie `missed_targets`/`capacity_insufficient`), `PoliteHTTP(redirects=False)` a `ACCESS-STOP` zachované nedotknuté.
  6. **Bookmaker Deep Links (C13 — výlučne offline z uchovaných dôkazov):** overiť a validovať Level 1 `Fixture.url` v `tipos/mapping.py` cez `validate_bookmaker_url()` na základe zachytených fixtures (bez akéhokoľvek živého dotazu!), deklarovať presné `DeepLinkCapabilities` (neoverené Level 2/3 explicitne `False` s `limitations`).
- **Odložené závislosti:** Fáza B (online overenie) je úplne blokovaná do legálneho vyriešenia prístupu a ľudského odstránenia `ACCESS-STOP`; proxy C8 a outage alert C11 patria do Vlny 2 Shared Core.
- **Vlastnené inými workstreamami (NESMIE meniť ani duplikovať):**
  - **NESMIE implementovať `staleSister`** (vlastní Matching & Arbitrage — C9),
  - **NESMIE implementovať 10-min outage alert** (vlastní Shared Core — C11),
  - **NESMIE implementovať `dropIncoherent`/`ladderBreak`/market audit** (vlastní Matching & Arbitrage),
  - nesmie meniť `surebet/ingestion/*`, `surebet/arbitrage.py`, `surebet/inspector/*`, ani preberať 30 % suspension safety net či browser zber.
- **Povinné testy (100 % offline nad fixtures a loopback mockom):** Python 3.11 + 3.14: `surebet.bookmakers.tipos.tests`, `surebet.tests`, `surebet.ingestion.tests_shared_contracts`, `check_integration.py tipos` — vrátane out-of-order merge testov (rýchla vs plná vrstva, žiadne predĺženie nepotvrdeného trhu), `PAGE` 100/200/300 + 16 MiB ochrana, `302 -> ACCESS-STOP`, `refresh()` v `ACCESS-STOP` = 0 pokusov, a offline Tipos Deep-Link validácia.
- **Obmedzenia nasadenia:** **100 % OFFLINE**; žiadne živé dotazy; žiadna zmena `ACCESS-STOP` ani produkcie; dokumentovať všetky výsledky ako „overené len offline“.

---

## 9. Stav po Vlne 2B (`integration/wave2b-shared-core` @ `21c7e8731d9a5681cb0a4f2ea81eb2caf0a29ca4`)

### 9.1 Čo pribudlo vo Vlne 2B
- **End-to-end revalidácia kurzov:** `ArbRevalidator` (`surebet/inspector/revalidator.py`) + `Hub.refresh_market` (`surebet/inspector/hub.py`) + `Runner.refresh` (`surebet/ingestion/runtime.py`) + `main._verify_ingest`. Jasné stavy v UI (`detected` / `refreshing` / `confirmed` / `invalidated`), deduplikácia, `fresh_enough` skratka a 15 s ochrana pred slučkami.
- **Ručné hlásenie „Incorrect match“ + Review Queue:** tlačidlo na každej karte príležitosti v Inspectore (`POST /api/arb/incorrect-match`) zapíše kompletný prípad do `ReviewQueue`, uloží `pair` `different` override do `MatchStore` (blokuje auto-učenie len pre tento pár) a prípad sa rieši cez XLSX export/import (`#/review`). Dôkazy `market_review` z Fortuny, Niké a Tiposu sa automaticky synchronizujú do `market_classification` fronty.
- **3-stavová kompatibilita vyhodnotenia a ROI ≥ 20 %:** neoverený settlement ostáva viditeľný s výrazným upozornením **„Potentially incompatible settlement rules“** a dôvodom (`actionable=False`); nekompatibilný je vždy neakčný. Príležitosti s `ROI ≥ 20 %` ostávajú viditeľné, dostanú odznak, automaticky sa zapíšu do `odds_anomaly` Review Queue a vynútia čerstvú revalidáciu (`force_fresh=True`).
- **Stupňovaná Niké 1X2/DC konzistencia:** mierna odchýlka 4–8 p. b. už zbytočne nepotláča kurzy — označí ich varovaním + `needs_revalidation`; hrubý vnútorný rozpor (> 8 p. b. alebo self-arb) naďalej pozastaví staršiu polovicu.
- **Nezávislá per-bookmaker fail-closed proxy (`#/proxy`):** konfigurácia zvlášť pre Fortunu, Niké a Tipos v Inspector UI s testom spojenia bez dopytov na stávkovky; tajné heslá v `proxy_secrets.json` (0600), nikdy v logoch ani API; žiadny tichý fallback na direct. Pre Tipos je zaznamenané operátorom poskytnuté e-mailové oprávnenie pri zachovaní `ACCESS-STOP`.
- **Centralizované notifikácie výpadkov iba v Inspectore (`#outage-bar`):** 10-min prah (600 s), deduplikácia, trvalý `ACCESS-STOP` bez spamu, notifikácia obnovy s trvaním, bez Telegramu.
- **Opravené integračné chyby:** `config.MATCH_REGISTRY_FILE` → `config.MATCH_STORE_FILE` v `inspector/__main__.py`; `comp.sbs`/`p.groups` v `inspector/arb.py` (obnovené publikovanie `surebet-overlap/1`); `STATUS_NOT_FOUND` + post-refresh cooldown v `main._verify_ingest`.

### 9.2 Kde sa čo konfiguruje a používa v Inspectore
- **Proxy (`#/proxy` v Inspectore):** povolenie, protokol (`http`/`https`/`socks5h`), host, port, voliteľné meno/heslo, tlačidlá **Uložiť** a **Otestovať spojenie**. Uložené v `{history_dir}/proxies.json` + `proxy_secrets.json` (alebo cesta v `SUREBET_PROXIES_FILE` pre zberače).
- **Revalidácia a „Incorrect match“ (`#/arbs`):** na každej karte príležitosti tlačidlá **Overiť kurzy** (`POST /api/arb/revalidate`) a **Incorrect match** (`POST /api/arb/incorrect-match`), odznak stavu revalidácie, varovanie settlementu a odznak `ROI ≥ 20 %`.
- **Review Queue a XLSX (`#/review`):** stiahnutie čakajúcich prípadov (`identity`, `market_classification`, `odds_anomaly`) ako XLSX, úprava rozhodnutí, nahratie s náhľadom (`preview`) a potvrdením (`apply`).
- **Výpadky (`#outage-bar` v hornej časti Inspectore):** zobrazuje pretrvávajúce výpadky (> 10 min), aktívny `ACCESS-STOP` a obnovy s tlačidlom potvrdenia (`POST /api/outages/ack`).

### 9.3 Vlna 3 — nasadenie na `proxmox2`

- **Beží:** Scanner, Fortuna, Tipos a PREMATCH automat na `21c7e87`; Inspector na `3284649` (oprava formátu stavov výpadkov a proxy UI); Gateway na `d78cf49` (Niké export používa spoločné TTL). `/opt/surebet-server/current`, monitor a ochrana hostiteľa ostali na pôvodnej revízii. Automat v tomto teste zbiera iba Niké; zákazy ostatných zdrojov sa nemenili.
- **Testovací režim:** Fortuna a Niké majú strop 10 req/s s adaptívnym tempom a zachovaným stavom. Overené PREMATCH TTL 300 s aj na exporte Niké; limity čerstvosti pre publikovanie ostali prísnejšie. Niké a Fortuna idú priamo.
- **Kontrola o 17:16 CET:** Inspector prijal 1 027 použiteľných zápasov Fortuny (pokrytie ešte neúplné, `degraded`) a 2 001 zápasov Niké (`ok`). Scanner mal 868 zápasov a 0 surebetov. Cieľové služby boli aktívne a každá hlásila `NRestarts=0`. Živá revalidácia konkrétneho surebetu zatiaľ neoverená.
- **Register:** Inspector aj Scanner čítajú `identity/match_registry.wave2b.sqlite3` (kópia migrovaná z v28 na v32). Pôvodný register ostal nedotknutý a je použiteľný pre rollback.

**Tipos:** v Inspectore `http://127.0.0.1:18790/#/proxy` (tunel `ssh -N -L 127.0.0.1:18790:127.0.0.1:8790 proxmox2`) je uložená schválená HTTP proxy, načítaná pri štarte zo spoločného `/var/lib/surebet-server/inspector/history/proxies.json`. Test v UI posiela `OPTIONS *`; nakonfigurovaná proxy naň vrátila `407`, hoci autentifikovaný `CONNECT` a TLS k Tiposu prešli. Nie je to dôkaz odmietnutia zberu. Server nemá `PySocks`; sondou pre `https` neposielaj skutočné prihlasovacie údaje, táto verzia sondy nevyjednáva TLS k proxy.

**Obnova Tiposu o 17:33 CET:** po overení trasy sa pôvodný `ACCESS-STOP` odložil do `/root/surebet-wave2b-rollback/tipos-ACCESS-STOP.before-proxy-resume` a reštartovala sa iba služba `surebet-server-tipos.service`. Natívny transport načítal uloženú proxy pre HTTP aj HTTPS bez fallbacku na `direct`. Nové odmietnutie má naďalej vytvoriť nový `ACCESS-STOP`; novší marker nikdy nenahrádzaj starým.

**Kontrola o 17:35 CET:** Tipos `HEALTHY`, 1 dokončený prechod, 29 športov a 2 303 použiteľných PREMATCH zápasov v Inspectore. Počítadlá zberu: 1 potvrdená session, 1 odpoveď kategórií a 74 úspešných odpovedí ponuky. Nový `ACCESS-STOP` nevznikol. Fortuna aj Niké ostali použiteľné. Scanner ďalej beží s pôvodným zoznamom zdrojov, ktorý Tipos zatiaľ neobsahuje.

Karta Tipos v `#/proxy` už nezobrazuje statický štítok `Obmedzenie: ACCESS-STOP (zachované)`. Skutočné zastavenie zberu naďalej zobrazuje panel výpadkov.

**Rollback na hoste:** vráti pôvodný stav (Inspector aktívny, zber zastavený). Uložené proxy, história aj nový register zostanú na disku. Nepoužívaj globálne `surebet-release rollback`: globálny symlink sa pri tomto nasadení nemenil.

```bash
ssh proxmox2
```

```bash
set -e
surebetctl collection off
systemctl stop surebet-server-{scanner,fortuna,tipos,automat@prematch,gateway,browser@prematch,xvfb@prematch}.service
b=/root/surebet-wave2b-rollback
stop=/var/lib/surebet-server/tipos/ACCESS-STOP
if [ ! -e "$stop" ] && [ -f "$b/tipos-ACCESS-STOP.before-proxy-resume" ]; then
  cp -a "$b/tipos-ACCESS-STOP.before-proxy-resume" "$stop"
fi
for role in inspector scanner fortuna tipos gateway automat@prematch; do
  unit="surebet-server-$role.service"
  mv "/etc/systemd/system/$unit.d/zz-wave2b-release.conf" "$b/$role.rolled-back.conf"
done
systemctl daemon-reload
systemctl restart surebet-server-inspector.service
curl -fsS -o /dev/null -w 'Inspector HTTP %{http_code}\n' http://127.0.0.1:8790/api/books
```

### 9.4 Šesť zdrojov — integračný základ a povolenie (5. 12. 2026)

Operátor potvrdil oprávnenie na objemy zberu: Fortuna a Niké najviac **20 požiadaviek/s** na zdroj, Tipos, SYNOTtip, Stake a Tipsport najviac **10 požiadaviek/s** na zdroj. Ide o vyhlásenie operátora, nie o nezávislé potvrdenie poskytovateľov ani povinné tempo. Neodstraňuje existujúci zákaz prístupu. Zachovať naučené tempo, `Retry-After`, host guard a samostatný rozpočet zdroja vrátane jeho prevádzky prehliadača.

Integračná vetva `integration/six-bookmakers` vychádza z `8c87477` (Solove ochrany vrátane publikačnej čerstvosti). Začlenila SYNOTtip `a4977587b223b51272404ee81cd4fdee844ecaad`, Stake `ff98cbcedc514d3cf3de164defaea8af46bad85e` a Tipsport `535735ca3a40bda843ca86d24d101ac41e0da832`. Pred aktiváciou sa musí overiť výsledný commit, nie tieto samostatné vetvy.

Na produkcii guard skutočne bežal od 22:33:39 do manuálneho vypnutia o 22:35:10 CET, bez zberačov. CPU PSI: 30 % × 6 alebo okamžite 40 %; pamäť PSI: 3 % × 3 alebo okamžite 5 %; vzorkovanie 3 s, minimum dostupnej RAM 8 GiB, watchdog 15 s. Toto meranie nie je dôkaz stability pod záťažou. Pri návrate zberu najprv skontrolovať a spustiť guard, overiť PID a až potom spustiť zberače. Záznam `rate_limited` Tipsportu ostáva v bráne; nepoužiť Chance, alternatívnu trasu ani `resume` bez vyriešenia príčiny.

**Skutočný cutover:** `d92c2319832380c4dddc34cca5c19be5692f28ba`, archív SHA-256 `8dde2b95c2c48b1501f874714a686ad4a18c4dc88beab390d525b5a75d4e1641`. Stage na produkcii prešiel vrátane celej offline sady ako služobný používateľ. Sedem cielených `zzzz-six-source-release.conf`; globálny `current` ani monitor sa nemenili. Guard PID 1862372 bežal s overenými prahmi pred spustením natívnej Fortuny (23:35:27). Bežia tiež Inspector, lokálna Gateway a Scanner; nie prehliadač ani PREMATCH automat.

Pri rozbehu Fortuny: 666 požiadaviek, pozorovaných 5,478/s pri naučenom tempe 5,5/s a pevnom strope 20/s. 2 025 známych zápasov, 91 čerstvých detailov, 16 272 otvorených trhov, 38 851 otvorených výberov. Scanner nezávisle ukázal 142 udalostí `FortunaSK PREMATCH`. Ide o vzorku, nie ustálené pokrytie alebo úspešnosť arbitráží.

**Vypnuté:** rozpočet HTTP pre samostatné Chrome targety zatiaľ nie je potvrdený počas prevádzky; stránkový `Fetch.enable` a 180 s nulovej prevádzky po STOP sú odlišné dôkazy. Žiadny automat nespúšťať len na základe tohto STOP testu. Tipsport má navyše uložené `rate_limited`; Stake má uložené `disabled`. Tipos v tejto revízii blokuje `source_budgets.json:active_restriction=ACCESS-STOP`, nie súčasný súbor markera. Existujúca proxy, zákazy brány a naučené stavy sa nemenili. Tieto tri skutočnosti nie sú vzájomne zameniteľné.

**Návrat:** na `proxmox2` najprv zastaviť zber cez `surebetctl collection off` a overiť zánik schválenia. `/root/surebet-six-rollout-DC36nrah/pre-cutover` obsahuje pôvodné `wave2b-bookmakers.json`, `scanner-sources.env` a zoznam výhradne siedmich pridaných drop-inov `new-dropins`. Obnoviť tieto dva konfiguračné súbory a odstrániť iba uvedené drop-iny, potom `systemctl daemon-reload` a reštart Inspectora. Pôvodný stav bol bez zberu; neobnovovať staré povolenie ani súbory s prevádzkovými zákazmi.
