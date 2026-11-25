"""CDP zber Tipsportu (PREMATCH) na strane zberača: preklad uploadov `tools/bet365-cdp/tipsport.mjs`
a pomocného kanála `chance.mjs` do dávok kontraktu `surebet-odds/1`. Zdroj `prematch-cdp`, identita
`TipsportSK` (rodina `Tipsport`).

Odovzdávky zberača (`tipsport.mjs`):

  zoznam  `{url: TIPSPORT_ORIGIN + '/rest/offer/v2/offer?limit=1000', body: '{"type":"SUPERSPORT",...}',
           data: {offerSuperSports: [...]}, captured_at}` – ponuka športu so zápasmi a bunkami
  detail  `{url: TIPSPORT_ORIGIN + '/rest/offer/v3/matches/<id>?fromResults=false', body: null,
           data: {match: {...}}, captured_at}` – úplný zoznam trhov zápasu
  Chance  ten istý detail z `chance.mjs` s `via: 'chance'` (druhý kanál, tie isté zápasy a kurzy)

`body` je pri GET `None`, nosičom je `data`; surové telá (nie `trimList`/`trimDetail`) vyžaduje
`collect_all: true` v konfigurácii zberača (viď INTEGRATION.md).

Použiteľnosť: celý `GET v3/matches/{id}` je úplný cenový stav zápasu v čase `captured_at`, preto
`Health.usable=True` a ceny vstupujú do arbitráže. Kontinuita predzápasových aktualizácií nie je
overená (`docs/tipsport-prematch-discovery.md`), preto `max_age = PREMATCH_MAX_AGE_SEC` (300 s)
a každý trh nesie vlastný `confirmed_at` z času svojej snímky; po 300 s most trh vykáže ako `stale`.
Natívna vetva (`hub_source.py`) túto voľbu nemení – tam platí pravidlo receivera.

Identita a mapovanie idú tou istou cestou ako natívna vetva: odpoveď sa vloží do súkromného
`PrematchFeed`, prečíta sa z `snapshot_json()` a namapuje `mapping.fixture`, takže `matchId`,
`eventId` aj `oppId` sú tie isté ako pri receiveri a most ich spája. Zápas je vždy celý nový objekt;
starší `captured_at` (requeue) nesmie prepísať novšie ceny.

Precedencia: úplný detail vyhráva nad zoznamom, kým je čerstvý. Keď jeho `confirmed_at` prestane
platiť (`now - max_age`), slovo berie novší zoznam – inak by sa jeho čerstvé ceny ticho zahodili
a zápas by uviazol v `stale`, hoci ponuka nesie aspoň jeden trh; `plan()` si úplné trhy vypýta tak či tak.

Orezané uploady sa odmietajú, nie ticho mapujú: `trimList` zahadzuje `oppsTab[].id/eventId` (ceny by
zmizli bez stopy) a `trimDetail` zahadzuje `superSportId`/`competitionId` (zápas by ostal bez športu).
Zoznam bez identít buniek sa preto spracuje ako zoznam zápasov bez cien (`complete=False`), aby si
`plan()` vypýtal ich detail; orezaný detail je odmietnutie `trimmed_detail`.
"""
from __future__ import annotations

import json
import math
import threading
import time
from collections import Counter
from dataclasses import replace
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse

from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import Batch, Coverage, Fixture, Health
from ...tipsport_feed.prematch import PrematchFeed
from . import INFO, mapping
from .hub_source import HEALTH_TTL, PREMATCH_MAX_AGE_SEC

SITE = "tipsport"
HOSTS = ("tipsport.sk",)
SOURCE = "prematch-cdp"

_LIST_SUFFIX = "/rest/offer/v2/offer"
_DETAIL_MARK = "/rest/offer/v3/matches/"
_SKIP_MARKERS = ("__surebet_blocked", "__surebet_state")
_PRUNE_AGE = 86400.0                        # zápasy so štartom viac než deň pred posledným capture


def _payload(data: object) -> dict | None:
    """`data` položky ako objekt alebo JSON text/bar; inak None (volajúci rozlíši dôvod)."""
    if isinstance(data, Mapping):
        return dict(data)
    if isinstance(data, (str, bytes)):
        try:
            parsed = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _time(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def _trimmed(body: Mapping[str, Any]) -> bool:
    """True, keď bunky ponuky nemajú `id`/`eventId` – telo prešlo `trimList` a ceny sa nedajú prečítať."""
    stack: list[Any] = [body]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, Mapping):
            continue
        opps = node.get("oppsTab")
        if isinstance(opps, list):
            for opp in opps:
                if isinstance(opp, Mapping) and ("id" not in opp or "eventId" not in opp):
                    return True
        stack.extend(value for value in node.values() if isinstance(value, (list, Mapping)))
    return False


def _num(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _meta(match: Mapping[str, Any], match_id: int, fallback: str | None) -> dict:
    """Meta zápasu pre `mapping.fixture` – rovnaké kľúče, aké skladá `prematch._match_meta`."""
    return {
        "match_id": match_id,
        "name": match.get("nameFull") if isinstance(match.get("nameFull"), str) else "",
        "competition": match.get("competition") if isinstance(match.get("competition"), str) else None,
        "competition_id": _num(match.get("competitionId")),
        "competition_annual_id": _num(match.get("competitionAnnualId")),
        "super_sport_id": _num(match.get("superSportId")),
        "sport_id": _num(match.get("sportId")),
        "sport": match.get("sport") if isinstance(match.get("sport"), str) else None,
        "super_sport": (match.get("superSport") if isinstance(match.get("superSport"), str) else None) or fallback,
        "date_closed": match.get("dateClosed") if isinstance(match.get("dateClosed"), str) else None,
        "url": match.get("url") if isinstance(match.get("url"), str) else None,
        "declared_markets": _num(match.get("countEventTables")),
    }


def _list_metas(body: Mapping[str, Any]) -> list[tuple[str, dict]]:
    """Zápasy zoznamu bez cien: (id, meta)."""
    out: list[tuple[str, dict]] = []
    for ss in body.get("offerSuperSports") or ():
        if not isinstance(ss, Mapping):
            continue
        fallback = ss.get("name") if isinstance(ss.get("name"), str) else None
        stack = [tab for tab in ss.get("tabs") or () if isinstance(tab, Mapping)]
        while stack:
            node = stack.pop()
            for annual in node.get("offerCompetitionAnnuals") or ():
                if not isinstance(annual, Mapping):
                    continue
                for match in annual.get("matches") or ():
                    if not isinstance(match, Mapping):
                        continue
                    match_id = _num(match.get("id"))
                    if match_id is None:
                        continue
                    out.append((str(match_id), _meta(match, match_id, fallback)))
            stack.extend(sub for sub in node.get("subTabs") or () if isinstance(sub, Mapping))
    return out


def _declared(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


class CaptureSource:
    """Preklad uploadov CDP zberača do kontraktu; vládne ho brána (jeden zámer vlákien)."""

    info = INFO

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
        self._listed: dict[str, dict[str, Any]] = {}     # eid -> {at, fx} (ponuka alebo holý zoznam)
        self._details: dict[str, Fixture] = {}           # eid -> posledný úplný detail
        self._accepted = 0
        self._rejected: Counter[str] = Counter()
        self._chance_details = 0
        self._last_accept_at: float | None = None
        self._last_error: str | None = None
        # Prvý export založí snímku; potom musí aj prázdny stav prejsť builderom, inak `removed` nepríde.
        self._exported = False

    # ------------------------------------------------------------------------ vstup
    def accept(self, item: Mapping[str, Any]) -> str | None:
        """None = spotrebované; str = stabilný kód odmietnutia. Zlý vstup nikdy nehádže."""
        try:
            if not isinstance(item, Mapping):
                return self._reject("parse_error")
            url = str(item.get("url") or "")
            if any(mark in url for mark in _SKIP_MARKERS):
                return None                              # hlásenie zberača, nie kurzy
            host = str(item.get("host") or "")
            if not any(host == name or host.endswith("." + name) for name in HOSTS):
                return self._reject("unknown_url")
            via = item.get("via")
            if via not in (None, "", "chance"):
                return self._reject("unknown_via")
            at = _time(item.get("captured_at"))
            if at is None or at > self._clock() + 300.0:
                return self._reject("bad_capture_time")
            data = _payload(item.get("data"))
            if data is None:
                return self._reject("not_json")
            path = urlparse(url).path
            tail = path[len(_DETAIL_MARK):].strip("/") if path.startswith(_DETAIL_MARK) else ""
            if tail.isdigit():
                return self._detail(path, tail, data, at, via == "chance")
            if path.endswith(_LIST_SUFFIX):
                if via == "chance":
                    return self._reject("chance_list")   # zoznam nesie Chance len ako detail
                return self._list(path, data, at)
            return self._reject("unknown_url")
        except Exception as exc:                          # noqa: BLE001 – zlá dávka nespadne
            return self._reject("parse_error", f"{type(exc).__name__}: {exc}")

    def _reject(self, code: str, error: str | None = None) -> str:
        with self._lock:
            self._rejected[code] += 1
            self._last_error = error or code
        return code

    def _accepted_at(self, at: float) -> None:
        with self._lock:
            self._accepted += 1
            # Requeued starší upload nesmie posunúť horizont prunovania dozadu.
            self._last_accept_at = at if self._last_accept_at is None else max(self._last_accept_at, at)

    # ------------------------------------------------------------------------ spracovanie
    def _detail(self, path: str, eid: str, data: dict, at: float, chance: bool) -> str | None:
        match = data.get("match")
        if not isinstance(match, Mapping):
            return self._reject("parse_error")
        if str(match.get("id")) != eid:
            return self._reject("identity_mismatch")      # telo nie je o zápase z URL
        if "superSportId" not in match or "competitionId" not in match:
            return self._reject("trimmed_detail")         # trimDetail zahadzuje šport a súťaž
        with self._lock:
            old = self._details.get(eid)
            if old is not None and old.confirmed_at > at:
                return None                               # requeue staršieho capture
        fixture = self._build(data, "detail", at, path, eid)
        if fixture is None:
            return self._reject("parse_error")
        if chance:
            # Proveniencia: tie isté ceny prišli z chance.sk – potvrdenie detailu, nie druhý zdroj.
            fixture = replace(fixture, extra={**fixture.extra, "via": "chance.sk"})
        with self._lock:
            old = self._details.get(eid)
            if old is not None and old.confirmed_at > at:
                return None
            self._details[eid] = fixture
            if chance:
                self._chance_details += 1
        self._accepted_at(at)
        return None

    def _list(self, path: str, data: dict, at: float) -> str | None:
        if _trimmed(data):
            metas = _list_metas(data)
            if not metas:
                return self._reject("parse_error")
            with self._lock:
                for eid, meta in metas:
                    fixture = mapping.fixture(meta, live=False, confirmed_at=at, max_age=PREMATCH_MAX_AGE_SEC,
                                              complete=False, transport="CDP",
                                              declared_markets=_declared(meta.get("declared_markets")))
                    self._put_listed(eid, at, fixture)
            self._accepted_at(at)
            return None
        feed = PrematchFeed()
        feed.ingest("offer", data, at, path)
        rows = feed.snapshot_json(at).get("matches") or ()
        if not rows:
            return self._reject("parse_error")
        with self._lock:
            for row in rows:
                eid = str(row.get("match_id"))
                captured = max((_time((raw.get("source") or {}).get("captured_at"))
                                for raw in row.get("markets") or ()), default=None)
                self._put_listed(eid, at, self._map(row, "offer", captured or at))
        self._accepted_at(at)
        return None

    def _build(self, data: dict, endpoint: str, at: float, path: str, eid: str) -> Fixture | None:
        """Jedna odpoveď -> fixture tou istou cestou ako natívna vetva (`PrematchFeed` + `mapping`)."""
        feed = PrematchFeed()
        feed.ingest(endpoint, data, at, path)
        rows = feed.snapshot_json(at).get("matches") or ()
        row = next((raw for raw in rows if str(raw.get("match_id")) == eid), None)
        if row is None:
            return None
        captured = max((_time((raw.get("source") or {}).get("captured_at"))
                        for raw in row.get("markets") or ()), default=None)
        return self._map(row, endpoint, captured or at)

    def _map(self, row: Mapping[str, Any], endpoint: str, at: float) -> Fixture:
        def market_times(raw: Mapping[str, Any]) -> tuple[float | None, float | None]:
            captured = _time((raw.get("source") or {}).get("captured_at"))
            return captured if captured is not None else at, PREMATCH_MAX_AGE_SEC

        return mapping.fixture(row, live=False, confirmed_at=at, max_age=PREMATCH_MAX_AGE_SEC,
                               complete=endpoint == "detail", transport="CDP",
                               declared_markets=_declared(row.get("declared_markets")),
                               market_times=market_times)

    def _put_listed(self, eid: str, at: float, fixture: Fixture) -> None:
        old = self._listed.get(eid)
        if old is not None and old["at"] > at:
            return                                        # starší capture neprepíše novší zoznam
        self._listed[eid] = {"at": at, "fx": fixture}

    # ------------------------------------------------------------------------ výstup
    def _fixture(self, eid: str, now: float | None = None) -> Fixture:
        detail = self._details.get(eid)
        if detail is not None:
            listed = self._listed.get(eid)
            # Detail je úplný stav v čase svojho capture, preto inak vyhráva. Keď však už po max_age
            # nie je dôveryhodný, slovo berie novší zoznam (aj keď nesie jediný trh) – inak by sa jeho
            # čerstvé ceny ticho zahodili a zápas by zostal `stale` až do nového detailu.
            if (listed is not None and now is not None and listed["at"] > detail.confirmed_at
                    and detail.confirmed_at <= now - PREMATCH_MAX_AGE_SEC):
                return listed["fx"]
            return detail
        return self._listed[eid]["fx"]

    def _prune(self) -> None:
        # Odrezanie podľa času posledného capture, nie hodín steny: historický záznam prežije.
        horizon = (self._last_accept_at or 0.0) - _PRUNE_AGE
        for eid in set(self._listed) | set(self._details):
            started = self._fixture(eid).start
            if started is not None and started < horizon:
                self._listed.pop(eid, None)
                self._details.pop(eid, None)

    def collect(self) -> list[Batch]:
        with self._lock:
            now = self._clock()
            self._prune()
            ids = list(dict.fromkeys([*self._listed, *self._details]))
            if not ids and not self._exported:
                return []
            chosen = [self._fixture(eid, now) for eid in ids]
            items = [Item.of(fx) for fx in chosen]
            pending = sum(1 for eid in ids
                          if (self._details.get(eid) is None
                              or self._details[eid].confirmed_at <= now - PREMATCH_MAX_AGE_SEC))
            declared = {"sports": len({fx.extra.get("super_sport") for fx in chosen
                                       if fx.extra.get("super_sport")}),
                        "competitions": len({fx.competition_id for fx in chosen if fx.competition_id}),
                        "fixtures": len(ids),
                        "markets": sum(fx.declared_markets or 0 for fx in chosen)}
            gaps = ("CDP cesta: zoznam ponuky je len prvý tab a stránka, koniec katalógu nie je overený",
                    "úplné trhy dáva len detail; zoznam nesie ceny iba pre prvý tab",
                    "LIVE sa v tomto zdroji nezbiera (patrí receiveru rozšírenia)")
            coverage = Coverage(declared, {"fixtures": pending} if pending else {}, None, gaps)
            batch = self._builder.build(items, Health(True, "ok", (), HEALTH_TTL), coverage)
            self._exported = True
            return [batch]

    def resync(self, source: str) -> None:
        with self._lock:
            if source == SOURCE:
                self._builder.reset()          # `_exported` ostáva: prázdny stav po resync musí vyčistiť store

    def plan(self, now: float, peers: Sequence[Fixture] = ()) -> dict[str, list]:
        """Zápasy bez čerstvého detailu, najskôr začínajúce (tvar číta `tipsport.mjs` `ids(kind)`)."""
        with self._lock:
            wanted = []
            for eid in set(self._listed) | set(self._details):
                detail = self._details.get(eid)
                if detail is not None and detail.confirmed_at > now - PREMATCH_MAX_AGE_SEC:
                    continue
                started = self._fixture(eid, now).start
                wanted.append(((0, started) if started is not None else (1, math.inf), eid))
            wanted.sort()
            return {"wanted": [eid for _, eid in wanted]}

    def status(self) -> dict:
        with self._lock:
            now = self._clock()
            fixtures = [self._fixture(eid, now) for eid in set(self._listed) | set(self._details)]
            sports: Counter[str] = Counter(fx.sport_raw for fx in fixtures)
            return {"accepted": self._accepted, "rejected": dict(self._rejected),
                    "last_accept_at": self._last_accept_at, "last_error": self._last_error,
                    "fixtures": len(fixtures),
                    "markets": sum(len(fx.markets) for fx in fixtures),
                    "selections": sum(len(m.selections) for fx in fixtures for m in fx.markets),
                    "sports": dict(sports), "listed": len(self._listed), "detailed": len(self._details),
                    "chance_details": self._chance_details}
