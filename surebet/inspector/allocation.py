"""Presná alokácia BetTrackeru (§7), poradie a expozícia (§8), pevný vektor (§7.4).

Serverový výber prípustných súm v celých minoroch — nie ďalší engine
vyhodnotenia a nikdy podávanie. Matematika beží nad presnými zlomkami
z ``Decimal(str(price))``; každý kandidát navyše povinne potvrdí
``allocation_presentation`` (centová podlaha aj engine sú dve podmienky).
"""
from __future__ import annotations

import heapq
import itertools
import math
import time
from decimal import Decimal, localcontext
from fractions import Fraction

from .. import _native_accel

SEARCH_STEP_LIMIT = 1_000_000
_I64_SAFE = 1 << 62
_ALLOC_FALLBACK = object()
SEARCH_TIME_LIMIT_S = 2.0
_GRID_BASE = (1, 100, 500)
_COMPLEMENT = {"home": "away", "away": "home", "over": "under", "under": "over",
               "yes": "no", "no": "yes", "1X": "away", "X2": "home"}


# ---------------------------------------------------------------- ceny / vstupy
def _frac_price(value) -> Fraction | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        d = Decimal(str(value))
    except Exception:
        return None
    if not d.is_finite() or d <= 1:
        return None
    return Fraction(d)


def _dec(value) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        d = Decimal(str(value))
    except Exception:
        return None
    return d if d.is_finite() else None


def _legs(row: dict) -> list[dict]:
    legs = row.get("legs") if isinstance(row, dict) else None
    return [l if isinstance(l, dict) else {} for l in legs] if isinstance(legs, list) else []


def _meta(row: dict):
    market = str(row.get("canonical_market") or row.get("market") or "")
    sport = None
    ev = row.get("event") if isinstance(row.get("event"), dict) else {}
    sport = ev.get("sport") or row.get("sport")
    return market, sport, row.get("settlement"), row.get("klass")


def _prices(row: dict, overrides=None) -> list[Fraction | None]:
    out = []
    for i, leg in enumerate(_legs(row)):
        v = overrides[i] if overrides is not None and i < len(overrides) else leg.get("price")
        out.append(_frac_price(v))
    return out


def _int(v, default=None):
    return v if isinstance(v, int) and not isinstance(v, bool) else default


def _valid_order(order, n: int) -> bool:
    # bool and 0.0 compare equal to integer IDs, but are not valid leg indices.
    return (isinstance(order, (list, tuple)) and len(order) == n
            and all(_int(i) is not None for i in order) and sorted(order) == list(range(n)))


def _roi_str(z: int, total: int) -> str:
    if total <= 0:
        return "0"
    d = (Decimal(10000 * z) / Decimal(total)).quantize(Decimal("0.0000000001"))
    s = format(d.normalize(), "f") if d == d.to_integral_value() else format(d, "f").rstrip("0").rstrip(".")
    return s or "0"


def _ceil_bp(pct) -> int:
    from decimal import ROUND_CEILING
    return int((Decimal(str(pct)) * 100).to_integral_value(rounding=ROUND_CEILING))


def _global_threshold_bp(min_profit_pct) -> int:
    if min_profit_pct is not None and isinstance(min_profit_pct, (int, float)) \
            and not isinstance(min_profit_pct, bool) and math.isfinite(min_profit_pct):
        return _ceil_bp(min_profit_pct)
    try:
        from ..config import MIN_PROFIT
        return _ceil_bp(MIN_PROFIT)
    except Exception:
        return 100


def _account_id(acc, i):
    if isinstance(acc, dict):
        return acc.get("id") or acc.get("account") or f"acc{i}"
    return f"acc{i}"


def _rules(acc) -> dict:
    r = acc.get("rules") if isinstance(acc, dict) else None
    return r if isinstance(r, dict) else {}


# ---------------------------------------------------------------- engine (§7.4)
def _engine_check(row, fractions, stakes_minor, threshold_bp):
    """Vráti (presentation, payouts_minor, z_minor) alebo (None, None, kód chyby)."""
    from ..arbitrage import allocation_presentation, leg_market
    market, sport, settlement, klass = _meta(row)
    if not market:
        return None, None, "not_actionable"
    legs = []
    for leg, fr, s in zip(_legs(row), fractions, stakes_minor):
        legs.append({"outcome": leg.get("outcome"), "bookmaker": leg.get("bookmaker"),
                     "price": float(fr), "stake": s / 100.0,
                     "market": leg_market(market, str(leg.get("outcome") or ""))})
    pres = allocation_presentation(
        legs, total_stake=None, market=market, sport=sport, settlement=settlement,
        klass=klass, min_profit_pct=threshold_bp / 100.0)
    if not isinstance(pres, dict) or not pres.get("valid"):
        return None, None, "allocation_mismatch"
    if pres.get("payout_basis") != "market_outcomes":
        return None, pres, "not_actionable"
    if not pres.get("guarantee_safe"):
        return None, pres, "allocation_mismatch"
    total = sum(stakes_minor)
    if pres.get("total_stake") is None or abs(Decimal(str(pres["total_stake"])) * 100 - total) > 1:
        return None, pres, "allocation_mismatch"
    payouts = []
    for leg_pres, fr, s in zip(pres.get("legs") or [], fractions, stakes_minor):
        floor_minor = (fr.numerator * s) // fr.denominator
        pres_minor = Decimal(str(leg_pres.get("payout"))) * 100 if leg_pres.get("payout") is not None else None
        if pres_minor is None or abs(pres_minor - floor_minor) > 1:
            return None, pres, "allocation_mismatch"
        if Decimal(str(leg_pres.get("stake"))) * 100 != s:
            return None, pres, "allocation_mismatch"
        payouts.append(floor_minor)
    z = min(payouts) - total
    pres_z = Decimal(str(pres.get("profit_eur"))) * 100 if pres.get("profit_eur") is not None else None
    if pres_z is None or abs(pres_z - z) > 1:
        return None, pres, "allocation_mismatch"
    return pres, payouts, z


# ---------------------------------------------------------------- účty (§6 výstup)
def _price_text(price: Fraction) -> str:
    # _frac_price uses finite Decimal values, so the reduced denominator has
    # only factors 2 and 5. Its bit length bounds the decimal places needed.
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, price.numerator.bit_length() + price.denominator.bit_length())
        return str(Decimal(price.numerator) / price.denominator)


def _account_bounds(accounts, prices, n):
    """Zarovnané (min, max, cap) na nohu + dôvody. Vracia (bounds|None, reasons, partial_limit)."""
    reasons: list[dict] = []
    bounds = []
    partials = []
    if not isinstance(accounts, list) or len(accounts) != n:
        return None, [{"code": "accounts_mismatch", "required": n,
                       "remaining": len(accounts) if isinstance(accounts, list) else 0}], None
    for i, acc in enumerate(accounts):
        aid = _account_id(acc, i)
        if not isinstance(acc, dict) or acc.get("eligible") is not True:
            reasons.append({"code": "eligible", "leg": i, "account": aid})
            continue
        rules = _rules(acc)
        if not rules:
            reasons.append({"code": "missing_rules", "leg": i, "account": aid})
            continue
        if rules.get("payout_verified") is not True:
            reasons.append({"code": "payout_verified", "leg": i, "account": aid})
            continue
        step, smin, smax = _int(rules.get("step")), _int(rules.get("stake_min")), _int(rules.get("stake_max"))
        # Strop pravidiel ani aktuálny strop nohy nesmie nahradiť chýbajúci druhý údaj.
        max_minor = _int(acc.get("max_minor"))
        if (step is None or step <= 0 or smin is None or smin < 0
                or smax is None or smax <= 0 or max_minor is None or max_minor <= 0):
            reasons.append({"code": "invalid_rules", "leg": i, "account": aid})
            continue
        cap = min(smax, max_minor)
        # Compare Fraction to finite Decimal directly: rounding a quotient
        # first can silently move an out-of-range quote onto either limit.
        omin, omax = _dec(rules.get("odds_min")), _dec(rules.get("odds_max"))
        if omin is not None and prices[i] is not None and prices[i] < omin:
            reasons.append({"code": "odds_range", "leg": i, "account": aid, "field": "odds_min",
                            "required": str(rules.get("odds_min")), "remaining": _price_text(prices[i])})
            continue
        if omax is not None and prices[i] is not None and prices[i] > omax:
            reasons.append({"code": "odds_range", "leg": i, "account": aid, "field": "odds_max",
                            "required": str(rules.get("odds_max")), "remaining": _price_text(prices[i])})
            continue
        aligned_min = max(step, -(-smin // step) * step) if smin > 0 else step
        aligned_max = (cap // step) * step
        if aligned_min > aligned_max:
            reasons.append({"code": "stake_min", "leg": i, "account": aid, "field": "stake_max",
                            "required": aligned_min, "remaining": aligned_max})
            continue
        pl = _int(rules.get("partial_loss_max"))
        if pl is not None:
            partials.append(pl)
        bounds.append((aligned_min, aligned_max, step))
    if reasons or len(bounds) != n:
        return None, reasons, (min(partials) if partials else None)
    return bounds, reasons, (min(partials) if partials else None)


def _threshold_bp(accounts, min_profit_pct) -> int:
    thr = _global_threshold_bp(min_profit_pct)
    if isinstance(accounts, list):
        for acc in accounts:
            v = _int(_rules(acc).get("min_roi_bp"))
            if v is not None:
                thr = max(thr, v)
    return thr


# ---------------------------------------------------------------- poradie (§8)
def _ticket_price_frac(t):
    for k in ("accepted_odds", "planned_odds", "observed_odds", "price"):
        fr = _frac_price(t.get(k)) if isinstance(t, dict) else None
        if fr:
            return fr
    return None


def _history_entry(history, accounts, leg, i):
    """Záznam histórie per noha: Reporting dict podľa account id, alebo zoznam per noha."""
    if history is None:
        return {}
    if isinstance(history, list):
        return history[i] if i < len(history) and isinstance(history[i], dict) else {}
    if isinstance(history, dict):
        aid = leg.get("account") or leg.get("account_id") or _account_id(
            accounts[i] if accounts and i < len(accounts) else None, i)
        for key in (aid, str(i), i):
            if isinstance(history.get(key), dict):
                return history[key]
        # Reporting kľúčuje podľa account id; leg môže niesť len bookmakera
        for v in history.values():
            if isinstance(v, dict) and v.get("account") == aid:
                return v
    return {}


def _leg_stats(entry: dict):
    fail = entry.get("failure_rate")
    fail_fr = None
    if isinstance(fail, (int, float)) and not isinstance(fail, bool) and math.isfinite(fail):
        fail_fr = Fraction(str(fail))
    p95 = _int(entry.get("p95_verdict_us"))
    changes = _int(entry.get("price_changes"))
    free = _int(entry.get("free_limit_minor"))
    samples = entry.get("samples") if isinstance(entry.get("samples"), list) else []
    if fail_fr is None and samples:
        denom = numer = 0
        for s in samples:
            if not isinstance(s, dict) or s.get("submitted_us") is None:
                continue
            denom += 1
            if s.get("verdict") in ("rejected", "unknown"):
                numer += 1
        if denom:
            fail_fr = Fraction(numer, denom)
    if p95 is None and samples:
        diffs = sorted(s["decided_us"] - s["submitted_us"] for s in samples
                       if isinstance(s, dict) and s.get("submitted_us") is not None
                       and s.get("decided_us") is not None
                       and isinstance(s["decided_us"] - s["submitted_us"], int)
                       and s["decided_us"] >= s["submitted_us"])
        if diffs:
            p95 = diffs[math.ceil(0.95 * len(diffs)) - 1]
    if changes is None and "price_changes" not in entry and samples:
        changes = sum(1 for s in samples if isinstance(s, dict) and s.get("price_changed"))
    return fail_fr, p95, changes, free


def _order_metrics(order, stakes, fractions, stats, partial_limit):
    n = len(stakes)
    gross = [int(fr * s) if fr else 0 for fr, s in zip(fractions, stakes)]
    prefix_losses = []
    running = 0
    for k in order[:-1]:
        running += stakes[k]
        prefix_losses.append(running)  # disjunktné výsledky: výsledok mimo prefixu = −Σ
    max_partial = max(prefix_losses, default=0)
    worst_void = None
    total = sum(stakes)
    for k in range(n):
        for j in range(n):
            pay = gross[j] - (gross[k] if j == k else 0) + stakes[k]
            res = pay - total
            worst_void = res if worst_void is None else min(worst_void, res)
    score = None
    if stats and all(s[0] is not None and s[1] is not None for s in stats):
        sc = Fraction(0)
        for t in range(n - 1):
            nxt = order[t + 1]
            sc += prefix_losses[t] * (1 + stats[nxt][0]) * stats[nxt][1]
        score = sc
    return {
        "order": list(order), "sequence": list(order),
        "max_partial_loss_minor": max_partial, "partial_loss_minor": max_partial,
        "prefix_losses_minor": prefix_losses,
        "void_worst_minor": worst_void, "void_loss_minor": max(0, -worst_void) if worst_void is not None else None,
        "score": (_frac_str(score) if score is not None else None),
        "admissible": partial_limit is None or max_partial <= partial_limit,
    }


def _frac_str(fr: Fraction) -> str:
    d = (Decimal(fr.numerator) / Decimal(fr.denominator)).quantize(Decimal("0.0000000001"))
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def rank_orders(legs, history=None, limits=None, *, accounts=None):
    """Všetky permutácie (≤24) zoradené podľa §8.2; neprípustné (nad limitom) na konci."""
    if not isinstance(legs, list) or not (2 <= len(legs) <= 4):
        return []
    n = len(legs)
    stakes, fractions, stats = [], [], []
    for i, leg in enumerate(legs):
        s = _int(leg.get("stake_minor") if isinstance(leg, dict) else None)
        if s is None and isinstance(leg, dict):
            s = _int(leg.get("planned_minor"))
        stakes.append(s or 0)
        fractions.append(_frac_price(leg.get("price")) if isinstance(leg, dict) else None)
        stats.append(_leg_stats(_history_entry(history, accounts, leg if isinstance(leg, dict) else {}, i)))
    partial_limit = None
    if isinstance(limits, dict):
        _pl = limits.get("partial_loss_max_minor")
        partial_limit = _int(_pl if _pl is not None else limits.get("partial_loss_max"))
    elif isinstance(limits, int) and not isinstance(limits, bool):
        partial_limit = limits
    if partial_limit is None and accounts:
        vals = [_int(_rules(a).get("partial_loss_max")) for a in accounts if isinstance(a, dict)]
        vals = [v for v in vals if v is not None]
        partial_limit = min(vals) if vals else None
    has_score = all(s[0] is not None and s[1] is not None for s in stats)
    has_changes = all(s[2] is not None for s in stats)
    has_free = all(s[3] is not None for s in stats)
    orders = []
    for perm in itertools.permutations(range(n)):
        m = _order_metrics(list(perm), stakes, fractions, stats, partial_limit)
        orders.append(m)

    def key(m):
        o = m["order"]
        changes = sum(stats[k][2] for k in o[1:]) if has_changes else 0
        free = sum(stats[k][3] for k in o[1:]) if has_free else 0
        ids = tuple(str((legs[k].get("account") or _account_id(accounts[k] if accounts and k < len(accounts) else None, k)) if isinstance(legs[k], dict) else k) for k in o)
        return (0 if m["admissible"] else 1, m["max_partial_loss_minor"],
                Fraction(m["score"]) if has_score and m["score"] is not None else Fraction(0),
                changes, -free, ids, tuple(o))

    orders.sort(key=key)
    return orders


def _admissible_orders(legs_for_rank, history, partial_limit, accounts, forced=None):
    orders = rank_orders(legs_for_rank, history, {"partial_loss_max_minor": partial_limit}, accounts=accounts)
    adm = [o for o in orders if o["admissible"]]
    if forced is not None:
        return [o for o in adm if list(o["order"]) == list(forced)]
    return adm


def _solve_grid_native(fractions, steps, mins, maxs, budget, threshold_bp, partial_limit, forced,
                       deadline_mono, budget_steps, proof_deadline_mono, stats):
    n = len(fractions)
    if n < 2 or n > 4:
        return _ALLOC_FALLBACK
    if (not isinstance(budget, int) or isinstance(budget, bool) or budget < 0 or budget > _I64_SAFE
            or not isinstance(threshold_bp, int) or isinstance(threshold_bp, bool)
            or threshold_bp < -_I64_SAFE or threshold_bp > _I64_SAFE):
        return _ALLOC_FALLBACK

    if partial_limit is None:
        has_pl, pl_val = 0, 0
    elif (isinstance(partial_limit, int) and not isinstance(partial_limit, bool)
          and -_I64_SAFE <= partial_limit <= _I64_SAFE):
        has_pl, pl_val = 1, partial_limit
    else:
        return _ALLOC_FALLBACK

    if forced is None:
        has_forced, forced_list = 0, None
    else:
        if not _valid_order(forced, n):
            return _ALLOC_FALLBACK
        has_forced, forced_list = 1, list(forced)

    num: list[int] = []
    den: list[int] = []
    st_l: list[int] = []
    mn_l: list[int] = []
    mx_l: list[int] = []
    for i in range(n):
        fr = fractions[i]
        ni, di = fr.numerator, fr.denominator
        si, mni, mxi = steps[i], mins[i], maxs[i]
        if (ni <= 0 or ni > _I64_SAFE or di <= 0 or di > _I64_SAFE
                or not isinstance(si, int) or isinstance(si, bool) or si <= 0 or si > _I64_SAFE
                or not isinstance(mni, int) or isinstance(mni, bool) or mni < 0 or mni > _I64_SAFE
                or not isinstance(mxi, int) or isinstance(mxi, bool) or mxi < -_I64_SAFE or mxi > _I64_SAFE):
            return _ALLOC_FALLBACK
        num.append(ni)
        den.append(di)
        st_l.append(si)
        mn_l.append(mni)
        mx_l.append(mxi)

    if budget_steps is not None:
        bs_val = budget_steps[0]
        if not isinstance(bs_val, int) or isinstance(bs_val, bool) or bs_val < 0 or bs_val > _I64_SAFE:
            return _ALLOC_FALLBACK
    else:
        bs_val = SEARCH_STEP_LIMIT
        if not isinstance(bs_val, int) or isinstance(bs_val, bool) or bs_val < 0 or bs_val > _I64_SAFE:
            return _ALLOC_FALLBACK

    now_mono = time.monotonic()
    if proof_deadline_mono is None:
        has_proof, proof_rem_ns = 0, 0
    elif (isinstance(proof_deadline_mono, (int, float)) and not isinstance(proof_deadline_mono, bool)
          and not math.isnan(proof_deadline_mono)):
        if proof_deadline_mono == math.inf:
            has_proof, proof_rem_ns = 0, 0
        elif proof_deadline_mono < now_mono:
            has_proof, proof_rem_ns = 1, -1
        else:
            has_proof = 1
            rem = (proof_deadline_mono - now_mono) * 1_000_000_000.0
            proof_rem_ns = _I64_SAFE if rem >= _I64_SAFE else int(rem)
    else:
        return _ALLOC_FALLBACK

    if deadline_mono is None:
        has_dl, dl_rem_ns = 0, 0
    elif (isinstance(deadline_mono, (int, float)) and not isinstance(deadline_mono, bool)
          and not math.isnan(deadline_mono)):
        if deadline_mono == math.inf:
            has_dl, dl_rem_ns = 0, 0
        elif deadline_mono < now_mono:
            has_dl, dl_rem_ns = 1, -1
        else:
            has_dl = 1
            rem = (deadline_mono - now_mono) * 1_000_000_000.0
            dl_rem_ns = _I64_SAFE if rem >= _I64_SAFE else int(rem)
    else:
        return _ALLOC_FALLBACK

    rc, stakes, best_z, steps_rem, partial_rej = _native_accel.alloc_solve_grid(
        n, num, den, st_l, mn_l, mx_l, budget, threshold_bp,
        has_pl, pl_val, has_forced, forced_list,
        bs_val, has_dl, dl_rem_ns, has_proof, proof_rem_ns,
    )
    if rc < 0:
        return _ALLOC_FALLBACK
    if budget_steps is not None:
        budget_steps[0] = steps_rem
    if partial_rej and stats is not None:
        stats["partial_rejected"] = True
    if rc == _native_accel.SB_EXPIRED:
        return None, "expired"
    if rc == _native_accel.SB_STEP_LIMIT or rc == _native_accel.SB_DEADLINE:
        return None, "search_limit"
    if rc == _native_accel.SB_NONE or stakes is None:
        return None, None
    total = sum(stakes)
    if forced is not None:
        run, max_partial = 0, 0
        for k in forced[:-1]:
            run += stakes[k]
            if run > max_partial:
                max_partial = run
    else:
        max_partial = total - max(stakes)
    key = (-best_z, -Fraction(10000 * best_z, total), max_partial, total, tuple(stakes))
    return (key, stakes, best_z), None


# ---------------------------------------------------------------- solver (§7.2)
def _solve_grid(fractions, steps, mins, maxs, budget, threshold_bp, partial_limit, forced,
                deadline_mono, budget_steps=None, proof_deadline_mono=None, stats=None):
    """Jeden grid presne (§7.2). ``budget_steps`` = [zostávajúce kroky] zdieľané
    cez všetky mriežky požiadavky (globálny strop 1M); timeout vyhľadávania
    vracia ``search_limit``, vypršanie dôkazu (``proof_deadline_mono``) ``expired``.
    ``stats`` (voliteľný dict) zaznamená ``partial_rejected``."""
    if _native_accel.ENABLED:
        res = _solve_grid_native(fractions, steps, mins, maxs, budget, threshold_bp, partial_limit, forced,
                                 deadline_mono, budget_steps, proof_deadline_mono, stats)
        if res is not _ALLOC_FALLBACK:
            return res
    n = len(fractions)
    caps = []
    sum_min = sum(mins)
    for i in range(n):
        cap = min(maxs[i], budget - (sum_min - mins[i]))
        cap = (cap // steps[i]) * steps[i]
        caps.append(cap)
    def _payouts(fr, st, lo, hi):
        for s in range(lo, hi + 1, st):
            yield (fr.numerator * s) // fr.denominator
    seqs = [_payouts(fractions[i], steps[i], mins[i], caps[i]) for i in range(n)]
    # For p cents we need ceil(p / (price * step)) ticks. Keep this integer
    # identity in sync with native/src/alloc.rs; never round through a float.
    ticks = [(fractions[i].numerator * steps[i], fractions[i].denominator) for i in range(n)]
    best = None  # (key, stakes, z)
    steps_done = 0
    prev_p = None
    for p in heapq.merge(*seqs):
        steps_done += 1
        if budget_steps is not None:
            budget_steps[0] -= 1
            if budget_steps[0] < 0:
                return None, "search_limit"
        elif steps_done > SEARCH_STEP_LIMIT:
            return None, "search_limit"
        if steps_done % 1024 == 0:
            _now = time.monotonic()
            if proof_deadline_mono is not None and _now > proof_deadline_mono:
                return None, "expired"
            if deadline_mono is not None and _now > deadline_mono:
                return None, "search_limit"
        if p == prev_p:
            continue
        prev_p = p
        stakes = []
        too_big = False
        for i in range(n):
            unit, den = ticks[i]
            need = -(-(p * den) // unit) * steps[i]
            s = max(mins[i], need)
            if s > caps[i]:
                too_big = True
                break
            stakes.append(s)
        if too_big:
            break
        total = sum(stakes)
        if total > budget:
            break
        pays = [(fractions[i].numerator * stakes[i]) // fractions[i].denominator for i in range(n)]
        z = min(pays) - total
        if z < 1 or 10000 * z < threshold_bp * total:
            continue
        if forced is not None:
            run, max_partial = 0, 0
            for k in forced[:-1]:
                run += stakes[k]
                max_partial = max(max_partial, run)
        else:
            max_partial = total - max(stakes)
        if partial_limit is not None and max_partial > partial_limit:
            if stats is not None:
                stats["partial_rejected"] = True
            continue
        key = (-z, -Fraction(10000 * z, total), max_partial, total, tuple(stakes))
        if best is None or key < best[0]:
            best = (key, list(stakes), z)
    return best, None


def _make_variant(row, accounts, fractions, stakes, threshold_bp, history, forced,
                  partial_limit, grids, grid_minor, payouts=None):
    legs = _legs(row)
    legs_for_rank = [{"stake_minor": stakes[i], "price": float(fractions[i]),
                      "outcome": legs[i].get("outcome"), "bookmaker": legs[i].get("bookmaker"),
                      "account": _account_id(accounts[i] if accounts and i < len(accounts) else None, i)}
                     for i in range(len(stakes))]
    orders = _admissible_orders(legs_for_rank, history, partial_limit, accounts, forced)
    total = sum(stakes)
    z = min(payouts) - total if payouts else None
    return {
        "grids": list(grids), "grid_minor": grid_minor,
        "stakes_minor": list(stakes), "total_minor": total,
        "worst_minor": z, "roi_bp": _roi_str(z, total) if z is not None else None,
        "payouts_minor": list(payouts) if payouts else None,
        "sequence": list(orders[0]["order"]) if orders else None,
        "orders": orders,
    }


def _variant_key(v, account_ids=None):
    total = v["total_minor"]
    z = v["worst_minor"]
    max_partial = v["orders"][0]["max_partial_loss_minor"] if v["orders"] else 10**30
    lex_ids = tuple(account_ids) if account_ids else ()
    return (-z, -Fraction(10000 * z, total), max_partial, total, lex_ids, tuple(v["stakes_minor"]))


def allocate(row, accounts, budget_minor, now_us, *, min_profit_pct=None, deadline_us=None,
             stakes_minor=None, order=None, history=None):
    """Presná alokácia (§7). Vracia varianty + dôvody; žiadny engine ani podanie."""
    def result(variants, reasons, expired=False, search_limit=False):
        thr = _threshold_bp(accounts if isinstance(accounts, list) else None, min_profit_pct)
        return {"variants": variants, "reasons": reasons, "threshold_bp": thr,
                "expired": expired, "search_limit": search_limit,
                "total_budget_minor": budget_minor, "budget_minor": budget_minor}

    legs = _legs(row)
    n = len(legs)
    if n < 2 or n > 4:
        return result([], [{"code": "unsupported_legs", "required": "2..4", "remaining": n}])
    if not isinstance(budget_minor, int) or isinstance(budget_minor, bool) or budget_minor <= 0:
        return result([], [{"code": "invalid_budget", "required": 1, "remaining": budget_minor}])
    now_i = now_us if isinstance(now_us, int) else 0
    if deadline_us is not None and isinstance(deadline_us, int) and now_i >= deadline_us:
        return result([], [{"code": "expired"}], expired=True)
    market, sport, settlement, klass = _meta(row)
    if settlement != "verified" or klass != "confirmed":
        return result([], [{"code": "not_actionable", "field": "settlement/klass"}])
    forced = list(order) if isinstance(order, (list, tuple)) else None
    if order is not None and not _valid_order(order, n):
        return result([], [{"code": "invalid_order", "required": list(range(n)), "remaining": forced}])
    outcomes = [str(l.get("outcome")) for l in legs]
    if len(set(outcomes)) != n:
        return result([], [{"code": "duplicate_outcome", "remaining": outcomes}])
    books = [str(l.get("bookmaker")) for l in legs if l.get("bookmaker")]
    if len(books) == n and len(set(books)) != n:
        return result([], [{"code": "duplicate_bookmaker", "remaining": books}])
    fractions = _prices(row)
    if any(f is None for f in fractions):
        bad = [i for i, f in enumerate(fractions) if f is None]
        return result([], [{"code": "invalid_price", "leg": i} for i in bad])
    bounds, a_reasons, partial_limit = _account_bounds(accounts, fractions, n)
    if bounds is None:
        return result([], a_reasons)
    thr = _threshold_bp(accounts, min_profit_pct)
    if sum(bounds[i][0] for i in range(n)) > budget_minor:
        return result([], [{"code": "stake_min", "required": sum(bounds[i][0] for i in range(n)),
                            "remaining": budget_minor}])
    q = sum(Fraction(1, 1) / f for f in fractions)
    if q >= 1:
        return result([], [{"code": "q_ge_1", "required": "q<1", "remaining": str(float(q))}])
    search_deadline_mono = time.monotonic() + SEARCH_TIME_LIMIT_S
    proof_deadline_mono = None
    if deadline_us is not None and isinstance(deadline_us, int) and deadline_us > now_i:
        proof_deadline_mono = time.monotonic() + (deadline_us - now_i) / 1_000_000.0

    if stakes_minor is not None:
        try:
            v = _verify_fixed_internal(row, fractions, list(stakes_minor), thr, accounts,
                                       bounds, history, forced, partial_limit, budget_minor)
        except _FixedError as e:
            return result([], e.reasons)
        return result([v] if v else [], [] if v else [{"code": "allocation_mismatch"}])

    prefs = [(_int(_rules(acc).get("preferred_step")) or 0) for acc in accounts]
    candidates = list(dict.fromkeys([g for g in _GRID_BASE] + [p for p in prefs if p > 0]))
    grid_vector_candidates = [tuple([g] * n) for g in candidates]
    if any(p > 0 for p in prefs):
        grid_vector_candidates.append(tuple(p if p > 0 else 1 for p in prefs))
    variants, reasons = [], []
    seen_effective: set[tuple] = set()
    budget_steps = [SEARCH_STEP_LIMIT]
    account_ids = [_account_id(a, i) for i, a in enumerate(accounts)]
    for gset in grid_vector_candidates:
        steps = [math.lcm(bounds[i][2], gset[i]) for i in range(n)]
        if tuple(steps) in seen_effective:
            continue
        seen_effective.add(tuple(steps))
        mins = [-(-bounds[i][0] // steps[i]) * steps[i] for i in range(n)]
        maxs = [(bounds[i][1] // steps[i]) * steps[i] for i in range(n)]
        if any(mins[i] > maxs[i] for i in range(n)):
            continue
        g = gset[0]
        _stats: dict = {}
        best, err = _solve_grid(fractions, steps, mins, maxs, budget_minor, thr,
                                partial_limit, forced, search_deadline_mono, budget_steps,
                                proof_deadline_mono, _stats)
        if err == "expired":
            return result([], [{"code": "expired"}], expired=True)
        if err is not None:
            return result([], [{"code": "search_limit", "grid_minor": g}], search_limit=True)
        if _stats.get("partial_rejected"):
            reasons.append({"code": "partial_loss_max", "required": partial_limit, "grid_minor": g})
        if best is None:
            continue
        _, stakes, z = best
        pres, payouts, _ez = _engine_check(row, fractions, stakes, thr)
        if pres is None or payouts is None:
            reasons.append({"code": _ez if isinstance(_ez, str) else "allocation_mismatch", "grid_minor": g})
            continue
        v = _make_variant(row, accounts, fractions, stakes, thr, history, forced,
                          partial_limit, steps, g, payouts)
        if not v["orders"]:
            reasons.append({"code": "no_admissible_order", "grid_minor": g})
            continue
        variants.append(v)
    variants.sort(key=lambda v: _variant_key(v, account_ids))
    uniq, seen_stakes = [], set()
    for v in variants:
        t = tuple(v["stakes_minor"])
        if t not in seen_stakes:
            seen_stakes.add(t)
            uniq.append(v)
    if not uniq and not reasons:
        reasons.append({"code": "below_threshold", "required": thr,
                        "remaining": _best_roi_bp(fractions, bounds, budget_minor)})
    return result(uniq, reasons)


def _best_roi_bp(fractions, bounds, budget):
    """Len pre dôvod: teoretické ROI najlepšieho uskutočniteľného stropu (bez nároku)."""
    q = sum(Fraction(1, 1) / f for f in fractions)
    if q >= 1:
        return "0"
    return _frac_str((Fraction(1, 1) / q - 1) * 10000)


class _FixedError(Exception):
    def __init__(self, reasons):
        super().__init__(str(reasons))
        self.reasons = reasons


def _verify_fixed_internal(row, fractions, stakes, threshold_bp, accounts, bounds, history,
                           forced, partial_limit, budget_minor):
    n = len(stakes)
    reasons = []
    if n != len(fractions) or any(not isinstance(s, int) or isinstance(s, bool) or s <= 0 for s in stakes):
        raise _FixedError([{"code": "infeasible", "field": "stakes_minor"}])
    if budget_minor is not None and sum(stakes) > budget_minor:
        raise _FixedError([{"code": "infeasible", "field": "budget_minor",
                            "required": budget_minor, "remaining": sum(stakes)}])
    if bounds is not None:
        for i, s in enumerate(stakes):
            if s < bounds[i][0] or s > bounds[i][1] or s % bounds[i][2]:
                reasons.append({"code": "infeasible", "leg": i, "account": _account_id(accounts[i], i),
                                "field": "stake", "required": [bounds[i][0], bounds[i][1]],
                                "remaining": s})
        if reasons:
            raise _FixedError(reasons)
    total = sum(stakes)
    payouts = [(fractions[i].numerator * stakes[i]) // fractions[i].denominator for i in range(n)]
    z = min(payouts) - total
    if z < 1 or 10000 * z < threshold_bp * total:
        raise _FixedError([{"code": "below_threshold", "required": threshold_bp,
                            "remaining": _roi_str(z, total) if total else "0"}])
    pres, epayouts, _ez = _engine_check(row, fractions, stakes, threshold_bp)
    if pres is None or epayouts is None:
        code = "not_actionable" if _ez == "not_actionable" else "allocation_mismatch"
        raise _FixedError([{"code": code}])
    grids = [bounds[i][2] if bounds else 1 for i in range(n)]
    grid_minor = grids[0] if len(set(grids)) == 1 else 0
    v = _make_variant(row, accounts, fractions, stakes, threshold_bp, history, forced,
                      partial_limit, grids, grid_minor, epayouts)
    if not v["orders"]:
        raise _FixedError([{"code": "no_admissible_order", "required": forced}])
    v["valid"] = True
    v["threshold_bp"] = threshold_bp
    v["engine"] = {"payout_basis": pres.get("payout_basis"), "profit_eur": pres.get("profit_eur"),
                   "worst_payout": pres.get("worst_payout")}
    return v


def verify_fixed(row, stakes_minor, threshold_bp, *, accounts=None, history=None, order=None,
                 budget_minor=None, limits=None, prices=None):
    """Pevný finančný vektor (§7.4/§15.5): overí dané sumy bez re-optimalizácie.

    Ten istý tvar variantu ako allocate(); pri zlyhaní BetError
    (infeasible pre limity/prah/mismatch, not_actionable pre nepreukázanú bázu).
    ``prices`` (voliteľné) = finančné kurzy v poradí nôh (prijaté z dokladu,
    ostatné overené) — bez nich sa berú ceny z riadku.
    """
    from .redesign.bettracker_store import BetError

    def fail(code, reasons, msg):
        raise BetError(code, 422, msg, reasons=reasons)

    legs = _legs(row)
    n = len(legs)
    stakes = list(stakes_minor) if isinstance(stakes_minor, (list, tuple)) else []
    if not isinstance(threshold_bp, int) or isinstance(threshold_bp, bool):
        fail("infeasible", [{"code": "infeasible", "field": "threshold_bp"}], "Neplatný prah výnosu")
    thr = threshold_bp
    if prices is not None:
        if not isinstance(prices, (list, tuple)) or len(prices) != n:
            fail("infeasible", [{"code": "infeasible", "field": "prices"}], "Neplatné kurzy pevného vektora")
        fractions = _prices(row, prices)
    else:
        fractions = _prices(row)
    if n < 2 or any(f is None for f in fractions) or len(stakes) != n:
        fail("infeasible", [{"code": "infeasible", "field": "stakes_minor"}], "Neplatný pevný vektor")
    market, sport, settlement, klass = _meta(row)
    if settlement != "verified" or klass != "confirmed":
        fail("not_actionable", [{"code": "not_actionable", "field": "settlement/klass"}],
             "Podmienky nie sú overené")
    bounds, partial_limit = None, None
    if isinstance(limits, dict):
        _pl = limits.get("partial_loss_max_minor")
        partial_limit = _int(_pl if _pl is not None else limits.get("partial_loss_max"))
    if accounts is not None:
        bounds, reasons, pl = _account_bounds(accounts, fractions, n)
        if bounds is None:
            fail("infeasible", reasons, "Účet nie je prípustný pre danú nohu")
        for acc in accounts:
            v = _int(_rules(acc).get("min_roi_bp"))
            if v is not None:
                thr = max(thr, v)
        if partial_limit is None:
            partial_limit = pl
    forced = list(order) if isinstance(order, (list, tuple)) else None
    if order is not None and not _valid_order(order, n):
        fail("infeasible", [{"code": "invalid_order"}], "Neplatné poradie")
    try:
        return _verify_fixed_internal(row, fractions, stakes, thr, accounts, bounds, history,
                                      forced, partial_limit, budget_minor)
    except _FixedError as e:
        code = e.reasons[0].get("code") if e.reasons else "infeasible"
        msg = {"not_actionable": "Výplatný model nie je preukázaný",
               "allocation_mismatch": "Engine nepotvrdil pevný vektor",
               "below_threshold": "Pevný vektor nedosahuje prah",
               "no_admissible_order": "Poradie nie je prípustné"}.get(code, "Pevný vektor porušuje limit")
        fail("not_actionable" if code == "not_actionable" else "infeasible", e.reasons, msg)


# ---------------------------------------------------------------- expozícia (§8.1)
def _first(dics, keys):
    for d in dics:
        if isinstance(d, dict):
            for k in keys:
                v = d.get(k)
                if v is not None and not isinstance(v, bool):
                    return v
    return None


def _ticket_outcome(t, i):
    native = t.get("native")
    if isinstance(native, dict) and native.get("outcome"):
        return str(native["outcome"])
    if t.get("outcome"):
        return str(t["outcome"])
    return f"leg{i}"


def exposure(tickets, outcomes=None):
    """Scenáre po pokuse (§8.1): známe + neznáme vetvy, void, bez nového poradia.

    ``outcomes`` = voliteľný úplný zoznam koncových stavov; inak sa komplement
    jediného stavu (2-cestný trh) dopĺňa z tiketov.
    """
    if not isinstance(tickets, list):
        tickets = []
    ordered = sorted(enumerate(tickets),
                     key=lambda p: (p[1].get("ordinal") if isinstance(p[1], dict) and isinstance(p[1].get("ordinal"), int) else p[0]))
    realized = 0
    open_legs = []   # (outcome, open_stake, price_frac)
    unknowns = []    # (outcome, [contrib options per outcome? resolved later], stake_options)
    hold_total = 0
    for idx, t in ordered:
        if not isinstance(t, dict):
            continue
        hold_total += _int(t.get("hold_minor")) or 0
        pnl = _int(t.get("pnl"))
        if pnl is not None:
            realized += pnl
        submission = str(t.get("submission") or "")
        result = str(t.get("result") or "")
        _ACC = ("accepted", "external_accepted", "legacy_accepted")
        if result in ("won", "lost", "void", "refunded", "cancelled", "cash_out") and submission not in _ACC and _int(t.get("accepted_minor")) is None:
            continue
        attempts = t.get("attempts") if isinstance(t.get("attempts"), list) else []
        srcs = [t, t.get("unknown") if isinstance(t.get("unknown"), dict) else {},
                t.get("attempt") if isinstance(t.get("attempt"), dict) else {}, *attempts]
        if submission == "unknown":
            upper = _int(_first(srcs, ("upper_minor", "confirmed_upper_minor", "upper_bound_minor")))
            obs_stake = _int(_first(srcs, ("observed_minor", "attempted_minor", "declared_minor",
                                           "confirmed_minor", "planned_minor")))
            planned_price = _frac_price(_first(srcs, ("planned_odds", "declared_odds")))
            observed_price = _frac_price(_first(srcs, ("observed_odds",)))
            if planned_price is None and observed_price is None:
                obs_stake = max(obs_stake or 0, _int(_first(srcs, ("attempted_minor",))) or 0)
            unknowns.append((_ticket_outcome(t, idx), obs_stake, upper, planned_price, observed_price))
            continue
        accepted = _int(t.get("accepted_minor"))
        is_accepted = submission in _ACC or (submission == "external" and accepted is not None)
        if not is_accepted:
            continue
        stake_all = accepted if accepted is not None else _int(t.get("planned_minor"))
        if stake_all is None:
            continue
        open_stake = _int(t.get("open_minor"))
        pending = _int(t.get("pending_cost_minor")) or 0
        if open_stake is None:
            settled = _int(t.get("settled_cost_minor")) or 0
            open_stake = max(0, (stake_all or 0) - settled)
        else:
            # open_minor excludes decided parts; a verdict alone is not a payment.
            open_stake += pending
        if pnl is None and _int(t.get("settled_cost_minor")):
            realized -= _int(t.get("settled_cost_minor")) or 0
        if open_stake > 0:
            fr = _ticket_price_frac(t)
            if fr:
                open_legs.append((_ticket_outcome(t, idx), open_stake, fr))
    all_outcomes = [str(o) for o in outcomes] if outcomes else []
    for _idx, _t in ordered:
        if isinstance(_t, dict):
            _oc = _ticket_outcome(_t, _idx)
            if _oc not in all_outcomes:
                all_outcomes.append(_oc)
    if outcomes is None and len(all_outcomes) == 1 and (open_legs or unknowns):
        all_outcomes.append(_COMPLEMENT.get(all_outcomes[0]) or "__other__")
    outcomes = all_outcomes
    unbounded = any(u[2] is None for u in unknowns)
    best_unbounded = unbounded or any(u[3] is None and u[4] is None for u in unknowns)
    scenarios = []
    for oc in outcomes:
        gross = sum((fr.numerator * s) // fr.denominator for o, s, fr in open_legs if o == oc)
        base = realized + gross - sum(s for _, s, _ in open_legs)
        worst = best = base
        for uoc, obs_stake, upper, pfr, ofr in unknowns:
            opts = [0]
            prices = [p for p in (pfr, ofr) if p is not None]
            if upper is not None and not prices:
                opts.append(-max(upper, obs_stake or 0))
            elif upper is not None:
                for fr in prices:
                    for st in {obs_stake, upper} - {None}:
                        opts.append(((fr.numerator * st) // fr.denominator if uoc == oc else 0) - st)
            worst += min(opts)
            best += max(opts)
        scenarios.append({"outcome": oc, "worst_minor": None if unbounded else worst,
                          "best_minor": None if best_unbounded else best})
    if scenarios:
        _worsts = [s["worst_minor"] for s in scenarios if s["worst_minor"] is not None]
        _bests = [s["best_minor"] for s in scenarios if s["best_minor"] is not None]
        worst_minor = min(_worsts) if _worsts and not unbounded else None
        best_minor = max(_bests) if _bests and not best_unbounded else None
    else:
        worst_minor = best_minor = realized
    void_worst = None
    total_open = sum(s for _, s, _ in open_legs)
    if not unbounded:
        def _unk_worst_contrib(u, oc):
            uoc, obs_stake, upper, pfr, ofr = u
            opts = [0]
            prices = [p for p in (pfr, ofr) if p is not None]
            if upper is not None and not prices:
                opts.append(-max(upper, obs_stake or 0))
            elif upper is not None:
                for fr in prices:
                    for st in {obs_stake, upper} - {None}:
                        opts.append(((fr.numerator * st) // fr.denominator if uoc == oc else 0) - st)
            return min(opts)

        for k, (koc, ks, kfr) in enumerate(open_legs):
            for oc in outcomes:
                gross = sum((fr.numerator * s) // fr.denominator for o, s, fr in open_legs if o == oc)
                void_gross_k = (kfr.numerator * ks) // kfr.denominator if koc == oc else 0
                unk_w = sum(_unk_worst_contrib(u, oc) for u in unknowns)
                res = realized + gross - void_gross_k + ks - total_open + unk_w
                void_worst = res if void_worst is None else min(void_worst, res)
        for u_idx in range(len(unknowns)):
            for oc in outcomes:
                gross = sum((fr.numerator * s) // fr.denominator for o, s, fr in open_legs if o == oc)
                unk_w = sum(_unk_worst_contrib(u, oc) for j, u in enumerate(unknowns) if j != u_idx)
                res = realized + gross - total_open + unk_w
                void_worst = res if void_worst is None else min(void_worst, res)
    active = open_legs
    known_worst = None
    if active and outcomes:
        vals = []
        for oc in outcomes:
            gross = sum((fr.numerator * s) // fr.denominator for o, s, fr in active if o == oc)
            vals.append(realized + gross - total_open)
        known_worst = min(vals)
    return {
        "worst_minor": worst_minor, "best_minor": best_minor,
        "bounded": not unbounded, "unbounded": unbounded, "best_unbounded": best_unbounded,
        "note": ("Expozícia nie je ohraničená známymi údajmi" if unbounded else None),
        "scenarios": scenarios,
        "void_worst_minor": None if unbounded else (void_worst if void_worst is not None else realized),
        "void_loss_minor": None if unbounded else max(0, -(void_worst if void_worst is not None else realized)),
        "realized_minor": realized,
        "open_stake_minor": total_open,
        "hold_minor": hold_total,
        "known_worst_minor": known_worst,
        "incomplete_worst_minor": known_worst,
    }
