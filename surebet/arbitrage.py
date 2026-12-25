"""Výpočet arbitráže (surebetov).

Princíp: pre každý výsledok vezmeme najlepší kurz naprieč stávkovkami.
Ak súčet 1/kurz < 1, existuje surebet.
    zisk  = 1 / súčet - 1
    vklad = celkový_vklad * (1/kurz) / súčet
Tým pádom je výplata rovnaká nech skončí zápas akokoľvek.
"""
from __future__ import annotations

import array
import inspect
import math
from decimal import Decimal
from collections import Counter
from dataclasses import dataclass, field, replace
from functools import lru_cache
from types import MappingProxyType

from . import _native_accel, consistency, settlement, settlement_rules
from . import providers
from .ingestion import registry
from .ingestion.semantics import SPORTS
from .markets import combo_outcomes, combo_parts, is_half, leg_key, parse, role_interval, side_free
from .models import (CONFIRMED, PROVISIONAL, Event, Leg, ProvisionalGroup, Quote, SnapshotMarkets, Surebet,
                     _SnapRef, _swapped_outcome)


def _resolve_quote(ev: Event, market: str, outcome: str, q):
    return ev.markets[market][outcome][q.idx] if type(q) is _SnapRef else q


_INF = math.inf
_NAN = math.nan
_AXIS_BOUND_MAX = 100_000_000
# Python int -> C double je presný len do 2^53; väčšie int ceny/vklady idú cez čistý Python (Decimal(str(p))).
_INT_MAX_F64 = 1 << 53
_FALLBACK = object()

# Ktoré výsledky musí trh mať, aby pokrýval všetky možnosti
TWO_WAY_TOTALS = ("over", "under")
# Úseky v riadnom čase, ktoré môžu skončiť nerozhodne: víťaz je vždy 1X2 (way je v kľúči, K5)
_LEVEL = frozenset({"regtime", "half1", "half2", *(f"quarter{i}" for i in range(1, 5)),
                    *(f"period{i}" for i in range(1, 4))})


_EMPTY_OUTCOMES = MappingProxyType({})


@lru_cache(maxsize=64)
def _sport_call_mode(fn, min_pos: int) -> int:
    """Detect how callable ``fn`` accepts an optional ``sport`` argument:
    0 = does not accept sport, 1 = accepts ``sport=`` keyword, 2 = positional-only."""
    target = getattr(fn, "side_effect", None)
    if callable(target):
        fn = target
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return 0
    params = list(sig.parameters.values())
    sp_param = sig.parameters.get("sport")
    if sp_param is not None:
        if sp_param.kind == inspect.Parameter.POSITIONAL_ONLY:
            return 2
        return 1
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        return 1
    pos = [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    if len(pos) >= min_pos or any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return 2
    return 0


def required_outcomes(market: str, outcomes: dict[str, list[Quote]],
                      sport: str | None = None) -> tuple[str, ...] | None:
    """Výsledky, ktoré spolu pokrývajú každý koniec trhu bez vrátenia vkladu; None = trh sa sám nepočíta."""
    mk = parse(market)               # jediný kodek kľúča (WP3.2)
    if mk.family == "h2h":
        # 1X2 v riadnom čase / v úseku zápasu: remíza je povinná aj bez dát (h2h_regtime, 1h_h2h, q1_h2h…);
        # celý zápas a set: ak niekto ponúka remízu, je to 3-cestný trh a remíza je povinná.
        if mk.period in _LEVEL:
            return ("home", "draw", "away")
        return ("home", "draw", "away") if "draw" in outcomes else ("home", "away")
    if mk.family == "eh" and mk.line is not None and mk.line.is_integer():   # domáci / remíza / hostia
        return ("home", "draw", "away")
    # celá a štvrtinová čiara môže vrátiť vklad – sama sa nepočíta, len cez čiary (_line_pairs)
    if mk.family == "totals" and is_half(mk.line):
        return TWO_WAY_TOTALS
    if mk.family == "ah" and is_half(mk.line):
        return ("home", "away")
    if mk.family == "btts":          # oba tímy dajú gól: áno / nie
        return ("yes", "no")
    if mk.family == "oddeven":       # párny / nepárny počet
        return ("odd", "even")
    if mk.way and mk.family.startswith("x:"):      # kombinovaný trh: celý súčin výsledkov častí
        mode = _sport_call_mode(combo_outcomes, 2)
        if mode == 1:
            return combo_outcomes(market, sport=sport)
        if mode == 2:
            return combo_outcomes(market, sport)
        return combo_outcomes(market)
    return None  # neznámy trh -> preskočiť


_DEFAULT_REQUIRED_OUTCOMES = required_outcomes


def _call_required_outcomes(market: str, outcomes, sport: str | None = None) -> tuple[str, ...] | None:
    fn = required_outcomes
    if fn is _DEFAULT_REQUIRED_OUTCOMES:
        return fn(market, outcomes, sport=sport)
    mode = _sport_call_mode(fn, 3)
    if mode == 1:
        return fn(market, outcomes, sport=sport)
    if mode == 2:
        return fn(market, outcomes, sport)
    return fn(market, outcomes)


@lru_cache(maxsize=65536)
def full_win(market: str, outcome: str) -> tuple[float, float] | None:
    """Celé stavy, v ktorých noha totals/handicapu vyhrá CELÁ: (od, do) vrátane.
    Stav = počet gólov/bodov/gemov (totals), resp. rozdiel domáci − hostia (ah). Štvrtinová čiara sú dve
    polovičné stávky (x ± 0.25). Vrátenie vkladu aj polovičná výhra sa rátajú ako 0 – výnos je preto
    dolná hranica pri ázijskom aj európskom spôsobe vyhodnotenia celých čiar."""
    mk = parse(market)
    if mk.line is None or mk.family not in ("totals", "ah"):
        return None
    x = mk.line
    parts = (x,) if (2 * x).is_integer() else (x - 0.25, x + 0.25)
    if (mk.family, outcome) == ("totals", "over"):
        return math.floor(max(parts)) + 1, math.inf
    if (mk.family, outcome) == ("totals", "under"):
        return -math.inf, math.ceil(min(parts)) - 1
    if (mk.family, outcome) == ("ah", "home"):              # domáci + čiara > hostia pre každú časť
        return math.floor(-min(parts)) + 1, math.inf
    if (mk.family, outcome) == ("ah", "away"):              # hostia − čiara > domáci pre každú časť
        return -math.inf, math.ceil(-max(parts)) - 1
    return None


_EH = {"home": lambda h: (1 - h, math.inf), "draw": lambda h: (-h, -h), "away": lambda h: (-math.inf, -h - 1)}
_RESULT = {"h2h": {"home": (1, math.inf), "draw": (0, 0), "away": (-math.inf, -1)},
           "dnb": {"home": (1, math.inf), "away": (-math.inf, -1)},
           "dc": {"1X": (0, math.inf), "X2": (-math.inf, 0)}}


@lru_cache(maxsize=65536)
def leg_interval(market: str, outcome: str) -> tuple[float, float] | None:
    """Celé stavy (počet, resp. rozdiel domáci − hostia), v ktorých noha vyhrá CELÁ; None = noha nie je na osi.
    1X2/DNB/dvojtip a európsky handicap sú intervaly rozdielu, intervalové trhy nesú interval vo výsledku.
    DNB pri remíze vracia vklad -> remíza (0) nie je výhra; dvojtip „12“ nie je interval."""
    mk = parse(market)
    if mk.family in ("totals", "ah"):
        return full_win(market, outcome)
    if mk.family in ("range", "margin"):
        return role_interval(outcome)
    if mk.family == "eh" and mk.line is not None and mk.line.is_integer() and outcome in _EH:
        return _EH[outcome](mk.line)
    return _RESULT.get(mk.family, {}).get(outcome)


def covers(intervals, count: bool) -> bool:
    """Pokrývajú intervaly každý celý stav? Počet od 0, rozdiel od −∞ po +∞."""
    reach = -1 if count else -math.inf
    for lo, hi in sorted(intervals):
        if lo > reach + 1:
            return False
        reach = max(reach, hi)
    return reach == math.inf


_COUNT = ("totals", "range")
_MARGIN = ("ah", "eh", "margin", "dnb", "dc", "h2h")
_NATURAL_UNIT = {"basketball": "pts"}     # víťaz/dvojtip/DNB nemajú jednotku v kľúči, rozdiel je v bodoch
MAX_LEGS = 4


@lru_cache(maxsize=65536)
def axis_dim(sport: str, market: str) -> tuple | None:
    """Os, na ktorej sa trh kombinuje s inými trhmi toho istého zápasu: (os, úsek, jednotka, tím).
    Kľúče s rovnakou osou merajú to isté číslo (počet / rozdiel) v rovnakom úseku a rozsahu.
    Bez osi: futbalový 1X2 (posielame len samostatné 1 / X / 2 – rozhodnutie 6608ac0),
    dvojcestný víťaz, hokej a hádzaná vrátane predĺženia (nájazdy/sedemmetrovky rátajú stávkovky rôzne)."""
    mk, sp = parse(market), SPORTS.get(sport)
    if sp is None or mk.family not in _COUNT + _MARGIN or (mk.family in ("totals", "ah") and mk.line is None):
        return None
    if mk.family == "h2h" and sport == "soccer":
        return None
    period = mk.period
    if mk.family in ("dc", "dnb") and period == "match" and sp.overtime:
        period = "regtime"                       # bare dc/dnb = riadny čas (semantics.engine_market)
    if mk.family == "h2h" and period not in _LEVEL:
        return None
    if period == "match" and sp.overtime and sport not in _NATURAL_UNIT:
        return None
    unit = mk.unit or (_NATURAL_UNIT.get(sport, "") if mk.family in ("h2h", "dc", "dnb") else "")
    return ("count" if mk.family in _COUNT else "margin", period, unit, mk.side)


def best_quote(quotes: list[Quote]) -> Quote:
    return max(quotes, key=lambda q: q.price)


def valid_price(price) -> bool:
    if type(price) is float:
        return 1.0 < price < _INF  # NaN and both infinities fail this comparison.
    return isinstance(price, (int, float)) and not isinstance(price, bool) and math.isfinite(price) and price > 1


def _quick_profit(prices: list[float]) -> float:
    return (1 / sum(1 / p for p in prices) - 1) * 100 + 1e-9


def calc_stakes(prices: list[float], total_stake: float, round_to: float = 0) -> tuple[float, list[float]]:
    """Vráti (zisk v %, vklady). Funguje pre 2 aj 3 výsledky.
    round_to = zaokrúhliť vklady (napr. na celé eurá – nenápadnejšie pre stávkovku).
    Nefinite/≤1 cena, nekladné/non-finite total alebo round_to, alebo total < n*0,01
    -> ValueError (predtým delenie nulou / nan-limbo / tichý zlom súčtu);
    volajúci filtre (_fresh) ceny drží platné, surové vstupy si treba overiť valid_price."""
    if _native_accel.ENABLED and type(prices) in (list, tuple) and prices:
        tt = type(total_stake)
        rt = type(round_to)
        if ((tt is float or (tt is int and total_stake <= _INT_MAX_F64))
                and (rt is float or (rt is int and round_to <= _INT_MAX_F64))
                and 0 < total_stake < _INF and 0 <= round_to < _INF):
            ok = True
            for p in prices:
                tp = type(p)
                if not ((tp is float or (tp is int and p <= _INT_MAX_F64)) and 1 < p < _INF):
                    ok = False
                    break
            if ok:
                res = _native_accel.calc_stakes_native(prices, float(total_stake), float(round_to))
                if res is not None:
                    return res
    if not prices or not all(valid_price(p) for p in prices) \
            or not isinstance(total_stake, (int, float)) or isinstance(total_stake, bool) \
            or not math.isfinite(total_stake) or total_stake <= 0 \
            or not isinstance(round_to, (int, float)) or isinstance(round_to, bool) \
            or not math.isfinite(round_to) or round_to < 0:
        raise ValueError(f"calc_stakes: neplatné ceny {prices!r}, total {total_stake!r} alebo round_to {round_to!r}")
    total_stake = round(float(total_stake), 2)
    if total_stake <= 0 or total_stake < round(len(prices) * 0.01, 2):
        raise ValueError(f"calc_stakes: total {total_stake!r} nedá každú nohu aspoň 0,01 (n={len(prices)})")
    inv_sum = sum(1 / p for p in prices)
    profit_pct = (1 / inv_sum - 1) * 100
    exact = [total_stake * (1 / p) / inv_sum for p in prices]
    stakes = exact
    gain = total_stake * profit_pct / 100        # zisk s presnými vkladmi (v €)
    d_prices = [Decimal(str(p)) for p in prices]

    def sure(c):
        d_c = [Decimal(str(x)) for x in c]
        return min(x * p for x, p in zip(d_c, d_prices)) - sum(d_c)
    # Celé eurá so súčtom presne total_stake: každý vklad nahor alebo nadol (61 + 39 alebo 60 + 40;
    # pri 3 stávkach 3 možnosti), vyber kombináciu s najväčším istým ziskom. Keď celé eurá zoberú
    # viac ako polovicu zisku (malý surebet s nerovnakými kurzami: 1 % -> +0,10 €), skús 0,50 € a 0,10 €;
    # ak ani to nevyjde, ostanú centy.
    import itertools
    for step in ((round_to, round_to / 2, round_to / 10) if round_to else ()):
        if not all(x >= step for x in exact) or len(exact) > 10:     # 2^n kandidátov; nad 10 nôh ostanú centy
            continue
        cands = [[round((math.floor(x / step + 1e-9) + u) * step, 2) for x, u in zip(exact, ups)]
                 for ups in itertools.product((0, 1), repeat=len(exact))]
        exact_sum = [c for c in cands if abs(sum(c) - total_stake) < 1e-6]
        if not exact_sum:
            continue
        best = max(exact_sum, key=sure)
        best_net = sure(best)
        if best_net >= 0 and float(best_net) >= 0.5 * gain - 1e-9:
            stakes = best
            break
    stakes = [round(s, 2) for s in stakes]
    # Cents musí sedieť presne: jednoduché round() dával ±centy mimo total (sum ≠ total_stake)
    # a nulový vklad pri total < n*0,01. Zarovnanie vždy na najhoršiu výplatu (rozdiel na
    # numpy/najlepšiu nohu by istý zisk len znížil); malý vklad sa zdvihne na 0,01 z najväčšej nohy.
    stakes = _cents(stakes, total_stake, prices)
    # Presný desatinný najhorší zisk pre skutočné vklady (aj pri stakes == exact bez float driftu 1/p a sum).
    d_stakes = [Decimal(str(s)) for s in stakes]
    d_total = sum(d_stakes)
    d_net = min(s * p for s, p in zip(d_stakes, d_prices)) - d_total
    profit_pct = 0.0 if d_net == 0 else float(d_net / d_total * 100)
    return profit_pct, stakes


def _cents(stakes: list[float], total: float, prices: list[float]) -> list[float]:
    """Zarovná centové vklady na presné total; zvyšok ide do nohy s najmenšou výplatou
    (pri zarovnávaní nadol z najväčšej, aby výplata neklesla), nulový vklad sa zdvihne na 0,01."""
    out = [round(s, 2) for s in stakes]
    units = int(round(total * 100))
    if units <= 0 or any(round(s * 100) < 0 for s in out):
        return out
    have = int(round(sum(out) * 100))
    while have < units:      # chýbajú centy -> do najhoršej výplaty
        i = min(range(len(out)), key=lambda k: out[k] * prices[k])
        out[i] = round(out[i] + 0.01, 2)
        have += 1
    while have > units and len(out) > 1:   # prebytok z najväčšej nohy, nikdy pod 0,01
        cand = [k for k in range(len(out)) if out[k] > 0.01]
        if not cand:
            break
        i = max(cand, key=lambda k: out[k] * prices[k])
        out[i] = round(out[i] - 0.01, 2)
        have -= 1
    for i, s in enumerate(out):     # nulová noha -> cent z najväčšej výplaty
        if s <= 0:
            cand = [k for k in range(len(out)) if out[k] > 0.01]
            if not cand:
                break
            j = max(cand, key=lambda k: out[k] * prices[k])
            out[i], out[j] = 0.01, round(out[j] - 0.01, 2)
    return out

_SPORT_ALIASES: dict[str, str] = {
    "football": "soccer",
    "hockey": "icehockey",
    "ice-hockey": "icehockey",
    "ice_hockey": "icehockey",
    "table-tennis": "tabletennis",
    "table_tennis": "tabletennis",
}


def _canon_sport(sport: str | None) -> str:
    s = (sport or "").strip().lower()
    return _SPORT_ALIASES.get(s, s)


def _leg_payouts(market: str, legs: list[dict], sport: str | None = None) -> tuple[str, list[dict] | None, list[str]]:
    """Terminal-state výplaty; prekrývajúce sa nohy (crossot_/dnb_/osi) sa sčítajú, nie berie len min.
    Vráti (basis, states|None, uncertainty). Os: výplaty len z celej výhry (full_win) – podlaha,
    čiastočná-výhra/vrátenie skladu-stav môže len pridať; stavy = zástupcovia intervalov.
    Bez sportu sa axis nepreukazuje pri rôznych market reťazcoch (legs_only) — chýbajúce
    pokrytie cien NIKDY nie je dôkaz dvojtajnosti; soccer h2h vyžaduje draw nohu."""
    names = [str(l.get("outcome")) for l in legs]
    canon_sport = _canon_sport(sport)
    sp = SPORTS.get(canon_sport)
    if market.startswith("crossot_"):      # hokej: OT-inclusive single (home/away) vs regulatorny dvojtip
        # Stavy: strana vyhra v regulatorskom case = LEN single; opacna strana = LEN dvojtip;
        # remiza + strana vyhra OT = OBE; remiza + opacna strana vyhra OT = LEN dvojtip.
        if not (sp is not None and sp.overtime and sp.draw):
            return "legs_only", None, ["overlap_unverified"]
        side = market[len("crossot_"):]
        other = "1X" if side == "away" else "X2"
        singles = [l for l in legs if l.get("outcome") == side and l.get("market") in (None, "", "h2h")]
        doubles = [l for l in legs if l.get("outcome") == other and l.get("market") in (None, "", "dc")]
        if side not in ("home", "away") or not singles or not doubles or len(singles) + len(doubles) != len(legs):
            return "legs_only", None, ["overlap_unverified"]
        sp_pay = round(sum(l["stake"] * l["price"] for l in singles), 2)
        dp = round(sum(l["stake"] * l["price"] for l in doubles), 2)
        st = [{"state": f"{side}_regtime", "payout": sp_pay},
              {"state": other, "payout": dp},
              {"state": f"draw+{side}_ot", "payout": round(sp_pay + dp, 2)},
              {"state": f"draw+{other}_ot", "payout": dp}]
        return "cross_states", st, []
    if market.startswith("dnb_"):      # DNB strany vs opacny dvojtip v regulatorskom case
        # Stavy: strana vyhra = LEN DNB; opacna strana = LEN dvojtip; remiza = navratka DNB (1x) + dvojtip.
        if not (sp is not None and sp.draw):
            return "legs_only", None, ["overlap_unverified"]
        side = market[len("dnb_"):]
        other = "1X" if side == "away" else "X2"
        dnbs = [l for l in legs if l.get("outcome") == side and l.get("market") in (None, "", "dnb")]
        dcs = [l for l in legs if l.get("outcome") == other and l.get("market") in (None, "", "dc")]
        if side not in ("home", "away") or not dnbs or not dcs or len(dnbs) + len(dcs) != len(legs):
            return "legs_only", None, ["overlap_unverified"]
        dn = round(sum(l["stake"] * l["price"] for l in dnbs), 2)
        dcp = round(sum(l["stake"] * l["price"] for l in dcs), 2)
        refund = round(sum(l["stake"] for l in dnbs), 2)
        st = [{"state": side, "payout": dn},
              {"state": "draw", "payout": round(refund + dcp, 2)},
              {"state": other, "payout": dcp}]
        return "cross_states", st, []
    def _axis_ok() -> bool:
        mks = [str(l.get("market") or "") for l in legs]
        if not all(mks) or {parse(m).family for m in mks} == {"dc"}:
            return False
        if canon_sport:
            dims = [axis_dim(canon_sport, mk) for mk in mks]
            return all(d is not None for d in dims) and len(set(dims)) == 1
        mk0 = parse(mks[0])
        return len(set(mks)) == 1 and not (mk0.family == "h2h" and mk0.period not in _LEVEL)
    if "~" in market:      # os / dve čiary jedného trhu
        return _axis_payouts(legs) if _axis_ok() else ("legs_only", None, ["axis_dim_mismatch"])
    if market.startswith(("cross_", "crossot_")):      # historické krížové kľúče bez _axis skupiny
        return _axis_payouts(legs) if _axis_ok() else ("legs_only", None, ["axis_dim_mismatch"])
    needed = None
    try:
        mk = parse(market)
        if mk.family == "h2h" and mk.period == "match" and "draw" not in names:
            # 2-way h2h vyžaduje kanonický šport (bez remízy alebo s OT); chýbajúca remíza bez sportu nie je dôkaz.
            needed = ("home", "away") if (sp is not None and (not sp.draw or sp.overtime)) else ("home", "draw", "away")
        elif canon_sport == "soccer" and mk.family == "h2h" and mk.period in ("match", "regtime", "half1", "half2"):
            needed = ("home", "draw", "away")     # futbal 1X2: remíza povinná, chýbajúca noha = neúplné
        elif mk.way and mk.family.startswith("x:"):
            parts = combo_parts(market)
            if parts and any(parse(p).period == "match" for p in parts) and sp is None:
                outs = combo_outcomes(market)
                needed = outs if (outs is not None and len(outs) == mk.way) else None
            else:
                needed = required_outcomes(market, {o: [None] for o in names}, sport=canon_sport or None)
        else:
            needed = _call_required_outcomes(market, {o: [None] for o in names}, canon_sport or None)
    except Exception:
        needed = None
    if needed and set(names) == set(needed) and len(names) == len(needed):
        return "market_outcomes", [{"state": l.get("outcome"), "payout": round(l["stake"] * l["price"], 2)} for l in legs], []
    if _axis_ok():
        return _axis_payouts(legs)     # neznámy samostatný trh: skús osu, inak legs_only-fallback
    return "legs_only", None, ["axis_dim_mismatch"]


def _axis_payouts(legs: list[dict]) -> tuple[str, list[dict] | None, list[str]]:
    """Podlaha z celej výhry na spoločnej osi (leg_interval); None keď noha nemá interval/pokrytie."""
    items, bounds = [], []
    for l in legs:
        mk = str(l.get("market") or "")
        iv = leg_interval(mk, str(l.get("outcome"))) if mk else None
        if iv is None:
            return "legs_only", None, []
        items.append((iv, l))
        bounds += [b for b in iv if not math.isinf(b)]
    lo, hi = (min(bounds) - 1, max(bounds) + 1) if bounds else (-1, 1)
    count = all(parse(str(l.get("market"))).family in ("totals", "range") for l in legs)
    reps = sorted({min(max(int(b) + d, 0 if count else int(b) + d), int(hi)) for b in bounds for d in (-1, 0, 1)}
                  | {max(int(lo), 0 if count else int(lo)), int(hi)})
    if len(reps) > 64:
        return "legs_only", None, ["state_space_too_large"]
    states = []
    for x in reps:
        pay = sum(l["stake"] * l["price"] for iv, l in items if iv[0] <= x <= iv[1])
        states.append({"state": str(x), "payout": round(pay, 2)})
    return "full_win_floor", states, ["floor_full_win_only"]


def allocation_presentation(source, total_stake: float | None = None, round_to: float = 0,
                            min_profit_pct: float = 0.0, *, sport: str | None = None,
                            settlement: str | None = None, klass: str | None = None,
                            basis: str | None = None, assumptions=None, risks=None,
                            market: str | None = None) -> dict:
    """Prezentácia prideľovania vkladov pre Inspector (JSON-ready dict, nikdy nehádže výnimku).

    source: Surebet | iterable Leg/dict{outcome,bookmaker,price,stake?,market?} | iterable cien.
    market= explicitný kanonický trh príležitosti pre dict legs (crossot_*/dnb_*/cross_*):
    bez neho cross tvary padajú do legs_only, lebo per-leg markety (h2h+dc) samy trh neurčujú.
    total_stake daný -> vklady prepočítané calc_stakes(prices,total,round_to); inak sa hodnotia
    vklady ako sú (as_allocated). Výplaty po koncových stavoch sčítavajú prekrývajúce sa nohy
    (crossot: regulačná výhra strany = len single, draw+OT výhra strany = obe;
    dnb: výhra strany = len DNB, remíza = návratka DNB + výhra dvojtipu).
    osové nohy = podlaha len z celej výhry (čiastočná výhra/vrátenie môže len pridať).
    profit_pct = najhorší koncový stav; delta_* = strata voči teoretickým presným vkladom.
    Volajúci MUSÍ dodať kanonický kontext pre garanciu: market + per-leg `market`, `sport`,
    `settlement`, `klass` — chýbajúce pokrytie cien nie je dôkaz dvojtajnosti."""
    errors: list[str] = []
    market_v, legs_in, settlement_v = (str(market) if market else ""), [], settlement
    klass_v, assumptions_v = klass, list(assumptions) if assumptions else []
    risks_v, reasons_v, basis_v = (list(risks) if risks else []), [], basis
    if isinstance(source, Surebet):
        market_v, legs_in = str(source.market), list(source.legs)
        settlement_v, klass_v = source.settlement, source.klass
        assumptions_v, risks_v, reasons_v = list(source.assumptions), list(source.risks), list(source.reasons)
        basis_v = getattr(source, "basis", None)
        if sport is None:
            sport = source.event.sport    # kanonický šport je súčasťou Surebetu
        # total_stake=None = hodnotiť vklady ako sú (as_allocated); prepočet len na výslovnú žiadosť volajúceho
    else:
        try:
            legs_in = list(source)
        except TypeError:
            legs_in = []
    rows: list[dict] = []
    for it in legs_in:
        if isinstance(it, (int, float)) and not isinstance(it, bool):
            rows.append({"outcome": None, "bookmaker": None, "price": it, "stake": None, "market": market_v})
        elif isinstance(it, dict):
            rows.append({"outcome": it.get("outcome"), "bookmaker": it.get("bookmaker"),
                         "price": it.get("price"), "stake": it.get("stake"),
                         "market": it.get("market") or (leg_market(market_v, it.get("outcome")) if market_v else None)})
        elif hasattr(it, "price") and hasattr(it, "stake"):
            rows.append({"outcome": getattr(it, "outcome", None), "bookmaker": getattr(it, "bookmaker", None),
                         "price": it.price, "stake": it.stake,
                         "market": leg_market(market_v, getattr(it, "outcome", None)) if market_v else None})
        else:
            rows.append({"outcome": None, "bookmaker": None, "price": None, "stake": None, "market": market_v})
            errors.append("incomplete_legs")
    prices = [r["price"] for r in rows]
    if not rows or len(rows) < 2:
        errors.append("incomplete_legs")
    if any(not valid_price(p) for p in prices):
        errors.append("invalid_price")
    if total_stake is not None and (not isinstance(total_stake, (int, float)) or isinstance(total_stake, bool)
                                    or not math.isfinite(total_stake) or total_stake <= 0):
        errors.append("invalid_total")
        total_stake = None
    if not isinstance(min_profit_pct, (int, float)) or isinstance(min_profit_pct, bool) \
            or not math.isfinite(min_profit_pct):
        errors.append("invalid_min_profit")
        min_profit_pct = 0.0
    note = "as_allocated"
    stakes: list[float] | None = None
    theoretical_pct = theoretical_payout = None
    if not errors:
        try:
            inv = sum(1 / p for p in prices)
            theoretical_pct = round((1 / inv - 1) * 100, 10)
        except Exception:
            errors.append("invalid_price")
    if not errors and total_stake is not None:
        try:
            _, stakes = calc_stakes(prices, float(total_stake), round_to)
            note = "step_rounding_recomputed" if round_to else "cents_recomputed"
            theoretical_payout = round(float(total_stake) * (1 + theoretical_pct / 100), 2)
        except ValueError:
            errors.append("invalid_price")
    if not errors and stakes is None:
        if any(s is None or not isinstance(s, (int, float)) or isinstance(s, bool)
               or not math.isfinite(s) or s <= 0 for s in (r["stake"] for r in rows)):
            errors.append("invalid_stake")
        else:
            stakes = [round(float(r["stake"]), 2) for r in rows]
            total_stake = round(sum(stakes), 2)
            theoretical_payout = round(total_stake * (1 + theoretical_pct / 100), 2) if total_stake else None
    if errors:
        def _jv(v):
            return v if v is None or (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)) else None
        return {"valid": False, "errors": errors, "payout_basis": "invalid",
                "legs": [{"outcome": r["outcome"], "bookmaker": r["bookmaker"], "price": _jv(r["price"]),
                          "stake": _jv(round(float(r["stake"]), 2)) if isinstance(r.get("stake"), (int, float)) and not isinstance(r.get("stake"), bool) else None,
                          "payout": None, "share_pct": None} for r in rows],
                "states": None, "total_stake": None, "requested_total_stake": _jv(total_stake),
                "profit_pct": None, "profit_eur": None, "worst_payout": None, "best_payout": None,
                "theoretical_profit_pct": _jv(theoretical_pct), "theoretical_payout": _jv(theoretical_payout),
                "delta_pct": None, "delta_eur": None, "guarantee_safe": False, "profitable": False,
                "meets_min_profit": False, "rounding_note": note, "constraints": [], "uncertainty": [],
                "settlement": settlement_v, "settlement_basis": basis_v, "klass": klass_v,
                "assumptions": assumptions_v, "risks": risks_v, "reasons": reasons_v}
    total = round(sum(stakes), 2)
    if total <= 0 or any(not math.isfinite(s) or s <= 0 for s in stakes):
        return {"valid": False, "errors": ["invalid_stake"], "payout_basis": "invalid",
                "legs": [{"outcome": r["outcome"], "bookmaker": r["bookmaker"],
                          "price": r["price"] if valid_price(r["price"]) else None,
                          "stake": round(s, 2) if math.isfinite(s) else None, "payout": None, "share_pct": None}
                         for r, s in zip(rows, stakes)],
                "states": None, "total_stake": None, "requested_total_stake": total_stake,
                "profit_pct": None, "profit_eur": None, "worst_payout": None, "best_payout": None,
                "theoretical_profit_pct": theoretical_pct, "theoretical_payout": theoretical_payout,
                "delta_pct": None, "delta_eur": None, "guarantee_safe": False, "profitable": False,
                "meets_min_profit": False, "rounding_note": note, "constraints": [], "uncertainty": [],
                "settlement": settlement_v, "settlement_basis": basis_v, "klass": klass_v,
                "assumptions": assumptions_v, "risks": risks_v, "reasons": reasons_v}
    legs_out = [{"outcome": r["outcome"], "bookmaker": r["bookmaker"], "price": r["price"], "market": r["market"],
                 "stake": round(s, 2), "payout": round(s * r["price"], 2),
                 "share_pct": round(100 * s / total, 2)}
                for r, s in zip(rows, stakes)]
    eff_market = market_v or (rows[0]["market"] if rows and all(r["market"] == rows[0]["market"] for r in rows) else "")
    basis_out, states, uncertainty = _leg_payouts(eff_market or "", legs_out, sport)
    if states:
        for st in states:
            st["profit_eur"] = round(st["payout"] - total, 2)
            st["profit_pct"] = round(100 * (st["payout"] / total - 1), 2) if total > 0 else None
        worst = min(st["payout"] for st in states)
        def _prod(l):
            return Decimal(str(l["stake"])) * Decimal(str(l["price"]))
        raw_payouts = []
        for st in states:
            name = st["state"]
            if basis_out == "market_outcomes":
                raw_payouts.append(next(_prod(l) for l in legs_out if l["outcome"] == name))
            elif basis_out == "full_win_floor":
                x = int(name)
                raw_payouts.append(sum((_prod(l) for l in legs_out
                                       if (lambda iv: iv and iv[0] <= x <= iv[1])(leg_interval(str(l.get("market") or ""), str(l.get("outcome"))))), Decimal(0)))
            elif name.endswith("_regtime"):
                raw_payouts.append(sum((_prod(l) for l in legs_out if l["outcome"] == name[:-len("_regtime")]), Decimal(0)))
            elif name == "draw":
                raw_payouts.append(sum((Decimal(str(l["stake"])) for l in legs_out if l.get("market") == "dnb"), Decimal(0))
                                   + sum((_prod(l) for l in legs_out if l.get("market") == "dc"), Decimal(0)))
            elif name.startswith("draw+"):
                side = name[len("draw+"):-3] if name.endswith("_ot") else name[len("draw+"):]
                if side in ("home", "away"):
                    raw_payouts.append(sum((_prod(l) for l in legs_out), Decimal(0)))
                else:
                    raw_payouts.append(sum((_prod(l) for l in legs_out if l["outcome"] == side), Decimal(0)))
            else:
                raw_payouts.append(sum((_prod(l) for l in legs_out if l["outcome"] == name), Decimal(0)))
        worst_raw = min(raw_payouts) if raw_payouts else Decimal(str(worst))
    else:
        states = [{"state": str(l["outcome"]), "payout": l["payout"],
                   "profit_eur": round(l["payout"] - total, 2),
                   "profit_pct": round(100 * (l["payout"] / total - 1), 2) if total > 0 else None} for l in legs_out]
        worst = min(l["payout"] for l in legs_out)
        worst_raw = min(Decimal(str(l["stake"])) * Decimal(str(l["price"])) for l in legs_out)
        uncertainty += ["overlap_unverified"]
    profit_pct = round(100 * (worst / total - 1), 2) if total > 0 else None
    floor_money = min(Decimal(str(worst)), worst_raw)
    total_d = Decimal(str(total))
    profitable = bool(total > 0 and floor_money > total_d)
    meets = bool(total > 0 and floor_money >= total_d * (1 + Decimal(str(min_profit_pct)) / 100))
    full_cent = bool(total > 0 and floor_money >= total_d + Decimal("0.01"))
    constraints: list[str] = []
    if settlement_v:
        constraints.append(f"settlement_{settlement_v}")
    if assumptions_v:
        constraints += [f"assumption:{a}" for a in assumptions_v]
    if risks_v:
        constraints += [f"risk:{r}" for r in risks_v]
    if klass_v == PROVISIONAL:
        constraints.append("provisional")
    guarantee = bool(full_cent and basis_out != "legs_only" and meets
                     and settlement_v == "verified" and klass_v == CONFIRMED)
    return {"valid": True, "errors": [], "payout_basis": basis_out, "legs": legs_out, "states": states,
            "total_stake": total, "requested_total_stake": total_stake,
            "profit_pct": profit_pct, "profit_eur": round(worst - total, 2),
            "worst_payout": round(worst, 2), "best_payout": round(max(st["payout"] for st in states), 2),
            "theoretical_profit_pct": theoretical_pct, "theoretical_payout": theoretical_payout,
            "delta_pct": round(profit_pct - theoretical_pct, 2) if profit_pct is not None and theoretical_pct is not None else None,
            "delta_eur": round(worst - theoretical_payout, 2) if theoretical_payout is not None else None,
            "guarantee_safe": guarantee,
            "profitable": profitable,
            "meets_min_profit": meets,
            "rounding_note": note, "constraints": constraints, "uncertainty": uncertainty,
            "settlement": settlement_v, "settlement_basis": basis_v, "klass": klass_v,
            "assumptions": assumptions_v, "risks": risks_v, "reasons": reasons_v}


# Hokej: víťaz vrátane predĺženia (h2h, Bet365 Money Line) + opačná dvojitá šanca v riadnom čase (Tipsport).
# Pokryje každý výsledok: domáci v 60 min -> h2h; remíza po 60 min -> X2 (a možno aj h2h); hostia -> X2.
CROSS_OT = (("home", "X2"), ("away", "1X"))
# Stávka bez remízy (DNB) vs. dvojitá šanca: domáci DNB + X2, hostia DNB + 1X. Pri výhre DNB tímu vyhrá DNB, pri remíze sa DNB
# vráti a vyhrá dvojtip, pri výhre druhého tímu vyhrá dvojtip -> zaručený zisk je ako pri dvoch výsledkoch
# (1/kurz1 + 1/kurz2 < 1), pri remíze je zisk navyše vyšší. Počíta sa teda konzervatívne.
DNB_CROSS = (("home", "X2"), ("away", "1X"))


# Rodiny stávkoviek na jednom mieste (WP3.4/K9): adaptéry (INFO.family) + legacy deklarácie
# (providers.LEGACY_FAMILIES), bez duplicitných literálov inde. TipsportSK deklaruje adaptér
# aj legacy rovnakú rodinu; pri spore vyhráva adaptér (registry), preto je v mapie druhý.
BOOK_FAMILY = {**providers.LEGACY_FAMILIES, **registry.families()}


def book_family(bookmaker: str) -> str:
    return BOOK_FAMILY.get(bookmaker, bookmaker)


def _fresh(quotes: list[Quote], max_age_sec: float | None, now: float,
           books: list[str] | None = None, exclude: list[str] | None = None) -> list[Quote]:
    # expires stráži zdroj sám (potvrdenie + jeho max. vek) a platí aj pri vypnutom max_age_sec: zoznamy
    # eventov žijú v cache providerov dlhšie než jednotlivé kurzy
    quotes = [q for q in quotes if valid_price(q.price) and (q.expires is None or now <= q.expires)]
    if books:
        quotes = [q for q in quotes if book_ok(q.bookmaker, books)]
    if exclude:
        quotes = [q for q in quotes if not book_ok(q.bookmaker, exclude)]
    if not max_age_sec:
        return quotes
    # WP1.6 (K2): vekový limit znamená POZNANÝ vek – kurz bez updated aj expires je nepoužiteľný
    return [q for q in quotes if isinstance(q.updated, (int, float)) and not isinstance(q.updated, bool)
            and math.isfinite(q.updated) and now - q.updated <= max_age_sec]


def book_ok(bookmaker: str, books: list[str] | None) -> bool:
    """books = časti názvov ("bet365", "tipsport", "pinnacle"…); prázdne = všetky stávkovky."""
    return not books or _book_ok(bookmaker, tuple(books))


@lru_cache(maxsize=4096)
def _book_ok(bookmaker: str, books: tuple) -> bool:
    name = bookmaker.lower()
    return any(b in name for b in books)


def leg_market(market: str, outcome: str) -> str:
    """Kombinované trhy (víťaz vs. dvojitá šanca, pár čiar `horná~dolná`) majú nohy v dvoch rôznych trhoch."""
    if "~" in market:
        return leg_key(market, outcome)
    mk = parse(market)            # kombinované trhy nesú celý kľúč v family (cross_home, dnb_home)
    if mk.family.startswith(("cross_", "crossot_")):
        return "h2h" if outcome in ("home", "away", "draw") else "dc"
    if mk.family.startswith("dnb_"):
        return "dnb" if outcome in ("home", "away") else "dc"
    return market


def _top_families(quotes: list[Quote], family) -> list[Quote]:
    """Kurzy, ktoré môžu byť v najlacnejšej dvojici z rôznych rodín: cena aspoň druhé najlepšie maximum
    rodiny. Lacnejšiu nohu nižšej ceny nahradí maximum jednej z dvoch najlepších rodín (aspoň jedna
    je iná než rodina druhej nohy), preto každá najlacnejšia dvojica ostane; poradie sa zachová, takže
    aj `min` vyberie tú istú dvojicu ako nad celými zoznamami (O(B) namiesto O(B²) pri 100 knihách)."""
    top: dict[str, float] = {}
    for q in quotes:
        f = family(q.bookmaker)
        if q.price > top.get(f, -math.inf):
            top[f] = q.price
    if len(top) < 2:
        return quotes
    second = sorted(top.values(), reverse=True)[1]
    return [q for q in quotes if q.price >= second]


def _pair(ev, market, a_name, a_quotes, b_name, b_quotes, total_stake, min_profit, max_profit, round_to=0,
          family=book_family):
    if not a_quotes or not b_quotes:
        return None
    # najlepšia dvojica z RÔZNYCH stávkoviek (nie len najlepší kurz z každej strany)
    a_quotes, b_quotes = _top_families(a_quotes, family), _top_families(b_quotes, family)
    pairs = [(qa, qb) for qa in a_quotes for qb in b_quotes if family(qa.bookmaker) != family(qb.bookmaker)]
    if not pairs:
        return None
    qa, qb = min(pairs, key=lambda p: 1 / p[0].price + 1 / p[1].price)
    prices = [qa.price, qb.price]
    if not (min_profit <= _quick_profit(prices) <= max_profit):
        return None                    # rýchla kontrola pred výpočtom vkladov (zaokrúhľovanie je drahšie)
    profit, stakes = calc_stakes(prices, total_stake, round_to)
    if not (min_profit <= profit <= max_profit):
        return None
    legs = []
    for o_name, q in ((a_name, qa), (b_name, qb)):
        idx_s = stakes[0] if o_name is a_name else stakes[1]
        qr = _resolve_quote(ev, leg_market(market, o_name), o_name, q)
        legs.append(Leg(o_name, qr.bookmaker, qr.price, idx_s, qr.link, qr.updated, qr.slip, qr.where, quote=qr))
    return Surebet(ev, market, round(profit, 2), round(sum(stakes), 2), legs)


def _best_mixed(outcomes: dict[str, list[Quote]], needed: tuple[str, ...], family=book_family) -> dict | None:
    """Najlepšia kombinácia (najmenší súčet 1/kurz) s aspoň dvoma rôznymi stávkovkami. Volá sa, keď sú
    najlepšie kurzy všetkých výsledkov u jednej stávkovky F: optimum vymení presne jeden výsledok za jeho
    najlepší kurz inej stávkovky (každá ďalšia výmena súčet len zvýši) – lineárne aj pri 18 výsledkoch."""
    ranked = {o: sorted(outcomes[o], key=lambda q: q.price, reverse=True) for o in needed}
    if not all(ranked.values()):
        return None
    best = {o: qs[0] for o, qs in ranked.items()}
    fams = {family(q.bookmaker) for q in best.values()}
    if len(fams) > 1:
        return best
    swap, cost = None, math.inf
    for o, qs in ranked.items():
        alt = next((q for q in qs if family(q.bookmaker) not in fams), None)
        if alt is not None and 1 / alt.price - 1 / best[o].price < cost:
            swap, cost = (o, alt), 1 / alt.price - 1 / best[o].price
    return None if swap is None else {**best, swap[0]: swap[1]}


FLIP_RATIO = 1.5          # o koľko musí byť jeden tím jasný favorit, aby sa strana brala ako „istá“
_MAIN_MARKETS = ("h2h_regtime", "h2h")


class _NativeUnsafe(TypeError):
    """Platná cena, ktorú nemožno presne odovzdať ako C double (int > 2^53, podtriedy int/float):
    celý natívny pokus sa vzdá (_FALLBACK) a rozhodne čistý Python s Decimal(str(p)). Cenu nikdy nezahodí."""


def _native_guard(fn):
    """Natívny pokus pri _NativeUnsafe vráti _FALLBACK (čistý Python), nikdy nevynechá kurz."""
    import functools

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except _NativeUnsafe:
            return _FALLBACK
    return wrapper


def _snap_parts(mk):
    """Vráti (ploché časti, swapped_any) pre SnapshotMarkets, inak None.

    Časti sú `mk._flat_parts()` (single pohľady v poradí `_get_market`, aj z vnorených skupín);
    `swapped_any` je None, ak žiadna časť nie je prehodená (rýchla cesta), inak True –
    prehodený kľúč sa vtedy hľadá cez `src._swap_map()`. Riadky môžu byť 8-tice aj kompaktné
    5-tice `(role, price, slot, mid, sid)` s `src._meta = (book, link, fid, src, token)`."""
    if type(mk) is not SnapshotMarkets:
        return None
    parts = mk._flat_parts()
    return parts, (True if any(sw for _, sw in parts) else None)


def _row_view(src, rows):
    """(index ceny, index slotu, kniha pre kompaktné riadky alebo None) pre riadky jednej single časti."""
    meta = src._meta
    if meta is not None and len(rows[0]) == 5:
        return 1, 2, meta[0]
    return 2, 4, None


def _fast_valid_price(p) -> bool:
    tp = type(p)
    if tp is float:
        return 1.0 < p < _INF
    if tp is int:
        if p > _INT_MAX_F64:
            raise _NativeUnsafe(p)
        return 1 < p
    if valid_price(p):
        raise _NativeUnsafe(p)
    return False


def _fast_num_ok(x) -> bool:
    tx = type(x)
    if tx is float:
        return not math.isnan(x)
    if tx is int:
        return -_INT_MAX_F64 <= x <= _INT_MAX_F64
    return isinstance(x, (int, float)) and not isinstance(x, bool) and not math.isnan(x)


def _fast_finite_ok(x) -> bool:
    tx = type(x)
    if tx is float:
        return math.isfinite(x)
    if tx is int:
        return -_INT_MAX_F64 <= x <= _INT_MAX_F64
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _snap_raw_outcomes(parts, swap_revs, key: str) -> dict[str, list]:
    """Zoskupí surové riadky trhu `key` podľa role bez tvorby _SnapshotQuote.
    Každý záznam v zozname je plochá pätica za sebou: (book, price, expires, updated) v presnom poradí _build."""
    outs: dict[str, list] = {}
    for src, swapped in parts:
        if swapped:
            raw_m = src._swap_map().get(key)
            if raw_m is None:
                continue
            rows = src._data.get(raw_m)
        else:
            rows = src._data.get(key)
        if not rows:
            continue
        dl = src.deadlines[0]
        s_exp = src._slot_expiries
        s_upd = src._slot_updates
        meta = src._meta
        if meta is not None and len(rows[0]) == 5:
            cbook = meta[0]
            for role, price, slot, _, _ in rows:
                o = _swapped_outcome(raw_m, role) if swapped else role
                end = s_exp[slot]
                exp = end if dl is None or end <= dl else dl
                at = s_upd[slot]
                bucket = outs.get(o)
                if bucket is None:
                    outs[o] = [cbook, price, exp, at]
                else:
                    bucket.append(cbook)
                    bucket.append(price)
                    bucket.append(exp)
                    bucket.append(at)
        else:
            for role, book, price, _, slot, _, _, _ in rows:
                o = _swapped_outcome(raw_m, role) if swapped else role
                end = s_exp[slot]
                exp = end if dl is None or end <= dl else dl
                at = s_upd[slot]
                bucket = outs.get(o)
                if bucket is None:
                    outs[o] = [book, price, exp, at]
                else:
                    bucket.append(book)
                    bucket.append(price)
                    bucket.append(exp)
                    bucket.append(at)
    return outs


def _flipped_books_snap(parts, swap_revs, max_age_sec, now, books, exclude) -> set[str]:
    for market in _MAIN_MARKETS:
        outs = _snap_raw_outcomes(parts, swap_revs, market)
        h_raw = outs.get("home")
        a_raw = outs.get("away")
        if not h_raw or not a_raw:
            continue
        h_max: dict[str, float] = {}
        a_max: dict[str, float] = {}
        check_age = bool(max_age_sec)
        for target, raw in ((h_max, h_raw), (a_max, a_raw)):
            for idx in range(0, len(raw), 4):
                book, price, exp, at = raw[idx], raw[idx + 1], raw[idx + 2], raw[idx + 3]
                if not _fast_valid_price(price):
                    continue
                if exp is not None and not (now <= exp):
                    continue
                if books and not book_ok(book, books):
                    continue
                if exclude and book_ok(book, exclude):
                    continue
                if check_age and not (isinstance(at, (int, float)) and not isinstance(at, bool)
                                      and math.isfinite(at) and now - at <= max_age_sec):
                    continue
                prev = target.get(book)
                if prev is None or price > prev:
                    target[book] = price
        side: dict[str, int] = {}
        ratio = FLIP_RATIO
        for book in h_max.keys() & a_max.keys():
            h, a = h_max[book], a_max[book]
            if h > 1 and a > 1:
                side[book] = 1 if a >= h * ratio else -1 if h >= a * ratio else 0
        home_fav = {b for b, s in side.items() if s == 1}
        away_fav = {b for b, s in side.items() if s == -1}
        if home_fav and away_fav:
            if len(home_fav) == len(away_fav):
                return home_fav | away_fav
            return home_fav if len(home_fav) < len(away_fav) else away_fav
    return set()


def flipped_books(ev: Event, quotes_of=None) -> set[str]:
    """Stávkovky, ktoré majú pri zápase favorita na OPAČNEJ strane než ostatné – tímy sú u nich prehodené
    (12. 11. 2026: hokej ženy Japonsko – Rakúsko, Tipsport domáci 3.89 vs Fortuna hostia 4.2 = falošný surebet 36 %).
    Skutočný trh sa v tom, kto je jasný favorit, nelíši; pri nerozhodnom pomere (1 : 1) sa vyradia obe strany.
    `quotes_of` = kurzy po filtroch hľadania (čerstvosť, stávkovky); hlasovať smie len to, čo by hľadanie použilo."""
    if _native_accel.ENABLED and quotes_of is not None and not getattr(quotes_of, "_has_stats", True):
        meta = getattr(quotes_of, "_meta", None)
        if meta is not None:
            sp = _snap_parts(ev.markets)
            if sp is not None:
                try:
                    return _flipped_books_snap(sp[0], sp[1], meta[0], meta[1], meta[2], meta[3])
                except _NativeUnsafe:
                    pass
    mk = ev.markets
    for market in _MAIN_MARKETS:
        if quotes_of is not None:
            out = (quotes_of(market) if market in mk else None) or {}
        else:
            out = mk.get(market) or {}
        home, away = out.get("home"), out.get("away")
        if not home or not away:
            continue
        # One maximum per bookmaker per side, not a rescan of both lists for
        # every book. A missing side has no vote, even if its other side is valid.
        h_max, a_max = {}, {}
        for best, quotes in ((h_max, home), (a_max, away)):
            for q in quotes:
                p, b = q.price, q.bookmaker
                if valid_price(p) and p > best.get(b, 0):
                    best[b] = p
        home_fav, away_fav = set(), set()
        for book, h in h_max.items():
            a = a_max.get(book)
            if a is None:
                continue
            if a >= h * FLIP_RATIO:
                home_fav.add(book)
            elif h >= a * FLIP_RATIO:
                away_fav.add(book)
        if home_fav and away_fav:
            if len(home_fav) == len(away_fav):
                return home_fav | away_fav
            return home_fav if len(home_fav) < len(away_fav) else away_fav
    return set()


@lru_cache(maxsize=65536)
def _line_dim(market: str):
    """Kľúč trhu bez čiary (totals/ah s čiarou), inak None – raz na kľúč, nie na zápas a sken."""
    mk = parse(market)
    return replace(mk, line=None) if mk.family in ("totals", "ah") and mk.line is not None else None


def _line_pairs(ev: Event, filt, total_stake, min_profit, max_profit, round_to, family) -> list[Surebet]:
    """Over/home na jednej čiare + under/away na inej čiare toho istého trhu (rovnaký šport, úsek, rozsah,
    jednotka aj tím – kľúč bez čiary). Dvojica platí, len keď v KAŽDOM celom stave vyhrá aspoň jedna noha
    celá (full_win): stávky s rovnakou výplatou potom dajú v každom stave aspoň R, takže calc_stakes
    (štandardný vzorec) je dolná hranica zisku – aj pri celých a štvrtinových čiarach s vrátením vkladu.
    Rovnaká celá/štvrtinová čiara (over 2.0 + under 2.0) pokrytie nesplní: stav 2 nevyhrá nikto celý.
    Zo skupiny ide najlepšia dvojica; trh `horná~dolná` (leg_market vráti kľúč nohy)."""
    found = []
    for dim, keys in _line_groups(ev).items():
        if len(keys) >= 2:
            best = _line_best(ev, dim, keys, filt, total_stake, min_profit, max_profit, round_to, family)
            if best:
                found.append(best)
    return found


def _line_groups(ev: Event) -> dict:
    """Trhy totals/ah s čiarou podľa kľúča bez čiary, v poradí ev.markets (nezávisí od cien)."""
    groups: dict = {}
    for market in ev.markets:
        dim = _line_dim(market)
        if dim is not None:
            groups.setdefault(dim, []).append(market)
    return groups


@_native_guard
def _line_best_native(ev: Event, dim, keys, filt, total_stake, min_profit, max_profit, round_to, family):
    k_len = len(keys)
    if (k_len < 2 or getattr(filt, "_has_stats", False)
            or not _fast_finite_ok(total_stake) or total_stake <= 0
            or not _fast_finite_ok(round_to) or round_to < 0
            or not _fast_num_ok(min_profit) or not _fast_num_ok(max_profit)):
        return _FALLBACK
    up, down = ("over", "under") if dim.family == "totals" else ("home", "away")
    lo_list: list[int] = []
    hi_list: list[int] = []
    for k in keys:
        lv = full_win(k, up)[0]
        hv = full_win(k, down)[1]
        if not (-_AXIS_BOUND_MAX <= lv <= _AXIS_BOUND_MAX and -_AXIS_BOUND_MAX <= hv <= _AXIS_BOUND_MAX):
            return _FALLBACK
        lo_list.append(int(lv))
        hi_list.append(int(hv))

    fmeta = getattr(filt, "_meta", None)
    inv_cut = (1.0 / (1.0 + (min_profit - 1e-3) / 100.0)) if -99.0 < min_profit < 1e9 else _INF
    sp = _snap_parts(ev.markets)

    # Fast scalar ceiling precheck BEFORE any array packing / book filtering / FFI:
    # ~96% of line ladders have ZERO viable (ka, kb) pairs!
    tu_list: list[float] = []
    td_list: list[float] = []
    max_up = 0.0
    max_dn = 0.0
    if sp is not None:
        parts, swap_any = sp
        if swap_any is None:
            datas = tuple(src._data for src, _ in parts)
            for k in keys:
                mu = 0.0
                md = 0.0
                for data in datas:
                    rows = data.get(k)
                    if not rows:
                        continue
                    if len(rows[0]) == 5:
                        for role, p, _, _, _ in rows:
                            if role == up:
                                if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                    if p > mu:
                                        mu = float(p)
                            elif role == down:
                                if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                    if p > md:
                                        md = float(p)
                    else:
                        for role, _, p, _, _, _, _, _ in rows:
                            if role == up:
                                if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                    if p > mu:
                                        mu = float(p)
                            elif role == down:
                                if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                    if p > md:
                                        md = float(p)
                tu_list.append(mu)
                td_list.append(md)
                if mu > max_up:
                    max_up = mu
                if md > max_dn:
                    max_dn = md
        else:
            part_maps = tuple((src._data, sw, src._swap_map() if sw else None) for src, sw in parts)
            for k in keys:
                mu = 0.0
                md = 0.0
                for data, swapped, smap in part_maps:
                    if swapped:
                        raw_m = smap.get(k)
                        if raw_m is None:
                            continue
                        rows = data.get(raw_m)
                    else:
                        rows = data.get(k)
                    if not rows:
                        continue
                    pi = 1 if len(rows[0]) == 5 else 2
                    for row in rows:
                        role = _swapped_outcome(raw_m, row[0]) if swapped else row[0]
                        if role == up:
                            p = row[pi]
                            if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                if p > mu:
                                    mu = float(p)
                        elif role == down:
                            p = row[pi]
                            if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                if p > md:
                                    md = float(p)
                tu_list.append(mu)
                td_list.append(md)
                if mu > max_up:
                    max_up = mu
                if md > max_dn:
                    max_dn = md
    else:
        ev_mkts = ev.markets
        for k in keys:
            mk = ev_mkts[k]
            mu = 0.0
            qs_u = mk.get(up)
            if qs_u:
                for q in qs_u:
                    p = q.price
                    if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                        if p > mu:
                            mu = float(p)
            md = 0.0
            qs_d = mk.get(down)
            if qs_d:
                for q in qs_d:
                    p = q.price
                    if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                        if p > md:
                            md = float(p)
            tu_list.append(mu)
            td_list.append(md)
            if mu > max_up:
                max_up = mu
            if md > max_dn:
                max_dn = md

    if max_up <= 1.0 or max_dn <= 1.0 or (1.0 / max_up + 1.0 / max_dn) > inv_cut:
        return None
    if k_len <= 64:
        any_viable = False
        for i in range(k_len):
            ta = tu_list[i]
            if ta <= 1.0:
                continue
            la = lo_list[i]
            inva = 1.0 / ta
            if inva + 1.0 / max_dn > inv_cut:
                continue
            for j in range(k_len):
                if i == j or la > hi_list[j] + 1:
                    continue
                tb = td_list[j]
                if tb > 1.0 and inva + 1.0 / tb <= inv_cut:
                    any_viable = True
                    break
            if any_viable:
                break
        if not any_viable:
            return None

    lo_arr = array.array("i", lo_list)
    hi_arr = array.array("i", hi_list)
    top_up_arr = array.array("d", tu_list)
    top_down_arr = array.array("d", td_list)

    fam_map: dict = {}
    book_fam_cache: dict[str, int] = {}

    def _fam_id(book: str) -> int:
        fid = book_fam_cache.get(book)
        if fid is not None:
            return fid
        f = family(book)
        fid = fam_map.get(f)
        if fid is None:
            fid = len(fam_map) + 1
            fam_map[f] = fid
        book_fam_cache[book] = fid
        return fid

    up_offsets = array.array("I", [0])
    up_prices = array.array("d")
    up_fams = array.array("I")
    down_offsets = array.array("I", [0])
    down_prices = array.array("d")
    down_fams = array.array("I")

    try:
        if fmeta is not None:
            max_age_sec, now, books, exclude, bad = fmeta
            if not _fast_num_ok(now) or (max_age_sec and not _fast_num_ok(max_age_sec)):
                return _FALLBACK
            check_age = bool(max_age_sec)
            book_el_cache: dict[str, int] = {}

            def _book_el(book: str) -> int:
                v = book_el_cache.get(book)
                if v is not None:
                    return v
                ok = 0 if (book in bad or (books and not book_ok(book, books)) or (exclude and book_ok(book, exclude))) else 1
                book_el_cache[book] = ok
                return ok

            up_eligible = array.array("B")
            down_eligible = array.array("B")
            if sp is not None:
                parts, swap_any = sp
                for k in keys:
                    outs = _snap_raw_outcomes(parts, swap_any, k)
                    raw_u = outs.get(up)
                    if raw_u:
                        for idx in range(0, len(raw_u), 4):
                            book, price, exp, at = raw_u[idx], raw_u[idx + 1], raw_u[idx + 2], raw_u[idx + 3]
                            if (1.0 < price < _INF) if type(price) is float else _fast_valid_price(price):
                                up_prices.append(float(price))
                                up_fams.append(_fam_id(book))
                                el = _book_el(book)
                                if el and exp is not None:
                                    if not (now <= exp):
                                        el = 0
                                if el and check_age:
                                    if not (isinstance(at, (int, float)) and not isinstance(at, bool)
                                            and math.isfinite(at) and now - at <= max_age_sec):
                                        el = 0
                                up_eligible.append(el)
                            else:
                                up_prices.append(_NAN)
                                up_fams.append(0)
                                up_eligible.append(0)
                    up_offsets.append(len(up_prices))
                    raw_d = outs.get(down)
                    if raw_d:
                        for idx in range(0, len(raw_d), 4):
                            book, price, exp, at = raw_d[idx], raw_d[idx + 1], raw_d[idx + 2], raw_d[idx + 3]
                            if (1.0 < price < _INF) if type(price) is float else _fast_valid_price(price):
                                down_prices.append(float(price))
                                down_fams.append(_fam_id(book))
                                el = _book_el(book)
                                if el and exp is not None:
                                    if not (now <= exp):
                                        el = 0
                                if el and check_age:
                                    if not (isinstance(at, (int, float)) and not isinstance(at, bool)
                                            and math.isfinite(at) and now - at <= max_age_sec):
                                        el = 0
                                down_eligible.append(el)
                            else:
                                down_prices.append(_NAN)
                                down_fams.append(0)
                                down_eligible.append(0)
                    down_offsets.append(len(down_prices))
            else:
                ev_mkts = ev.markets
                for k in keys:
                    mk = ev_mkts[k]
                    for q in mk.get(up, ()):
                        price = q.price
                        if (1.0 < price < _INF) if type(price) is float else _fast_valid_price(price):
                            up_prices.append(float(price))
                            book = q.bookmaker
                            up_fams.append(_fam_id(book))
                            el = _book_el(book)
                            if el and q.expires is not None:
                                if not (now <= q.expires):
                                    el = 0
                            if el and check_age:
                                at = q.updated
                                if not (isinstance(at, (int, float)) and not isinstance(at, bool)
                                        and math.isfinite(at) and now - at <= max_age_sec):
                                    el = 0
                            up_eligible.append(el)
                        else:
                            up_prices.append(_NAN)
                            up_fams.append(0)
                            up_eligible.append(0)
                    up_offsets.append(len(up_prices))
                    for q in mk.get(down, ()):
                        price = q.price
                        if (1.0 < price < _INF) if type(price) is float else _fast_valid_price(price):
                            down_prices.append(float(price))
                            book = q.bookmaker
                            down_fams.append(_fam_id(book))
                            el = _book_el(book)
                            if el and q.expires is not None:
                                if not (now <= q.expires):
                                    el = 0
                            if el and check_age:
                                at = q.updated
                                if not (isinstance(at, (int, float)) and not isinstance(at, bool)
                                        and math.isfinite(at) and now - at <= max_age_sec):
                                    el = 0
                            down_eligible.append(el)
                        else:
                            down_prices.append(_NAN)
                            down_fams.append(0)
                            down_eligible.append(0)
                    down_offsets.append(len(down_prices))

            rc, hit = _native_accel.line_best_native(
                lo_arr, hi_arr, top_up_arr, top_down_arr,
                up_offsets, up_prices, up_fams, up_eligible,
                down_offsets, down_prices, down_fams, down_eligible,
                float(total_stake), float(round_to), float(min_profit), float(max_profit),
            )
            if rc < 0:
                return _FALLBACK
            if rc == _native_accel.SB_NONE or hit is None:
                return None
            key_a, key_b, quote_a, quote_b, profit_pct, total_out, stake_a, stake_b = hit
            ka, kb = keys[key_a], keys[key_b]
            qa = ev.markets[ka][up][quote_a]
            qb = ev.markets[kb][down][quote_b]
            legs = [
                Leg(up, qa.bookmaker, qa.price, stake_a, qa.link, qa.updated, qa.slip, qa.where, quote=qa),
                Leg(down, qb.bookmaker, qb.price, stake_b, qb.link, qb.updated, qb.slip, qb.where, quote=qb),
            ]
            return Surebet(ev, f"{ka}~{kb}", profit_pct, total_out, legs)

        # Custom filt closure (no _meta): pack filt(k) with precomputed raw top_up / top_down
        filt_up_lists: list = []
        filt_down_lists: list = []
        for k in keys:
            fk = filt(k)
            f_up = fk.get(up) or ()
            f_dn = fk.get(down) or ()
            filt_up_lists.append(f_up)
            filt_down_lists.append(f_dn)
            for q in f_up:
                p = q.price
                up_prices.append(float(p) if ((1.0 < p < _INF) if type(p) is float else _fast_valid_price(p)) else _NAN)
                up_fams.append(_fam_id(q.bookmaker))
            up_offsets.append(len(up_prices))
            for q in f_dn:
                p = q.price
                down_prices.append(float(p) if ((1.0 < p < _INF) if type(p) is float else _fast_valid_price(p)) else _NAN)
                down_fams.append(_fam_id(q.bookmaker))
            down_offsets.append(len(down_prices))

        rc, hit = _native_accel.line_best_native(
            lo_arr, hi_arr, top_up_arr, top_down_arr,
            up_offsets, up_prices, up_fams, None,
            down_offsets, down_prices, down_fams, None,
            float(total_stake), float(round_to), float(min_profit), float(max_profit),
        )
        if rc < 0:
            return _FALLBACK
        if rc == _native_accel.SB_NONE or hit is None:
            return None
        key_a, key_b, quote_a, quote_b, profit_pct, total_out, stake_a, stake_b = hit
        ka, kb = keys[key_a], keys[key_b]
        qa = _resolve_quote(ev, ka, up, filt_up_lists[key_a][quote_a])
        qb = _resolve_quote(ev, kb, down, filt_down_lists[key_b][quote_b])
        legs = [
            Leg(up, qa.bookmaker, qa.price, stake_a, qa.link, qa.updated, qa.slip, qa.where, quote=qa),
            Leg(down, qb.bookmaker, qb.price, stake_b, qb.link, qb.updated, qb.slip, qb.where, quote=qb),
        ]
        return Surebet(ev, f"{ka}~{kb}", profit_pct, total_out, legs)
    except (TypeError, ValueError, OverflowError):
        return _FALLBACK


def _line_best(ev: Event, dim, keys, filt, total_stake, min_profit, max_profit, round_to, family) -> Surebet | None:
    """Najlepšia dvojica čiar jednej dimenzie; číta len trhy `keys`."""
    if _native_accel.ENABLED:
        res = _line_best_native(ev, dim, keys, filt, total_stake, min_profit, max_profit, round_to, family)
        if res is not _FALLBACK:
            return res
    up, down = ("over", "under") if dim.family == "totals" else ("home", "away")
    # hranice a stropy raz na kľúč (predtým O(K²·B) prepočtov v dvojitej slučke)
    lo = {k: full_win(k, up)[0] for k in keys}
    hi = {k: full_win(k, down)[1] for k in keys}
    if type(ev.markets) is SnapshotMarkets:
        top_up, top_down = ev.markets._raw_line_tops(keys, up, down)
    else:
        top_up = {k: max((q.price for q in ev.markets[k].get(up, ()) if valid_price(q.price)), default=0)
                  for k in keys}
        top_down = {k: max((q.price for q in ev.markets[k].get(down, ()) if valid_price(q.price)), default=0)
                    for k in keys}
    # Široký rebrík spracuj priebežne ako pôvodné hľadanie; nezadržuj O(K²) dvojíc.
    stream = len(keys) > 128
    cands = []
    best, best_i = None, -1

    def pair(ka, kb):
        return _pair(ev, f"{ka}~{kb}", up, filt(ka).get(up), down, filt(kb).get(down),
                     total_stake, min_profit, max_profit, round_to, family)

    for ka in keys:
        top_a = top_up[ka]
        if top_a <= 1:
            continue
        for kb in keys:
            if ka == kb or lo[ka] > hi[kb] + 1:
                continue                 # rovnaký kľúč počíta hlavná slučka; medzera = stav bez výhry
            top_b = top_down[kb]
            if top_b <= 1 or (bound := _quick_profit([top_a, top_b])) < min_profit:
                continue
            if stream:
                sb = pair(ka, kb)
                if sb and (best is None or sb.profit_pct > best.profit_pct):
                    best = sb
            else:
                cands.append((bound, ka, kb))
    if stream:
        return best
    for _, ka, kb in cands:              # filtre v pôvodnom poradí (rovnaké počítadlá lievika)
        filt(ka)
        filt(kb)
    # Výsledok = najvyšší zisk, pri zhode prvá dvojica v pôvodnom poradí. Strop z najlepších cien bez
    # filtra je horná hranica zisku dvojice (aj so zaokrúhlenými vkladmi), takže od najvyššieho stropu
    # sa môže skončiť, keď strop + zaokrúhlenie na 0,01 + relatívna chyba float (pri obrích kurzoch)
    # nedosiahne ani zhodu s najlepšou dvojicou.
    for i in sorted(range(len(cands)), key=lambda i: -cands[i][0]):
        bound, ka, kb = cands[i]
        if best is not None and bound + 0.006 + 1e-9 * (abs(bound) + 100) < best.profit_pct:
            break
        sb = pair(ka, kb)
        if sb and (best is None or sb.profit_pct > best.profit_pct or (sb.profit_pct == best.profit_pct and i < best_i)):
            best, best_i = sb, i
    return best


def _axis_covers(ev: Event, filt, total_stake, min_profit, max_profit, round_to, family) -> list[Surebet]:
    """Pokrytie osi nohami z rôznych trhov: napr. under 1.5 + presne 2 góly + over 2.5, alebo X2 + víťazný
    rozdiel o 1 + AH −1.5. Noha = interval stavov, v ktorých vyhrá celá (leg_interval); reťaz intervalov musí
    pokryť každý celý stav bez medzery, každá noha je nutná a výsledky sú v reťazi jedinečné. Stávky
    s rovnakou výplatou dajú v každom stave aspoň R -> calc_stakes je dolná hranica zisku. Hľadá sa najlacnejšia
    reťaz (max. MAX_LEGS nôh, aspoň dve rodiny stávkoviek) na osi; čo počíta hlavná slučka (jeden trh so
    všetkými výsledkami) alebo _line_pairs (dve čiary jedného trhu), sa tu znova neposiela.
    Trh `kľúč=výsledok~kľúč=výsledok…` od najvyššieho intervalu; leg_market vráti kľúč nohy."""
    found = []
    for dim, raw in _axis_groups(ev).items():
        sb = _axis_best(ev, dim, raw, filt, total_stake, min_profit, max_profit, round_to, family)
        if sb:
            found.append(sb)
    return found


def _axis_groups(ev: Event, markets=None, known_dim=None) -> dict:
    """Nohy osí: dim -> [(trh, výsledok, interval, najlepšia cena)] v poradí ev.markets (alebo `markets`);
    os bez nohy s platnou cenou chýba, preto poradie osí závisí od cien."""
    if type(ev.markets) is SnapshotMarkets:
        return ev.markets._raw_axis_groups(ev.sport, axis_dim, leg_interval, markets, known_dim)
    groups: dict = {}
    sport = ev.sport
    ev_mkts = ev.markets
    for market in (ev_mkts if markets is None else markets):
        dim = known_dim if known_dim is not None else axis_dim(sport, market)
        if dim is None:
            continue
        for o, quotes in ev_mkts[market].items():
            iv = leg_interval(market, o)
            if iv is None:
                continue
            top = 0
            for q in quotes:
                p = q.price
                if (1.0 < p < _INF) if type(p) is float else valid_price(p):
                    if p > top:
                        top = p
            if top > 1:
                groups.setdefault(dim, []).append((market, o, iv, top))
    return groups


@_native_guard
def _axis_best_native(ev: Event, dim, raw, filt, total_stake, min_profit, max_profit, round_to, family):
    max_legs = MAX_LEGS
    if (not (1 <= max_legs <= 4) or getattr(filt, "_has_stats", False)
            or not _fast_finite_ok(total_stake) or total_stake <= 0
            or not _fast_finite_ok(round_to) or round_to < 0
            or not _fast_num_ok(min_profit) or not _fast_num_ok(max_profit)):
        return _FALLBACK
    n_raw = len(raw)
    if n_raw < 2:
        return None

    is_count = dim[0] == "count"
    neg_inf = _native_accel.SB_NEG_INF
    pos_inf = _native_accel.SB_POS_INF
    start_p1 = 0 if is_count else neg_inf
    c_lo: list[int] = []
    c_hi: list[int] = []
    c_pr: list[float] = []
    c_oid: list[int] = []
    lo_append = c_lo.append
    hi_append = c_hi.append
    pr_append = c_pr.append
    oid_append = c_oid.append
    oid_map: dict[str, int] = {}
    has_left = False
    has_right = False

    for _m, o, (lo_v, hi_v), top in raw:
        if lo_v == -_INF:
            lo_i = neg_inf
        elif -_AXIS_BOUND_MAX <= lo_v <= _AXIS_BOUND_MAX:
            lo_i = int(lo_v)
        else:
            return _FALLBACK
        if hi_v == _INF:
            hi_i = pos_inf
        elif -_AXIS_BOUND_MAX <= hi_v <= _AXIS_BOUND_MAX:
            hi_i = int(hi_v)
        else:
            return _FALLBACK
        if type(top) is float:
            if not (1.0 < top < _INF):
                return _FALLBACK
            ftop = top
        else:
            if not _fast_valid_price(top):
                return _FALLBACK
            ftop = float(top)
        # Check non-always-winning coverage anchors
        if not (lo_i <= start_p1 and hi_i == pos_inf):
            if lo_i <= start_p1:
                has_left = True
            if hi_i == pos_inf:
                has_right = True
        oid = oid_map.get(o)
        if oid is None:
            oid = len(oid_map) + 1
            oid_map[o] = oid
        lo_append(lo_i)
        hi_append(hi_i)
        pr_append(ftop)
        oid_append(oid)

    if not (has_left and has_right):
        return None

    rc_c, hit_c = _native_accel.axis_chain_native_small(
        n_raw, c_lo, c_hi, c_pr, None, c_oid,
        max_legs=max_legs, is_count=is_count, mixed=False, compute_stakes=False,
        prices_validated=True,
    )
    if rc_c < 0:
        return _FALLBACK
    if rc_c == _native_accel.SB_NONE or hit_c is None or hit_c[2] < min_profit:
        return None

    # Ceiling passed: gather mixed family leaders per (m, o)
    m_lo: list[int] = []
    m_hi: list[int] = []
    m_pr: list[float] = []
    m_fam: list[int] = []
    m_oid: list[int] = []
    meta: list[tuple[str, str, int, object]] = []
    fam_map: dict = {}
    book_fam_cache: dict[str, int] = {}
    fmeta = getattr(filt, "_meta", None)

    try:
        def _fam_id(book: str) -> int:
            fid = book_fam_cache.get(book)
            if fid is not None:
                return fid
            f = family(book)
            fid = fam_map.get(f)
            if fid is None:
                fid = len(fam_map) + 1
                fam_map[f] = fid
            book_fam_cache[book] = fid
            return fid

        if fmeta is not None:
            max_age_sec, now, books, exclude, bad = fmeta
            if not _fast_num_ok(now) or (max_age_sec and not _fast_num_ok(max_age_sec)):
                return _FALLBACK
            check_age = bool(max_age_sec)
            book_el_cache: dict[str, bool] = {}

            def _book_el(book: str) -> bool:
                v = book_el_cache.get(book)
                if v is not None:
                    return v
                ok = not (book in bad or (books and not book_ok(book, books)) or (exclude and book_ok(book, exclude)))
                book_el_cache[book] = ok
                return ok

            sp = _snap_parts(ev.markets)
            if sp is not None:
                parts, swap_any = sp
                mkt_cache: dict[str, dict] = {}
                for (m, o, _, _), lo_i, hi_i, oid in zip(raw, c_lo, c_hi, c_oid):
                    outs = mkt_cache.get(m)
                    if outs is None:
                        outs = mkt_cache[m] = _snap_raw_outcomes(parts, swap_any, m)
                    raw_o = outs.get(o)
                    if not raw_o:
                        continue
                    best_by_fam: dict[int, tuple[float, int, int]] = {}
                    raw_pos = 0
                    for idx in range(0, len(raw_o), 4):
                        book, price, exp, at = raw_o[idx], raw_o[idx + 1], raw_o[idx + 2], raw_o[idx + 3]
                        if _fast_valid_price(price) and _book_el(book):
                            if (exp is None or now <= exp) and (
                                not check_age or (isinstance(at, (int, float)) and not isinstance(at, bool)
                                                  and math.isfinite(at) and now - at <= max_age_sec)
                            ):
                                fid = _fam_id(book)
                                fp = float(price)
                                cur = best_by_fam.get(fid)
                                if cur is None or fp > cur[0]:
                                    best_by_fam[fid] = (fp, raw_pos, raw_pos)
                        raw_pos += 1
                    if not best_by_fam:
                        continue
                    ranked = sorted(best_by_fam.items(), key=lambda kv: (-kv[1][0], kv[1][1]))
                    if len(ranked) > 2:
                        cut = ranked[1][1][0]
                        ranked = [it for it in ranked if it[1][0] >= cut]
                    for fid, (fp, _, rpos) in ranked:
                        m_lo.append(lo_i)
                        m_hi.append(hi_i)
                        m_pr.append(fp)
                        m_fam.append(fid)
                        m_oid.append(oid)
                        meta.append((m, o, rpos, None))
            else:
                ev_mkts = ev.markets
                for (m, o, _, _), lo_i, hi_i, oid in zip(raw, c_lo, c_hi, c_oid):
                    qs = ev_mkts[m].get(o, ())
                    if not qs:
                        continue
                    best_by_fam_q: dict[int, tuple[float, int, Quote]] = {}
                    for q_idx, q in enumerate(qs):
                        price = q.price
                        if _fast_valid_price(price):
                            book = q.bookmaker
                            if _book_el(book) and (q.expires is None or now <= q.expires):
                                if not check_age or (isinstance(q.updated, (int, float))
                                                     and not isinstance(q.updated, bool)
                                                     and math.isfinite(q.updated) and now - q.updated <= max_age_sec):
                                    fid = _fam_id(book)
                                    fp = float(price)
                                    cur = best_by_fam_q.get(fid)
                                    if cur is None or fp > cur[0]:
                                        best_by_fam_q[fid] = (fp, q_idx, q)
                    if not best_by_fam_q:
                        continue
                    ranked = sorted(best_by_fam_q.items(), key=lambda kv: (-kv[1][0], kv[1][1]))
                    if len(ranked) > 2:
                        cut = ranked[1][1][0]
                        ranked = [it for it in ranked if it[1][0] >= cut]
                    for fid, (fp, _, q) in ranked:
                        m_lo.append(lo_i)
                        m_hi.append(hi_i)
                        m_pr.append(fp)
                        m_fam.append(fid)
                        m_oid.append(oid)
                        meta.append((m, o, -1, q))
        else:
            for (m, o, _, _), lo_i, hi_i, oid in zip(raw, c_lo, c_hi, c_oid):
                per_family: dict = {}
                for q in sorted(filt(m).get(o, ()), key=lambda q: q.price, reverse=True):
                    per_family.setdefault(family(q.bookmaker), q)
                best = _family_leaders(list(per_family.items()))
                for fam, q in best:
                    if not _fast_valid_price(q.price):
                        return _FALLBACK
                    fid = fam_map.get(fam)
                    if fid is None:
                        fid = len(fam_map) + 1
                        fam_map[fam] = fid
                    m_lo.append(lo_i)
                    m_hi.append(hi_i)
                    m_pr.append(float(q.price))
                    m_fam.append(fid)
                    m_oid.append(oid)
                    meta.append((m, o, -1, q))
    except TypeError:
        return _FALLBACK

    if not m_pr:
        return None

    rc_m, hit_m = _native_accel.axis_chain_native_small(
        len(m_pr), m_lo, m_hi, m_pr, m_fam, m_oid,
        max_legs=max_legs, is_count=is_count, mixed=True, compute_stakes=True,
        total_stake=float(total_stake), round_to=float(round_to),
        min_profit=float(min_profit), max_profit=float(max_profit),
        prices_validated=True,
    )
    if rc_m < 0:
        return _FALLBACK
    if rc_m == _native_accel.SB_NONE or hit_m is None:
        return None

    _, item_idxs, profit_unrounded, stakes = hit_m
    chosen = [meta[i] for i in item_idxs]
    mkts = {m for m, _, _, _ in chosen}
    fams_m = {parse(m).family for m in mkts}
    if _axis_chain_excluded(ev, dim, mkts, fams_m, len(chosen)):
        return None
    legs = []
    for (m, o, rpos, q), s in zip(chosen, stakes):
        q = ev.markets[m][o][rpos] if q is None else _resolve_quote(ev, m, o, q)
        legs.append(Leg(o, q.bookmaker, q.price, s, q.link, q.updated, q.slip, q.where, quote=q))
    market = "~".join(f"{m}={o}" for m, o, _, _ in chosen)
    return Surebet(ev, market, round(profit_unrounded, 2), round(sum(stakes), 2), legs)


def _axis_chain_excluded(ev: Event, dim, mkts: set[str], fams: set[str], n_legs: int) -> bool:
    """Či nájdenú reťaz osi vyradiť (počíta ju hlavná slučka, _line_pairs, _cross_dnb, alebo neplatný DC self-pair)."""
    if len(mkts) == 1:
        m0 = next(iter(mkts))
        if type(ev.markets) is SnapshotMarkets:
            outs0 = ("draw",) if ev.markets._has_role(m0, "draw") else ()
        else:
            outs0 = ev.markets[m0]
        if _call_required_outcomes(m0, outs0, ev.sport):
            return True                      # celý trh počíta hlavná slučka
    if fams == {"dc"}:
        return True                          # DC self-pair (1X + X2 sa prekrývajú na remíze)
    if ev.sport == "soccer" and n_legs == 2 and fams == {"dnb", "dc"} and dim[1] == "match":
        return True                          # futbalové full-match dnb~dc počíta _cross_dnb (duplicita)
    if n_legs == 2 and len(fams) == 1 and fams <= {"totals", "ah"}:
        return True                          # dve čiary jedného trhu počíta _line_pairs
    return False


def _axis_best(ev: Event, dim, raw, filt, total_stake, min_profit, max_profit, round_to, family) -> Surebet | None:
    """Najlacnejšia zmiešaná reťaz jednej osi; číta len trhy z `raw`."""
    if _native_accel.ENABLED:
        res = _axis_best_native(ev, dim, raw, filt, total_stake, min_profit, max_profit, round_to, family)
        if res is not _FALLBACK:
            return res
    count = dim[0] == "count"
    ceiling = _chain([(lo_hi, top, "*", (m, o, None)) for m, o, lo_hi, top in raw], count, mixed=False)
    if ceiling is None or _quick_profit([p for _, p, _, _ in ceiling]) < min_profit:
        return None                          # ani najlepšie kurzy bez filtra nedajú min. zisk (väčšina osí)
    items = []
    for m, o, lo_hi, _ in raw:
        per_family: dict[str, Quote] = {}
        for q in sorted(filt(m).get(o, ()), key=lambda q: q.price, reverse=True):
            per_family.setdefault(family(q.bookmaker), q)
        best = _family_leaders(list(per_family.items()))
        items += [(lo_hi, q.price, fam, (m, o, q)) for fam, q in best]
    chain = _chain(items, count, mixed=True)
    if chain is None:
        return None
    markets = {m for _, _, _, (m, _, _) in chain}
    fams = {parse(m).family for m in markets}
    if _axis_chain_excluded(ev, dim, markets, fams, len(chain)):
        return None
    prices = [p for _, p, _, _ in chain]
    if not (min_profit <= _quick_profit(prices) <= max_profit):
        return None
    profit, stakes = calc_stakes(prices, total_stake, round_to)
    if not (min_profit <= profit <= max_profit):
        return None
    legs = []
    for (_, _, _, (m, o, q)), s in zip(chain, stakes):
        qr = _resolve_quote(ev, m, o, q)
        legs.append(Leg(o, qr.bookmaker, qr.price, s, qr.link, qr.updated, qr.slip, qr.where, quote=qr))
    market = "~".join(f"{m}={o}" for _, _, _, (m, o, _) in chain)
    return Surebet(ev, market, round(profit, 2), round(sum(stakes), 2), legs)


def _family_leaders(best: list[tuple[str, Quote]]) -> list[tuple[str, Quote]]:
    """Najlepšie kurzy rodín (zostupne) bez tých pod 2. najlepšou rodinou: takú nohu nahradí 1. alebo
    2. rodina (reťaz ostane zmiešaná) za nižšiu cenu, v žiadnej najlacnejšej reťazi nie je; stavy DP
    by inak rástli s počtom rodín O(F²). Rovnaké ceny ostávajú."""
    if len(best) <= 2:
        return best
    cut = best[1][1].price
    return [(fam, q) for fam, q in best if q.price >= cut]


def _chain(items, count: bool, mixed: bool):
    """Najlacnejšia (min. súčet 1/kurz) reťaz intervalov pokrývajúca os; items = ((od, do), kurz, rodina, dáta).
    Stav DP: (dosah, dosah pred poslednou nohou, rodina/„*“, počet nôh, použité výsledky). Nová noha musí
    nadviazať (od <= dosah + 1), posunúť dosah a byť nutná (od > dosah pred poslednou + 1).
    mixed=True: aspoň dve rodiny stávkoviek. Vráti nohy od najvyššieho intervalu, alebo None."""
    start = -1 if count else -math.inf
    items = [it for it in items if not (it[0][0] <= start + 1 and it[0][1] == math.inf)]   # noha, čo vyhrá vždy = chyba dát
    states = {}
    for it in items:
        (lo, hi), price, fam, data = it
        if lo <= start + 1:
            _relax(states, (hi, start, fam, 1, frozenset([data[1]])), 1 / price, (it,))
    best, best_cost = None, math.inf
    while states:
        reach = min(k[0] for k in states)
        for key in [k for k in states if k[0] == reach]:
            cost, path = states.pop(key)
            _, prev, tag, n, used = key
            if n >= MAX_LEGS:
                continue
            for it in items:
                (lo, hi), price, fam, data = it
                if lo > reach + 1 or hi <= reach or lo <= prev + 1 or data[1] in used:
                    continue
                new_tag = tag if tag == fam else "*"
                c = cost + 1 / price
                if hi == math.inf:
                    if (not mixed or new_tag == "*") and c < best_cost:
                        best, best_cost = path + (it,), c
                elif c < best_cost:
                    _relax(states, (hi, reach, new_tag, n + 1, used | {data[1]}), c, path + (it,))
    return None if best is None else sorted(best, key=lambda it: it[0], reverse=True)


def _relax(states, key, cost, path):
    if key not in states or cost < states[key][0]:
        states[key] = (cost, path)


def find_surebets(
    events: list[Event],
    total_stake: float = 100.0,
    min_profit: float = 1.0,
    max_profit: float = float("inf"),
    max_age_sec: float | None = None,
    round_to: float = 0,
    books: list[str] | None = None,
    exclude: list[str] | None = None,
    family=book_family,
    now: float | None = None,
    stats: Counter | None = None,
) -> list[Surebet]:
    # `family`: rozlíšenie rodín pre volajúceho s vlastnou (užšou) autoritou – dashboard; scanner = book_family
    # `now`: zamrznutý čas pre reprodukovateľný prehratie (None = skutočné hodiny, ako v skene)
    # `stats`: lievikové počítadlá (bez neho sa nič nemení): markets, markets_evaluated,
    #          market_no_outcomes, market_no_fresh, market_single_family, market_profit_out_of_band,
    #          market_dnb_self, quotes_candidate, events_flipped, surebets
    import time
    now = time.time() if now is None else now
    found: list[Surebet] = []
    for ev in events:
        found.extend(_event_surebets(ev, total_stake, min_profit, max_profit, max_age_sec, round_to, books,
                                     exclude, family, now, stats))
    found.sort(key=lambda s: s.profit_pct, reverse=True)
    return found


def _nobump(key: str, n: int = 1) -> None:
    pass


def _fresh_view(ev: Event, max_age_sec, now: float, books, exclude, stats: Counter | None = None):
    """Kurzy trhu po rovnakých filtroch, aké používa hľadanie (čerstvosť, stávkovky) – lenivo, raz na trh."""
    cache: dict[str, dict] = {}
    if stats is None and type(ev.markets) is SnapshotMarkets:
        mk = ev.markets
        books_t = tuple(books) if books else None
        excl_t = tuple(exclude) if exclude else None

        def fresh(m):
            res = cache.get(m)
            if res is None:
                res = cache[m] = mk._raw_fresh(m, max_age_sec, now, books_t, excl_t, _book_ok)
            return res
        # Natívne cesty (search kernely) čítajú filtre z `_meta`; bez stats sú počítadlá nepotrebné.
        fresh._meta = (max_age_sec, now, books, exclude)
        fresh._has_stats = False
        return fresh

    def fresh(m):
        if m not in cache:
            cache[m] = {o: _fresh(q, max_age_sec, now, books, exclude) for o, q in ev.markets.get(m, {}).items()}
            if stats is not None:
                stats["quotes_candidate"] += sum(len(qs) for qs in cache[m].values())
        return cache[m]
    fresh._meta = (max_age_sec, now, books, exclude)
    fresh._has_stats = stats is not None
    return fresh


def _filt_view(fresh, bad):
    """Čerstvé kurzy bez stávkoviek s prehodenými tímami (flipped_books)."""
    cache: dict[str, dict] = {}

    def filt(m):
        if m not in cache:
            cache[m] = {o: [x for x in qs if x.bookmaker not in bad] for o, qs in fresh(m).items()}
        return cache[m]
    fmeta = getattr(fresh, "_meta", None)
    if fmeta is not None:
        filt._meta = (*fmeta, bad)
        filt._has_stats = getattr(fresh, "_has_stats", False)
    return filt


def _raw_has_fresh(raw_o, max_age_sec, now, books, exclude) -> bool:
    """Je v plochom zozname (book, price, expires, updated) aspoň jeden kurz, ktorý prejde filtrami
    `_fresh` (platná cena, neexpirovaný, stávkovky, vek)? Zodpovedá prítomnosti výsledku vo výstupe
    `SnapshotMarkets._raw_fresh` (výsledok bez čerstvého kurzu tam chýba)."""
    check_age = bool(max_age_sec)
    for idx in range(0, len(raw_o), 4):
        book, price, exp, at = raw_o[idx], raw_o[idx + 1], raw_o[idx + 2], raw_o[idx + 3]
        if not ((1.0 < price < _INF) if type(price) is float else _fast_valid_price(price)):
            continue
        if exp is not None and now > exp:
            continue
        if books and not book_ok(book, books):
            continue
        if exclude and book_ok(book, exclude):
            continue
        if check_age and not (isinstance(at, (int, float)) and not isinstance(at, bool)
                              and math.isfinite(at) and now - at <= max_age_sec):
            continue
        return True
    return False


@_native_guard
def _cross_pairs_native(ev: Event, m_a: str, m_b: str, pairs_spec, prefix: str, filt,
                        total_stake, min_profit, max_profit, round_to, family, *, require_no_draw: bool = False):
    fmeta = getattr(filt, "_meta", None)
    if (fmeta is None or getattr(filt, "_has_stats", False)
            or not _fast_finite_ok(total_stake) or total_stake <= 0
            or not _fast_finite_ok(round_to) or round_to < 0
            or not _fast_num_ok(min_profit) or not _fast_num_ok(max_profit)):
        return _FALLBACK
    sp = _snap_parts(ev.markets)
    if sp is None:
        return _FALLBACK
    max_age_sec, now, books, exclude, bad = fmeta
    if not _fast_num_ok(now) or (max_age_sec and not _fast_num_ok(max_age_sec)):
        return _FALLBACK
    parts, swap_any = sp
    outs_a = _snap_raw_outcomes(parts, swap_any, m_a)
    outs_b = _snap_raw_outcomes(parts, swap_any, m_b)
    if not outs_a or not outs_b:
        return []
    # Python nad SnapshotMarkets testuje `"draw" not in filt("h2h")`: výsledok je tam len s čerstvým kurzom.
    if require_no_draw and "draw" in outs_a and _raw_has_fresh(outs_a["draw"], max_age_sec, now, books, exclude):
        return []

    check_age = bool(max_age_sec)
    mo_offsets = array.array("I", [0])
    m_flags = array.array("B")
    oq_offsets = array.array("I", [0])
    prices = array.array("d")
    expiries = array.array("d")
    has_expiry = array.array("B")
    updates = array.array("d") if check_age else None
    family_ids = array.array("I")
    book_ids = array.array("I")
    book_allowed = array.array("B")
    book_map: dict[str, tuple[int, int]] = {}
    fam_map: dict = {}
    spec_meta: list[tuple[str, str]] = []

    try:
        for single, double in pairs_spec:
            ra = outs_a.get(single)
            rb = outs_b.get(double)
            if not ra or not rb:
                continue
            spec_meta.append((single, double))
            for raw_o in (ra, rb):
                for idx in range(0, len(raw_o), 4):
                    book, price, exp, at = raw_o[idx], raw_o[idx + 1], raw_o[idx + 2], raw_o[idx + 3]
                    bm = book_map.get(book)
                    if bm is None:
                        bid = len(book_allowed)
                        ok = 0 if (book in bad or (books and not book_ok(book, books)) or (exclude and book_ok(book, exclude))) else 1
                        book_allowed.append(ok)
                        f = family(book)
                        fid = fam_map.get(f)
                        if fid is None:
                            fid = len(fam_map) + 1
                            fam_map[f] = fid
                        bm = (bid, fid)
                        book_map[book] = bm
                    if _fast_valid_price(price):
                        prices.append(float(price))
                        if exp is None:
                            expiries.append(0.0)
                            has_expiry.append(0)
                        else:
                            expiries.append(float(exp))
                            has_expiry.append(1)
                        if check_age:
                            updates.append(
                                float(at)
                                if isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at)
                                else _NAN
                            )
                    else:
                        prices.append(_NAN)
                        expiries.append(0.0)
                        has_expiry.append(0)
                        if check_age:
                            updates.append(_NAN)
                    book_ids.append(bm[0])
                    family_ids.append(bm[1])
                oq_offsets.append(len(prices))
            mo_offsets.append(len(oq_offsets) - 1)
            m_flags.append(_native_accel.SB_MKT_PAIR_MODE)
    except (TypeError, ValueError, OverflowError):
        return _FALLBACK

    if not spec_meta:
        return []
    rc, hits = _native_accel.market_batch_native(
        float(now), max_age_sec, float(total_stake), float(round_to), float(min_profit), float(max_profit),
        mo_offsets, m_flags, oq_offsets, prices, expiries, has_expiry, updates, None,
        family_ids, book_ids, book_allowed,
    )
    if rc != _native_accel.SB_OK or hits is None:
        return _FALLBACK
    if not hits:
        return []
    ev_a = ev.markets[m_a]
    ev_b = ev.markets[m_b]
    found: list[Surebet] = []
    for midx, _nl, qis, profit_pct, total_out, stakes, _ovf in hits:
        single, double = spec_meta[midx]
        qa = ev_a[single][qis[0]]
        qb = ev_b[double][qis[1]]
        legs = [
            Leg(single, qa.bookmaker, qa.price, stakes[0], qa.link, qa.updated, qa.slip, qa.where, quote=qa),
            Leg(double, qb.bookmaker, qb.price, stakes[1], qb.link, qb.updated, qb.slip, qb.where, quote=qb),
        ]
        found.append(Surebet(ev, f"{prefix}{single}", profit_pct, total_out, legs))
    return found


def _cross_ot(ev: Event, filt, total_stake, min_profit, max_profit, round_to, family) -> list[Surebet]:
    """Víťaz zápasu s predĺžením proti dvojitej šanci (CROSS_OT); filt sa volá aj mimo hokeja (počítadlá)."""
    if _native_accel.ENABLED and not getattr(filt, "_has_stats", True):
        if ev.sport != "icehockey":
            return []
        res = _cross_pairs_native(ev, "h2h", "dc", CROSS_OT, "crossot_", filt,
                                  total_stake, min_profit, max_profit, round_to, family,
                                  require_no_draw=True)
        if res is not _FALLBACK:
            return res
    h2h, dc = filt("h2h"), filt("dc")
    found = []
    if ev.sport == "icehockey" and h2h and dc and "draw" not in h2h:
        for single, double in CROSS_OT:
            sb = _pair(ev, f"crossot_{single}", single, h2h.get(single), double, dc.get(double),
                       total_stake, min_profit, max_profit, round_to, family)
            if sb:
                found.append(sb)
    return found


def _cross_dnb(ev: Event, filt, total_stake, min_profit, max_profit, round_to, family) -> list[Surebet]:
    """Futbal: stávka bez remízy proti dvojitej šanci (DNB_CROSS)."""
    if _native_accel.ENABLED and not getattr(filt, "_has_stats", True):
        res = _cross_pairs_native(ev, "dnb", "dc", DNB_CROSS, "dnb_", filt,
                                  total_stake, min_profit, max_profit, round_to, family)
        if res is not _FALLBACK:
            return res
    dnb_q, dc_q = filt("dnb"), filt("dc")
    found = []
    for single, double in DNB_CROSS:
        sb = _pair(ev, f"dnb_{single}", single, dnb_q.get(single), double, dc_q.get(double),
                   total_stake, min_profit, max_profit, round_to, family)
        if sb:
            found.append(sb)
    return found


def _market_surebet(ev: Event, market: str, raw: dict | None, filt, total_stake, min_profit, max_profit, round_to, family,
                    bump=_nobump) -> Surebet | None:
    """Surebet z jedného trhu so všetkými výsledkami; číta len tento trh."""
    bump("markets")
    if market == "dnb":
        bump("market_dnb_self")
        return None           # DNB sa nepáruje sám so sebou (pri remíze by bol zisk 0)
    # Futbalový výsledok posielame výhradne ako tri samostatné stávky 1 / X / 2.
    if raw is None:
        mk_snap = ev.markets
        if ev.sport == "soccer" and market in ("h2h", "1h_h2h"):
            needed = ("home", "draw", "away")
        else:
            parsed = parse(market)
            if parsed.family == "h2h" and parsed.period not in _LEVEL:
                needed = ("home", "draw", "away") if mk_snap._has_role(market, "draw") else ("home", "away")
            else:
                needed = _call_required_outcomes(market, _EMPTY_OUTCOMES, ev.sport)
        if not needed:
            bump("market_no_outcomes")
            return None
        ceilings = mk_snap._raw_ceiling_tops(market, needed)
        if ceilings is None or _quick_profit(ceilings) < min_profit:
            bump("market_profit_out_of_band")
            return None
    else:
        needed = (
            ("home", "draw", "away")
            if ev.sport == "soccer" and market in ("h2h", "1h_h2h")
            else _call_required_outcomes(market, raw, ev.sport)
        )
        if not needed or any(o not in raw or not raw[o] for o in needed):
            bump("market_no_outcomes")
            return None
        # horná hranica zo VŠETKÝCH kurzov: filter (stávkovky, vek) kurzy len uberá, takže keď ani
        # najlepšie kurzy nedajú min. zisk, trh netreba filtrovať ani počítať (99 % trhov)
        ceilings = []
        for o in needed:
            top = 0
            for q in raw[o]:
                p = q.price
                if valid_price(p) and p > top:
                    top = p
            if top <= 1:
                bump("market_profit_out_of_band")
                return None
            ceilings.append(top)
        if _quick_profit(ceilings) < min_profit:
            bump("market_profit_out_of_band")
            return None
    bump("markets_evaluated")
    outcomes = filt(market)
    needed = (
        ("home", "draw", "away")
        if ev.sport == "soccer" and market in ("h2h", "1h_h2h")
        else _call_required_outcomes(market, outcomes, ev.sport)
    )
    if not needed or any(o not in outcomes or not outcomes[o] for o in needed):
        bump("market_no_fresh")
        return None

    best = {o: best_quote(outcomes[o]) for o in needed}
    if any(q is None for q in best.values()):
        bump("market_no_fresh")
        return None

    # Všetky najlepšie kurzy u jednej stávkovky (napr. Tipsport CZ + SK) – taký surebet neplatí, ale
    # trh nezahodiť: najlepšia kombinácia aspoň dvoch rôznych stávkoviek môže byť skutočný surebet
    if len({family(q.bookmaker) for q in best.values()}) < 2:
        best = _best_mixed(outcomes, needed, family=family)
        if best is None:
            bump("market_single_family")
            return None

    prices = [best[o].price for o in needed]
    if not (min_profit <= _quick_profit(prices) <= max_profit):
        bump("market_profit_out_of_band")
        return None
    profit, stakes = calc_stakes(prices, total_stake, round_to)
    if not (min_profit <= profit <= max_profit):
        bump("market_profit_out_of_band")
        return None

    legs = []
    for o, s in zip(needed, stakes):
        qr = _resolve_quote(ev, market, o, best[o])
        legs.append(Leg(o, qr.bookmaker, qr.price, s, qr.link, qr.updated, qr.slip, qr.where, quote=qr))
    bump("surebets")
    return Surebet(ev, market, round(profit, 2), round(sum(stakes), 2), legs)


@lru_cache(maxsize=65536)
def _static_needed_for(sport: str | None, market: str, req_fn, combo_fn):
    if market == "dnb":
        return 0, None
    if sport == "soccer" and market in ("h2h", "1h_h2h"):
        return 1, ("home", "draw", "away")
    mk = parse(market)
    if mk.family == "h2h" and mk.period not in _LEVEL:
        return 2, None
    if req_fn is _DEFAULT_REQUIRED_OUTCOMES:
        needed = req_fn(market, _EMPTY_OUTCOMES, sport=sport)
    else:
        mode = _sport_call_mode(req_fn, 3)
        if mode == 1:
            needed = req_fn(market, _EMPTY_OUTCOMES, sport=sport)
        elif mode == 2:
            needed = req_fn(market, _EMPTY_OUTCOMES, sport)
        else:
            needed = req_fn(market, _EMPTY_OUTCOMES)
    if not needed:
        return 0, None
    return 1, (needed if type(needed) is tuple else tuple(needed))


def _static_needed(sport: str | None, market: str):
    """Vráti (mode, needed):
    - (0, None): trh sa sám nepočíta (preskočiť bez čítania kurzov)
    - (1, tuple): pevné povinné výsledky nezávislé od dát (delegované na required_outcomes)
    - (2, None): match/set h2h — závisí len od prítomnosti 'draw'
    """
    return _static_needed_for(sport, market, required_outcomes, combo_outcomes)


_static_needed.cache_clear = _static_needed_for.cache_clear
_static_needed.cache_info = _static_needed_for.cache_info


@_native_guard
def _market_batch_scan(
    ev: Event,
    market_names,
    filt,
    max_age_sec,
    now: float,
    books,
    exclude,
    bad,
    total_stake,
    min_profit,
    max_profit,
    round_to,
    family,
) -> dict[str, Surebet] | object:
    """Dávkový natívny sken `_market_surebet` pre zvolené trhy jedného zápasu.
    Vráti dict {market: Surebet} (iba víťazné trhy), alebo _FALLBACK pri chybe/nepodporovanom vstupe."""
    if (not _fast_num_ok(now)
            or (max_age_sec and not _fast_num_ok(max_age_sec))
            or not _fast_finite_ok(total_stake) or total_stake <= 0
            or not _fast_finite_ok(round_to) or round_to < 0
            or not _fast_num_ok(min_profit) or not _fast_num_ok(max_profit)):
        return _FALLBACK

    sport = ev.sport
    check_age = bool(max_age_sec)
    inv_cut = (1.0 / (1.0 + (min_profit - 1e-3) / 100.0)) if -99.0 < min_profit < 1e9 else _INF
    sp = _snap_parts(ev.markets)

    mo_offsets = None
    oq_offsets = None
    prices = None
    expiries = None
    has_expiry = None
    updates = None
    family_ids = None
    book_ids = None
    book_allowed = None
    book_map: dict[str, tuple[int, int]] | None = None
    fam_map: dict | None = None
    packed_meta: list[tuple[str, tuple[str, ...]]] = []

    try:
        if sp is not None:
            parts, swap_any = sp
            unswapped = swap_any is None
            datas = tuple(src._data for src, _ in parts) if unswapped else ()
            for m in market_names:
                mode, needed = _static_needed(sport, m)
                if mode == 0:
                    continue
                # Fast scalar ceiling precheck for 2-way and 3-way unswapped markets (~97% rejected with ZERO dict/array work!)
                if unswapped and mode == 1:
                    nl = len(needed)
                    if nl == 2:
                        o0, o1 = needed
                        m0 = 0.0
                        m1 = 0.0
                        for data in datas:
                            rows = data.get(m)
                            if not rows:
                                continue
                            if len(rows[0]) == 5:
                                for r, p, _, _, _ in rows:
                                    if r == o0:
                                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                            if p > m0:
                                                m0 = float(p)
                                    elif r == o1:
                                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                            if p > m1:
                                                m1 = float(p)
                            else:
                                for r, _, p, _, _, _, _, _ in rows:
                                    if r == o0:
                                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                            if p > m0:
                                                m0 = float(p)
                                    elif r == o1:
                                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                            if p > m1:
                                                m1 = float(p)
                        if m0 <= 1.0 or m1 <= 1.0 or (1.0 / m0 + 1.0 / m1) > inv_cut:
                            continue
                    elif nl == 3:
                        o0, o1, o2 = needed
                        m0 = 0.0
                        m1 = 0.0
                        m2 = 0.0
                        for data in datas:
                            rows = data.get(m)
                            if not rows:
                                continue
                            if len(rows[0]) == 5:
                                for r, p, _, _, _ in rows:
                                    if r == o0:
                                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                            if p > m0:
                                                m0 = float(p)
                                    elif r == o1:
                                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                            if p > m1:
                                                m1 = float(p)
                                    elif r == o2:
                                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                            if p > m2:
                                                m2 = float(p)
                            else:
                                for r, _, p, _, _, _, _, _ in rows:
                                    if r == o0:
                                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                            if p > m0:
                                                m0 = float(p)
                                    elif r == o1:
                                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                            if p > m1:
                                                m1 = float(p)
                                    elif r == o2:
                                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                            if p > m2:
                                                m2 = float(p)
                        if m0 <= 1.0 or m1 <= 1.0 or m2 <= 1.0 or (1.0 / m0 + 1.0 / m1 + 1.0 / m2) > inv_cut:
                            continue
                elif unswapped and mode == 2:
                    m_h = 0.0
                    m_d = 0.0
                    m_a = 0.0
                    has_draw = False
                    for data in datas:
                        rows = data.get(m)
                        if not rows:
                            continue
                        pi = 1 if len(rows[0]) == 5 else 2
                        for row in rows:
                            r = row[0]
                            if r == "home":
                                p = row[pi]
                                if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                    if p > m_h:
                                        m_h = float(p)
                            elif r == "away":
                                p = row[pi]
                                if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                    if p > m_a:
                                        m_a = float(p)
                            elif r == "draw":
                                has_draw = True
                                p = row[pi]
                                if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                    if p > m_d:
                                        m_d = float(p)
                    if has_draw:
                        if m_h <= 1.0 or m_d <= 1.0 or m_a <= 1.0 or (1.0 / m_h + 1.0 / m_d + 1.0 / m_a) > inv_cut:
                            continue
                        needed = ("home", "draw", "away")
                    else:
                        if m_h <= 1.0 or m_a <= 1.0 or (1.0 / m_h + 1.0 / m_a) > inv_cut:
                            continue
                        needed = ("home", "away")
                outs = _snap_raw_outcomes(parts, swap_any, m)
                if not outs:
                    continue
                if mode == 2 and not unswapped:
                    needed = ("home", "draw", "away") if "draw" in outs else ("home", "away")
                if any(o not in outs or not outs[o] for o in needed):
                    continue
                draw_stale = (mode == 2 and len(needed) == 3
                              and not _raw_has_fresh(outs["draw"], max_age_sec, now, books, exclude))
                if not unswapped or len(needed) > 3:
                    inv_s = 0.0
                    ok_c = True
                    for o in needed:
                        raw_o = outs[o]
                        mx = 0.0
                        for idx in range(1, len(raw_o), 4):
                            p = raw_o[idx]
                            if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                if p > mx:
                                    mx = float(p)
                        if mx <= 1.0:
                            ok_c = False
                            break
                        inv_s += 1.0 / mx
                    if not ok_c or inv_s > inv_cut:
                        continue
                if draw_stale:
                    # Zhoda s Python cestou nad SnapshotMarkets: strop z 3 výsledkov (_has_role, presný
                    # _quick_profit(ceilings) >= min_profit), ale povinné výsledky z čerstvých kurzov
                    # (required_outcomes nad filt) – bez čerstvej remízy 2-cestne.
                    ceil3 = []
                    for o in ("home", "draw", "away"):
                        raw_o = outs[o]
                        mx = 0
                        for idx in range(1, len(raw_o), 4):
                            p = raw_o[idx]
                            if ((1.0 < p < _INF) if type(p) is float else _fast_valid_price(p)) and p > mx:
                                mx = p
                        ceil3.append(mx)
                    if any(c <= 1 for c in ceil3) or _quick_profit(ceil3) < min_profit:
                        continue
                    needed = ("home", "away")
                if mo_offsets is None:
                    mo_offsets = array.array("I", [0])
                    oq_offsets = array.array("I", [0])
                    prices = array.array("d")
                    expiries = array.array("d")
                    has_expiry = array.array("B")
                    updates = array.array("d") if check_age else None
                    family_ids = array.array("I")
                    book_ids = array.array("I")
                    book_allowed = array.array("B")
                    book_map = {}
                    fam_map = {}
                packed_meta.append((m, needed))
                for o in needed:
                    raw_o = outs[o]
                    for idx in range(0, len(raw_o), 4):
                        book, price, exp, at = raw_o[idx], raw_o[idx + 1], raw_o[idx + 2], raw_o[idx + 3]
                        bm = book_map.get(book)
                        if bm is None:
                            bid = len(book_allowed)
                            ok = 0 if (book in bad or (books and not book_ok(book, books)) or (exclude and book_ok(book, exclude))) else 1
                            book_allowed.append(ok)
                            f = family(book)
                            fid = fam_map.get(f)
                            if fid is None:
                                fid = len(fam_map) + 1
                                fam_map[f] = fid
                            bm = (bid, fid)
                            book_map[book] = bm
                        if (1.0 < price < _INF) if type(price) is float else _fast_valid_price(price):
                            prices.append(float(price))
                            if exp is None:
                                expiries.append(0.0)
                                has_expiry.append(0)
                            else:
                                expiries.append(float(exp))
                                has_expiry.append(1)
                            if check_age:
                                updates.append(
                                    float(at)
                                    if isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at)
                                    else _NAN
                                )
                        else:
                            prices.append(_NAN)
                            expiries.append(0.0)
                            has_expiry.append(0)
                            if check_age:
                                updates.append(_NAN)
                        book_ids.append(bm[0])
                        family_ids.append(bm[1])
                    oq_offsets.append(len(prices))
                mo_offsets.append(len(oq_offsets) - 1)
        else:
            ev_mkts = ev.markets
            for m in market_names:
                mode, needed = _static_needed(sport, m)
                if mode == 0:
                    continue
                raw = ev_mkts[m]
                if not raw:
                    continue
                if mode == 2:
                    needed = ("home", "draw", "away") if "draw" in raw else ("home", "away")
                nl = len(needed)
                # Fast scalar ceiling precheck before array packing (~97% rejected here!)
                if nl == 2:
                    q0 = raw.get(needed[0])
                    q1 = raw.get(needed[1])
                    if not q0 or not q1:
                        continue
                    m0 = 0.0
                    for q in q0:
                        p = q.price
                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                            if p > m0:
                                m0 = float(p)
                    if m0 <= 1.0:
                        continue
                    m1 = 0.0
                    for q in q1:
                        p = q.price
                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                            if p > m1:
                                m1 = float(p)
                    if m1 <= 1.0 or (1.0 / m0 + 1.0 / m1) > inv_cut:
                        continue
                elif nl == 3:
                    q0 = raw.get(needed[0])
                    q1 = raw.get(needed[1])
                    q2 = raw.get(needed[2])
                    if not q0 or not q1 or not q2:
                        continue
                    m0 = 0.0
                    for q in q0:
                        p = q.price
                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                            if p > m0:
                                m0 = float(p)
                    if m0 <= 1.0:
                        continue
                    m1 = 0.0
                    for q in q1:
                        p = q.price
                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                            if p > m1:
                                m1 = float(p)
                    if m1 <= 1.0:
                        continue
                    m2 = 0.0
                    for q in q2:
                        p = q.price
                        if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                            if p > m2:
                                m2 = float(p)
                    if m2 <= 1.0 or (1.0 / m0 + 1.0 / m1 + 1.0 / m2) > inv_cut:
                        continue
                else:
                    inv_s = 0.0
                    ok_c = True
                    for o in needed:
                        qs = raw.get(o)
                        if not qs:
                            ok_c = False
                            break
                        mx = 0.0
                        for q in qs:
                            p = q.price
                            if (1.0 < p < _INF) if type(p) is float else _fast_valid_price(p):
                                if p > mx:
                                    mx = float(p)
                        if mx <= 1.0:
                            ok_c = False
                            break
                        inv_s += 1.0 / mx
                    if not ok_c or inv_s > inv_cut:
                        continue
                if mo_offsets is None:
                    mo_offsets = array.array("I", [0])
                    oq_offsets = array.array("I", [0])
                    prices = array.array("d")
                    expiries = array.array("d")
                    has_expiry = array.array("B")
                    updates = array.array("d") if check_age else None
                    family_ids = array.array("I")
                    book_ids = array.array("I")
                    book_allowed = array.array("B")
                    book_map = {}
                    fam_map = {}
                packed_meta.append((m, needed))
                for o in needed:
                    for q in raw[o]:
                        book = q.bookmaker
                        bm = book_map.get(book)
                        if bm is None:
                            bid = len(book_allowed)
                            ok = 0 if (book in bad or (books and not book_ok(book, books)) or (exclude and book_ok(book, exclude))) else 1
                            book_allowed.append(ok)
                            f = family(book)
                            fid = fam_map.get(f)
                            if fid is None:
                                fid = len(fam_map) + 1
                                fam_map[f] = fid
                            bm = (bid, fid)
                            book_map[book] = bm
                        price = q.price
                        if (1.0 < price < _INF) if type(price) is float else _fast_valid_price(price):
                            prices.append(float(price))
                            exp = q.expires
                            if exp is None:
                                expiries.append(0.0)
                                has_expiry.append(0)
                            elif isinstance(exp, (int, float)) and not isinstance(exp, bool):
                                expiries.append(float(exp))
                                has_expiry.append(1)
                            else:
                                return _FALLBACK
                            if check_age:
                                at = q.updated
                                updates.append(
                                    float(at)
                                    if isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at)
                                    else _NAN
                                )
                        else:
                            prices.append(_NAN)
                            expiries.append(0.0)
                            has_expiry.append(0)
                            if check_age:
                                updates.append(_NAN)
                        book_ids.append(bm[0])
                        family_ids.append(bm[1])
                    oq_offsets.append(len(prices))
                mo_offsets.append(len(oq_offsets) - 1)
    except (TypeError, ValueError, OverflowError):
        return _FALLBACK

    if not packed_meta:
        return {}

    rc, hits = _native_accel.market_batch_native(
        float(now), max_age_sec, float(total_stake), float(round_to), float(min_profit), float(max_profit),
        mo_offsets, None, oq_offsets, prices, expiries, has_expiry, updates, None,
        family_ids, book_ids, book_allowed,
    )
    if rc != _native_accel.SB_OK or hits is None:
        return _FALLBACK
    if not hits:
        return {}

    results: dict[str, Surebet] = {}
    for midx, _nl, qis, profit_pct, total_out, stakes, ovf in hits:
        m, needed = packed_meta[midx]
        if ovf:
            sb = _market_surebet(ev, m, ev.markets[m], filt, total_stake, min_profit, max_profit, round_to, family)
            if sb is not None:
                results[m] = sb
            continue
        outs = ev.markets[m]
        legs = []
        for o, qi, s in zip(needed, qis, stakes):
            q = outs[o][qi]
            legs.append(Leg(o, q.bookmaker, q.price, s, q.link, q.updated, q.slip, q.where, quote=q))
        results[m] = Surebet(ev, m, profit_pct, total_out, legs)
    return results


def _event_surebets(ev: Event, total_stake, min_profit, max_profit, max_age_sec, round_to, books, exclude,
                    family, now: float, stats: Counter | None) -> list[Surebet]:
    """Surebety jedného zápasu v poradí hľadania. Časti (krížové dvojice, trh, dimenzia čiar, os) čítajú
    len svoje trhy, ev.sport a z kurzov bookmaker, price, expires a updated (cez _fresh); link, updated,
    slip a where sa len kopírujú do nôh – na tom stojí pamäť incremental.ArbMemo."""
    def bump_used(key: str, n: int = 1) -> None:
        stats[key] += n

    is_snap = type(ev.markets) is SnapshotMarkets
    if stats is None:
        if is_snap:
            multi = ev.markets._has_multi_family(family)
        else:
            first_fam = None
            multi = False
            for raw in ev.markets.values():
                for qs in raw.values():
                    for q in qs:
                        f = family(q.bookmaker)
                        if first_fam is None:
                            first_fam = f
                        elif f != first_fam:
                            multi = True
                            break
                    if multi:
                        break
                if multi:
                    break
        if not multi:
            return []
    bump = _nobump if stats is None else bump_used      # bez stats: žiadna práca ani alokácia
    fresh = _fresh_view(ev, max_age_sec, now, books, exclude, stats)
    # stávkovky s prehodenými tímami – ich kurzy sa pri tomto zápase nepoužijú; hlasujú len
    # kurzy, ktoré by hľadanie aj tak použilo (expired/stale kurz nesmie nikoho vylúčiť)
    bad = flipped_books(ev, fresh)
    if bad:
        bump("events_flipped")
    filt = _filt_view(fresh, bad)
    found: list[Surebet] = []
    if "h2h" in ev.markets and "dc" in ev.markets and (stats is not None or ev.sport == "icehockey"):
        for sb in _cross_ot(ev, filt, total_stake, min_profit, max_profit, round_to, family):
            found.append(sb)
            bump("surebets")
    if ev.sport == "soccer" and "dnb" in ev.markets and "dc" in ev.markets:
        for sb in _cross_dnb(ev, filt, total_stake, min_profit, max_profit, round_to, family):
            found.append(sb)
            bump("surebets")
    batch_hits = _FALLBACK
    if _native_accel.ENABLED and stats is None:
        batch_hits = _market_batch_scan(
            ev, ev.markets, filt, max_age_sec, now, books, exclude, bad,
            total_stake, min_profit, max_profit, round_to, family,
        )
    if batch_hits is not _FALLBACK:
        if batch_hits:
            for m in ev.markets:
                sb = batch_hits.get(m)
                if sb is not None:
                    found.append(sb)
    elif stats is None and is_snap:
        for market in ev.markets:
            sb = _market_surebet(ev, market, None, filt, total_stake, min_profit, max_profit, round_to, family, bump)
            if sb:
                found.append(sb)
    else:
        for market, raw in ev.markets.items():
            sb = _market_surebet(ev, market, raw, filt, total_stake, min_profit, max_profit, round_to, family, bump)
            if sb:
                found.append(sb)
    lines = _line_pairs(ev, filt, total_stake, min_profit, max_profit, round_to, family)
    axes = _axis_covers(ev, filt, total_stake, min_profit, max_profit, round_to, family)
    found.extend(lines)
    found.extend(axes)
    bump("surebets", len(lines) + len(axes))
    return found


def find_split(events: list[Event], total_stake: float, main_min: float, near_min: float,
               max_profit: float = float("inf"), max_age_sec: float | None = None,
               round_to: float = 0, books: list[str] | None = None,
               now: float | None = None, stats: Counter | None = None,
               engine=None) -> tuple[list[Surebet], list[Surebet]]:
    """Jeden priechod hľadania (WP4.3, plán 10.3 bod 5): spodný prah near_min, triedenie až
    v pamäti. Vráti (main, near):
    - main = zisk od main_min, vklady zaokrúhlené (round_to) – identické so starým samostatným
      behom find_surebets(min_profit=main_min, round_to=round_to): pre dvojice čiar sa pri
      round_to > 0 prepočíta _line_best nad danou dimenziou, keďže víťaz pri round_to=0 môže
      po zaokrúhlení klesnúť pod alternatívny pár alebo pod main_min;
    - near = celý výsledok starého behu find_surebets(min_profit=near_min, round_to=0) –
      voliteľ (scan) si ho zafiltruje na zisk < main_min sám, lebo _tipsport_near konzumuje
      aj "takmer surebety" NAD main (tie v starom behu boli tiež). max_profit sa testuje na
      presnom (nezaokrúhlenom) zisku ako v ňom – dnešní volitelia dávajú inf.
    `engine` = incremental.ArbMemo (rovnaký výsledok, nezmenené zápasy sa nepočítajú znova)."""
    import time
    now = time.time() if now is None else now
    find = find_surebets if engine is None else engine.find_surebets
    kw = {} if engine is None else {"phase": "split"}
    raw = find(events, total_stake, min(main_min, near_min), max_profit, max_age_sec, 0, books,
               now=now, stats=stats, **kw)
    near = [sb for sb in raw if sb.profit_pct >= near_min]
    main = []
    filt_cache: dict[int, object] = {}
    for sb in raw:
        # Teoretický spojitý strop (_quick_profit) je horná hranica pre round_to > 0; samotný round_to=0 môže byť nižší.
        if sb.profit_pct < main_min - 0.01 and (not round_to or _quick_profit([l.price for l in sb.legs]) < main_min):
            continue
        if round_to and "~" in sb.market and "=" not in sb.market:
            dim = _line_dim(sb.market.split("~", 1)[0])
            if dim is not None:
                ev = sb.event
                eid = id(ev)
                filt = filt_cache.get(eid)
                if filt is None:
                    fresh = _fresh_view(ev, max_age_sec, now, books, None)
                    filt = filt_cache[eid] = _filt_view(fresh, flipped_books(ev, fresh))
                keys = _line_groups(ev).get(dim, ())
                if len(keys) >= 2:
                    best = _line_best(ev, dim, keys, filt, total_stake, main_min, max_profit,
                                      round_to, book_family)
                    if best is not None:
                        main.append(best)
                continue
        profit, stakes = calc_stakes([l.price for l in sb.legs], total_stake, round_to)
        if not (main_min <= profit <= max_profit):
            continue          # zaokrúhlenie uberá zisk pod minimum – ako kedysi hlavný beh nenašiel
        legs = [Leg(l.outcome, l.bookmaker, l.price, s, l.link, l.updated, l.slip, l.where, quote=l.quote)
                for l, s in zip(sb.legs, stakes)]
        main.append(Surebet(sb.event, sb.market, round(profit, 2), round(sum(stakes), 2), legs))
    main.sort(key=lambda s: s.profit_pct, reverse=True)
    return main, near


def alternative(sb: Surebet, total_stake: float = 100.0, max_age_sec: float | None = None,
                round_to: float = 0, books: list[str] | None = None, *,
                now: float | None = None, family=book_family, min_profit: float = 0,
                max_profit: float = math.inf) -> Surebet | None:
    """Najlepšia kladná alternatíva na ten istý trh ako ``sb`` (vrátane 3-way).

    Bežný prípad (top kombinácia bez duplicity): aspoň jedna noha iná než top
    (pôvodné správanie Scannera). Duplicitná top kombinácia (tá istá stávkovka
    vo viacerých nohách): každá noha u inej stávkovky. Hľadá sa len medzi
    top 7 kurzmi každej nohy (``itertools.product``), víťaz až po presnom
    ``calc_stakes`` > 0. Výstup nesie ``identity_verified=False`` a event
    z volajúceho – overí ho až vlastná nezávislá verifikácia volajúceho.
    """
    import itertools
    import time as _time
    ev, market = sb.event, sb.market
    if type(total_stake) not in (int, float) or not math.isfinite(total_stake) or total_stake < .04 \
            or type(round_to) not in (int, float) or not math.isfinite(round_to) or round_to < 0:
        return None
    at = _time.time() if now is None else now
    if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
        return None
    legs = list(sb.legs)
    if len(legs) < 2 or len(legs) > 4:
        return None
    duplicate_top = len({family(l.bookmaker) for l in legs}) != len(legs)
    fresh = _fresh_view(ev, max_age_sec, at, books, None)
    filt = _filt_view(fresh, flipped_books(ev, fresh))
    per_leg: list[list[Quote]] = []
    for leg in legs:
        lm = leg_market(market, leg.outcome)
        if lm not in ev.markets:
            return None
        best_by_book: dict[str, Quote] = {}
        for q in filt(lm).get(leg.outcome) or []:
            if not valid_price(q.price):
                continue
            cur = best_by_book.get(q.bookmaker)
            if cur is None or q.price > cur.price:
                best_by_book[q.bookmaker] = q
        cands = sorted(best_by_book.values(), key=lambda q: q.price, reverse=True)[:7]
        if not cands:
            return None
        per_leg.append(cands)
    if (_native_accel.ENABLED
            and _fast_num_ok(min_profit) and _fast_num_ok(max_profit)
            and _fast_finite_ok(total_stake) and _fast_finite_ok(round_to)):
        try:
            n_legs = len(legs)
            cand_offsets = [0]
            cand_prices: list[float] = []
            cand_fams: list[int] = []
            top_cand_idx: list[int] = []
            fam_map: dict = {}
            for leg, cands in zip(legs, per_leg):
                top_i = -1
                for j, q in enumerate(cands):
                    cand_prices.append(q.price)
                    f = family(q.bookmaker)
                    fid = fam_map.get(f)
                    if fid is None:
                        fid = len(fam_map) + 1
                        fam_map[f] = fid
                    cand_fams.append(fid)
                    if top_i == -1 and q.bookmaker == leg.bookmaker and q.price == leg.price:
                        top_i = j
                top_cand_idx.append(top_i)
                cand_offsets.append(len(cand_prices))
            rc, best_idxs, profit_unrounded, stakes_n = _native_accel.find_alternative_native(
                n_legs, cand_offsets, cand_prices, cand_fams, top_cand_idx,
                1 if duplicate_top else 0,
                float(total_stake), float(round_to), float(min_profit), float(max_profit),
            )
            if rc == _native_accel.SB_NONE:
                return None
            if rc == _native_accel.SB_OK and best_idxs is not None and stakes_n is not None:
                qs = [_resolve_quote(ev, leg_market(market, l.outcome), l.outcome, per_leg[i][best_idxs[i]])
                      for i, l in enumerate(legs)]
                out_legs = [Leg(l.outcome, q.bookmaker, q.price, s, q.link, q.updated, q.slip, q.where, quote=q)
                            for l, q, s in zip(legs, qs, stakes_n)]
                alt = Surebet(ev, market, round(profit_unrounded, 2), round(sum(stakes_n), 2), out_legs)
                alt.identity_verified, alt.identity_valid_until = False, None
                alt.klass, alt.settlement, alt.basis = "confirmed", "unverified", "unknown"
                alt.reasons, alt.risks, alt.assumptions = [], [], []
                return alt
        except TypeError:
            pass
    top_sig = tuple((l.outcome, l.bookmaker, l.price) for l in legs)
    best = None
    for combo in itertools.product(*per_leg):
        families = {family(q.bookmaker) for q in combo}
        if len(families) < 2 or (duplicate_top and len(families) != len(combo)):
            continue
        if tuple((l.outcome, q.bookmaker, q.price) for l, q in zip(legs, combo)) == top_sig:
            continue  # aspoň jedna noha musí byť iná než top
        prices = [q.price for q in combo]
        inv = sum(1 / p for p in prices)
        if inv > 1 + 1e-12:
            continue
        profit, stakes = calc_stakes(prices, total_stake, round_to)
        if (math.isfinite(profit) and profit > 0 and min_profit <= profit <= max_profit
                and (best is None or profit > best[0])):
            best = (profit, combo, stakes)
    if best is None:
        return None
    profit, qs, stakes = best
    out_legs = []
    for l, q, s in zip(legs, qs, stakes):
        qr = _resolve_quote(ev, leg_market(market, l.outcome), l.outcome, q)
        out_legs.append(Leg(l.outcome, qr.bookmaker, qr.price, s, qr.link, qr.updated, qr.slip, qr.where, quote=qr))
    alt = Surebet(ev, market, round(profit, 2), round(sum(stakes), 2), out_legs)
    alt.identity_verified, alt.identity_valid_until = False, None
    alt.klass, alt.settlement, alt.basis = "confirmed", "unverified", "unknown"
    alt.reasons, alt.risks, alt.assumptions = [], [], []
    return alt


# --- Triedy prilezitosti (WP1.0, D2; plan 8.3) -----------------------------------------------

@dataclass
class Opportunities:
    """confirmed + provisional tipy a pocitadla INVALID: INVALID nie je objekt,
    iba dovod -> pocet (diagnostika, plan 8.3)."""
    confirmed: list[Surebet]
    provisional: list[Surebet]
    invalid: Counter = field(default_factory=Counter)


def _dated(q: Quote) -> bool:
    """WP1.6 (K2): kurz ma POZNANY vek (finite updated); bez neho nie je pri vekovom limite pouzitelny."""
    return isinstance(q.updated, (int, float)) and not isinstance(q.updated, bool) and math.isfinite(q.updated)


def _undated(events, max_age_sec, books, exclude, now: float | None = None) -> int:
    """Kolko kurzov, ktore by prezily cenzus knih/exclude a este platia, nema znamy vek
    (finite updated) -> invalid `stale` (WP1.6). Taky kurz uz podla _fresh nepouzije
    zaden pas hladania, takze invalid prilezitost vyrasta len tu. `now` = zamrznutý čas."""
    import time
    now = time.time() if now is None else now
    books_t = tuple(books) if books else None
    excl_t = tuple(exclude) if exclude else None
    n = 0
    for ev in events:
        if type(ev.markets) is SnapshotMarkets:
            n += ev.markets._raw_undated_count(now, books_t, excl_t, _book_ok)
            continue
        for outs in ev.markets.values():
            for quotes in outs.values():
                for q in quotes:
                    if excl_t and _book_ok(q.bookmaker, excl_t):
                        continue
                    if books_t and not _book_ok(q.bookmaker, books_t):
                        continue
                    if valid_price(q.price) and (q.expires is None or now <= q.expires) and not _dated(q):
                        n += 1
    return n


def _finish(sb: Surebet, invalid: Counter, provisional: list[Surebet],
            base_reasons: list[str] = (), *, family=book_family) -> bool:
    """Predvolena politika jedneho tipu: settlement/risks/shadow doplni a podla vynutenych
    policiek rozhodne triedu. False = INVALID (tip sa zahodi, povie sa detail v invalid pocitadle).
    Herné plány (settlement_rules): nezlučiteľné vyhodnotenie = INVALID; predpoklad o výplate v bežnom
    priebehu zápasu alebo stávkovka len na porovnanie (bez SK licencie) = PROVISIONAL.
    `family` = rozlíšenie rodín stávkoviek (Inspector má vlastnú, užšiu autoritu)."""
    ev = sb.event
    fams = tuple(sorted({family(l.bookmaker) for l in sb.legs}))
    status, risks = settlement.settlement_status(sb.market, ev.sport, fams)
    sb.settlement, sb.risks = status, risks
    rules = settlement_rules.assess(sb, family)
    sb.basis, sb.assumptions = rules.basis, list(rules.assumptions)
    if rules.incompatible:
        invalid["settlement_incompatible"] += 1
        return False
    reasons = list(base_reasons)
    if consistency.exceeds(getattr(sb, "sb_shadow", None)):
        reasons.append("price_inconsistent")
    if any((ev.sport, f) in settlement.ENFORCED_SCOPES for f in settlement.market_families(sb.market)):
        if status == settlement.INCOMPATIBLE:
            invalid["settlement_incompatible"] += 1
            return False
        if status == settlement.UNVERIFIED and "settlement_unverified" not in reasons:
            reasons.append("settlement_unverified")
    # Odklad je udalosť, nie rozdiel výplat pri dohraní.
    if rules.payoff:
        reasons.append("settlement_assumption")
    if rules.reference_only:
        reasons.append("reference_only")
    sb.reasons = reasons
    if reasons:
        sb.klass = PROVISIONAL
        provisional.append(sb)
        return False
    sb.klass = CONFIRMED
    return True


def classify_opportunities(
    confirmed_events: list[Event],
    provisional_groups: list | None = None,
    total_stake: float = 100.0,
    min_profit: float = 1.0,
    max_profit: float = float("inf"),
    max_age_sec: float | None = None,
    round_to: float = 0,
    books: list[str] | None = None,
    exclude: list[str] | None = None,
    confirmed_raw: list[Surebet] | None = None,   # WP4.3: hotový výsledok find_surebets (find_split)
    now: float | None = None,                     # zamrznutý čas pre reprodukovateľný prehratie
    stats: Counter | None = None,                 # počítadlá lievika do find_surebets
    engine=None,                                  # incremental.ArbMemo: rovnaký výsledok bez prepočtu nezmenených
    *,
    family=book_family,                           # rozlíšenie rodín stávkoviek; Inspector má vlastnú autoritu
    count_stale: bool = True,                     # iba diagnostika, nie filter veku v hľadaní
) -> Opportunities:
    """Tri triedy prilezitosti (D2, plan 8.3).

    - potvrdene skupiny klasicke cestou (find_surebets); kazdy tip dostane settlement/risks
      a tienovu kontrolu cien (sb_shadow), ktora sama o sebe nic nezmeni (WP1.5a);
    - kazda ProvisionalGroup ako hypoteticky zapas nad kopiou zlucenia: trieda PROVISIONAL,
      dovody skupiny, ukazovatel na nu (sb.prov_group); orientacne volne skupiny hodnotia
      len trhy bez stran (markets.side_free);
    - demotovany kandidat (price_inconsistent, settlement_unverified) ide do provisional so
      svojim dovodom a nikdy neostava v potvrdenych;
    - INVALID sa nikdy nevracia ako objekt, len pocita: stale (WP1.6), settlement_incompatible,
      orientation (trh so stranami v orientačnevoľnej skupine).
    """
    invalid: Counter = Counter()
    find, sigs, kw = find_surebets, None, {}
    revision = engine.revision if engine is not None else None
    if engine is not None:
        find = engine.find_surebets
        kw["phase"] = "confirmed"
        if now is not None and (max_age_sec or confirmed_raw is None):
            # zamrznutý čas: signatúry raz pre _undated aj hľadanie; bez neho si každé volanie vezme
            # vlastný čas ako plný výpočet (kurz expirovaný počas skenu sa nesmie použiť)
            sigs = engine.signatures(confirmed_events, now, max_age_sec)
    if max_age_sec and count_stale:
        invalid["stale"] = (_undated(confirmed_events, max_age_sec, books, exclude, now) if engine is None
                            else engine.undated(confirmed_events, max_age_sec, books, exclude, now, sigs))
    if engine is not None and engine.revision != revision:
        # Kontrola veku zneplatnila signatúry pre tento beh, nie iba záznamy cache.
        find, sigs, kw = find_surebets, None, {}
    if confirmed_raw is None:               # WP4.3: hotový výsledok find_split ide bez prepočtu
        if sigs is not None:
            kw["sigs"] = sigs
        confirmed_raw = find(confirmed_events, total_stake, min_profit, max_profit,
                             max_age_sec, round_to, books, exclude, now=now, stats=stats, family=family, **kw)
    # Tieň cien len pre zápasy s tipom; pri rovnakom id rozhoduje posledný zápas.
    by_id = {ev.id: ev for ev in confirmed_events}
    shadow: dict[str, dict | None] = {}

    confirmed: list[Surebet] = []
    provisional: list[Surebet] = []
    for sb in confirmed_raw:
        eid = sb.event.id
        if eid not in shadow:
            shadow[eid] = consistency.shadow(by_id[eid], family) if eid in by_id else None
        sb.sb_shadow = shadow[eid]
        if _finish(sb, invalid, provisional, family=family):
            confirmed.append(sb)

    kw = {} if find is find_surebets else {"phase": "provisional"}
    if provisional_groups:
        prepared = []
        for group in provisional_groups:
            src = group.event
            ev = src
            if group.orientation_free:
                ev = Event(src.id, src.sport, src.league, src.home, src.away, src.start, live=src.live,
                           score=src.score, clock=src.clock, members=src.members)
                for market, outs in src.markets.items():
                    if not side_free(market):
                        continue
                    for o, qs in outs.items():
                        for q in qs:
                            ev.add_quote(market, o, q)
            prepared.append((group, ev))
        if (find is not find_surebets and now is not None and stats is None
                and not getattr(engine, "check_every", 0)
                and len({id(ev) for _, ev in prepared}) == len(prepared)):
            prov_events = [ev for _, ev in prepared]
            rev2 = engine.revision
            prov_sigs = engine.signatures(prov_events, now, max_age_sec)
            if engine.revision != rev2:
                all_sbs = find_surebets(prov_events, total_stake, min_profit, max_profit,
                                        max_age_sec, round_to, books, exclude, now=now, stats=stats, family=family)
            else:
                all_sbs = find(prov_events, total_stake, min_profit, max_profit, max_age_sec, round_to,
                               books, exclude, now=now, stats=stats, family=family, sigs=prov_sigs, **kw)
            by_ev: dict[int, list[Surebet]] = {}
            for sb in all_sbs:
                by_ev.setdefault(id(sb.event), []).append(sb)
            for group, ev in prepared:
                gsh = None
                for i, sb in enumerate(by_ev.get(id(ev), ())):
                    if i == 0 and not group.orientation_free:
                        gsh = consistency.shadow(ev, family)
                    sb.klass = PROVISIONAL
                    sb.prov_group = group
                    sb.prov_members = list(group.members)
                    sb.sb_shadow = gsh
                    _finish(sb, invalid, provisional, list(group.reasons), family=family)
        else:
            for group, ev in prepared:
                gsh = None
                for i, sb in enumerate(find([ev], total_stake, min_profit, max_profit, max_age_sec, round_to,
                                            books, exclude, now=now, stats=stats, family=family, **kw)):
                    if i == 0 and not group.orientation_free:
                        gsh = consistency.shadow(ev, family)
                    sb.klass = PROVISIONAL
                    sb.prov_group = group
                    sb.prov_members = list(group.members)
                    sb.sb_shadow = gsh
                    _finish(sb, invalid, provisional, list(group.reasons), family=family)
    confirmed.sort(key=lambda s: s.profit_pct, reverse=True)
    provisional.sort(key=lambda s: s.profit_pct, reverse=True)
    return Opportunities(confirmed=confirmed, provisional=provisional, invalid=invalid)
