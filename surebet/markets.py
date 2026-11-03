"""Spoločné kľúče trhov, aby sa rovnaký trh z rôznych zdrojov dal porovnať.

  h2h            víťaz / 1X2 (celý zápas; pri futbale 90 min)
  h2h_regtime    1X2 v riadnom čase (basketbal, hokej…)
  totals_2.5     počet gólov over/under na čiare 2.5          výsledky: over / under
  ah_-1.5        handicap domácich -1.5 (hostia +1.5)         výsledky: home / away
  dc             dvojitá šanca (len krížovo s 1X2)             výsledky: 1X / X2 / 12
  btts           oba tímy dajú gól (celý zápas)               výsledky: yes / no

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


def ah_key(home_line) -> str | None:
    x = half_line(home_line)
    return f"ah_{fmt(x)}" if x is not None else None


def swapped_key(key: str) -> str:
    """Kľúč trhu po prehodení domácich a hostí (mení sa znamienko handicapu)."""
    if key.startswith("ah_"):
        return f"ah_{fmt(-float(key[3:]))}"
    return key
