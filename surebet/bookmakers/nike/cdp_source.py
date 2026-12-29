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
prechod katalógom), `pass_started_at` (čas štartu prechodu pred prvou odpoveďou), `page` (poradie
strany v reťazci), `chains` (koľko reťazcov prechod má)
a na poslednej strane reťazca `end` (dôvod konca: `done`/`no-cursor`/`repeat`/`cap`). Bez `end`
je reťazec nedokončený a z prechodu sa nič neodstraňuje. Reťazec je prejdený celý len vtedy, keď
prišli strany `0…posledná` bez diery: stratená strana (fronta, 413) inak vyzerala ako prejdené menu
a zápas z nej sa odstránil, hoci ho stávkovka stále ponúka. Starší zberač značky neposiela –
potom sa diagnostika ani odstraňovanie nedeje.

Zoznam objaví zápas (bez sémantiky – čiastočný detail), detail ho zaplatí cenami so sémantikou
podľa dôkazov v `mapping.py`. `confirmed_at = captured_at` odpovede, `max_age = mapping.PRE_MAX_AGE`
(z natívnej vetvy, ten istý API povrch).
Nezmenený obsah posiela iba `confirmed` a `market_confirmed`. V store tak `observed_at` ostáva
časom prijatia obsahu, nie časom posledného potvrdenia. Zmena transportu alebo `extra` je obsah.
"""
from __future__ import annotations

import json
import math
import threading
import time
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, fields, replace
from operator import attrgetter
from typing import Any, Callable, Sequence
from urllib.parse import parse_qs, urlparse

from ...bookmaker_config import load_bookmaker_config
from ...ingestion.adapter import BatchBuilder, Item, market_times, same_selection_metadata
from ...ingestion.contract import CLOSED, INTERVAL, SUSPENDED, Coverage, Fixture, Health, Market
from ...ingestion.freshness import DEFAULT_PREMATCH_POLICY, PrematchFreshnessPolicy
from ...ingestion.semantics import engine_market
from . import INFO
from .mapping import (ESPORT_GAMES, PRE_MAX_AGE, NativeLimits, _event_url, effective_max_age, is_srl_event,
                      market_review_evidence, merge_catalogue, merge_detail, merge_incomplete, merge_markets,
                      prematch_fixture, retain_limits, same_matchup, well_formed)

SITE = "nike"
HOSTS = ("nike.sk",)
SOURCE = "prematch"
# Epizodická kolekcia: každá položka (kurzy aj markery) musí niesť generáciu grantu udeleného bránou
# cez CAS registráciu; stale/legacy príchod z mŕtvej epizódy sa odmietne bez jediného vedľajšieho efektu.
REQUIRES_GENERATION = True
GENERATION_FENCED_MARKERS = True

_DETAIL_SUFFIX = "boxes/extended/sport-event-id"
_LIST_SUFFIX = "boxes/search/portal"
_CATALOGUE_SUFFIX = "init-data/portal"
_SKIP_MARKERS = ("__surebet_blocked", "__surebet_state")
_PRUNE_AGE = 7 * 86400.0          # zápasy viac než 7 dní pred posledným capture zdroj nedopĺňa
_TARGET_AGE = PRE_MAX_AGE / 2.0   # legacy cieľ plánovania (polovica 120 s)
_REFRESH_LEAD = 15.0              # pred skutočným vypršaním, nie nová platnosť kurzu
_START_MARGIN = 2.0               # zápas, ktorý začne skôr, kurz nestihne byť použiteľný
_SINGLE_MARKET_VERIFY_SEC = 900.0 # periodická kontrola 1-trhového zápasu (15 min)
_REVIEW_REFRESH_SEC = 30.0        # strop prepočtu market_review_evidence pri opakovaných status dopytoch

def _newer(pid: str, current: str) -> bool | None:
    """`pass` je ms čas prechodu: True = novší, False = starší (requeue). None = nedá sa porovnať."""
    try:
        return int(pid) > int(current)
    except (TypeError, ValueError):
        return None


def _pages_complete(chain: dict) -> bool:
    """Strany reťazca 0…posledná bez diery. Množina indexov: opakovaná strana dieru nezakryje."""
    return chain["last"] is not None and len(chain["pages"]) == chain["last"] + 1 \
        and max(chain["pages"], default=-1) == chain["last"]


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


# Dataclass rovnosť ignoruje extra (napr. min_multiple), ale porovnáva oba lokálne časy.
_header = attrgetter(*(f.name for f in fields(Fixture) if f.name not in {"observed_at", "confirmed_at", "markets"}))
_market = attrgetter(*(f.name for f in fields(Market) if f.name not in {"observed_at", "confirmed_at"}))


def _same_content(a: Fixture, b: Fixture) -> bool:
    if _header(a) != _header(b) or len(a.markets) != len(b.markets):
        return False
    for old, new in zip(a.markets, b.markets):
        if old is new:
            continue
        if (old.confirmed_at is None) != (new.confirmed_at is None) or _market(old) != _market(new):
            return False
        if any(not same_selection_metadata(x, y) for x, y in zip(old.selections, new.selections)):
            return False
    return True


@dataclass(slots=True)
class _Listing:
    fixture: Fixture
    slug: str
    special_bets: frozenset[str]
    day: str | None
    closed_at: float = 0.0
    limits: NativeLimits | None = None


@dataclass(slots=True)
class _Detail:
    fixture: Fixture
    complete_at: float
    schedule_pending: bool = False
    closed_at: float = 0.0
    missing_at: float = 0.0
    limits: NativeLimits | None = None
    pending_at: float = 0.0
    _schedule: tuple[Fixture, float | None, list[float]] | None = None

    def timing(self) -> tuple[float | None, list[float]]:
        """Vek detailu a expirácia použiteľných kľúčov; vypočítať raz na natívnu zmenu."""
        fx = self.fixture
        if self._schedule is None or self._schedule[0] is not fx:
            oldest = math.inf
            expires: dict[str, float] = {}
            for m in fx.markets:
                if m.transport == "CDP:list" and "detail_confirmed_at" not in m.extra:
                    continue
                stamp = m.confirmed_at or fx.confirmed_at
                oldest = min(oldest, m.extra.get("detail_confirmed_at") or stamp)
                if m.semantics is None or not fx.home or not fx.away:
                    continue
                key, _ = engine_market(fx.sport, m.semantics)
                if not key:
                    continue
                deadline = stamp + (m.max_age or fx.max_age)
                if key not in expires:
                    expires[key] = deadline
                elif m.semantics.family in INTERVAL:
                    expires[key] = max(expires[key], deadline)
                else:
                    expires[key] = -math.inf   # zhodný neintervalový kľúč sa v moste nevydá
            self._schedule = (fx, None if oldest == math.inf else oldest,
                              sorted(t for t in expires.values() if t != -math.inf))
        return self._schedule[1], self._schedule[2]

    def mark_special(self, specials: frozenset[str]) -> None:
        """Promo box (`boxes[].special`) je prezentácia, nie variant trhu: `mapping` ho nezapisuje do
        `extra["special"]`, takže sémantika ani ceny sa nemenia – zapíše sa len pôvod trhu."""
        self.fixture = replace(self.fixture, markets=tuple(
            replace(m, extra={**m.extra, "promo_box": True}) if m.extra["bet_id"] in specials else m
            for m in self.fixture.markets))


def _with_conflict(fixture: Fixture, other: Fixture) -> Fixture:
    # Bez nezávislej opravy ostáva rozpor blokujúci po celý život natívneho záznamu.
    other_sport = other.sport or (fixture.sport if other.sport_raw == fixture.sport_raw else None)
    refs = tuple(sorted((set(fixture.identity_extra_refs) | set(other.identity_extra_refs)
                         | {(other_sport or "", ns, rid) for ns, rid in other.refs.items()})
                        - {(fixture.sport or "", ns, rid) for ns, rid in fixture.refs.items()}))
    headers = set(fixture.identity_extra_headers) | set(other.identity_extra_headers)
    header = (other_sport, other.start, other.home, other.away, other.competition)
    current = (fixture.sport, fixture.start, fixture.home, fixture.away, fixture.competition)
    if header != current and all(v is not None for v in header):
        headers.add(header)
    headers.discard(current)
    return replace(fixture, identity_conflict=True, identity_extra_refs=refs,
                   identity_extra_headers=tuple(headers))


def _schedule_differs(a: Fixture, b: Fixture) -> bool:
    return a.status != b.status or (a.start is not None and b.start is not None and a.start != b.start)


def _same_schedule_identity(a: Fixture, b: Fixture) -> bool:
    return bool(a.sport_raw == b.sport_raw and a.home and a.away and same_matchup(a, b)
                and (a.home, a.away) == (b.home, b.away)
                and ((a.competition_id and a.competition_id == b.competition_id)
                     or (a.refs and set(a.refs.values()) == set(b.refs.values()))))


def _contradicts(a: Fixture, b: Fixture) -> bool:
    return (a.identity_conflict or b.identity_conflict
            or any(x and y and x != y for x, y in (
                (a.sport_raw, b.sport_raw), (a.sport, b.sport),
                (a.home, b.home), (a.away, b.away), (a.competition_id, b.competition_id)))
            or bool(a.refs and b.refs and set(a.refs.values()) != set(b.refs.values()))
            or (_schedule_differs(a, b) and a.confirmed_at == b.confirmed_at))


def _same_limit_event(a: Fixture, b: Fixture) -> bool:
    """Zákaz čaká pod svojím štartom aj bez spoločného ID súťaže či referencie.

    Prijatie cien a uvoľnenie zákazu naďalej vyžadujú overenie zmeny termínu.
    """
    if a.id != b.id or a.status != b.status or _contradicts(a, b):
        return False
    return not _schedule_differs(a, b) or bool(
        a.sport_raw == b.sport_raw and a.home and a.away and (a.home, a.away) == (b.home, b.away))


def _with_header(detail: Fixture, header: Fixture) -> Fixture:
    """Katalóg dopĺňa identitu len pri zhodnej natívnej hlavičke; nepotvrdzuje ceny."""
    if _contradicts(detail, header):
        return _with_conflict(detail, header)
    if _schedule_differs(detail, header) and not _same_schedule_identity(detail, header):
        return detail
    comp = detail.competition_id or header.competition_id
    # Pomenovaný upstream je silnejší než samotné statisticsId; číslo už musí byť zhodné.
    refs = detail.refs if "nike-betradar" in detail.refs else header.refs or detail.refs
    ids = tuple(sorted(set(detail.extra["unassigned_participant_ids"])
                       | set(header.extra["unassigned_participant_ids"])))
    if (comp, refs, ids) == (detail.competition_id, detail.refs, detail.extra["unassigned_participant_ids"]):
        return detail
    return replace(detail, competition_id=comp, refs=refs,
                   extra={**detail.extra, "unassigned_participant_ids": ids})

def _merge_listing(fixture: Fixture, page: Fixture, complete_at: float) -> tuple[Fixture, int, int]:
    """Stránka zoznamu vedľa detailu: doplní šport zo slugu, nové trhy a cenu/dostupnosť zhodných trhov.

    Dokázanú rolu ani význam trhu nemení – neoverený názov zo zoznamu nesmie prepísať to, čo detail
    dokázal; obnovený trh si nesie `detail_confirmed_at`, takže plán sa riadi vekom detailu. Po ďalšom
    úplnom detaile rozhoduje jeho zoznam trhov. Vracia `(fixture, potvrdené_trhy, potvrdené_klasifikované)`.
    """
    if not same_matchup(fixture, page):
        return fixture, 0, 0
    slug = fixture.extra.get("sports_slug") or page.extra.get("sports_slug") or ""
    reconf = reconf_eligible = 0
    if page.confirmed_at > complete_at:
        before = {m.id: m.confirmed_at or 0.0 for m in fixture.markets}
        markets = merge_catalogue(fixture.markets, page.markets)
        for m in markets:
            prev_at = before.get(m.id)
            if prev_at is not None and (m.confirmed_at or 0.0) > prev_at:
                reconf += 1
                if m.semantics is not None:
                    reconf_eligible += 1
    else:
        markets = fixture.markets
    extra = {**fixture.extra, "sports_slug": slug}
    if slug in ESPORT_GAMES:
        extra["esport_game"] = ESPORT_GAMES[slug]
    return replace(fixture, markets=markets,
                   sport=fixture.sport or page.sport,
                   start=fixture.start if fixture.start is not None else page.start,
                   competition=fixture.competition or page.competition,
                   competition_id=fixture.competition_id or page.competition_id,
                   url=_event_url(slug) if slug else fixture.url,
                   extra=extra), reconf, reconf_eligible


class CaptureSource:
    """Preklad uploadov CDP zberača do kontraktu; vládne ho brána (jeden zámer vlákien)."""

    info = INFO

    def __init__(self, clock: Callable[[], float] = time.time,
                 freshness_policy: PrematchFreshnessPolicy | None = None) -> None:
        self._clock = clock
        if freshness_policy is None:
            cfg = load_bookmaker_config().get(SITE)
            freshness_policy = cfg.freshness if cfg is not None else DEFAULT_PREMATCH_POLICY
        self._freshness = freshness_policy
        self._lock = threading.Lock()
        self._builder = BatchBuilder(INFO.bookmaker, SOURCE, clock)
        self._items: dict[str, tuple[Fixture, Item]] = {}
        self._listed: dict[str, _Listing] = {}
        self._details: dict[str, _Detail] = {}
        self._accepted = 0
        self._rejected: Counter[str] = Counter()
        self._parse_error_counts: Counter[str] = Counter()
        self._last_accept_at: float | None = None
        self._last_error: str | None = None
        # Deklarácia ponuky z katalógu menu (init-data/portal): koreňový slug -> natívny sportId.
        self._declared: dict[str, str] = {}
        self._declared_at = 0.0
        # Diagnostika posledného prechodu katalógom: reťazce (menu × deň alebo bez-date) a dôvod ich konca.
        self._pass: dict[str, Any] | None = None
        # Prvý export založí snímku; potom musí aj prázdny stav prejsť builderom, inak `removed` nepríde.
        self._exported = False
        # Wave 1 telemetria a ochrany: SRL vylúčenie, neúplné detaily, prehľadové potvrdenia, 1-trhové úspory.
        self._filtered_srl_ids: set[str] = set()
        self._filtered_srl_seen = 0
        self._incomplete_attempts: dict[str, tuple[int, float]] = {}
        self._overview_reconfirmed = 0
        self._overview_reconfirmed_eligible = 0
        self._single_market_skipped = 0
        self._mutations = 0
        self._review_cache: tuple[int, float, list] | None = None
        self._fx_cache: dict[str, tuple[Fixture | None, float, float, float, bool, Fixture | None, float, Fixture]] = {}
        self._last_prune_key: tuple[int, float | None] | None = None
        self._last_settle_mut = -1
        self._last_collect_meta: tuple[int, dict[str, int], tuple[str, ...]] | None = None

    def _ttl(self) -> float:
        return effective_max_age(self._freshness)

    def _target_for(self, start: float | None, now: float, *, matched: bool = True) -> float:
        if self._freshness.mode == "unified_300s":
            return self._freshness.refresh_target_for(start, now, matched=matched)
        return self._ttl() / 2.0
    # ------------------------------------------------------------------------ vstup
    def accept(self, item: dict) -> str | None:
        """None = spotrebované; str = stabilné odmietnutie. Nefunkčné vstupy nehází."""
        operation = "upload"
        try:
            if not isinstance(item, dict):
                return self._reject("parse_error", parse_key="upload.invalid_item")
            url = str(item.get("url") or "")
            if any(mark in url for mark in _SKIP_MARKERS):
                return self._ok()
            path = urlparse(url).path
            if path.endswith(_DETAIL_SUFFIX):
                operation = "detail"
            elif path.endswith(_LIST_SUFFIX):
                operation = "list"
            elif path.endswith(_CATALOGUE_SUFFIX):
                operation = "catalogue"
            else:
                return self._reject("unknown_url")
            data = _valid_price_payload(item.get("data") if item.get("data") is not None
                                        else item.get("body"))
            if data is None:
                return self._reject("not_json")
            at = item.get("captured_at")
            if not (isinstance(at, (int, float)) and not isinstance(at, bool)
                    and math.isfinite(at) and at > 0):
                return self._reject("parse_error", parse_key=f"{operation}.invalid_captured_at")
            at = float(at)
            if operation == "detail":
                return self._detail(url, data, at)
            return self._catalogue(data, at) if operation == "catalogue" else self._list(url, data, at)
        except Exception:                                   # nikdy nehádzať na zlý vstup
            return self._reject("parse_error", parse_key=f"{operation}.exception")

    def _ok(self, at: float | None = None) -> None:
        with self._lock:
            self._accepted += 1
            if at is not None:      # requeued starší upload nesmie posunúť horizont prunovania dozadu
                self._last_accept_at = at if self._last_accept_at is None else max(self._last_accept_at, at)
        return None

    def _reject(self, code: str, *, parse_key: str | None = None) -> str:
        """Rozpis jedného odmietnutia: iba pevné kódy, nikdy vstup ani výnimka."""
        with self._lock:
            self._rejected[code] += 1
            self._last_error = code
            if parse_key is not None:
                self._parse_error_counts[parse_key] += 1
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
            return self._reject("parse_error", parse_key="catalogue.invalid_menu_items")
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
            return self._reject("parse_error", parse_key="catalogue.no_root_menu")
        with self._lock:
            if at >= self._declared_at:
                self._declared, self._declared_at = declared, at
                self._mutations += 1
        return self._ok(at)

    def _list(self, url: str, data: dict, at: float) -> str | None:
        events, bets = data.get("sportEvents"), data.get("bets")
        if not isinstance(events, list):
            return self._reject("parse_error", parse_key="list.invalid_events")
        if not isinstance(bets, list):
            return self._reject("parse_error", parse_key="list.invalid_bets")
        query = _query(url)
        raw_menus = query.get("menu") or []
        slugs = tuple(dict.fromkeys(_root_slug(m) for m in raw_menus if _root_slug(m)))
        slug = slugs[0] if len(slugs) == 1 else ""
        exact_roots = bool(raw_menus) and all(m == _root_slug(m) for m in raw_menus if m)
        day_param = (query.get("date") or [None])[0]
        no_date_scope = (query.get("scope") or [None])[0] == "all"
        if exact_roots and day_param:
            day: str | None = day_param
        elif exact_roots and no_date_scope and not day_param:
            day = ""
        else:
            day = None
        valid = [e for e in events if isinstance(e, dict) and isinstance(e.get("sportEventId"), (str, int))
                 and not isinstance(e.get("sportEventId"), bool) and str(e["sportEventId"]).strip()
                 and isinstance(e.get("sportId"), (str, int)) and not isinstance(e.get("sportId"), bool)
                 and str(e["sportId"]).strip()]
        ids = {str(e["sportEventId"]).strip() for e in valid}
        boxes = data.get("boxes")
        specials = {bid for box in (boxes if isinstance(boxes, list) else ())
                    if isinstance(box, dict) and box.get("special") is True and isinstance(box.get("betIds"), list)
                    for bid in box["betIds"] if isinstance(bid, str)}
        grouped: dict[str, list[dict]] = {eid: [] for eid in ids}
        for b in bets:
            if (isinstance(b, dict) and isinstance(b.get("betId"), str) and b["betId"].strip()
                    and b.get("marketId") is not None and not isinstance(b.get("marketId"), (bool, list, dict))
                    and isinstance(b.get("selectionGrid"), list) and str(b.get("sportEventId")).strip() in ids):
                grouped[str(b["sportEventId"]).strip()].append(b)
        with self._lock:
            # Pri multi-menu odpovedi priradí udalosť k jej skutočnému koreňovému slugu podľa sportId z katalógu.
            sid_to_slug: dict[str, str] = {}
            if len(slugs) > 1:
                counts: Counter[str] = Counter()
                for k, v in self._declared.items():
                    if k in slugs:
                        counts[v] += 1
                for k, v in self._declared.items():
                    if k in slugs and counts[v] == 1:
                        sid_to_slug[v] = k
            updates = {}
            srl_seen_ids: set[str] = set()
            for e in valid:
                eid = str(e["sportEventId"])
                if is_srl_event(e):
                    self._filtered_srl_ids.add(eid)
                    self._filtered_srl_seen += 1
                    self._listed.pop(eid, None)
                    self._details.pop(eid, None)
                    self._incomplete_attempts.pop(eid, None)
                    self._fx_cache.pop(eid, None)
                    srl_seen_ids.add(eid)
                    continue
                ev_slug = slug or sid_to_slug.get(str(e["sportId"]), "")
                old = updates.get(eid) or self._listed.get(eid)
                if not ev_slug and old is not None:
                    ev_slug = old.slug
                stale = old is not None and old.fixture.confirmed_at > at
                page_bets = grouped[eid]
                special_bets = (old.special_bets if old is not None else frozenset()) | {
                    b["betId"] for b in page_bets if b["betId"] in specials}
                detail = self._details.get(eid)
                fx = prematch_fixture(e, page_bets, at, ev_slug, complete=False, classify=False,
                                      special_bets=special_bets, freshness_policy=self._freshness,
                                      transport="CDP:list")
                closed_at = max(old.closed_at if old is not None else 0.0, at if fx.status == CLOSED else 0.0)
                if stale:
                    old.closed_at = closed_at
                    if _contradicts(old.fixture, fx):
                        fx = old.fixture = _with_conflict(old.fixture, fx)
                    if detail is not None:
                        if at >= detail.complete_at and _schedule_differs(detail.fixture, fx):
                            detail.schedule_pending = True
                        detail.fixture = _with_header(detail.fixture, fx)
                    # Staršia strana nenesie použiteľné ceny, môže však priniesť chýbajúci zákaz.
                    target = detail or old
                    if _same_limit_event(target.fixture, fx):
                        target.limits, target.fixture = retain_limits(target.limits, target.fixture, fx)
                    continue
                if old is not None and _contradicts(old.fixture, fx):
                    fx = _with_conflict(fx, old.fixture)
                page = fx
                limits = None
                if detail is not None:
                    if special_bets and (old is None or special_bets - old.special_bets):
                        detail.mark_special(special_bets)
                    detail.fixture = _with_header(detail.fixture, fx)
                    changed = _schedule_differs(detail.fixture, fx)
                    if changed and at >= detail.complete_at:
                        detail.schedule_pending = True
                    if not detail.fixture.identity_conflict and not changed:
                        detail.fixture, rc, rce = _merge_listing(detail.fixture, fx, detail.complete_at)
                        self._overview_reconfirmed += rc
                        self._overview_reconfirmed_eligible += rce
                        fx = replace(fx, markets=())
                    elif old is not None and not _schedule_differs(old.fixture, fx):
                        fx = replace(fx, markets=merge_markets(old.fixture.markets, fx.markets))
                    if _same_limit_event(detail.fixture, page):
                        detail.limits, detail.fixture = retain_limits(detail.limits, detail.fixture, page)
                elif not fx.identity_conflict:
                    known_start = None
                    if old is not None and _same_limit_event(old.fixture, fx):
                        limits = old.limits
                        known_start = old.fixture.start
                        if old.fixture.markets and not _schedule_differs(old.fixture, fx):
                            fx = replace(fx, markets=merge_markets(old.fixture.markets, fx.markets))
                    limits, fx = retain_limits(limits, fx, page, known_start=known_start)
                stored_day = day if day is not None else (old.day if old is not None and old.slug == ev_slug else None)
                updates[eid] = _Listing(fx, ev_slug, special_bets, stored_day, closed_at, limits)
            self._listed.update(updates)
            if valid:
                self._mutations += 1
        valid_page = len(valid) == len(events) and sum(map(len, grouped.values())) == len(bets)
        if valid_page and "pass" in query:
            bet_ids = {b["betId"] for b in bets}
            valid_page = isinstance(data.get("markets"), list) and isinstance(boxes, list) and all(
                isinstance(box, dict) and isinstance(box.get("betIds"), list)
                and all(isinstance(bid, str) and bid in bet_ids for bid in box["betIds"])
                for box in boxes)
        self._page(query, slugs, day, at, ids - srl_seen_ids, data.get("hasMoreBets"), valid_page)
        return self._ok(at)

    def _page(self, query: dict[str, list[str]], slugs: tuple[str, ...], day: str | None, at: float,
              ids: set[str], more: object, valid_page: bool) -> None:
        """Diagnostika strany zoznamu: prechod (`pass`), reťazec (menu × deň alebo bez-date) a dôvod jeho konca.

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
        declared_start = None
        if "pass_started_at" in query:
            try:
                declared_start = float(query["pass_started_at"][0])
            except ValueError:
                declared_start = math.nan
        end = (query.get("end") or [None])[0] or None
        if not valid_page or day is None or not slugs or (end == "done" and more is not False) or (end is None and more is not True):
            end = "unverified"
        chain_slug_key = ",".join(slugs) if slugs else ""
        with self._lock:
            current = self._pass
            if current is None or current["id"] != pid:
                if current is not None and _newer(pid, current["id"]) is False:
                    return      # requeue strany staršieho prechodu nesmie prepísať novší
                current = self._pass = {"id": pid, "start": at, "declared_start": declared_start,
                                        "total": total, "chains": {}, "menus": Counter(), "seen": set(),
                                        "ends": Counter(), "broken": False}
            current["last_at"] = max(current.get("last_at", at), at)
            if (total != current["total"] or declared_start != current["declared_start"] or
                    declared_start is not None and not 0 < declared_start <= at):
                current["broken"] = True
            chain = current["chains"].setdefault((chain_slug_key, day),
                                                 {"pages": set(), "end": None, "last": None, "slugs": slugs})
            chain["pages"].add(page)        # indexy, nie počet: stratená strana nesmie vyzerať ako prejdená
            if end is not None:
                if chain["end"] is not None and (chain["end"], chain["last"]) != (end, page):
                    current["broken"] = True
                chain["last"] = page
                chain["end"] = end
                current["ends"][end] += 1
            for s in slugs:
                current["menus"][s] += 1
            current["seen"] |= ids
            current["start"] = declared_start if declared_start is not None else min(current["start"], at)
            self._mutations += 1
    def _detail(self, url: str, data: dict, at: float) -> str | None:
        events, bets = data.get("sportEvents"), data.get("bets")
        if not isinstance(events, list):
            return self._reject("parse_error", parse_key="detail.invalid_events")
        if not isinstance(bets, list):
            return self._reject("parse_error", parse_key="detail.invalid_bets")
        wanted = _query(url).get("sportEventId", [None])[0]
        if wanted is None:
            return self._reject("parse_error", parse_key="detail.missing_requested_id")
        if not events:
            return self._reject("parse_error", parse_key="detail.empty_events")
        matching = [e for e in events if isinstance(e, dict)
                    and str(e.get("sportEventId")) == str(wanted)]
        if not matching:
            return self._reject("parse_error", parse_key="detail.event_mismatch")
        if len(matching) != 1:
            return self._reject("parse_error", parse_key="detail.duplicate_event")
        event = matching[0]
        eid = str(event["sportEventId"])
        if event.get("sportId") is None:
            return self._reject("parse_error", parse_key="detail.missing_sport_id")
        for b in bets:
            if not isinstance(b, dict):
                return self._reject("parse_error", parse_key="detail.invalid_bet")
            if str(b.get("sportEventId")) != eid:
                return self._reject("parse_error", parse_key="detail.bet_event_mismatch")
        if is_srl_event(event):
            with self._lock:
                self._filtered_srl_ids.add(eid)
                self._filtered_srl_seen += 1
                self._listed.pop(eid, None)
                self._details.pop(eid, None)
                self._incomplete_attempts.pop(eid, None)
                self._fx_cache.pop(eid, None)
                self._mutations += 1
            return self._ok(at)
        with self._lock:
            listed = self._listed.get(eid)
            count = event.get("betCount")
            complete = (well_formed(bets) and isinstance(count, int) and not isinstance(count, bool)
                        and count == len(bets) and event.get("isLive") is not True)
            previous = self._details.get(eid)
            complete_at = previous.complete_at if previous is not None else 0.0
            pending_at = previous.pending_at if previous else 0.0
            stale = previous is not None and (previous.fixture.confirmed_at > at or at <= pending_at)
            sid = str(event["sportId"])
            if listed is not None and listed.fixture.sport_raw == sid:
                slug = listed.slug
            else:
                candidates = [key for key, value in self._declared.items() if value == sid]
                slug = candidates[0] if len(candidates) == 1 else ""
            fresh = prematch_fixture(
                event, bets, at, slug, complete=complete, classify=True,
                special_bets=listed.special_bets if listed is not None else frozenset(),
                freshness_policy=self._freshness, transport="CDP:detail")
            listed_markets = (listed.fixture.markets if listed is not None
                              and not _contradicts(fresh, listed.fixture)
                              and not _schedule_differs(fresh, listed.fixture) else ())
            schedule_pending = previous.schedule_pending if previous is not None else False
            closed_at = max(previous.closed_at if previous is not None else 0.0,
                            listed.closed_at if listed is not None else 0.0,
                            at if fresh.status == CLOSED else 0.0)
            if closed_at > complete_at and (at <= closed_at or event.get("isLive") is not False):
                complete = False
                fresh = replace(fresh, complete=False)
            verified_schedule = True
            if previous is not None and (schedule_pending or _schedule_differs(previous.fixture, fresh)):
                prior = previous.fixture
                head = listed.fixture if listed is not None else None
                compatible = _same_schedule_identity(prior, fresh) or (
                    head is not None and not _contradicts(prior, head) and not _contradicts(head, fresh)
                    and _same_schedule_identity(prior, head) and _same_schedule_identity(head, fresh))
                # Pri zmene termínu odlíšiť chýbajúci dôkaz od skutočne rozporných hlavičiek.
                verified_schedule = (compatible and fresh.start is not None and (
                    head is None or not _schedule_differs(fresh, head) or at > head.confirmed_at))
                if not stale and not verified_schedule:
                    schedule_pending = True
                    pending_at = at
            limits = previous.limits if previous else None
            if previous is None:
                fixture = fresh
                if listed and _same_limit_event(fresh, listed.fixture):
                    limits = listed.limits
            elif stale or at <= complete_at or not same_matchup(previous.fixture, fresh) or not verified_schedule:
                fixture = previous.fixture
            elif complete:
                fixture = fresh                            # úplný a nie starší: autoritatívny zoznam trhov
            elif _schedule_differs(previous.fixture, fresh):
                # Čas čakajúceho detailu blokuje staršiu opravu bez potvrdenia starých cien.
                schedule_pending = True
                pending_at = at
                fixture = replace(previous.fixture, complete=False)
            else:
                # novší neúplný detail: obnoví len trhy, ktoré v ňom sú (a nie sú staršie)
                fixture = merge_incomplete(previous.fixture, fresh)
            missing_at = previous.missing_at if previous else 0.0
            accepted_complete = complete and fixture is fresh
            if accepted_complete:
                if at > missing_at and event.get("isLive") is False:
                    missing_at = 0.0
                complete_at = at
                schedule_pending = False
                pending_at = 0.0
                prior = previous.fixture.markets if (
                    previous is not None and not _schedule_differs(previous.fixture, fresh)) else ()
                fixture = replace(fresh, markets=merge_detail(fresh, prior, listed_markets))
            elif (not complete and listed_markets and not _schedule_differs(fixture, listed.fixture)
                  and same_matchup(fixture, listed.fixture)):   # ceny len z toho istého zápasu
                fixture = replace(fixture, markets=merge_catalogue(fixture.markets, listed_markets))
            if previous is not None and _contradicts(previous.fixture, fresh):
                fixture = _with_conflict(_with_conflict(fixture, previous.fixture), fresh)
            if listed is not None:
                fixture = _with_header(fixture, listed.fixture)
            if _same_limit_event(fixture, fresh):
                # Čas detailu vyberá ceny a súpis. Aj staršia odpoveď môže byť najnovší dôkaz pravidla.
                proof = (complete and verified_schedule and not schedule_pending and event.get("isLive") is False
                         and len({b["betId"] for b in bets}) == len(bets))
                known_start = None
                if fixture.start is None:
                    for anchor in (previous, listed):
                        if anchor and anchor.fixture.start is not None and _same_limit_event(fixture, anchor.fixture):
                            known_start = anchor.fixture.start
                            break
                limits, fixture = retain_limits(limits, fixture, fresh, proof=proof, known_start=known_start)
            if accepted_complete:
                self._incomplete_attempts.pop(eid, None)
            elif not complete and not stale:
                prev_cnt, prev_at = self._incomplete_attempts.get(eid, (0, 0.0))
                self._incomplete_attempts[eid] = (prev_cnt + 1, max(prev_at, at))
            self._details[eid] = _Detail(fixture, complete_at, schedule_pending, closed_at, missing_at, limits, pending_at)
            if listed is not None:
                listed.limits = None
                if listed.fixture.markets and not _schedule_differs(fixture, listed.fixture):
                    listed.fixture = replace(listed.fixture, markets=())
            self._mutations += 1
        return self._ok(at)
    # ------------------------------------------------------------------------ výstup
    def _fixture(self, eid: str) -> Fixture:
        detail = self._details.get(eid)
        listed = self._listed.get(eid)
        if detail is None:
            return listed.limits.project(listed.fixture) if listed.limits else listed.fixture
        d_fx = detail.fixture
        l_fx = listed.fixture if listed is not None else None
        l_closed = listed.closed_at if listed is not None else 0.0
        cached = self._fx_cache.get(eid)
        if (cached is not None
                and cached[0] is d_fx
                and cached[5] is l_fx
                and cached[1] == detail.complete_at
                and cached[2] == detail.closed_at
                and cached[3] == detail.missing_at
                and cached[4] == detail.schedule_pending
                and cached[6] == l_closed):
            return cached[7]
        fx = detail.limits.project(d_fx) if detail.limits else d_fx
        head = l_fx
        if max(detail.closed_at, l_closed) > detail.complete_at:
            fx = replace(fx, status=CLOSED)
        elif detail.missing_at:
            fx = replace(fx, status=SUSPENDED)
        if (head is not None and head.confirmed_at >= detail.complete_at and _schedule_differs(fx, head)):
            # Zoznam vie zápas uzavrieť, nie posunúť platnosť starého detailu na neskorší štart.
            starts = [at for at in (fx.start, head.start) if at is not None]
            out = replace(_with_conflict(fx, head), start=min(starts) if starts else None)
        else:
            out = replace(fx, identity_conflict=True) if detail.schedule_pending else fx
        # Lokálna ochrana pamäte nie je rozpor natívnych hlavičiek.
        if detail.limits and detail.limits.suspended(d_fx.start) and out.status != CLOSED:
            out = replace(out, status=SUSPENDED)
        self._fx_cache[eid] = (d_fx, detail.complete_at, detail.closed_at, detail.missing_at,
                               detail.schedule_pending, l_fx, l_closed, out)
        return out

    def _prune(self) -> None:
        # Odrezanie podľa času posledného capture (nie hodín steny): záznamy s historickým
        # začiatkom prežijú, lebo aj capture je historický; živé staré zápasy padnú samé.
        key = (self._mutations, self._last_accept_at)
        if self._last_prune_key == key:
            return
        horizon = (self._last_accept_at or 0.0) - _PRUNE_AGE
        removed = False
        for eid in set(self._listed) | set(self._details):
            started = self._start_of(eid)
            if started is not None and started < horizon:
                self._listed.pop(eid, None)
                self._details.pop(eid, None)
                self._fx_cache.pop(eid, None)
                removed = True
        if removed:
            self._mutations += 1
        self._last_prune_key = (self._mutations, self._last_accept_at)

    def _start_of(self, eid: str) -> float | None:
        detail, listed = self._details.get(eid), self._listed.get(eid)
        if detail is None:
            return listed.fixture.start if listed is not None else None
        if (listed is not None and listed.fixture.start is not None
                and listed.fixture.confirmed_at > detail.fixture.confirmed_at
                and (not _schedule_differs(detail.fixture, listed.fixture)
                     or _same_schedule_identity(detail.fixture, listed.fixture))
                and not _contradicts(detail.fixture, listed.fixture)):
            return listed.fixture.start
        return detail.fixture.start

    def _swept(self) -> dict[str, float]:
        """Menu, ktorých sa posledný prechod katalógom dotkol a prešiel ich celé a bez chýb."""
        p = self._pass
        if not p or p["broken"] or len(p["chains"]) != p["total"]:
            return {}
        if any(chain["end"] != "done" or not _pages_complete(chain) for chain in p["chains"].values()):
            return {}
        return {slug: p["start"] for slug in p["menus"]}

    def _settle(self) -> None:
        """Neúplný prechod nič nemaže. Absencia v dokončenom prehľade sama nevyvracia detail.

        Po prvom výpadku detail pozastavíme bez obnovy cien. Odstránenie vyžaduje ďalší
        úplný prechod po TTL; obnoviť ponuku môže iba novší úplný PREMATCH detail.
        """
        if self._last_settle_mut == self._mutations:
            return
        swept = self._swept()
        if not swept:
            self._last_settle_mut = self._mutations
            return
        seen = self._pass["seen"]
        chains = self._pass["chains"]
        all_date_slugs = {s for (_, d), ch in chains.items() if d == "" for s in ch.get("slugs", ())}
        ttl = self._ttl()
        changed = False
        for eid, listed in list(self._listed.items()):
            in_date_chain = (listed.slug, listed.day) in chains
            in_all_chain = listed.slug in all_date_slugs
            if not (in_date_chain or in_all_chain):
                continue
            start = swept.get(listed.slug)
            if start is None or listed.fixture.confirmed_at >= start or eid in seen:
                continue
            detail = self._details.get(eid)
            if detail is not None:
                if detail.complete_at >= start:
                    continue
                if detail.complete_at:
                    if not detail.missing_at:
                        detail.missing_at = self._pass["last_at"]
                        changed = True
                        continue
                    if start < detail.missing_at + ttl:
                        continue
                elif detail.fixture.confirmed_at >= start:
                    continue
            del self._listed[eid]
            self._details.pop(eid, None)
            self._incomplete_attempts.pop(eid, None)
            self._fx_cache.pop(eid, None)
            changed = True
        if changed:
            self._mutations += 1
        self._last_settle_mut = self._mutations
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
        broken = []
        for (slug, day), chain in chains.items():
            where = f"{slug} {day or ''}".strip()
            if chain["end"] != "done":
                broken.append(f"{where}: {chain['end'] or 'prerušené (chyba/blok)'}")
            elif not _pages_complete(chain):
                broken.append(f"{where}: chýba strana (prišlo {len(chain['pages'])}, posledná "
                              f"{max(chain['pages'])})")
        broken.sort()
        if broken:
            gaps.append("reťazec zoznamu nedobehol celý (z neho sa neodstraňuje): " + "; ".join(broken[:6])
                        + (f" (+{len(broken) - 6})" if len(broken) > 6 else ""))
        if p.get("total") and len(chains) < p["total"]:
            gaps.append(f"prechod katalógom je neúplný: {len(chains)} z {p['total']} reťazcov")
        gaps.append("úplnosť celej ponuky voči nezávislému katalógu nie je overená: complete=False")
        gaps.append("LIVE sa nezameriava (INFO.live=False)")
        return tuple(gaps)

    def _item(self, fx: Fixture) -> tuple[Fixture, Item]:
        previous = self._items.get(fx.id)
        if previous and previous[0] is fx:
            return previous
        token = previous[1].token if previous and _same_content(previous[0], fx) else object()
        return fx, Item(fx.id, token, fx.confirmed_at, lambda: fx, market_times(fx), fx)

    def collect(self) -> list:
        with self._lock:
            now = self._clock()
            self._prune()
            self._settle()
            ttl = self._ttl()
            meta = self._last_collect_meta
            if meta is not None and meta[0] == self._mutations:
                if not self._items and not self._exported:
                    return []
                declared, gaps = meta[1], meta[2]
                pending = 0
                for eid in self._items:
                    last = self._observed(eid)
                    if last is None or now - last >= ttl:
                        pending += 1
            else:
                ids = set(self._listed) | set(self._details)
                if not ids and not self._exported:
                    self._items.clear()
                    self._fx_cache.clear()
                    self._last_collect_meta = (self._mutations, {"sports": 0, "competitions": 0, "fixtures": 0, "markets": 0}, self._gaps())
                    return []
                fixtures = {eid: self._fixture(eid) for eid in ids}
                if len(self._fx_cache) > len(self._details):
                    for stale_eid in [k for k in self._fx_cache if k not in self._details]:
                        del self._fx_cache[stale_eid]
                pending = 0
                for eid in fixtures:
                    last = self._observed(eid)
                    if last is None or now - last >= ttl:
                        pending += 1
                listed = [v.fixture for v in self._listed.values()]
                declared = {"sports": len({fx.sport_raw for fx in listed}),
                            "competitions": len({fx.competition_id for fx in listed if fx.competition_id is not None}),
                            "fixtures": len(fixtures),
                            "markets": sum(fx.declared_markets or 0 for fx in listed)}
                gaps = self._gaps()
                self._items = {eid: self._item(fx) for eid, fx in fixtures.items()}
                self._last_collect_meta = (self._mutations, declared, gaps)
            coverage = Coverage(declared, {"fixtures": pending}, False, gaps)
            items = (item for _, item in self._items.values())
            batch = self._builder.build(items, Health(True, "ok", (), 60.0), coverage)
            self._exported = True
            return [batch]

    def resync(self, source: str) -> None:
        with self._lock:
            if source == SOURCE:
                self._builder.reset()          # `_exported` ostáva: prázdny stav po resync musí vyčistiť store


    def _observed(self, eid: str) -> float | None:
        """Najstaršie potvrdenie trhu natívneho detailu = kedy treba zápas obnoviť.

        Trhy sa potvrdzujú samostatne (neúplná odpoveď obnoví len tie, ktoré prišli), preto rozhoduje
        najslabší trh detailu. Trhy doplnené zo zoznamu (`CDP:list`) sa nepočítajú: obnoviť pár trhov
        katalógom nesmie posunúť termín ďalšieho detailu. Detail bez trhov znamená, že ceny ešte nie sú.
        """
        detail = self._details.get(eid)
        if detail is None:
            return None
        return detail.timing()[0]

    def _single_market_list_ok(self, detail: _Detail | None, listed: _Listing | None, now: float, ttl: float) -> bool:
        """1-trhový zápas smie preskočiť redundantný detail len keď:
        1) úplný detail už preukázal `declared_markets == 1` a význam jediného trhu,
        2) zoznam naďalej hlási `declared_markets == 1` (nepribudli trhy),
        3) jediný trh je čerstvo potvrdený zoznamom (ešte pred expiráciou) a
        4) neuplynul periodický overovací interval (`_SINGLE_MARKET_VERIFY_SEC`).
        """
        if (detail is None or not detail.complete_at or detail.schedule_pending
                or detail.fixture.identity_conflict or listed is None):
            return False
        if listed.fixture.declared_markets != 1 or detail.fixture.declared_markets != 1:
            return False
        if now - detail.complete_at >= _SINGLE_MARKET_VERIFY_SEC:
            return False
        markets = detail.fixture.markets
        bet_ids = {m.extra.get("bet_id") for m in markets if m.extra.get("bet_id")}
        if len(bet_ids) != 1:
            return False
        return all((m.confirmed_at or 0.0) + (m.max_age or ttl) > now + _REFRESH_LEAD for m in markets)

    def plan(self, now: float, peers: Sequence[Fixture]) -> dict[str, Any]:
        """Plán detailov: `wanted` pre starší zberač, `detail` s časovaním pre nový.

        Riadok `detail` = `[id, target, prior, start, due_keys, detail_at, incomplete_count, single_ok,
        eligible_keys]`. Prvých 6 polí ostáva spätnokompatibilných. `incomplete_count` odlišuje opakovane
        neúplný detail od naozaj nového zápasu; `single_ok = 1` označuje 1-trhový zápas dostatočne
        potvrdený zoznamom do najbližšej periodickej kontroly (`_SINGLE_MARKET_VERIFY_SEC`).
        `eligible_keys` = počet použiteľných kľúčov trhov (bez ohľadu na blízkosť expirácie):
        zberač podľa neho pozná štrukturálnu splnenosť pre výpočet kandidátov – `due_keys` samotné
        ju rozlíšiť nedokážu (0 = „žiadny neexpiruje“ aj „žiadne použiteľné kľúče“).
        """
        with self._lock:
            ttl = self._ttl()
            wanted: list[tuple[tuple, str]] = []
            refresh: list[tuple[float, float, str]] = []
            missing: list[tuple[float, str]] = []
            timing: dict[str, tuple[int | None, float, int, int, int]] = {}
            pending = overdue = refresh_due = single_ok_count = 0
            for eid in set(self._listed) | set(self._details):
                start = self._start_of(eid)
                if start is not None and start - now <= _START_MARGIN:
                    continue
                detail, listed = self._details.get(eid), self._listed.get(eid)
                head = detail.fixture if detail is not None else listed.fixture
                if head.status == CLOSED:
                    continue
                order = (0 if head.sport == "soccer" else 1,
                         start if start is not None else math.inf, eid)
                edge = start if start is not None else math.inf
                inc_count = self._incomplete_attempts.get(eid, (0, 0.0))[0]
                recheck = detail is not None and bool(detail.missing_at)
                single_ok = not recheck and self._single_market_list_ok(detail, listed, now, ttl)
                if single_ok:
                    single_ok_count += 1
                if detail is None or recheck:
                    last, keys, detail_at, eligible_keys = None, None, detail.fixture.confirmed_at if detail else 0.0, 0
                else:
                    last, deadlines = detail.timing()
                    keys = 0 if single_ok else (
                        bisect_right(deadlines, now + _REFRESH_LEAD) if deadlines or detail.complete_at else None)
                    detail_at = detail.fixture.confirmed_at
                    eligible_keys = len(deadlines) if detail.complete_at else 0
                timing[eid] = (keys, round(detail_at, 1), inc_count, 1 if single_ok else 0, eligible_keys)
                refresh_due += bool(keys)
                if last is None:
                    pending += 1
                    missing.append((edge, eid))
                    wanted.append((order, eid))
                    continue
                if single_ok:
                    target = detail.complete_at + _SINGLE_MARKET_VERIFY_SEC
                else:
                    if now - last >= ttl:
                        overdue += 1
                        wanted.append((order, eid))
                    target = last + self._target_for(start, now, matched=(eligible_keys > 0 if detail.complete_at else True))
                refresh.append((target, edge, eid))
            self._single_market_skipped = single_ok_count
            wanted.sort()
            refresh.sort()
            missing.sort()
            return {
                "wanted": [eid for _, eid in wanted],
                "detail": [[eid, round(target, 1), 1, None if edge == math.inf else round(edge, 1), *timing[eid]]
                           for target, edge, eid in refresh] +
                          [[eid, 0.0, 0, None if edge == math.inf else round(edge, 1), *timing[eid]]
                           for edge, eid in missing],
                "pending": pending,
                "overdue": overdue,
                "refresh_due": refresh_due,
                "single_market_ok": single_ok_count,
                "incomplete_events": len(self._incomplete_attempts),
                "candidate_ttl_sec": ttl,
                "freshness_mode": self._freshness.mode,
            }

    def _market_review(self, fixtures: Sequence[Fixture], now: float) -> list:
        """Stavové dopyty nemajú opakovane prechádzať celú ponuku pod zámkom brány."""
        cached = self._review_cache
        if cached is not None and (
            cached[0] == self._mutations
            or (cached[0] > 0 and 0.0 <= now - cached[1] < _REVIEW_REFRESH_SEC)
        ):
            return list(cached[2])
        rows = market_review_evidence(fixtures, limit=25)
        self._review_cache = (self._mutations, now, rows)
        return list(rows)

    def status(self) -> dict:
        with self._lock:
            now = self._clock()
            ttl = self._ttl()
            ids = set(self._listed) | set(self._details)
            fixtures = [self._fixture(eid) for eid in ids]
            observed = [self._observed(eid) for eid in ids]
            sports: Counter[str] = Counter(fx.sport_raw for fx in fixtures)
            p = self._pass or {}
            chains = p.get("chains") or {}
            return {"accepted": self._accepted, "rejected": dict(self._rejected),
                    "parse_error_counts": dict(self._parse_error_counts),
                    "last_accept_at": self._last_accept_at, "last_error": self._last_error,
                    "fixtures": len(fixtures), "markets": sum(len(fx.markets) for fx in fixtures),
                    "selections": sum(len(m.selections) for fx in fixtures for m in fx.markets),
                    "sports": dict(sports), "listed": len(self._listed),
                    "detailed": len(self._details),
                    # čerstvosť detailov: bez cien / s vypršanou cenou (rovnaké pravidlo ako plan)
                    "pending": sum(1 for t in observed if t is None),
                    "overdue": sum(1 for t in observed if t is not None and now - t >= ttl),
                    "freshness_mode": self._freshness.mode,
                    "candidate_ttl_sec": ttl,
                    "filtered_srl_events_count": len(self._filtered_srl_ids),
                    "filtered_srl_events_seen": self._filtered_srl_seen,
                    "single_market_skipped": self._single_market_skipped,
                    "incomplete_events": len(self._incomplete_attempts),
                    "overview_reconfirmed_markets": self._overview_reconfirmed,
                    "overview_reconfirmed_eligible": self._overview_reconfirmed_eligible,
                    "market_review": self._market_review(fixtures, now),
                    # katalóg: deklarované menu vs. menu posledného prechodu, strany a dôvody konca reťazcov
                    "menus_declared": len(self._declared), "menus_listed": len(p.get("menus") or {}),
                    "pass": p.get("id"), "chains": len(chains), "chains_declared": p.get("total", 0),
                    "pages": dict(p.get("menus") or {}), "ends": dict(p.get("ends") or {}),
                    "chains_open": sum(1 for chain in chains.values() if chain["end"] is None),
                    "swept": sorted(self._swept())}
