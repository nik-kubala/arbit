"""NikeSK (www.nike.sk) PRE-MATCH klientská vrstva: katalóg boxov a detail eventu.

NikeOne JSON REST (base PRE_BASE, z HAR 2026-11-18, ~/bookmaker-captures/nike/www.nike.sk.har):
`GET /v1/init-data/portal` (menu, bettingDays), `GET /v1/boxes/search/portal` (stránka boxov/
bets/sportEvents; kurzor ďalšej stránky = `order` posledného boxu – zachytený JS klient;
koniec = `hasMoreBets=false`; bez parametra `menu` vracia globálne promo boxy – HAR E[84,164,204])
a `GET /v1/boxes/extended/sport-event-id?boxId&hideCollapsedMarkets&sportEventId` (detail –
zber posiela `hideCollapsedMarkets=false`, HAR mal `true`; pre promo-only event funguje natívny
promo boxId `superchance` – HAR E[198,205]).

Poradie zberu katalógu: 1. jeden globálny search bez `menu` (collect-all promo/špeciály),
2. každý list menu (slugy dynamicky z init-data, aliasy dedup; HAR query pozoroval korene aj
listy – zbierame listy, Pokrytie koreňových vetiev bez listu nevieme garantovať a nič také
netvrdíme). Promo boxy (`special=true`) pridávajú eventom bety (`special_bets` = ID cez promo
box); na detail má prednosť normal box, promo-only event dostáva natívny promo boxId ako fallback.

Raw vrstva bez vlákien a bez mapovania: `Entry.bets` sú natívne betId (dedup), `Entry.raw_bets`
surové bet dicty z search (aj promo), event surový. Anomálie idú do `Catalogue.gaps`; dáta, čo
sedia, ostanú. Detail je fail closed (presne jeden žiadaný event, len jeho bety).
Chyby nesú len reason; 401/403/challenge = blocked. `ts` = cache-busting ms, v aktuálny, nikdy z HAR.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable

PRE_BASE = "https://www.nike.sk/api-gw/nikeone"
PAGE_LIMIT = 50                          # jediný limit pozorovaný v HAR ( všetky kategórie aj global)
MAX_PAGES = 50                           # strán na jeden search – ochrana proti nekonečnej slučke


class OfferError(ValueError):
    """Požiadavka zlyhala alebo odpoveď nezodpovedá kontraktu; `blocked` = prístup odmietnutý."""

    def __init__(self, message: str, blocked: bool = False):
        super().__init__(message)
        self.blocked = blocked


class _Stopped(Exception):
    """stop() sa vrátil True uprostred zberu – doterajšie dáta sa vrátia ako čiastkový katalóg."""


@dataclass(frozen=True)
class Entry:
    """Jeden natívny event z katalógu: surový event, jeho bety a box na detail."""

    event: dict                          # surový sportEvent, presne ako prišiel
    box_id: str | None                   # normal box na detail; fallback promo box; None = bez boxu
    at: float                            # čas prijatia poslednej stránky s týmto eventom
    bets: tuple[str, ...]                # natívne betId v poradí výskytu, dedup podľa ID
    special_bets: frozenset[str]         # betId, ktoré prišli cez promo box (special=true)
    raw_bets: tuple[dict, ...] = ()      # surové bet dicty z search stránok (aj promo)
    bet_at: dict[str, float] = field(default_factory=dict)  # betId -> čas prijatia search stránky

@dataclass(frozen=True)
class Catalogue:
    """Celý PRE katalóg z jedného prechodu: surové eventy, športy katalógu, zistené medzery."""

    events: dict[str, Entry]              # sportEventId -> Entry (PRE aj promo-only eventy)
    sports: frozenset[str]                # natívne sportId (string) z celej menu štruktúry
    gaps: tuple[str, ...]                 # "scope: príčina" – porušená/nedoriešená časť ponuky
    betting_days: tuple[str, ...] = ()    # bettingDays z init-data (YYYY-MM-DD)
    slugs: dict[str, str] = field(default_factory=dict)   # sportId -> koreňový slug menu
    at: float = 0.0                       # čas prijatia init-data
    exhausted: bool = True               # všetky žiadané rozsahy dospeli k explicitnému koncu


# --------------------------------------------------------------------------------- pomocné kontroly

def _ts() -> int:
    """Cache-busting timestamp v ms ako v prehliadači; vždy aktuálny, nikdy z HAR."""
    return int(time.time() * 1000)


def _reason(r, what: str) -> None:
    """Neúspešná požiadavka -> OfferError len s reasonom; 401/403/challenge = blocked (zber stojí)."""
    error = r.error or ("http_%s" % r.status if r.status else "failed")
    blocked = r.status in (401, 403) or error in ("blocked", "challenge")
    raise OfferError(f"{what}: {error}", blocked=blocked)


def _obj(data: Any, what: str) -> dict:
    if not isinstance(data, dict):
        raise OfferError(f"{what}: odpoveď nie je objekt")
    return data


def _nodes(items: Any):
    """Rekurzívne všetky dict uzly menu; uzol bez items je súčasne list."""
    for item in items or []:
        if isinstance(item, dict):
            yield item
            yield from _nodes(item.get("items"))


# ------------------------------------------------------------------------------ jedna search stránka

def _ingest(page: dict, events: dict[str, Entry], gaps: list[str], scope: str, at: float) -> dict[str, Entry]:
    """Pridá obsah stránky do `events` a vráti iba zmenené záznamy.

    Bety patria eventu podľa jeho `sportEventId`; duplicitný natívny betId sa zahodí.
    `box_id`: prvý normal box v poradí stránky; fallback promo box
    (iba ak normal neexistuje). Zlúčenie s existujúcim eventom
    spája bets/raw_bets podľa ID (novšie zachytenie vyhráva) a preberie čas novej stránky.
    """
    raw_boxes = page.get("boxes")
    boxes = [b for b in raw_boxes if isinstance(b, dict)] if isinstance(raw_boxes, list) else []
    bets: dict[str, dict] = {}
    raw_bets = page.get("bets")
    for b in raw_bets if isinstance(raw_bets, list) else ():
        if isinstance(b, dict) and isinstance(b.get("betId"), str) and b["betId"] and b["betId"] not in bets:
            bets[b["betId"]] = b
    sport_events: dict[str, dict] = {}
    raw_events = page.get("sportEvents")
    for e in raw_events if isinstance(raw_events, list) else ():
        if isinstance(e, dict) and isinstance(e.get("sportEventId"), str) and e["sportEventId"]:
            sport_events.setdefault(e["sportEventId"], e)
    if not boxes and not bets and not sport_events:
        if scope != "global":              # globálna stránka prázdna = nič extra, nie je to anomaly
            gaps.append(f"{scope}: prázdna stránka")
    for box in boxes:
        if not isinstance(box.get("boxId"), str):
            gaps.append(f"{scope}: box bez ID")
        raw_bids = box.get("betIds")
        if isinstance(raw_bids, list) and any(not isinstance(b, str) or b not in bets for b in raw_bids):
            gaps.append(f"{scope}: betIds mimo bets")
        raw_eids = box.get("sportEventIds")
        if isinstance(raw_eids, list) and any(not isinstance(e, str) or e not in sport_events for e in raw_eids):
            gaps.append(f"{scope}: sportEventIds mimo sportEvents")
    specials_ids = {b for box in boxes if box.get("special") is True
                    and isinstance(box.get("betIds"), list)
                    for b in box["betIds"] if isinstance(b, str)}
    by_event: dict[str, list[str]] = {}
    for bid, b in bets.items():
        eid = b.get("sportEventId")
        if not (isinstance(eid, str) and eid in sport_events):
            gaps.append(f"{scope}: bet mimo sportEvents")
        else:
            by_event.setdefault(eid, []).append(bid)
    normal_box: dict[str, str] = {}
    promo_box: dict[str, str] = {}
    for box in boxes:                       # prvé normal, resp. promo box v poradí stránky vyhráva
        promo = box.get("special") is True
        if not isinstance(box.get("boxId"), str):
            continue
        raw_eids = box.get("sportEventIds")
        for e in raw_eids if isinstance(raw_eids, list) else ():
            if isinstance(e, str) and e in sport_events:
                if promo and e not in promo_box:
                    promo_box[e] = box["boxId"]
                if not promo and e not in normal_box:
                    normal_box[e] = box["boxId"]
    for eid, ev in sport_events.items():
        ids = by_event.get(eid, [])
        specials = frozenset(b for b in ids if b in specials_ids)
        entry_box = normal_box.get(eid) or promo_box.get(eid)
        old = events.get(eid)
        if old is None:
            events[eid] = Entry(event=ev, box_id=entry_box, bets=tuple(ids), at=at,
                                special_bets=specials,
                                raw_bets=tuple(bets[b] for b in ids),
                                bet_at={b: at for b in ids})
        else:                              # event už prišiel v inej stránke/scópe – zlúčiť
            by_id: dict[str, dict] = {b["betId"]: b for b in old.raw_bets}
            for b in ids:                   # bet, ktorý prišiel znovu, prepíše staré raw zachytenie
                by_id[b] = bets[b]
            order = list(old.bets) + [b for b in ids if b not in old.bets]
            bet_at = dict(old.bet_at)        # rovnaká voľba ako raw: re-zachytenie prepíše čas
            for b in ids:
                bet_at[b] = at
            events[eid] = Entry(event=ev,
                                box_id=normal_box.get(eid) or old.box_id or promo_box.get(eid),
                                bets=tuple(order), at=at,
                                special_bets=frozenset(old.special_bets) | specials,
                                raw_bets=tuple(by_id[b] for b in order),
                                bet_at=bet_at)
    return {eid: events[eid] for eid in sport_events}


def _search(http, stop: Callable[[], bool], scope: str, menu: str | None,
            events: dict[str, Entry], gaps: list[str],
            on_page: Callable[[dict[str, Entry]], None]) -> bool | None:
    """Všetky stránky jedného search scopu (menu slug alebo globála bez menu).

    Kurzor = `order` posledného boxu (zachytený JS klient). Stránkovanie je chránené: opakovaný
    kurzor, stránka bez cursora pri hasMoreBets=true alebo prekročenie MAX_PAGES skončia
    s gapom aj pri globálnom vyhľadávaní.
    False znamená nedokončený rozsah, None pauzu transportu pre celý prechod.
    """
    order, seen = None, set()
    for _ in range(MAX_PAGES):
        if stop():
            raise _Stopped()
        params = {"live": "false", "prematch": "true", "results": "false",
                  "limit": PAGE_LIMIT, "ts": _ts()}
        if menu is not None:
            params["menu"] = menu
        if order is not None:
            params["order"] = order
        r = http.get("/v1/boxes/search/portal", params, "search")
        if not r.ok:
            if r.error in ("paused", "rate_limited"):
                gaps.append(f"{scope}: search: {r.error}")
                return None
            _reason(r, f"{scope}: search")
        page = _obj(r.data, f"{scope}: search")
        on_page(_ingest(page, events, gaps, scope, r.finished_at))
        match page.get("hasMoreBets"):
            case False:
                return True
            case True:
                pass
            case _:
                gaps.append(f"{scope}: neplatné hasMoreBets")
                return False
        boxes = page.get("boxes") or []
        cursor = boxes[-1].get("order") if isinstance(boxes, list) and boxes and isinstance(boxes[-1], dict) else None
        if type(cursor) not in (int, float) or type(cursor) is float and not math.isfinite(cursor):
            gaps.append(f"{scope}: hasMoreBets bez cursora")
            return False
        if cursor in seen:                  # server vracia tú istú stránku – nezacykliť sa
            gaps.append(f"{scope}: stránkovanie sa zacyklilo (order={cursor})")
            return False
        seen.add(cursor)
        order = cursor
    gaps.append(f"{scope}: stránkovanie nedospelo ku koncu za {MAX_PAGES} stránok")
    return False


# ---------------------------------------------------------------------------------------- katalóg

def catalogue(http, stop: Callable[[], bool], *,
              on_partial: Callable[[Catalogue], None] | None = None,
              after_page: Callable[[], object] | None = None) -> Catalogue:
    """Celý PRE katalóg: init-data (menu dynamicky, dni) -> globálny search -> každý list menu.

    `on_partial` publikuje zmenené zápasy stránky pred `after_page`, ktorý môže stiahnuť detail.

    Globálny search (bez `menu`, HAR E[84,164,204] = globálne promo boxy) zachytí špeciály bez
    kategórie; jeho stránkovanie sa reportuje explicitne, ak neprejde celé. Listy menu sa
    prechádzajú dynamicky (žiadne scan allowlisty, aliasy slugov raz). Koreňové vetvy bez
    listu nezberáme samostatne – ich pokrytie nevieme garantovať a ani netvrdime.
    `stop()` sa pýta pred každou požiadavkou; True uprostred zberu vráti doterajší katalóg
    s explicitnou medzerou; na začiatku je to chyba. Vráti raw `Catalogue`.
    """
    if stop():
        raise OfferError("catalogue: stop")
    r = http.get("/v1/init-data/portal",
                 {"live": "false", "prematch": "true", "results": "false", "ts": _ts()},
                 "init-data")
    if not r.ok:
        _reason(r, "init-data")
    body = _obj(r.data, "init-data")
    menu = body.get("menu")
    if not isinstance(menu, dict) or not isinstance(menu.get("items"), list):
        raise OfferError("init-data: menu nie je objekt")
    sports: set[str] = set()
    slugs: dict[str, str] = {}
    seen_leaves: set[str] = set()
    leaf_slugs: list[str] = []
    for node in _nodes(menu["items"]):
        sid = node.get("sportId")
        if isinstance(sid, (int, str)) and not isinstance(sid, bool):
            sports.add(str(sid))
            slugs.setdefault(str(sid), node.get("slug"))
        if not node.get("items"):
            slug = node.get("slug")
            if isinstance(slug, str) and slug and slug not in seen_leaves:
                seen_leaves.add(slug)
                leaf_slugs.append(slug)
    events: dict[str, Entry] = {}
    gaps: list[str] = ["catalogue: parent/root-only ponuka nie je dokázaná – "
                       "zber prechádza listy menu a globálny search"]

    progress = Catalogue({}, frozenset(sports), ("PREMATCH prechod katalógom ešte prebieha",),
                         tuple(d for d in body.get("bettingDays") or [] if isinstance(d, str)),
                         slugs, r.finished_at, exhausted=False)

    def between_pages(updates: dict[str, Entry]) -> None:
        if on_partial is not None and updates:
            on_partial(replace(progress, events=updates))
        if after_page is not None:
            after_page()

    exhausted = True
    try:
        for slug in (None, *leaf_slugs):
            scope = "global" if slug is None else slug
            try:
                ended = _search(http, stop, scope, slug, events, gaps, between_pages)
            except OfferError as exc:
                if exc.blocked:
                    raise
                gaps.append(str(exc))
                ended = False
            exhausted &= ended is True
            if ended is None:
                gaps.append("catalogue: ďalšie rozsahy odložené pre pauzu HTTP")
                break
    except _Stopped:
        gaps.append("catalogue: stop – katalóg je čiastkový")
        exhausted = False
    return replace(progress, events=events, gaps=tuple(sorted(set(gaps))), exhausted=exhausted)


# ----------------------------------------------------------------------------------------- detail

def detail(http, event_id: str, box_id: str) -> tuple[dict, list[dict], float]:
    """Surový detail eventu: (sportEvent, bets v zdrojovom poradí, čas prijatia).

    Očakáva presne jeden požadovaný event a len jeho bety; čokoľvek iné je chyba (fail closed).
    """
    r = http.get("/v1/boxes/extended/sport-event-id",
                 {"boxId": box_id, "hideCollapsedMarkets": "false",
                  "sportEventId": event_id, "ts": _ts()},
                 "detail")
    if not r.ok:
        _reason(r, "detail")
    body = _obj(r.data, "detail")
    matching = [e for e in body.get("sportEvents") or []
                if isinstance(e, dict) and str(e.get("sportEventId")) == event_id]
    if len(matching) != 1:
        raise OfferError("detail: odpoveď pre iný event")
    bets = body.get("bets") or []
    if not isinstance(bets, list):
        raise OfferError("detail: bets nie je zoznam")
    for b in bets:
        if not isinstance(b, dict) or b.get("sportEventId") != event_id:
            raise OfferError("detail: bet mimo eventu")
    return matching[0], bets, r.finished_at
