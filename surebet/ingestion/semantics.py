"""Význam trhu (`contract.Semantics`) -> kľúč trhu scannera (`surebet/markets.py`).

Jediné miesto, kde sa rozhoduje, ktoré trhy arbitráž porovnáva. Pravidlo existuje len pre kombinácie,
pri ktorých je zhodné vyhodnotenie u všetkých zdrojov overené; všetko ostatné vráti dôvod a trh ostane
len v zbernej vrstve. Adaptér stávkovky tu nič nemení – opíše význam a kľúč vznikne tu.

Pozor na preťažený kľúč `h2h`: futbal = 1X2 po 90 min, hokej/basketbal = víťaz vrátane predĺženia
(dvojcestný), tenis = víťaz zápasu. Trojcestný výsledok v riadnom čase mimo futbalu je `h2h_regtime`.
"""
from __future__ import annotations

from ..markets import ah_key, half_line, points_key, totals_key
from .contract import (BTTS, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MATCH, NOT_APPLICABLE, OVERTIME, REGULATION,
                       TOTALS, WINNER, Semantics)

# (rodina, počet výsledkov, obdobie, rozsah, jednotka) -> kľúč alebo predpona kľúča s čiarou
_SOCCER = {
    (WINNER, 3, MATCH, REGULATION, None): "h2h",
    (WINNER, 3, "half1", REGULATION, None): "1h_h2h",
    (DOUBLE_CHANCE, 3, MATCH, REGULATION, None): "dc",
    (DRAW_NO_BET, 2, MATCH, REGULATION, None): "dnb",
    (BTTS, 2, MATCH, REGULATION, None): "btts",
    (TOTALS, 2, MATCH, REGULATION, "goals"): "totals",
    (TOTALS, 2, "half1", REGULATION, "goals"): "1h_totals",
    (HANDICAP, 2, MATCH, REGULATION, "goals"): "ah",
}
_ICEHOCKEY = {
    (WINNER, 3, MATCH, REGULATION, None): "h2h_regtime",
    (WINNER, 2, MATCH, OVERTIME, None): "h2h",
    (DOUBLE_CHANCE, 3, MATCH, REGULATION, None): "dc",
    (TOTALS, 2, MATCH, OVERTIME, "goals"): "totals",
    (TOTALS, 2, MATCH, REGULATION, "goals"): "rt_totals",
    (HANDICAP, 2, MATCH, OVERTIME, "goals"): "ah",
    (HANDICAP, 2, MATCH, REGULATION, "goals"): "rt_ah",
}
_REGTIME_3WAY = {
    (WINNER, 3, MATCH, REGULATION, None): "h2h_regtime",
    (WINNER, 2, MATCH, OVERTIME, None): "h2h",
}
_TWO_WAY = {(WINNER, 2, MATCH, NOT_APPLICABLE, None): "h2h"}
_SETS = {**_TWO_WAY, (WINNER, 2, "set1", NOT_APPLICABLE, None): "set1_h2h"}
RULES: dict[str, dict[tuple, str]] = {
    "soccer": _SOCCER,
    "icehockey": _ICEHOCKEY,
    "basketball": _REGTIME_3WAY,
    "handball": {(WINNER, 3, MATCH, REGULATION, None): "h2h_regtime"},
    "tennis": _SETS,
    "tabletennis": _TWO_WAY,
    "esports": _TWO_WAY,
    "volleyball": {
        **_SETS,
        (TOTALS, 2, MATCH, NOT_APPLICABLE, "sets"): "sets_totals",
        (HANDICAP, 2, MATCH, NOT_APPLICABLE, "sets"): "sets_ah",
        (TOTALS, 2, MATCH, NOT_APPLICABLE, "points"): "pts_totals",
    },
}
TEAM_TOTALS = {"soccer"}          # home_totals_/away_totals_ pozná scanner len pri futbale


def engine_market(sport: str | None, sem: Semantics) -> tuple[str | None, str | None]:
    """-> (kľúč scannera, None) alebo (None, dôvod, prečo arbitráž tento trh nepočíta)."""
    rules = RULES.get(sport or "")
    if rules is None:
        return None, f"šport {sport!r} nemá pravidlá trhov"
    base = rules.get((sem.family, sem.way, sem.period, sem.scope, sem.unit))
    if base is None:
        return None, (f"{sport}: {sem.family}/{sem.way} {sem.period} {sem.scope}"
                      f"{' ' + sem.unit if sem.unit else ''} scanner neporovnáva")
    if sem.family not in (TOTALS, HANDICAP):
        return base, None
    if sem.side is not None and (sport not in TEAM_TOTALS or base != "totals"):
        return None, f"{sport}: {base} jedného tímu scanner neporovnáva"
    if base == "pts_totals":
        key = points_key(sem.line)
    elif half_line(sem.line) is None:
        key = None
    elif base.endswith("totals"):
        key = base[:-len("totals")] + totals_key(sem.line)
    else:
        key = base[:-len("ah")] + ah_key(sem.line)
    if key is None:
        return None, f"čiara {sem.line!r} nie je polová v povolenom rozsahu (push/refund)"
    return (f"{sem.side}_{key}" if sem.side else key), None
