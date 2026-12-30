"""Zrkadlo prijatých dávok jednej stávkovky: z po sebe idúcich stavov zápasu odvodí kanál zmien, pohyby kurzov,
nové a odstránené trhy.

Porovnávame validované stavy zo store, aj keď delta nesie iba potvrdenia jednotlivých trhov.
Pri nezmenenej ponuke otvoreného zápasu počítame potvrdené výbery bez stavby indexu výberov.
Medziľahlé tiky medzi dvoma stiahnutiami sa zlejú do jednej zmeny – inšpektor nevidí viac, než
koľko zberač exportuje. Každý záznam sa serializuje raz: ide do pamäťového okna RECENT_MAX (rýchle SSE)
a do trvalej histórie stávkovky (history.History). Odstránené trhy a zápasy drží GONE_SEC (max. GONE_MAX
trhov na zápas).
"""
from __future__ import annotations

import json
import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace

from ..ingestion.contract import (CLOCK_AHEAD_SEC, CLOSED, OPEN, SNAPSHOT, SUSPENDED, Batch, Fixture, Market,
                                  Selection, valid_price)
from ..ingestion.store import APPLIED, GAP, REJECTED, _clone_fixture
from .history import History
from .quality import MinuteCounts, market_time

_INF = math.inf
_encode_event = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), default=str).encode

RECENT_MAX = 5000
GONE_SEC = 1800.0
GONE_MAX = 300

Key = tuple[str, str, str]          # (bookmaker, source, fixture_id)


@dataclass(slots=True)
class Track:
    fx: Fixture
    first_seen: float | None                # None = bol už v prvej snímke zdroja (kedy pribudol, nevieme)
    removed_at: float | None = None
    removed_why: str | None = None
    mseen: dict[str, float] = field(default_factory=dict)              # trh pribudol neskôr -> čas pozorovania
    sseen: dict[tuple[str, str], float] = field(default_factory=dict)
    moves: dict[tuple[str, str], tuple] = field(default_factory=dict)  # (trh, výber) -> (starý, nový, kedy)
    mstat: dict[str, tuple[str, float]] = field(default_factory=dict)  # trh -> (predošlý stav, kedy sa zmenil)
    gone: dict[str, tuple[Market, float]] = field(default_factory=dict)
    sgone: dict[tuple[str, str], tuple[Selection, float]] = field(default_factory=dict)
    raw_at: float = 0.0                     # kedy prišla posledná dávka s týmto zápasom
    quality_complete: bool = False


@dataclass(slots=True)
class SourceState:
    epoch: str | None = None
    seq: int | None = None
    baseline: bool = False
    gap: bool = False
    usable: bool | None = None
    reachable: bool = True
    valid_until: float = 0.0
    counters: dict = field(default_factory=lambda: {"snapshots": 0, "resyncs": 0, "gaps": 0, "deltas": 0,
                                                    "unreachable": 0})
    quality: dict[bool, MinuteCounts] = field(default_factory=dict)
    quality_since: float | None = None

    def reset_quality(self, now=None) -> None:
        self.quality_since = now
        for counts in self.quality.values():
            counts.reset(now)

    def counts(self, live, now):
        counts = self.quality.get(live)
        if counts is None:
            counts = self.quality[live] = MinuteCounts()
            counts.reset(self.quality_since)
        return counts


def _complete(fx: Fixture) -> bool:
    return fx.complete and (fx.declared_markets is None or fx.declared_markets == len(fx.markets))


def _label(fx: Fixture) -> str:
    return fx.name or " – ".join(x for x in (fx.home, fx.away) if x) or fx.id


class Tracker:
    def __init__(self, history: History, clock=time.time, recent: int = RECENT_MAX):
        self._clock = clock
        self.history = history
        self.epoch = history.epoch                  # po čistom reštarte kanál pokračuje
        self._cond = threading.Condition()          # RLock: hub pod ním zapisuje store aj tracker naraz
        self.lock = self._cond
        self._recent: deque[tuple[int, str]] = deque(maxlen=recent)
        self._seq = history.last_q
        self.tracks: dict[Key, Track] = {}
        self.sources: dict[tuple[str, str], SourceState] = {}
        self.version = 0                    # zmena štruktúry (zápas pribudol/zmizol/LIVE/stav) – strom stačí obnoviť vtedy

    # ------------------------------------------------------------------ kanál

    @property
    def seq(self) -> int:
        return self._seq

    def _emit(self, kind: str, t: float, bk: str, src: str, fx: Fixture | None = None, m: Market | None = None,
              s: Selection | None = None, old=None, new=None, rs: bool = False, msg: str | None = None) -> None:
        q = self._seq + 1
        e = {"q": q, "t": round(t, 3), "k": kind, "b": bk, "s": src}
        if fx is not None:
            e.update(f=fx.id, e=_label(fx), sp=fx.sport or fx.sport_raw, c=fx.competition, l=fx.live)
            origin = m or fx
            if origin.observed_at:
                e["ot"] = origin.observed_at
            if origin.source_ts:
                e["st"] = origin.source_ts
        if m is not None:
            e.update(m=m.id, mn=m.name)
        if s is not None:
            e.update(si=s.id, sn=s.name)
        if old is not None:
            e["o"] = old
        if new is not None:
            e["n"] = new
        if rs:
            e["rs"] = True
        if msg:
            e["x"] = msg
        j = _encode_event(e)
        if self.history.add((q, e["t"], kind, src, e.get("f"), e.get("sp"),
                             None if fx is None else int(bool(fx.live)), j)):
            self._seq = q
            self._recent.append((q, j))

    def since(self, after: int, limit: int = 500) -> tuple[list[str], bool, int]:
        """Záznamy (JSON) so seq > after, najstaršie prvé; strata alebo kurzor za koncom; posledné seq.
        Nedávne idú z pamäte, staršie (dobiehanie po odpojení) z trvalej histórie."""
        with self._cond:
            if after >= self._seq:
                return [], after > self._seq, self._seq
            if self._recent and after + 1 >= self._recent[0][0]:
                i = after + 1 - self._recent[0][0]
                rows = [self._recent[k][1] for k in range(i, min(len(self._recent), i + limit))]
                # _recent obsahuje iba aktuálny beh, hranica môže byť tesne pred ním.
                return rows, after in self.history.breaks, after + len(rows)
        rows = self.history.since(after, limit)     # súvislý úsek; prvý za stratou = retencia alebo diera
        if rows:
            lost = rows[0][0] > after + 1 or after in self.history.breaks
            return [j for _q, j in rows], lost, rows[-1][0]
        with self._cond:                            # na disku ani vo fronte nič: zvyšok je len v pamäti alebo stratený
            nxt = self._recent[0][0] - 1 if self._recent else self._seq
        return [], nxt > after, max(after, nxt)

    def wait(self, after: int, timeout: float) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: self._seq > after, timeout)

    def page(self, before: int | None, limit: int, kinds: set[str] | None = None, fixture: str | None = None,
             sport: str | None = None, live: bool | None = None, source: str | None = None) -> list[str]:
        """História od najnovších (stránkovanie posúvaním `before`), z trvalej histórie stávkovky."""
        rows = self.history.page(before, limit, kinds, fixture, sport, live, source)
        # Zostupná stránka: označ prvý viditeľný riadok na staršej strane hranice
        # aj keď filter vynechal jej susedov. Uložený JSON ostáva nezmenený.
        breaks = sorted(q for q in self.history.breaks if before is None or q < before)
        out = []
        for q, j in rows:
            if breaks and q <= breaks[-1]:
                j = _encode_event({**json.loads(j), "gap_after": True})
                while breaks and q <= breaks[-1]:
                    breaks.pop()
            out.append(j)
        return out

    # ------------------------------------------------------------------ príjem dávok

    def source_event(self, bk: str, src: str, kind: str, msg: str) -> None:
        """Udalosť prenosu bez dávky (nedostupný export, chyba čítania)."""
        with self._cond:
            st = self.sources.setdefault((bk, src), SourceState())
            if kind == "src_unreachable":
                if not st.reachable:
                    return
                st.reachable = False
                st.counters["unreachable"] += 1
                st.reset_quality()
            elif kind == "src_reachable":
                if st.reachable:
                    return
                st.reachable = True
                st.reset_quality()
            self._emit(kind, self._clock(), bk, src, msg=msg)
            self.version += 1
            self._cond.notify_all()

    def interrupt_quality(self, bookmaker: str, source: str) -> None:
        with self._cond:
            if st := self.sources.get((bookmaker, source)):
                st.reset_quality()

    def ingest(self, b: Batch, status: str, validated: dict[str, Fixture | None]) -> None:
        with self._cond:
            t = self._clock()
            st = self.sources.setdefault((b.bookmaker, b.source), SourceState())
            if status in (GAP, REJECTED):
                if not st.gap:
                    st.gap = True
                    st.reset_quality()
                    st.counters["gaps"] += 1
                    self._emit("src_gap", t, b.bookmaker, b.source,
                               msg=f"{'odmietnutá dávka' if status == REJECTED else 'medzera v sekvencii'} "
                                   f"{b.epoch}/{b.after}->{b.seq}; čaká sa na novú snímku")
                    self._cond.notify_all()
                return
            if status != APPLIED:
                return
            received = min(t, b.at) if b.at > 0 else t
            usable = b.health.usable and t <= received + b.health.ttl and st.reachable
            restart_window = (usable and b.kind != SNAPSHOT and
                              (st.quality_since is None or t > st.valid_until))
            if not usable or restart_window:
                st.reset_quality()
            st.valid_until = received + b.health.ttl
            stripped = {f.id for f in b.fixtures if validated.get(f.id) is not f}
            if b.kind == SNAPSHOT:
                self._snapshot(b, st, t, validated, usable, stripped)
            else:
                st.counters["deltas"] += 1
                self._delta(b, t, validated, stripped)
                if restart_window:
                    st.reset_quality(t)
            if st.usable is not None and st.usable != b.health.usable:
                kind = "src_usable" if b.health.usable else "src_unusable"
                self._emit(kind, t, b.bookmaker, b.source, msg="; ".join(b.health.reasons) or b.health.state)
                self.version += 1
            st.usable = b.health.usable
            st.epoch, st.seq = b.epoch, b.seq
            self._cond.notify_all()

    def _snapshot(self, b: Batch, st: SourceState, t: float, validated: dict[str, Fixture | None],
                  usable: bool, stripped: set[str]) -> None:
        bk, src = b.bookmaker, b.source
        st.counters["snapshots"] += 1
        fresh = {fid: fx for fid, fx in validated.items() if fx is not None}
        self.version += 1
        st.gap = False
        st.reset_quality(t if usable else None)
        if usable:
            for live in {fx.live for fx in fresh.values()}:
                st.counts(live, t)
        if not st.baseline:
            st.baseline = True
            for fid, fx in fresh.items():
                self.tracks[(bk, src, fid)] = Track(
                    fx, None, raw_at=t, quality_complete=fid not in stripped and _complete(fx))
            note = (f"; história do #{self.history.restored} je z predošlého behu inšpektora – zmeny počas jeho "
                    f"vypnutia nie sú známe" if self.history.restored else "")
            self._emit("src_snapshot", t, bk, src, msg=f"prvá snímka: {len(fresh)} zápasov, epocha {b.epoch}{note}")
            return
        st.counters["resyncs"] += 1
        why = "reštart zdroja (nová epocha)" if b.epoch != st.epoch else "obnova po medzere / novom kurzore"
        self._emit("src_resync", t, bk, src, msg=f"{why}: snímka {len(fresh)} zápasov; zmeny nižšie sú rozdiel "
                                                   f"voči poslednému známemu stavu")
        for fid, fx in fresh.items():
            self._upsert(bk, src, fx, t, rs=True, stripped=fid in stripped)
        for (kb, ks, fid), tr in list(self.tracks.items()):
            if kb == bk and ks == src and tr.removed_at is None and fid not in fresh:
                self._remove(tr, bk, src, t, "chýba v novej snímke", rs=True)

    def _delta(self, b: Batch, t: float, validated: dict[str, Fixture | None], stripped: set[str]) -> None:
        bk, src = b.bookmaker, b.source
        state = self.sources[(bk, src)]
        for fid in b.removed:
            tr = self.tracks.get((bk, src, fid))
            if tr is not None and tr.removed_at is None:
                q = state.counts(tr.fx.live, t)
                q.add(t, "market_removed", len(tr.fx.markets))
                q.add(t, "selection_removed", sum(len(m.selections) for m in tr.fx.markets))
                self._remove(tr, bk, src, t, "zdroj zápas odstránil")
        for fid, at in b.confirmed:
            if fid in validated:
                continue
            tr = self.tracks.get((bk, src, fid))
            if tr is not None and tr.removed_at is None and at > tr.fx.confirmed_at:
                f = tr.fx
                if state.quality_since is not None and f.status == OPEN and at <= t + CLOCK_AHEAD_SEC:
                    q = state.counts(f.live, t)
                    n = 0
                    all_refreshed = tr.quality_complete
                    for m in f.markets:
                        if m.status != OPEN:
                            continue
                        if m.confirmed_at is None:
                            for s in m.selections:
                                if s.status == OPEN and s.price is not None:
                                    n += 1
                        elif all_refreshed:
                            for s in m.selections:
                                if s.status == OPEN and s.price is not None:
                                    all_refreshed = False
                                    break
                    q.add(t, "unchanged", n)
                    q.add(t, "confirmed_selections", n)
                    if n and all_refreshed:
                        q.add(t, "refreshed")
                tr.fx = _clone_fixture(f, confirmed_at=at)
        for fid, fx in validated.items():
            if fx is None:
                tr = self.tracks.get((bk, src, fid))
                if tr is not None and tr.removed_at is None:
                    self._remove(tr, bk, src, t, "zápas porušuje kontrakt – store ho vyradil")
            else:
                self._upsert(bk, src, fx, t, stripped=fid in stripped)

    def _remove(self, tr: Track, bk: str, src: str, t: float, why: str, rs: bool = False) -> None:
        tr.removed_at, tr.removed_why = t, why
        self.version += 1
        self._emit("event_removed", t, bk, src, tr.fx, rs=rs, msg=why)

    def _upsert(self, bk: str, src: str, fx: Fixture, t: float, rs: bool = False, *, stripped=False) -> None:
        complete = not stripped and _complete(fx)
        key = (bk, src, fx.id)
        tr = self.tracks.get(key)
        if tr is None or tr.removed_at is not None:
            back = tr is not None
            previous = tr.fx if back else None
            tr = self.tracks[key] = Track(fx, t, raw_at=t) if not back else replace(
                tr, fx=fx, removed_at=None, removed_why=None, raw_at=t)
            tr.quality_complete = complete
            self.version += 1
            if not rs and self.sources[(bk, src)].quality_since is not None:
                q = self.sources[(bk, src)].counts(fx.live, t)
                if not back:
                    q.add(t, "event_new")
                    q.add(t, "market_new", len(fx.markets))
                    q.add(t, "selection_new", sum(len(m.selections) for m in fx.markets))
            self._emit("event_new", t, bk, src, fx, rs=rs, msg="znovu v ponuke" if back else
                       f"{len(fx.markets)} trhov")
            if previous is not None:
                # Poznáme len rozdiel dvoch snímok. Chýbajúci trh nesmie ožiť zo staršej kópie iného prúdu.
                self._diff(tr, previous, fx, bk, src, t, rs=True, complete=complete)
            return
        old, tr.fx, tr.raw_at = tr.fx, fx, t
        self._diff(tr, old, fx, bk, src, t, rs, complete)
        tr.quality_complete = complete

    # ------------------------------------------------------------------ porovnanie stavov

    def _diff(self, tr: Track, old: Fixture, new: Fixture, bk: str, src: str, t: float, rs: bool,
              complete: bool) -> None:
        state = self.sources[(bk, src)]
        q = state.counts(new.live, t) if not rs and old.live == new.live and state.quality_since is not None else None

        def emit(kind, m=None, s=None, o=None, n=None, msg=None):
            self._emit(kind, t, bk, src, new, m, s, o, n, rs, msg)
            if q is None:
                return
            if kind in ("market_removed", "sel_removed") and not complete:
                return  # Chýbajúci riadok čiastočného detailu nepotvrdzuje stiahnutie ponuky.
            if kind in ("market_new", "sel_new") and not tr.quality_complete:
                return  # Návrat položky po čiastočnom detaile nie je dôkaz prírastku.
            if kind in ("market_new", "market_removed"):
                q.add(t, kind)
                q.add(t, "selection_new" if kind == "market_new" else "selection_removed", len(m.selections))
            elif kind == "market_suspended":
                q.add(t, kind)
                q.add(t, "selection_suspended", sum(s.offered for s in m.selections))
            elif kind in ("sel_new", "sel_removed"):
                q.add(t, "selection_new" if kind == "sel_new" else "selection_removed")
            elif kind == "sel_status" and n == SUSPENDED and m.status != SUSPENDED:
                q.add(t, "selection_suspended")
        if old.live != new.live:
            self.version += 1
            emit("event_live", o="PREMATCH" if not old.live else "LIVE", n="LIVE" if new.live else "PREMATCH")
        if old.status != new.status:
            self.version += 1
            emit("event_status", o=old.status, n=new.status)
        if old.score != new.score:
            emit("event_score", o=old.score, n=new.score)
        if old.start != new.start:
            emit("event_start", o=old.start, n=new.start)
        if old.markets is new.markets and (q is None or new.confirmed_at <= old.confirmed_at):
            return
        unchanged = confirmed = 0
        can_advance = q is not None and new.status == OPEN
        complete_refresh = complete and new.status == OPEN
        limit_ahead = t + CLOCK_AHEAD_SEC
        if can_advance:
            same_fx_confirm = (
                new.confirmed_at == old.confirmed_at
                and new.complete == old.complete
                and new.observed_at == old.observed_at
                and new.extra == old.extra
            )
            nca = new.confirmed_at
            new_fx_ca = nca if (type(nca) is float and 0.0 < nca < _INF and not new.extra) else None
            oca = old.confirmed_at
            old_fx_ca = oca if (type(oca) is float and 0.0 < oca < _INF and not old.extra) else None
        else:
            same_fx_confirm = True
            new_fx_ca = old_fx_ca = None
        # Po validácii v store sú ID jedinečné. Po pop ostanú iba odstránené položky.
        om = {m.id: m for m in old.markets}
        for m in new.markets:
            o = om.pop(m.id, None)
            if o is m:
                if not can_advance or m.status != OPEN or m.confirmed_at is not None or same_fx_confirm:
                    advancing = False
                else:
                    me = m.extra
                    if new_fx_ca is not None and (not me or (type(me) is dict and me.get("confirmed_by_fixture") is True and me.get("unconfirmed") is not True)):
                        mt_new = new_fx_ca
                    else:
                        mt_new = market_time(new, m)
                    if 0 < mt_new <= limit_ahead:
                        if old_fx_ca is not None and (not me or (type(me) is dict and me.get("confirmed_by_fixture") is True and me.get("unconfirmed") is not True)):
                            mt_old = old_fx_ca
                        else:
                            mt_old = market_time(old, o)
                        advancing = mt_new > mt_old
                    else:
                        advancing = False
                if advancing:
                    n = 0
                    for s in m.selections:
                        if s.status == OPEN and s.price is not None:
                            n += 1
                    confirmed += n
                    if old.status == OPEN:
                        unchanged += n
                elif q is not None and complete_refresh and m.status == OPEN:
                    for s in m.selections:
                        if s.status == OPEN and s.price is not None:
                            complete_refresh = False
                            break
                continue
            if can_advance and m.status == OPEN:
                mc = m.confirmed_at
                if type(mc) is float and 0.0 < mc < _INF:
                    mt_new = mc
                elif mc is None and new_fx_ca is not None and (
                        not (me := m.extra) or (type(me) is dict and me.get("confirmed_by_fixture") is True
                                                and me.get("unconfirmed") is not True)):
                    mt_new = new_fx_ca
                else:
                    mt_new = market_time(new, m)
                if 0 < mt_new <= limit_ahead:
                    if o is None:
                        advancing = tr.quality_complete
                    else:
                        oc = o.confirmed_at
                        if type(oc) is float and 0.0 < oc < _INF:
                            mt_old = oc
                        elif oc is None and old_fx_ca is not None and (
                                not (oe := o.extra) or (type(oe) is dict and oe.get("confirmed_by_fixture") is True
                                                        and oe.get("unconfirmed") is not True)):
                            mt_old = old_fx_ca
                        else:
                            mt_old = market_time(old, o)
                        advancing = mt_new > mt_old
                else:
                    advancing = False
            else:
                advancing = False
            if q is not None and complete_refresh and m.status == OPEN and not advancing:
                for s in m.selections:
                    if s.status == OPEN and s.price is not None:
                        complete_refresh = False
                        break
            if o is None:
                tr.mseen[m.id] = m.observed_at or t
                tr.gone.pop(m.id, None)
                if advancing:
                    for s in m.selections:
                        if s.status == OPEN and s.price is not None:
                            confirmed += 1
                emit("market_new", m, msg=f"{len(m.selections)} výberov")
                continue
            # Nový čas potvrdenia nie je zmena ponuky. Pri znovuotvorení zápasu
            # ponechaj pôvodné rozlíšenie úplnej zhody trhu a zmeneného trhu.
            if (o == m if old.status != OPEN else
                    o.status == m.status and o.type_id == m.type_id and o.name == m.name and
                    o.semantics == m.semantics and (o.selections is m.selections or o.selections == m.selections)):
                if advancing:
                    n = 0
                    for s in m.selections:
                        if s.status == OPEN and s.price is not None:
                            n += 1
                    confirmed += n
                    if old.status == OPEN:
                        unchanged += n
                continue
            if (o.semantics, o.type_id, o.name) != (m.semantics, m.type_id, m.name):
                # iný význam pod tým istým ID = iný trh; kurzy sa neporovnávajú (nie je to pohyb ceny)
                tr.mstat.pop(m.id, None)
                for selection in o.selections:
                    key = (m.id, selection.id)
                    tr.moves.pop(key, None)
                    tr.sseen.pop(key, None)
                tr.mseen[m.id] = m.observed_at or t
                if advancing:
                    confirmed += sum(s.offered for s in m.selections)
                emit("market_redefined", m, msg=f"{o.type_id}|{o.name}|{o.semantics} -> {m.type_id}|{m.name}|{m.semantics}")
                continue
            if o.status != m.status:
                tr.mstat[m.id] = (o.status, t)
                kind = ("market_suspended" if m.status == SUSPENDED else "market_closed" if m.status == CLOSED
                        else "market_reopened" if o.status == SUSPENDED and m.status == OPEN else "market_status")
                emit(kind, m, o=o.status, n=m.status)
            u, c, p = self._diff_selections(tr, o, m, t, emit, advancing and old.status == OPEN)
            if q is not None:
                q.add(t, "price", p)
            unchanged += u
            confirmed += c
        for mid, o in om.items():
            tr.gone[mid] = (o, t)
            tr.mseen.pop(mid, None)
            tr.mstat.pop(mid, None)
            for selection in o.selections:
                key = (mid, selection.id)
                tr.moves.pop(key, None)
                tr.sseen.pop(key, None)
            emit("market_removed", o, msg=f"{len(o.selections)} výberov")
        while len(tr.gone) > GONE_MAX:
            tr.gone.pop(next(iter(tr.gone)))
        if q is not None:
            q.add(t, "unchanged", unchanged)
            q.add(t, "confirmed_selections", confirmed)
            if complete_refresh and confirmed:
                q.add(t, "refreshed")

    @staticmethod
    def _diff_selections(tr: Track, o: Market, m: Market, t: float, emit, advancing: bool) -> tuple[int, int, int]:
        unchanged = confirmed = price = 0
        os_ = {s.id: s for s in o.selections}
        for s in m.selections:
            p = os_.pop(s.id, None)
            k = (m.id, s.id)
            if advancing and s.offered and (p is not None or tr.quality_complete):
                confirmed += 1
                if o.status == OPEN and p is not None and p.offered and (p.role, p.name) == (s.role, s.name):
                    if p.price == s.price:
                        unchanged += 1
                    else:
                        price += 1
            if p is None:
                tr.sseen[k] = m.observed_at or t
                tr.sgone.pop(k, None)
                emit("sel_new", m, s, n=s.price)
                continue
            if (p.role, p.name) != (s.role, s.name):
                tr.moves.pop(k, None)
                tr.sseen[k] = m.observed_at or t
                emit("sel_redefined", m, s, msg=f"{p.name}/{p.role} -> {s.name}/{s.role}")
                continue
            if p.status != s.status:
                emit("sel_status", m, s, o=p.status, n=s.status)
            if p.price != s.price:
                if valid_price(p.price) and valid_price(s.price):
                    tr.moves[k] = (p.price, s.price, t)
                    emit("price_up" if s.price > p.price else "price_down", m, s, o=p.price, n=s.price)
                elif valid_price(s.price):
                    emit("price_offered", m, s, n=s.price)
                else:
                    tr.moves.pop(k, None)
                    emit("price_withdrawn", m, s, o=p.price)
        for sid, p in os_.items():
            tr.sgone[(m.id, sid)] = (p, t)
            tr.moves.pop((m.id, sid), None)
            tr.sseen.pop((m.id, sid), None)
            emit("sel_removed", m, p, o=p.price)
        while len(tr.sgone) > GONE_MAX:
            tr.sgone.pop(next(iter(tr.sgone)))
        return unchanged, confirmed, price

    def quality_view(self, bk, src, live, now):
        with self._cond:
            state = self.sources.get((bk, src))
            counts = state.quality.get(live) if state is not None else None
            if counts is None or now > state.valid_until:
                return None, None
            return counts.view(now), (counts.generation, dict(counts.totals))

    # ------------------------------------------------------------------ čítanie a údržba

    def get(self, key: Key) -> Track | None:
        with self._cond:
            return self.tracks.get(key)

    def of(self, bookmaker: str) -> list[tuple[Key, Track]]:
        with self._cond:
            return [(k, tr) for k, tr in self.tracks.items() if k[0] == bookmaker]

    def drop_source(self, bk: str, src: str, msg: str) -> None:
        """Zabudnutý prúd: jeho zápasy zmiznú z pamäte (záznamy ostávajú v trvalej histórii)."""
        with self._cond:
            for key in [k for k in self.tracks if k[0] == bk and k[1] == src]:
                del self.tracks[key]
            self.sources.pop((bk, src), None)
            self._emit("src_forgotten", self._clock(), bk, src, msg=msg)
            self.version += 1
            self._cond.notify_all()

    def prune(self, now: float | None = None) -> None:
        """Odstránené zápasy a trhy po GONE_SEC zabudne (ich záznamy ostávajú v trvalej histórii)."""
        now = self._clock() if now is None else now
        with self._cond:
            for key, tr in list(self.tracks.items()):
                if tr.removed_at is not None and now - tr.removed_at > GONE_SEC:
                    del self.tracks[key]
                    self.version += 1
                    continue
                for d in (tr.gone, tr.sgone):
                    for k in [k for k, (_x, at) in d.items() if now - at > GONE_SEC]:
                        del d[k]
                for d in (tr.mseen, tr.sseen):
                    for k in [k for k, at in d.items() if now - at > GONE_SEC]:
                        del d[k]
