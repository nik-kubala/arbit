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
