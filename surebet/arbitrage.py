"""Výpočet arbitráže (surebetov).

Princíp: pre každý výsledok vezmeme najlepší kurz naprieč stávkovkami.
Ak súčet 1/kurz < 1, existuje surebet.
    zisk  = 1 / súčet - 1
    vklad = celkový_vklad * (1/kurz) / súčet
Tým pádom je výplata rovnaká nech skončí zápas akokoľvek.
"""
from __future__ import annotations

from .models import Event, Leg, Quote, Surebet

# Ktoré výsledky musí trh mať, aby pokrýval všetky možnosti
TWO_WAY_TOTALS = ("over", "under")


def required_outcomes(market: str, outcomes: dict[str, list[Quote]]) -> tuple[str, ...] | None:
    if market == "h2h_regtime":   # 1X2 v riadnom čase (hokej, basketbal…)
        return ("home", "draw", "away")
    if market == "h2h":
        # Ak niekto ponúka remízu, je to 3-cestný trh (1X2) a remíza je povinná
        return ("home", "draw", "away") if "draw" in outcomes else ("home", "away")
    if market.startswith("totals_"):
        return TWO_WAY_TOTALS
    if market.startswith("ah_"):
        return ("home", "away")
    return None  # neznámy trh -> preskočiť


def best_quote(quotes: list[Quote]) -> Quote:
    return max(quotes, key=lambda q: q.price)


def calc_stakes(prices: list[float], total_stake: float) -> tuple[float, list[float]]:
    """Vráti (zisk v %, vklady). Funguje pre 2 aj 3 výsledky."""
    inv_sum = sum(1 / p for p in prices)
    profit_pct = (1 / inv_sum - 1) * 100
    stakes = [round(total_stake * (1 / p) / inv_sum, 2) for p in prices]
    return profit_pct, stakes


def find_surebets(
    events: list[Event],
    total_stake: float = 100.0,
    min_profit: float = 1.0,
    max_profit: float = 30.0,
) -> list[Surebet]:
    found: list[Surebet] = []
    for ev in events:
        for market, outcomes in ev.markets.items():
            needed = required_outcomes(market, outcomes)
            if not needed or any(o not in outcomes or not outcomes[o] for o in needed):
                continue

            best = {o: best_quote(outcomes[o]) for o in needed}

            # Všetky nohy u jednej stávkovky = takmer určite chyba v dátach
            if len({q.bookmaker for q in best.values()}) < 2:
                continue

            profit, stakes = calc_stakes([best[o].price for o in needed], total_stake)
            if not (min_profit <= profit <= max_profit):
                continue

            legs = [
                Leg(o, best[o].bookmaker, best[o].price, s, best[o].link)
                for o, s in zip(needed, stakes)
            ]
            found.append(Surebet(ev, market, round(profit, 2), total_stake, legs))

    found.sort(key=lambda s: s.profit_pct, reverse=True)
    return found
