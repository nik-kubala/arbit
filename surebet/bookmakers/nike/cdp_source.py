"""CDP zber Niké (prematch) na strane kolektora: preklad uploadov main.mjs do dávok kontraktu.

Zberač (tools/bet365-cdp/nike.mjs) posiela odpovede verejného NikeOne JSON (tie isté endpointy,
ako používa natívny klient v `prematch.py`):

- katalóg menu: `GET /api-gw/nikeone/v1/init-data/portal` (koreňové menu = športy; stránka si ho
  načítava sama, je to verejný endpoint) – deklarácia ponuky, z ktorej sa meria pokrytie,
- zoznam: `GET /api-gw/nikeone/v1/boxes/search/portal?...&menu=%2Ffutbal...` (riadok `trimNike`,
  pri `collect_all` surové telo vrátane `boxes`),
- detail: `GET /api-gw/nikeone/v1/boxes/extended/sport-event-id?sportEventId=<id>`.

Položka uploadu: `{"url", "host", "body", "data", "captured_at", "via"}`; `body` je pri GET
vždy `None`, nosičom je `data`. Strana zoznamu nesie v URL diagnostické značky `pass` (jeden
prechod katalógom), `page` (poradie strany v reťazci), `chains` (koľko reťazcov prechod má)
a na poslednej strane reťazca `end` (dôvod konca: `done`/`no-cursor`/`repeat`/`cap`). Bez `end`
je reťazec nedokončený a z prechodu sa nič neodstraňuje. Starší zberač značky neposiela –
potom sa diagnostika ani odstraňovanie nedeje.

Zoznam objaví zápas (bez sémantiky – čiastočný detail), detail ho zaplatí cenami so sémantikou
podľa dôkazov v `mapping.py`. `confirmed_at = captured_at` odpovede, `max_age = mapping.PRE_MAX_AGE`
(z natívnej vetvy, ten istý API povrch).
"""
from __future__ import annotations

import json
import math
import threading
import time
from collections import Counter
from typing import Any, Callable, Sequence
from urllib.parse import parse_qs, urlparse

from ...ingestion.adapter import BatchBuilder, Item
from ...ingestion.contract import Coverage, Fixture, Health
from . import INFO
from .mapping import PRE_MAX_AGE, prematch_fixture

SITE = "nike"
HOSTS = ("nike.sk",)
SOURCE = "prematch"

_DETAIL_SUFFIX = "boxes/extended/sport-event-id"
_LIST_SUFFIX = "boxes/search/portal"
_CATALOGUE_SUFFIX = "init-data/portal"
_SKIP_MARKERS = ("__surebet_blocked", "__surebet_state")
_PRUNE_AGE = 7 * 86400.0       # zápasy viac než 7 dní pred posledným capture zdroj nedopĺňa


def _newer(pid: str, current: str) -> bool | None:
    """`pass` je ms čas prechodu: True = novší, False = starší (requeue). None = nedá sa porovnať."""
    try:
        return int(pid) > int(current)
    except (TypeError, ValueError):
        return None


def _root_slug(menu: str | None) -> str:
    """Koreňový slug menu (mapovanie športov v `mapping.SPORTS` pozná len korene)."""
    if not menu:
        return ""
    return "/" + menu.strip("/").split("/")[0] if menu.strip("/") else ""


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlparse(url).query)


def _valid_price_payload(data: object) -> dict | None:
    """`data` položky ako dict alebo JSON text/bar; inak None (volajúci rozlíši dôvod)."""
    if isinstance(data, dict):
        return data
    if isinstance(data, (str, bytes)):
        try:
            parsed = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


class CaptureSource:
    """Preklad uploadov CDP zberača do kontraktu; vládne ho brána (jeden zámer vlákien)."""

    info = INFO

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
        self._listed: dict[str, dict[str, Any]] = {}     # eid -> {event, bets, slug, at, special_bets}
        self._details: dict[str, Fixture] = {}
        self._accepted = 0
        self._rejected: Counter[str] = Counter()
        self._last_accept_at: float | None = None
        self._last_error: str | None = None
        # Deklarácia ponuky z katalógu menu (init-data/portal): koreňový slug -> natívny sportId.
        self._declared: dict[str, str] = {}
        self._declared_at = 0.0
        # Diagnostika posledného prechodu katalógom: reťazce (menu × deň) a dôvod ich konca.
        self._pass: dict[str, Any] | None = None
        # Prvý export založí snímku; potom musí aj prázdny stav prejsť builderom, inak `removed` nepríde.
        self._exported = False

    # ------------------------------------------------------------------------ vstup
    def accept(self, item: dict) -> str | None:
        """None = spotrebované; str = stabilné odmietnutie. Nefunkčné vstupy nehází."""
        try:
            if not isinstance(item, dict):
                return self._reject("parse_error")
            url = str(item.get("url") or "")
            if any(mark in url for mark in _SKIP_MARKERS):
                return self._ok()
            path = urlparse(url).path
            is_detail, is_list = path.endswith(_DETAIL_SUFFIX), path.endswith(_LIST_SUFFIX)
            is_catalogue = path.endswith(_CATALOGUE_SUFFIX)
            if not (is_detail or is_list or is_catalogue):
                return self._reject("unknown_url")
            data = _valid_price_payload(item.get("data") if item.get("data") is not None
                                        else item.get("body"))
            if data is None:
                return self._reject("not_json")
            at = item.get("captured_at")
            if not (isinstance(at, (int, float)) and not isinstance(at, bool)
                    and math.isfinite(at) and at > 0):
                return self._reject("parse_error")
            at = float(at)
            if is_detail:
                return self._detail(url, data, at)
            return self._catalogue(data, at) if is_catalogue else self._list(url, data, at)
        except Exception as exc:                            # nikdy nehádzať na zlý vstup
            return self._reject("parse_error", f"{type(exc).__name__}: {exc}")

    def _ok(self, at: float | None = None) -> None:
        with self._lock:
            self._accepted += 1
            if at is not None:      # requeued starší upload nesmie posunúť horizont prunovania dozadu
                self._last_accept_at = at if self._last_accept_at is None else max(self._last_accept_at, at)
        return None

    def _reject(self, code: str, error: str | None = None) -> str:
        with self._lock:
            self._rejected[code] += 1
            self._last_error = error or code
        return code

    def _catalogue(self, data: dict, at: float) -> str | None:
        """init-data/portal = deklarácia ponuky: koreňové menu so svojím `sportId`.

        Sama o sebe nepotvrdzuje úplnosť (listy menu sa zbierajú zvlášť); dáva meno množine
        menu, proti ktorej sa meria, čo posledný prechod zozbieral. Staršie capture (requeue)
        deklaráciu neprepíše.
        """
        menu = data.get("menu")
        items = menu.get("items") if isinstance(menu, dict) else None
        if not isinstance(items, list):
            return self._reject("parse_error")
        declared: dict[str, str] = {}
        for node in items:                    # koreňové položky = športy (vetvy nižšie nesú ten istý sportId)
            if not isinstance(node, dict):
                continue
            slug, sid = node.get("slug"), node.get("sportId")
            if not isinstance(slug, str) or sid is None or isinstance(sid, bool):
                continue
            root = _root_slug(slug)
            if root != "/" + slug.strip("/"):  # hlbší slug nie je koreňové menu
                continue
            declared.setdefault(root, str(sid))
        if not declared:
            return self._reject("parse_error")
        with self._lock:
            if at >= self._declared_at:
                self._declared, self._declared_at = declared, at
        return self._ok(at)

    def _list(self, url: str, data: dict, at: float) -> str | None:
        events, bets = data.get("sportEvents"), data.get("bets")
        if not isinstance(events, list) or not isinstance(bets, list):
            return self._reject("parse_error")
        query = _query(url)
        slug = _root_slug(query.get("menu", [None])[0])
        valid = [e for e in events if isinstance(e, dict) and isinstance(e.get("sportEventId"), (str, int))
                 and not isinstance(e.get("sportEventId"), bool) and e.get("sportId") is not None]
        ids = {str(e["sportEventId"]) for e in valid}
        specials = {bid for box in data.get("boxes") or []
                    if isinstance(box, dict) and box.get("special") is True
                    for bid in box.get("betIds") or [] if isinstance(bid, str)}
        grouped: dict[str, list[dict]] = {eid: [] for eid in ids}
        for b in bets:
            if (isinstance(b, dict) and isinstance(b.get("betId"), str) and b.get("marketId") is not None
                    and isinstance(b.get("selectionGrid"), list) and str(b.get("sportEventId")) in ids):
                grouped[str(b["sportEventId"])].append(b)
        with self._lock:
            for e in valid:
                eid = str(e["sportEventId"])
                old = self._listed.get(eid)
                if old is not None and old["at"] > at:
                    continue  # requeued starší capture nesmie prepísať čerstvejšie ceny
                page_bets = grouped.get(eid, [])
                self._listed[eid] = {"event": e, "bets": page_bets, "slug": slug, "at": at,
                                     "special_bets": frozenset(b["betId"] for b in page_bets
                                                               if b["betId"] in specials)}
        self._page(query, slug, at, ids)
        return self._ok(at)

    def _page(self, query: dict[str, list[str]], slug: str, at: float, ids: set[str]) -> None:
        """Diagnostika strany zoznamu: prechod (`pass`), reťazec (menu × deň) a dôvod jeho konca.

        Bez `pass` (starší zberač, rozšírenie) sa nič nesleduje a nič sa neodstraňuje. Prechod
        s iným počtom reťazcov, než koľko ich prišlo, alebo s reťazcom bez `end`, je neúplný.
        """
        pid = (query.get("pass") or [""])[0]
        if not pid:
            return
        try:
            total, page = int((query.get("chains") or [""])[0]), int((query.get("page") or ["0"])[0])
        except (TypeError, ValueError):
            return
        if total <= 0 or page < 0:
            return
        end = (query.get("end") or [None])[0] or None
        day = (query.get("date") or [None])[0]
        with self._lock:
            current = self._pass
            if current is None or current["id"] != pid:
                if current is not None and _newer(pid, current["id"]) is False:
                    return      # requeue strany staršieho prechodu nesmie prepísať novší
                current = self._pass = {"id": pid, "start": at, "total": total, "chains": {},
                                        "menus": Counter(), "seen": set(), "ends": Counter(), "broken": False}
            if total != current["total"]:
                current["broken"] = True        # ten istý prechod s iným počtom reťazcov = neúplný
            chain = current["chains"].setdefault((slug, day), {"pages": 0, "end": None})
            chain["pages"] += 1
            if end is not None:
                chain["end"] = end
                current["ends"][end] += 1
            current["menus"][slug] += 1
            current["seen"] |= ids
            current["start"] = min(current["start"], at)

    def _detail(self, url: str, data: dict, at: float) -> str | None:
        events, bets = data.get("sportEvents"), data.get("bets")
        if not isinstance(events, list) or not isinstance(bets, list):
            return self._reject("parse_error")
        wanted = _query(url).get("sportEventId", [None])[0]
        matching = [e for e in events if isinstance(e, dict)
                    and str(e.get("sportEventId")) == str(wanted)]
        if wanted is None or len(matching) != 1:
            return self._reject("parse_error")
        event = matching[0]
        eid = str(event["sportEventId"])
        if event.get("sportId") is None:
            return self._reject("parse_error")
        if any(not isinstance(b, dict) or str(b.get("sportEventId")) != eid for b in bets):
            return self._reject("parse_error")
        with self._lock:
            listed = self._listed.get(eid) or {}
            count = event.get("betCount")
            complete = (isinstance(count, int) and not isinstance(count, bool)
                        and count == len(bets) and event.get("isLive") is not True)
            previous = self._details.get(eid)
            # starší capture (requeue) nesmie prepísať čerstvejšie ceny; _ok mimo zámku (nie je reentrantný)
            if previous is None or previous.confirmed_at <= at:
                self._details[eid] = prematch_fixture(
                    event, bets, at, listed.get("slug") or "", complete=bool(complete),
                    special_bets=listed.get("special_bets", frozenset()), transport="CDP:detail")
        return self._ok(at)

    # ------------------------------------------------------------------------ výstup
    def _fixture(self, eid: str) -> Fixture:
        detail = self._details.get(eid)
        if detail is not None:
            return detail
        listed = self._listed[eid]
        return prematch_fixture(listed["event"], listed["bets"], listed["at"], listed["slug"],
                                complete=False, special_bets=listed["special_bets"],
                                transport="CDP:list")

    def _prune(self) -> None:
        # Odrezanie podľa času posledného capture (nie hodín steny): záznamy s historickým
        # začiatkom prežijú, lebo aj capture je historický; živé staré zápasy padnú samé.
        horizon = (self._last_accept_at or 0.0) - _PRUNE_AGE
        for eid in set(self._listed) | set(self._details):
            started = self._start_of(eid)
            if started is not None and started < horizon:
                self._listed.pop(eid, None)
                self._details.pop(eid, None)

    def _start_of(self, eid: str) -> float | None:
        detail = self._details.get(eid)
        if detail is not None:
            return detail.start
        listed = self._listed.get(eid)
        if listed is None:
            return None
        return prematch_fixture(listed["event"], [], listed["at"], listed["slug"]).start

    def _swept(self) -> dict[str, float]:
        """Menu, ktorých sa posledný prechod katalógom dotkol a prešiel ich celé a bez chýb."""
        p = self._pass
        if not p or p["broken"] or len(p["chains"]) != p["total"]:
            return {}
        if any(chain["end"] != "done" for chain in p["chains"].values()):
            return {}
        return {slug: p["start"] for slug in p["menus"]}

    def _settle(self) -> None:
        """Zápas, ktorý v úplne prejdenom okne (menu × dni) posledného prechodu nebol, zdroj v ňom neponúka.

        Mazanie je fail closed: neúplný prechod (chýbajúci/chybový koniec, iný počet reťazcov,
        menu bez reťazca) nemení nič. Čerstvý detail z toho istého prechodu znamená, že zápas
        existuje (len nebol v tejto strane) – taký sa tiež nemazaže.
        """
        swept = self._swept()
        if not swept:
            return
        seen = self._pass["seen"]
        for eid, listed in list(self._listed.items()):
            start = swept.get(listed["slug"])
            if start is None or listed["at"] >= start or eid in seen:
                continue
            detail = self._details.get(eid)
            if detail is not None and detail.confirmed_at >= start:
                continue
            del self._listed[eid]
            self._details.pop(eid, None)

    def _gaps(self) -> tuple[str, ...]:
        """Pokrytie katalógu: čo stránka deklaruje, čo prechod zozbieral a kde nedobehol."""
        p = self._pass or {}
        chains = p.get("chains") or {}
        gaps = []
        collected = set(p.get("menus") or {})
        missing = sorted(set(self._declared) - collected)
        if missing:
            gaps.append("menu z katalógu (init-data) nebolo v poslednom prechode – zoznamy sa otáčajú: "
                        + ", ".join(missing[:8]) + (f" (+{len(missing) - 8})" if len(missing) > 8 else ""))
        if not self._declared:
            gaps.append("katalóg menu nie je potvrdený (init-data/portal neprišlo) – "
                        "zberač ide podľa záložného zoznamu, ponuka mimo neho sa nezbiera")
        broken = sorted(f"{slug} {day or ''}".strip() + f": {chain['end'] or 'prerušené (chyba/blok)'}"
                        for (slug, day), chain in chains.items() if chain["end"] != "done")
        if broken:
            gaps.append("reťazec zoznamu nedobehol celý (z neho sa neodstraňuje): " + "; ".join(broken[:6])
                        + (f" (+{len(broken) - 6})" if len(broken) > 6 else ""))
        if p.get("total") and len(chains) < p["total"]:
            gaps.append(f"prechod katalógom je neúplný: {len(chains)} z {p['total']} reťazcov")
        gaps.append("úplnosť katalógu nie je overená: koniec jednej search strany nepoznáme, "
                    "preto je complete=False")
        gaps.append("LIVE sa nezameriava (INFO.live=False)")
        return tuple(gaps)

    def collect(self) -> list:
        with self._lock:
            now = self._clock()
            self._prune()
            self._settle()
            fixtures = {eid: self._fixture(eid) for eid in set(self._listed) | set(self._details)}
            if not fixtures and not self._exported:
                return []
            pending = sum(
                1 for eid in set(self._listed) | set(self._details)
                if (self._details.get(eid) is None
                    or self._details[eid].confirmed_at <= now - PRE_MAX_AGE))
            declared_markets = 0
            for listed in self._listed.values():
                count = listed["event"].get("betCount")
                if isinstance(count, int) and not isinstance(count, bool):
                    declared_markets += count
            declared = {"sports": len({str(v["event"].get("sportId")) for v in self._listed.values()
                                       if v["event"].get("sportId") is not None}),
                        "competitions": len({str(v["event"].get("tournamentId"))
                                             for v in self._listed.values()
                                             if v["event"].get("tournamentId") is not None}),
                        "fixtures": len(set(self._listed) | set(self._details)),
                        "markets": declared_markets}
            coverage = Coverage(declared, {"fixtures": pending}, False, self._gaps())
            items = [Item(eid, fx, fx.confirmed_at, lambda fx=fx: fx) for eid, fx in fixtures.items()]
            batch = self._builder.build(items, Health(True, "ok", (), 60.0), coverage)
            self._exported = True
            return [batch]

    def resync(self, source: str) -> None:
        with self._lock:
            if source == SOURCE:
                self._builder.reset()          # `_exported` ostáva: prázdny stav po resync musí vyčistiť store

    def plan(self, now: float, peers: Sequence[Fixture]) -> dict[str, list]:
        """Všetky známe zápasy bez čerstvého detailu, najskôr začínajúce (tvar číta nike.mjs)."""
        with self._lock:
            wanted = []
            for eid in set(self._listed) | set(self._details):
                detail = self._details.get(eid)
                if detail is not None and detail.confirmed_at > now - PRE_MAX_AGE:
                    continue
                started = self._start_of(eid)
                wanted.append(((0, started) if started is not None else (1, math.inf), eid))
            wanted.sort()
            return {"wanted": [eid for _, eid in wanted]}

    def status(self) -> dict:
        with self._lock:
            fixtures = [self._fixture(eid) for eid in set(self._listed) | set(self._details)]
            sports: Counter[str] = Counter(fx.sport_raw for fx in fixtures)
            p = self._pass or {}
            chains = p.get("chains") or {}
            return {"accepted": self._accepted, "rejected": dict(self._rejected),
                    "last_accept_at": self._last_accept_at, "last_error": self._last_error,
                    "fixtures": len(fixtures), "markets": sum(len(fx.markets) for fx in fixtures),
                    "selections": sum(len(m.selections) for fx in fixtures for m in fx.markets),
                    "sports": dict(sports), "listed": len(self._listed),
                    "detailed": len(self._details),
                    # katalóg: deklarované menu vs. menu posledného prechodu, strany a dôvody konca reťazcov
                    "menus_declared": len(self._declared), "menus_listed": len(p.get("menus") or {}),
                    "pass": p.get("id"), "chains": len(chains), "chains_declared": p.get("total", 0),
                    "pages": dict(p.get("menus") or {}), "ends": dict(p.get("ends") or {}),
                    "chains_open": sum(1 for chain in chains.values() if chain["end"] is None),
                    "swept": sorted(self._swept())}
