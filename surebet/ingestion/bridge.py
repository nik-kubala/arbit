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
from .contract import (CLOCK_AHEAD_SEC, INTERVAL, OPEN, Fixture, Market, Selection, Semantics, is_srl_fixture,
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


_EVENT_POS_FIELDS = (
    "id", "sport", "league", "home", "away", "start", "markets", "live", "score",
    "clock", "competition_id", "start_real", "squad", "refs", "members",
    "canonical_id", "orient", "identity_source", "identity_proof",
    "identity_conflict", "participant_ids", "identity_extra_refs",
    "identity_extra_headers", "native_start", "esport_game", "registry_revision",
)
_EVENT_POS_OK = tuple(getattr(Event, "__dataclass_fields__", ())) == _EVENT_POS_FIELDS


def _make_event(fx: Fixture, meta: tuple, markets, id_src: tuple[str, str]) -> Event:
    eid, start, extra_refs, id_conflict, egame = meta
    refs = dict(fx.refs) if fx.refs else {}
    if _EVENT_POS_OK:
        return Event(
            eid, fx.sport, fx.competition, fx.home, fx.away, start, markets,
            fx.live, fx.score, fx.clock, fx.competition_id, True, fx.squad,
            refs, [], None, {}, id_src, None, id_conflict, fx.participant_ids,
            extra_refs, fx.identity_extra_headers, fx.start, egame, None,
        )
    return Event(
        id=eid, sport=fx.sport, league=fx.competition, home=fx.home, away=fx.away,
        start=start, markets=markets, native_start=fx.start, live=fx.live,
        score=fx.score, clock=fx.clock, competition_id=fx.competition_id,
        refs=refs, squad=fx.squad, start_real=True, identity_source=id_src,
        participant_ids=fx.participant_ids, identity_extra_refs=extra_refs,
        identity_extra_headers=fx.identity_extra_headers,
        identity_conflict=id_conflict, esport_game=egame,
    )


def _fixture_reason(fx: Fixture, now: float) -> str | None:
    fx_extra = fx.extra
    if fx_extra:
        if is_srl_fixture(fx):
            return "srl_excluded"
        if isinstance(fx_extra, dict) and fx_extra.get("reschedule_pending") is True:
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


_MarketKeys = dict[tuple[str | None, Semantics], str]


def _classify(fx: Fixture, m: Market, market_keys: _MarketKeys | None = None) -> tuple[str | None, str | None, str | None]:
    """-> (kľúč scannera, dôvod, detail dôvodu). Len význam; dostupnosť a čerstvosť rieši _availability."""
    if m.semantics is None:
        return None, "unclassified", f"{m.type_id or '-'} | {m.name}" + (f" | {m.note}" if m.note else "")
    if market_keys is not None:
        meaning = (fx.sport, m.semantics)
        try:
            key = market_keys.get(meaning)
        except TypeError:  # Nehashovateľný vstup posúdi pôvodná cesta.
            market_keys = None
        else:
            if key:
                return key, None, None
    key, why = engine_market(fx.sport, m.semantics)
    if key and market_keys is not None and len(market_keys) < 1024:
        market_keys[meaning] = key
    return (key, None, None) if key else (None, "engine_unsupported", why)


def _availability_at(fx: Fixture, m: Market, now: float) -> tuple[str | None, float | None]:
    if m.status != OPEN:
        return f"market_{m.status}", None
    me = m.extra
    if me:
        if type(me) is dict:
            mv = me.get("min_multiple")
            if mv is not None and mv != 1 and market_min_multiple(m) > 1:
                return "combo_only", None
        elif market_min_multiple(m) > 1:
            return "combo_only", None
    mc = m.confirmed_at
    if type(mc) is float and 0.0 < mc < inf:
        at = mc
    elif mc is None and not fx.extra and (
            not me or (type(me) is dict and me.get("confirmed_by_fixture") is True and me.get("unconfirmed") is not True)):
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
        if (s.status == OPEN and s.price is not None) if type(s) is Selection else s.offered:
            if s.role:
                has_offered = True
                se = s.extra
                if not se or (type(se) is dict and ((sv := se.get("min_multiple")) is None or sv == 1)) or selection_min_multiple(s) <= 1:
                    has_single = True
                    break
    if not has_offered:
        return "no_offered_selection", at
    if not has_single:
        return "combo_only", at
    return None, at


def _availability(fx: Fixture, m: Market, now: float) -> str | None:
    return _availability_at(fx, m, now)[0]


def _rows(fx: Fixture, market_keys: _MarketKeys | None = None) -> list[tuple[Market, str | None, str | None, str | None]]:
    """Význam každého trhu zápasu: (trh, kľúč, dôvod vyradenia, detail). Nezávisí od času.
    Dva trhy s jedným kľúčom sa vyradia oba – okrem intervalových (multigóly + presný počet gólov): rovnaký
    kľúč aj interval znamená rovnaké vyhodnotenie, zlúčia sa a pri spoločnom výsledku ostane vyšší kurz (`_event`)."""
    rows = [(m, *_classify(fx, m, market_keys)) for m in fx.markets]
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
        if a.semantics is not b.semantics and a.semantics != b.semantics:
            return False
        if a.semantics is None and (a.type_id != b.type_id or a.name != b.name or a.note != b.note):
            return False
    return True


def _static(fx: Fixture, old: _Static | None = None, market_keys: _MarketKeys | None = None) -> _Static:
    if old is not None and old.sport == fx.sport:
        if old.markets is fx.markets:
            return old
        if _same_classification(old.markets, fx.markets):
            return _Static(fx.markets, fx.sport, old.supported, old.rejections, old.unclassified, old.unsupported)
    rej: dict[str, int] | None = None
    uncls: dict[str, int] | None = None
    unsup: dict[str, int] | None = None
    supported = []
    for i, (_, key, why, detail) in enumerate(_rows(fx, market_keys)):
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
    slot_map: tuple[tuple[int, str, str | None], ...] | None = None
    id_src: tuple[str, str] | None = None


_Memo = dict[str, _Static | _Export]


def _retime_markets(old: _Export, deadline: float | None) -> SnapshotMarkets:
    """Posunie deadline na novej nemennnej `SnapshotMarkets` bez zbytočnej alokácie `_Export`."""
    m = old.markets
    if m.deadlines == (deadline,):
        return m
    nm = m.retime(deadline)
    old.markets = nm
    old.deadline = deadline
    return nm


def _retime(old: _Export, deadline: float | None) -> _Export:
    _retime_markets(old, deadline)
    return old


def _reconfirm(old: _Export, fx: Fixture, st: _Static, now: float, deadline, revision,
               meta: tuple | None = None) -> tuple[_Export, Event] | None:
    """Inkrementálne obnoví časy (`reconfirm`) alebo vymení iba zmenené trhy (`SnapshotMarkets.native`).

    Podporuje čisté zápasy aj zápasy s nezmenenou množinou vyradených trhov (`slot_map`).
    Ak sa zmení dostupnosť alebo vyradenie ľubovoľného trhu, vráti `None` a `_event` prepočíta celý zápas.
    """
    if (old.role_less or old.combo_filtered or old.static.supported is not st.supported
            or not old.markets.single):
        return None
    has_rej = bool(old.rejections)
    slot_map = old.slot_map
    if has_rej and slot_map is None:
        return None
    old_data = old.markets._data
    can_patch = len(old_data) == old.exported
    same_url = old.fixture.url == fx.url
    reconfirm_ok = same_url
    updates: list[float] = []
    ends: list[float] = []
    old_markets = old.fixture.markets
    fx_markets = fx.markets
    fx_max_age = fx.max_age
    fx_extra = fx.extra
    fx_ca = fx.confirmed_at
    if type(fx_ca) is float and 0.0 < fx_ca < inf:
        fx_ca_f: float | None = fx_ca
    elif type(fx_ca) is int and fx_ca > 0:
        fx_ca_f = float(fx_ca)
    else:
        fx_ca_f = None
    limit_ahead = now + CLOCK_AHEAD_SEC
    min_end = inf
    rejected_until = inf
    rows: dict | None = None
    quotes = 0
    slot_idx = 0
    items = slot_map if has_rej else st.supported
    for item in items:
        if has_rej:
            i, key, old_rej = item
        else:
            i, key = item
            old_rej = None
        before, m = old_markets[i], fx_markets[i]
        if old_rej is not None:
            if before is m and old_rej.startswith("market_"):
                continue
            why, at = _availability_at(fx, m, now)
            if why != old_rej:
                return None
            if at is not None:
                r_end = at + (m.max_age or fx_max_age)
                if r_end < rejected_until:
                    rejected_until = r_end
            continue
        if m.status != OPEN:
            return None
        me = m.extra
        if me:
            if type(me) is dict:
                mv = me.get("min_multiple")
                if mv is not None and mv != 1 and market_min_multiple(m) > 1:
                    return None
            elif market_min_multiple(m) > 1:
                return None
        mc = m.confirmed_at
        if type(mc) is float and 0.0 < mc < inf:
            at = mc
        elif mc is None and not fx_extra and (
                not me or (type(me) is dict and me.get("confirmed_by_fixture") is True and me.get("unconfirmed") is not True)):
            at = fx_ca_f
        else:
            at, _ = market_confirmed_at(fx, m)
        if at is None or at > limit_ahead:
            return None
        end = at + (m.max_age or fx_max_age)
        if now > end:
            return None
        if type(m.selections) is tuple and before.selections is m.selections and before.id == m.id:
            # Obsah extra nie je zmrazený spolu s výberom.
            for s in m.selections:
                if type(s) is not Selection:
                    return None
                se = s.extra
                if se:
                    if type(se) is dict:
                        sv = se.get("min_multiple")
                        if sv is not None and sv != 1 and selection_min_multiple(s) > 1:
                            return None
                    elif selection_min_multiple(s) > 1:
                        return None
            if rows is not None:
                old_r = old_data[key]
                rows[key] = old_r
                quotes += len(old_r)
        else:
            if not can_patch or m.semantics.family in INTERVAL:
                return None
            if rows is None:
                reconfirm_ok = False
                rows = {}
                if has_rej:
                    for pi, pkey, prej in slot_map:
                        if pi == i:
                            break
                        if prej is None:
                            old_r = old_data[pkey]
                            rows[pkey] = old_r
                            quotes += len(old_r)
                else:
                    for _, pkey in st.supported[:slot_idx]:
                        old_r = old_data[pkey]
                        rows[pkey] = old_r
                        quotes += len(old_r)
            outcomes = []
            mid = m.id
            for s in m.selections:
                if type(s) is Selection:
                    if s.status != OPEN or s.price is None:
                        continue
                elif not s.offered:
                    continue
                se = s.extra
                if se:
                    if type(se) is dict:
                        sv = se.get("min_multiple")
                        if sv is not None and sv != 1 and selection_min_multiple(s) > 1:
                            return None
                    elif selection_min_multiple(s) > 1:
                        return None
                sr = s.role
                if not sr:
                    return None
                outcomes.append((sr, s.price, slot_idx, mid, s.id))
            if not outcomes:
                return None
            rows[key] = tuple(outcomes)
            quotes += len(outcomes)
        if end < min_end:
            min_end = end
        updates.append(at)
        ends.append(end)
        slot_idx += 1
    if slot_idx == 0:
        return None
    if meta is None:
        old_fx = old.fixture
        if (old_fx.sport == fx.sport and old_fx.start == fx.start
                and (old_fx.refs is fx.refs or old_fx.refs == fx.refs)
                and (old_fx.extra is fx.extra or old_fx.extra == fx.extra)
                and old_fx.identity_extra_refs == fx.identity_extra_refs
                and old_fx.identity_conflict == fx.identity_conflict
                and old_fx.competition == fx.competition):
            meta = old.meta
        else:
            meta = _event_header_meta(fx, old.bookmaker)
            if meta is None:
                return None
    rev_key = (old.bookmaker, old.source, fx.id, old.token, revision)
    if reconfirm_ok:
        view = old.markets.reconfirm(deadline, rev_key, tuple(ends), tuple(updates))
        out_quotes = old.quotes
    else:
        if rows is None:
            if not can_patch:
                return None
            rows = old_data
            out_quotes = old.quotes
        else:
            out_quotes = quotes
        view = SnapshotMarkets.native(
            rows, deadline, rev_key, tuple(ends), tuple(updates),
            meta=(old.bookmaker, fx.url, fx.id, old.source, old.token))
    until = min_end if min_end < rejected_until else rejected_until
    id_src = old.id_src if old.id_src is not None else (old.bookmaker, old.source)
    ev = _make_event(fx, meta, view, id_src)
    exp = _Export(st, old.bookmaker, fx, old.source, old.token, now, deadline, revision,
                  view, until, old.rejections, old.role_less, old.exported, out_quotes,
                  old.combo_filtered, meta, slot_map, id_src)
    return exp, ev


def _event(fx: Fixture, source: str, bookmaker: str, now: float, rep: Report,
           deadline: float | None = None, origin: dict[str, tuple] | None = None,
           *, token: tuple[str, int, int] | None = None,
           revision: tuple | None = None,
           cache: tuple[_Memo, _Memo] | None = None, market_keys: _MarketKeys | None = None) -> Event | None:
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
    old = previous if type(previous) is _Export else None
    # Store nahrádza nemenné Fixture aj pri obyčajnom confirmed. Zložené zápasy
    # majú viac nezávislých deadline a tokenov, preto vždy prejdú celou cestou.
    compact = cache is not None and revision is not None and token is not None and not fx.live and not origin
    if (compact and old is not None and old.fixture is fx and old.revision == revision
            and old.bookmaker == bookmaker and old.source == source and old.token == token
            and old.at <= now <= old.until):
        st = old.static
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
        if old.rejections:
            mr = rep.market_rejections
            for k, v in old.rejections:
                mr[k] += v
        if old.role_less:
            rl = rep.role_less
            for k, v in old.role_less:
                rl[k] += v
        rep.markets_exported += old.exported
        rep.quotes += old.quotes
        cache[1][fx.id] = old
        markets = _retime_markets(old, deadline)
        id_src = old.id_src if old.id_src is not None else (bookmaker, source)
        return _make_event(fx, old.meta, markets, id_src)
    st = _static(fx, old.static if old else previous, market_keys)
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
    if (compact and old is not None and old.revision != revision
            and old.bookmaker == bookmaker and old.source == source and old.token == token):
        patched = _reconfirm(old, fx, st, now, deadline, revision)
        if patched is not None:
            hit, ev = patched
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
            return ev
    meta = None
    if old is not None and old.bookmaker == bookmaker:
        old_fx = old.fixture
        if (old_fx.sport == fx.sport and old_fx.start == fx.start
                and (old_fx.refs is fx.refs or old_fx.refs == fx.refs)
                and (old_fx.extra is fx.extra or old_fx.extra == fx.extra)
                and old_fx.identity_extra_refs == fx.identity_extra_refs
                and old_fx.identity_conflict == fx.identity_conflict
                and old_fx.competition == fx.competition):
            meta = old.meta
    if meta is None:
        meta = _event_header_meta(fx, bookmaker)
    if meta is None:
        rep.fixture_rejections["invalid_start"] += 1
        return None
    id_src = (bookmaker, source)
    ev = _make_event(fx, meta, {}, id_src)
    keys, ends = set(), []
    rejections: dict[str, int] | None = None
    role_less: dict[str, int] | None = None
    before, count = rep.markets_exported, rep.quotes
    combo_filtered = False
    reusable = compact
    rejected_until = inf
    rows = {} if compact else None
    slot_entries: list[tuple[int, str, str | None]] | None = [] if compact else None
    updates = []
    for i, key in st.supported:
        m = fx.markets[i]
        why, at = _availability_at(fx, m, now)
        if why:
            if rejections is None:
                rejections = {}
            rejections[why] = rejections.get(why, 0) + 1
            if slot_entries is not None:
                slot_entries.append((i, key, why))
            # Len zamietnutie po kontrole času prejde na stale. Jeho TTL patrí
            # do platnosti reportu, nie do expirácie exportovaných kurzov.
            if at is not None:
                rejected_until = min(rejected_until, at + (m.max_age or fx.max_age))
            elif why == "clock_ahead":
                reusable = False
            continue
        assert at is not None
        if slot_entries is not None:
            slot_entries.append((i, key, None))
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
            if (s.status != OPEN or s.price is None) if type(s) is Selection else not s.offered:
                continue
            se = s.extra
            if se and (type(se) is not dict or ((sv := se.get("min_multiple")) is not None and sv != 1)) and selection_min_multiple(s) > 1:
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
        smap = tuple(slot_entries) if (rej_t and slot_entries is not None) else None
        cache[1][fx.id] = _Export(st, bookmaker, fx, source, token, now, deadline, revision, ev.markets,
                                  min(min(ends), rejected_until), rej_t, role_t,
                                  rep.markets_exported - before, rep.quotes - count, combo_filtered, meta,
                                  smap, id_src)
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
