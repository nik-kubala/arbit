# Tipsport.sk LIVE feed – architektúra

Stav k 7. 11. 2026. Čo je overené na skutočnej stránke a čo len
v teste, je v [tipsport-observations.md](tipsport-observations.md); obmedzenia a hypotézy sú v
[tipsport-known-issues.md](tipsport-known-issues.md).

## Prehľad

Tipsport v automatizovanom prehliadači (Playwright) vracal HTTP 403. V bežnom Google Chrome stránka
funguje. Preto dáta číta Chrome rozšírenie z otvorenej karty, ktorú používateľ sám otvoril. Rozšírenie
nevytvára žiadne vlastné požiadavky na Tipsport, len pasívne číta sieť karty cez `chrome.debugger`
(CDP doména Network). Zachytené dáta posiela lokálnemu receiveru, ktorý používa existujúci parser.
Od 0.3.2 je ohraničenou výnimkou používateľom spustený test jedného PRE-MATCH odkazu, od 0.4.0 aj LIVE:
rozšírenie otvorí/zatvorí iba vlastné natívne karty a odmeria interval. CDP zostáva iba Network;
nevykonáva JavaScript v Tipsporte, priame REST ani vlastné subscriptions. Vývojárske automatizované
prehliadanie skutočného Tipsportu zostáva zakázané.

```mermaid
flowchart LR
    T[Karty tipsport.sk v bežnom Chrome] -->|pasívne CDP Network| X[Rozšírenie MV3]
    X -->|POST /ingest protokol 2| H[hub.py FeedReceiver]
    H --> L[LiveReceiver pre každú LIVE kartu]
    L -->|GET /snapshot: jeden potvrdený LIVE zdroj| S[scanner]
    H --> P[PrematchFeed pre každú predzápasovú kartu]
    P -->|GET /prematch/snapshot a /catalog| U[Prehľad snímok]
    X -->|POST /ingest-measure, iba po zapnutí| H
    H -->|GET /status capacity| M[Lokálny monitor a meracie výsledky]
```

| Súbor | Úloha |
|---|---|
| `surebet/tipsport_feed/chrome_extension/` | MV3 rozšírenie: `background.js` (debugger, filtre, fronta, auto-resync), `popup.*`, `config.js` (adresy) |
| `surebet/tipsport_feed/receiver.py` | HTTP receiver na 127.0.0.1, stav CONNECTED/STALE/DISCONNECTED, `/status`, `/snapshot`, `/odds` |
| `surebet/tipsport_feed/hub.py` | protokol 2, izolácia kariet/generácií, výber zdravého LIVE zdroja a predzápasové snímky |
| `surebet/tipsport_feed/prematch.py` | REST katalóg, TOP, ponuka športu/súťaže a detailné trhy; vždy SNAPSHOT_ONLY, nie scanner |
| `surebet/tipsport_feed/source.py` | `TipsportFeedSource`, `follow()`, `parse_socketio_frame()`, offline `RecordedTipsportSource` |
| `surebet/tipsport_feed/feed.py`, `stream.py`, `jsonpatch.py`, `models.py` | parser: snapshoty, verzie, JSON Patch, normalizovaný model |
| `surebet/providers/tipsport_sk_live.py` | LIVE provider scannera (`TipsportSKLive`), mapovanie na `Event`/`Quote` |
| `surebet/tipsport_feed/devmock.py`, `e2e.py` | napodobenina Tipsportu a E2E test rozšírenia v Chrome for Testing |
| `surebet/tipsport_feed/tests.py`, `tests_live.py`, `fixtures/` | offline testy a očistené záznamy |
| `surebet/tipsport_feed/capacity.py` | samostatný rozklad meracích LM/UO a porovnanie snímok; nemení LIVE parser |
| `surebet/tipsport_feed/monitor.py`, `capacity_report.py` | localhost grafy/JSONL série a nezávislý offline report záznamu |

## Endpointy Tipsportu (pozorované)

| Typ | Adresa | Použitie |
|---|---|---|
| REST GET | `/rest/offer/v1/live/in-play/entities` | snapshot entít (LE): `superSports`, `sports`, `competitions`, `matches` |
| REST GET | `/rest/offer/v1/live/in-play/event-groups/odds` | snapshot kurzov (LMEG): `matchEventGroups` |
| REST POST | `/rest/offer/v1/live/event-groups/matches` | katalóg trhov (`eventGroupSelectors` → názvy trhov); stránka ho sťahuje znova po `LEDC` |
| REST GET | `/rest/offer/v3/live/matches/{id}/patches` | LM detail iba v meraní pre explicitné testovacie ID; nie parser/scanner |
| REST GET | `/rest/offer/v6/sports` | dynamický predzápasový katalóg; nie kurzy |
| REST GET | `/rest/offer/v1/matches/top` | obmedzená TOP snímka, nie celá ponuka |
| REST POST | `/rest/offer/v2/offer` | pozorované ponuky športu a súťaže; parser neskladá vlastné požiadavky |
| REST GET | `/rest/offer/v3/matches/{id}` | detailné predzápasové tabuľky, iba vo výslovne vybranej karte |
| WebSocket | `wss://www.tipsport.sk/socket.io/?EIO=4&transport=websocket` | Engine.IO 4 / Socket.IO; handshake `pingInterval` 25000, `pingTimeout` 20000 |
| Namespace | `/LEIsk`, `/LMEGIsk` | udalosti `LE` (entity), `LMEG` (kurzy), `LEDC` (signál zmeny zoznamu) |

Bežný LIVE zber ostatné namespaces a udalosti zahodí bez obsahu. Výslovne zapnutý merací režim
0.3.0 sleduje ich verejné názvy a počty; session identitu anonymizuje. Obsahy `UO`/`LM`
smie preniesť iba pre vybrané testovacie zápasy, nie tikety ani ľubovoľné aplikačné dáta.

## Dátové štruktúry

**REST snapshot** (entity aj kurzy): `{"patches": [{"version": V, "value": {...}}]}`, vždy jedna položka.
Iný tvar parser odmietne. Štruktúru `value` opisuje [fixtures/README.md](../surebet/tipsport_feed/fixtures/README.md).

**Udalosť LE/LMEG**: rámec `42/LEIsk,["LE",{"version":V+1,"patch":[...]}]`. `patch` je JSON Patch
(RFC 6902) nad `value` snapshotu. Na reálnom prúde sa vyskytli operácie `add`, `remove`, `replace`,
`move` a `copy`; `test` sa nevyskytol a parser ho odmietne. Čísla v cestách sú pozície v poliach, nie ID.

**Normalizovaný model** (`models.py`): `TipsportMatch` → `TipsportMarket` (`event_id`, `event_group_id`,
názov z katalógu, `label`) → `TipsportSelection` (`opp_id`, `label`, `name`, `odd`, `betting_enabled`,
`available`, `updated_at`, `version`). Identita je len zo stabilných ID: `matches[].id` =
`matchEventGroups[].matchId`, trh = `eventId`, príležitosť = `oppId`.

**GET /snapshot** (pre scanner): `{"status", "usable", "reasons", "generated_at", "confirmed_at",
"versions": {"LE", "LMEG"}, "matches": [TipsportMatch ako JSON s `markets[].selections[]`]}`. Mimo
CONNECTED majú všetky príležitosti `available: false` a `confirmed_at` je `null`.

**GET /prematch/snapshot** je samostatný prehliadač snímok, vždy `usable: false`.
Každý trh nesie `source: {endpoint, request_path, scope, page, captured_at, tab_id, generation, path}`.
`endpoint` je `top`, `offer` alebo `detail`; `scope` je natívne pozorovanie, nie odhad filtra
z adresy karty. Pôvod patrí tej istej celej trhovej snímke ako jej ceny. Pri výbere medzi
kartami má prednosť skutočná detailová odpoveď, nie ľubovoľný TOP zachytený na detailovej karte.
`coverage` zachováva rozsah jednotlivých REST odpovedí; ich počty sa môžu prekrývať.
Voliteľné `?tab_id=<Chrome tab ID>` vráti iba túto kartu, bez cien z iných kariet.
Bez parametra zostáva zlúčený prehľad. Odpoveď obsahuje aj `tabs: [{tab_id, generation, path}]`
a `selected_tab_id`. STALE alebo odpojená vybraná karta nepreberie údaje zdravej karty;
vráti vlastný stav/dôvod a žiadne kurzy. Odstránená karta vracia DISCONNECTED.
Neplatné alebo viacnásobné `tab_id` vracia HTTP 400. Pozorované zápasy bez trhov zostávajú
v `matches` s prázdnym `markets`; nejde o vymyslený kurz.

## Protokol rozšírenie → receiver

`POST http://127.0.0.1:8765/ingest`, telo `{"protocol": 2, "client": {"instance", "version"},
"source": {"tab_id", "generation", "path", "mode"}, "messages": [...]}`.
Jedna dávka patrí jednej generácii karty; `mode` je `live` alebo `prematch`. Každá správa
má vlastné `seq` rastúce v tejto generácii, `type` a `at` (unix s). Poradie inej karty nevytvorí medzeru.
Vyššia generácia nahradí starú; oneskorená stará generácia ani opustená inštancia ju neobnoví.
Pri LIVE → LIVE SPA navigácii môže zostať ten istý fyzický socket. Hub zachová verziovanú
cache tejto karty, ale ihneď odoberie dôveru transportu. Nová generácia musí spojenie
zaregistrovať a oba streamy znovu potvrdiť; ping nestačí. Interné poradie LIVE enginu je
oddelené od vonkajšieho seq, takže nová generácia môže začať aj od 1 bez zahodenia jej správ.
Zmena režimu alebo inštancie workera starý LIVE engine ukončí.

| type | Obsah | Kedy |
|---|---|---|
| `rest` | `endpoint`, `request_path`, `started_at`, `status`, `body` alebo `error` | metadata z `requestWillBeSent`; telo až po `loadingFinished` + `getResponseBody`; neznámy pôvod sa zahodí |
| `ws_event` | `socket`, `frame` (surový text `42/...`) | len udalosti `LE`, `LMEG`, `LEDC` |
| `ws_open` / `ws_closed` / `ws_error` | `socket` (CDP requestId) | `Network.webSocketCreated` / `Closed` / `FrameError` |
| `ws_handshake` | `ping_interval`, `ping_timeout` (bez `sid`) | rámec `0{...}` |
| `ws_ping` | `socket` | rámec `2` |
| `ws_ns` / `ws_ns_closed` | `namespace` (len `LE*`/`LMEG*`), `error`; `direction: "sent"` pri klientskom odhlásení | prijaté `40/…`, `41/…`, `44/…` a odchádzajúce `41/…` |
| `attached` / `detached` | identita v `source`, voliteľne `path` / `reason` | pripojenie/odpojenie konkrétnej generácie karty |
| `page_load` / `navigated` | `path`, `status` | Document odpoveď / SPA zmena URL |
| `heartbeat` | `attached`, `socket_open`, `path`, `queue`, `dropped` | každých 5 s |
| `resync_reload` | `attempt` | rozšírenie obnovilo len LIVE kartu (auto-resync) |
| `frame_error` | `socket`, sanitizovaný dôvod (bez binárneho payloadu) | nepodporovaná binárna udalosť relevantného live namespace |

Odpoveď `{"ok", "receiver_id", "ack", "status", "need_snapshot"}` patrí tej istej karte/generácii.
Rozšírenie posiela dávky postupne (max 200 správ); každá generácia má vlastnú frontu (max 3000),
seq, ack a stav obnovy. Duplicitné seq sa preskočia; medzera zneplatní iba príslušný zdroj.
`need_snapshot` spúšťa automatické obnovenie len pri LIVE, nie predzápasové pollovanie.

`/ingest` prijme len `Origin: chrome-extension://…` (voliteľne konkrétne ID cez `--extension-id`),
`Content-Type: application/json` a `Host` 127.0.0.1/localhost. Receiver počúva len na 127.0.0.1.

### Samostatný merací kanál (0.3.0, PRE-MATCH experiment od 0.3.1)

`POST /ingest-measure` používa rovnakú obálku protokolu 2 a HTTP ochrany ako `/ingest`,
ale vlastné `seq`, ack a frontu. Prijme iba aktuálnu inštanciu/kartu/generáciu už známeho zdroja.
Medzera zvyšuje `measure_lost`; nikdy nevytvára LIVE medzeru ani nepotvrdzuje kontinuitu.
Receiver meracie správy zapisuje do toho istého `--record` JSONL s `channel: "measure"`.

| Typ | Povolený obsah |
|---|---|
| `measure_start`, `measure_stop` | zapnutie/vypnutie merania |
| `ns_seen` | verejný namespace, smer, connect/disconnect, socket; session iba `Sredacted`, neznáme iba `other` |
| `ns_join` | verejný per-zápasový namespace, `JOIN_ROOM`/`LEAVE_ROOM`, názov miestnosti; nikdy celé odchádzajúce telo |
| `rest_status`, `ws_refused` | cesta bez query, HTTP status alebo sanitizovaný dôvod odmietnutia |
| `ws_test` | iba UO/LM rámec explicitne vybraného testovacieho ID (max. päť ID) |
| `rest_measure` | natívny LM REST detail vybraného testovacieho ID, jeho cesta/status/časy |
| `pm_start` | UUID experimentu, zvolený športový `tab_id`/cesta/generácia, ID zápasu/úvodnej karty; `sport_capture_from_navigation` iba pri doloženom zbere celej natívnej navigácie |
| `pm_snapshot` | celá natívna `/rest/offer/v3/matches/{id}` odpoveď z vybraného PRE-MATCH detailu, status/cesta/časy |
| `pm_detail_closed`, `pm_detail_open`, `pm_window_end` | fyzické zatvorenie, nové otvorenie a explicitný koniec okna; koniec uchová skutočné `measure_dropped`, nie odhad úplnosti |
| `pm_uo` | iba UO vybraného PRE-MATCH ID, pravý zdroj karty/generácie, socket a `MID` namespace |
| `pm_socket`, `pm_pause` | socket `open` je pokus; `handshake` iba po prijatom Engine.IO 0, `ping` po prijatom 2; ďalej closed/error alebo sanitizovaný dôvod zastavenia |

Existujúci heartbeat môže navyše obsahovať `measure`: `active`, počty `ns`, `joins`,
`ws`, `http`, `frames`, prijaté mená `events`, počty/časy `uo`, `lm` a `test`.
Súčty sa zlučujú maximom, nie opakovaným sčítaním. Handshake ani odoslaný JOIN sa nepočíta
ako prijatá aktualizácia. CDP odmietnutie upgradu môže prísť ako `webSocketFrameError`
bez HTTP handshake odpovede; URL pokusu pochádza z `webSocketCreated`.

`GET /status` → `capacity` obsahuje `enabled`, `measured`, `session` a výsledky po `sources`.
Detail odlišuje `FULL` (iba snímka), `CURRENT` (kontrolovaný interval bez protidôkazu,
zapnuté meranie a vlastný LIVE CONNECTED), `INCOMPLETE`, `DRIFT` a `NO_SNAPSHOT`.
Drift je súčet porovnaní susedných snímok; neskoršia cena ho nesmie spätne vymazať.
`CURRENT` nie je potvrdenie všetkých trhov webu, budúcej kontinuity ani settlement pravidiel.
Hlavné `/status.matches` a `loaded_matches` naďalej patria vybranej LIVE vetve;
`loaded_matches` počíta zápasy s cenovým výberom, nie odhad počtu entít.

PRE-MATCH experimenty sú v `capacity.prematch_experiments`, mimo životnosti jednotlivých kariet.
Zachovajú celé úvodné a kontrolné detailné REST snímky vrátane natívnych tabuliek/boxov/buniek.
Predikciu počas zatvoreného detailu menia iba UO konkrétnej zvolenej športovej karty.
Rozlíšenie „iba detail“ používa zachytené TOP/offer tejto karty, nie odhad viditeľnosti podľa DOM.
Pred kontrolným detailom sa interval ukončí v popupe alebo automatickým krokom; neskoré/iné zdroje
sa vylúčia. Predčasné otvorenie, medzera merania alebo výpadok nie sú zdravá kontinuita.
Nulová zmena cien je nejednoznačná a `continuity.proven` zostáva vždy `false`.
Od 0.3.3 report oddeľuje prijaté potvrdenie `MID<id>sk`, odoslaný `JOIN_ROOM ODDS` a prijaté UO.
Väzba patrí konkrétnemu sockete; ping iného socketu nedokladá aktivitu odberu. Metadáta
pred registráciou sa uchovávajú po sockete/namespace/smere/miestnosti, nie jediným kľúčom typu.
Na `NO_SUBSCRIPTION` nestačí chýbajúce UO: treba doloženú úplnú navigáciu, handshake a nulovú
stratu merania; neúplná telemetria zostáva `UNKNOWN` s konkrétnymi dôvodmi.
Porovnanie zahŕňa aj neocenené bunky a dostupnosť (`active` v detaile, `bettingEnabled` v zozname).
`all_prices_match` a `all_states_match` preto nemusia súhlasiť. Dokázaná detail-only cenová zmena
je podmienkou `COVERED`; ďalšie dokončené výsledky sú `MISSED`, `NO_SUBSCRIPTION`
a `AMBIGUOUS_NO_CHANGES`. Žiadny z nich nemení `continuity.proven=false`.
Bez oboch platných snímok sú počty porovnaných zmien a zhoda cien `null` (nevyhodnotené),
nie fiktívne odstránenie celej knihy. UO medzi úvodným zachytením a zatvorením slúži iba ako
warmup stavu na začiatku okna; pôvodná cena ostane samostatná. Kontrolná snímka sa zmrazí pri
prvej platnej odpovedi. `seq` rozlišuje rovnaký milisekundový čas na tom istom zdroji, ale
neprebíja odlišné `at`: snapshot čakajúci na `getResponseBody` môže dostať `seq` až po novšom UO.
Zoznamové dôkazy rozlišujú natívnu stránku/rozsah ponuky a inštanciu workera.
Rozdiel medzi ukončením a kontrolným REST môže obsahovať ďalší cenový pohyb;
samotný nesúlad preto neurčuje čas ani príčinu straty odberu.
[Experiment](tipsport-prematch-sport-experiment.md) nemení `usable`, parser LIVE ani scanner.

### Jednorazový automat a prenosný export (0.4.1)

`auto_measure.js` (`AutoMatchTest`) spravuje jedno UUID a iba vlastné karty. Pri PRE-MATCH z detailu vezme
`match.superSportId`, z `/catalog` skutočnú SUPERSPORT URL. Po športovej ponuke raz obnoví detail;
baseline musí patriť jeho karte/generácii/inštancii a požiadavka nesmie začať pred hranicou obnovy.
Od fyzického zatvorenia odmeria 900 s (časovač + alarm), ukončí interval a prijme finálnu snímku
iba z vlastnej kontrolnej karty. Zatvorenie popupu nič nemení; reštart alebo strata dát beh ukončí,
nikdy nepokračuje s predstieranou kontinuitou.

LIVE odkaz `/live/zapas/.../<id>` vytvorí vlastný prehľad `/live`. Brána
`GET /live/snapshot?tab_id=N` vyžaduje explicitnú kladnú kartu, jej zdravý zdroj a už začatý,
neskončený zápas; nevracia globálny náhradný LIVE zdroj. Pred úvodnou obnovou sa čaká na
commitnutú dokončenú navigáciu detailu, nie iba `pendingUrl`.
Úvodné `/live` môže natívne prejsť na športovú cestu a novú generáciu. Od 0.4.1 môže automat
ešte pred baseline raz zavrieť tento prípravný prehľad a vytvoriť čistý na skutočne pozorovanej
športovej URL. Nová karta má od začiatku Network zber a musí sama dodať zdravé LE aj LMEG;
staré odpovede, cache ani meracie sekvencie sa nepriraďujú novému zdroju. Neskoršia zmena
cesty/generácie sa takto neopravuje a nesmie predĺžiť meranie. Popup počas prípravy ukáže
konkrétny dôvod čakania na stream, timeout ho zachová.
Natívna `/rest/offer/v3/live/matches/{id}/patches` musí obsahovať plnú LM hodnotu; patche tej istej
odpovede sa aplikujú na kópiu, nikdy na archivované pôvodné telo. Samotný patch nie je prázdna úspešná kniha.
`match_experiment.py` klasifikuje detail-only oproti pôvodnému LE/LMEG prefixu konkrétneho prehľadu.
Po zatvorení ho neskorší REST/WS neprepíše. Cenové vstupy sú len správne MID/UO z viazanej karty,
generácie, cesty, inštancie a nezávisle už známeho socketu. Websocketové LM sú iba diagnostika,
nie nový LM patch engine. Oddelený `/snapshot` pre scanner a jeho pravidlá `usable`/stale ostávajú rovnaké.

Reálny LIVE archív Hoffenheim – Schalke z 8. 11. 2026 potvrdil neprítomnosť MID/ODDS v
prehľade pri skutočných detail-only cenových rozdieloch (`NO_SUBSCRIPTION`). Otvorené detaily
pritom pripájali `LMJPID8301716sk`/`F_MATCH8301716`, nie MID/UO. Tento experiment neimplementuje
ani nevyhodnocuje všeobecný LMJPID patch engine a nemožno z neho zovšeobecniť, čo prenášajú
ostatné kanály. Presné počty, priama kontrola natívnych ID a hranice dôkazu sú v zistení 45.

`GET /status.features.prematch_auto_export` a `prematch_evidence_version=1` označujú PRE-MATCH dôkazy;
pre LIVE sú samostatné `live_auto_export` a `live_evidence_version=1`. Automat odmietne starý receiver
pre zvolený režim ešte pred otvorením vlastných kariet. `capacity.prematch_experiments` a
`capacity.live_experiments` sa nemiešajú. `GET /{prematch|live}/experiments/{UUID}` vracia príslušný výsledok;
chránené `POST /{prematch|live}/experiments/{UUID}/save` overí Origin/Host/JSON, režim, UUID aj `client.instance`.
Uloží atomicky Markdown, JSON, JSONL a statické HTML v novom dočasnom adresári, bez callerom
zvolenej cesty; opakované uloženie nemení prvý výsledok. Známe artefakty pod cestou experimentu
majú aj sťahovateľné odpovede. HTML escapuje dáta, používa relatívne odkazy a neobsahuje skripty
ani vzdialené zdroje. Samotný uložený JSON obsahuje pôvodné sanitizované meracie dôkazy;
`capacity_report --experiment-json FILE --out FILE.md` ich znovu vyhodnotí bez siete/receivera.
Starý agregovaný JSON bez dôkazov sa nedá vydávať za nezávislé prehratie.

Export funguje aj bez `--record`. JSONL zachováva skutočné prijaté správy a `received_at`.
Ak rovnaká prehľadová `mseq` obsahovala aj cudzí vybraný zápas, export uchová iba explicitný
`channel: "measure_receipt"` so skutočným `receipt.seq`/`receipt.at` a pôvodným zdrojom/časom prijatia.
Nie je to wire správa ani UO a nenesie cudzí cenový payload. `load_record`/`analyze_record` používajú
receipt iba na audit prijatej sekvencie: seq neprečíslujú a nevytvoria falošnú medzeru. Interné
`_sequence`, `cache_key` a `order` sa nikdy nevydávajú za zachytené wire správy.



Monitor číta iba localhost `/status`, vzorkuje `ps` a počúva na 127.0.0.1:8767.
Report číta oba kanály JSONL a voliteľnú sériu; dôkazy z obsahu prepočíta nezávisle.
Presný ručný postup, hranice metrík a dôvod na pozastavenie testu:
[tipsport-capacity-test.md](tipsport-capacity-test.md).


## Stav LIVE: CONNECTED / STALE / DISCONNECTED

| Stav | Podmienka |
|---|---|
| DISCONNECTED | rozšírenie sa neozvalo 15 s, alebo nie je sledovaná karta, alebo nie je otvorený WebSocket |
| STALE | niektorý stream nemá platný snapshot, má medzeru alebo chybný patch; alebo po (opätovnom) pripojení ešte neprišla nadväzujúca verzia LE aj LMEG; alebo zo spojenia neprišiel rámec (vrátane pingu) dlhšie ako `pingInterval + pingTimeout` (45 s) |
| CONNECTED | inak – len vtedy scanner kurzy použije (`usable: true`) |

Hlavné polia `status`, `usable`, počítadlá a `reasons` v `/status` aj úvodný stav
terminálového logu opisujú vybranú LIVE vetvu. Kontakt rozšírenia je v `extension`,
stav jednotlivých kariet v `sources` a predzápasové snímky v `prematch`.
Popup pri nesledovanom LIVE zobrazí „nesleduje sa“, nie chybu spojenia celého receivera.

## Verzie a obnova

- Každý stream (LE, LMEG) má vlastnú súvislú verziu. `v = aktuálna + 1` sa aplikuje, `v ≤ aktuálna` sa
  ignoruje (`outdated`), `v > aktuálna + 1` je medzera: stream je stale, správa sa odloží, nič sa nedomýšľa.
- Správy pred snapshotom sa odložia a po snapshote doplnia. Snapshot nesmie byť starší než posledná
  aplikovaná verzia ani než známa neprehrateľná aktualizácia. Zdravý stav ignoruje aj rovnakú verziu.
- Receiver pred parserom odmietne snapshot zachytený pred výpadkom/chybou, aj keď má rovnakú verziu.
  Nová snímka môže obnoviť rovnakú verziu stale stavu, ale musí byť zachytená po strate aktuálnosti.
- `FeedMessage.socket_id` viaže aplikáciu a potvrdenie na aktuálny CDP WebSocket. Rámce opusteného
  socketu sa ignorujú vrátane pingov a odhlásení; nesmú potvrdiť nové spojenie.
- Chyba ktoréhokoľvek streamu alebo nečitateľný relevantný rámec zneplatní celý stav. Kurzy ostanú
  viditeľné, ale nie sú dostupné. Klientské odhlásenie namespace odoberie potvrdenie kontinuity.

| Udalosť | Účinok | Obnova |
|---|---|---|
| obnovenie stránky (F5) | nový WebSocket + nové REST snapshoty | automaticky (snapshot) |
| výpadok WebSocketu | DISCONNECTED, po pripojení STALE do potvrdenia kontinuity | nadväzujúce verzie, inak snapshot |
| chýbajúca verzia | STALE, `lost_versions` | nový snapshot zo stránky (F5, popup, auto-resync) |
| zatvorenie karty | `detached`, DISCONNECTED | rozšírenie sa pripojí na ďalšiu kartu Tipsportu |
| reštart receivera | prázdny stav, STALE | nový snapshot zo stránky |
| reštart rozšírenia / stratené `seq` | celý stav stale | nový snapshot zo stránky |

Auto-resync (v popupe, predvolene vypnutý) obnoví sledovanú kartu, ak receiver hlási potrebu
snapshotu aspoň 20 s. Najviac raz za 90 s a najviac 5-krát za sebou.

## Scanner

- Zapnutie: `TIPSPORT_SK_LIVE=1`, adresa `TIPSPORT_SK_LIVE_URL` (predvolene `http://127.0.0.1:8765`).
  Provider sa pridá do `build_live_providers()` aj bez `PULSESCORE_KEY`. Športy berie z `LIVE_SPORTS`.
  Alias `table-tennis` sa mapuje na interné `tabletennis`, rovnako ako v existujúcom WS zdroji.
  Identita účastníkov uprednostní celé mená z `nameFull`; skrátené `oppName` sú len fallback.
- `TipsportSKLive.fetch()` vráti `[]`, ak receiver nie je CONNECTED. `Quote.updated` = `confirmed_at`
  (posledný rámec, ktorý stav potvrdil), takže platí aj `LIVE_MAX_AGE_SEC`.
- Sekcia LIVE obsahuje aj zápasy pred začiatkom. Provider prijme iba `not_started: false` a neukončené
  zápasy; `true` aj neznámy stav vynechá. `bettingEnabled` potvrdzuje dostupnosť ponuky, nie začiatok zápasu.
- Stávkovka `TipsportSK` patrí do rodiny `Tipsport` spolu s `TipsportCZ` (`arbitrage.book_family`), takže
  medzi sebou netvoria surebet. V LIVE sa CZ kurz zahodí, kde je potvrdený SK kurz (`main._live_filter`).

| Tipsport trh | Šport | Kľúč scannera |
|---|---|---|
| `WINNER_3W_2W_2W_3U` (1/0/2) bez `label` | futbal | `h2h` home/draw/away |
| `WINNER_3W_2W_2W_3U` s remízou | hokej, basketbal | `h2h_regtime` |
| `WINNER_3W_2W_2W_2U` (1/2) | tenis, stolný tenis, esporty | `h2h` home/away |

Ostatné trhy sa nemapujú, kým sa neoverí ich význam. Aj futbalové `ASIAN_TOTAL_WHOLE_MATCH_GOALS`
zostáva iba v normalizovanom feede a v `/odds`: čas vyhodnotenia (90 min verzus predĺženie) nie je
pre tento endpoint potvrdený, preto sa do scannera neposiela.

## Predzápasové snímky

`/kurzy` a jeho manuálne otvorené stránky športov/súťaží sa sledujú súbežne. Detail zápasu
sa pridá cez popup; pridanie ani ukončenie detailu neprepne ostatné karty.
Každý odber uchováva pôvodné request ID a generáciu, takže dobehnutá odpoveď starej navigácie
nesmie patriť novej stránke. Hlavičky a telá požiadaviek sa nečítajú.

Od rozšírenia 0.2.1 sa detail rozpoznáva aj s podstránkou, napr.
`/kurzy/zapas/<názov>/<id>/co-sa-tipuje`. Explicitný výber patrí ID zápasu v konkrétnej karte:
podstránka toho istého zápasu ho zachová, iný zápas vyžaduje nový výber.
Zmena cesty stále vytvorí novú generáciu bez starej predzápasovej snímky. Ak stránka nevyvolá
nový REST, treba manuálny reload; rozšírenie nevytvára náhradné požiadavky.

`GET /prematch/snapshot` obsahuje zachytené zápasy, natívne `eventId`, výbery a časy jednotlivých
trhov; `GET /catalog` typované ID, rodičovské väzby a pôvodné URL. Prehľad je na `/prematch`.
Detaily zachovávajú aj podmienku `boxes[].name` (napr. tím alebo počet gólov), nielen názov tabuľky.
Prázdne/neotvorené záložky a samotný navigačný strom nie sú dôkazom úplnosti ponuky.

HTML prehľad zoskupuje údaje v rámci zápasu kľúčom `(endpoint, event_group_id, name)`.
Samotné group ID nie je jedinečné: napr. prvé a druhé pištoľové kolo môžu mať rovnaké ID,
ale odlišný natívny názov. Skupina nikdy nenahradí finančnú identitu `eventId`/`oppId`.
Počty snímky vychádzajú z finálneho normalizovaného `matches[].markets[].selections[]`,
nie zo súčtu prekrývajúcich sa coverage pozorovaní. Filter ponecháva celé eventy so všetkými
výsledkami a zbalenie skupín počty nemení. Pôvod a podmienky sú dostupné po variantoch.
Je to prezentačná vrstva nad rovnakou JSON schémou, bez nového zberu či domýšľania settlementu.

Predzápasová kontinuita a fáza zápasu nie sú potvrdené. `SNAPSHOT_ONLY` má vždy `usable: false`
a výbery `available: false`, aj keď je cena v snímke aktívna (`betting_enabled`).
Žiadne pingy, nové katalógy ani cudzie karty neomladzujú snímky. `/snapshot` je výlučne LIVE;
predzápasové kurzy sa zatiaľ do arbitráže nemapujú. Podrobnosti sú v
[tipsport-prematch-discovery.md](tipsport-prematch-discovery.md).


## Meranie LMJPID otvoreného detailu (0.4.2)

Ručný test používa existujúci merací kanál a `MatchExperimentStore`, nie scannerový LIVE parser.
`live_start.mechanism=lmjpid` zvolí `lmjpid.build_experiment`; `ws_test/LM` ostáva pôvodným
rámcom s identitou zdroja a socketu. `live_lm_control` ohraničí otvorený detail **pred** reloadom,
`live_detail_closed` vychádza z fyzického zatvorenia a `live_window_end` predchádza finálnej kontrole.
JSON má dve samostatné `stages`: `detail_open` a `overview_only`; každá má vlastný zdroj,
snímky, verzie, tabuľky, rozdiely, odberové metadáta a diagnostiku. Prvý export UUID je nemenný.

WebSocket má natívny tvar `42/LMJPID<id>sk,["LM",{"patch":[…],"version":N}]`;
REST baseline a kontrola majú samostatnú obálku `matchPatches.patches`. Zistenie 47
prehralo verzie 94–105 zo skutočného otvoreného detailu do úplnej zhody s kontrolou.
Patche nad všetkými `eventTables/boxes/cells` musia nadväzovať +1 a packet je atómový.
Neznámy obsah, chýbajúca verzia, rollback a výpadok zostávajú neplatné dôkazy.
Cudzia karta ani starý socket po `capture_start` neposkytujú cenový dôkaz prehľadu.
Audit pôvodnej prijatej mseq končí mseq kontrolnej snímky/značky toho istého zdroja:
`getResponseBody` môže priradiť seq až po neskoršie zachytených metadátach.
Cenové okno sa naďalej riadi časom zachytenia, nie poradím dokončenia REST čítania.

`COVERED` vyžaduje číselný detail-only pohyb, zhodný finančný stav a kontrolnú verziu.
Negatívne `NO_SUBSCRIPTION` potrebuje úplný bezstratový zber navigácie; ACK sám nestačí
na pozitívnu kontinuitu a pri LMJPID sa nevymýšľa `JOIN_ROOM ODDS`.
`/snapshot`, provider aj podmienka `CONNECTED/usable` ostávajú nezmenené.
[Ručný Chrome postup a interpretácia](tipsport-capacity-test.md#ručný-live-lmjpid-test-otvorený-detail-a-potom-iba-prehľad-042).

## Bezpečnosť a súkromie

- Rozšírenie volá len `Network.enable` a `Network.getResponseBody`. Nemení požiadavky, nečíta hlavičky
  ani cookies, neposiela `sid`, tokeny ani celé telá odchádzajúcich požiadaviek.
- Bežný kanál prenáša len povolené športové REST odpovede podľa režimu, LE/LMEG/LEDC a stav spojenia.
  Merací kanál je predvolene vypnutý; obsahy UO/LM a LM REST len pre vybrané testovacie ID.
  Session identita je anonymizovaná a iné aplikačné payloady, komunitné štatistiky a tikety sa neposielajú.
  Z odchádzajúcej komunikácie iba názov live odhlásenia alebo meraného odberu/miestnosti, nie celé telo.
- `--record súbor.jsonl` uloží prijaté (už filtrované) správy na analýzu. Ukladaj mimo repozitára.
- Surové HAR záznamy (`assets/`) obsahujú cookies a session a git ich ignoruje.
