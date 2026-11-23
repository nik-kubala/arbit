"""Spoločné kľúče trhov, aby sa rovnaký trh z rôznych zdrojov dal porovnať.

  h2h            víťaz / 1X2 (celý zápas; pri futbale 90 min)
  h2h_regtime    1X2 v riadnom čase (basketbal, hokej…)
  totals_2.5     počet gólov over/under na čiare 2.5          výsledky: over / under
  ah_-1.5        handicap domácich -1.5 (hostia +1.5)         výsledky: home / away
  dc             dvojitá šanca (len krížovo s 1X2)             výsledky: 1X / X2 / 12
  btts           oba tímy dajú gól (celý zápas)               výsledky: yes / no
  1h_h2h         futbal: výsledok 1. polčasu (1 / X / 2)       výsledky: home / draw / away
  dnb            futbal: stávka bez remízy (pri remíze sa vráti) – počíta sa len krížovo s dvojitou šancou
  rt_…           hokej v RIADNOM ČASE (60 min): rt_totals_5.5, rt_ah_-1.5 – bez predĺženia a nájazdov
                 (hokejové totals_/ah_/h2h bez predpony = "do rozhodnutia", vrátane predĺženia)
  home_totals_1.5 / away_totals_1.5   góly len DOMÁCICH / len HOSTÍ (celý zápas, futbal)   výsledky: over / under
  set1_h2h       tenis a volejbal: víťaz 1. setu (home / away)
  sets_…         volejbal na SETY: sets_totals_3.5 (počet setov), sets_ah_-1.5 (handicap setov)
  pts_totals_141.5   volejbal: počet BODOV v celom zápase (over / under)

Povolené sú len čiary končiace na .5. Pri celých (2.0) a štvrtinových (2.25) čiarach
sa stávka môže vrátiť celá alebo z polovice a stávkovky to riešia rôzne
(ázijský vs. európsky handicap) – výpočet arbitráže by tam nebol spoľahlivý.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace

MAX_LINE = 10


def half_line(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if abs(x) > MAX_LINE or abs((abs(x) % 1) - 0.5) > 1e-6:
        return None
    return x


def fmt(x: float) -> str:
    return f"{x:+.1f}" if x else "0.0"


def totals_key(line) -> str | None:
    x = half_line(line)
    return f"totals_{abs(x):.1f}" if x is not None else None


def points_key(line) -> str | None:
    """Počet bodov v zápase (volejbal): čiara končiaca na .5, bežne 120–230 – mimo limitu MAX_LINE pre góly a sety."""
    try:
        x = float(line)
    except (TypeError, ValueError):
        return None
    if not 50 < x < 400 or abs((x % 1) - 0.5) > 1e-6:
        return None
    return f"pts_totals_{x:.1f}"


def ah_key(home_line) -> str | None:
    x = half_line(home_line)
    return f"ah_{fmt(x)}" if x is not None else None


PREFIXES = ("1h_", "rt_", "sets_", "home_", "away_", "set1_", "pts_")


def split_prefix(key: str) -> tuple[str, str]:
    """('rt_', 'ah_-1.5') z 'rt_ah_-1.5' – predpona obdobia/jednotky a základný trh."""
    for p in PREFIXES:
        if key.startswith(p):
            return p, key[len(p):]
    return "", key


def swapped_key(key: str) -> str:
    """Kľúč trhu po prehodení domácich a hostí (mení sa znamienko handicapu)."""
    if key.startswith("home_"):           # góly domácich <-> hostí (home_totals_1.5 <-> away_totals_1.5)
        return "away_" + key[5:]
    if key.startswith("away_"):
        return "home_" + key[5:]
    pre, base = split_prefix(key)
    if base.startswith("ah_"):
        return f"{pre}ah_{fmt(-float(base[3:]))}"
    return key


# --- WP3.2: typový kľúč trhu + jediný textový kodek -------------------------------------------
# String pod Event.markets sa nemení (uložený stav, sent.json, história); MarketKey je jeho
# typová podoba a parse/format sú jediné miesto, ktoré kľúč rozoberá a zostavuje.
#
# Rozsah (riadny čas vs. vrátane predĺženia) NIE je v texte kľúča jednoznačne zakódovaný:
# h2h/totals_/ah_ bez predpony znamenajú u futbalu 90 min a u hokeja „do rozhodnutia“ (K5);
# plný význam drží cesta Semantics -> engine_market, preto scope tu nevedieme.
# Way je súčasť identity: požadované výsledky h2h ostávajú podmienené remízou
# (arbitrage.required_outcomes), lebo dvojcestný víťaz nie je v kľúči od 1X2 odlíšený.
@dataclass(frozen=True, slots=True)
class MarketKey:
    family: str = ""             # h2h / totals / ah / dc / dnb / btts / cross_home… ; neznámy = celý kľúč
    way: int = 2                 # počet výsledkov trhu (2 alebo 3); 0 = neznámy trh
    period: str = "match"        # match / half1 / set1 / regtime / sets
    unit: str = ""               # "" = góly (sety kóduje perioda "sets"); pts = body volejbalu
    side: str = ""               # home / away pri góloch jedného tímu
    line: float | None = None    # totals: kladná čiara; ah: čiara domácich so znamienkom


_PERIOD = {"1h_": "half1", "rt_": "regtime", "sets_": "sets", "set1_": "set1"}
_TOTALS_RE = re.compile(r"totals_([0-9]+(?:\.[0-9]+)?)\Z")
_AH_RE = re.compile(r"ah_([+-]?[0-9]+(?:\.[0-9]+)?)\Z")
_COMBINED = ("cross_", "crossot_", "dnb_")     # kombinované trhy: nohy v dvoch trhoch (leg_market)


def parse(key: str) -> MarketKey:
    """Kľúč trhu -> typové polia. Neznámy tvar -> family=key, way=0 (neznámy trh)."""
    period, unit, side = "match", "", ""
    for pre in PREFIXES:
        if key.startswith(pre):
            key = key[len(pre):]
            if pre in ("home_", "away_"):
                side = pre[:-1]
            elif pre == "pts_":
                unit = "pts"
            else:
                period = _PERIOD[pre]
            break
    if key == "h2h":
        return MarketKey("h2h", 3, period)
    if key == "h2h_regtime":
        return MarketKey("h2h", 3, "regtime")
    if key == "dc":
        return MarketKey("dc", 3)
    if key in ("dnb", "btts"):
        return MarketKey(key, 2)
    m = _TOTALS_RE.match(key)
    if m:
        return MarketKey("totals", 2, period, unit=unit, side=side, line=abs(float(m.group(1))))
    m = _AH_RE.match(key)
    if m:
        return MarketKey("ah", 2, period, unit=unit, side=side, line=float(m.group(1)))
    if key.startswith(_COMBINED):
        return MarketKey(key, 2)      # kombinovaný trh: family nesie celý kľúč (cross_home, dnb_home…)
    return MarketKey(key, 0)          # neznámy trh: family=key, way=0


def format(mk: MarketKey) -> str:
    """Typové polia -> kľúč. format(parse(k)) == k pre každý kľúč, ktorý scanner dnes vydáva."""
    if mk.family == "h2h":
        return {"match": "h2h", "regtime": "h2h_regtime", "half1": "1h_h2h", "set1": "set1_h2h"}[mk.period]
    if mk.family in ("dc", "dnb", "btts"):
        return mk.family
    if mk.side:
        pre = f"{mk.side}_"
    elif mk.unit == "pts":
        pre = "pts_"
    else:
        pre = {"half1": "1h_", "regtime": "rt_", "sets": "sets_"}.get(mk.period, "")
    if mk.family == "totals":
        return f"{pre}totals_{abs(mk.line or 0):.1f}"
    if mk.family == "ah":
        return f"{pre}ah_{fmt(mk.line or 0)}"
    return mk.family            # kombinované a neznáme trhy: family nesie celý kľúč


def swapped_key(key: str) -> str:
    """Kľúč trhu po prehodení domácich a hostí (home_ <-> away_, znamienko handicapu)."""
    mk = parse(key)
    if mk.way == 0:
        return key
    if mk.side:
        return format(replace(mk, side="away" if mk.side == "home" else "home"))
    if mk.family == "ah":
        return format(replace(mk, line=-(mk.line or 0)))
    return key


def side_free(key: str) -> bool:
    """Trh, na ktorom NEzáleží na poradí strán (WP1.1: hypotéza s nejasnou orientáciou
    smie rátať len tieto). totals/btts áno (pts_ je totals s unit=pts, sets_totals sú sety);
    h2h, ah_, dc, dnb, home_/away_ (góly jedného tímu) nie; cross_ sa viaže na strany."""
    mk = parse(key)
    return mk.way != 0 and not mk.side and mk.family in ("totals", "btts")
