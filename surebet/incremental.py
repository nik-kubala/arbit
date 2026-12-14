"""Inkrementálna arbitráž: výsledky hľadania sa pamätajú po častiach zápasu podľa obsahu.

Hľadanie jedného zápasu (`arbitrage._event_surebets`) sa skladá z nezávislých častí v pevnom poradí:
krížové dvojice (víťaz/DC, futbal DNB/DC), každý trh zvlášť, dimenzia čiar (totals/ah bez čiary) a os
(`axis_dim`). Časť číta iba svoje trhy, ev.sport, množinu stávkoviek s prehodenými tímami (flipped_books
nad h2h_regtime/h2h) a z kurzov stávkovku, platnú cenu a platnosť voči `now` (expires, známy vek);
link/updated/slip/where sa len kopírujú do nôh; z kurzu ide do signatúry aj token spojitosti zápasu
(rovnaká cena po re-adde je iný stav, takže pamäť sa nesmie zhodnúť). Signatúra trhu obsahuje práve
tieto vstupy (aj poradie
výsledkov a kurzov), výsledok časti sa pamätá ako pozície vybraných kurzov a nohy sa pri zásahu poskladajú
z AKTUÁLNYCH kurzov na tých pozíciách.

Rovnaké signatúry a parametre = rovnaké rozhodnutia aj nohy, nezávisle od toho, či bridge zápas postavil
znova, main.py ho zmenil na mieste (overlay, overenie), potvrdenie zdroja posunulo updated, alebo len
plynie čas (expirácia/vek zmení bity a časť sa prepočíta). Netreba sledovať zmeny ani identitu objektov;
zmena ceny jednej knihy prepočíta len trhy (a ich čiary/osi), v ktorých sa zmenila.

Mimo pamäte zostáva všetko, čo nie je funkciou častí zápasu: zoradenie, tieň cien a politika (`_finish`)
iba pri zápasoch s tipom, párovanie. SILENT_BOOKS je samostatná sada parametrov (exclude). Počítadlá
lievika (`stats`) a neznáme funkcie `family` idú plným výpočtom. Pre Inspector kľúč zahŕňa snímku
rodín z daného cyklu. `check_every` > 0 porovná s plným prepočtom.
Pri nemenných PREMATCH trhoch stačí na opätovné použitie signatúr zhodná revízia
a rovnaká platnosť všetkých hraníc. Čiastočná zmena stále využije pamäť po trhoch.
"""
from __future__ import annotations

import logging
import math
import time
from collections import Counter
from types import BuiltinMethodType

from . import arbitrage
from .models import Event, Leg, SnapshotMarkets, Surebet

log = logging.getLogger(__name__)


_INF = math.inf


def market_signature(m: str, outs: dict, now: float, max_age_sec: float | None) -> tuple:
    """Plochá signatúra trhu; jednoznačná vďaka počtom výsledkov a kurzov. Na kurz (stávkovka, platná
    cena alebo None, bity): 1 platná cena, 2 neexpirovaný, 4 známy vek (finite updated), 8 vek v limite.
    Známy vek rozhoduje len pri vekovom limite (_fresh, _undated), bez neho sa nepočíta."""
    out: list = [m, len(outs)]
    for o, qs in outs.items():
        out.extend((o, len(qs)))
        for q in qs:
            bits = _bits(q, now, max_age_sec)
            out.extend((q.bookmaker, q.price if bits else None, bits, q.continuity))
    return tuple(out)


def _bits(q, now, max_age_sec):
    return _price_bits(q.price, q.expires, q.updated, now, max_age_sec)


def _price_bits(p, expires, updated, now, max_age_sec):
    if not ((1 < p < _INF) if type(p) in (float, int) else arbitrage.valid_price(p)):
        return 0  # neplatná cena: _fresh ani _undated nečítajú čas
    bits = 3 if expires is None or now <= expires else 1
    if max_age_sec and isinstance(updated, (int, float)) and math.isfinite(updated):
        bits |= 12 if now - updated <= max_age_sec else 4
    return bits


def _dated_single(ev):
    """Jedna kniha nemôže dať arbitráž; pri samých známych časoch je aj _undated vždy nula."""
    first = None
    for outs in ev.markets.values():
        for quotes in outs.values():
            for q in quotes:
                if first is None:
                    first = q.bookmaker
                if not first or q.bookmaker != first or not arbitrage._dated(q):
                    return False
    return True


def _unchanged(prev, outs, now, max_age_sec):
    """Porovnanie priamo s plochou signatúrou, bez druhej kópie kurzov a bez držania starých Quote."""
    if prev[1] != len(outs):
        return False
    i = 2
    for outcome, qs in outs.items():
        if prev[i] != outcome or prev[i + 1] != len(qs):
            return False
        i += 2
        for q in qs:
            bits = _bits(q, now, max_age_sec)
            if (prev[i] != q.bookmaker or prev[i + 2] != bits or
                    (bits and prev[i + 1] != q.price) or prev[i + 3] != q.continuity):
                return False
            i += 4
    return True


def _snapshot_key(snap: SnapshotMarkets, registry, now: float, max_age_sec) -> tuple:
    # Rovnosť platí. Oddelené predikáty zachovajú aj druhú expiráciu, posun deadline
    # bez zmeny ceny a návrat hodín; vek počítaj odčítaním ako v _bits.
    return (snap.revision, registry, max_age_sec,
            tuple(d is None or now <= d for d in snap.deadlines),
            tuple(now <= e for e in snap.expiries),
            tuple(now - u <= max_age_sec for u in snap.updates) if max_age_sec else ())


def _native_signatures(mk, now, max_age_sec):
    """Prepočet po zmene člena bez materializácie celej skupiny. Poradie ako v SnapshotMarkets._build."""
    if any(swapped or not src.single for src, swapped in mk._parts):
        return None
    sources = [src for src, _ in mk._parts]
    result = dict.fromkeys(m for src in sources for m in src._data)
    for m in result:
        outs = {}
        for src in sources:
            rows = src._data.get(m)
            if rows is None:
                continue
            if not rows:
                return None
            deadline = src.deadlines[0]
            for role, book, price, _, slot, _, _, token in rows:
                at, end = src._slot_updates[slot], src._slot_expiries[slot]
                expires = end if deadline is None or end <= deadline else deadline
                bits = _price_bits(price, expires, at, now, max_age_sec)
                outs.setdefault(role, []).extend((book, price if bits else None, bits, token))
        row = [m, len(outs)]
        for role, values in outs.items():
            row.extend((role, len(values) // 4))
            row.extend(values)
        result[m] = tuple(row)
    return result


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


def _build(ev: Event, row: tuple) -> Surebet:
    market, profit, total, legs = row
    out = []
    for outcome, m, o, i, stake in legs:
        q = ev.markets[m][o][i]
        out.append(Leg(outcome, q.bookmaker, q.price, stake, q.link, q.updated, q.slip, q.where, quote=q))
    return Surebet(ev, market, profit, total, out)


def _rows(found: list[Surebet]) -> list:
    """Porovnanie s referenciou: všetko, čo surebet z hľadania nesie."""
    return [(sb.event.id, sb.market, sb.profit_pct, sb.total_stake,
             [(l.outcome, l.bookmaker, l.price, l.stake, l.link, l.updated, l.slip, l.where, id(l.quote))
              for l in sb.legs])
            for sb in found]


class _MemoFull(Exception):
    pass


class ArbMemo:
    """Pamäť výsledkov hľadania podľa signatúr trhov a parametrov hľadania.

    memo[kľúč] = [generácia, {parametre: hodnota}], kľúč = celý zápas (rýchla cesta pre nezmenený zápas),
    jedna časť zápasu, alebo vstup flipped_books. `sweep()` raz za sken zahodí kľúče, ktoré sken nepoužil
    (zmenené alebo zmiznuté zápasy). `check_every` > 0: každé N-té volanie danej cesty prepočíta aj plnú
    referenciu; pri rozdiele vráti referenciu a vyprázdni pamäť. Jedna inštancia na vlákno skenu."""

    def __init__(self, check_every: int = 0, max_entries: int = 4_000_000):
        self.memo: dict = {}
        self.sigs: dict = {}               # (ev.id, *členovia) -> [generácia, signatúry, kľúč snímky]
        self.size = 0                      # uložené hodnoty vo všetkých kľúčoch (strop pamäte spolu s len(sigs))
        self.fam: tuple | None = None      # BOOK_FAMILY, s ktorým pamäť vznikla
        self.gen = 0
        self.check_every = check_every
        self.max_entries = max_entries
        self.find_calls = self.undated_calls = 0
        self.checks = 0
        self._find_checks: Counter = Counter()
        self.revision = 0                 # zneplatní signatúry, ktoré drží volajúci
        self.hits = self.misses = self.uncached = self.mismatches = self.failures = 0
        self.evictions = 0
        self.unit_hits = self.unit_misses = 0
        self.sig_hits = self.sig_misses = 0

    def signatures(self, events: list[Event], now: float, max_age_sec: float | None) -> list | None:
        """Signatúry zápasov (pozri `_signatures`); None po chybe pamäte (volajúci ich potom nepodá ďalej)."""
        try:
            return self._signatures(events, now, max_age_sec)
        except _MemoFull:
            return None
        except Exception:                    # noqa: BLE001 – chyba pamäte nesmie zastaviť sken
            self._failed("signatúry")
            return None

    def _signatures(self, events: list[Event], now: float, max_age_sec: float | None) -> list:
        """Členovia rozlišujú skupiny s rovnakým id. Každý natívny snapshot je z jednej knihy a datovaný."""
        if len(events) > self.max_entries:
            self._overflow()
        cache, gen = self.sigs, self.gen
        hits = misses = 0
        out = []
        for ev in events:
            mk = ev.markets
            snap = type(mk) is SnapshotMarkets
            dated_single = mk.single if snap else _dated_single(ev)
            if dated_single:
                out.append(None)
                continue
            ekey = (ev.id, *ev.members)
            old = cache.get(ekey)
            if old is None:
                self._reserve()
            oldsig = old[1] if old is not None else {}
            key = _snapshot_key(mk, ev.registry_revision, now, max_age_sec) if snap else None
            if snap and old is not None and old[2] == key:
                old[0] = gen
                hits += len(oldsig)
                out.append(oldsig)
                continue
            sig = _native_signatures(mk, now, max_age_sec) if snap and old is not None else None
            if sig is not None:
                for m, row in sig.items():
                    if oldsig.get(m) == row:
                        hits += 1
                        sig[m] = oldsig[m]
                    else:
                        misses += 1
            else:
                sig = {}
                for m, outs in mk.items():
                    prev = oldsig.get(m)
                    if prev is not None and _unchanged(prev, outs, now, max_age_sec):
                        hits += 1
                        sig[m] = prev
                    else:
                        misses += 1
                        sig[m] = market_signature(m, outs, now, max_age_sec)
            cache[ekey] = [gen, sig, key]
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
            self._reserve()
            entry = self.memo[key] = [gen, {}]
        elif entry[0] != gen:
            entry[0] = gen
            for kid in entry[1].get("units", ()):
                kid[0] = gen
        return entry

    def _slot(self, key) -> dict | None:
        entry = self._entry(key)
        return None if entry is None else entry[1]

    def _mismatch(self, what: str) -> None:
        self.mismatches += 1
        log.error("Inkrementálna arbitráž: %s sa líši od plného prepočtu – pamäť vyprázdnená, platí plný prepočet",
                  what)
        self._clear()

    def _failed(self, what: str) -> None:
        self.failures += 1
        log.exception("Inkrementálna arbitráž zlyhala (%s) – pamäť vyprázdnená, platí plný prepočet", what)
        self._clear()

    def _clear(self) -> None:
        self.revision += 1
        self.memo.clear()
        self.sigs.clear()
        self.size = 0

    def _overflow(self) -> None:
        self.evictions += 1
        log.warning("Inkrementálna arbitráž: dosiahnutý strop %d – platí plný prepočet", self.max_entries)
        self._clear()
        raise _MemoFull

    def _reserve(self) -> None:
        if self.size + len(self.memo) + len(self.sigs) >= self.max_entries:
            self._overflow()

    def _store(self, slot: dict, key, value) -> None:
        self._reserve()
        slot[key] = value
        self.size += 1

    def find_surebets(self, events: list[Event], total_stake: float = 100.0, min_profit: float = 1.0,
                      max_profit: float = float("inf"), max_age_sec: float | None = None, round_to: float = 0,
                      books: list[str] | None = None, exclude: list[str] | None = None,
                      family=arbitrage.book_family, now: float | None = None, stats: Counter | None = None,
                      sigs: list | None = None, *, phase: str = "direct") -> list[Surebet]:
        """Rovnaký výsledok ako arbitrage.find_surebets (aj poradie). `sigs` = signatúry tých istých
        zápasov s tým istým `now`/`max_age_sec`, ak ich volajúci už má (classify)."""
        now = time.time() if now is None else now
        lookup = (isinstance(family, BuiltinMethodType) and type(family.__self__) is dict
                  and family.__name__ == "__getitem__")
        if stats is not None or (family is not arbitrage.book_family and not lookup):
            return arbitrage.find_surebets(events, total_stake, min_profit, max_profit, max_age_sec, round_to,
                                           books, exclude, family, now, stats)
        try:
            return self._find(events, total_stake, min_profit, max_profit, max_age_sec, round_to, books, exclude,
                              family, now, sigs, phase)
        except _MemoFull:
            pass
        except Exception:                    # noqa: BLE001 – chyba pamäte nesmie zastaviť sken
            self._failed("find_surebets")
        return arbitrage.find_surebets(events, total_stake, min_profit, max_profit, max_age_sec, round_to,
                                       books, exclude, family, now)

    def _find(self, events, total_stake, min_profit, max_profit, max_age_sec, round_to, books, exclude, family,
              now: float, sigs: list | None, phase: str) -> list[Surebet]:
        fam = (family is arbitrage.book_family,
               tuple((arbitrage.BOOK_FAMILY if family is arbitrage.book_family else family.__self__).items()))
        if fam != self.fam:                  # iné rodiny = iné zakázané dvojice; signatúry od rodín nezávisia
            self.memo.clear()
            self.size = 0
            self.fam = fam
        if sigs is None:
            sigs = self._signatures(events, now, max_age_sec)
        books_t, excl_t = tuple(books or ()), tuple(exclude or ())
        fpk = ("flip", max_age_sec, books_t, excl_t, arbitrage.FLIP_RATIO)
        pk = (total_stake, min_profit, max_profit, max_age_sec, round_to, books_t, excl_t,
              arbitrage.MAX_LEGS, arbitrage.CROSS_OT, arbitrage.DNB_CROSS, arbitrage.FLIP_RATIO)
        args = (total_stake, min_profit, max_profit, round_to, family)
        found: list[Surebet] = []
        for ev, sig in zip(events, sigs):
            if sig is None:
                continue
            proof = ev.identity_proof
            identity_key = None if proof is None else (
                proof.instance, tuple(proof.signatures.items()), tuple(ev.orient.items()),
                tuple((mid, n.score, n.league) for mid, n in proof.native.items()))
            # Číselné jednotky nižšie sú bez identity, ale výsledok zápasu ňou nesmie prežiť.
            slot = self._slot(("event", ev.sport, identity_key, ev.registry_revision, *sig.values()))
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
                self._store(slot, pk, rows)
                slot.setdefault("units", []).extend(kids)
        found.sort(key=lambda s: s.profit_pct, reverse=True)
        self.find_calls += 1
        check = (phase, bool(exclude))
        self._find_checks[check] += 1
        if self.check_every and self._find_checks[check] % self.check_every == 0:
            self.checks += 1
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
                self._store(fslot, fpk, bad)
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
                part = self._positions(ev, sbs)
                if part is not None and slot is not None:
                    self._store(slot, pk, part)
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

    @staticmethod
    def _positions(ev: Event, sbs: list[Surebet]) -> tuple | None:
        """Zapamätaj pozíciu skutočne vybraného objektu, nie opätovný výber podľa ceny."""
        rows = []
        for sb in sbs:
            legs = []
            for leg in sb.legs:
                m, o = arbitrage.leg_market(sb.market, leg.outcome), leg.outcome
                qs = ev.markets.get(m, {}).get(o, ())
                i = next((i for i, q in enumerate(qs) if q is leg.quote), None)
                if i is None:
                    return None
                legs.append((o, m, o, i, leg.stake))
            rows.append((sb.market, sb.profit_pct, sb.total_stake, tuple(legs)))
        return tuple(rows)

    def undated(self, events: list[Event], max_age_sec: float | None, books: list[str] | None,
                exclude: list[str] | None, now: float | None, sigs: list | None = None) -> int:
        """Rovnaké ako arbitrage._undated (počet platných kurzov bez známeho veku)."""
        now = time.time() if now is None else now
        if not max_age_sec:
            return arbitrage._undated(events, max_age_sec, books, exclude, now)
        try:
            return self._undated(events, max_age_sec, books, exclude, now, sigs)
        except _MemoFull:
            pass
        except Exception:                    # noqa: BLE001 – chyba pamäte nesmie zastaviť sken
            self._failed("počet kurzov bez veku")
        return arbitrage._undated(events, max_age_sec, books, exclude, now)

    def _undated(self, events, max_age_sec, books, exclude, now: float, sigs: list | None) -> int:
        if sigs is None:
            sigs = self._signatures(events, now, max_age_sec)
        pk = ("undated", max_age_sec, tuple(books or ()), tuple(exclude or ()))
        n = 0
        for ev, sig in zip(events, sigs):
            if sig is None:
                continue
            slot = self._slot(("event", ev.sport, ev.registry_revision, *sig.values()))
            k = slot.get(pk) if slot is not None else None
            if k is None:
                k = arbitrage._undated([ev], max_age_sec, books, exclude, now)
                if slot is not None:
                    self._store(slot, pk, k)
            n += k
        self.undated_calls += 1
        if self.check_every and self.undated_calls % self.check_every == 0:
            self.checks += 1
            ref = arbitrage._undated(events, max_age_sec, books, exclude, now)
            if ref != n:
                self._mismatch("počet kurzov bez veku")
                return ref
        return n

    def sweep(self) -> None:
        """Koniec skenu: zahodí kľúče a signatúry, ktoré tento sken nepoužil."""
        gen = self.gen
        self.memo = {k: e for k, e in self.memo.items() if e[0] == gen}
        self.sigs = {k: e for k, e in self.sigs.items() if e[0] == gen}
        self.size = sum(len(e[1]) for e in self.memo.values())
        self.gen = gen + 1
