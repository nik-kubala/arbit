# Tipsport LIVE – offline parser

Rekonštruuje stav live kurzov Tipsport.sk z REST snapshotov a Socket.IO udalostí `LE` a `LMEG`.
Nesieťuje, nepotrebuje Playwright ani prihlásenie. Do scannera (`main.build_providers()`) zatiaľ
zapojený nie je, lebo chýba oprávnený živý zdroj.

## Spustenie

```bash
python -m surebet.tipsport_feed.tests   # testy parsera (spúšťa ich aj python -m surebet.tests)
python -m surebet.tipsport_feed         # prehrá fixtures/updates_tezt.jsonl a vypíše súhrn
python -m surebet.tipsport_feed --updates updates_asi_separate_session.jsonl   # iná relácia: všetko „outdated“
```

Exit kód 1 znamená, že stav nie je platný (medzera vo verziách alebo chyba patchu).

## Tok dát

```mermaid
flowchart LR
    SRC[TipsportFeedSource] -->|SnapshotBundle| FEED[TipsportFeed]
    SRC -->|FeedMessage LE / LMEG| FEED
    FEED --> LE[VersionedStream LE]
    FEED --> LMEG[VersionedStream LMEG]
    LE -->|JSON Patch| IDX[index podľa ID]
    LMEG -->|JSON Patch| IDX
    IDX --> SNAP[FeedSnapshot]
    IDX --> CHG[OddsChange]
```

| Modul | Úloha |
|---|---|
| `jsonpatch.py` | JSON Pointer a JSON Patch: `add`, `remove`, `replace`, `move` |
| `stream.py` | verzia, medzery, stale stav, odkladanie správ pred snapshotom |
| `feed.py` | spojenie LE a LMEG cez ID, normalizácia, zmeny kurzov, katalóg názvov trhov |
| `models.py` | normalizované dataclasses a správy |
| `source.py` | rozhranie zdroja, offline záznam, dekódovanie Socket.IO rámcov, `replay()` |

## Pozorovaný protokol (záznam `tezt`, 5. 11. 2026)

- REST snapshot má tvar `{"patches": [{"version": V, "value": {...}}]}` s jednou položkou.
  Entity: `superSports`, `sports`, `competitions`, `matches` vo verzii 10365. Kurzy: `matchEventGroups`
  vo verzii 10655.
- WebSocket rámce sú `42/LEIsk,["LE",{"version","patch"}]` a `42/LMEGIsk,["LMEG",{...}]`.
  JSONL vo fixtures obsahuje presne tieto payloady a čas prijatia. Zhodu sme overili voči HAR.
- Verzie každého streamu idú súvisle po 1: LE 10366–10398 (33 správ), LMEG 10656–10687 (32 správ).
- Operácie: LMEG 2036 (`replace` 1012, `add` 516, `remove` 505, `move` 3), LE 206 (`replace` 190,
  `remove` 8, `add` 6, `move` 2). Spolu 2242. Údaj 2036 z architektúrneho zhrnutia zodpovedá iba LMEG.
- Cesty obsahujú pozície v poliach. Server bunky recykluje (`replace …/info/oppId` a `eventId`
  85-krát) a mení aj `id` zápasu na pozícii (`replace /matches/91/id`, LE v10389). Identitu preto
  berieme len z hodnôt: `matches[].id` = `matchEventGroups[].matchId`, trh = `eventId`, príležitosť = `oppId`.
- `{}` je prázdna bunka a `{"otherLabel": "+ĎALŠIE"}` je odkaz. `remove …/cells/N/info` bunku vyprázdni.
- LE a LMEG prichádzajú nezávisle, takže poradie zápasov sa medzi nimi dočasne líši. Kurzy k zápasu,
  ktorý LE ešte nemá, sú vo `FeedSnapshot.orphan_markets`.
- Klient sa pripája na namespace (`40/LEIsk`) súčasne s REST požiadavkami. Správy, ktoré prídu pred
  snapshotom, preto feed odloží a po snapshote ich doplní podľa verzie.

## Kontrola verzií

| Status | Kedy | Účinok |
|---|---|---|
| `snapshot` | načítaný REST snapshot | nový stav, pri opakovanom načítaní aj `changes` oproti predošlému |
| `applied` | verzia = aktuálna + 1 | patch aplikovaný, `changes` obsahuje zmeny kurzov |
| `outdated` | verzia ≤ aktuálna | ignorované (duplicita alebo iná, staršia relácia) |
| `gap` | verzia > aktuálna + 1 | stream stale, správa odložená, záznam v `gaps` |
| `buffered` | stream nemá snapshot alebo je stale | odložené pre `drain()` po novom snapshote |
| `invalid` | chyba patchu, chýbajúce pole alebo zlý tvar správy | stream stale |
| `ignored` | iná udalosť (`LEDC`, `LM`…) | bez zmeny |

Keď je stream stale, ostáva viditeľný posledný platný stav, ale všetky príležitosti majú
`available=False`. Nič sa nedopočítava. Obnoví ho iba nový snapshot.

## Normalizovaný model

- `TipsportMatch`: id, názov, súťaž, šport, začiatok, skóre (`scoreOffer`), stav (`statusOffer`),
  `not_started`, `ended`, `url`, trhy.
- `TipsportMarket`: `event_id`, `event_group_id` (typ trhu), `name` z katalógu `event-groups/matches`,
  `label` a `long_label` (napr. `1.s`, `Víťaz 1. setu`).
- `TipsportSelection`: `opp_id`, `label`, `name`, `odd`, `betting_enabled`, `available`, `odd_change`
  (`UP`/`DOWN`), `updated_at` a `version` poslednej zmeny kurzu alebo dostupnosti.
- `OddsChange`: `added`, `changed` alebo `removed` so starou a novou hodnotou, verziou a časom prijatia.
  Udalosti idú v chronologickom poradí.

Časy sú unix sekundy podľa hodín klienta. Server čas zmeny neposiela. Časy snapshotov vo fixtures
(`snapshot_times.json`) sú `startedDateTime + time` príslušnej požiadavky z HAR.

## Neisté časti protokolu (nevymýšľame ich)

- **`patches[]` s viac ako jednou položkou** sa nevyskytol. Snapshot v takom tvare sa odmietne (`ValueError`).
- **Reset verzií** (napr. reštart servera) sa nevyskytol. Staršie verzie sa ignorujú ako `outdated`.
  Ak stream dlho nenapreduje, živý zdroj má urobiť resync.
- **`dateClosed`** sa pri live rovná začiatku zápasu, hoci sa na zápas ešte dá staviť. Nepoužíva sa
  preto na dostupnosť a ostáva len ako surová hodnota.
- **`oddChange.id`** má neznámy význam, používa sa len `direction`.
- **`expectedOppCount`** v katalógu nesedí (2 pri trojcestnom `WINNER_3W_2W_2W_3U`), preto sa nepoužíva.
  Zhoda `id` skupiny katalógu so `superSportId` je pozorovaná, nie zdokumentovaná.
- **Nenormalizované polia:** `score.labelHome`/`labelAway`, `redCardCounts`, `icons`, `tracker`,
  `streamType`, `countEventTables`, `tipbank`, `voiceChannel`.
- **`LEDC`** (`entityAddedOrRemoved`, `filterDataChanged`) prišlo hneď po LE správach, ktoré pridávali
  alebo odoberali zápasy. Jeho účel pre klienta nie je potvrdený, preto sa ignoruje.
- **`LM`** (detail zápasu `/rest/offer/v3/live/matches/{id}/patches`, namespace `LMJPID<id>sk`),
  `LSCBE` a `JOIN_ROOM` vo fixtures nie sú, preto nie sú podporované.
- **Prípona namespace** `Isk` má neznámy význam. Smeruje sa podľa názvu udalosti, nie podľa namespace.
- **Binárne Socket.IO udalosti** a udalosti s viacerými argumentmi sa nevyskytli. Dekóder ich odmietne
  a feed označí takú LE/LMEG správu ako `invalid`.
- **Rozsah:** potvrdená je len sekcia LIVE / IN_PLAY. Prematch ponuka môže mať inú schému.

## Rozhranie pre budúci oprávnený live zdroj

`TipsportFeedSource` (`source.py`) oddeľuje transport od stavu:

- `snapshots() -> SnapshotBundle`: aktuálne REST telá entít a kurzov, voliteľne katalóg, s časom prijatia.
- `messages() -> Iterable[FeedMessage]`: udalosti v poradí prijatia. Socket.IO rámce dekóduje
  `parse_socketio_frame()`.

```python
feed = TipsportFeed()
feed.load(source.snapshots())
for message in source.messages():
    result = feed.handle(message)          # result.changes: OddsChange
    if feed.needs_resync:                  # medzera alebo chyba: nový snapshot (s odstupom, nie v slučke)
        feed.load(source.snapshots())
```

Podmienky pre živý zdroj: musí mať oprávnený prístup (licencovaný feed alebo partnerské API).
Nesmie automatizovať prihlasovanie, obchádzať anti-bot ochranu, CAPTCHA ani geoblokáciu a nesmie
opakovať zablokované požiadavky. Limity požiadaviek a počet spojení rieši zdroj, parser nikdy nesieťuje.
`RecordedTipsportSource` je offline implementácia toho istého rozhrania nad `fixtures/` v tomto adresári
(`RECORDED_DIR`). Fixtures sú v balíku zámerne: aktualizácia z panela zapisuje len cesty z `UPDATE_ALLOWED_TOP`.
