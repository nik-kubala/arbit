# Zber kurzov cez adaptéry stávkoviek – architektúra

Stav: implementované na vetve `feat/bookmaker-ingestion` (základ `origin/main` e639e03). Referenčná
integrácia: Fortuna (`surebet/bookmakers/fortuna`). Druhá, technicky odlišná: Tipsport SK
(`surebet/bookmakers/tipsport`). Postup pre ďalšiu stávkovku: skill `bookmaker-integration`
(`.omp/skills/bookmaker-integration/`).

## 1. Zistenia, z ktorých návrh vychádza

Všetko nižšie je overené v kóde alebo zaznamenaných dátach; hypotézy sú označené.

### Jadro (`origin/main`)

- Kontrakt zdroja bol iba docstring „`fetch() -> list[Event]`“ (`surebet/providers/__init__.py`). `Event.markets`
  je `kľúč trhu → výsledok → list[Quote]`; **význam trhu nesie len reťazec kľúča** (`surebet/markets.py`).
  Každý zdroj si kľúč skladá sám z názvu trhu, takže rozdiel „riadny čas vs. predĺženie“ závisí od disciplíny
  každého parsera, nie od spoločného pravidla.
- `Quote.updated` je voliteľné a `arbitrage._fresh` kurz bez času **nikdy nevyradil**; `MAX_ODDS_AGE_MIN` je
  predvolene 0. `Throttled` a `BackgroundFeed` držia posledný zoznam v cache, takže kurz mohol prežiť svoju
  platnosť bez toho, aby to čokoľvek zistilo.
- Neexistuje spoločné miesto, kde by bolo vidno, čo zdroj zahodil: nezmapovaný trh alebo šport jednoducho
  chýba v `Event`.
- Zdroje tej istej stávkovky sa vylučujú ručnými podmienkami v `main.build_providers` (Chrome vs. PulseScore
  vs. priamy provider).

### Fortuna (`feat/fortuna-complete` @ 9dd4b90)

- Funguje: úplné objavovanie cez verejné REST (`/structure/api/v1_0/sports` → `…/sport/{id}/tournaments` →
  `…/tournament/{id}/matches`), autoritatívny detail `/markets/api/v1_0/fixture/{id}/markets` (plná náhrada),
  dávkový prehľad hlavných trhov, LIVE cez SockJS/STOMP (`/topic/offer/sk/fixtures`, `market.{id}`,
  `scoreboard.{id}`) so stavovým automatom snímka-vs-delta (`fortuna/live.py LiveSync`), slušné tempo
  s Retry-After (`FortunaHTTP`), a druhá cesta cez rozšírenie Chrome s číslovaným žurnálom (`fortuna_feed/hub.py`).
- Krehké: význam trhov bol zapísaný dvakrát (`normalize.py` a allowlist `_exportable` v hube); nezmapované
  trhy boli vidieť len ako počítadlo v stavovom súbore; provider dôveroval času snímky bez druhej kontroly
  platnosti; export z rozšírenia púšťal von iba trhy, ktoré scanner pozná – zvyšok sa pre konzumenta strácal.
- Vetva sa nedá zlúčiť: od spoločného predka (b6a893c) je `main` o 495 commitov ďalej a obe strany prepísali
  `providers/fortuna.py`, `main.py`, `config.py`.

### Tipsport (`feat/tipsport-dashboard` @ 72cdd8e) – prečo je integrácia slabá

1. **Fakt:** do scannera ide len víťaz zápasu. `providers/tipsport_sk_live.py` mapuje iba `WINNER_3WAY` a
   `WINNER_2WAY`; všetko ostatné vracia `None` **bez počítadla** – strata nie je merateľná.
2. **Fakt:** filter športov (`SUPER_SPORTS` má 6 športov, `LIVE_SPORTS` predvolene `soccer,esports`) zahodí
   väčšinu zápasov pred párovaním.
3. **Fakt:** jedno Socket.IO spojenie unesie 16 namespace (14 detailov `LMJPID`); aktuálnosť detailov je
   viazaná na otvorené karty prehliadača.
4. **Fakt:** PREMATCH snímky sú natrvalo `usable: false` (kontinuita `UO` nie je potvrdená) – nikdy sa
   nedostanú do arbitráže.
5. **Hypotéza (nemeraná):** párovanie podľa mien (rovnaký šport a live príznak, ±15 min) stráca dvojice.
6. **Hypotéza (nemeraná):** potlačenie TipsportCZ a 15 s limit veku odstraňujú platné nohy.

Zber a parsovanie teda fungujú (JSON Patch s kontinuitou verzií, trojstavová brána CONNECTED/STALE/
DISCONNECTED); úzke hrdlo je **hranica do scannera**: úzke mapovanie a neviditeľné zahadzovanie. Presne to
rieši spoločná vrstva nižšie – adaptér nesie všetko a každé vyradenie má dôvod a počet.

### Duplicitný protokolový kód

| Čo | Kde bolo | Teraz |
|---|---|---|
| SockJS + STOMP 1.2 kodek | `fortuna/stomp.py` | `ingestion/transport/stomp.py` |
| Slušný HTTP klient (odstup, súbežnosť, Retry-After, pauza po 401/403) | `fortuna/api.py` | `ingestion/transport/http.py` (`PoliteHTTP`); `fortuna/api.py` je už len konfigurácia |
| Socket.IO rámce `42[/ns,][ack][json]` | `tipsport_feed/source.py` | `ingestion/transport/socketio.py` |
| JSON Pointer/Patch (RFC 6901/6902) | `tipsport_feed/jsonpatch.py` | `ingestion/transport/jsonpatch.py` |
| Kontinuita a strata dát | hub Fortuny (seq), receiver Tipsportu (verzie), každý inak | `ingestion/store.py` – jedno pravidlo na hranici |
| Brána „použiteľné/stale“ | `usable` v dvoch rôznych `/snapshot` | `contract.Health` + `ttl` |

Zámerne **nezdieľané**: `LiveSync` (Fortuna: REST snímka vs. WS náhrada celého trhu, okno ±1 s) a
`VersionedStream` (Tipsport: verziované JSON patche). Sú to dve rôzne synchronizačné schémy; spoločná
abstrakcia by bola domnienka bez druhého používateľa.

## 2. Architektúra

```mermaid
flowchart LR
  subgraph B["surebet/bookmakers/<kľúč> (vlastní stávkovka)"]
    D[objavovanie + protokol + parser] --> M[mapping: natívny model → kontrakt]
    M --> A["adapter.collect() → Batch"]
  end
  A --> S["OddsStore (posledný stav, kontinuita, tombstones)"]
  S --> BR["bridge: Semantics → kľúč trhu, dôvody vyradenia"]
  BR --> P["IngestProvider.fetch() → list[Event]"]
  P --> SC["matcher → arbitrage → notifier (bez zmeny)"]
  S --> W["/odds/v1 (wire)"] --> RA["RemoteAdapter v inom procese/stroji"] --> S2["OddsStore scannera"]
  S --> C["coverage.measure → ingest_status.json"]
```

| Vrstva | Súbor | Zodpovednosť |
|---|---|---|
| Kontrakt | `surebet/ingestion/contract.py` | Verziovaný tvar dát `surebet-odds/1`, validácia, JSON |
| Transporty | `surebet/ingestion/transport/` | Protokolové kocky bez znalosti stávkovky |
| Hranica adaptéra | `surebet/ingestion/adapter.py` | `Adapter`, `BookmakerInfo`, `BatchBuilder` (rozdiel stavu → snapshot/delta) |
| Stav | `surebet/ingestion/store.py` | Posledný stav na zdroj, kontinuita, strata = nepoužiteľný zdroj, kurzor zmien |
| Význam trhov | `surebet/ingestion/semantics.py` | Jediné miesto: `Semantics` → kľúč `markets.py` |
| Most | `surebet/ingestion/bridge.py` | Stav → `Event`/`Quote`, každé vyradenie s dôvodom; `explain()` |
| Pokrytie | `surebet/ingestion/coverage.py` | Zozbierané vs. známe, vek potvrdení, problémy |
| Beh | `surebet/ingestion/runtime.py` | `Runner`, `IngestProvider`, `ingest_status.json` |
| Sieť | `surebet/ingestion/wire.py` | `/odds/v1/sources`, `/odds/v1/changes`, nepovinný `POST /odds/v1/boost` (spätná väzba surebetov producentovi), `RemoteAdapter` |
| Register | `surebet/ingestion/registry.py` | Adaptér = balík v `surebet/bookmakers/` s `INFO` a `adapter.build()` |

Scanner sa mení minimálne: `BOOKMAKERS=fortuna` pridá do `build_providers`/`build_live_providers` obyčajné
providery; staršie zdroje tej istej identity sa vypnú podľa `INFO.replaces`.

## 3. Kontrakt `surebet-odds/1`

`Batch(bookmaker, source, epoch, seq, kind, at, health, after, fixtures, removed, confirmed, coverage, schema, market_confirmed)`

- **Zdroj** = jeden nezávislý kanál stávkovky (`prematch`, `live`, `browser-live` …). Kontinuita, zdravie
  a pokrytie sú na zdroj.
- **Fixture** sa posiela vždy celý (plná náhrada). Nesie natívne ID, `sport_raw` aj namapovaný `sport`
  (None = scanner šport nepozná), účastníkov v poradí stávkovky, `start`, `live`, `status`,
  `confirmed_at` + `max_age`, `complete` (má celý zoznam trhov?), `declared_markets` (koľko trhov stávkovka
  uvádza), `observed_at`, `source_ts`, `url`, `score`, `clock`, `extra`.
- **Market**: natívne `id`, `type_id`, `name`, `status`, voliteľné vlastné `confirmed_at`/`max_age`,
  `transport`, `observed_at`, `source_ts`, `extra` – a `semantics`, alebo `None` + `note`. Trh bez sémantiky
  sa **zbiera a počíta**, len sa neporovnáva.
- **Semantics**: `family` (winner, double_chance, draw_no_bet, totals, handicap, btts), `way` (2/3),
  `period` (`match`, `half1`, `set1`, …), `scope` (`regulation` | `overtime` | `na`), `unit`
  (goals/points/sets/games/maps), `line`, `side`. Roly výberov musia patriť do `ROLES[family][way]`.
- **Selection**: natívne `id`, `name`, `price` (None alebo > 1), `status` (open/suspended/closed), `role`.
- **Health**: `usable`, `state`, `reasons`, `ttl` – zdroj bez dávky dlhšie než `ttl` je nepoužiteľný.
- **Coverage**: `declared` (koľko športov/súťaží/zápasov/trhov stávkovka uvádza), `pending`, `complete`,
  `gaps` (známe medzery vrátane zapnutých filtrov zberu).

Časy: `observed_at` = kedy sme hodnotu prijali, `source_ts` = čas stávkovky (ak ho dáva), `confirmed_at` =
kedy bol stav naposledy potvrdený ako aktuálny (snímka alebo živý kanál bez medzery). Platnosť kurzu je
`confirmed_at + max_age`; určuje ju adaptér, lebo len on vie, ako často stav obnovuje.

### Kontinuita (store)

- `snapshot` nahrádza celý stav zdroja; chýbajúce zápasy sa stanú tombstones.
- `delta` platí iba ak `epoch` sedí a `after == posledné seq`. Menšie `seq` = duplikát (ignoruje sa),
  iné `after` = **medzera**: zdroj je nepoužiteľný, ďalšie delty sa zahadzujú a `Runner` žiada snapshot
  (`adapter.resync`), ktorý prevezme ešte v tom istom kole.
- `confirmed` posunie čas potvrdenia zápasu. Neposúva vlastné časy jeho trhov.
- `market_confirmed` je voliteľná zmena bez náhrady obsahu: `(fixture_id, market_id, confirmed_at)`. Posúva len vlastný čas už známeho trhu, iba dopredu. Nikdy nezakladá trh ani nepotvrdzuje susedný trh. Cena, stav, nový trh alebo výber sa prenášajú celým zápasom.
- Pri `GET /odds/v1/changes` si čitateľ vyžiada trojice parametrom `mc=1` (Scanner a Inspector). Bez neho dostane pri zmene času trhu celý zápas. Snímky sú úplné pre obidva režimy; trojice patria iba do delty. Pred zapnutím producenta je výhodné nasadiť čitateľov, aby nemuseli prijímať zbytočné celé zápasy. Na push do staršieho prijímača sa táto dohoda nevzťahuje.
- Pri obnovení zápasu po prestávke sa kontinuita zmení. Ak vypršal iba čas detailu, no zápas má
  stále otvorený trh s platným potvrdením a ponúkaným kurzom, nejde o prestávku. Kontrola používa
  vlastný čas a `max_age` trhu, ak sú uvedené; nemení žiadne časové pečiatky ani platnosť iných trhov.
  Skutočné odstránenie, zmena identity a strata zdroja majú naďalej prednosť.
- Neplatný trh vyradí iba ten trh (počítadlo `rejected_markets` + posledných 50 dôvodov), neplatný zápas
  iba ten zápas. Jeden chybný trh tak nezhodí zápas s 1700 trhmi.
- Stratený heartbeat medzerou nie je (nemení `seq`); prejaví sa starnutím `confirmed_at`.

### Vývoj schémy

`schema` = `rodina/major`. Neznáme kľúče JSON sa ignorujú (`from_json`), takže pridanie poľa je spätne
kompatibilné v rámci major verzie; zmena významu poľa = nový major, ktorý starší čitateľ odmietne
(`compatible()`), nie potichu zle pochopí. Príklad plánovanej evolúcie v2: zmeny na úrovni trhu namiesto
celého zápasu, ak by objem prenosu prestal stačiť.

### Streamovaný HTTP export

Predvolené `/odds/v1/changes` zostáva `application/json` s rovnakými poliami vrátane `fixtures`.
Pri `Accept: application/vnd.surebet.odds-stream+ndjson` môže export s neprázdnym `fixtures` odpovedať
rovnomenným `Content-Type`. Formát: prvý UTF-8 JSON riadok obsahuje obálku `Batch` bez `fixtures`,
potom jeden JSON objekt `Fixture` na riadok, nakoniec samostatný `null` a koniec odpovede.
Zdravie, časy, deklarované pokrytie, zmeny bez náhrady (`confirmed`/`market_confirmed`/`removed`) a kurzor sú v obálke.
Čitateľ dávku neaplikuje pred koncom; predčasný koniec nie je prázdna snímka. Odmietnutie,
heartbeat aj export od staršieho producenta môžu byť obyčajný JSON. Native export a CDP brána
ponúkajú oba formáty, `RemoteAdapter` a Inspector prijímajú oba. Publisher a vzdialený ingest
dashboardu naďalej používajú obyčajný JSON. Identita producenta ani `surebet-odds/1` sa nemenia.

## 4. Doručovanie – prečo stav s kurzorom a nie fronta

Arbitráž potrebuje **posledný platný stav**, nie históriu udalostí. Zvolené: stav v pamäti + ťahanie zmien
kurzorom (`epoch`, `after`), v procese aj cez HTTP.

| Alternatíva | Prečo nie |
|---|---|
| Fronta správ / event streaming (Kafka, Redis Streams, NATS) | Nová infraštruktúra a prevádzka; pomalý konzument hromadí frontu; po výpadku aj tak treba snímku. Stav s kurzorom zlučuje zmeny sám (posledná vyhráva), takže protitlak neexistuje. |
| Len periodické celé snímky (pôvodné `/snapshot` hubu Fortuny a receivera Tipsportu) | Fortuna má tisíce trhov na zápas – celé snímky každé 2 s sú desiatky MB; bez kurzora sa nedá rozlíšiť „nič sa nezmenilo“ od „zber stojí“. |
| Zdieľaná databáza (SQLite/Postgres) | Zápis každej zmeny kurzu = I/O bez úžitku; perzistencia kurzov starších než sekundy nemá hodnotu. |
| Priame volanie adaptéra zo scannera (pôvodný `fetch()`) | Blokuje sken na sieti, strata a staroba nie sú vidieť. |

Protitlak a hranice: store drží najviac jeden stav na zápas; tombstones sú ohraničené (20 000, starší
kurzor dostane snapshot); dôvody odmietnutia 50 na zdroj; `BatchBuilder` posiela len rozdiel oproti
poslednej dávke. Fronty vnútri adaptéra (napr. žurnál rozšírenia Fortuny) ostávajú vecou adaptéra.

### Nasadenie

1. **Jeden proces** (predvolené): `BOOKMAKERS=fortuna`, adaptér beží vo vláknach scannera.
2. **Dva procesy na jednom stroji**: zber `python -m surebet.ingestion serve` alebo existujúci lokálny server
   (dashboard Fortuny na 8768, receiver Tipsportu na 8765) vystaví `/odds/v1`; scanner má
   `INGEST_REMOTE=fortuna=http://127.0.0.1:8768`.
3. **Dva stroje**: to isté s `INGEST_HOST`, `INGEST_REMOTE_TOKEN` a zosynchronizovanými hodinami (posun nad
   5 s označí zdroj za nepoužiteľný). Viac strojov sa neodporúča skôr, než meranie ukáže, že jeden nestačí.

## 5. Most do arbitráže

- `semantics.engine_market(sport, sem)` je jediné miesto, kde vzniká kľúč trhu. Adaptér význam **opíše**
  (rodina, počet výsledkov, obdobie, riadny čas/predĺženie, jednotka, čiara), kľúč nikdy neskladá. Pravidlo
  existuje len pre kombinácie, ktoré scanner vie správne porovnať; ostatné vrátia dôvod.
- Dôvody vyradenia (počítajú sa pri každom exporte, `ingest_status.json`):
  zápas – `fixture_<stav>`, `sport_unmapped`, `sport_filtered`, `no_participants`, `no_start`, `started`,
  `no_engine_markets`; trh – `unclassified`, `engine_unsupported`, `duplicate_key`, `market_<stav>`,
  `clock_ahead`, `stale`, `no_offered_selection`; zdroj – `source_unusable`, `shadowed`.
- `Quote` má nové polia `expires` (= `confirmed_at + max_age`) a `trace` (`zdroj|trh|výber` – natívne ID
  na ladenie). `arbitrage._fresh` vyradí kurz po `expires` **vždy**, nezávisle od `MAX_ODDS_AGE_MIN`, takže
  ani zoznam v cache nemôže dať do tipu prepadnutý kurz.
- Rodiny stávkoviek (`arbitrage.BOOK_FAMILY`) sa dopĺňajú z registra (`INFO.family`).
- Pred odoslaním: `main._verify_ingest` požiada adaptér o čerstvý stav zápasu (`refresh`) a prednostné
  obnovovanie (`boost`); tip s neovereným kurzom starším než `INGEST_MAX_SEND_AGE_SEC` sa nepošle.
- Dva trhy jedného zápasu, ktoré by dali rovnaký kľúč, sa vyradia oba (`duplicate_key`) – radšej nič než
  nesprávny kurz.
- Zápas prítomný v LIVE aj PREMATCH zdroji sa berie z LIVE (`shadowed`).

Ladenie nesprávneho páru: `python -m surebet.ingestion explain <kľúč> <id zápasu>` (číta bežiaci export;
scanner ho vystaví s `INGEST_SERVE=1`) ukáže pri každom trhu kľúč alebo dôvod a všetky výbery s rolami.

## 6. Ako návrh odpovedá na riziká

| Riziko | Mechanizmus |
|---|---|
| Poradie, duplikáty, stratené správy | `epoch`/`seq`/`after` v store; duplikát sa ignoruje, medzera vypne zdroj do snímky |
| Zrušené zápasy/trhy | Snímka = plná náhrada; `removed` + tombstones; zápas sa posiela celý, takže chýbajúci trh zmizne |
| Pozastavené trhy/výbery | `status` na zápase, trhu aj výbere; do arbitráže ide len `open` s cenou > 1 |
| Staré dáta | `confirmed_at + max_age` (trh môže mať vlastné), `Health.ttl`, `Quote.expires` |
| Výpadok/reconnect | Adaptér ohlási nepoužiteľný zdroj; po obnovení pošle snapshot (`BatchBuilder.reset()`) |
| Neúplné pokrytie | `Coverage` + `Fixture.complete`/`declared_markets` → `coverage.measure().problems` |
| Nesprávne spárované trhy | Explicitná `Semantics`, žiadne porovnávanie podľa názvu; regresie falošných arbitráží |
| Rozídené hodiny strojov | `wire.MAX_CLOCK_SKEW_SEC`, `bridge.CLOCK_AHEAD_SEC` |
| Monitoring | `ingest_status.json`, `python -m surebet.ingestion status` (kód 1 pri probléme) |

## 7. Čo ostalo po starom a prečo

- Balíky `surebet/fortuna`, `surebet/fortuna_feed`, `surebet/fortuna_validation`, `surebet/tipsport_feed`
  ostali na svojich cestách: sú to vnútornosti adaptérov, odkazujú na ne príkazy v dokumentácii a živá
  vetva Tipsportu. Presun by nič funkčné nepriniesol. Smer závislosti je jediný: zberný proces
  (`fortuna_validation/web.py`, `tipsport_feed/receiver.py`) importuje `bookmakers/<kľúč>/hub_source.py`
  a pripája `/odds/v1`; balík stávkovky nikdy neimportuje server zberača. Fortunin `/snapshot`
  bol odstránený (jediní konzumenti sa presunuli na `/odds/v1`); Tipsportov `/snapshot` ostáva, lebo ho
  používa receiver/dashboard aj `HubSource`.
- Ostatné zdroje (`providers/pulsescore.py`, `providers/extension.py`, Bet365 …) sa nemigrovali – nie sú
  predmetom tejto úlohy. Nová stávkovka sa už pridáva len ako adaptér.
- Pôvodný `providers/fortuna.py` (zber cez prehľad turnajov) ostáva pre `PROVIDERS=fortuna` bez
  `BOOKMAKERS`; s `BOOKMAKERS=fortuna` sa vypne.
- Po zlúčení `main` do vetvy Tipsportu treba v jej nových moduloch zmeniť import
  `from .jsonpatch import …` na `from ..ingestion.transport.jsonpatch import …` (chyba je hlasná – pri importe).

## 8. Obmedzenia a neoverené

- Všetko je overené na zaznamenaných dátach a lokálnych náhradách serverov. Proti skutočnej Fortune ani
  Tipsportu nebežal v tejto práci žiadny automatizovaný test (pravidlo repozitára).
- `semantics.RULES` pokrýva len trhy, ktoré scanner vedel porovnať už predtým. Ďalšie rodiny (presný
  výsledok, hráčske trhy …) sa zbierajú, ale `Semantics` pre ne zatiaľ nemá slovník.
- Vzdialený režim (`INGEST_REMOTE`) nevie požiadať zber o okamžité overenie zápasu (`refresh`); platí preň
  len limit `INGEST_MAX_SEND_AGE_SEC`.
- Zápas sa prenáša celý pri každej zmene ktoréhokoľvek trhu. Namerané na zaznamenanom detaile Fortuny
  (1706 trhov / 2796 výberov): snímka cez `/odds/v1/changes` má 1 455 614 B, prázdna delta približne 400–440 B,
  delta s jedným LIVE zápasom (41 trhov) 1 670 B. Záťaž pri veľa súčasne sa meniacich veľkých zápasoch
  **nebola meraná**; ak by nestačila, riešením je zmena na úrovni trhu v ďalšej major verzii kontraktu.
- Stav je len v pamäti; po reštarte sa čaká na prvý snapshot adaptéra.
- `main._stable_ekey` dáva stabilný kľúč deduplikácie `ts:<id>` iba pre `TipsportCZ`; adaptéry dostávajú
  kľúč z identity spárovaného zápasu ako ostatné zdroje (nezmenené správanie jadra).
- `HYBRID_ENABLED` spolu s `BOOKMAKERS=fortuna` nie je osobitne ošetrené: staršie zdroje Fortuny sa
  jednoducho vypnú podľa `INFO.replaces`.

## 9. Postup zavedenia a stav

Poradie bolo zvolené tak, aby po každom kroku prechádzali pôvodné testy jadra (`python -m surebet.tests`).

| Krok | Čo | Overenie | Stav |
|---|---|---|---|
| 1 | Východiskový stav `origin/main` e639e03 na Pythone 3.11 a 3.14 | `python -m surebet.tests` | hotové |
| 2 | Kontrakt, store, most, pokrytie, beh, sieť (`surebet/ingestion/`) | `python -m surebet.ingestion.tests` | hotové |
| 3 | Jadro: `Quote.expires`/`trace`, `arbitrage._fresh`, rodiny z registra, `main.build_*providers`, `_verify_ingest`, limit veku pri odoslaní | testy kroku 2 (falošné arbitráže, prepadnuté kurzy) + pôvodné testy jadra | hotové |
| 4 | Spoločné transporty vyňaté z Fortuny a Tipsportu | pôvodné sady `fortuna.tests_*`, `tipsport_feed.tests*` bez zmeny výsledku | hotové |
| 5 | Fortuna ako adaptér (natívny PREMATCH + LIVE, zber cez rozšírenie cez `/odds/v1`) | dve orákulá na všetkých záznamoch – referenčná vetva (`fortuna/normalize.build_event`) a produkčný provider (`providers/fortuna.py`): každá ich cena sa zhoduje s novou cestou, nová cesta smie pridať len čiastočne ponúkané trhy; `python -m surebet.bookmakers.fortuna.tests`, `…tests_hub` | hotové |
| 6 | Skill `bookmaker-integration` + kontrolné skripty | základný pokus bez skillu (plán bez merania pokrytia, mapa športov skopírovaná, vymyslený env prepínač) → skill → Tipsport SK integrovaný subagentom len podľa skillu (`surebet/bookmakers/tipsport`, brána `check_integration.py tipsport` OK); 10 pripomienok z tohto behu zapracovaných do skillu | hotové na zaznamenaných dátach; proti živému webu neoverené |
| 7 | Dokumenty každej stávkovky (`INTEGRATION.md`, `COVERAGE.md`, `VERIFICATION.md`) | `.omp/skills/bookmaker-integration/scripts/check_integration.py <kľúč>` | fortuna OK, tipsport OK |

Zostáva mimo tejto práce (zoradené podľa prínosu):

1. Beh adaptéra Fortuny proti skutočnej stránke v prevádzke scannera (`BOOKMAKERS=fortuna`) a porovnanie
   `python -m surebet.ingestion status` s validačným dashboardom.
2. Dôkazy pravidiel vyhodnotenia pre ďalšie typy trhov (futbal: počet gólov, handicap, dvojitá šanca …) –
   postup je v `.omp/skills/bookmaker-integration/references/semantics.md`; každé pravidlo potrebuje dôkaz.
3. Vzdialené overenie už používa `POST /odds/v1/refresh`. Scanner rozlišuje zdroj, zápas, trh a výber. Keď povinná kontrola konkrétnej nohy zlyhá alebo na ňu neostane rozpočet, neprejde ani prepočítaný tip s touto nohou. Samotný vek do 30 s ani potvrdenie susedného výberu nenahrádzajú výsledok kontroly. Úspešná odpoveď musí mať otvorený trh, cenu požadovaného výberu a dôveryhodné potvrdenie od začiatku požiadavky; prepočet používa aktuálne kurzy z OddsStore.
4. Migrácia ostatných zdrojov (PulseScore, rozšírenie pre Niké/DOXXbet/Bet365) na adaptéry – každá samostatne.
