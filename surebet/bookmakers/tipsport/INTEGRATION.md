# Tipsport SK – integrácia

Adaptér: `surebet/bookmakers/tipsport/` · identita kurzov `TipsportSK` (rodina `Tipsport`) · web https://www.tipsport.sk
Stav: overené na záznamoch (voči reálnej stránke NEOVERENÉ) · posledné overenie 24. 11. 2026 (záznamy v `surebet/tipsport_feed/fixtures`, `python -m surebet.ingestion evidence tipsport`)
Zdroje: `live` (receiver `surebet/tipsport_feed`, Chrome rozšírenie) a `prematch-cdp` (CDP brána nad `tools/bet365-cdp/tipsport.mjs`).
Samostatné prevádzkové verdikty a ich rozsah: `VERIFICATION.md`.

Registrácia: `INFO = BookmakerInfo(key="tipsport", bookmaker="TipsportSK", family="Tipsport", site="https://www.tipsport.sk", prematch=True, live=True, replaces=("provider:tipsport-sk-live",))` (`__init__.py`). Zapnutím `BOOKMAKERS=tipsport` sa vypne starý LIVE provider scannera (`providers/tipsport_sk_live.py`), ktorý čítal neštandardný `/snapshot` receivera (`main.py:218-221`). Rodina `Tipsport` je už v `arbitrage.BOOK_FAMILY`, takže TipsportSK a TipsportCZ proti sebe nikdy netvoria surebet.

## Čo adaptér zbiera

- **LIVE: áno, všetky trhy, ktoré receiver má.** Zdrojom je LE/LMEG snímka z `surebet/tipsport_feed` (Chrome rozšírenie → receiver). Mapuje sa každý zápas, každý trh (`eventId`) a každý výber (`oppId`) vrátane pozastavených a vrátane trhov, ktorým scanner nerozumie (`semantics=None` + dôvod v `note`). Zápasy pred začiatkom (`notStarted`) sa ako LIVE ceny neexportujú – sú v `Coverage.pending` a v `gaps`; ukončené zápasy sa pošlú so stavom `closed` a most ich vykáže ako `fixture_closed`.
- **PREMATCH (natívna vetva receivera): áno, snímky sa zbierajú a počítajú, ale do arbitráže nevstupujú.** Adaptér mapuje TOP prehľad, ponuku športu/súťaže aj detail zápasu; zdroj je vždy `Health.usable=False` s dôvodom, pretože kontinuita predzápasových kurzov nie je potvrdená (`docs/tipsport-prematch-discovery.md`, pravidlo v `AGENTS.md`). Ceny z tejto vetvy vidno v `ingest_status.json` a v `evidence`, ale nemôžu vytvoriť tip; použiteľná predzápasová cesta je iba `prematch-cdp` nižšie.
- **Vedome sa nezbiera:** trhy z per-zápasových LMJPID/MID socketov (detailové kanály; rozšírenie ich v bežnom režime neodoberá), merací kanál kapacity (`/ingest-measure`), historické kurzy a stávkové karty. Dáta berie iba z prehliadača používateľa.
- **PREMATCH cez CDP (`prematch-cdp`): áno, celé trhy detailu a ceny z ponuky.** Druhý producent tej istej stávkovky: `tools/bet365-cdp/tipsport.mjs` v automatizovanej Chrome karte stiahne zoznam ponuky (`v2/offer`), detail zápasu (`v3/matches/{id}`) a bulk pohľady (`v3/offer`, jeden `matchView` pre všetky zápasy a športy), brána ich odovzdá `cdp_source.CaptureSource`. Zdroj je `Health.usable=True` a jeho ceny vstupujú do arbitráže (rozhodnutie nižšie), na rozdiel od natívnej predzápasovej vetvy receivera. Vedome sa nezbiera: LIVE (to je `live` zdroj receivera), katalóg `v6/sports`, TOP prehľad a stránkovanie ponuky.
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

**PREMATCH cez CDP (`cdp_source.py`, zdroj `prematch-cdp`):**

1. **Zoznam** – `GET /rest/offer/v2/offer?limit=1000` s telom `{"results":false,...,"type":"SUPERSPORT","id":16,"withLive":false}` (telom je JSON **text**, GET nemá `body`). Ceny sa čítajú z `offerSuperSports[].tabs[].offerCompetitionAnnuals[].matches[].oppRows[].oppsTab[]`; zdrojom identity je `match.id`, `oppsTab[].id` (oppId), `oppsTab[].eventId`.
2. **Detail** – `GET /rest/offer/v3/matches/{id}?fromResults=false`; `match.eventTables[]` je úplný zoznam trhov zápasu. Detail je autoritatívny stav cien v čase `captured_at`, preto zakladá fixture so `complete=True`.
3. **Plán** – `plan()` vracia `{"wanted": [id…]}` pre zápasy bez čerstvého detailu (nikdy nestiahnuté alebo staršie než `PREMATCH_MAX_AGE_SEC`), najskôr začínajúce; `tipsport.mjs` z neho berie `plan.wanted.tipsport`. Po `max_age` sa detail pýta znova, takže ceny nezostarnú naveky. Bulk ceny poradie nemenia a `complete` neovplyvňujú: keby sa zápas s čerstvým bulkom odsunul za 60. miesto, `tipsport.mjs` by jeho detail obnovoval až po 540 s, čo je viac než `max_age` 300 s.
4. **Bulk pohľady** – `POST /rest/offer/v3/offer?limit=3000` s telom `{"filterByDate":false,"results":false,"limit":3000,"matchViewFilters":[{"matchView":"ASIAN_TOTAL_25","id":{"superSportId":16}},…]}`, jeden pohľad pre všetky športy naraz. Odpoveď je `offerSuperSports[].tabs[].{offerCompetitionAnnuals|subTabs[].offerCompetitionAnnuals}[].matches[].oppRows[].oppsTab[]` (hlavičky stĺpcov v `oppHeaders`); zberač ju posiela ako `{url, body:'{"matchView":…,"sports":[…]}', data, captured_at}`. Zdrojom identity trhu je `matchView` + riadok (`name`/`participant`) + natívne ID buniek (`oppsTab[].id`), nie názov trhu; význam dostane trh len vtedy, keď ho doloží `mapping.classify`, inak `semantics=None` a `note` meno pohľadu. Bulk sa povoľuje len pri pláne brány (`disabled[]`) alebo `collect_all: true`; starý panel ho neposiela. Novší úplný detail je autoritatívny pre celý zápas (staršie bulk trhy zmiznú), novšia odpoveď pohľadu bez riadku zápasu zruší trhy toho pohľadu a starší capture nikdy neprepíše novší.
5. **Orezané uploady** – `trimList` zahadzuje z buniek `id`/`eventId`, `trimDetail` zahadzuje `superSportId`/`competitionId`. Orezaný detail sa odmietne (`trimmed_detail`); orezaný zoznam sa spracuje ako zoznam zápasov bez cien (`complete=False`), aby sa zápas nestratil a `plan()` si vypýtal jeho detail. Zberač sa preto konfiguruje s `collect_all: true` (surové `data`). `trimBulk` naopak ID buniek **zachováva** (bulk trh bez nich nemá identitu) a zahadzuje len polia, ktoré package nečíta.

## Transport a protokoly

- **LIVE WebSocket:** Engine.IO 4 / Socket.IO, `wss://www.tipsport.sk/socket.io/?EIO=4&transport=websocket`, handshake `pingInterval 25000`, `pingTimeout 20000`. Namespaces `/LEIsk` a `/LMEGIsk`; udalosti `LE` (entity), `LMEG` (kurzy), `LEDC` (signál na obnovu katalógu trhov). Rámec `42/LEIsk,["LE",{"version":V+1,"patch":[…]}]`; `patch` je JSON Patch RFC 6902 (`add`, `remove`, `replace`, `move`, `copy`; `test` sa nevyskytol a parser ho odmietne). Identitu výberu nesie `oppId`, trhu `eventId`, zápasu `matchId` – indexy v cestách patcha nie sú ID (`fixtures/README.md`).
- **REST:** verejné GET/POST endpointy vyššie; hlavičky len `Accept: application/json`, `Accept-Language: sk-SK`. Adaptér sám nič neposiela – požiadavky robí stránka v používateľovej karte a rozšírenie ich iba číta cez CDP `Network.enable`/`getResponseBody`.
- **Rozšírenie → receiver:** `POST http://127.0.0.1:8765/ingest`, protokol 2, telo `{"protocol":2,"client":…,"source":{"tab_id","generation","path","mode"},"messages":[…]}`; správy `rest`, `ws_event`, `ws_open/closed/error`, `ws_handshake`, `ws_ping`, `ws_ns`, `attached/detached`, `heartbeat`, `resync_reload`. `/ingest` prijme len `Origin: chrome-extension://…` a `Host` 127.0.0.1 (`docs/tipsport-live-feed.md`).
- **Receiver → scanner:** `GET /odds/v1/sources` a `/odds/v1/changes` (`ingestion/wire.py`), ktoré receiver vystaví cez `bookmakers/tipsport/hub_source.HubExport` (`receiver.py:1060-1075`, `:1160-1167`). Toto je jediná cesta, ktorou sa Tipsport dostane do scannera; adaptér v procese scannera je `wire.RemoteAdapter` na tú istú adresu.
- **Chovanie pri chybe:** 401/403/odmietnutý WebSocket/`ws_error` = terminálny stav zdroja (`Health.usable=False`, dôvod v `reasons`); 429 sa rieši novou snímkou – receiver len stratí aktuálnosť, kým nepríde. Adaptér nemá vlastné retry.
- **CDP brána → package:** WebSocket zberača posiela položky `{url, host, body, data, captured_at, via}`. Brána ich smeruje podľa hostiteľa (`HOSTS = ("tipsport.sk",)`); `via` mimo `None`/`"chance"` je `unknown_via`, hlásenia zberača (`__surebet_blocked`, `__surebet_state`) sa zahodia. Detail z pomocného kanála `chance.mjs` prichádza s `via: "chance"` a patrí tej istej stránke aj zdroju – je to potvrdenie detailu, nie druhý zdroj ani nová identita (`extra["via"] = "chance.sk"`, počítadlo `chance_details`). Bulk pohľad je `POST` s `body` = JSON text `{"matchView":…,"sports":[…]}`; `data` je surová odpoveď pri `collect_all`, inak `trimBulk` (zachová `oppHeaders`, `matchView`, `id`/`participantHome`/`participantVisiting` a bunky s `id`/`eventId`/`label`/`odd`/`bettingEnabled`). `via: "chance"` pri bulku je `chance_list` (Chance nesie len detail). Brána drží zámok `TipsportSK/prematch`, package nelockuje.
- **CDP Chrome karta:** samostatný profil Chromium ovláda `tools/bet365-cdp/*.mjs` (CDP `Network.enable` + `getResponseBody`). Je to browser-dependent zber: bez karty a bez prihlásenia sa nič nestiahne a package nemá náhradnú cestu. Žiadne reálne požiadavky na Tipsport v tejto práci nešli.

## Úvodný stav a priebežné aktualizácie

- **LIVE:** stránka stiahne LE aj LMEG snímku (`{"patches":[{"version","value"}]}`, práve jedna položka), potom prichádzajú verziované `LE`/`LMEG` udalosti. Parser drží pre každý stream vlastnú súvislú verziu: `v = aktuálna+1` sa aplikuje, `v <= aktuálna` sa ignoruje, `v > aktuálna+1` je medzera – stav je `stale`, správy sa odložia a nič sa nedomýšľa. Správy pred snímkou sa po nej doplnia; snímka nesmie byť staršia než posledná aplikovaná verzia ani než známa neprehrateľná aktualizácia (`stream.py:51-69`). Duplicitná správa je `outdated` a nemení stav.
- **Obnova:** po výpadku WS alebo strate verzie musí prísť nová REST snímka (F5 alebo auto-resync rozšírenia); receiver aj parser to vyžadujú (`need_snapshot`). Kým nepríde, `Health.usable=False` a most nič neexportuje.
- **PREMATCH:** iba snímky, žiadne push aktualizácie; `PrematchFeed` drží najnovšiu odpoveď pre každý pozorovaný rozsah (endpoint + obsah + záložka + stránka). Hub mieša snímky podľa `(zápas, eventId)`: novšia odpoveď prepíše staršiu bez ohľadu na endpoint (`hub_source` to nemení) – v zázname preto má detailový zápas o jednu bunku dvojitej šance menej, než mal samotný detail (test `test_recorded_is_valid_and_keeps_everything` to dokumentuje).
- **Zdroj je nepoužiteľný, keď:** receiver nemá spojenie (DISCONNECTED), niektorý stream je stale (medzera, chybný patch, ticho > `pingInterval+pingTimeout` = 45 s), alebo rozšírenie nedodalo dáta 15 s. Vtedy `Health.usable=False` s konkrétnym dôvodom a `Quote.expires` sa neuplatní, lebo žiadne kurzy nejdú von.
- **PREMATCH je nepoužiteľný vždy** – dôvod je v `Health.reasons` (kontinuita nepotvrdená) a nikdy nie je `usable=True`, aj keď snímky existujú.
- **PREMATCH cez CDP:** každý upload je snímka jedného zápasu (detail) alebo zoznamu. Package drží pre každý zápas najnovší detail (`_details`) a najnovší záznam zo zoznamu (`_listed`); starší `captured_at` prichádzajúci po novšom sa ticho zahodí (requeue), takže ceny nikdy necúvnu. Detail nahrádza zoznam celý (`complete=True`), zoznam detail neprepíše – s výnimkou, keď detail už prestal platiť (`confirmed_at <= now - 300 s`): vtedy slovo berie novší zoznam, aby sa jeho čerstvé ceny nezahodili a zápas neuviazol v `stale`; `complete=False` a `plan()` si detail aj tak vypýta. Po 300 s od `confirmed_at` trh prestane platiť (`stale` v moste) a `plan()` si vypýta nový detail. Dávka je snímka po štarte/`resync`, inak delta s `confirmed`/`removed`.
- **Vek:** LIVE `max_age` = 30 s (`LIVE_MAX_AGE_SEC` v `config.py`, rovnaká hodnota ako knižnica používala pre LIVE), PREMATCH 300 s. `Fixture.confirmed_at` LIVE = čas posledného rámca, ktorý stav potvrdil; každý trh PREMATCH má vlastný `confirmed_at` = čas svojej snímky. `observed_at` je čas poslednej **zmeny obsahu** (pri LIVE `updated_at` výberu, pri PREMATCH `captured_at`), aby nezmenený zápas cestoval ako potvrdenie (`confirmed`), nie ako celý zápas.

## Prečo táto stratégia

- **Vlastný Python klient nie je implementovaný.** Automatizovaný prehliadač dostal od Tipsportu HTTP 403; stránka funguje v bežnej Chrome karte, preto dáta číta rozšírenie (`docs/tipsport-live-feed.md`). Adaptér preto nesie iba preklad už parsovaného stavu, nie protokol.
- **Receiver vystaví kontrakt, scanner ho číta.** Alternatíva „adaptér polluje `/snapshot` receivera“ by duplikovala detekciu straty a čerstvosti na dvoch miestach; `wire.respond` + `INGEST_REMOTE` (alebo `build()` → `RemoteAdapter`) dávajú kontinuitu a karanténu presne raz, v `ingestion/store.py`. Receiver je navyše ten proces, ktorý dáta naozaj vlastní.
- **PREMATCH zámerne bez `usable` (natívna vetva receivera).** Kontinuita predzápasových aktualizácií nie je doložená a význam/90-minútové pravidlo trhov tiež nie, preto sa predzápasová vetva receivera do scannera nemapuje. Snímky sa zbierajú a merajú, aby bola medzera viditeľná.
- **CDP detail je úplný cenový stav, preto je použiteľný.** `GET v3/matches/{id}` vráti celý zoznam trhov zápasu naraz, takže nepotrebuje kontinuitu: každý upload je nová snímka, `confirmed_at = captured_at` a `max_age = 300 s`. Rovnaké zdôvodnenie ako pri Fortuna PREMATCH REST. Kontinuita (či server medzi dvoma detailmi mení ceny bez toho, aby o tom bol záznam) nie je overená – preto krátky `max_age` a `stale` v moste, nie `usable=True` naveky. Natívna vetva `hub_source.py` sa nemení.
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
| CDP zdroj | `cdp_source.py` (`CaptureSource`) | uploady zberača → `PrematchFeed` + `mapping.fixture` → `BatchBuilder` |
| Doprava a protokol | `tipsport_feed/receiver.py`, `source.py` | protokol 2, parser rámcov, `RecordedTipsportSource` |
| Testovacie dáta | `tipsport_feed/fixtures/` | očistené záznamy (pozri `fixtures/README.md`) |

Špecifické pre Tipsport (zámerne nezdieľané): `mapping.py` (natívne kódy trhov → `Semantics`, mapovanie športov a období), `hub_source.py` (stav receivera → dávky a `/odds/v1`) a pravidlo sledovania čerstvosti podľa rámcov. Verzionovaný JSON Patch engine (`tipsport_feed/stream.py`) ostáva v `tipsport_feed`, lebo je to synchronizačná schéma jednej stávkovky.

## Mapovanie na kontrakt

- **Identita.** `Fixture.id` = natívne `matchId`, `Market.id` = `eventId`, `Selection.id` = `oppId`, `Market.type_id` = `eventGroupId` (LIVE) alebo `eventStatId` (detail) alebo `matchView` (ponuka). `oppId` je jedinečné v rámci snímky (parser to vynucuje), `eventId` v rámci zápasu. Či zápas prejde z PREMATCH do LIVE s tým istým ID, NEOVERENÉ – zdroje sú oddelené (natívna predzápasová vetva sa do arbitráže nepúšťa, CDP vetva je samostatný zdroj `prematch-cdp`).
- **Identita CDP.** Odpoveď sa vkladá do súkromného `PrematchFeed` a mapuje `mapping.fixture`, takže `matchId`/`eventId`/`oppId`, šport aj účastníci sú tie isté ako v natívnej vetve – test `test_cdp_matches_native_hub_ids_and_prices` to porovnáva kus po kuse. Detail z `chance.mjs` musí mať `data["match"]["id"]` rovné ID z URL, inak je odmietnutý `identity_mismatch`; proveniencia ide do `extra["via"] = "chance.sk"`, identita ostáva `TipsportSK`/`prematch-cdp`.
- **Rolové ID PREMATCH.** Natívny CDP detail zachová `homeParticipants` / `visitingParticipants` `entityTeamId` viazané na doložené roly a zhodné mená. Nesúlad blokuje potvrdenie identity, neodstraňuje trhy. Orezaný detail tieto polia nemá. Zrkadlo Chance nie je nezávislý doklad; jeho participant ID sa nepoužijú ako Tipsport ID.
- **Šport.** `sport_raw` = natívne `superSportId`; mapovanie podľa neho, nie podľa názvu: 16→soccer, 23→icehockey, 43→tennis, 7→basketball, 47→volleyball, 40→tabletennis, 20→handball, 188→esports. Ostatné sú v `mapping.UNMAPPED_SPORTS` a idú ako `sport_unmapped`.
- **Účastníci a čas.** `nameFull` v tvare „domáci - hostia“ → `home`/`away`; `start` = `dateStart`/`dateClosed` (ISO s pásmom → unix); `url` = web + relatívna cesta. `score` sa posiela len pre futbal a ešporty a v tvare `1-0` (Tipsport posiela `1:0`), `clock` = `statusOffer`.
- **Kurz a stav.** `price` = `odd`, ak je > 1, inak `None` (pôvodná hodnota v `extra.raw_odds`); `status` = `open` pri `bettingEnabled=true`, inak `suspended`. `available` z receivera sa do stavu nepremieta – je to stav odberu, nie stav stávkovky.
- **Deklarovaný rozsah.** `Fixture.declared_markets` = `countEventTables` (LIVE z LE entity, PREMATCH z ponuky/TOP); `complete=True` len pri detailovom zápase (celý zoznam trhov) a pri LIVE vtedy, keď počet trhov dosiahne `countEventTables`.

| Natívny typ (rodina) | Športy | `Semantics` | Kľúč scannera | Dôkaz |
|---|---|---|---|---|
| `WINNER_3W_2W_2W_3U` (LIVE), `WINNER_3W` + tabuľka „Výsledok zápasu“ (detail), `WINNER_WHOLE_MATCH` (ponuka), výsledky `1/0/2` | soccer, icehockey, basketball, handball | winner/3/match/regulation | `h2h` (futbal), `h2h_regtime` (ostatné) | 3 výsledky s remízou; v hokeji/basketbale/hádzanej existuje remíza len v riadnom čase; pre futbal pravidlo prevzaté z legacy providera (`providers/tipsport_sk_live.py:1-10`) – NEOVERENÉ voči pravidlám Tipsportu |
| `WINNER_3W_2W_2W_2U` (LIVE), `WINNER_WHOLE_MATCH` s `1/2` | tennis, tabletennis, volleyball, esports | winner/2/match/na | `h2h` | dva výsledky 1/2, remíza v týchto športoch neexistuje; volejbal doložený záznamom LIVE (trh „Zápas“ s labelmi 1/2 bez segmentu) |
| `WINNER_HALFTIME` (LIVE), výsledky `1/0/2`, `label` „N.pol“ | soccer, basketball, handball | winner/3/halfN/regulation | `1h_h2h`, `2h_h2h` | ten istý kód nesie oba polčasy (záznam má basketbalový `2.pol`), preto je obdobie z `label`; bez `label` sa trh neklasifikuje |
| `WINNER_3W*`/`WINNER_WHOLE_MATCH` s výsledkami `10/12/02` | soccer, icehockey, basketball, handball | double_chance/3/match/regulation | `dc` (futbal, hokej) | labely sú presne doplnky 1/X/2 v tom istom trhu/riadku ako 1X2 |
| `WINNER_2W_SET` (LIVE), výsledky `1/2`, `label` „N.s“ | tennis, tabletennis, volleyball | winner/2/setN/na | `setN_h2h` | kód typu a segment z `label` („2.s“, long_label „Víťaz 2. setu“); remíza v sete neexistuje |
| `WINNER_QUARTER` (LIVE), výsledky `1/0/2`, `label` „N.št“ | basketball | winner/3/quarterN/regulation | `qN_h2h` | trojcestný s „Remíza“ (remíza v štvrtine len v riadnom čase); dvojcestný variant sa neklasifikuje |
| `ASIAN_TOTAL_WHOLE_MATCH_GAMS` / `ASIAN_TOTAL_SET_GAMS` (LIVE), bunky „- N“/„+ N“ | tennis | totals/2/match/na (games), setN/na (games) | `games_totals_N`, `setN_games_totals_N` | kód typu + názov + tvar buniek (Menej/Viac); tenis nemá predĺženie |
| `ASIAN_TOTAL_SET_POINTS` (LIVE), bunky „- N“/„+ N“, `label` „N.s“ | tabletennis, volleyball | totals/2/setN/na (points) | `setN_pts_totals_N` | kód typu + segment z `label` + tvar buniek |
| `ASIAN_TOTAL_QUARTER_POINTS` (LIVE), bunky „- N“/„+ N“, `label` „N.št“ | basketball | totals/2/quarterN/regulation (points) | `qN_pts_totals_N` | kód typu + segment; štvrtina je segment bez predĺženia |
| `ASIAN_TOTAL_HALFTIME_POINTS` (LIVE), bunky „- N“/„+ N“, `label` „N.pol“ | basketball | totals/2/halfN/regulation (points) | `1h_pts_totals_N`, `2h_pts_totals_N` | typ HALFTIME + `label` „N.pol“ (long_label „Počet bodov v N. polčase“); polčas je segment bez predĺženia |
| `ASIAN_TOTAL_WHOLE_MATCH_WITH_OVERTIME_POINTS` (LIVE), bunky „- N“/„+ N“ | basketball | totals/2/match/overtime (points) | `pts_totals_N` | typ aj názov „Počet bodov vrátane predĺženia“ → rozsah predĺženie |
| `ASIAN_HANDICAP_WHOLE_MATCH_WITH_OVERTIME` (LIVE), bunky „1 (+ N)“/„2 (- N)“ | basketball | handicap/2/match/overtime (points), čiara domácich | `pts_ah_±N` | názov „Handicap vrátane predĺženia“; bunky nesú stranu a zrkadlovú čiaru domácich/hostí |
| `WINNER_3W` + tabuľka „Výsledok 1. polčasu“ (detail, poradové čísla namiesto kódov) | soccer, basketball, handball | winner/3/half1/regulation, double_chance/3/half1/regulation | `1h_h2h`, `1h_dc` | tabuľka pomenúva obdobie; roly sa čítajú z mien výberov, ktoré v tom istom zápase doložil trh s kódmi 1/0/2 a 10/12/02 (legacy `providers/extension.py:985-990` mapuje poradové čísla, ale iba pre futbal) |

Pozastavená remíza v 3-cestnom trhu robí trh `SUSPENDED` (viď „Prečo táto stratégia“). Trhy bez významu (`ASIAN_TOTAL-1/1`, `TOTAL_PARTICIPANT`, `ASIAN_HANDICAP_2W_AWAY`, `BOTH_SHOOTS*`, `WINNER_GAME`, `XTH_GOAL`, `ASIAN_TOTAL_WHOLE_MATCH_GOALS`, `HALFTIME_VS_FULLTIME`, `HALFTIME_OR_FULLTIME`, `TOP_MATCHES`, ...) idú s `semantics=None` a dôvodom z `mapping.KNOWN_UNMAPPED` alebo z `note` (neočakávaná/neúplná sada výsledkov, nepodložený rozsah). Zdrojom pravdy o význame nikdy nie je názov trhu: ten sa používa na rozlíšenie tabuliek detailu a (pri čiarových/segmentových trhoch) natívny `label` na obdobie; jednotka a rozsah idú z typu/názvu.

## Konfigurácia, spustenie, testy

```bash
# 1. zber: receiver (používateľ má v Chrome otvorenú kartu tipsport.sk a rozšírenie z tipsport_feed)
./venv/bin/python -m surebet.tipsport_feed.receiver --record /tmp/tipsport.jsonl
#    PREMATCH cez CDP: brána + Chrome karta ovládaná tools/bet365-cdp (collect_all: true)
./venv/bin/python -m surebet.cdp_gateway serve --state-dir /var/lib/surebet-server/gateway --sites tipsport
# 2. scanner: buď vzdialený export, alebo adaptér v procese (obe čítajú to isté /odds/v1)
BOOKMAKERS=tipsport INGEST_REMOTE=tipsport=http://127.0.0.1:8765|http://127.0.0.1:8780 ./venv/bin/python -m surebet.main
BOOKMAKERS=tipsport ./venv/bin/python -m surebet.main          # build() -> RemoteAdapter na TIPSPORT_SK_LIVE_URL
```

`INGEST_REMOTE` s dvoma adresami (oddeľovač `|`) znamená dvoch producentov tej istej stávkovky: receiver (LIVE) a CDP brána (`prematch-cdp`). Každý zdroj smie vyrábať len jeden z nich – ak by ho ponúkali obaja, `RemoteAdapter` označí jeho dávky za `duplicate_producer`.

`TIPSPORT_SK_LIVE_URL` (predvolene `http://127.0.0.1:8765`) je adresa receivera; žiadna nová voľba v `config.py` nebola potrebná. Bez bežiaceho receivera adaptér nič nevymyslí: `status()` hlási chybu a store zdroj po `ttl` označí za nepoužiteľný. Receiver pri štarte volá `locks.hold("TipsportSK", "live")`, takže druhý producent LIVE na tom istom stroji skončí `SystemExit` s PID držiteľa ešte pred otvorením portu.

Bulk pohľady sú predvolene vypnuté. Výslovne sa volia v konfigurácii automatu (nie v `config.py`) ako `tipsport_bulk_views` = zoznam `matchView`; `tipsport_bulk_sec` = interval obnovy (predvolene 120 s, minimum 15 s). Bulk beží len pri pláne brány (`disabled[]`) alebo `collect_all: true`; so starým panelom sa správanie nemení. Jeden pohľad = jedna požiadavka pre všetky `tipsport_sports`, v tom istom 1 req/s a jednom-vláknovom tempe.

```bash
./venv/bin/python -m surebet.bookmakers.tipsport.tests      # 12 testov, offline (natívna vetva)
./venv/bin/python -m surebet.bookmakers.tipsport.tests_cdp  # 22 testov, offline (CDP zdroj + bulk)
node tools/bet365-cdp/test-tipsport.mjs                     # zberač: poradie, tempo, bulk, 429, orezanie
./venv/bin/python -m surebet.ingestion evidence tipsport # tabuľky do COVERAGE.md
./venv/bin/python .omp/skills/bookmaker-integration/scripts/check_integration.py tipsport
```

## Ladenie

- `python -m surebet.ingestion status` – pokrytie a dôvody vyradenia z `ingest_status.json`; pri Tipsporte očakávaj problémy „menej trhov, než stávkovka uvádza“ (LIVE snímka nie je úplná) a známe medzery PREMATCH.
- `python -m surebet.ingestion explain tipsport <matchId>` – pri každom trhu kľúč alebo dôvod (`unclassified`, `engine_unsupported`, `market_suspended`, `stale`, `duplicate_key`).
- `GET http://127.0.0.1:8765/status` – stav receivera (CONNECTED/STALE/DISCONNECTED, verzie, straty, chyby); `GET /snapshot` je pôvodný normalizovaný pohľad pre ľudí, `/prematch/snapshot` predzápasové snímky, `/odds/v1/*` kontrakt pre scanner.
- Typické poruchy: `source_unusable` = receiver nehlási CONNECTED (zatvorená karta, výpadok WS, medzera verzií); prázdne `prices` pri LIVE = všetky trhy zápasu sú neklasifikované alebo pozastavené (pozri `explain`); po reštarte receivera sa čaká na novú snímku.
- Pri CDP zdroji: `GET http://127.0.0.1:8780/api/status` ukáže `accepted`/`rejected`/`last_error`, počítadlá `listed`/`detailed`/`chance_details` a blokované stránky; `GET /api/ingest-wanted` vráti `plan.wanted.tipsport` (ktoré detaily si zberač vypýta). Odmietnutia `trimmed_detail`, `identity_mismatch`, `unknown_via` znamenajú, že zberač posiela niečo iné, než `tipsport.mjs`/`chance.mjs` – package nič nedomýšľa. `stale` v `explain` po 300 s je normálny stav zápasu bez nového detailu, nie chyba.

## Známe obmedzenia

- **Voči skutočnej stránke nič z tohto nebolo overené.** Všetky čísla a správanie pochádzajú zo záznamov z 5. 11. 2026 (`surebet/tipsport_feed/fixtures`), z kódu parsera a z dokumentácie; proti Tipsportu nešla v tejto práci žiadna automatizovaná požiadavka.
- **LIVE snímka LMEG nie je úplný zoznam trhov.** Server deklaruje napr. 44 `eventTables`, snímka má 2–6 trhov na zápas; chýbajúce trhy sú viditeľné iba ako market shortfall a `partial_fixtures`. Detailové kanály (`LMJPID`, per-zápasové sockety) adaptér neodoberá.
- **Natívna predzápasová vetva receivera trhy neporovnáva** (Health nepoužiteľný), takže aj správne klasifikovaný 1X2 z jej detailu ostáva mimo arbitráže; predzápasové ceny do arbitráže dodáva iba CDP zdroj `prematch-cdp`.
- **Klasifikácia je úzka** (6 rodín pravidiel, 8 športov): víťaz zápasu (vrátane volejbalu), víťaz segmentu (set, štvrťina, oba polčasy), dvojitá šanca, setové gamy/body, basketbalové body/handicap a tabuľky detailu bez kódov (roly z mien doložených tým istým zápasom). Hokejové a futbalové totaly/handicapy, hráčske a „kto dá gól“ trhy sa zbierajú, ale neporovnávajú; `KNOWN_UNMAPPED`/`note` uvádza dôvod pri každom type.
- **Futbalový 1X2 je prevzatý z legacy providera** a nie je doložený pravidlami Tipsportu (riadny čas vs. predĺženie v pohárových zápasoch). Rovnaké riziko nesie aj `dc` a `1h_h2h`.
- **PREMATCH `countEventTables` meria tabuľky, nie trhy** – jedna tabuľka môže niesť dva trhy (1X2 + dvojitá šanca), preto porovnanie `declared_markets` vs. počet trhov nie je presná rovnica; detail ani neuvádza počet trhov.
- **Ponuka PREMATCH je neoverená za prvou stránkou** (`nextPage=false` vždy), takže `Coverage.declared` pre zápasy sa nepočíta z `matchesTotalCount` a `gaps` to hovorí.
- **Hub mieša predzápasové snímky podľa `(zápas, eventId)`** – novšia ponuka prepíše starší detail toho istého trhu (v zázname o bunku menej). Adaptér to nemení; v `evidence` je to vidieť ako rozdiel medzi riadkom detailu a zlúčeným stavom.
- **Vzdialený režim nevie `refresh`/`boost`**, takže pred odoslaním tipu platí len `INGEST_MAX_SEND_AGE_SEC`; overenie zápasu pred upozornením pre Tipsport neexistuje.
- **`observed_at` = čas poslednej zmeny obsahu** (nie čas prijatia snímky); pre trh bez času zmeny je 0.0. Je to voľba pre lacné delty – `confirmed_at` nesie čerstvosť.
- **Skóre sa posiela len pre futbal a ešporty** a v tvare `1-0`; iné športy ho neposielajú, aby matcher neporovnával nekompatibilné tvary.
- **Chovanie pri 401/403/429 na REST/WS nebolo v tejto práci odmerané** – rieši ho receiver (stav DISCONNECTED/STALE) a adaptér ho len preberá ako nepoužiteľný zdroj.
- **CDP zdroj je overený len na záznamoch.** Žiadna požiadavka na Tipsport nešla; tvary uploadov pochádzajú z `tools/bet365-cdp/tipsport.mjs`, `chance.mjs` a zo záznamov vo `fixtures`. Kontinuita predzápasových detailov (či server medzi dvoma `v3/matches/{id}` mení ceny) NEOVERENÁ – preto `max_age` 300 s a `stale`, nie trvalá dôvera.
- **Bulk pohľady sú overené len synteticky.** Reálna odpoveď `POST v3/offer?limit=3000` v repozitári nie je; tvar (telo, `tabs[].matchView`, `oppHeaders`, `matchRows[].oppRows[].oppsTab[]`) je z archívneho zberača (`tipsport.js:377-398`, `:876-940`) a testy ho stavajú ako **syntetický** (`tests_cdp._bulk`, pohľad `SYNTH_ASIAN_TOTAL_25`). Chýba jedna živá odpoveď na pohľad – pozri `VERIFICATION.md`.
- **Bulk trh nikdy nemá `Semantics`.** `mapping.classify` s názvom pohľadu nemá doložené pravidlo, takže trh ide do kontraktu s `semantics=None` a `note` menom pohľadu; do arbitráže nevstúpi. Bulk preto zvyšuje pokrytie (a čerstvosť cien pre porovnanie), nie počet porovnateľných trhov – tie dodáva detail.
- **Bulk nikdy netvrdí `complete=True`** a zlúčený zápas (detail + bulk) je `complete=False`: trhy pochádzajú z dvoch snímok. `prematch-cdp` preto v pokrytí ostáva „čiastočný“ pre každý zápas, ktorý má bulk trhy.
- **Detail sa pýta aj pri čerstvom bulku** (zámerne): pásma `tipsport.mjs` (60/300/540 s) by odsunutý zápas obnovili až po 540 s, čo je viac než `max_age` 300 s. Bulk teda šetrí čerstvosť cien, nie detailové požiadavky.
- **Bulk odpoveď má vlastný strop veľkosti** (`fetchExpression(..., 4e7)`); nad ním zberač odpoveď zahodí ako `-3` (fail) a nič nepošle. Surová odpoveď v `collect_all` môže byť veľká – brána má vlastný limit tela.
- **CDP zoznam je len prvý tab a prvá stránka** (`limit=1000`, `type: SUPERSPORT`, `withLive: false`); `gaps` to hovorí a `Coverage.complete = None`. Zoznam nesie ceny len pre trh zobrazený v prehľade (`complete=False`, namerané 17 zápasov / 17 trhov / 51 kurzov z `supersport_20`), takže je to použiteľná, ale neúplná ponuka; úplnosť dáva až detail (`complete=True`).
- **Orezané uploady (`trimList`/`trimDetail`) sú odmietnuté alebo spracované bez cien**; zberač preto musí bežať s `collect_all: true`. Ak by `tipsport.mjs` niekedy orezával iné polia, package to vykáže ako `parse_error`/`trimmed_detail`, nie ako tiché prázdne trhy.
- **Chance kanál nie je druhý zdroj.** `via: "chance"` sa prijme len pri detaile zápasu a len s rovnakým natívnym ID; zoznam s `via` je `chance_list`. Keby Chance ponúkol iné ceny toho istého trhu, prepíšu sa (najnovší `captured_at` vyhráva) – proveniencia ostáva v `extra`, ale systém nedrží dve ceny toho istého trhu oddelene.
