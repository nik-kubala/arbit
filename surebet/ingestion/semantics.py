"""Význam trhu (`contract.Semantics`) -> kľúč trhu scannera (`surebet/markets.py`).

Jediné miesto, kde sa rozhoduje, ktoré trhy arbitráž porovnáva. Kľúč sa skladá zo VŠETKÝCH polí
významu (obdobie, rozsah, jednotka, strana, čiara), takže dva trhy dostanú rovnaký kľúč len pri úplnej
zhode významu. Pravidlá športu (SPORTS) určujú, ktoré kombinácie scanner vie správne vyhodnotiť;
všetko ostatné vráti dôvod a trh ostane len v zbernej vrstve. Adaptér stávkovky tu nič nemení –
opíše význam (a doloží ho) a kľúč vznikne tu.

Pozor na preťažený kľúč `h2h`: futbal = 1X2 po 90 min, hokej/basketbal/hádzaná = víťaz vrátane predĺženia
(dvojcestný), tenis = víťaz zápasu. Trojcestný výsledok v riadnom čase mimo futbalu je `h2h_regtime`.
Úsek zápasu (polčas, štvrtina, tretina) je vždy bez predĺženia – rozsah iný ako riadny čas sa odmietne.
Dvojitá šanca a stávka bez remízy sú vždy výsledok v riadnom čase (úseku): `dc`, `dnb`, `p1_dnb`, `1h_dc`.
Intervalové trhy (`range` počet, `margin` rozdiel) s predĺžením len v basketbale – v hokeji a hádzanej
rozhodujú nájazdy/sedemmetrové hody, ktoré stávkovky do počtu gólov rátajú rôzne.
Kombinovaný výsledkový trh (`x:h2h&totals_2.5`) má kľúč z kľúčov častí; každá časť musí byť sama
porovnateľná, 1X2 trojcestné (úsek s remízou) a totals s polovou čiarou – súčin výsledkov je potom rozklad.
"""
from __future__ import annotations

import math
from typing import NamedTuple

from ..markets import MarketKey, combo_parts, format, is_half
from .contract import (BTTS, COMBO, DOUBLE_CHANCE, DRAW_NO_BET, HANDICAP, MARGIN, MATCH, NOT_APPLICABLE, ODD_EVEN,
                       OVERTIME, RANGE, REGULATION, TOTALS, WINNER, Semantics)


class Sport(NamedTuple):
    periods: frozenset[str]      # obdobia, ktoré scanner pri športe porovnáva (MATCH vždy)
    units: frozenset[str]        # jednotky totals/handicapu
    overtime: bool               # zápas môže mať predĺženie: kľúč bez predpony = vrátane, rt_ = riadny čas
    draw: bool                   # úsek v riadnom čase môže skončiť remízou (1X2, európsky handicap)


def _sport(periods: str, units: str, overtime: bool = False, draw: bool = False) -> Sport:
    return Sport(frozenset((MATCH, *periods.split())), frozenset(units.split()), overtime, draw)


_HALVES = "half1 half2"
SPORTS: dict[str, Sport] = {
    "soccer": _sport(_HALVES, "goals corners", draw=True),
    "icehockey": _sport("period1 period2 period3", "goals", overtime=True, draw=True),
    "basketball": _sport(f"{_HALVES} quarter1 quarter2 quarter3 quarter4", "points", overtime=True, draw=True),
    "handball": _sport(_HALVES, "goals", overtime=True, draw=True),
    "tennis": _sport("set1 set2 set3 set4 set5", "sets games"),
    "tabletennis": _sport("set1 set2 set3 set4 set5 set6 set7", "sets points"),
    "volleyball": _sport("set1 set2 set3 set4 set5", "sets points"),
    "esports": _sport("map1 map2 map3 map4 map5", "maps"),
}
# Dvojitá šanca a stávka bez remízy sa nepárujú samé (DNB pri remíze vráti vklad, dvojtipy sa prekrývajú) –
# len krížovo v arbitrage (CROSS_OT, DNB_CROSS, pokrytie osi rozdielu), kľúč majú v každom športe s remízou.
BTTS_SPORTS = {"soccer", "icehockey"}
OT_INTERVAL = {"basketball"}         # intervaly vrátane predĺženia: predĺženie len pridá bežné body
_UNIT = {"goals": "", "points": "pts", "games": "games", "sets": "", "maps": "maps", "corners": "corners"}
_LINE_LIMIT = {"goals": 100, "points": 400, "games": 80, "sets": 7, "maps": 7, "corners": 40}
_FAMILY = {WINNER: "h2h", DOUBLE_CHANCE: "dc", DRAW_NO_BET: "dnb", BTTS: "btts", TOTALS: "totals",
           RANGE: "range", MARGIN: "margin", ODD_EVEN: "oddeven"}


def engine_market(sport: str | None, sem: Semantics) -> tuple[str | None, str | None]:
    """-> (kľúč scannera, None) alebo (None, dôvod, prečo arbitráž tento trh nepočíta)."""
    sp = SPORTS.get(sport or "")
    if sp is None:
        return None, f"šport {sport!r} nemá pravidlá trhov"
    if sem.family == COMBO:
        return _combo(sport, sem)
    no = None, (f"{sport}: {sem.family}/{sem.way} {sem.period} {sem.scope}"
                f"{' ' + sem.unit if sem.unit else ''} scanner neporovnáva")
    if sem.period not in sp.periods:
        return no
    lined = sem.family in (TOTALS, HANDICAP)
    interval = sem.family in (RANGE, MARGIN)
    counted = lined or interval or sem.family == ODD_EVEN
    if (sem.side and sem.family not in (TOTALS, RANGE, ODD_EVEN)) or (not lined and sem.line is not None) or \
            (not counted and sem.unit):
        return no                                    # strana len pri počtoch, čiara len pri čiarových trhoch
    if not sp.draw:                                  # setové športy a esporty: bez remízy aj predĺženia
        if sem.scope != NOT_APPLICABLE:
            return no
    elif sem.scope != REGULATION and not (sp.overtime and sem.period == MATCH and sem.scope == OVERTIME):
        return no
    level = sp.draw and sem.scope == REGULATION      # úsek môže skončiť nerozhodne
    rt = sp.overtime and level and sem.period == MATCH
    fam, way = sem.family, sem.way
    if fam == WINNER:
        if way != (3 if level else 2):
            return no
    elif fam in (DOUBLE_CHANCE, DRAW_NO_BET):
        if not level:
            return no
        rt = False                                   # dc/dnb sú vždy riadny čas, kľúč bez predpony
    elif interval:
        if sem.unit not in sp.units or sem.unit in ("sets", "maps") or (not level and sp.draw and sport not in OT_INTERVAL):
            return no                                # sety/mapy = presný výsledok (2-rozmerný), nájazdy hokej/hádzaná
    elif fam == BTTS:
        if sport not in BTTS_SPORTS:
            return no
    elif fam == ODD_EVEN:
        if way != 2 or sem.unit not in sp.units or (sem.unit in ("sets", "maps") and (sem.period != MATCH or sem.side)):
            return no
    elif fam in (TOTALS, HANDICAP):
        if sem.unit not in sp.units or (sem.unit in ("sets", "maps") and (sem.period != MATCH or sem.side)):
            return no
        if way == 3 and not level:                   # európsky handicap len tam, kde môže byť remíza
            return no
        x = None if sem.line is None else float(sem.line)    # int.is_integer() až od Pythonu 3.12
        if (x is None or not math.isfinite(x) or not (4 * x).is_integer() or abs(x) > _LINE_LIMIT[sem.unit]
                or (fam == TOTALS and x <= 0) or (way == 3 and not x.is_integer())):
            return None, f"čiara {x!r} nie je platná čiara {sem.unit} (násobok 0.25 v povolenom rozsahu)"
    else:
        return no
    family = ("eh" if way == 3 else "ah") if fam == HANDICAP else _FAMILY[fam]
    period = "regtime" if rt else "sets" if sem.unit == "sets" else sem.period
    key = format(MarketKey(family, way, period, _UNIT.get(sem.unit or "", ""), sem.side or "",
                           sem.line if lined else None))
    return key, None


def _combo(sport: str, sem: Semantics) -> tuple[str | None, str | None]:
    if any(p.scope == OVERTIME for p in sem.parts) or len({p.scope for p in sem.parts}) > 1:
        return None, f"{sport}: combo podporuje len jednotný riadny čas (nie overtime)"
    keys = []
    for p in sem.parts:
        key, why = engine_market(sport, p)
        if key is None:
            return None, f"combo: {why}"
        if (p.family == WINNER and p.way != 3) or (p.family == TOTALS and not is_half(p.line)):
            return None, f"{sport}: combo potrebuje 1X2 s remízou a polovú čiaru (časť {key})"
        keys.append(key)
    key = "x:" + "&".join(keys)
    return (key, None) if combo_parts(key) else (None, f"{sport}: combo {key} scanner neporovnáva")
