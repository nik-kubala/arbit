# Tipsport: história zmien kurzov, stránka na prezeranie a zber vlastnými odbermi

- Dátum: 2026-11-12
- Vetva: `docs/tipsport-prematch-discovery` (pracovný strom, bez commitu/pushu)
- Stav: **návrh na schválenie**

## Problém

Používateľ chce (m00002):

1. získať **čo najviac kurzov** z LIVE aj PRE-MATCH zápasov,
2. **pripraviť to na skúsenie spustenia**,
3. **jednoduchú stránku**, kde kurzy uvidí **a ako sa menia**, aby si to pokontroloval.

Dnes:

- Receiver (`surebet/tipsport_feed/receiver.py`) zobrazuje len **aktuálny** stav: `/odds` (LIVE) a `/prematch` (PRE-MATCH snímky).
- `/odds` si drží iba **browser-side** diff (`const prev = new Map()` receiver.py:506, trieda `chg` receiver.py:499, aplikácia receiver.py:526-528). **Server si predošlé ceny ani časy zmien nepamätá** — po reloade je história preč a nedá sa pozerať spätne.
- Maximálny zber je dnes daný len tým, **čo používateľ otvorí v Chrome** (pasívne rozšírenie 0.4.2).
- Existuje hotový, ale **nezapojený** prototyp: `SubscriptionManager` (`sub_manager.py`) + mostík (`bridge.py`, `chrome_extension/bridge.js`) + kapacitný rebrík (`capacity_ladder.py`). Vie z jedného fyzického spojenia obslúžiť veľa detailných odberov naraz a vystavuje reálne ceny (`opp_id`/`odd`/`active`) cez `snapshot()`.

## Cieľ

- **A — História + stránka** nad existujúcimi pasívnymi dátami. Funguje hneď, žiadne nové požiadavky voči Tipsportu.
- **B — Collector** vlastných odberov nad `SubscriptionManager`. Spustiteľný hneď proti lokálnemu mocku; proti produkcii len s autorizačným JSON a mostíkom. Výsledné ceny tečú do tej istej histórie a stránky.

## Non-goals

- Žiadne automatické stávkovanie; žiadne zmeny scannera, `matcher`, `arbitrage` ani `providers/`.
- Žiadny nový rotátor ani retencia socketov; **rozšírenie 0.4.2 sa nemení**.
- PRE-MATCH vlastné odbery ostávajú `TRANSPORT_ONLY` — nepotvrdzujú realtime (natívne `UO` nebolo nikdy zachytené).
- Žiadna perzistencia histórie na disk v prvej verzii (in-memory ring). Ak sa ukáže potreba, doplní sa samostatne.
- Žiadny commit, push ani nasadenie.

## Rozhodnuté

### A1. Úložisko histórie — nový modul `surebet/tipsport_feed/odds_history.py`

- `OddsHistory(max_changes=20000, max_points_per_selection=200, max_selections=5000)`.
- Dva indexy pod jediným `threading.RLock`:
  - `changes`: `deque` (bounded) položiek
    `{at, source, kind, match_id, match_name, event_id, event_group_id, market_name, market_label, opp_id, label, name, old_odd, new_odd, old_enabled, new_enabled}`;
  - `series`: `dict[(match_id, opp_id) -> deque[(at, odd)]]` (bounded per výber) + evidencia poradia pre LRU orezanie.
- API: `record(...)`, `changes_json(limit, since, match_id, source)`, `series_json(match_id | keys)`, `stats()`.
- Žiadne I/O, žiadne vlákna — čistý Python ako `prematch.py`. Vstup len `float`/`int`/`str`/`bool`; neplatné hodnoty hádžu `ValueError`.
- **Kľúč identity**: `(match_id, event_id, opp_id)` pre LIVE aj PRE-MATCH — rovnaká konvencia, akú používa `sub_manager.MatchSubscription.view()` (`opp_id`, `event_id`).

### A2. Hook LIVE

- `LiveReceiver.__init__` (receiver.py:114-145) dostane `on_change: Callable[[tuple[OddsChange, ...]], None] | None = None`.
- V `LiveReceiver._on_item` (receiver.py:238-264) sa v bloku `if r.changes:` (receiver.py:262-264) popri `last_odds_change_at` zavolá `self._on_change(r.changes)`.
- `hub.FeedReceiver` vytvorí `OddsHistory` vo svojom `__init__` (hub.py:75-89) a odovzdá ju pri vzniku LIVE zdroja `LiveReceiver(clock=self.clock, on_change=...)` (hub.py:186-188).
- **Zámky:** `hub.FeedReceiver.accept()` beží celý pod `self._lock` (RLock) a volá `source.live.wait_idle()` (hub.py:231-232), takže `_on_item` — a teda aj zápis do histórie — beží **pod hub zámkom**. `OddsHistory` smie mať vlastný lock, ale z jeho kódu sa NIKDY nesmie siahať na hub/receiver.
- Meno zápasu a názov trhu sa doplnia lacno na mieste — `TipsportFeed` dostane `match_name(match_id) -> str | None` a `market_name(match_id, event_group_id) -> str | None` (dict lookupy nad `_matches` a `catalog`, žiadne rebuildy `snapshot()`).
- `source="live"`, `kind` z `OddsChange.kind` (`added`/`changed`/`removed`).
- Poznámka: `OddsChange` nesie `received_at`, čo je čas poslednej zmeny odd/betting_enabled — nie čas prijatia verzie. Do histórie ide `received_at` (alebo `clock()`), v `at`.

### A3. Hook PRE-MATCH

- `hub.FeedReceiver._prematch_message` (hub.py:249-272): po **úspešnom** `source.prematch.ingest(...)` (hub.py:264) sa spočíta nový `snapshot_json(now)` a rozdiel proti predošlému mapovaniu cien daného zdroja.
- Mapovanie `{(match_id, event_id, opp_id): (odd, available)}` + mená (`matches[].name`, `markets[].name`/`label`) sa drží **per `_Source`** (nové pole `_Source.pm_prices`), aby sa `snapshot_json` nevolal dvakrát.
- Prvý prijatý snapshot zdroja históriu nezapisuje (nemá s čím porovnať); zapisuje sa až prvý rozdiel.
- `source="prematch"`; `available` ostáva `False` (PRE-MATCH kurzy sú nepotvrdený realtime) — do histórie sa to nesie ako `old_enabled`/`new_enabled`.
- Staršiu snímku `PrematchFeed.ingest` (prematch.py:38-66) ignoruje (`at < unit["received_at"]`, prematch.py:62-63). Aby sa diff nerobil zbytočne, `ingest` bude **vracať `bool`** (True = stav sa zmenil; dnes vracia `None`) — malá, spätne kompatibilná zmena: jediný produkčný volajúci je `hub.py:264`, ostatní (`match_experiment.py:367`, testy) návratovú hodnotu ignorujú.

### A4. Endpoint a stránka

- `GET /history?limit=&since=&match_id=&source=&series=1` → JSON `{generated_at, stats, changes: [...], series: {...}}`.
- `GET /changes` → nová HTML stránka (inline konštanta `CHANGES_PAGE`, ako ostatné stránky):
  1. lišta stavu (rovnaká farebná konvencia `CONNECTED`/`STALE`/`DISCONNECTED`),
  2. filtre: hľadanie, zdroj (všetko / LIVE / PRE-MATCH / odbery), limit, pozastavenie obnovovania,
  3. tabuľka **posledných zmien** (najnovšie prvé): čas, zdroj, zápas, trh, výber, stará → nová, smer, čerstvosť,
  4. tabuľka **aktuálne kurzy + trend**: zápas, trh, výber, aktuálna, počet zmien, min/max, posledná zmena, inline SVG sparkline z `series`.
- Poll `/history` každé 2 s (`{cache:"no-store"}`), rovnako ako `/odds`. Nové položky od posledného pollu sa zvýraznia (trieda `chg`).
- Odkazy na `/changes` pribudnú do `render_html` (receiver.py:484-486), do `/odds` a do `/prematch`.
- `/history` je read-only a dostupný vždy, aj bez collectora.

### B1. Gating — extrakcia autorizačnej brány

- Nový modul `surebet/tipsport_feed/authorization.py`: `AUTH_FIELDS`, `AuthorizationError`, `load_authorization(path)`, `validate_authorization(auth, target_url, now)` — **presun z `capacity_ladder.py`** (dnes `capacity_ladder.py:1029-1066`) bez zmeny správania. `capacity_ladder.py` ich odtiaľ importuje.
- Dôvod: tú istú bránu potrebuje collector; politika sa nesmie duplikovať.

### B2. Collector — samostatný proces `surebet/tipsport_feed/collector.py`

- **Rozhodnuté: samostatný proces**, nie v receiveri. Dôvody:
  - receiver ostáva pasívny — mení sa len o nový **vstupný** endpoint, rovnako ako dnes `/ingest` a `/ingest-measure`;
  - collector je peer nástroj, ako `capacity_ladder`;
  - `RemoteHub(base_url=receiver)` → `/bridge/*` je už overená cesta;
  - dá sa spustiť/zastaviť bez reštartu receivera.
- Tok: `collector` → `RemoteHub(receiver)` → `/bridge/*` → stránka (mostík) → Tipsport.
- `CollectorConfig` (frozen): `target_url`, `matches: tuple[int, ...]`, `prematch: bool`, `tick_s`, `manager: ManagerConfig`, `production: bool`, `authorization: dict | None`.
- `Collector`:
  1. brána: ak `production` → vyžaduje platný autorizačný JSON (`target_host` sa musí zhodovať s cieľom) a živý mostík (`RemoteHub.wait_session`), inak `GateError`; inak `allow_remote=False` (loopback),
  2. `SubscriptionManager(target_url, manager_cfg, allow_remote=production, transport=BridgeTransport(hub))`,
  3. `add(mid, LIVE)` pre každý `mid` (+ `PREMATCH` pri `--prematch`),
  4. `start()`, potom cyklus: každých `tick_s` prečíta `snapshot()` + `states()`, porovná s predošlým stavom a **rozdiely** zapíše do histórie cez `POST {receiver}/collect/ingest`,
  5. `stop()` ukončí správcu aj transport.
- Push formát: `{"protocol": 1, "client": {"name": "collector", "instance": ...}, "at": ..., "changes": [ {...rovnaké polia ako A1...} ], "matches": [ {match_id, kind, state, usable, version} ]}`.
- Receiver: `POST /collect/ingest` zapíše zmeny do **tej istej** `OddsHistory` (`source="subscription"` / `"subscription-prematch"`); `GET /collect` vráti stav collectora (naposledy prijatý `at`, počet zmien, počty CURRENT/STALE). Oba sú za `_host_ok()` (127.0.0.1) ako ostatné routy.
- Ceny z vlastných odberov sa **nikdy** nezobrazia ako `usable=true`, ak `state != CURRENT`; nesú `usable` zo `view()`.

### B3. Rozšírenie stránky

- `/changes` filter zdroja dostane `odbery`; lišta ukáže stav collectora (naposledy `at`, počty CURRENT/STALE odberov).

## Otvorené otázky

1. Má `/changes` nahradiť `/odds`, alebo ostať vedľa? **Návrh: ostať vedľa** — `/odds` je kontrola potvrdených LIVE cien, `/changes` je história oboch zdrojov.
2. Perzistencia histórie na disk (`--history-file`) — pre prvé spustenie zámerne nie.
3. Má collector pri PRE-MATCH posielať aj celé baseline tabuľky (nielen zmeny cien)? Baseline dá plný detail mnohých zápasov naraz, ale je to jednorazová snímka bez verzií a bez realtime.
4. Má `/changes` ukazovať aj `removed` (kurz stiahnutý) a `added`, alebo len zmeny ceny? **Návrh: všetko, s filtrom.**

## Riziká

- **Receiver získava vstupný endpoint** `/collect/ingest`. Zmiernenie: za `_host_ok()`, protokol s verziou, validácia tvaru, zapisuje len do histórie (nedotýka sa LIVE/PRE-MATCH stavu).
- **História v pamäti** — restart receivera ju stratí. Zmiernenie: veľkorysý ring; perzistencia je otvorená otázka 2.
- **Produkčný collector** robí vlastné požiadavky voči Tipsportu. Zmiernenie: fail-closed brána + `--confirm-authorized` + mostík, presne ako rebrík.
- **`_prematch_message` diff** volá `snapshot_json` na každej novej snímke — pri detail snímke stovky výberov. Snímky sú zriedkavé (REST), takže prijateľné; fallback je inkrementálny diff v `PrematchFeed`.

## Verifikácia

- Nové testy v existujúcom štýle (`assert` runner v `surebet/tests.py` + `tests_odds_history.py`, `tests_collector.py`), deterministické dáta, žiadne reálne API.
- Celá sada: `python -m surebet.tests`; navyše Python 3.11 (`uv run --no-project --python 3.11 --with-requirements requirements.txt python -m surebet.tests`) a 3.14.
- Izolované demo podľa README (prázdne `TELEGRAM_*`, CWD v temp).
- Reálny smoke: receiver + rozšírenie v Chrome → `/changes` ukáže zmeny z LIVE aj PRE-MATCH.
- Collector: self-test proti `sio_mock`/`devmock`; regresie `e2e_*`.
- **Bez autorizačného JSON sa produkčná vetva collectora neoveruje** — v reporte to musí byť uvedené ako neoverené, nie ako úspech.

## Dôkazy / anchory

| Vec | Miesto |
|---|---|
| LIVE zmeny kurzov | `surebet/tipsport_feed/feed.py:180-214` (`_index_odds`), `feed.py:56-76` (`_change`, `_diff`) |
| Tvar `OddsChange` | `surebet/tipsport_feed/models.py:99-114` |
| LIVE hook | `surebet/tipsport_feed/receiver.py:238-264` (`_on_item`), `receiver.py:114-145` (`__init__`) |
| Vznik LIVE zdroja | `surebet/tipsport_feed/hub.py:186-188`; zdroj `_Source` `hub.py:53-69` |
| PRE-MATCH hook | `surebet/tipsport_feed/hub.py:249-272` (`_prematch_message`) |
| PRE-MATCH stav | `surebet/tipsport_feed/prematch.py:23-132` (`ingest` `:38-66`, `snapshot_json` `:73-112`) |
| Stránky | `surebet/tipsport_feed/receiver.py:451-490` (`render_html`), `:493-541` (`ODDS_PAGE`), `:543-1058` (`PREMATCH_PAGE`) |
| HTTP dispatch | `surebet/tipsport_feed/receiver.py:1155-1324` (`do_GET`/`do_POST`), `_host_ok` `:1085-1088` |
| Autorizačná brána | `surebet/tipsport_feed/capacity_ladder.py:1029-1066` (`validate_authorization`), `:91` (`AUTH_FIELDS`) |
| Správca odberov | `surebet/tipsport_feed/sub_manager.py:871-878` (`__init__`), `:644-694` (`view`) |
| Mostík cez receiver | `surebet/tipsport_feed/bridge.py:522-623` (`RemoteHub`), `capacity_ladder.py:1232-1252` (`_bridge_setup`) |
| Mock | `surebet/tipsport_feed/sio_mock.py`, `devmock.py` |
