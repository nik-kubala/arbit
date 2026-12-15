"""Most zo zbernej vrstvy do arbitráže: store -> list[Event] + správa o všetkom, čo sa NEexportovalo.

Zbiera sa všetko, počíta sa len to, čo je doložené: zápas aj trh musia prejsť každou kontrolou nižšie,
inak dostanú dôvod v `Report` (nič nezmizne potichu). Poradie kontrol je zámerné – najprv identita
a význam, až potom dostupnosť a čerstvosť:

  zápas  source_unusable · shadowed · sport_filtered · fixture_<stav> · sport_unmapped · no_participants ·
         no_start · started (PREMATCH po začiatku) · no_engine_markets
  trh    unclassified (bez Semantics) · engine_unsupported (význam scanner neporovnáva) ·
         duplicate_key (dva trhy s rovnakým významom = chyba klasifikácie, vyradia sa oba) ·
         market_<stav> · stale · clock_ahead · no_offered_selection
  výber   role_less (ponúkaný, ale bez roly – K6/WP3.4, počítadlo v Report)

Každý exportovaný kurz nesie `expires` (potvrdenie + max. vek podľa zdroja) a `trace` (zdroj|trh|výsledok
u stávkovky); arbitráž expirovaný kurz nepoužije ani keď event ostane v cache providera.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from math import inf

from ..models import Event, Quote, SnapshotMarkets
from . import am01
from .contract import (CLOCK_AHEAD_SEC, INTERVAL, OPEN, Fixture, Market, Selection, is_srl_fixture,
                       market_confirmed_at, market_min_multiple, selection_min_multiple)
from .semantics import engine_market
from .store import OddsStore


@dataclass
class Report:
    bookmaker: str
    live: bool
    at: float
    sources: list[dict] = field(default_factory=list)
    fixtures: int = 0             # zápasy tohto režimu v použiteľných zdrojoch
    events: int = 0               # z nich exportované do arbitráže
    markets: int = 0
    markets_exported: int = 0
    quotes: int = 0
    fixture_rejections: Counter = field(default_factory=Counter)
    market_rejections: Counter = field(default_factory=Counter)
    unmapped_sports: Counter = field(default_factory=Counter)
    unclassified: Counter = field(default_factory=Counter)      # "type_id | názov" -> počet
    unsupported: Counter = field(default_factory=Counter)       # dôvod zo semantics.engine_market -> počet
    role_less: Counter = field(default_factory=Counter)          # K6: výber ponúkaný, ale bez roly vo významu trhu

    def as_dict(self, top: int = 40) -> dict:
        return {"bookmaker": self.bookmaker, "live": self.live, "at": self.at, "sources": self.sources,
                "fixtures": self.fixtures, "events": self.events, "markets": self.markets,
                "markets_exported": self.markets_exported, "quotes": self.quotes,
                "fixture_rejections": dict(self.fixture_rejections),
                "market_rejections": dict(self.market_rejections),
                "unmapped_sports": dict(self.unmapped_sports.most_common(top)),
                "unclassified": dict(self.unclassified.most_common(top)),
                "role_less": dict(self.role_less.most_common(top)),
                "unsupported": dict(self.unsupported.most_common(top))}


def _fixture_reason(fx: Fixture, now: float) -> str | None:
    if is_srl_fixture(fx):
        return "srl_excluded"
    if isinstance(fx.extra, dict) and fx.extra.get("reschedule_pending") is True:
        return "reschedule_pending"
    if fx.status != OPEN:
        return f"fixture_{fx.status}"
    if not fx.sport:
        return "sport_unmapped"
    if not fx.home or not fx.away:
        return "no_participants"
    if fx.start is None:
        return "no_start"
    if not fx.live and fx.start <= now:
        return "started"
    return None


def _classify(fx: Fixture, m: Market) -> tuple[str | None, str | None, str | None]:
    """-> (kľúč scannera, dôvod, detail dôvodu). Len význam; dostupnosť a čerstvosť rieši _availability."""
    if m.semantics is None:
        return None, "unclassified", f"{m.type_id or '-'} | {m.name}" + (f" | {m.note}" if m.note else "")
    key, why = engine_market(fx.sport, m.semantics)
    return (key, None, None) if key else (None, "engine_unsupported", why)


def _availability_at(fx: Fixture, m: Market, now: float) -> tuple[str | None, float | None]:
    if m.status != OPEN:
        return f"market_{m.status}", None
    if m.extra and market_min_multiple(m) > 1:
        return "combo_only", None
    mc = m.confirmed_at
    if type(mc) is float and 0.0 < mc < inf:
        at = mc
    elif mc is None and not m.extra and not fx.extra:
        fx_ca = fx.confirmed_at
        if type(fx_ca) is float and 0.0 < fx_ca < inf:
            at = fx_ca
        elif type(fx_ca) is int and fx_ca > 0:
            at = float(fx_ca)
        else:
            at = None
    else:
        at, _ = market_confirmed_at(fx, m)
    if at is None:
        return "unconfirmed", None
    if at > now + CLOCK_AHEAD_SEC:
        return "clock_ahead", None
    if now > at + (m.max_age or fx.max_age):
        return "stale", None
    has_offered = False
    has_single = False
    for s in m.selections:
        if s.offered and s.role:
            has_offered = True
            if not s.extra or selection_min_multiple(s) <= 1:
                has_single = True
                break
    if not has_offered:
        return "no_offered_selection", at
    if not has_single:
        return "combo_only", at
    return None, at


def _availability(fx: Fixture, m: Market, now: float) -> str | None:
    return _availability_at(fx, m, now)[0]


def _rows(fx: Fixture) -> list[tuple[Market, str | None, str | None, str | None]]:
    """Význam každého trhu zápasu: (trh, kľúč, dôvod vyradenia, detail). Nezávisí od času.
    Dva trhy s jedným kľúčom sa vyradia oba – okrem intervalových (multigóly + presný počet gólov): rovnaký
    kľúč aj interval znamená rovnaké vyhodnotenie, zlúčia sa a pri spoločnom výsledku ostane vyšší kurz (`_event`)."""
    rows = [(m, *_classify(fx, m)) for m in fx.markets]
    count: dict[str, int] = {}
    for _, key, _, _ in rows:
        if key:
            count[key] = count.get(key, 0) + 1
    return [(m, None, "duplicate_key", key) if key and count[key] > 1 and m.semantics.family not in INTERVAL
            else (m, key, why, detail) for m, key, why, detail in rows]


def _decide(fx: Fixture, now: float) -> list[tuple[Market, str | None, str | None, str | None]]:
    """Rozhodnutie pre každý trh zápasu vrátane dostupnosti a čerstvosti."""
    out = []
    for m, key, why, detail in _rows(fx):
        if key:
            why = _availability(fx, m, now)
        out.append((m, None if why else key, why, detail))
    return out


@dataclass(slots=True)
class _Static:
    """Výsledky _classify a kontroly duplicít podľa pozície, nie staré ceny či potvrdenia."""
    markets: tuple[Market, ...]
    sport: str | None
    supported: tuple[tuple[int, str], ...]
    rejections: tuple[tuple[str, int], ...]
    unclassified: tuple[tuple[str, int], ...]
    unsupported: tuple[tuple[str, int], ...]


def _same_classification(before: tuple[Market, ...], after: tuple[Market, ...]) -> bool:
    if len(before) != len(after):
        return False
    for a, b in zip(before, after):
        if a is b:
            continue
        if a.semantics is not b.semantics:
            return False
        if a.semantics is None and (a.type_id is not b.type_id or a.name is not b.name or a.note is not b.note):
            return False
    return True


def _static(fx: Fixture, old: _Static | None = None) -> _Static:
    if old is not None and old.sport == fx.sport:
        if old.markets is fx.markets:
            return old
        if _same_classification(old.markets, fx.markets):
            return _Static(fx.markets, fx.sport, old.supported, old.rejections, old.unclassified, old.unsupported)
    rej: dict[str, int] | None = None
    uncls: dict[str, int] | None = None
    unsup: dict[str, int] | None = None
    supported = []
    for i, (_, key, why, detail) in enumerate(_rows(fx)):
        if key:
            supported.append((i, key))
            continue
        if rej is None:
            rej = {}
        rej[why] = rej.get(why, 0) + 1
        if why == "unclassified":
            if uncls is None:
                uncls = {}
            uncls[detail] = uncls.get(detail, 0) + 1
        elif why == "engine_unsupported":
            if unsup is None:
                unsup = {}
            unsup[detail] = unsup.get(detail, 0) + 1
    return _Static(
        fx.markets, fx.sport, tuple(supported),
        tuple(rej.items()) if rej else (),
        tuple(uncls.items()) if uncls else (),
        tuple(unsup.items()) if unsup else (),
    )


@lru_cache(maxsize=8192)
def _utc_dt(ts: float) -> datetime | None:
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    except (ValueError, OSError, OverflowError):
        return None


def _event_header_meta(fx: Fixture, bookmaker: str) -> tuple[str, datetime, tuple, bool, str | None] | None:
    start = _utc_dt(fx.start)
    if start is None:
        return None
    ids = () if bookmaker != "FortunaSK" else (fx.extra.get("sportradar_ids") or ())
    is_seq = isinstance(ids, (tuple, list))
    invalid_ids = not is_seq or any(type(i) not in (str, int) for i in ids)
    extras = tuple((fx.sport, "sportradar", str(i)) for i in ids if type(i) in (str, int)
                   and str(i) != fx.refs.get("sportradar")) if is_seq else ()
    egame = None
    if fx.sport == "esports":
        from .. import identity as _id
        egame = _id.esport_game(fx.competition, fx.extra if type(fx.extra) is dict else dict(fx.extra or {}))
    return (f"{bookmaker}:{fx.id}", start, extras + fx.identity_extra_refs,
            fx.identity_conflict or invalid_ids or bool(extras), egame)


def native_event(fx: Fixture, bookmaker: str, source: str) -> Event | None:
    """Natívny zápas pre dôkaz identity: hlavička a mená bez kurzov (nezávisí od stavu trhov).
    `identity_source` nesie presnú (stávkovka, prúd), z ktorej zápas prišiel; `identity_conflict`
    označí zápas, ktorému stávkovka sama prisudzuje viac rôznych externých ID."""
    if not fx.sport or not fx.home or not fx.away or fx.start is None:
        return None
    meta = _event_header_meta(fx, bookmaker)
    if meta is None:
        return None
    eid, start, extra_refs, id_conflict, egame = meta
    return Event(id=eid, sport=fx.sport, league=fx.competition, home=fx.home, away=fx.away,
                 start=start, native_start=fx.start, live=fx.live, score=fx.score,
                 clock=fx.clock, competition_id=fx.competition_id, refs=dict(fx.refs) if fx.refs else {}, squad=fx.squad,
                 start_real=True, identity_source=(bookmaker, source), participant_ids=fx.participant_ids,
                 identity_extra_refs=extra_refs,
                 identity_extra_headers=fx.identity_extra_headers,
                 identity_conflict=id_conflict,
                 esport_game=egame)


@dataclass(slots=True)
class _Export:
    static: _Static
    bookmaker: str
    fixture: Fixture
    source: str
    token: tuple[str, int, int]
    at: float
    deadline: float | None
    revision: tuple
    markets: SnapshotMarkets
    until: float
    rejections: tuple[tuple[str, int], ...]
    role_less: tuple[tuple[str, int], ...]
    exported: int
    quotes: int
    combo_filtered: bool
    meta: tuple[str, datetime, tuple, bool, str | None]


_Memo = dict[str, _Static | _Export]


def _retime(old: _Export, deadline: float | None) -> _Export:
    if old.deadline == deadline:
        return old
    return _Export(old.static, old.bookmaker, old.fixture, old.source, old.token, old.at,
                   deadline, old.revision, old.markets.retime(deadline), old.until,
                   old.rejections, old.role_less, old.exported, old.quotes, old.combo_filtered, old.meta)


def _reconfirm(old: _Export, fx: Fixture, st: _Static, now: float, deadline, revision,
               meta: tuple | None = None) -> _Export | None:
    # Iba úplný blok. Po vynechaní trhu by jeho index nemusel zodpovedať starému riadku.
    if (old.rejections or old.role_less or old.combo_filtered or old.fixture.url != fx.url
            or old.static.supported is not st.supported):
        return None
    updates, ends = [], []
    old_markets = old.fixture.markets
    fx_markets = fx.markets
    fx_max_age = fx.max_age
    fx_extra = fx.extra
    fx_ca = fx.confirmed_at
    fx_ca_valid = (type(fx_ca) is float and 0.0 < fx_ca < inf) or (type(fx_ca) is int and fx_ca > 0)
    fx_ca_f = float(fx_ca) if fx_ca_valid else None
    limit_ahead = now + CLOCK_AHEAD_SEC
    min_end = inf
    for i, _ in st.supported:
        before, m = old_markets[i], fx_markets[i]
        if (type(m.selections) is not tuple or before.selections is not m.selections
                or before.id != m.id or m.status != OPEN or (m.extra and market_min_multiple(m) > 1)):
            return None
        # Obsah extra nie je zmrazený spolu s výberom.
        for s in m.selections:
            if type(s) is not Selection or (s.extra and selection_min_multiple(s) > 1):
                return None
        mc = m.confirmed_at
        if type(mc) is float and 0.0 < mc < inf:
            at = mc
        elif mc is None and not m.extra and not fx_extra:
            at = fx_ca_f
        else:
            at, _ = market_confirmed_at(fx, m)
        if at is None or at > limit_ahead:
            return None
        end = at + (m.max_age or fx_max_age)
        if now > end:
            return None
        if end < min_end:
            min_end = end
        updates.append(at)
        ends.append(end)
    if meta is None:
        old_fx = old.fixture
        if (old_fx.sport == fx.sport and old_fx.start == fx.start and old_fx.refs == fx.refs
                and old_fx.extra == fx.extra and old_fx.identity_extra_refs == fx.identity_extra_refs
                and old_fx.identity_conflict == fx.identity_conflict and old_fx.competition == fx.competition):
            meta = old.meta
        else:
            meta = _event_header_meta(fx, old.bookmaker)
            if meta is None:
                return None
    key = (old.bookmaker, old.source, fx.id, old.token, revision)
    view = old.markets.reconfirm(deadline, key, tuple(ends), tuple(updates))
    return _Export(st, old.bookmaker, fx, old.source, old.token, now, deadline, revision,
                   view, min_end, old.rejections, old.role_less, old.exported, old.quotes,
                   old.combo_filtered, meta)


def _event(fx: Fixture, source: str, bookmaker: str, now: float, rep: Report,
           deadline: float | None = None, origin: dict[str, tuple] | None = None,
           *, token: tuple[str, int, int] | None = None,
           revision: tuple | None = None,
           cache: tuple[_Memo, _Memo] | None = None) -> Event | None:
    """`deadline` = dokedy je použiteľný samotný zdroj. Kurz v zozname, ktorý si scanner drží v cache,
    nesmie platiť dlhšie než zdroj, z ktorého prišiel (mlčiaci zdroj = stiahnuté kurzy).
    `origin` (dashboard: zápas zložený z viacerých prúdov) = trh -> (prúd, jeho deadline[, token spojitosti]);
    inak platí `source` a `token` zápasu."""
    rep.markets += len(fx.markets)
    why = _fixture_reason(fx, now)
    if why:
        rep.fixture_rejections[why] += 1
        if why == "sport_unmapped":
            rep.unmapped_sports[fx.sport_raw] += 1
        return None
    previous = cache[0].get(fx.id) if cache else None
    old = previous if isinstance(previous, _Export) else None
    st = _static(fx, old.static if old else previous)
    if cache:
        cache[1][fx.id] = st  # aj neexportovateľné zápasy si ponechajú klasifikáciu
    if st.rejections:
        mr = rep.market_rejections
        for k, v in st.rejections:
            mr[k] += v
    if st.unclassified:
        uc = rep.unclassified
        for k, v in st.unclassified:
            uc[k] += v
    if st.unsupported:
        us = rep.unsupported
        for k, v in st.unsupported:
            us[k] += v
    # Store nahrádza nemenné Fixture aj pri obyčajnom confirmed. Zložené zápasy
    # majú viac nezávislých deadline a tokenov, preto vždy prejdú celou cestou.
    compact = cache is not None and revision is not None and token is not None and not fx.live and not origin
    hit = None
    if compact and old and old.bookmaker == bookmaker and old.source == source and old.token == token:
        if old.fixture is fx and old.revision == revision and old.at <= now <= old.until:
            hit = _retime(old, deadline)
        elif old.revision != revision:
            hit = _reconfirm(old, fx, st, now, deadline, revision)
    if hit:
        cache[1][fx.id] = hit
        if hit.rejections:
            mr = rep.market_rejections
            for k, v in hit.rejections:
                mr[k] += v
        if hit.role_less:
            rl = rep.role_less
            for k, v in hit.role_less:
                rl[k] += v
        rep.markets_exported += hit.exported
        rep.quotes += hit.quotes
        eid, start, extra_refs, id_conflict, egame = hit.meta
        return Event(id=eid, sport=fx.sport, league=fx.competition, home=fx.home, away=fx.away,
                     start=start, markets=hit.markets, native_start=fx.start, live=fx.live,
                     score=fx.score, clock=fx.clock, competition_id=fx.competition_id,
                     refs=dict(fx.refs) if fx.refs else {}, squad=fx.squad, start_real=True,
                     identity_source=(bookmaker, source), participant_ids=fx.participant_ids,
                     identity_extra_refs=extra_refs,
                     identity_extra_headers=fx.identity_extra_headers,
                     identity_conflict=id_conflict, esport_game=egame)
    meta = _event_header_meta(fx, bookmaker)
    if meta is None:
        rep.fixture_rejections["invalid_start"] += 1
        return None
    eid, start, extra_refs, id_conflict, egame = meta
    ev = Event(id=eid, sport=fx.sport, league=fx.competition, home=fx.home, away=fx.away,
               start=start, native_start=fx.start, live=fx.live, score=fx.score,
               clock=fx.clock, competition_id=fx.competition_id, refs=dict(fx.refs) if fx.refs else {}, squad=fx.squad,
               start_real=True, identity_source=(bookmaker, source), participant_ids=fx.participant_ids,
               identity_extra_refs=extra_refs,
               identity_extra_headers=fx.identity_extra_headers,
               identity_conflict=id_conflict, esport_game=egame)
    keys, ends = set(), []
    rejections: dict[str, int] | None = None
    role_less: dict[str, int] | None = None
    before, count = rep.markets_exported, rep.quotes
    combo_filtered = False
    reusable = compact
    rejected_until = inf
    rows = {} if compact else None
    updates = []
    for i, key in st.supported:
        m = fx.markets[i]
        why, at = _availability_at(fx, m, now)
        if why:
            if rejections is None:
                rejections = {}
            rejections[why] = rejections.get(why, 0) + 1
            # Len zamietnutie po kontrole času prejde na stale. Jeho TTL patrí
            # do platnosti reportu, nie do expirácie exportovaných kurzov.
            if at is not None:
                rejected_until = min(rejected_until, at + (m.max_age or fx.max_age))
            elif why == "clock_ahead":
                reusable = False
            continue
        assert at is not None
        expires = at + (m.max_age or fx.max_age)
        keys.add(key)
        ends.append(expires)  # aj rovnaký kľúč môže mať rôzne TTL
        src, dl, continuity = source, deadline, token
        if origin and m.id in origin:
            row = origin[m.id]
            src, dl = row[0], row[1]
            if len(row) > 2:
                continuity = row[2]
        if compact:
            slot = len(updates)
            updates.append(at)
            outcomes = rows.setdefault(key, [])
        else:
            if dl is not None:
                expires = min(expires, dl)
            outcomes = ev.markets.setdefault(key, {})
        for s in m.selections:
            if not s.offered:
                continue
            if s.extra and selection_min_multiple(s) > 1:
                combo_filtered = True
                continue
            if not s.role:                  # K6 (WP3.4): ponúkaný výber bez roly = nezistený význam; spočíta sa, nezmizne
                if role_less is None:
                    role_less = {}
                rk = f"{fx.sport}|{m.type_id or '-'} | {s.id}"
                role_less[rk] = role_less.get(rk, 0) + 1
                continue
            if compact:
                outcomes.append((s.role, s.price, slot, m.id, s.id))
            else:
                trace = f"{src}|{m.id}|{s.id}"
                outcomes.setdefault(s.role, []).append(Quote(
                    bookmaker, s.price, link=fx.url, updated=at, ref=fx.id, expires=expires,
                    trace=trace, continuity=continuity))
            rep.quotes += 1
        rep.markets_exported += 1
    for key in {key for i, key in st.supported if fx.markets[i].semantics.family in INTERVAL} & keys:
        if compact:
            best = {}
            for row in rows[key]:
                role = row[0]
                if role not in best or row[1] > best[role][1]:
                    best[role] = row
            rep.quotes -= len(rows[key]) - len(best)
            rows[key] = best.values()
            continue
        for qs in ev.markets[key].values():         # spoločný interval dvoch trhov: jeden kurz, ten vyšší
            if len(qs) > 1:
                rep.quotes -= len(qs) - 1
                qs[:] = [max(qs, key=lambda q: q.price)]
    rej_t = tuple(rejections.items()) if rejections else ()
    role_t = tuple(role_less.items()) if role_less else ()
    if rej_t:
        mr = rep.market_rejections
        for k, v in rej_t:
            mr[k] += v
    if role_t:
        rl = rep.role_less
        for k, v in role_t:
            rl[k] += v
    if compact:
        ev.markets = SnapshotMarkets.native(
            rows, deadline, (bookmaker, source, fx.id, token, revision),
            ends, updates, meta=(bookmaker, fx.url, fx.id, source, token))
    if not ev.markets:
        rep.fixture_rejections["no_engine_markets"] += 1
        return None
    if reusable:
        cache[1][fx.id] = _Export(st, bookmaker, fx, source, token, now, deadline, revision, ev.markets,
                                  min(min(ends), rejected_until), rej_t, role_t,
                                  rep.markets_exported - before, rep.quotes - count, combo_filtered, meta)
    return ev


def _chosen(views, rep: Report | None = None) -> dict[str, tuple[Fixture, str, float | None, tuple[str, int, int] | None]]:
    """Jeden stav na zápas -> (zápas, zdroj, dokedy zdroj platí, token spojitosti): ak ho nesie viac
    použiteľných zdrojov, vyhrá LIVE a potom novšie potvrdenie.

    Prechod zápasu do LIVE je nevratný: ak ho ako živý pozná aj zdroj, ktorý je práve nepoužiteľný
    (medzera, ticho), prematch stav toho istého zápasu sa neoživí – vykáže sa `live_elsewhere`."""
    chosen: dict[str, tuple[Fixture, str, float | None, tuple[str, int, int] | None]] = {}
    gone_live: set[str] = set()
    for v in views:
        if rep is not None:
            rep.sources.append({"source": v.source, "usable": v.usable, "state": v.state, "reasons": list(v.reasons),
                                "age": None if v.age is None else round(v.age, 1), "fixtures": len(v.fixtures)})
        if not v.usable:
            gone_live.update(fx.id for fx in v.fixtures if fx.live)
            if rep is not None:
                rep.fixture_rejections["source_unusable"] += len(v.fixtures)
            continue
        tokens = getattr(v, "fixture_tokens", None) or {}     # len keď je zapnuté indexovanie identity
        for fx in v.fixtures:
            old = chosen.get(fx.id)
            if old is None or (fx.live, fx.confirmed_at, v.source) > (old[0].live, old[0].confirmed_at, old[1]):
                chosen[fx.id] = (fx, v.source, v.deadline, tokens.get(fx.id))
            if old is not None and rep is not None:
                rep.fixture_rejections["shadowed"] += 1
    for fid in gone_live:
        if fid in chosen and not chosen[fid][0].live:
            del chosen[fid]
            if rep is not None:
                rep.fixture_rejections["live_elsewhere"] += 1
    return chosen


_STATIC: dict[tuple[str, bool], _Memo] = {}


def export(store: OddsStore, bookmaker: str, live: bool, now: float,
           sports: frozenset[str] | None = None) -> tuple[list[Event], Report]:
    """`sports` = športy, ktoré scanner v tomto režime chce (None = všetky); ostatné sa vykážu ako
    `sport_filtered`. Zber sa tým neobmedzuje – filter platí až pre arbitráž.
    Surové PREMATCH markets a Quote sú zdieľané iba na čítanie. Pred úpravou ich skopíruj."""
    rep = Report(bookmaker, live, now)
    events = []
    old, memo = _STATIC.get((bookmaker, live), {}), {}
    cache = old, memo
    views = store.sources(bookmaker, now)
    revisions = {v.source: v.fixture_revisions or {} for v in views}
    for fx, source, deadline, token in _chosen(views, rep).values():
        if fx.live != live:
            continue
        rep.fixtures += 1
        if sports is not None and fx.sport and fx.sport not in sports:
            rep.markets += len(fx.markets)
            rep.fixture_rejections["sport_filtered"] += 1
            continue
        ev = _event(fx, source, bookmaker, now, rep, deadline, token=token,
                    revision=revisions[source].get(fx.id), cache=cache)
        if ev is not None:
            events.append(ev)
    _STATIC[(bookmaker, live)] = memo      # zaniknuté zápasy z pamäte vypadnú samy
    rep.events = len(events)
    if not live and am01.active(bookmaker, 'prematch'):
        v = next((v for v in views if v.source == 'prematch'), None)
        am01.emit('export', v.epoch if v else None, v.seq if v else None, v.batch_at if v else None,
                  check=now, deadline=v.deadline if v else None, usable=bool(v and v.usable),
                  state=am01.state(v.state) if v else 'missing', fixtures=len(v.fixtures) if v else 0,
                  events=rep.events)
    return events, rep


def one(store: OddsStore, bookmaker: str, fixture_id: str, live: bool, now: float) -> Event | None:
    """Aktuálny stav jedného zápasu pre scanner (po Adapter.refresh pred odoslaním upozornenia)."""
    fx, source, deadline, token = _chosen(store.sources(bookmaker, now)).get(fixture_id) or (None, "", None, None)
    if fx is None or fx.live != live:       # prematch zápas medzitým prešiel do LIVE = prematch kurzy neplatia
        return None
    return _event(fx, source, bookmaker, now, Report(bookmaker, live, now), deadline=deadline, token=token)


def describe(fx: Fixture, now: float) -> tuple[str | None, list[tuple[Market, str | None, str | None, str | None]]]:
    """Rozhodnutie mosta pre jeden zápas bez väzby na store: (dôvod vyradenia zápasu, [(trh, kľúč, dôvod, detail)])."""
    return _fixture_reason(fx, now), _decide(fx, now)


def explain(store: OddsStore, bookmaker: str, fixture_id: str, now: float) -> dict | None:
    """Prečo sa zápas / jeho trhy (ne)dostali do arbitráže – na ladenie jedného prípadu."""
    hit = _chosen(store.sources(bookmaker, now)).get(fixture_id)
    if hit is None:
        return None
    fx, source, _deadline, _token = hit
    reason, rows = describe(fx, now)
    return {"fixture": fx.id, "name": fx.name, "source": source, "sport": fx.sport, "sport_raw": fx.sport_raw,
            "live": fx.live, "confirmed_age": round(now - fx.confirmed_at, 1), "max_age": fx.max_age,
            "fixture_rejection": reason,
            "markets": [{"id": m.id, "type_id": m.type_id, "name": m.name, "status": m.status, "key": key,
                         "rejection": why, "detail": detail,
                         "selections": [[s.id, s.name, s.role, s.price, s.status] for s in m.selections]}
                        for m, key, why, detail in rows]}
