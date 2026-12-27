"""Zjednotený pohľad na jednu stávkovku z viacerých prúdov (zdroj × server × inštancia).

Surové dáta každého prúdu ostávajú oddelené v store/trackeri (inšpekcia po prúdoch). Tu sa skladá iba
pohľad „čo stávkovka ponúka“ pre záložku Kurzy a arbitráž – deterministicky a bez domýšľania identity:

  zápas   kľúč = ID zápasu u stávkovky (kontrakt: ID dáva stávkovka, nie zberač). Rôzne ID sa nikdy nezlúčia
          (možné duplicity len hlási diagnostika). To isté ID s rozdielnym športom/domácim/hosťom v dostupných
          prúdoch = `identity_conflict` – zápas do arbitráže nejde vôbec.
  LIVE    prechod do LIVE je nevratný (ako bridge): ak zápas ako živý hlási hociktorý prúd, prematch stav
          ostatných sa nepoužije (`live_elsewhere`). Skladajú sa len prúdy v rovnakom režime.
  hlavička  stav zápasu (skóre, čas, odkaz) z prúdu s najnovším potvrdením, potom vyššia priorita servera,
          potom menšie ID prúdu.
  trh     zjednotenie podľa ID trhu u stávkovky. Trh sa berie celý z jedného prúdu (výbery sa nemiešajú):
          najnovšie potvrdenie, potom priorita, potom ID prúdu. Čerstvosť má prednosť pred prioritou – starší
          kurz nesmie prebiť novší stav (napr. pozastavenie). Rozdielny význam (Semantics) alebo rola výberu
          v kópiách = konflikt, trh sa vyradí. Chýbajúci trh v inom prúde nič nedokazuje (prúd mohol zbierať
          len časť ponuky ani pri `complete=True`); vyradí sa len trh, ktorý iný prúd preukázateľne STIAHOL
          (zmazal ho dávkou) neskôr, než bola potvrdená víťazná kópia (`withdrawn_in_newer`).
  dostupnosť  skladajú sa len prúdy použiteľné podľa store (medzera, health, ttl) a zároveň dostupné podľa
          producenta (spojenie, bye, aktuálny beh). Nepoužiteľný prúd nič neprebije ani nedoplní.
  bodová      `authority` (publikačná kontrola) vracia nosič a deadline práve víťaznej kópie jedného trhu –
          hlavička má vlastný deadline, takže sa trh neoveruje platnosťou hlavičkového prúdu. Rovnaké
          pravidlá ako skladanie (žiadna druhá konvencia), bez memo: bodový stav sa musí prepočítať.

Kurzy majú vždy bookmaker = stávkovka, takže dva prúdy tej istej stávkovky nikdy netvoria arbitráž medzi sebou.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType

from ..ingestion import bridge
from ..ingestion.contract import Fixture, Market
from ..ingestion.store import SourceView


_EMPTY_MAP: Mapping = MappingProxyType({})


@dataclass(frozen=True, slots=True)
class Stream:
    view: SourceView
    available: bool                 # store usable a producent dostupný
    why: tuple[str, ...]            # prečo nie
    priority: int = 0

    @property
    def id(self) -> str:
        return self.view.source


@dataclass(slots=True)
class Resolution:
    fid: str
    live: bool
    entries: list = field(default_factory=list)     # [(Stream, Fixture)] všetkých nosičov (aj nedostupných)
    fixture: Fixture | None = None                  # zložený zápas pre arbitráž; None = vyradený celý
    header: str | None = None                       # prúd hlavičky (a predvolený prúd trhov)
    deadline: float | None = None                   # dokedy platí prúd hlavičky
    reason: str | None = None                       # dôvod vyradenia zápasu
    detail: str | None = None
    origin: Mapping[str, tuple[str, float | None]] = field(default_factory=lambda: _EMPTY_MAP)
    markets: Mapping[str, dict] = field(default_factory=lambda: _EMPTY_MAP)  # len pri viacerých nosičoch: trh -> {stream, reason, ...}


@dataclass(slots=True)
class Authority:
    """Víťazná kópia zápasu (`market_id=None` = hlavička) alebo jedného trhu – pre bodovú kontrolu."""
    fixture: Fixture | None = None                  # pôvodná hlavička prúdu, ktorému patrí vybraný trh
    stream: Stream | None = None                    # nosič: hlavička zápasu alebo trh
    market: Market | None = None
    deadline: float | None = None                   # platnosť nosiča; hlavička a trh ju majú vlastnú
    token: tuple | None = None
    reason: str | None = None                       # prečo autorita nie je
    composite: Fixture | None = None                # zjednotená ponuka pre kontrolu kolízií trhov


def _ident(fx: Fixture) -> tuple:
    return fx.sport, (fx.home or "").casefold(), (fx.away or "").casefold()


def _identity_clash(a: tuple, b: tuple) -> bool:
    return any(x and y and x != y for x, y in zip(a, b))


def _rank(at: float, s: Stream) -> tuple:
    return -at, -s.priority, s.id


def _conflict(copies: list[tuple[Stream, Fixture, Market]]) -> tuple[str, str] | None:
    first = copies[0][2]
    roles = {}
    for s, _fx, m in copies:
        if m.semantics != first.semantics:
            return "semantics_conflict", f"{copies[0][0].id} vs {s.id}"
        for sel in m.selections:
            if roles.setdefault(sel.id, sel.role) != sel.role:
                return "selection_conflict", f"výber {sel.id}: {roles[sel.id]} vs {sel.role} ({s.id})"
    return None


# (prúd, zápas) -> trh -> (trh, kedy ho prúd zmazal); dôkaz stiahnutia z trackera
Gone = Callable[[str, str], "Mapping[str, tuple[Market, float]] | None"]


def resolve_fixture(fid: str, entries: list[tuple[Stream, Fixture]], memo: dict | None = None,
                    gone: Gone | None = None) -> Resolution:
    """`entries` = každý prúd, ktorý zápas nesie (aj nepoužiteľný – kvôli nevratnému LIVE a prehľadu).
    `memo` (fid -> (kľúč, Resolution)): nezmenené vstupy = ten istý výsledok aj ten istý objekt zápasu (cache mosta).
    Dôkaz stiahnutia pribúda len s novou dávkou prúdu (nový objekt zápasu); jeho vypršanie v trackeri výsledok
    nezmení, kým sa niečo nezmení – vyradenie trvá dlhšie, nikdy kratšie."""
    if len(entries) == 1:
        s0, fx0 = entries[0]
        sv = s0.view
        sid = s0.id
        revs = getattr(sv, "fixture_revisions", None)
        rev = revs.get(fid) if revs is not None else None
        hit = memo.get(fid) if memo is not None else None
        if hit is not None:
            hkey = hit[0]
            if (len(hkey) == 1
                    and (k0 := hkey[0])[0] == sid
                    and k0[1] == rev
                    and k0[2] == s0.available
                    and k0[3] == s0.why
                    and k0[4] == s0.priority
                    and hit[1].entries[0][1] is fx0):
                res = hit[1]
                dl0 = sv.deadline
                if rev is not None:
                    if res.header is None or (res.deadline == dl0 and not res.origin and res.entries[0][0] is s0):
                        if len(res.entries) == 1 and res.entries[0][0] is s0:
                            return res
                    new_dl = dl0 if res.header is not None else res.deadline
                    new_origin = {mid: (osid, dl0) for mid, (osid, _d) in res.origin.items()} if (res.header is not None and res.origin) else res.origin
                    res = Resolution(res.fid, res.live, entries, res.fixture, res.header, new_dl,
                                     res.reason, res.detail, new_origin, res.markets)
                else:
                    res.entries = entries
                    if res.header is not None:
                        res.deadline = dl0
                        if res.origin:
                            res.origin = {mid: (osid, dl0) for mid, (osid, _d) in res.origin.items()}
                memo[fid] = (hkey, res)
                return res
        res = _resolve(fid, entries, gone)
        if memo is not None:
            memo[fid] = (((sid, rev, s0.available, s0.why, s0.priority),), res)
        return res
    if len(entries) > 1:
        entries = sorted(entries, key=lambda e: e[0].id)
    key = tuple((s.id, (getattr(s.view, "fixture_revisions", None) or {}).get(fid), s.available, s.why, s.priority)
                for s, _ in entries)
    hit = memo.get(fid) if memo is not None else None
    if hit is not None and hit[0] == key and all(
            old is fx for (_, old), (_, fx) in zip(hit[1].entries, entries)):
        # Staršie čítanie nesmie dostať nový deadline. Bez revízií ostáva pôvodný mutable režim.
        res = hit[1]
        if any(row[1] is not None for row in key):
            if res.header is not None:
                dl = {s.id: s.view.deadline for s, _fx in entries}
                new_dl = dl[res.header]
                new_origin = {mid: (sid, dl[sid]) for mid, (sid, _d) in res.origin.items()} if res.origin else res.origin
            else:
                new_dl, new_origin = res.deadline, res.origin
            res = Resolution(res.fid, res.live, entries, res.fixture, res.header, new_dl,
                             res.reason, res.detail, new_origin, res.markets)
        else:
            res.entries = entries
            if res.header is not None:
                dl = {s.id: s.view.deadline for s, _fx in entries}
                res.deadline = dl[res.header]
                if res.origin:
                    res.origin = {mid: (sid, dl[sid]) for mid, (sid, _d) in res.origin.items()}
        memo[fid] = (key, res)  # staré entries držia celý SourceView
        return res
    res = _resolve(fid, entries, gone)
    if memo is not None:
        memo[fid] = (key, res)
    return res


def _resolve(fid: str, entries: list[tuple[Stream, Fixture]], gone: Gone | None) -> Resolution:
    res = Resolution(fid, any(fx.live for _s, fx in entries), entries)
    usable = [(s, fx) for s, fx in entries if s.available]
    if not usable:
        res.reason, res.detail = "no_available_stream", "; ".join(f"{s.id}: {', '.join(s.why)}" for s, _f in entries)
        return res
    for i, (s, fx) in enumerate(usable):
        for s2, fx2 in usable[i + 1:]:
            if _identity_clash(_ident(fx), _ident(fx2)):
                res.reason, res.detail = "identity_conflict", f"{s.id} {_ident(fx)} vs {s2.id} {_ident(fx2)}"
                return res
    live = any(fx.live for _s, fx in usable)
    if res.live and not live:
        res.reason = "live_elsewhere"
        return res
    cands = [(s, fx) for s, fx in usable if fx.live == live]
    hs, hfx = min(cands, key=lambda c: _rank(c[1].confirmed_at, c[0]))
    res.header, res.deadline = hs.id, hs.view.deadline
    if len(cands) == 1:                              # bežný prípad: jediný nosič, zápas sa berie celý
        res.fixture = hfx
        return res
    copies: dict[str, list[tuple[Stream, Fixture, Market]]] = {}
    res.markets = {}
    for s, fx in cands:
        for m in fx.markets:
            copies.setdefault(m.id, []).append((s, fx, m))
    removed = {s.id: (gone(s.id, fid) or {}) for s, _fx in cands} if gone is not None else {}
    chosen = []
    origin_dict: dict | None = None
    for mid, cs in copies.items():
        ws, wfx, wm = min(cs, key=lambda c: _rank(c[2].confirmed_at or c[1].confirmed_at, c[0]))
        at = wm.confirmed_at or wfx.confirmed_at
        row = {"stream": ws.id, "reason": None, "detail": None, "copies": [c[0].id for c in cs]}
        res.markets[mid] = row
        bad = _conflict(cs)
        if bad is None:
            mine = {c[0].id for c in cs}
            later = [(g[mid][1], sid) for sid, g in removed.items() if sid not in mine and mid in g and g[mid][1] > at]
            if later:
                bad = "withdrawn_in_newer", max(later)[1]
        if bad:
            row["reason"], row["detail"] = bad
            continue
        if ws is not hs:
            if origin_dict is None:
                origin_dict = {}
            origin_dict[mid] = (ws.id, ws.view.deadline)
        chosen.append((ws, wfx, wm))
    if origin_dict is not None:
        res.origin = origin_dict
    head_ids = [m.id for m in hfx.markets]
    if all(s is hs for s, _fx, _m in chosen) and len(chosen) == len(head_ids):
        markets = hfx.markets                        # bežný prípad: jeden prúd, zápas sa nemení (cache mosta)
    else:
        order = {mid: i for i, mid in enumerate(head_ids)}
        chosen.sort(key=lambda c: (c[2].id not in order, order.get(c[2].id, 0), c[0].id, c[2].id))
        # trh z iného prúdu si nesie potvrdenie a max. vek svojho zápasu (hlavička patrí inému prúdu)
        markets = tuple(m if s is hs else replace(m, confirmed_at=m.confirmed_at or fx.confirmed_at,
                                                  max_age=m.max_age or fx.max_age) for s, fx, m in chosen)
    res.fixture = hfx if markets is hfx.markets else replace(hfx, markets=markets)
    return res


def authority(fid: str, entries: list[tuple[Stream, Fixture]], market_id: str | None = None,
              gone: Gone | None = None) -> Authority:
    """Kto je práve teraz autorita zápasu (`market_id=None` = hlavička) alebo jedného trhu.
    Rovnaké pravidlá ako skladanie (`_resolve`), ale bez memo: bodový stav sa musí prepočítať.
    `deadline`/`token` patria nosičovi trhu, nie hlavičke – trh z doplnkového prúdu sa neoveruje
    platnosťou hlavičky. `reason` = prečo autorita nie je (trh vyradený, konflikt, žiadny prúd)."""
    if len(entries) > 1:
        entries = sorted(entries, key=lambda e: e[0].id)
    res = _resolve(fid, entries, gone)
    if res.fixture is None:
        return Authority(reason=res.reason)
    if market_id is None:
        stream_id, deadline, market = res.header, res.deadline, None
    else:
        row = res.markets.get(market_id)
        if row is not None and row["reason"]:
            return Authority(fixture=res.fixture, reason=row["reason"])
        market = next((m for m in res.fixture.markets if m.id == market_id), None)
        if market is None:
            return Authority(fixture=res.fixture, reason="market_missing")
        stream_id, deadline = res.origin.get(market_id, (res.header, res.deadline))
    carrier = next(((s, fx) for s, fx in entries if s.id == stream_id), None)
    if carrier is None:
        return Authority(fixture=res.fixture, reason="no_stream")
    stream, native = carrier
    return Authority(native, stream, market, deadline, (stream.view.fixture_tokens or {}).get(fid),
                     composite=res.fixture)


def resolve(streams: list[Stream], memo: dict | None = None, gone: Gone | None = None) -> dict[str, Resolution]:
    if not streams:
        if memo is not None and memo:
            memo.clear()
        return {}
    if len(streams) == 1:
        s0 = streams[0]
        sv = s0.view
        sid = s0.id
        avail = s0.available
        why = s0.why
        prio = s0.priority
        dl0 = sv.deadline
        revs = getattr(sv, "fixture_revisions", None)
        has_revs = revs is not None
        no_avail_detail = None if avail else f"{sid}: {', '.join(why)}"
        out: dict[str, Resolution] = {}
        dup_fid = False
        memo_get = memo.get if memo is not None else None
        for fx in sv.fixtures:
            fid = fx.id
            if fid in out:
                dup_fid = True
                break
            rev = revs.get(fid) if has_revs else None
            if memo_get is not None:
                hit = memo_get(fid)
                if hit is not None:
                    hkey = hit[0]
                    if (len(hkey) == 1
                            and (k0 := hkey[0])[0] == sid
                            and k0[1] == rev
                            and k0[2] == avail
                            and k0[3] == why
                            and k0[4] == prio
                            and hit[1].entries[0][1] is fx):
                        res = hit[1]
                        if rev is not None:
                            if res.header is None or (res.deadline == dl0 and not res.origin and res.entries[0][0] is s0):
                                if len(res.entries) == 1 and res.entries[0][0] is s0:
                                    out[fid] = res
                                    continue
                            new_dl = dl0 if res.header is not None else res.deadline
                            new_origin = ({mid: (osid, dl0) for mid, (osid, _d) in res.origin.items()}
                                          if (res.header is not None and res.origin) else res.origin)
                            res = Resolution(res.fid, res.live, [(s0, fx)], res.fixture, res.header, new_dl,
                                             res.reason, res.detail, new_origin, res.markets)
                        else:
                            res.entries = [(s0, fx)]
                            if res.header is not None:
                                res.deadline = dl0
                                if res.origin:
                                    res.origin = {mid: (osid, dl0) for mid, (osid, _d) in res.origin.items()}
                        memo[fid] = (hkey, res)
                        out[fid] = res
                        continue
            if avail:
                res = Resolution(fid, fx.live, [(s0, fx)], fx, sid, dl0)
            else:
                res = Resolution(fid, fx.live, [(s0, fx)], None, None, None, "no_available_stream", no_avail_detail)
            if memo is not None:
                memo[fid] = (((sid, rev, avail, why, prio),), res)
            out[fid] = res
        if not dup_fid:
            if memo is not None and len(memo) > len(out):
                for fid in [f for f in memo if f not in out]:
                    del memo[fid]
            return out
    by_fid: dict[str, list[tuple[Stream, Fixture]]] = {}
    for s in streams:
        for fx in s.view.fixtures:
            by_fid.setdefault(fx.id, []).append((s, fx))
    out = {fid: resolve_fixture(fid, entries, memo, gone) for fid, entries in by_fid.items()}
    if memo is not None and len(memo) > len(out):
        for fid in [f for f in memo if f not in out]:
            del memo[fid]
    return out


def export(resolutions: dict[str, Resolution], bookmaker: str, live: bool, now: float,
           sports: frozenset[str] | None = None, static: dict | None = None):
    """Ako bridge.export, ale nad zloženými zápasmi; každý kurz nesie prúd svojho trhu (trace) a jeho deadline."""
    rep = bridge.Report(bookmaker, live, now)
    events, memo = [], {}
    cache = static if static is not None else {}, memo
    # Iba úspešné kľúče (šport, celý význam) v jednom PREMATCH exporte.
    # Dostupnosť, pôvod, časy a kolízie sa vždy posudzujú pre konkrétny zápas.
    market_keys = None if live else {}
    last_sv = None
    last_ftoks = None
    last_frevs = None
    for r in resolutions.values():
        if r.fixture is None:
            if r.live == live:
                rep.fixture_rejections[r.reason] += 1
            continue
        fx = r.fixture
        if fx.live != live:
            continue
        rep.fixtures += 1
        if r.markets:
            rep.market_rejections.update(row["reason"] for row in r.markets.values() if row["reason"])
        if sports is not None and fx.sport and fx.sport not in sports:
            rep.markets += len(fx.markets)
            rep.fixture_rejections["sport_filtered"] += 1
            continue
        if len(r.entries) == 1 and not r.origin:
            sv = r.entries[0][0].view
            if sv is not last_sv:
                last_sv = sv
                last_ftoks = getattr(sv, "fixture_tokens", None)
                last_frevs = getattr(sv, "fixture_revisions", None)
            token = last_ftoks.get(r.fid) if last_ftoks else None
            revision = last_frevs.get(r.fid) if last_frevs else None
            origins = None
        else:
            tokens = {stream.id: (getattr(stream.view, "fixture_tokens", None) or {}).get(r.fid)
                      for stream, _ in r.entries}
            origins = ({mid: (source, deadline, tokens[source]) for mid, (source, deadline) in r.origin.items()}
                       if r.origin else None)
            token = tokens.get(r.header)
            revision = next(((getattr(s.view, "fixture_revisions", None) or {}).get(r.fid)
                             for s, _ in r.entries if s.id == r.header), None)
        ev = bridge._event(fx, r.header, bookmaker, now, rep, r.deadline, origin=origins,
                           token=token, revision=revision, cache=cache, market_keys=market_keys)
        if ev is not None:
            events.append(ev)
    if static is not None:
        if static:
            static.clear()
        if memo:
            static.update(memo)
    rep.events = len(events)
    return events, rep
