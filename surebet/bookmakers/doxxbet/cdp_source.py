"""CDP zdroj pre DOXXbet – prevod uploadov `tools/bet365-cdp` (doxx.mjs, SITES.doxxbet)
na dávky `surebet-odds/1`. Iba PREMATCH (zdroj `prematch`).

Odovzdávky nástroja (doxx.mjs `DoxxCollector`, zdedí `NikeCollector.get()`):
  zoznam   `{url: origin + '/offer/GetOfferList', body: {"sportEvent":-1, "sport":-1, "region":-1,
            "leaugeCup":-1, "live":0, "date":"TD"|"TM"|"YYYY-MM-DD", "top":0},
            data: {EventChanceTypes: [...], Odds: [...]}, captured_at}`
  detail   `{url: origin + '/offer/GetOfferEventDetail', body: {"eventId": <id>},
            data: {Event: {...}, EventChanceTypes: [...], Odds: [...]}}`
  menu     `{url: origin + '/offer/GetWholeMenu', body: {"live":"-1", ...},
            data: [...typ rows]}` – natívne menu (array, nie Mapping)

Routing: podľa hostu (presne doxxbet.sk alebo *.doxxbet.sk, bodkou oddelený prefix)
a URL path + POST body (`eventId` len pre detail, `date` pre list). Tvar data
neodmietne pred routingom – GetWholeMenu array prechádza ako menu. LIVE zápasy
(`LiveBetting=Y`) sa z CDP cesty neexportujú; INFO.live=False, takže most pre-mode
`live=False` ich nikdy neukáže.

Zlučovanie (dva druhy odpovedí, dva druhy pravdy): detaily sa porovnávajú medzi sebou
a sú autoritatívne pre **množinu** trhov (aj pre odchod trhu z ponuky), novší zoznam je
autoritatívny pre **ceny** trhov, ktoré nesie (prehľad má len hlavné trhy). Prehľad preto
nikdy neodoberie trhy detailu a detail z requeue, ktorý prišiel po novšom prehľade, sa
nezahodí – prekryje ním množinu trhov a ceny novšieho prehľadu ostávajú. `confirmed_at`
sa pritom neposúva trhom, ktoré dané pozorovanie neprinieslo. Hlavičku zápasu (štart, stav,
skóre) nesie novšie pozorovanie – requeue staršieho detailu ju nesmie vrátiť dozadu. Stav
natívneho trhu sa prenáša na jeho odvodený trh (`<id>/double`) len ako suspendácia/zatvorenie:
OPEN natívneho trhu v prehľade (ktorý nesie len 1/X/2) dvojtip nepotvrdzuje a neotvára ho.

Raw tvar (zdroj dôkazu): collect_all=true na strane zberača; trimDoxx („zhodné s inject.js")
zahadzuje ToolTip/BetType/SportID/LeagueCupID/Event*, takže bez raw odpovede sa trhové
pokyny mapping._market nikdy nenastavia a `event_identity` je bez zmyslu. Preto sa trimmed
detail (bez `Event.SportID` ani `Event.LiveBetting`) odmieta ako `parse_error` (fail-closed).
"""
from __future__ import annotations

import math
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any, Mapping

from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import OPEN, Batch, Coverage, Fixture, Health, Market
from . import INFO, mapping

SITE = "doxxbet"
HOSTS = ("doxxbet.sk",)
SOURCE = "prematch"
# Natívna vetva: LIVE_MAX_AGE=60 s, PREMATCH_MAX_AGE=600 s (branch feat/doxxbet-ingestion).
# CDP zoznam ide každých ~15 s a detail horúcich zápasov každých 15 s; 600 s je horná hranica
# platnosti staršieho detailu – potvrdenie platí, kým nepríde nové.
MAX_AGE = 600.0
HEALTH_TTL = 30.0            # ďalšia dávka príde každých ~15 s; po tomto čase je zdroj v store stale
# Zápas začatý viac než 6 h pred posledným capture zdroj už nedopĺňa (zoznam je len TD/TM/+2 dni);
# horizont je čas posledného capture, nie hodiny steny (vzor nike/cdp_source.py).
_PRUNE_AGE = 6 * 3600.0
# doxx.mjs DETAIL_TYPES: typy trhov, ktoré trimDoxx necháva v detaile (detail Types ∩ DETAIL_TYPES).
# Collect_all posiela všetko; táto množina slúži len ako hláška v Coverage, nie filter.
GAPS = (
    "CDP cesta: zoznamy GetOfferList (live=0, TD/TM) + detaily GetOfferEventDetail len pre wanted/hot; "
    "detail pokrytie = strop kolektora 1,5/s (predvolené 1,2/s) – pri veľkej ponuke sa hlboké zápasy "
    "potvrdia pomalšie než 600 s a vypadnú z arbitráže",
    "trimDoxx zberača zošportizuje zoznam na športy 1/4/5/23 a trh 'Výsledok' – collect_all=true "
    "je nutný pre plnú ponuku; s trimovanou odpoveďou sa detail odmieta (chýba Event.SportID/LiveBetting)",
    "LIVE zápasy z GetOfferList (LiveBetting=Y) sa neexportujú; INFO.live=False",
)

# Hlavička zápasu (všetko okrem trhov): pri requeue staršieho detailu platí novšie pozorovanie, takže
# štart ani stav udalosti sa nesmú vrátiť dozadu. `max_age`/`complete`/`declared_markets` patria detailu.
HEAD = ("name", "sport_raw", "sport", "competition", "competition_id", "home", "away",
        "start", "live", "status", "score", "clock", "extra")


def _finite(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _merged_markets(base: Fixture, overlay: Fixture, after: float | None = None) -> tuple[Market, ...]:
    """Trhy `overlay` (novšie pozorovanie) prepíšu zhodné trhy `base`; zvyšok `base` ostáva.

    `after` obmedzí `overlay` na trhy potvrdené neskôr než `after` (novší zoznam obnovil len svoje
    trhy, zvyšok je z detailu). Odvodený trh (`<id>/double`) zdedený z `base` prevezme stav
    natívneho trhu z `overlay`, ale len suspendáciu/zatvorenie: prehľad nesie len hlavné trhy, takže
    OPEN natívneho trhu (sám len 1/X/2) nie je potvrdením výberov dvojtipu a nesmie ho znova otvoriť.
    Suspendovaný natívny trh sa v prehľade vráti bez kurzov, takže dvojtip sa z nich nedá rozdeliť a
    ostal by otvorený s pôvodnými kurzami. Ceny ani `confirmed_at` zdedeného trhu sa pritom nemenia –
    staré ceny sa nepotvrdzujú.
    """
    over = {m.id: m for m in overlay.markets
            if after is None or (m.confirmed_at if m.confirmed_at is not None
                                 else overlay.confirmed_at) > after}
    native_status = {m.id: m.status for m in over.values()}
    out = []
    for m in base.markets:
        if m.id in over:
            out.append(over.pop(m.id))
            continue
        status = native_status.get(m.id.partition("/")[0]) if "/" in m.id else None
        out.append(replace(m, status=status) if status is not None and status != OPEN else m)
    return tuple(out) + tuple(over.values())


class CaptureSource:
    """Rozhranie `cdp_source` (kontrakt): accept -> collect -> plan -> status."""

    info = INFO

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
        # fixture_id -> (captured_at, fixture, je_detail)
        self._fixtures: dict[str, tuple[float, Fixture, bool]] = {}
        self._menu: list[dict] = []
        self._declared: dict[str, int] = {}
        self._sports: Counter[str] = Counter()
        self._rejected: Counter[str] = Counter()
        self._accepted = 0
        self._last_accept: float | None = None
        self._last_error: str | None = None

    def accept(self, item: Mapping[str, Any]) -> str | None:
        """None = spotrebované; inak krátky stabilný kód zamietnutia (nikdy nevyniká)."""
        try:
            route = self._route(item)
            if route is None:
                return self._reject("unknown_url")
            kind, body = route
            if item.get("via"):
                return self._reject("unknown_via")
            at_raw = item.get("captured_at")
            if not _finite(at_raw) or at_raw <= 0:
                return self._reject("bad_capture_time")
            at = float(at_raw)
            if at > self._clock() + 300.0:
                return self._reject("bad_capture_time")
            if kind == "detail":
                if not isinstance(body, Mapping):
                    return self._reject("not_json")
                self._detail(body, at)
            elif kind == "overview":
                if not isinstance(body, Mapping):
                    return self._reject("not_json")
                self._overview(body, at)
            else:  # menu
                if not isinstance(body, (Mapping, list)):
                    return self._reject("not_json")
                self._menu_rows(body, at)
            self._accepted += 1
            # Requeued starší upload nesmie posunúť horizont prunovania dozadu.
            self._last_accept = at if self._last_accept is None else max(self._last_accept, at)
            return None
        except Exception as exc:  # noqa: BLE001 – zlá dávka nespadne
            return self._reject("parse_error", f"{type(exc).__name__}: {exc}"[:120])

    # ------------------------------------------------------------------ routing
    def _route(self, item: Mapping[str, Any]):
        """Routing podľa validovaného hostu + URL path + POST body (nie tvar data).

        List = /offer/GetOfferList + body bez eventId; Detail = /offer/GetOfferEventDetail
        + body.eventId; Menu = /offer/GetWholeMenu. Host musí byť presne doxxbet.sk alebo
        jeho poddoména (oddelené bodkou) – `evil-doxxbet.sk` alebo `doxxbet.sk.evil.com`
        sa nikdy nepríjme.
        """
        host = str(item.get("host") or "")
        if host != HOSTS[0] and not host.endswith("." + HOSTS[0]):
            return None
        url = str(item.get("url") or "")
        path = url.split("?", 1)[0].split("#", 1)[0]
        req_body = item.get("body") if isinstance(item.get("body"), Mapping) else {}
        if path.endswith("/offer/GetOfferList") and "eventId" not in req_body:
            return "overview", item.get("data")
        if path.endswith("/offer/GetOfferEventDetail") and "eventId" in req_body:
            return "detail", item.get("data")
        if path.endswith("/offer/GetWholeMenu"):
            return "menu", item.get("data")
        return None

    def _reject(self, code: str, error: str | None = None) -> str:
        self._rejected[code] += 1
        if error:
            self._last_error = error
        return code

    # ------------------------------------------------------------------ ingest
    def _menu_rows(self, payload, at: float) -> None:
        if isinstance(payload, Mapping):
            rows = [v for v in payload.values() if isinstance(v, Mapping) and "Typ" in v]
            if not rows:
                rows = [payload] if "Typ" in payload else []
        elif isinstance(payload, list):
            rows = [r for r in payload if isinstance(r, Mapping) and "Typ" in r]
        else:
            rows = []
        if rows:
            self._menu = rows

    def _overview(self, body: Mapping[str, Any], at: float) -> None:
        # mapping.overview() chce zoznam; LIVE riadky sa filtrujú (PREMATCH zdroj)
        fixtures = mapping.overview(dict(body), at, MAX_AGE, self._menu)
        self._merge(fixtures, at, is_detail=False)

    def _detail(self, body: Mapping[str, Any], at: float) -> None:
        fx = mapping.detail(dict(body), at, MAX_AGE, self._menu)
        if fx.live:
            return  # LIVE túto cestu neexportuje (INFO.live=False, zdroj prematch)
        self._merge([fx], at, is_detail=True)

    def _merge(self, fixtures: list[Fixture], at: float, is_detail: bool) -> None:
        for fx in fixtures:
            if fx.live:
                continue
            old = self._fixtures.get(fx.id)
            detail_at, seen = (at if is_detail else None), at
            if old is not None:
                old_at, old_fx, old_detail_at = old
                if is_detail:
                    # Detaily sa porovnávajú medzi sebou: novší zoznam, ktorý prišiel medzitým,
                    # nesmie zahodiť detail z requeue (inak trh, ktorý ním stávkovka prestala
                    # ponúkať, ostane exportovaný zo staršieho detailu).
                    if old_detail_at is not None and at <= old_detail_at:
                        continue
                    # Detail je autoritatívny pre množinu trhov; ceny, ktoré medzitým obnovil novší
                    # zoznam, ostávajú a `confirmed_at` starších trhov sa neposúva. Hlavičku (štart,
                    # stav, skóre) nesie novšie pozorovanie – starší detail ju nesmie vrátiť dozadu.
                    head = {name: getattr(old_fx, name) for name in HEAD} if at < old_at else {}
                    fx = replace(fx, markets=_merged_markets(fx, old_fx, after=at),
                                 confirmed_at=max(at, old_fx.confirmed_at),
                                 observed_at=max(at, old_fx.observed_at), **head)
                    seen = max(at, old_at)
                elif at > old_at and old_detail_at is not None:
                    # Prehľad nesie len hlavné trhy: nesmie odobrať trhy, ktoré potvrdil detail
                    # (inak každý cyklus zoznam/detail vyrobí ~80 `market_removed` +
                    # `market_new` na zápas; 25. 11. 2026 takto prišlo 149 520 odstránení za 7 h).
                    declared = old_fx.declared_markets if old_fx.declared_markets is not None \
                        else fx.declared_markets
                    fx = replace(fx, markets=_merged_markets(old_fx, fx), complete=old_fx.complete,
                                 declared_markets=declared)
                    detail_at = old_detail_at
                elif at <= old_at:
                    continue        # starší/rovnaký zoznam: pri rovnakom čase detail neprepisuje detail
            # `detail_at` = kedy naposledy prišiel DETAIL (None = zápas známy len zo zoznamu);
            # `seen` = najnovšie pozorovanie zápasu (requeue staršieho detailu ho nesmie vrátiť).
            self._fixtures[fx.id] = (seen, fx, detail_at)
            self._sports[fx.sport_raw] += 1
        # Deklarované z detail/zoznam: počet prehľadových zápasov ako horná hranica
        if not is_detail and fixtures:
            self._declared["fixtures"] = max(self._declared.get("fixtures", 0), len(fixtures))

    # ------------------------------------------------------------------ výstup
    def _prune(self) -> None:
        # Odrezanie podľa času posledného capture (nie hodín steny), tak ako v nike: zápas začatý
        # dávno pred najnovším capture zdroj už nedopĺňa; builder z chýbajúceho zápasu spraví `removed`.
        horizon = (self._last_accept or 0.0) - _PRUNE_AGE
        for fid in [fid for fid, (_at, fx, _d) in self._fixtures.items()
                    if fx.start is not None and fx.start < horizon]:
            del self._fixtures[fid]

    def collect(self) -> list[Batch]:
        self._prune()
        items = [Item.of(fx) for _at, fx, _ in self._fixtures.values()]
        # Detail zoznamy neprepíše nenovším; BatchBuilder porovná tokeny = celé fixture
        health = Health(bool(self._fixtures), "ok" if self._fixtures else "syncing",
                       () if self._fixtures else ("zatiaľ žiadna spotrebovaná odpoveď",), HEALTH_TTL)
        declared = dict(self._declared) or {"fixtures": len(self._fixtures)}
        coverage = Coverage(declared, {}, False, GAPS)
        return [self._builder.build(items, health, coverage)]

    def resync(self, source: str) -> None:
        if source == SOURCE:
            self._builder.reset()

    def plan(self, now: float, peers: Sequence[Any] = ()) -> dict[str, list]:
        """{wanted, hot} v tvare doxx.mjs `wanted()/hot()`: plan[kind]['doxxbet'].

        doxx.mjs `next()` berie horúce zápasy každých 15 s a prvých 15 hľadaných po 45 s,
        ďalších 45 po 4 min, ostatné po 6 min. Preto poradie wanted: najčerstvejšie
        a najbližšie štarty na vrchu; hot = prvých 60 podľa start (najbližší surebet kandidáti).
        Začaté zápasy sa neplánujú (štart pred `now`) – prematch zdroj pre ne nemá čo priniesť.
        Peers sa na poradie nemenia – poradie = čerstvosť/štart.
        """
        fixtures = sorted(
            (fx for _at, fx, _ in self._fixtures.values() if fx.start is None or fx.start >= now),
            key=lambda f: (f.start is None, f.start or 0.0, -f.confirmed_at))
        ordered = [f.id for f in fixtures]
        return {"wanted": ordered, "hot": ordered[:60]}

    def status(self) -> dict:
        return {"accepted": self._accepted, "rejected": dict(self._rejected),
                "last_accept_at": self._last_accept, "fixtures": len(self._fixtures),
                "markets": sum(len(fx.markets) for _a, fx, _ in self._fixtures.values()),
                "selections": sum(len(m.selections) for _a, fx, _ in self._fixtures.values() for m in fx.markets),
                "detail_fixtures": sum(1 for _a, _fx, d in self._fixtures.values() if d),
                "sports": {k: v for k, v in self._sports.most_common()},
                "last_error": self._last_error, "site": SITE, "source": SOURCE, "bookmaker": INFO.bookmaker}
