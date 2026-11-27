"""Inkrementálna arbitráž: výsledky hľadania sa pamätajú po častiach zápasu podľa obsahu.

Hľadanie jedného zápasu (`arbitrage._event_surebets`) sa skladá z nezávislých častí v pevnom poradí:
krížové dvojice (víťaz/DC, futbal DNB/DC), každý trh zvlášť, dimenzia čiar (totals/ah bez čiary) a os
(`axis_dim`). Časť číta iba svoje trhy, ev.sport, množinu stávkoviek s prehodenými tímami (flipped_books
nad h2h_regtime/h2h) a z kurzov stávkovku, platnú cenu a platnosť voči `now` (expires, známy vek);
link/updated/slip/where sa len kopírujú do nôh. Signatúra trhu obsahuje práve tieto vstupy (aj poradie
výsledkov a kurzov), výsledok časti sa pamätá ako pozície vybraných kurzov a nohy sa pri zásahu poskladajú
z AKTUÁLNYCH kurzov na tých pozíciách.

Rovnaké signatúry a parametre = rovnaké rozhodnutia aj nohy, nezávisle od toho, či bridge zápas postavil
znova, main.py ho zmenil na mieste (overlay, overenie), potvrdenie zdroja posunulo updated, alebo len
plynie čas (expirácia/vek zmení bity a časť sa prepočíta). Netreba sledovať zmeny ani identitu objektov;
zmena ceny jednej knihy prepočíta len trhy (a ich čiary/osi), v ktorých sa zmenila.

Mimo pamäte zostáva všetko, čo nie je funkciou častí zápasu: zoradenie, tieň cien a politika (`_finish`)
iba pri zápasoch s tipom, párovanie. SILENT_BOOKS je samostatná sada parametrov (exclude). Počítadlá
lievika (`stats`) idú vždy plným výpočtom. Rodiny stávkoviek: funkcia `family` je v kľúči; BOOK_FAMILY
sa za behu nemení (načíta sa pri importe). `check_every` > 0 porovná s plným prepočtom.
"""
from __future__ import annotations

import logging
import math
import time
from collections import Counter
from dataclasses import replace

from . import arbitrage
from .models import Event, Leg, Surebet

log = logging.getLogger(__name__)


_INF = math.inf


def market_signature(m: str, outs: dict, now: float, max_age_sec: float | None) -> tuple:
    """Plochá signatúra trhu; jednoznačná vďaka počtom výsledkov a kurzov. Na kurz (stávkovka, platná
    cena alebo None, bity): 1 platná cena, 2 neexpirovaný, 4 známy vek (finite updated), 8 vek v limite.
    Známy vek rozhoduje len pri vekovom limite (_fresh, _undated), bez neho sa nepočíta."""
    return _market_entry(m, outs, now, max_age_sec)[0]


def _market_entry(m: str, outs: dict, now: float, max_age_sec: float | None) -> tuple:
    """(signatúra, et, ef, ut, uf): tá istá signatúra vyjde pre každý čas t s t <= et, t > ef a pri vekovom
    limite t - ut <= max_age_sec, t - uf > max_age_sec. Presne, bez epsilonu: bity sú monotónne v t aj
    v expires/updated (aj zaokrúhlené odčítanie je monotónne), takže stačí najtesnejší kurz na každej strane."""
    out: list = [m, len(outs)]
    ap, ext = out.append, out.extend
    valid, isfinite = arbitrage.valid_price, math.isfinite
    et, ef, ut, uf = _INF, -_INF, _INF, -_INF
    for o, qs in outs.items():
        ap(o)
        ap(len(qs))
        for q in qs:
            p, e = q.price, q.expires
            t = type(p)
            ok = (1 < p < _INF) if t is float or t is int else valid(p)     # = arbitrage.valid_price
            bits = 1 if ok else 0
            if e is None:
                bits |= 2
            elif now <= e:
                bits |= 2
                if e < et:
                    et = e
            elif e > ef:                                                      # NaN: nikdy platný, bez hranice
                ef = e
            if max_age_sec:
                u = q.updated
                if isinstance(u, (int, float)) and isfinite(u):              # = arbitrage._dated
                    bits |= 4
                    if now - u <= max_age_sec:
                        bits |= 8
                        if u < ut:
                            ut = u
                    elif u > uf:
                        uf = u
            ext((q.bookmaker, p if ok else None, bits))
    return tuple(out), et, ef, ut, uf


def signature(ev: Event, now: float, max_age_sec: float | None) -> dict[str, tuple]:
    """Signatúry trhov zápasu v poradí ev.markets."""
    return {m: market_signature(m, outs, now, max_age_sec) for m, outs in ev.markets.items()}


def _plan(ev: Event) -> list[tuple[str, tuple[str, ...]]]:
    """Časti hľadania v poradí `_event_surebets`; závisí len od kľúčov trhov a športu, nie od cien."""
    mk = ev.markets
    units: list = []
    if "h2h" in mk and "dc" in mk:
        units.append(("crossot", ("h2h", "dc")))
    if ev.sport == "soccer" and "dnb" in mk and "dc" in mk:
        units.append(("dnb", ("dnb", "dc")))
    units += [("market", (m,)) for m in mk]
    units += [("lines", tuple(keys)) for keys in arbitrage._line_groups(ev).values() if len(keys) >= 2]
    axes: dict = {}
    for m in mk:
        dim = arbitrage.axis_dim(ev.sport, m)
        if dim is not None:
            axes.setdefault(dim, []).append(m)
    units += [("axis", tuple(ms)) for ms in axes.values()]
    return units


def _run(ev: Event, kind: str, markets: tuple, filt, args: tuple) -> list[Surebet]:
    """Jedna časť `_event_surebets` (bez počítadiel)."""
    if kind == "market":
        sb = arbitrage._market_surebet(ev, markets[0], ev.markets[markets[0]], filt, *args)
        return [sb] if sb else []
    if kind == "crossot":
        return arbitrage._cross_ot(ev, filt, *args)
    if kind == "dnb":
        return arbitrage._cross_dnb(ev, filt, *args)
    if kind == "lines":
        sb = arbitrage._line_best(ev, arbitrage._line_dim(markets[0]), markets, filt, *args)
        return [sb] if sb else []
    found = []
    for dim, raw in arbitrage._axis_groups(ev, markets).items():         # jedna os
        sb = arbitrage._axis_best(ev, dim, raw, filt, *args)
        if sb:
            found.append(sb)
    return found


def _tagged(ev: Event, markets: tuple) -> Event:
    """Kópia trhov časti, kde `where` kurzu nesie jeho pozíciu (trh, výsledok, index). `where` sa do
    rozhodnutí nedostane (len do nohy), takže výpočet nad kópiou vyberie tie isté kurzy a prezradí ich pozície."""
    t = Event(ev.id, ev.sport, ev.league, ev.home, ev.away, ev.start)
    for m in markets:
        t.markets[m] = {o: [replace(q, where=(m, o, i)) for i, q in enumerate(qs)] for o, qs in ev.markets[m].items()}
    return t


def _leg_view(sb: Surebet) -> tuple:
    return (sb.market, sb.profit_pct, sb.total_stake, tuple((l.outcome, l.bookmaker, l.price, l.stake) for l in sb.legs))


def _build(ev: Event, row: tuple) -> Surebet:
    market, profit, total, legs = row
    out = []
    for outcome, m, o, i, stake in legs:
        q = ev.markets[m][o][i]
        out.append(Leg(outcome, q.bookmaker, q.price, stake, q.link, q.updated, q.slip, q.where))
    return Surebet(ev, market, profit, total, out)


def _rows(found: list[Surebet]) -> list:
    """Porovnanie s referenciou: všetko, čo surebet z hľadania nesie."""
    return [(sb.event.id, sb.market, sb.profit_pct, sb.total_stake,
             [(l.outcome, l.bookmaker, l.price, l.stake, l.link, l.updated, l.slip, l.where) for l in sb.legs])
            for sb in found]


class ArbMemo:
    """Pamäť výsledkov hľadania podľa signatúr trhov a parametrov hľadania.

    memo[kľúč] = [generácia, {parametre: hodnota}], kľúč = celý zápas (rýchla cesta pre nezmenený zápas),
    jedna časť zápasu, alebo vstup flipped_books. `sweep()` raz za sken zahodí kľúče, ktoré sken nepoužil
    (zmenené alebo zmiznuté zápasy). `check_every` > 0: každé N-té volanie prepočíta aj plnú referenciu;
    pri rozdiele zaloguje chybu, pamäť vyprázdni a vráti referenciu. Jedna inštancia na vlákno skenu."""

    def __init__(self, check_every: int = 0, max_entries: int = 2_000_000):
        self.memo: dict = {}
        self.sigs: dict = {}               # (ev.id, *členovia) -> [generácia, {trh: (snímka, max_age, et, ef, ut, uf, signatúra)}]
        self.gen = 0
        self.check_every = check_every
        self.max_entries = max_entries
        self.calls = 0
        self.hits = self.misses = self.uncached = self.mismatches = self.failures = 0
        self.unit_hits = self.unit_misses = 0
        self.sig_hits = self.sig_misses = 0

    def signatures(self, events: list[Event], now: float, max_age_sec: float | None) -> list | None:
        """Signatúry zápasov (pozri `_signatures`); None po chybe pamäte (volajúci ich potom nepodá ďalej)."""
        try:
            return self._signatures(events, now, max_age_sec)
        except Exception:                    # noqa: BLE001 – chyba pamäte nesmie zastaviť sken
            self._failed("signatúry")
            return None

    def _signatures(self, events: list[Event], now: float, max_age_sec: float | None) -> list:
        """Ako `signature` pre každý zápas, ale signatúra trhu sa prepočíta len pri inom obsahu alebo keď čas
        prekročí hranicu niektorého bitu. Snímka = kľúče výsledkov a n-tice kurzov; porovnáva sa rovnosťou
        (totožný objekt alebo rovnaké polia Quote), takže zachytí prestavbu bridgeom aj zmenu zoznamu na
        mieste. Kľúč zápasu = id + členovia (neistá dvojica nesie id prvého zápasu, ktoré môže mať aj
        potvrdená skupina). Predpoklad: atribúty existujúceho Quote sa nemenia na mieste (produkčný kód to
        nerobí; `check_every` to stráži)."""
        cache, gen = self.sigs, self.gen
        hits = misses = 0
        out = []
        for ev in events:
            ekey = (ev.id, *ev.members)
            old = cache.get(ekey)
            old = old[1] if old is not None else {}
            new, sig = {}, {}
            for m, outs in ev.markets.items():
                snap = (tuple(outs), tuple(map(tuple, outs.values())))
                c = old.get(m)
                if (c is not None and c[1] == max_age_sec and now <= c[2] and now > c[3]
                        and (not max_age_sec or (now - c[4] <= max_age_sec and now - c[5] > max_age_sec))
                        and c[0] == snap):
                    hits += 1
                else:
                    misses += 1
                    s, et, ef, ut, uf = _market_entry(m, outs, now, max_age_sec)
                    c = (snap, max_age_sec, et, ef, ut, uf, s)
                new[m] = c
                sig[m] = c[6]
            cache[ekey] = [gen, new]
            out.append(sig)
        self.sig_hits += hits
        self.sig_misses += misses
        return out

    def _entry(self, key) -> list | None:
        """Záznam kľúča [generácia, hodnoty] (založí ho); None = kľúč sa nedá hashovať (vtedy bez pamäte).
        Prvé použitie v generácii obnoví aj časti zápasu (hodnoty["units"]), ktoré sa pri zásahu celého
        zápasu nečítajú – inak by ich sweep zahodil a prvá zmena zápasu by prepočítala všetko."""
        try:
            entry = self.memo.get(key)
        except TypeError:
            return None
        gen = self.gen
        if entry is None:
            entry = self.memo[key] = [gen, {}]
        elif entry[0] != gen:
            entry[0] = gen
            for kid in entry[1].get("units", ()):
                kid[0] = gen
        return entry

    def _slot(self, key) -> dict | None:
        entry = self._entry(key)
        return None if entry is None else entry[1]

    def _check(self) -> bool:
        self.calls += 1
        return bool(self.check_every) and self.calls % self.check_every == 0

    def _mismatch(self, what: str) -> None:
        self.mismatches += 1
        log.error("Inkrementálna arbitráž: %s sa líši od plného prepočtu – pamäť vyprázdnená, platí plný prepočet",
                  what)
        self.memo.clear()
        self.sigs.clear()

    def _failed(self, what: str) -> None:
        self.failures += 1
        log.exception("Inkrementálna arbitráž zlyhala (%s) – pamäť vyprázdnená, platí plný prepočet", what)
        self.memo.clear()
        self.sigs.clear()

    def find_surebets(self, events: list[Event], total_stake: float = 100.0, min_profit: float = 1.0,
                      max_profit: float = float("inf"), max_age_sec: float | None = None, round_to: float = 0,
                      books: list[str] | None = None, exclude: list[str] | None = None,
                      family=arbitrage.book_family, now: float | None = None, stats: Counter | None = None,
                      sigs: list | None = None) -> list[Surebet]:
        """Rovnaký výsledok ako arbitrage.find_surebets (aj poradie). `sigs` = signatúry tých istých
        zápasov s tým istým `now`/`max_age_sec`, ak ich volajúci už má (classify)."""
        now = time.time() if now is None else now
        if stats is not None:              # počítadlá lievika (engine_funnel, scan_capture) – plný výpočet
            return arbitrage.find_surebets(events, total_stake, min_profit, max_profit, max_age_sec, round_to,
                                           books, exclude, family, now, stats)
        try:
            return self._find(events, total_stake, min_profit, max_profit, max_age_sec, round_to, books, exclude,
                              family, now, sigs)
        except Exception:                    # noqa: BLE001 – chyba pamäte nesmie zastaviť sken
            self._failed("find_surebets")
            return arbitrage.find_surebets(events, total_stake, min_profit, max_profit, max_age_sec, round_to,
                                           books, exclude, family, now)

    def _find(self, events, total_stake, min_profit, max_profit, max_age_sec, round_to, books, exclude, family,
              now: float, sigs: list | None) -> list[Surebet]:
        if sigs is None:
            sigs = self._signatures(events, now, max_age_sec)
        books_t, excl_t = tuple(books or ()), tuple(exclude or ())
        fpk = ("flip", max_age_sec, books_t, excl_t, family, arbitrage.FLIP_RATIO)
        pk = (total_stake, min_profit, max_profit, max_age_sec, round_to, books_t, excl_t, family,
              arbitrage.MAX_LEGS, arbitrage.CROSS_OT, arbitrage.DNB_CROSS, arbitrage.FLIP_RATIO)
        args = (total_stake, min_profit, max_profit, round_to, family)
        found: list[Surebet] = []
        for ev, sig in zip(events, sigs):
            slot = self._slot(("event", ev.sport, *sig.values()))
            rows = slot.get(pk) if slot is not None else None
            if rows is not None:
                self.hits += 1
                found.extend(_build(ev, r) for r in rows)
                continue
            kids: list = []
            res, rows = self._event(ev, sig, fpk, pk, args, max_age_sec, books, exclude, now, kids)
            found.extend(res)
            if rows is None or slot is None:
                self.uncached += 1
            else:
                self.misses += 1
                slot[pk] = rows
                slot.setdefault("units", []).extend(kids)
        found.sort(key=lambda s: s.profit_pct, reverse=True)
        if self._check():
            ref = arbitrage.find_surebets(events, total_stake, min_profit, max_profit, max_age_sec, round_to,
                                          books, exclude, family, now)
            if _rows(ref) != _rows(found):
                self._mismatch("find_surebets")
                return ref
        return found

    def _event(self, ev: Event, sig: dict, fpk: tuple, pk: tuple, args: tuple, max_age_sec, books, exclude,
               now: float, kids: list) -> tuple[list[Surebet], tuple | None]:
        """Zmenený zápas: časti z pamäte, zvyšok výpočtom. Vráti (surebety, riadky celého zápasu alebo None);
        do `kids` pridá záznamy použitých častí."""
        fresh = arbitrage._fresh_view(ev, max_age_sec, now, books, exclude)
        fentry = self._entry(("flip", sig.get("h2h_regtime"), sig.get("h2h")))
        fslot = None if fentry is None else fentry[1]
        if fentry is not None:
            kids.append(fentry)
        bad = fslot.get(fpk) if fslot is not None else None
        if bad is None:
            bad = frozenset(arbitrage.flipped_books(ev, fresh))
            if fslot is not None:
                fslot[fpk] = bad
        filt = arbitrage._filt_view(fresh, bad)
        found: list[Surebet] = []
        rows: list | None = []
        axes = []                          # (os, surebety, riadky) – poradie osí závisí od cien
        for kind, markets in _plan(ev):
            entry = self._entry((kind, ev.sport, bad, *[sig[m] for m in markets]))
            slot = None if entry is None else entry[1]
            if entry is not None:
                kids.append(entry)
            part = slot.get(pk) if slot is not None else None
            if part is not None:
                self.unit_hits += 1
                sbs = [_build(ev, r) for r in part]
            else:
                self.unit_misses += 1
                sbs = _run(ev, kind, markets, filt, args)
                part = self._positions(ev, kind, markets, sbs, bad, max_age_sec, books, exclude, now, args)
                if part is not None and slot is not None:
                    slot[pk] = part
            if part is None:
                rows = None
            if kind == "axis":
                axes.append((arbitrage.axis_dim(ev.sport, markets[0]), sbs, part))
            else:
                found.extend(sbs)
                if rows is not None:
                    rows.extend(part)
        if sum(1 for _, sbs, _ in axes if sbs) > 1:
            order = {dim: i for i, dim in enumerate(arbitrage._axis_groups(ev))}
            axes.sort(key=lambda a: order.get(a[0], -1) if a[1] else -1)
        for _, sbs, part in axes:
            found.extend(sbs)
            if rows is not None:
                rows.extend(part)
        return found, (None if rows is None else tuple(rows))

    def _positions(self, ev: Event, kind: str, markets: tuple, sbs: list[Surebet], bad, max_age_sec, books,
                   exclude, now: float, args: tuple) -> tuple | None:
        """Riadky časti s pozíciami kurzov nôh; None = výpočet nad označenou kópiou nesedí (nepamätať)."""
        if not sbs:
            return ()
        t = _tagged(ev, markets)
        tagged = _run(t, kind, markets, arbitrage._filt_view(
            arbitrage._fresh_view(t, max_age_sec, now, books, exclude), bad), args)
        if [_leg_view(s) for s in tagged] != [_leg_view(s) for s in sbs]:
            return None
        return tuple((s.market, s.profit_pct, s.total_stake,
                      tuple((l.outcome, *l.where, l.stake) for l in s.legs)) for s in tagged)

    def undated(self, events: list[Event], max_age_sec: float | None, books: list[str] | None,
                exclude: list[str] | None, now: float, sigs: list | None = None) -> int:
        """Rovnaké ako arbitrage._undated (počet platných kurzov bez známeho veku)."""
        try:
            return self._undated(events, max_age_sec, books, exclude, now, sigs)
        except Exception:                    # noqa: BLE001 – chyba pamäte nesmie zastaviť sken
            self._failed("počet kurzov bez veku")
            return arbitrage._undated(events, max_age_sec, books, exclude, now)

    def _undated(self, events, max_age_sec, books, exclude, now: float, sigs: list | None) -> int:
        if sigs is None:
            sigs = self._signatures(events, now, max_age_sec)
        pk = ("undated", max_age_sec, tuple(books or ()), tuple(exclude or ()))
        n = 0
        for ev, sig in zip(events, sigs):
            slot = self._slot(("event", ev.sport, *sig.values()))
            k = slot.get(pk) if slot is not None else None
            if k is None:
                k = arbitrage._undated([ev], max_age_sec, books, exclude, now)
                if slot is not None:
                    slot[pk] = k
            n += k
        if self._check():
            ref = arbitrage._undated(events, max_age_sec, books, exclude, now)
            if ref != n:
                self._mismatch("počet kurzov bez veku")
                return ref
        return n

    def sweep(self) -> None:
        """Koniec skenu: zahodí kľúče a signatúry, ktoré tento sken nepoužil; tvrdý strop pamäte."""
        gen = self.gen
        if len(self.memo) > self.max_entries:
            log.warning("Inkrementálna arbitráž: %d kľúčov nad strop %d – pamäť vyprázdnená",
                        len(self.memo), self.max_entries)
            self.memo.clear()
        else:
            self.memo = {k: e for k, e in self.memo.items() if e[0] == gen}
        self.sigs = {k: e for k, e in self.sigs.items() if e[0] == gen}
        self.gen = gen + 1
