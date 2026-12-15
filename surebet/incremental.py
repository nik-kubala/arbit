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
from functools import lru_cache
from types import BuiltinMethodType

from . import arbitrage
from .models import Event, Leg, SnapshotMarkets, Surebet, _swapped_key, _swapped_outcome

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


def _src_sig_state(src: SnapshotMarkets, now: float, max_age_sec) -> tuple[bool, bool, bool]:
    dl = src.deadlines[0]
    dl_ok = dl is None or now <= dl
    all_exp = all(now <= e for e in src.expiries)
    if not max_age_sec:
        all_upd = True
    else:
        all_upd = True
        for u in src.updates:
            if not (isinstance(u, (int, float)) and not isinstance(u, bool) and math.isfinite(u) and now - u <= max_age_sec):
                all_upd = False
                break
    return dl_ok, all_exp, all_upd


def _native_signatures(mk: SnapshotMarkets, now, max_age_sec, only_markets=None, base_sig: dict | None = None):
    """Prepočet bez materializácie _SnapshotQuote (aj pri studenom štarte, prehodených stranách a len nad dirty trhy)."""
    parts = mk._flat_parts()
    ordered = only_markets if only_markets is not None else (tuple(parts[0][0]._data) if mk.single else mk._keys())
    result: dict = dict(base_sig) if (only_markets is not None and base_sig is not None) else {}
    # Predpočet stavov častí raz pre všetky trhy
    part_info = []
    for src, swapped in parts:
        data = src._data
        dl = src.deadlines[0]
        slot_updates = src._slot_updates
        slot_expiries = src._slot_expiries
        meta = src._meta
        swap_map = src._swap_map() if swapped else None
        part_info.append((data, dl, slot_updates, slot_expiries, meta, swapped, swap_map))
    for m in ordered:
        outs: dict[str, list] = {}
        for data, dl, slot_updates, slot_expiries, meta, swapped, swap_map in part_info:
            orig_m = swap_map.get(m) if swapped else m
            if orig_m is None:
                continue
            rows = data.get(orig_m)
            if not rows:
                continue
            compact = meta is not None and len(rows[0]) == 5
            default_book = meta[0] if compact else ""
            default_token = meta[4] if compact else None
            for row in rows:
                if compact:
                    role, price, slot, _, _ = row
                    book = default_book
                    token = default_token
                else:
                    role, book, price, _, slot, _, _, token = row
                out_role = _swapped_outcome(orig_m, role) if swapped else role
                at, end = slot_updates[slot], slot_expiries[slot]
                expires = end if dl is None or end <= dl else dl
                bits = _price_bits(price, expires, at, now, max_age_sec)
                outs.setdefault(out_role, []).extend((book, price if bits else None, bits, token))
        row = [m, len(outs)]
        for role, values in outs.items():
            row.extend((role, len(values) // 4))
            row.extend(values)
        result[m] = tuple(row)
    return result


def signature(ev: Event, now: float, max_age_sec: float | None) -> dict[str, tuple]:
    """Signatúry trhov zápasu v poradí ev.markets."""
    return {m: market_signature(m, outs, now, max_age_sec) for m, outs in ev.markets.items()}


@lru_cache(maxsize=8192)
def _plan_cached(sport: str, keys: tuple[str, ...]) -> tuple[tuple[str, tuple[str, ...], object], ...]:
    mk_set = frozenset(keys)
    units: list = []
    if sport == "icehockey" and "h2h" in mk_set and "dc" in mk_set:
        units.append(("crossot", ("h2h", "dc"), None))
    if sport == "soccer" and "dnb" in mk_set and "dc" in mk_set:
        units.append(("dnb", ("dnb", "dc"), None))
    line_groups: dict = {}
    axes: dict = {}
    for m in keys:
        units.append(("market", (m,), None))
        ldim = arbitrage._line_dim(m)
        if ldim is not None:
            line_groups.setdefault(ldim, []).append(m)
        adim = arbitrage.axis_dim(sport, m)
        if adim is not None:
            axes.setdefault(adim, []).append(m)
    for lkeys in line_groups.values():
        if len(lkeys) >= 2:
            units.append(("lines", tuple(lkeys), None))
    for adim, ms in axes.items():
        units.append(("axis", tuple(ms), adim))
    return tuple(units)


def _plan(ev: Event) -> tuple[tuple[str, tuple[str, ...], object], ...]:
    """Časti hľadania v poradí `_event_surebets`; závisí len od kľúčov trhov a športu, nie od cien."""
    mk = ev.markets
    keys = (tuple(mk._data) if mk.single else mk._keys()) if type(mk) is SnapshotMarkets else tuple(mk)
    return _plan_cached(ev.sport, keys)


def _run(ev: Event, kind: str, markets: tuple, filt, args: tuple) -> list[Surebet]:
    """Jedna časť `_event_surebets` (bez počítadiel)."""
    if kind == "market":
        m0 = markets[0]
        raw = None if type(ev.markets) is SnapshotMarkets else ev.markets[m0]
        sb = arbitrage._market_surebet(ev, m0, raw, filt, *args)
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
        self._unit_val: dict = {}
        self._unit_gen: dict = {}
        self._event_units: dict = {}
        self._part_sigs: dict = {}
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
            if snap:
                cur_parts = tuple((src._data, src._meta, sw, *_src_sig_state(src, now, max_age_sec))
                                  for src, sw in mk._flat_parts())
                dirty: set[str] | None = None
                old_parts = (old[3] if (old is not None and len(old) >= 4
                             and old[2] is not None and bool(old[2][2]) == bool(max_age_sec)) else None)
                if old_parts is not None and len(old_parts) == len(cur_parts):
                    dirty = set()
                    for (odata, ometa, osw, odl, oexp, oupd), (cdata, cmeta, csw, cdl, cexp, cupd) in zip(old_parts, cur_parts):
                        if not (osw == csw and odl and cdl and oexp and cexp and oupd and cupd and cmeta == ometa):
                            dirty = None
                            break
                        if cdata is odata:
                            continue
                        if len(odata) != len(cdata):
                            dirty = None
                            break
                        for om, crows in cdata.items():
                            orows = odata.get(om)
                            if orows is None:
                                dirty = None
                                break
                            if orows != crows:
                                dirty.add(_swapped_key(om) if csw else om)
                        if dirty is None:
                            break
                if dirty is not None and not dirty:
                    sig = oldsig
                    hits += len(oldsig)
                elif dirty is not None:
                    sig = _native_signatures(mk, now, max_age_sec, only_markets=dirty, base_sig=oldsig)
                    hits += len(oldsig) - len(dirty)
                    for m in dirty:
                        if oldsig.get(m) == sig[m]:
                            hits += 1
                            sig[m] = oldsig[m]
                        else:
                            misses += 1
                else:
                    sig = _native_signatures(mk, now, max_age_sec)
                    for m, row in sig.items():
                        if oldsig.get(m) == row:
                            hits += 1
                            sig[m] = oldsig[m]
                        else:
                            misses += 1
                cache[ekey] = [gen, sig, key, cur_parts]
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
        Prvé použitie v generácii obnoví aj časti zápasu (self._event_units), ktoré sa pri zásahu celého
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
            u_gen = self._unit_gen
            u_val = self._unit_val
            for uk in self._event_units.get(key, ()):
                if uk in u_val:
                    u_gen[uk] = gen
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
        self._unit_val.clear()
        self._unit_gen.clear()
        self._event_units.clear()
        self._part_sigs.clear()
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
            self._unit_val.clear()
            self._unit_gen.clear()
            self._event_units.clear()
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
            if proof is None:
                identity_key = None
            else:
                sk = getattr(proof, "_sig_key", None)
                if sk is None:
                    sk = tuple(
                        (mid, s.scope, s.instance, s.sides, s.competition, s.refs,
                         tuple(sorted(s.anchors)) if s.anchors else (),
                         tuple((r.kind, r.bookmaker, r.source, r.sport, r.native, r.canonical,
                                r.version, r.valid_until) for r in s.records),
                         s.participant_ids)
                        for mid, s in proof.signatures.items()
                    )
                    object.__setattr__(proof, "_sig_key", sk) if hasattr(proof, "_sig_key") else None
                identity_key = (
                    proof.instance, sk, tuple(ev.orient.items()),
                    tuple((mid, n.score, n.league) for mid, n in proof.native.items()))
            # Číselné jednotky nižšie sú bez identity, ale výsledok zápasu ňou nesmie prežiť.
            ekey = ("event", ev.sport, identity_key, ev.registry_revision, tuple(sig.values()))
            slot = self._slot(ekey)
            rows = slot.get(pk) if slot is not None else None
            if rows is not None:
                self.hits += 1
                if rows:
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
                if kids:
                    prev_kids = self._event_units.get(ekey)
                    self._event_units[ekey] = tuple(kids) if prev_kids is None else prev_kids + tuple(kids)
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
        do `kids` pridá kľúče použitých častí."""
        fresh = arbitrage._fresh_view(ev, max_age_sec, now, books, exclude)
        gen = self.gen
        u_val, u_gen = self._unit_val, self._unit_gen
        fuk = (fpk, sig.get("h2h_regtime"), sig.get("h2h"))
        bad = u_val.get(fuk)
        if bad is not None:
            u_gen[fuk] = gen
            kids.append(fuk)
        else:
            bad = frozenset(arbitrage.flipped_books(ev, fresh))
            self._reserve()
            u_val[fuk] = bad
            u_gen[fuk] = gen
            self.size += 1
            kids.append(fuk)
        bad_key = tuple(sorted(bad)) if bad else ()
        filt = arbitrage._filt_view(fresh, bad)
        found: list[Surebet] = []
        rows: list | None = []
        axes = []                          # (os, surebety, riadky) – poradie osí závisí od cien
        sport = ev.sport
        for kind, markets, adim in _plan(ev):
            n_m = len(markets)
            if n_m == 1:
                uk = (pk, kind, sport, bad_key, sig[markets[0]])
            elif n_m == 2:
                uk = (pk, kind, sport, bad_key, sig[markets[0]], sig[markets[1]])
            else:
                uk = (pk, kind, sport, bad_key, *(sig[m] for m in markets))
            try:
                part = u_val.get(uk)
            except TypeError:
                part = None
                uk = None
            if part is not None:
                u_gen[uk] = gen
                kids.append(uk)
                self.unit_hits += 1
                sbs = [_build(ev, r) for r in part] if part else []
            else:
                self.unit_misses += 1
                sbs = _run(ev, kind, markets, filt, args)
                part = self._positions(ev, sbs) if sbs else ()
                if part is not None and uk is not None:
                    self._reserve()
                    u_val[uk] = part
                    u_gen[uk] = gen
                    self.size += 1
                    kids.append(uk)
            if part is None:
                rows = None
            if kind == "axis":
                axes.append((adim, sbs, part))
            else:
                if sbs:
                    found.extend(sbs)
                if rows is not None and part:
                    rows.extend(part)
        if sum(1 for _, sbs, _ in axes if sbs) > 1:
            order = {dim: i for i, dim in enumerate(arbitrage._axis_groups(ev))}
            axes.sort(key=lambda a: order.get(a[0], -1) if a[1] else -1)
        for _, sbs, part in axes:
            if sbs:
                found.extend(sbs)
            if rows is not None and part:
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
        self._event_units = {k: uks for k, uks in self._event_units.items() if k in self.memo}
        u_gen = {uk: g for uk, g in self._unit_gen.items() if g == gen}
        u_val = self._unit_val
        self._unit_gen = u_gen
        self._unit_val = {uk: u_val[uk] for uk in u_gen}
        self._part_sigs.clear()
        self.size = sum(len(e[1]) for e in self.memo.values()) + len(self._unit_val)
        self.gen = gen + 1
