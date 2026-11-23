# Tipsport SK – integrácia

Adaptér: `surebet/bookmakers/tipsport/` · identita kurzov `TipsportSK` (rodina `Tipsport`) · web https://www.tipsport.sk
Stav: overené na záznamoch (voči reálnej stránke NEOVERENÉ) · posledné overenie 16. 11. 2026 (záznamy v `surebet/tipsport_feed/fixtures`, `python -m surebet.ingestion evidence tipsport`)

Registrácia: `INFO = BookmakerInfo(key="tipsport", bookmaker="TipsportSK", family="Tipsport", site="https://www.tipsport.sk", prematch=True, live=True, replaces=("provider:tipsport-sk-live",))` (`__init__.py`). Zapnutím `BOOKMAKERS=tipsport` sa vypne starý LIVE provider scannera (`providers/tipsport_sk_live.py`), ktorý čítal neštandardný `/snapshot` receivera (`main.py:218-221`). Rodina `Tipsport` je už v `arbitrage.BOOK_FAMILY`, takže TipsportSK a TipsportCZ proti sebe nikdy netvoria surebet.

## Čo adaptér zbiera

- **LIVE: áno, všetky trhy, ktoré receiver má.** Zdrojom je LE/LMEG snímka z `surebet/tipsport_feed` (Chrome rozšírenie → receiver). Mapuje sa každý zápas, každý trh (`eventId`) a každý výber (`oppId`) vrátane pozastavených a vrátane trhov, ktorým scanner nerozumie (`semantics=None` + dôvod v `note`). Zápasy pred začiatkom (`notStarted`) sa ako LIVE ceny neexportujú – sú v `Coverage.pending` a v `gaps`; ukončené zápasy sa pošlú so stavom `closed` a most ich vykáže ako `fixture_closed`.
- **PREMATCH: áno, snímky sa zbierajú a počítajú, ale do arbitráže nevstupujú.** Adaptér mapuje TOP prehľad, ponuku športu/súťaže aj detail zápasu; zdroj je vždy `Health.usable=False` s dôvodom, pretože kontinuita predzápasových kurzov nie je potvrdená (`docs/tipsport-prematch-discovery.md`, pravidlo v `AGENTS.md`). Tým je splnené „zbieraj všetko, porovnávaj len doložené“: dáta sú viditeľné v `ingest_status.json` a v `evidence`, ale nemôžu vytvoriť tip.
- **Vedome sa nezbiera:** trhy z per-zápasových LMJPID/MID socketov (detailové kanály; rozšírenie ich v bežnom režime neodoberá), merací kanál kapacity (`/ingest-measure`), historické kurzy a stávkové karty. Dáta berie iba z prehliadača používateľa.
- **Športy:** mapuje sa 8 športov scannera (futbal, hokej, tenis, basketbal, volejbal, stolný tenis, hádzaná, ešporty). Ostatných 18 `SUPERSPORT` uzlov katalógu (florbal, futsal, box, golf, snooker, šípky…) sa zbiera ako `sport_unmapped` a nikdy sa nepremenuje na podobný šport.

## Objavovanie zápasov a trhov

**LIVE (fakt, záznamy `entities_snapshot.json`/`odds_snapshot.json` + `updates_tezt.jsonl`):**

1. **Zápasy** – `GET /rest/offer/v1/live/in-play/entities` (LE). Odpoveď je `{"patches": [{"version": V, "value": {"superSports", "sports", "competitions", "matches"}}]}`. Zápas nesie `id`, `competitionId`, `sportId`, `superSportId`, `nameFull`, `nameAbbr`, `dateStart`, `score.scoreOffer`, `score.statusOffer`, `url`, `ended`, `notStarted`, `countEventTables`. Zoznam je kompletný zoznam LIVE entít servera – to je `Coverage.declared["fixtures"]`. End-of-list sa nepoznáva stránkovaním (žiadne nie je), ale úplnosťou snímky.
2. **Kurzy** – `GET /rest/offer/v1/live/in-play/event-groups/odds` (LMEG). `matchEventGroups[].eventGroups[].cells[].info` nesie `eventGroupId` (typ trhu), `eventId` (ID trhu), `oppId` (ID výberu), `label`, `oppName`, `odd`, `bettingEnabled`, `dateClosed`. Prázdna bunka je `null` alebo `info` s `null` hodnotami a nie je príležitosť (`feed.py:236-238`). Snímka LMEG **nie je** úplný zoznam trhov zápasu: `countEventTables` hovorí 44 trhov, snímka ich má 2–6 (`evidence`, tabuľka nižšie). To je meraná medzera, nie tichý výpadok.
3. **Názvy trhov** – `POST /rest/offer/v1/live/event-groups/matches` (`eventGroupSelectors[].choices[]`: `eventGroupId` → `name`, `hasLabel`, `expectedOppCount`). Stránka ho sťahuje znova po udalosti `LEDC`; adaptér názov používa len ako popis, nikdy ako identitu.
4. Nový/zrušený zápas sa pozná podľa novej LE snímky alebo patchu; `zrušený` = chýba v ďalšej snímke (store ho pošle ako `removed`). Detailové trhy zatvoreného zápasu miznú s LMEG aktualizáciou.

**PREMATCH (fakt, záznamy `prematch/`):**

1. **Katalóg** – `GET /rest/offer/v6/sports` → strom `data.children[]` s `type` (`ROOT`, `CATEGORY`, `SUPERSPORT` 25, `SPORT` 55, `COMPETITION` 301) a `(type, id)` identitou; holé `id` nie je jedinečné (`SUPERSPORT:40` ≠ `COMPETITION:40`).
2. **Prehľad** – `GET /rest/offer/v1/matches/top` (TOP, 29 zápasov v zázname) a `POST /rest/offer/v2/offer?limit=75` (`offerSuperSports[].tabs[].offerCompetitionAnnuals[].matches[].oppRows[].oppsTab[]`). Tab nesie `matchView` (napr. `WINNER_WHOLE_MATCH`), bunka `label`/`type` (`1`, `10`, `x`, `x2`, `2`) a `eventId`. `pagination` v záznamoch vždy `{page: 1, nextPage: false}` – ďalšie stránky NEOVERENÉ.
3. **Detail** – `GET /rest/offer/v3/matches/{id}` → `match.eventTables[]` s `id`, `name`, `eventStatId`, `boxes[].cells[]` (`id` = oppId, `eventId`, `oppNumber`, `name`, `odd`, `active`, `dateClosed`). Jeden `eventTable` môže niesť viac trhov (1X2 a dvojitá šanca majú v tabuľke `t-1gp1-1` rôzne `eventId`). Detail je úplný zoznam trhov zápasu (9 tabuliek / 14 trhov / 40 buniek v zázname `8424987`).
4. **Koniec zoznamu** ponuky sa v záznamoch nedá overiť (vždy prvá stránka, `nextPage=false`); `matchesTotalCount` športového bloku sa zhoduje s počtom načítaných zápasov, čo potvrdzuje iba prvú stránku. Preto je to v `gaps`.

## Transport a protokoly

- **LIVE WebSocket:** Engine.IO 4 / Socket.IO, `wss://www.tipsport.sk/socket.io/?EIO=4&transport=websocket`, handshake `pingInterval 25000`, `pingTimeout 20000`. Namespaces `/LEIsk` a `/LMEGIsk`; udalosti `LE` (entity), `LMEG` (kurzy), `LEDC` (signál na obnovu katalógu trhov). Rámec `42/LEIsk,["LE",{"version":V+1,"patch":[…]}]`; `patch` je JSON Patch RFC 6902 (`add`, `remove`, `replace`, `move`, `copy`; `test` sa nevyskytol a parser ho odmietne). Identitu výberu nesie `oppId`, trhu `eventId`, zápasu `matchId` – indexy v cestách patcha nie sú ID (`fixtures/README.md`).
- **REST:** verejné GET/POST endpointy vyššie; hlavičky len `Accept: application/json`, `Accept-Language: sk-SK`. Adaptér sám nič neposiela – požiadavky robí stránka v používateľovej karte a rozšírenie ich iba číta cez CDP `Network.enable`/`getResponseBody`.
- **Rozšírenie → receiver:** `POST http://127.0.0.1:8765/ingest`, protokol 2, telo `{"protocol":2,"client":…,"source":{"tab_id","generation","path","mode"},"messages":[…]}`; správy `rest`, `ws_event`, `ws_open/closed/error`, `ws_handshake`, `ws_ping`, `ws_ns`, `attached/detached`, `heartbeat`, `resync_reload`. `/ingest` prijme len `Origin: chrome-extension://…` a `Host` 127.0.0.1 (`docs/tipsport-live-feed.md`).
- **Receiver → scanner:** `GET /odds/v1/sources` a `/odds/v1/changes` (`ingestion/wire.py`), ktoré receiver vystaví cez `bookmakers/tipsport/hub_source.HubExport` (`receiver.py:1060-1075`, `:1160-1167`). Toto je jediná cesta, ktorou sa Tipsport dostane do scannera; adaptér v procese scannera je `wire.RemoteAdapter` na tú istú adresu.
- **Chovanie pri chybe:** 401/403/odmietnutý WebSocket/`ws_error` = terminálny stav zdroja (`Health.usable=False`, dôvod v `reasons`); 429 sa rieši novou snímkou – receiver len stratí aktuálnosť, kým nepríde. Adaptér nemá vlastné retry.

## Úvodný stav a priebežné aktualizácie

- **LIVE:** stránka stiahne LE aj LMEG snímku (`{"patches":[{"version","value"}]}`, práve jedna položka), potom prichádzajú verziované `LE`/`LMEG` udalosti. Parser drží pre každý stream vlastnú súvislú verziu: `v = aktuálna+1` sa aplikuje, `v <= aktuálna` sa ignoruje, `v > aktuálna+1` je medzera – stav je `stale`, správy sa odložia a nič sa nedomýšľa. Správy pred snímkou sa po nej doplnia; snímka nesmie byť staršia než posledná aplikovaná verzia ani než známa neprehrateľná aktualizácia (`stream.py:51-69`). Duplicitná správa je `outdated` a nemení stav.
- **Obnova:** po výpadku WS alebo strate verzie musí prísť nová REST snímka (F5 alebo auto-resync rozšírenia); receiver aj parser to vyžadujú (`need_snapshot`). Kým nepríde, `Health.usable=False` a most nič neexportuje.
- **PREMATCH:** iba snímky, žiadne push aktualizácie; `PrematchFeed` drží najnovšiu odpoveď pre každý pozorovaný rozsah (endpoint + obsah + záložka + stránka). Hub mieša snímky podľa `(zápas, eventId)`: novšia odpoveď prepíše staršiu bez ohľadu na endpoint (`hub_source` to nemení) – v zázname preto má detailový zápas o jednu bunku dvojitej šance menej, než mal samotný detail (test `test_recorded_is_valid_and_keeps_everything` to dokumentuje).
- **Zdroj je nepoužiteľný, keď:** receiver nemá spojenie (DISCONNECTED), niektorý stream je stale (medzera, chybný patch, ticho > `pingInterval+pingTimeout` = 45 s), alebo rozšírenie nedodalo dáta 15 s. Vtedy `Health.usable=False` s konkrétnym dôvodom a `Quote.expires` sa neuplatní, lebo žiadne kurzy nejdú von.
- **PREMATCH je nepoužiteľný vždy** – dôvod je v `Health.reasons` (kontinuita nepotvrdená) a nikdy nie je `usable=True`, aj keď snímky existujú.
- **Vek:** LIVE `max_age` = 30 s (`LIVE_MAX_AGE_SEC` v `config.py`, rovnaká hodnota ako knižnica používala pre LIVE), PREMATCH 300 s. `Fixture.confirmed_at` LIVE = čas posledného rámca, ktorý stav potvrdil; každý trh PREMATCH má vlastný `confirmed_at` = čas svojej snímky. `observed_at` je čas poslednej **zmeny obsahu** (pri LIVE `updated_at` výberu, pri PREMATCH `captured_at`), aby nezmenený zápas cestoval ako potvrdenie (`confirmed`), nie ako celý zápas.

## Prečo táto stratégia

- **Vlastný Python klient nie je implementovaný.** Automatizovaný prehliadač dostal od Tipsportu HTTP 403; stránka funguje v bežnej Chrome karte, preto dáta číta rozšírenie (`docs/tipsport-live-feed.md`). Adaptér preto nesie iba preklad už parsovaného stavu, nie protokol.
- **Receiver vystaví kontrakt, scanner ho číta.** Alternatíva „adaptér polluje `/snapshot` receivera“ by duplikovala detekciu straty a čerstvosti na dvoch miestach; `wire.respond` + `INGEST_REMOTE` (alebo `build()` → `RemoteAdapter`) dávajú kontinuitu a karanténu presne raz, v `ingestion/store.py`. Receiver je navyše ten proces, ktorý dáta naozaj vlastní.
- **PREMATCH zámerne bez `usable`.** Kontinuita predzápasových aktualizácií nie je doložená a význam/90-minútové pravidlo trhov tiež nie, preto sa predzápasová vetva do scannera nemapuje. Snímky sa zbierajú a merajú, aby bola medzera viditeľná.
- **Trh so sémantikou, ktorému chýba ponúknutý výsledok, ide ako `SUSPENDED`.** Inak by engine prečítal 3-cestný trh (napr. s pozastavenou remízou) ako 2-cestný a mohol dať surebet s nekrytou remízou (`mapping.market`, test `test_valid_arbitrage_and_false_positives`).
- **Neklasifikuje sa nič bez dôkazu.** Víťaz 1X2 (a jeho dvojitá šanca) áno, pretože sada výsledkov aj obdobie sú v dátach; rovnako sety/štvrtiny a čiarové trhy, ktorých jednotka a rozsah sú zjavné z typu/názvu a buniek (tenis gamy, stolný tenis/volejbal body, basketbal body a handicap vrátane predĺženia). Futbalové a hokejové totaly/handicapy, gamy a „kto dá gól“ nie (`KNOWN_UNMAPPED`). Futbalové totaly do scannera nepatria (`AGENTS.md`).

## Znovupoužité spoločné komponenty

| Vrstva | Súbor | Použitie v Tipsporte |
|---|---|---|
| Kontrakt `surebet-odds/1` | `ingestion/contract.py` | `Batch`/`Fixture`/`Market`/`Selection`/`Semantics`/`Health`/`Coverage` |
| Skladanie rozdielu | `ingestion/adapter.py` (`BatchBuilder`, `Item`) | snapshot/delta, `confirmed`, `removed` pre oba zdroje |
| Kontinuita a stav | `ingestion/store.py` | posledný stav na zdroj, tombstones, odmietnuté dávky |
| Význam → kľúč | `ingestion/semantics.py` | jediné miesto vzniku kľúča scannera |
| Most | `ingestion/bridge.py` | `Event`/`Quote` a dôvody vyradenia |
| Pokrytie | `ingestion/coverage.py` | zozbierané vs. deklarované, problémy |
| Prenos medzi procesmi | `ingestion/wire.py` | `respond` v receiveri, `RemoteAdapter` v scanneri |
| Parser a stav Tipsportu | `tipsport_feed/feed.py`, `stream.py`, `prematch.py`, `hub.py` | LE/LMEG snímky, verzie, JSON Patch, predzápasové snímky, izolácia kariet |
| Doprava a protokol | `tipsport_feed/receiver.py`, `source.py` | protokol 2, parser rámcov, `RecordedTipsportSource` |
| Testovacie dáta | `tipsport_feed/fixtures/` | očistené záznamy (pozri `fixtures/README.md`) |

Špecifické pre Tipsport (zámerne nezdieľané): `mapping.py` (natívne kódy trhov → `Semantics`, mapovanie športov a období), `hub_source.py` (stav receivera → dávky a `/odds/v1`) a pravidlo sledovania čerstvosti podľa rámcov. Verzionovaný JSON Patch engine (`tipsport_feed/stream.py`) ostáva v `tipsport_feed`, lebo je to synchronizačná schéma jednej stávkovky.

## Mapovanie na kontrakt

- **Identita.** `Fixture.id` = natívne `matchId`, `Market.id` = `eventId`, `Selection.id` = `oppId`, `Market.type_id` = `eventGroupId` (LIVE) alebo `eventStatId` (detail) alebo `matchView` (ponuka). `oppId` je jedinečné v rámci snímky (parser to vynucuje), `eventId` v rámci zápasu. Či zápas prejde z PREMATCH do LIVE s tým istým ID, NEOVERENÉ – zdroje sú oddelené a PREMATCH sa nepoužíva.
- **Šport.** `sport_raw` = natívne `superSportId`; mapovanie podľa neho, nie podľa názvu: 16→soccer, 23→icehockey, 43→tennis, 7→basketball, 47→volleyball, 40→tabletennis, 20→handball, 188→esports. Ostatné sú v `mapping.UNMAPPED_SPORTS` a idú ako `sport_unmapped`.
- **Účastníci a čas.** `nameFull` v tvare „domáci - hostia“ → `home`/`away`; `start` = `dateStart`/`dateClosed` (ISO s pásmom → unix); `url` = web + relatívna cesta. `score` sa posiela len pre futbal a ešporty a v tvare `1-0` (Tipsport posiela `1:0`), `clock` = `statusOffer`.
- **Kurz a stav.** `price` = `odd`, ak je > 1, inak `None` (pôvodná hodnota v `extra.raw_odds`); `status` = `open` pri `bettingEnabled=true`, inak `suspended`. `available` z receivera sa do stavu nepremieta – je to stav odberu, nie stav stávkovky.
- **Deklarovaný rozsah.** `Fixture.declared_markets` = `countEventTables` (LIVE z LE entity, PREMATCH z ponuky/TOP); `complete=True` len pri detailovom zápase (celý zoznam trhov) a pri LIVE vtedy, keď počet trhov dosiahne `countEventTables`.

| Natívny typ (rodina) | Športy | `Semantics` | Kľúč scannera | Dôkaz |
|---|---|---|---|---|
| `WINNER_3W_2W_2W_3U` (LIVE), `WINNER_3W` + tabuľka „Výsledok zápasu“ (detail), `WINNER_WHOLE_MATCH` (ponuka), výsledky `1/0/2` | soccer, icehockey, basketball, handball | winner/3/match/regulation | `h2h` (futbal), `h2h_regtime` (ostatné) | 3 výsledky s remízou; v hokeji/basketbale/hádzanej existuje remíza len v riadnom čase; pre futbal pravidlo prevzaté z legacy providera (`providers/tipsport_sk_live.py:1-10`) – NEOVERENÉ voči pravidlám Tipsportu |
| `WINNER_3W_2W_2W_2U` (LIVE), `WINNER_WHOLE_MATCH` s `1/2` | tennis, tabletennis, esports | winner/2/match/na | `h2h` | dva výsledky 1/2, remíza v týchto športoch neexistuje |
| `WINNER_HALFTIME` (LIVE), výsledky `1/0/2` | soccer, basketball, handball | winner/3/half1/regulation | `1h_h2h` (futbal) | kód trhu a label `1.pol`; polčas je súčasť trhu, nie odvodenina z poradia |
| `WINNER_3W*`/`WINNER_WHOLE_MATCH` s výsledkami `10/12/02` | soccer, icehockey, basketball, handball | double_chance/3/match/regulation | `dc` (futbal, hokej) | labely sú presne doplnky 1/X/2 v tom istom trhu/riadku ako 1X2 |
| `WINNER_2W_SET` (LIVE), výsledky `1/2`, `label` „N.s“ | tennis, tabletennis, volleyball | winner/2/setN/na | `setN_h2h` | kód typu a segment z `label` („2.s“, long_label „Víťaz 2. setu“); remíza v sete neexistuje |
| `WINNER_QUARTER` (LIVE), výsledky `1/0/2`, `label` „N.št“ | basketball | winner/3/quarterN/regulation | `qN_h2h` | trojcestný s „Remíza“ (remíza v štvrtine len v riadnom čase); dvojcestný variant sa neklasifikuje |
| `ASIAN_TOTAL_WHOLE_MATCH_GAMS` / `ASIAN_TOTAL_SET_GAMS` (LIVE), bunky „- N“/„+ N“ | tennis | totals/2/match/na (games), setN/na (games) | `games_totals_N`, `setN_games_totals_N` | kód typu + názov + tvar buniek (Menej/Viac); tenis nemá predĺženie |
| `ASIAN_TOTAL_SET_POINTS` (LIVE), bunky „- N“/„+ N“, `label` „N.s“ | tabletennis, volleyball | totals/2/setN/na (points) | `setN_pts_totals_N` | kód typu + segment z `label` + tvar buniek |
| `ASIAN_TOTAL_QUARTER_POINTS` (LIVE), bunky „- N“/„+ N“, `label` „N.št“ | basketball | totals/2/quarterN/regulation (points) | `qN_pts_totals_N` | kód typu + segment; štvrtina je segment bez predĺženia |
| `ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS` (LIVE), bunky „- N“/„+ N“ | basketball | totals/2/match/overtime (points) | `pts_totals_N` | typ aj názov „Počet bodov vrátane predĺženia“ → rozsah predĺženie |
| `ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME` (LIVE), bunky „1 (+ N)“/„2 (- N)“ | basketball | handicap/2/match/overtime (points), čiara domácich | `pts_ah_±N` | názov „Handicap vrátane predĺženia“; bunky nesú stranu a zrkadlovú čiaru domácich/hostí |

Pozastavená remíza v 3-cestnom trhu robí trh `SUSPENDED` (viď „Prečo táto stratégia“). Trhy bez významu (`ASIAN_TOTAL-1/1`, `TOTAL_PARTICIPANT`, `ASIAN_HANDICAP_2W_AWAY`, `BOTH_SHOOTS*`, `WINNER_GAME`, `XTH_GOAL`, `ASIAN_TOTAL_WHOLE_MATCH_GOALS`, `HALFTIME_VS_FULLTIME`, `HALFTIME_OR_FULLTIME`, `TOP_MATCHES`, ...) idú s `semantics=None` a dôvodom z `mapping.KNOWN_UNMAPPED` alebo z `note` (neočakávaná/neúplná sada výsledkov, nepodložený rozsah). Zdrojom pravdy o význame nikdy nie je názov trhu: ten sa používa na rozlíšenie tabuliek detailu a (pri čiarových/segmentových trhoch) natívny `label` na obdobie; jednotka a rozsah idú z typu/názvu.

## Konfigurácia, spustenie, testy

```bash
# 1. zber: receiver (používateľ má v Chrome otvorenú kartu tipsport.sk a rozšírenie z tipsport_feed)
./venv/bin/python -m surebet.tipsport_feed.receiver --record /tmp/tipsport.jsonl
# 2. scanner: buď vzdialený export, alebo adaptér v procese (obe čítajú to isté /odds/v1)
BOOKMAKERS=tipsport INGEST_REMOTE=tipsport=http://127.0.0.1:8765 ./venv/bin/python -m surebet.main
BOOKMAKERS=tipsport ./venv/bin/python -m surebet.main          # build() -> RemoteAdapter na TIPSPORT_SK_LIVE_URL
```

`TIPSPORT_SK_LIVE_URL` (predvolene `http://127.0.0.1:8765`) je adresa receivera; žiadna nová voľba v `config.py` nebola potrebná. Bez bežiaceho receivera adaptér nič nevymyslí: `status()` hlási chybu a store zdroj po `ttl` označí za nepoužiteľný.

```bash
./venv/bin/python -m surebet.bookmakers.tipsport.tests   # 12 testov, offline
./venv/bin/python -m surebet.ingestion evidence tipsport # tabuľky do COVERAGE.md
./venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py tipsport
```

## Ladenie

- `python -m surebet.ingestion status` – pokrytie a dôvody vyradenia z `ingest_status.json`; pri Tipsporte očakávaj problémy „menej trhov, než stávkovka uvádza“ (LIVE snímka nie je úplná) a známe medzery PREMATCH.
- `python -m surebet.ingestion explain tipsport <matchId>` – pri každom trhu kľúč alebo dôvod (`unclassified`, `engine_unsupported`, `market_suspended`, `stale`, `duplicate_key`).
- `GET http://127.0.0.1:8765/status` – stav receivera (CONNECTED/STALE/DISCONNECTED, verzie, straty, chyby); `GET /snapshot` je pôvodný normalizovaný pohľad pre ľudí, `/prematch/snapshot` predzápasové snímky, `/odds/v1/*` kontrakt pre scanner.
- Typické poruchy: `source_unusable` = receiver nehlási CONNECTED (zatvorená karta, výpadok WS, medzera verzií); prázdne `prices` pri LIVE = všetky trhy zápasu sú neklasifikované alebo pozastavené (pozri `explain`); po reštarte receivera sa čaká na novú snímku.

## Známe obmedzenia

- **Voči skutočnej stránke nič z tohto nebolo overené.** Všetky čísla a správanie pochádzajú zo záznamov z 5. 11. 2026 (`surebet/tipsport_feed/fixtures`), z kódu parsera a z dokumentácie; proti Tipsportu nešla v tejto práci žiadna automatizovaná požiadavka.
- **LIVE snímka LMEG nie je úplný zoznam trhov.** Server deklaruje napr. 44 `eventTables`, snímka má 2–6 trhov na zápas; chýbajúce trhy sú viditeľné iba ako market shortfall a `partial_fixtures`. Detailové kanály (`LMJPID`, per-zápasové sockety) adaptér neodoberá.
- **Predzápasové trhy sa neporovnávajú** (Health nepoužiteľný), takže aj správne klasifikovaný 1X2 z detailu ostáva mimo arbitráže. Zapnutie je samostatné rozhodnutie s dôkazom kontinuity a 90-minútových pravidiel.
- **Klasifikácia je úzka** (5 rodín pravidiel, 8 športov): víťaz zápasu/segmentu, jeho 1. polčas, dvojitá šanca, setové gamy/body a basketbalové body/handicap. Hokejové a futbalové totaly/handicapy, hráčske a „kto dá gól“ trhy sa zbierajú, ale neporovnávajú; `KNOWN_UNMAPPED`/`note` uvádza dôvod pri každom type.
- **Futbalový 1X2 je prevzatý z legacy providera** a nie je doložený pravidlami Tipsportu (riadny čas vs. predĺženie v pohárových zápasoch). Rovnaké riziko nesie aj `dc` a `1h_h2h`.
- **PREMATCH `countEventTables` meria tabuľky, nie trhy** – jedna tabuľka môže niesť dva trhy (1X2 + dvojitá šanca), preto porovnanie `declared_markets` vs. počet trhov nie je presná rovnica; detail ani neuvádza počet trhov.
- **Ponuka PREMATCH je neoverená za prvou stránkou** (`nextPage=false` vždy), takže `Coverage.declared` pre zápasy sa nepočíta z `matchesTotalCount` a `gaps` to hovorí.
- **Hub mieša predzápasové snímky podľa `(zápas, eventId)`** – novšia ponuka prepíše starší detail toho istého trhu (v zázname o bunku menej). Adaptér to nemení; v `evidence` je to vidieť ako rozdiel medzi riadkom detailu a zlúčeným stavom.
- **Vzdialený režim nevie `refresh`/`boost`**, takže pred odoslaním tipu platí len `INGEST_MAX_SEND_AGE_SEC`; overenie zápasu pred upozornením pre Tipsport neexistuje.
- **`observed_at` = čas poslednej zmeny obsahu** (nie čas prijatia snímky); pre trh bez času zmeny je 0.0. Je to voľba pre lacné delty – `confirmed_at` nesie čerstvosť.
- **Skóre sa posiela len pre futbal a ešporty** a v tvare `1-0`; iné športy ho neposielajú, aby matcher neporovnával nekompatibilné tvary.
- **Chovanie pri 401/403/429 na REST/WS nebolo v tejto práci odmerané** – rieši ho receiver (stav DISCONNECTED/STALE) a adaptér ho len preberá ako nepoužiteľný zdroj.
