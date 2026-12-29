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

import array
import logging
import math
import time
import weakref
from collections import Counter
from functools import lru_cache
from types import BuiltinMethodType

from . import _native_accel, arbitrage
from .models import Event, Leg, SnapshotMarkets, Surebet, _swapped_key, _swapped_outcome

log = logging.getLogger(__name__)


_INF = math.inf
_NAN = math.nan
# Python int -> C double je presný len do 2^53 (väčšie int ceny idú cez Python signatúry).
_INT_MAX_F64 = 1 << 53
_SENTINEL = object()


class _NativeSigMap(dict):
    """Mapa trh -> 16-bajtový natívny SHA-256 digest. Drží len weakref na SnapshotMarkets
    a jeho časti, aby nepinovala staré snímky v pamäti; pri porovnaní s tuple-signatúrou (testy)
    dopočíta referenčné `market_signature`."""
    __slots__ = ("_mk_ref", "_now", "_max_age", "_part_keys", "_part_refs")

    def __init__(self, mk: SnapshotMarkets, now: float, max_age_sec: float | None,
                 part_keys: tuple | None = None, part_refs: tuple | None = None):
        super().__init__()
        self._mk_ref = weakref.ref(mk)
        self._now = now
        self._max_age = max_age_sec
        self._part_keys = part_keys
        self._part_refs = part_refs

    def _refresh(self, mk: SnapshotMarkets, now: float, max_age_sec: float | None) -> None:
        self._mk_ref = weakref.ref(mk)
        self._now = now
        self._max_age = max_age_sec

    def __eq__(self, other):
        if type(other) is _NativeSigMap:
            return dict.__eq__(self, other)
        if isinstance(other, dict):
            if len(self) != len(other):
                return False
            if not self:
                return True
            sample = next(iter(other.values()))
            if type(sample) is tuple:
                mk = self._mk_ref()
                if mk is None:
                    return False
                ref = {m: market_signature(m, outs, self._now, self._max_age) for m, outs in mk.items()}
                return ref == other
            return dict.__eq__(self, other)
        return NotImplemented

    def __ne__(self, other):
        res = self.__eq__(other)
        return NotImplemented if res is NotImplemented else not res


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
    if type(p) is float:
        if not 1.0 < p < _INF:
            return 0
    elif not ((1 < p) if type(p) is int else arbitrage.valid_price(p)):
        return 0  # neplatná cena: _fresh ani _undated nečítajú čas
    bits = 3 if expires is None or now <= expires else 1
    # True and 1 must not share a signature: only the latter is dated in _fresh.
    if max_age_sec:
        if type(updated) is not float and (isinstance(updated, bool) or not isinstance(updated, (int, float))):
            return bits
        if math.isfinite(updated):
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


def _part_sig_keys(mk: SnapshotMarkets, now: float, max_age_sec: float | None):
    """Kľúč obsahu + platnosti po jednotlivých plochých single častiach (bez materializácie Quote)
    v jedinom prechode; vráti `(pkeys, all_unexpired, all_fresh_upd, cur_parts, parts)` alebo None."""
    if mk._data is not None:
        return None
    parts = mk._flat_parts()
    if not parts:
        return None
    check_age = bool(max_age_sec)
    pkeys = []
    cur_parts = []
    all_unexpired = True
    all_fresh_upd = check_age and isinstance(now, (int, float)) and not isinstance(now, bool) and math.isfinite(now) and isinstance(max_age_sec, (int, float)) and not isinstance(max_age_sec, bool) and max_age_sec > 0
    for src, swapped in parts:
        s_data = src._data
        if s_data is None or src._data_id == 0:
            return None
        dl = src.deadlines[0]
        if dl is not None and not (isinstance(dl, (int, float)) and not isinstance(dl, bool)):
            return None
        dl_ok = dl is None or now <= dl
        all_exp = True
        for e in src.expiries:
            if e is None or not (isinstance(e, (int, float)) and not isinstance(e, bool)) or not (now <= e):
                all_exp = False
                break
        if dl_ok and all_exp:
            exp_pred = True
        else:
            all_unexpired = False
            ep = []
            for e in src._slot_expiries:
                if e is None:
                    if dl is not None:
                        return None
                    ep.append(True)
                elif isinstance(e, (int, float)) and not isinstance(e, bool):
                    ep.append(dl_ok and now <= e)
                else:
                    return None
            exp_pred = tuple(ep)
        if not check_age:
            all_upd = True
            upd_pred = ()
        else:
            all_upd = True
            for u in src.updates:
                if not (isinstance(u, (int, float)) and not isinstance(u, bool) and math.isfinite(u) and now - u <= max_age_sec):
                    all_upd = False
                    break
            if all_upd:
                upd_pred = True
            else:
                all_fresh_upd = False
                upd_pred = tuple(
                    (12 if now - u <= max_age_sec else 4)
                    if (isinstance(u, (int, float)) and not isinstance(u, bool) and math.isfinite(u)) else 0
                    for u in src._slot_updates
                )
        pkeys.append((src._data_id, swapped, exp_pred, upd_pred))
        cur_parts.append((s_data, src._meta, swapped, dl_ok, all_exp, all_upd))
    return tuple(pkeys), all_unexpired, all_fresh_upd, tuple(cur_parts), parts


def _sig_price(p) -> float:
    """Cena pre natívny digest: presne ako C double, inak OverflowError -> čistý Python (žiadne kolízie digestov)."""
    tp = type(p)
    if tp is float:
        return p
    if tp is int:
        if -_INT_MAX_F64 <= p <= _INT_MAX_F64:
            return float(p)
        raise OverflowError("int price beyond 2^53")
    if isinstance(p, bool) or not isinstance(p, (int, float)):
        return _NAN
    if isinstance(p, int):
        if -_INT_MAX_F64 <= p <= _INT_MAX_F64:
            return float(p)
        raise OverflowError("int price beyond 2^53")
    return float(p)


def _native_sig_map(
    mk: SnapshotMarkets,
    now: float,
    max_age_sec: float | None,
    *,
    oldsig: _NativeSigMap | None = None,
    pkeys: tuple | None = None,
    all_unexpired: bool = False,
    all_fresh_upd: bool = False,
    parts: tuple | None = None,
    only_markets: set | None = None,
) -> tuple[_NativeSigMap, int, int] | None:
    """Natívne SHA-256 signatúry pre SnapshotMarkets bez materializácie _SnapshotQuote.
    Vráti (sig_map, hits, misses) alebo None pre fallback. Pri zmene len časti členov
    prehashuje len trhy z `only_markets` (špinavé podľa R17 `cur_parts`) a trhy chýbajúce v `oldsig`.
    Podporuje 8-ticové riadky aj kompaktné 5-tice `(role, price, slot, mid, sid)` s `_meta`
    `(book, link, fid, src, token)`: kniha a kontinuita idú z `_meta`."""
    if not (isinstance(now, (int, float)) and not isinstance(now, bool) and not math.isnan(now)):
        return None
    if max_age_sec and not (isinstance(max_age_sec, (int, float)) and not isinstance(max_age_sec, bool)
                            and not math.isnan(max_age_sec)):
        return None

    if pkeys is None or parts is None:
        pk_info = _part_sig_keys(mk, now, max_age_sec)
        if pk_info is None:
            return None
        pkeys, all_unexpired, all_fresh_upd, _cur_parts, parts = pk_info
    elif len(parts) != len(pkeys):
        return None

    sig = _NativeSigMap(mk, now, max_age_sec, pkeys, None)
    reuse = False
    if only_markets is not None and oldsig is not None:
        dict.update(sig, oldsig)
        if not only_markets:
            return sig, len(oldsig), 0
        to_hash = list(only_markets)
        reuse = True
    else:
        keys = mk._keys()
        if not keys:
            return sig, 0, 0
        to_hash = keys

    check_age = bool(max_age_sec)
    hits = 0
    misses = 0

    m_ids_get = _native_accel._MARKET_IDS.get
    o_ids_get = _native_accel._OUTCOME_IDS.get
    b_ids_get = _native_accel._BOOK_IDS.get
    intern_m = _native_accel.intern_market
    intern_o = _native_accel.intern_outcome
    intern_b = _native_accel.intern_book
    intern_t = _native_accel.intern_token

    try:
        # Per-part (book, token) for compact rows, interned once per part.
        part_bt: list = []
        all_compact = True
        any_swapped = False
        for src, sw in parts:
            if sw:
                any_swapped = True
            meta = src._meta
            if meta is not None:
                bk, tok = meta[0], meta[4]
                bid = b_ids_get(bk)
                if bid is None:
                    bid = intern_b(bk)
                part_bt.append((bid, 0 if tok is None else intern_t(tok)))
            else:
                all_compact = False
                part_bt.append(None)

        packed_fast = False
        if all_unexpired and all_compact and not any_swapped and (not check_age or all_fresh_upd):
            fast_parts = tuple((src._data, bt[0], bt[1]) for (src, _), bt in zip(parts, part_bt))
            mo_l = [0]
            mid_l = []
            oq_l = [0]
            oid_l = []
            bl = []
            prl = []
            tkl = []
            mo_append = mo_l.append
            mid_append = mid_l.append
            oq_append = oq_l.append
            oid_append = oid_l.append
            bl_extend = bl.extend
            prl_extend = prl.extend
            tkl_extend = tkl.extend
            ok_fast = True
            for m in to_hash:
                mid = m_ids_get(m)
                if mid is None:
                    mid = intern_m(m)
                mid_append(mid)
                outs_f: dict[str, tuple[list, list, list]] = {}
                outs_get = outs_f.get
                for src_data, bid, tid in fast_parts:
                    rows = src_data.get(m)
                    if not rows:
                        continue
                    if len(rows[0]) != 5:
                        ok_fast = False
                        break
                    for role, p, _, _, _ in rows:
                        if type(p) is not float:
                            p = _sig_price(p)
                        bkt = outs_get(role)
                        if bkt is None:
                            outs_f[role] = ([bid], [p], [tid])
                        else:
                            bkt[0].append(bid)
                            bkt[1].append(p)
                            bkt[2].append(tid)
                if not ok_fast:
                    break
                for role, (bs, ps, ts) in outs_f.items():
                    oid = o_ids_get(role)
                    if oid is None:
                        oid = intern_o(role)
                    oid_append(oid)
                    bl_extend(bs)
                    prl_extend(ps)
                    tkl_extend(ts)
                    oq_append(len(prl))
                mo_append(len(oid_l))
            if ok_fast:
                mo_offsets = array.array("I", mo_l)
                market_ids = array.array("Q", mid_l)
                oq_offsets = array.array("I", oq_l)
                outcome_ids = array.array("I", oid_l)
                book_ids = array.array("I", bl)
                prices = array.array("d", prl)
                token_ids = array.array("Q", tkl)
                expiries = None
                has_expiry = None
                updates = (array.array("d", [float(now)]) * len(prl)) if check_age else None
                packed_fast = True

        if not packed_fast:
            n_parts = len(parts)
            mo_offsets = array.array("I", [0])
            market_ids = array.array("Q")
            oq_offsets = array.array("I", [0])
            outcome_ids = array.array("I")
            book_ids = array.array("I")
            prices = array.array("d")
            token_ids = array.array("Q")

            mo_append = mo_offsets.append
            mid_append = market_ids.append
            oq_append = oq_offsets.append
            oid_append = outcome_ids.append
            bid_append = book_ids.append
            pr_append = prices.append
            tk_append = token_ids.append

            last_book = _SENTINEL
            last_bid = 0
            last_tok = _SENTINEL
            last_tid = 0

            expiries = None if all_unexpired else array.array("d")
            need_has_exp = False
            part_info = []
            for src, swapped in parts:
                dl = src.deadlines[0]
                s_exp = src._slot_expiries
                s_upd = src._slot_updates
                if all_unexpired:
                    eff_exp = None
                else:
                    eff_exp_list = []
                    for end in s_exp:
                        if end is None:
                            if dl is not None:
                                return None
                            need_has_exp = True
                            eff_exp_list.append(None)
                        elif isinstance(end, (int, float)) and not isinstance(end, bool):
                            v = float(end if dl is None or end <= dl else dl)
                            if math.isnan(v):
                                need_has_exp = True
                            eff_exp_list.append(v)
                        else:
                            return None
                    eff_exp = tuple(eff_exp_list)
                if check_age and not all_fresh_upd:
                    eff_upd = tuple(
                        float(u) if isinstance(u, (int, float)) and not isinstance(u, bool) and math.isfinite(u) else _NAN
                        for u in s_upd
                    )
                else:
                    eff_upd = None
                part_info.append((src._data, eff_exp, eff_upd, swapped, src._swap_map() if swapped else None))

            has_expiry = array.array("B") if need_has_exp else None
            updates = array.array("d") if (check_age and not all_fresh_upd) else None
            ex_append = expiries.append if expiries is not None else None
            he_append = has_expiry.append if has_expiry is not None else None
            up_append = updates.append if updates is not None else None
            timed = expiries is not None or updates is not None

            for m in to_hash:
                mid = m_ids_get(m)
                if mid is None:
                    mid = intern_m(m)
                mid_append(mid)
                # Výsledky v poradí prvého výskytu cez ploché časti (ako SnapshotMarkets._get_market).
                outs: dict[str, list] = {}
                for p_idx in range(n_parts):
                    src_data, _ee, _eu, swapped, swap_map = part_info[p_idx]
                    if swapped:
                        raw_m = swap_map.get(m)
                        if raw_m is None:
                            continue
                        rows = src_data.get(raw_m)
                    else:
                        rows = src_data.get(m)
                    if not rows:
                        continue
                    for row in rows:
                        role = _swapped_outcome(raw_m, row[0]) if swapped else row[0]
                        bkt = outs.get(role)
                        if bkt is None:
                            outs[role] = [row, p_idx]
                        else:
                            bkt.append(row)
                            bkt.append(p_idx)
                for role, bkt in outs.items():
                    oid = o_ids_get(role)
                    if oid is None:
                        oid = intern_o(role)
                    oid_append(oid)
                    for idx in range(0, len(bkt), 2):
                        row = bkt[idx]
                        p_idx = bkt[idx + 1]
                        bt = part_bt[p_idx]
                        if bt is not None and len(row) == 5:
                            bid_append(bt[0])
                            p = row[1]
                            pr_append(p if type(p) is float else _sig_price(p))
                            slot = row[2]
                            tk_append(bt[1])
                        else:
                            book = row[1]
                            if book is last_book:
                                bid = last_bid
                            else:
                                bid = b_ids_get(book)
                                if bid is None:
                                    bid = intern_b(book)
                                last_book = book
                                last_bid = bid
                            bid_append(bid)
                            p = row[2]
                            pr_append(p if type(p) is float else _sig_price(p))
                            slot = row[4]
                            tok = row[7]
                            if tok is None:
                                tk_append(0)
                            elif tok is last_tok:
                                tk_append(last_tid)
                            else:
                                tid = intern_t(tok)
                                last_tok = tok
                                last_tid = tid
                                tk_append(tid)
                        if timed:
                            _sd, eff_exp, eff_upd, _sw, _smap = part_info[p_idx]
                            if expiries is not None:
                                ev_exp = eff_exp[slot]
                                if need_has_exp:
                                    if ev_exp is None:
                                        ex_append(0.0)
                                        he_append(0)
                                    else:
                                        ex_append(ev_exp)
                                        he_append(1)
                                else:
                                    ex_append(ev_exp)
                            if updates is not None:
                                up_append(eff_upd[slot])
                    oq_append(len(prices))
                mo_append(len(outcome_ids))
            if check_age and all_fresh_upd:
                updates = array.array("d", [float(now)]) * len(prices)
    except (TypeError, OverflowError, KeyError, IndexError):
        return None

    res = _native_accel.sig_batch_native(
        float(now), max_age_sec,
        mo_offsets, market_ids, oq_offsets, outcome_ids, book_ids, prices,
        expiries, has_expiry, updates, None, token_ids,
    )
    if res is None:
        return None
    raw_digests, _undated = res
    off = 0
    for m in to_hash:
        d = raw_digests[off:off + 16]
        off += 16
        prev = oldsig.get(m) if oldsig is not None else None
        if prev is not None:
            if type(prev) is not bytes or len(prev) != 16:
                raise TypeError("corrupted native signature")
            if prev == d:
                d = prev
                hits += 1
            else:
                misses += 1
        else:
            misses += 1
        sig[m] = d
    if reuse:
        hits += len(oldsig) - sum(1 for m in to_hash if m in oldsig)
    return sig, hits, misses


def _dirty_markets(old, cur_parts: tuple, max_age_sec) -> set | None:
    """Špinavé trhy medzi starým a novým `cur_parts` – presne pravidlá R17 `ArbMemo._signatures`:
    identita `_data` (O(1) preskok nezmenenej časti, aj prehodenej), rovnaké `_meta` a jednotná platnosť
    (deadline, expirácie, vek) v oboch cykloch. None = treba plný prepočet."""
    old_parts = (old[3] if (old is not None and len(old) >= 4
                 and old[2] is not None and bool(old[2][2]) == bool(max_age_sec)) else None)
    if old_parts is None or len(old_parts) != len(cur_parts):
        return None
    dirty: set[str] = set()
    for (odata, ometa, osw, odl, oexp, oupd), (cdata, cmeta, csw, cdl, cexp, cupd) in zip(old_parts, cur_parts):
        if not (osw == csw and odl and cdl and oexp and cexp and oupd and cupd and cmeta == ometa):
            return None
        if cdata is odata:
            continue
        if len(odata) != len(cdata):
            return None
        for om, crows in cdata.items():
            orows = odata.get(om)
            if orows is None:
                return None
            if orows != crows:
                dirty.add(_swapped_key(om) if csw else om)
    return dirty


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
    check_age = bool(max_age_sec)
    isfinite = math.isfinite
    price_bits = _price_bits
    for m in ordered:
        outs: dict[str, list] = {}
        outs_get = outs.get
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
                if type(price) is float and 1.0 < price < _INF:
                    # Platný float kurz počíta inline; neplatná cena padá na _price_bits.
                    # Guard typov `updated` je zámerne zrkadlený, aby signatúra zostala rovnaká.
                    bits = 3 if expires is None or now <= expires else 1
                    if check_age:
                        if type(at) is float:
                            if isfinite(at):
                                bits |= 12 if now - at <= max_age_sec else 4
                        elif not isinstance(at, bool) and isinstance(at, (int, float)) and isfinite(at):
                            bits |= 12 if now - at <= max_age_sec else 4
                else:
                    bits = price_bits(price, expires, at, now, max_age_sec)
                sig_price = price if bits else None
                values = outs_get(out_role)
                if values is None:
                    outs[out_role] = [book, sig_price, bits, token]
                else:
                    values.extend((book, sig_price, bits, token))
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


def _run(ev: Event, kind: str, markets: tuple, filt, args: tuple, adim=None) -> list[Surebet]:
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
    for dim, raw in arbitrage._axis_groups(ev, markets, adim).items():         # jedna os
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


class _SharedOwners(list):
    """Odkazy na záznamy viacerých zápasov, ktoré používajú tú istú časť."""
    __slots__ = ()


class ArbMemo:
    """Pamäť výsledkov hľadania podľa signatúr trhov a parametrov hľadania.

    memo[kľúč] = [generácia, {parametre: hodnota}] pre výsledok zápasu alebo počet kurzov bez veku.
    Časti a flipped_books dedia generáciu od zápasu. `sweep()` raz za sken zahodí kľúče, ktoré sken nepoužil
    (zmenené alebo zmiznuté zápasy). `check_every` > 0: každé N-té volanie danej cesty prepočíta aj plnú
    referenciu; pri rozdiele vráti referenciu a vyprázdni pamäť. Jedna inštancia na vlákno skenu."""

    def __init__(self, check_every: int = 0, max_entries: int = 4_000_000):
        self.memo: dict = {}
        self.sigs: dict = {}               # (ev.id, *členovia) -> [generácia, signatúry, kľúč snímky]
        self._unit_val: dict = {}
        self._unit_gen: dict = {}          # časť -> záznam zápasu alebo _SharedOwners
        self._pending_units: list = []     # jedno priradenie na nový uložený výsledok
        self._uncached_units: set = set()  # bez výsledku zápasu použitie platí iba tento sken
        self._part_sigs: dict = {}
        self._memo_peak = 0
        self._sigs_peak = 0
        self._unit_peak = 0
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
        native_on = _native_accel.ENABLED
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
                if native_on and type(oldsig) is _NativeSigMap:
                    if oldsig and type(next(iter(oldsig.values()))) is not bytes:
                        raise TypeError("corrupted native signature")
                    oldsig._refresh(mk, now, max_age_sec)
                elif native_on and type(oldsig) is not _NativeSigMap:
                    if any(type(v) is not tuple or len(v) < 2 for v in oldsig.values()):
                        raise TypeError("corrupted signature")
                old[0] = gen
                hits += len(oldsig)
                out.append(oldsig)
                continue
            if snap and native_on:
                pk_info = _part_sig_keys(mk, now, max_age_sec)
                if pk_info is not None:
                    pkeys, all_unexp, all_fresh_upd, cur_parts, parts = pk_info
                    native_old = oldsig if (old is not None and type(oldsig) is _NativeSigMap) else None
                    # Pure heartbeat hit: identical _data_id + validity predicates across all parts!
                    if native_old is not None and native_old._part_keys == pkeys:
                        if native_old and type(next(iter(native_old.values()))) is not bytes:
                            raise TypeError("corrupted native signature")
                        native_old._refresh(mk, now, max_age_sec)
                        cache[ekey] = [gen, native_old, key, cur_parts]
                        hits += len(native_old)
                        out.append(native_old)
                        continue
                    dirty = _dirty_markets(old, cur_parts, max_age_sec) if native_old is not None else None
                    if dirty is not None and not dirty:
                        if native_old and type(next(iter(native_old.values()))) is not bytes:
                            raise TypeError("corrupted native signature")
                        native_old._refresh(mk, now, max_age_sec)
                        cache[ekey] = [gen, native_old, key, cur_parts]
                        hits += len(native_old)
                        out.append(native_old)
                        continue
                    ns_res = _native_sig_map(
                        mk, now, max_age_sec,
                        oldsig=native_old,
                        pkeys=pkeys, all_unexpired=all_unexp, all_fresh_upd=all_fresh_upd,
                        parts=parts, only_markets=dirty,
                    )
                    if ns_res is not None:
                        sig, h_add, m_add = ns_res
                        hits += h_add
                        misses += m_add
                        cache[ekey] = [gen, sig, key, cur_parts]
                        out.append(sig)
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
        """Záznam kľúča [generácia, hodnoty] (založí ho); None = kľúč sa nedá hashovať (vtedy bez pamäte)."""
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
        return entry

    def _bind_units(self) -> None:
        """Zásah celého zápasu obnoví všetky varianty jedným zápisom do entry[0].

        Až na konci skenu vieme, či pôvodný zápas ešte žije. Nová verzia prevezme
        jeho časti priamo; zoznam treba len pri súbežnom použití tej istej časti.
        """
        gen = self.gen
        owners = self._unit_gen
        if self._uncached_units:
            self._pending_units.append(([gen], self._uncached_units))
        for owner, kids in self._pending_units:
            for uk in kids:
                old = owners.setdefault(uk, owner)
                if old is owner:
                    continue
                if type(old) is _SharedOwners:
                    if old[-1] is not owner:
                        old.append(owner)
                elif old[0] != gen:
                    owners[uk] = owner
                else:
                    owners[uk] = _SharedOwners((old, owner))
        self._pending_units.clear()
        self._uncached_units.clear()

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
        self._pending_units.clear()
        self._uncached_units.clear()
        self._part_sigs.clear()
        self._memo_peak = 0
        self._sigs_peak = 0
        self._unit_peak = 0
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
            self._pending_units.clear()
            self._uncached_units.clear()
            self._memo_peak = 0
            self._unit_peak = 0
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
            entry = self._entry(ekey)
            rows = entry[1].get(pk) if entry is not None else None
            if rows is not None:
                self.hits += 1
                if rows:
                    found.extend(_build(ev, r) for r in rows)
                continue
            kids: list = []
            res, rows = self._event(ev, sig, fpk, pk, args, max_age_sec, books, exclude, now, kids)
            found.extend(res)
            if rows is None or entry is None:
                self.uncached += 1
                self._uncached_units.update(kids)
            else:
                self.misses += 1
                self._store(entry[1], pk, rows)
                self._pending_units.append((entry, kids))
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
        u_val = self._unit_val
        fuk = (fpk, sig.get("h2h_regtime"), sig.get("h2h"))
        bad = u_val.get(fuk)
        if bad is None:
            bad = frozenset(arbitrage.flipped_books(ev, fresh))
            self._reserve()
            u_val[fuk] = bad
            self.size += 1
        kids.append(fuk)
        bad_key = tuple(sorted(bad)) if bad else ()
        filt = arbitrage._filt_view(fresh, bad)
        found: list[Surebet] = []
        rows: list | None = []
        axes = []                          # (os, surebety, riadky) – poradie osí závisí od cien
        sport = ev.sport
        plan = _plan(ev)
        native_on = _native_accel.ENABLED
        n_plan = len(plan)
        idx = 0
        while idx < n_plan:
            kind, markets, adim = plan[idx]
            if native_on and kind == "market":
                # Zoskup chýbajúce jednotky `market` do jediného natívneho volania `surebet_market_batch`
                # (pre nevýherné trhy sa _SnapshotQuote vôbec nematerializuje); kľúče jednotiek ako v R17.
                m_items = []
                missed_names = []
                while idx < n_plan and plan[idx][0] == "market":
                    m = plan[idx][1][0]
                    uk = (pk, "market", sport, bad_key, sig[m])
                    try:
                        part = u_val.get(uk)
                    except TypeError:
                        part = None
                        uk = None
                    if part is not None:
                        kids.append(uk)
                        self.unit_hits += 1
                        m_items.append((m, uk, part, True))
                    else:
                        self.unit_misses += 1
                        m_items.append((m, uk, None, False))
                        missed_names.append(m)
                    idx += 1
                batch_hits = (
                    arbitrage._market_batch_scan(
                        ev, missed_names, filt, max_age_sec, now, books, exclude, bad, *args,
                    )
                    if missed_names else {}
                )
                use_batch = batch_hits is not arbitrage._FALLBACK
                for m, uk, part, is_hit in m_items:
                    if is_hit:
                        sbs = [_build(ev, r) for r in part] if part else []
                    else:
                        if use_batch:
                            sb = batch_hits.get(m)
                            sbs = [sb] if sb is not None else []
                        else:
                            sbs = _run(ev, "market", (m,), filt, args)
                        part = self._positions(ev, sbs) if sbs else ()
                        if part is not None and uk is not None:
                            self._reserve()
                            u_val[uk] = part
                            self.size += 1
                            kids.append(uk)
                    if part is None:
                        rows = None
                    if sbs:
                        found.extend(sbs)
                    if rows is not None and part:
                        rows.extend(part)
                continue
            idx += 1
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
                kids.append(uk)
                self.unit_hits += 1
                sbs = [_build(ev, r) for r in part] if part else []
            else:
                self.unit_misses += 1
                sbs = _run(ev, kind, markets, filt, args, adim)
                part = self._positions(ev, sbs) if sbs else ()
                if part is not None and uk is not None:
                    self._reserve()
                    u_val[uk] = part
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
            entry = self._entry(("event", ev.sport, ev.registry_revision, *sig.values()))
            k = entry[1].get(pk) if entry is not None else None
            if k is None:
                k = arbitrage._undated([ev], max_age_sec, books, exclude, now)
                if entry is not None:
                    self._store(entry[1], pk, k)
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
        """Koniec skenu: zahodí kľúče a signatúry, ktoré tento sken nepoužil.
        Maže in-place (bez 5+ MiB realokácií dictov každý cyklus); tabuľku zmenší až keď
        živé položky klesnú pod 25 % špičkovej kapacity alebo je tabuľka prázdna."""
        gen = self.gen
        memo = self.memo
        if len(memo) > self._memo_peak:
            self._memo_peak = len(memo)
        stale_m = [k for k, e in memo.items() if e[0] != gen]
        if stale_m:
            live_m = len(memo) - len(stale_m)
            if live_m == 0:
                memo.clear()
                self._memo_peak = 0
            elif live_m < (self._memo_peak >> 2):
                self.memo = {k: e for k, e in memo.items() if e[0] == gen}
                self._memo_peak = live_m
            else:
                for k in stale_m:
                    del memo[k]

        sigs = self.sigs
        if len(sigs) > self._sigs_peak:
            self._sigs_peak = len(sigs)
        stale_s = [k for k, e in sigs.items() if e[0] != gen]
        if stale_s:
            live_s = len(sigs) - len(stale_s)
            if live_s == 0:
                sigs.clear()
                self._sigs_peak = 0
            elif live_s < (self._sigs_peak >> 2):
                self.sigs = {k: e for k, e in sigs.items() if e[0] == gen}
                self._sigs_peak = live_s
            else:
                for k in stale_s:
                    del sigs[k]

        self._bind_units()
        u_gen = self._unit_gen
        u_val = self._unit_val
        if len(u_gen) > self._unit_peak:
            self._unit_peak = len(u_gen)
        stale_u = []
        for uk, owner in u_gen.items():
            if type(owner) is _SharedOwners:
                live = [e for e in owner if e[0] == gen]
                if not live:
                    stale_u.append(uk)
                elif len(live) == 1:
                    u_gen[uk] = live[0]
                elif len(live) != len(owner):
                    owner[:] = live
            elif owner[0] != gen:
                stale_u.append(uk)
        if stale_u:
            live_u = len(u_gen) - len(stale_u)
            if live_u == 0:
                u_gen.clear()
                u_val.clear()
                self._unit_peak = 0
            elif live_u < (self._unit_peak >> 2):
                # Po preriedení zdieľaných častí stačí skontrolovať prvého vlastníka.
                new_ug = {uk: e for uk, e in u_gen.items()
                          if (e[0][0] if type(e) is _SharedOwners else e[0]) == gen}
                self._unit_gen = new_ug
                self._unit_val = {uk: u_val[uk] for uk in new_ug}
                self._unit_peak = live_u
            else:
                for uk in stale_u:
                    del u_gen[uk]
                    del u_val[uk]

        self._part_sigs.clear()
        self.size = sum(len(e[1]) for e in self.memo.values()) + len(self._unit_val)
        self.gen = gen + 1
