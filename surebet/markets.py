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

Všeobecný tvar (kľúče z `ingestion/semantics.engine_market`):  [strana_][obdobie_ | rt_ | sets_][jednotka_]trh
  strana    home_ / away_                    totals jedného tímu/hráča
  obdobie   1h_ 2h_ (polčasy), q1_–q4_ (štvrtiny), p1_–p3_ (tretiny), set1_–set7_, map1_–map5_
            – úsek je vždy bez predĺženia; rt_ = celý zápas v riadnom čase (šport s predĺžením)
  jednotka  pts_ (body), games_ (gemy); sets_ = sety celého zápasu; bez jednotky = góly
  trh       h2h, dc, dnb, btts, totals_<čiara>, ah_<čiara domácich>, eh_<čiara domácich> (európsky
            trojcestný handicap: domáci / remíza / hostia po pripočítaní čiary)
Príklady: 2h_totals_1.5, q3_pts_totals_44.5, rt_pts_ah_-5.5, home_1h_totals_0.5, games_ah_-3.5, eh_-1.0.

Čiary .5 sa počítajú po kľúčoch (žiadny výsledok sa nevracia). Celé (2.0) a štvrtinové (2.25)
čiary môžu vrátiť vklad celý alebo z polovice; tie arbitráž páruje len cez čiary (`arbitrage._line_pairs`)
a ráta iba stavy, v ktorých noha vyhrá CELÁ – výnos je preto dolná hranica pri každom spôsobe vyhodnotenia.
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
    family: str = ""             # h2h / totals / ah / eh / dc / dnb / btts / cross_home… ; neznámy = celý kľúč
    way: int = 2                 # počet výsledkov trhu (2 alebo 3); 0 = neznámy trh
    period: str = "match"        # match / regtime / sets / half1-2 / quarter1-4 / period1-3 / set1-7 / map1-5
    unit: str = ""               # "" = góly (sety kóduje perioda "sets"); pts = body; games = gemy
    side: str = ""               # home / away pri totals jedného tímu
    line: float | None = None    # totals: kladná čiara; ah/eh: čiara domácich so znamienkom


_PERIOD_PRE = {"half1": "1h_", "half2": "2h_", "regtime": "rt_", "sets": "sets_",
               **{f"quarter{i}": f"q{i}_" for i in range(1, 5)},
               **{f"period{i}": f"p{i}_" for i in range(1, 4)},
               **{f"set{i}": f"set{i}_" for i in range(1, 8)},
               **{f"map{i}": f"map{i}_" for i in range(1, 6)}}
_PRE_PERIOD = {v: k for k, v in _PERIOD_PRE.items()}
_UNIT_PRE = {"pts": "pts_", "games": "games_"}
_HEAD = re.compile(r"(home_|away_)?(1h_|2h_|rt_|sets_|q[1-4]_|p[1-3]_|set[1-7]_|map[1-5]_)?(pts_|games_)?")
_LINE_RE = re.compile(r"(totals|ah|eh)_([+-]?[0-9]+(?:\.[0-9]+)?)\Z")
_COMBINED = ("cross_", "crossot_", "dnb_")     # kombinované trhy: nohy v dvoch trhoch (leg_market)


def line_text(x: float, signed: bool = False) -> str:
    """Čiara v kľúči: polové a celé ako doteraz (2.5, 2.0, +1.5, 0.0), štvrtinové na dve desatiny (2.25)."""
    if signed and not x:
        return "0.0"
    x = float(x)                                      # int.is_integer() až od Pythonu 3.12
    return f"{x:{'+' if signed else ''}.{1 if (2 * x).is_integer() else 2}f}"


def is_half(line: float | None) -> bool:
    """Čiara x.5: stávka nikdy nekončí vrátením vkladu."""
    return line is not None and (2 * line) % 2 == 1


def prefix(mk: MarketKey) -> str:
    return (f"{mk.side}_" if mk.side else "") + _PERIOD_PRE.get(mk.period, "") + _UNIT_PRE.get(mk.unit, "")


def parse(key: str) -> MarketKey:
    """Kľúč trhu -> typové polia. Neznámy tvar -> family=key, way=0 (neznámy trh)."""
    head = _HEAD.match(key)
    side, pre, unit = (g[:-1] if g else "" for g in head.groups())
    period = _PRE_PERIOD[pre + "_"] if pre else "match"
    rest = key[head.end():]
    if rest == "h2h_regtime" and not head.end():
        return MarketKey("h2h", 3, "regtime")
    if rest in ("h2h", "dc", "dnb", "btts") and not (side or unit) and \
            (pre not in ("rt", "sets") or rest == "btts" and pre == "rt"):
        return MarketKey(rest, 3 if rest in ("h2h", "dc") else 2, period)
    m = _LINE_RE.match(rest)
    if m:
        fam, x = m.group(1), float(m.group(2))
        return MarketKey(fam, 3 if fam == "eh" else 2, period, unit, side, abs(x) if fam == "totals" else x)
    if rest.startswith(_COMBINED) and not head.end():
        return MarketKey(key, 2)      # kombinovaný trh: family nesie celý kľúč (cross_home, dnb_home…)
    return MarketKey(key, 0)          # neznámy trh: family=key, way=0


def format(mk: MarketKey) -> str:
    """Typové polia -> kľúč. format(parse(k)) == k pre každý kľúč, ktorý scanner vydáva."""
    if mk.family == "h2h":
        return "h2h_regtime" if mk.period == "regtime" else prefix(mk) + "h2h"
    if mk.family in ("dc", "dnb", "btts"):
        return prefix(mk) + mk.family
    if mk.family == "totals":
        return f"{prefix(mk)}totals_{line_text(abs(mk.line or 0))}"
    if mk.family in ("ah", "eh"):
        return f"{prefix(mk)}{mk.family}_{line_text(mk.line or 0, True)}"
    return mk.family            # kombinované a neznáme trhy: family nesie celý kľúč


def leg_key(market: str, outcome: str) -> str:
    """Pár čiar `horná~dolná` (over/home v prvom kľúči, under/away v druhom) -> kľúč jednej nohy."""
    if "~" not in market:
        return market
    upper, lower = market.split("~", 1)
    return upper if outcome in ("over", "home") else lower


def swapped_key(key: str) -> str:
    """Kľúč trhu po prehodení domácich a hostí (home_ <-> away_, znamienko handicapu)."""
    mk = parse(key)
    if mk.way == 0:
        return key
    if mk.side:
        mk = replace(mk, side="away" if mk.side == "home" else "home")
    if mk.family in ("ah", "eh"):
        mk = replace(mk, line=-(mk.line or 0))
    return format(mk)


def side_free(key: str) -> bool:
    """Trh, na ktorom NEzáleží na poradí strán (WP1.1: hypotéza s nejasnou orientáciou
    smie rátať len tieto). totals/btts áno (pts_ je totals s unit=pts, sets_totals sú sety);
    h2h, ah_, dc, dnb, home_/away_ (góly jedného tímu) nie; cross_ sa viaže na strany. Pár čiar `a~b` podľa nôh."""
    mks = [parse(k) for k in key.split("~")]
    return all(mk.way != 0 and not mk.side and mk.family in ("totals", "btts") for mk in mks)
