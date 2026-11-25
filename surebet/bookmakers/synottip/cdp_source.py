"""CDP zdroj pre Synottip – prevod uploadov `tools/bet365-cdp` (tipos.mjs, SITES.synottip)
na dávky `surebet-odds/1`. Iba PREMATCH (zdroj `prematch`).

Odovzdávky nástroja (tipos.mjs `TiposCollector`):
  zoznam   `{url: origin + API + 'GetWebStandardEvents', body: {"CategoryID": "<id>"},
            data: {ReturnValue: "<base64 protobuf>"}, captured_at}` – šport s plnými trhmi (GameIds)
  detail   `{url: origin + API + 'GetWebStandardEventExt', body: {"EventID": <id>},
            data: {ReturnValue: "<base64 protobuf>"}}`
Protobuf rozbaľuje zdieľaný dekóder `surebet.bookmakers.tipos.api` (`decode`/`walk`). Šport
(meno z katalógu) berie `mapping.prematch` z cesty kategórií v strome (prvý prvok = šport).

Identita: Synottip a Tipos zdieľajú systém ponuky aj čísla trhov, ale sú to dve rôzne
stávkovky. HOSTS berie len `synottip.sk`, takže položky z `etipos.sk`/`tipkurz.etipos.sk`
sa tu nikdy neprijmú; ID zápasov zostávajú natívne a most ich nikdy nespája s Tiposom
(jednotlivé bookmaker identity Synottip vs. Tipos).
"""
from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Any, Mapping

from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import Batch, Coverage, Fixture, Health
from ..tipos.api import ApiError, decode, walk
from . import INFO, mapping

SITE = "synottip"
HOSTS = ("synottip.sk",)
SOURCE = "prematch"
SPORT = ""          # meno športu v zozname sa berie zo stromu; dočasný stav pre hlášku
# Natívna vetva: prematch_age = 2 × SYNOTTIP_CYCLE_SEC=180 -> 360 s (cycle_sec=180; adapter.py).
# CDP zoznam ide každých `synottip_list_sec` (~10 s) + detaily horúcich zápasov; platnosť
# 360 s je horná hranica: bránou prichádzajúce potvrdenie platí, kým nepríde nové.
MAX_AGE = 360.0
# Zápas začatý viac než 6 h pred posledným capture zdroj už nedopĺňa; horizont je čas posledného
# capture, nie hodiny steny (vzor nike/cdp_source.py).
_PRUNE_AGE = 6 * 3600.0
# Dedup: zoznam športu a detail téhož zápasu; novšie potvrdenie prepíše staršie, rovnaký obsah = potvrdenie.
MAX_AGE_DETAIL = MAX_AGE

_EVENTS = "GetWebStandardEvents"
_EXT = "GetWebStandardEventExt"
_API = "/WebServices/Api/SportsBettingService.svc/"


class CaptureSource:
    """Rozhranie `cdp_source` (kontrakt): accept -> collect -> plan -> status."""

    info = INFO

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
        self._fixtures: dict[str, Fixture] = {}
        self._declared: dict[str, int] = {}
        self._pending: dict[str, int] = {}
        self._sports: Counter[str] = Counter()
        self._markets = 0
        self._selections = 0
        self._rejected: Counter[str] = Counter()
        self._accepted = 0
        self._last_accept: float | None = None
        self._last_error: str | None = None
        self._complete: bool | None = None

    # ------------------------------------------------------------------ vstup
    def accept(self, item: Mapping[str, Any]) -> str | None:
        """None = spotrebované; inak krátky stabilný kód zamietnutia (nikdy nevyniká)."""
        try:
            kind = self._route(item)
            if kind is None:
                return self._reject("unknown_url")
            at = float(item.get("captured_at") or self._clock())
            if at <= 0 or at > self._clock() + 300.0:
                return self._reject("bad_capture_time")
            raw = item.get("data")
            if not isinstance(raw, Mapping):
                return self._reject("not_json")
            value = raw.get("ReturnValue")
            if not isinstance(value, str) or not value:
                return self._reject("parse_error")
            if kind == _EVENTS:
                self._events(value, item, at)
            else:
                self._detail(value, item, at)
            self._accepted += 1
            # Requeued starší upload nesmie posunúť horizont prunovania dozadu.
            self._last_accept = at if self._last_accept is None else max(self._last_accept, at)
            return None
        except Exception as exc:                                    # noqa: BLE001 – zlá dávka nespadne
            return self._reject("parse_error", f"{type(exc).__name__}: {exc}"[:120])

    def _route(self, item: Mapping[str, Any]) -> str | None:
        host = str(item.get("host") or "")
        url = str(item.get("url") or "")
        if not host or not host.endswith(HOSTS[0]):
            return None
        path = url.split("?", 1)[0]
        if path.endswith(_EVENTS):
            return _EVENTS
        if path.endswith(_EXT):
            return _EXT
        return None

    def _reject(self, code: str, error: str | None = None) -> str:
        self._rejected[code] += 1
        if error:
            self._last_error = error
        return code

    def _events(self, value: str, item: Mapping[str, Any], at: float) -> None:
        # schemas: zoznam = "Events" (EventTree pole 1), detail = "Ext" (Event pole 1)
        data = decode({"ReturnValue": value}, "Events")
        if data is None:
            raise ApiError("Events: chýba protobuf snímka")
        rows = list(walk(data.get("EventTree")))
        body = item.get("body")
        sport_filter = str(body.get("CategoryID")) if isinstance(body, Mapping) else ""
        # športy stromu: prvý prvok cesty je šport
        for path, event in rows:
            if event.get("IsLive"):
                continue
            self._ingest(path, event, at, transport="rest:event")
        count = data.get("UnpaginatedEventCount")
        if isinstance(count, int) and count >= 0:
            self._declared["fixtures"] = max(self._declared.get("fixtures", 0), count)

    def _detail(self, value: str, item: Mapping[str, Any], at: float) -> None:
        data = decode({"ReturnValue": value}, "Ext")
        if data is None:
            raise ApiError("Ext: chýba protobuf snímka")
        rows = list(walk((data.get("Event") or {}).get("EventTree")))
        if not rows:
            raise ApiError("Ext: prázdny strom zápasu")
        for path, event in rows:
            self._ingest(path, event, at, transport="rest:event", complete=True)

    def _ingest(self, path: tuple[Mapping[str, Any], ...], event: Mapping[str, Any], at: float,
                transport: str, complete: bool = True) -> None:
        sport_raw = str((path[0].get("Name") if path else "") or "")
        old = self._fixtures.get(str(event.get("Id")))
        if old is not None and at < old.confirmed_at:
            return                                              # staršie potvrdenie nespíše novšie
        fx = mapping.prematch(sport_raw, path, event, confirmed_at=at, max_age=MAX_AGE, complete=complete)
        self._fixtures[fx.id] = fx
        self._sports[fx.sport_raw] += 1

    # ------------------------------------------------------------------ výstup
    def _prune(self) -> None:
        # Odrezanie podľa času posledného capture (nie hodín steny, vzor nike): zápas začatý dávno
        # pred najnovším capture zdroj už nedopĺňa; builder z chýbajúceho zápasu spraví `removed`.
        horizon = (self._last_accept or 0.0) - _PRUNE_AGE
        for fid in [fid for fid, fx in self._fixtures.items()
                    if fx.start is not None and fx.start < horizon]:
            del self._fixtures[fid]

    def collect(self) -> list[Batch]:
        self._prune()
        items = [Item.of(fx) for fx in self._fixtures.values()]
        health = Health(bool(self._fixtures), "ok" if self._fixtures else "syncing",
                        () if self._fixtures else ("zatiaľ žiadna spotrebovaná odpoveď",), 30.0)
        declared = dict(self._declared) or {"fixtures": len(self._fixtures)}
        coverage = Coverage(declared, dict(self._pending), self._complete, self._gaps())
        return [self._builder.build(items, health, coverage)]

    def resync(self, source: str) -> None:
        if source == SOURCE:
            self._builder.reset()

    def plan(self, now: float, peers: Sequence[Any] = ()) -> dict[str, list]:
        """{wanted, hot} v tvare tipos.mjs `ids(kind)`: plan[kind]['synottip'].
        CDP kolektor tváří detaily iba pre zápasy vo wanted/hot (plné zoznamy s GameIds
        ich nepotrebujú). Začaté zápasy sa neplánujú (štart pred `now`) – prematch detail pre ne
        nemá čo priniesť. Peers (ostatné brány) sa na poradie nemenia – poradie = čerstvosť."""
        fixtures = sorted((f for f in self._fixtures.values() if f.start is None or f.start >= now),
                          key=lambda f: -f.confirmed_at)
        wanted = [f.id for f in fixtures]
        hot = [f.id for f in fixtures[:60]]
        return {"wanted": wanted, "hot": hot}

    def status(self) -> dict:
        return {"accepted": self._accepted, "rejected": dict(self._rejected),
                "last_accept_at": self._last_accept, "fixtures": len(self._fixtures),
                "markets": sum(len(f.markets) for f in self._fixtures.values()),
                "selections": sum(len(m.selections) for f in self._fixtures.values() for m in f.markets),
                "sports": {k: v for k, v in self._sports.most_common()},
                "last_error": self._last_error, "site": SITE, "source": SOURCE, "bookmaker": INFO.bookmaker}

    def _gaps(self) -> tuple[str, ...]:
        gaps = ["CDP cesta: zoznamy športov s GameIds + detaily len pre wanted/hot; LIVE sa nezbiera",
                "pokrytie z UnpaginatedEventCount je horná hranica; kompletnosť jednotlivých zápasov z DetailCount"]
        if any(True for _ in self._fixtures.values() if not _.complete):
            gaps.append("časť zápasov nemusí mať úplné trhy (plné zoznamy vs. detail)")
        return tuple(gaps)
