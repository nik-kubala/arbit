# Tipsport.sk LIVE feed – architektúra

Stav k 5. 11. 2026 (vetva `feat/tipsport-offline-parser`). Čo je overené na skutočnej stránke a čo len
v teste, je v [tipsport-observations.md](tipsport-observations.md); obmedzenia a hypotézy sú v
[tipsport-known-issues.md](tipsport-known-issues.md).

## Prehľad

Tipsport v automatizovanom prehliadači (Playwright) vracal HTTP 403. V bežnom Google Chrome stránka
funguje. Preto dáta číta Chrome rozšírenie z otvorenej karty, ktorú používateľ sám otvoril. Rozšírenie
nevytvára žiadne vlastné požiadavky na Tipsport, len pasívne číta sieť karty cez `chrome.debugger`
(CDP doména Network). Zachytené dáta posiela lokálnemu receiveru, ktorý používa existujúci parser.

```mermaid
flowchart LR
    T[Karta tipsport.sk v bežnom Chrome] -->|CDP Network cez chrome.debugger| X[Rozšírenie MV3]
    X -->|POST /ingest, 127.0.0.1| R[receiver.py LiveReceiver]
    R --> F[TipsportFeed: LE + LMEG, JSON Patch, verzie]
    R -->|GET /snapshot| P[providers/tipsport_sk_live.py]
    P --> S[scanner: live_loop / find_surebets]
    R -->|GET /, /odds, /status| U[Používateľ]
```

| Súbor | Úloha |
|---|---|
| `surebet/tipsport_feed/chrome_extension/` | MV3 rozšírenie: `background.js` (debugger, filtre, fronta, auto-resync), `popup.*`, `config.js` (adresy) |
| `surebet/tipsport_feed/receiver.py` | HTTP receiver na 127.0.0.1, stav CONNECTED/STALE/DISCONNECTED, `/status`, `/snapshot`, `/odds` |
| `surebet/tipsport_feed/source.py` | `TipsportFeedSource`, `follow()`, `parse_socketio_frame()`, offline `RecordedTipsportSource` |
| `surebet/tipsport_feed/feed.py`, `stream.py`, `jsonpatch.py`, `models.py` | parser: snapshoty, verzie, JSON Patch, normalizovaný model |
| `surebet/providers/tipsport_sk_live.py` | LIVE provider scannera (`TipsportSKLive`), mapovanie na `Event`/`Quote` |
| `surebet/tipsport_feed/devmock.py`, `e2e.py` | napodobenina Tipsportu a E2E test rozšírenia v Chrome for Testing |
| `surebet/tipsport_feed/tests.py`, `tests_live.py`, `fixtures/` | offline testy a očistené záznamy |

## Endpointy Tipsportu (pozorované)

| Typ | Adresa | Použitie |
|---|---|---|
| REST GET | `/rest/offer/v1/live/in-play/entities` | snapshot entít (LE): `superSports`, `sports`, `competitions`, `matches` |
| REST GET | `/rest/offer/v1/live/in-play/event-groups/odds` | snapshot kurzov (LMEG): `matchEventGroups` |
| REST POST | `/rest/offer/v1/live/event-groups/matches` | katalóg trhov (`eventGroupSelectors` → názvy trhov); stránka ho sťahuje znova po `LEDC` |
| REST GET | `/rest/offer/v3/live/matches/{id}/patches` | detail zápasu (`LM`) – nezachytáva sa, parser ho nepodporuje |
| WebSocket | `wss://www.tipsport.sk/socket.io/?EIO=4&transport=websocket` | Engine.IO 4 / Socket.IO; handshake `pingInterval` 25000, `pingTimeout` 20000 |
| Namespace | `/LEIsk`, `/LMEGIsk` | udalosti `LE` (entity), `LMEG` (kurzy), `LEDC` (signál zmeny zoznamu) |

Ostatné namespace (`/B`, session `/S…`, `/F_MATCH…`, `/LMJPID…`) a udalosti (tikety, notifikácie)
rozšírenie zahodí bez obsahu.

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

## Protokol rozšírenie → receiver

`POST http://127.0.0.1:8765/ingest`, telo `{"protocol": 1, "client": {"instance", "version"}, "messages": [...]}`.
Každá správa má `seq` (rastie o 1 v rámci inštancie service workera), `type` a `at` (čas prijatia
v prehliadači, unix s).

| type | Obsah | Kedy |
|---|---|---|
| `rest` | `endpoint` (`entities`/`odds`/`catalog`), `status`, `body` (JSON) alebo `error` | po `Network.loadingFinished` + `Network.getResponseBody` |
| `ws_event` | `socket`, `frame` (surový text `42/...`) | len udalosti `LE`, `LMEG`, `LEDC` |
| `ws_open` / `ws_closed` / `ws_error` | `socket` (CDP requestId) | `Network.webSocketCreated` / `Closed` / `FrameError` |
| `ws_handshake` | `ping_interval`, `ping_timeout` (bez `sid`) | rámec `0{...}` |
| `ws_ping` | `socket` | rámec `2` |
| `ws_ns` / `ws_ns_closed` | `namespace` (len `LE*`/`LMEG*`), `error`; `direction: "sent"` pri klientskom odhlásení | prijaté `40/…`, `41/…`, `44/…` a odchádzajúce `41/…` |
| `attached` / `detached` | `tab_id`, `path` / `reason` | `chrome.debugger.attach` / `onDetach` |
| `page_load` / `navigated` | `path`, `status` | Document odpoveď / SPA zmena URL |
| `heartbeat` | `attached`, `socket_open`, `path`, `queue`, `dropped` | každých 5 s |
| `resync_reload` | `attempt` | rozšírenie obnovilo kartu (auto-resync) |
| `frame_error` | `socket`, sanitizovaný dôvod (bez binárneho payloadu) | nepodporovaná binárna udalosť relevantného live namespace |

Odpoveď: `{"ok", "receiver_id", "ack", "status", "need_snapshot"}`. Rozšírenie posiela dávky postupne
(max 200 správ), neodoslané drží vo fronte (max 3000) a po chybe opakuje. Receiver duplicitné `seq`
preskočí a chýbajúce `seq` hlási ako stratené správy.

`/ingest` prijme len `Origin: chrome-extension://…` (voliteľne konkrétne ID cez `--extension-id`),
`Content-Type: application/json` a `Host` 127.0.0.1/localhost. Receiver počúva len na 127.0.0.1.

## Stav CONNECTED / STALE / DISCONNECTED

| Stav | Podmienka |
|---|---|
| DISCONNECTED | rozšírenie sa neozvalo 15 s, alebo nie je sledovaná karta, alebo nie je otvorený WebSocket |
| STALE | niektorý stream nemá platný snapshot, má medzeru alebo chybný patch; alebo po (opätovnom) pripojení ešte neprišla nadväzujúca verzia LE aj LMEG; alebo zo spojenia neprišiel rámec (vrátane pingu) dlhšie ako `pingInterval + pingTimeout` (45 s) |
| CONNECTED | inak – len vtedy scanner kurzy použije (`usable: true`) |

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

## Bezpečnosť a súkromie

- Rozšírenie volá len `Network.enable` a `Network.getResponseBody`. Nemení požiadavky, nečíta hlavičky
  ani cookies, neposiela `sid`, tokeny, telá požiadaviek ani iné udalosti.
- Do receivera idú len telá troch REST odpovedí ponuky, rámce LE/LMEG/LEDC a stav spojenia.
  Z odchádzajúcej komunikácie iba názov odhláseného live namespace, nikdy telo aplikačnej správy.
- `--record súbor.jsonl` uloží prijaté (už filtrované) správy na analýzu. Ukladaj mimo repozitára.
- Surové HAR záznamy (`assets/`) obsahujú cookies a session a git ich ignoruje.
