"""CDP zdroj pre Chance – prevod uploadov kolektora `tools/bet365-cdp/chance.mjs` na dávky `surebet-odds/1`.
Iba PREMATCH (zdroj `prematch`, INFO.live=False).

Chance.sk je druhý kanál rovnakej platformy ako Tipsport (rodina `Tipsport`): nadvázuje na
bajtovo identické odpovede (overené 25. 12. 2026 – VERIFICATION.md), preto parsovanie a klasifikáciu
významu zdieľa s balíkom `surebet.bookmakers.tipsport` cez `mapping.py`. Identita je vlastná
(`Chance`), nie TipsportSK: produkčný Tipsport zdroj zámerne odmieta cudzie originy
(`third_party_origin` – „Chance je len rodina, nie nezávislý svedok“); engine rodinu deduplikuje
(`_top_families`), takže Chance a TipsportSK sa nikdy nespária a čerstvé kurzy Chance držia
rodinný slot, keď zber Tipsportu nestíha.

Odovzdávky kolektora (item brány: `url`, `host`, `body`, `data`, `captured_at`, nepovinné `started_at`):
  zoznam  `POST https://www.chance.sk/rest/offer/v2/offer?limit=3000` – objavenie zápasov + čiastočné
          ceny (bunky `oppRows[].oppsTab[]`); trhy bez `eventStatId` ostanú bez významu do detailu
  detail  `GET  https://www.chance.sk/rest/offer/v3/matches/<id>?fromResults=false` – úplná štruktúra
          trhov zápasu; ID v ceste sa musí zhodovať s `match.id` v tele

Routing: podľa hostu (presne chance.sk alebo jeho poddoména) a URL path. `via` iné než prázdne je
odmietnutie `third_party_origin` – rovnaké natívne ID u inej značky nedokazuje rovnaké ceny ani
oprávnenie. Cloudflare challenge (`cf-mitigated: challenge`, pozorovaný intermitentne na detaile
25. 12. 2026) kolektor hlási ako blok (`/__surebet_blocked`) a zber stojí; challenge sa neobchádza.

Zlučovanie (dva druhy pozorovaní): detail je autoritatívny pre **množinu** trhov len s dôkazom
úplnosti (`complete=True`, GROUP_ALL – viď `mapping._complete_detail`); bez neho sa trhy len
dopĺňajú a nič nemaže. Zoznam je autoritatívny len pre **ceny** trhov, ktoré nesie – nikdy neodoberá
trhy detailu a neobnovuje `confirmed_at` trhom, ktoré nepriniesol. Hlavičku zápasu (štart, stav)
nesie novšie pozorovanie; oneskorený starší detail (requeue) ju nesmie vrátiť dozadu. Čas potvrdenia
je `started_at` (začiatok požiadavky – konzervatívnejší kotva), inak `captured_at`.
"""
from __future__ import annotations

import math
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any, Mapping
from urllib.parse import urlparse

from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import Batch, Coverage, Fixture, Health
from . import INFO, mapping

SITE = "chance"
HOSTS = ("chance.sk",)
SOURCE = "prematch"
# Kandidátsky TTL PREMATCH 300 s (zdieľaná politika čerstvosti, surebet/bookmakers/AGENTS.md §8);
# publikácia má vlastné prísnejšie limity v moste.
MAX_AGE = 300.0
HEALTH_TTL = 30.0            # dávky chodia priebežne; po tomto čase bez potvrdenia je zdroj v store stale
_PRUNE_AGE = 6 * 3600.0      # zápasy so štartom viac než 6 h pred posledným capture sa už nedopĺňajú
_PLAN_LEAD_SEC = 120.0       # plánovač obnovuje skôr, než kurz prekročí max_age (nie nová platnosť)

_LIST_PATH = "/rest/offer/v2/offer"
_DETAIL_MARK = "/rest/offer/v3/matches/"

# Každé známe obmedzenie zberu slovne (Coverage.gaps):
GAPS = (
    "CDP cesta: zoznam POST /rest/offer/v2/offer + detaily GET /rest/offer/v3/matches/<id> len pre "
    "zápasy z plánu brány; tempo a pokrytie detailov riadi kolektor chance.mjs a centrálny rozpočet "
    "(bookmakers.json), nie tento zdroj",
    "Cloudflare challenge (cf-mitigated: challenge) sa na chance.sk detaile objavuje intermitentne "
    "(merané 25. 12. 2026: ~5 z 8 pokusov naprieč čerstvými reláciami; zoznam nebol challenge-ovany); "
    "kolektor ho hlási ako blok a zber stojí – challenge sa neobchádza",
    "Trhy známe len zo zoznamu (bez detailu) nemajú eventStatId ani mená – ostanú bez významu "
    "(semantics=None + note) až do príchodu detailu",
    "Úplnosť detailu (complete=True) sa tvrdí len s dôkazom GROUP_ALL; detail s prázdnym layout boxom "
    "ju netvrdí – jeho trhy sa len dopĺňajú a odchod trhu z ponuky sa neaplikuje (staré kurzy "
    "expirujú cez max_age)",
    "LIVE sa touto cestou nezbiera (INFO.live=False); príznak inLive v zozname nie je dôkaz LIVE "
    "stavu (môže označovať budúci prenos) – ukladá sa len do extra",
    "v3 pohľady (POST /rest/offer/v3/offer) nie sú zatiaľ zachytené vo fixtures – cesta ich "
    "neprijíma (fail closed na neznáme path)",
)

# Hlavička zápasu (všetko okrem trhov): nesie ju novšie pozorovanie, starší requeue ju nesmie vrátiť.
HEAD = ("name", "sport_raw", "sport", "competition", "competition_id", "home", "away",
        "start", "live", "status", "score", "clock", "extra")


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _merged_markets(base: Fixture, overlay: Fixture, after: float | None = None) -> tuple:
    """Trhy `overlay` (novšie pozorovanie) prepíšu zhodné trhy `base`; zvyšok `base` ostáva aj s
    pôvodným `confirmed_at` (staré ceny sa nepotvrdzujú). `after` obmedzí overlay na trhy potvrdené
    neskôr než `after`."""
    over = {m.id: m for m in overlay.markets
            if after is None or (m.confirmed_at if m.confirmed_at is not None
                                 else overlay.confirmed_at) > after}
    out = []
    for m in base.markets:
        out.append(over.pop(m.id, m))
    return tuple(out) + tuple(over.values())


class CaptureSource:
    """Rozhranie `cdp_source` (kontrakt brány): accept -> collect -> plan -> status."""

    info = INFO

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
        # fixture_id -> [seen_at, fixture, detail_at, detail_complete]
        self._fixtures: dict[str, list] = {}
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
            kind, data, path_id = route
            if item.get("via"):
                return self._reject("third_party_origin")
            at = self._confirmed_at(item)
            if at is None:
                return self._reject("bad_capture_time")
            if not isinstance(data, Mapping):
                return self._reject("not_json")
            if kind == "detail":
                body_id = data.get("match", {}).get("id") if isinstance(data.get("match"), Mapping) else None
                if path_id is not None and str(body_id) != path_id:
                    return self._reject("id_mismatch")
                self._merge([mapping.detail(data, at, MAX_AGE)], at, is_detail=True)
            else:
                self._merge(mapping.overview(data, at, MAX_AGE), at, is_detail=False)
            self._accepted += 1
            self._last_accept = at if self._last_accept is None else max(self._last_accept, at)
            return None
        except Exception as exc:  # noqa: BLE001 – zlá dávka nespadne
            return self._reject("parse_error", f"{type(exc).__name__}: {exc}"[:120])

    # ------------------------------------------------------------------ routing a časy
    def _route(self, item: Mapping[str, Any]):
        """Host presne chance.sk alebo poddoména (bodkou oddelená) + URL path; inak None."""
        host = str(item.get("host") or "")
        if host != HOSTS[0] and not host.endswith("." + HOSTS[0]):
            return None
        url = str(item.get("url") or "")
        try:
            path = urlparse(url).path
        except ValueError:
            return None
        if path == _LIST_PATH:
            return "overview", item.get("data"), None
        if path.startswith(_DETAIL_MARK):
            rest = path[len(_DETAIL_MARK):].split("/", 1)[0]
            return ("detail", item.get("data"), rest) if rest else None
        return None

    def _confirmed_at(self, item: Mapping[str, Any]) -> float | None:
        """Kotva potvrdenia: `started_at` (začiatok požiadavky) má prednosť pred `captured_at`."""
        for key in ("started_at", "captured_at"):
            v = item.get(key)
            if _finite(v) and 0 < v < 1e15:
                at = float(v)
                at = at / 1000.0 if at > 1e11 else at
                if at <= self._clock() + 300.0:
                    return at
        return None

    def _reject(self, code: str, error: str | None = None) -> str:
        self._rejected[code] += 1
        if error:
            self._last_error = error
        return code

    # ------------------------------------------------------------------ zlučovanie
    def _merge(self, fixtures: list[Fixture], at: float, is_detail: bool) -> None:
        for fx in fixtures:
            if fx.live:
                continue                     # PREMATCH zdroj LIVE neexportuje (INFO.live=False)
            old = self._fixtures.get(fx.id)
            if old is None:
                self._fixtures[fx.id] = [at, fx, at if is_detail else None, bool(fx.complete) if is_detail else False]
                self._sports[fx.sport_raw] += 1
                continue
            seen_at, old_fx, detail_at, detail_complete = old
            if is_detail:
                if detail_at is not None and at <= detail_at:
                    continue                 # oneskorený/rovnaký detail (requeue) nič nemení
                if not fx.complete and at <= seen_at:
                    continue                 # neúplný detail starší než posledné videnie nič nemení
                if fx.complete:
                    # Autoritatívny rozsah: nový detail je základ; trhy potvrdené NEskôr než `at`
                    # (novší zoznam medzitým) majú prednosť v cene a neznáme novšie trhy ostávajú.
                    head = {n: getattr(old_fx, n) for n in HEAD} if at < seen_at else {}
                    new = replace(fx, markets=_merged_markets(fx, old_fx, after=at),
                                 confirmed_at=max(at, old_fx.confirmed_at),
                                 observed_at=max(at, old_fx.observed_at), **head)
                    self._fixtures[fx.id] = [max(at, seen_at), new, at, True]
                else:
                    # Detail bez dôkazu úplnosti sa len dopĺňa (at > seen_at): nič nemaže,
                    # hlavičku nesie novšie pozorovanie (tu detail).
                    new = replace(fx, markets=_merged_markets(old_fx, fx, after=seen_at),
                                 confirmed_at=max(at, old_fx.confirmed_at),
                                 observed_at=max(at, old_fx.observed_at))
                    self._fixtures[fx.id] = [at, new, at, False]
            else:
                if at <= seen_at:
                    continue                 # starší/rovnaký zoznam nič nemení
                # Zoznam nesie len čiastočné trhy: nesmie odobrať trhy detailu ani obnoviť ich confirmed_at.
                head = {n: getattr(fx, n) for n in HEAD}
                new = replace(old_fx, markets=_merged_markets(old_fx, fx, after=seen_at),
                             confirmed_at=max(at, old_fx.confirmed_at),
                             observed_at=max(at, old_fx.observed_at), **head)
                self._fixtures[fx.id] = [at, new, detail_at, detail_complete]
        if not is_detail and fixtures:
            self._declared["fixtures"] = max(self._declared.get("fixtures", 0), len(self._fixtures))

    # ------------------------------------------------------------------ výstup
    def _prune(self) -> None:
        horizon = (self._last_accept or 0.0) - _PRUNE_AGE
        for fid in [fid for fid, (seen, fx, _d, _c) in self._fixtures.items()
                    if fx.start is not None and fx.start < horizon]:
            del self._fixtures[fid]

    def collect(self) -> list[Batch]:
        self._prune()
        items = [Item.of(fx) for _seen, fx, _d, _c in self._fixtures.values()]
        health = Health(bool(self._fixtures), "ok" if self._fixtures else "syncing",
                        () if self._fixtures else ("zatiaľ žiadna spotrebovaná odpoveď",), HEALTH_TTL)
        declared = dict(self._declared) or {"fixtures": len(self._fixtures)}
        coverage = Coverage(declared, {}, False, GAPS)
        return [self._builder.build(items, health, coverage)]

    def resync(self, source: str) -> None:
        if source == SOURCE:
            self._builder.reset()

    def plan(self, now: float, peers: Sequence[Any] = ()) -> dict[str, list]:
        """{wanted, hot} pre kolektor: wanted = nerozbehnuté zápasy, ktorých najstaršie potvrdenie
        trhu dojde do exspirácie v horizonte `_PLAN_LEAD_SEC` (zoradené podľa štartu); hot = prvých
        60 podľa štartu (najbližší kandidáti surebetu). Začaté zápasy sa neplánujú."""
        due, upcoming = [], []
        for _seen, fx, _d, _c in self._fixtures.values():
            if fx.start is not None and fx.start < now:
                continue
            times = [m.confirmed_at for m in fx.markets if m.confirmed_at is not None]
            oldest = min(times) if times else fx.confirmed_at
            if oldest is not None and oldest + MAX_AGE <= now + _PLAN_LEAD_SEC:
                due.append(fx)
            upcoming.append(fx)
        key = lambda f: (f.start is None, f.start or 0.0, -f.confirmed_at)
        due.sort(key=key)
        upcoming.sort(key=key)
        return {"wanted": [f.id for f in due], "hot": [f.id for f in upcoming[:60]]}

    def status(self) -> dict:
        return {"accepted": self._accepted, "rejected": dict(self._rejected),
                "last_accept_at": self._last_accept, "fixtures": len(self._fixtures),
                "markets": sum(len(fx.markets) for _s, fx, _d, _c in self._fixtures.values()),
                "selections": sum(len(m.selections) for _s, fx, _d, _c in self._fixtures.values()
                                  for m in fx.markets),
                "detail_fixtures": sum(1 for _s, _f, d, _c in self._fixtures.values() if d is not None),
                "complete_details": sum(1 for _s, _f, _d, c in self._fixtures.values() if c),
                "sports": {k: v for k, v in self._sports.most_common()},
                "last_error": self._last_error, "site": SITE, "source": SOURCE,
                "bookmaker": INFO.bookmaker}
