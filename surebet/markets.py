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
            trojcestný handicap: domáci / remíza / hostia po pripočítaní čiary), range / margin (intervaly:
            výsledok je „od:do“ počtu, resp. rozdielu domáci − hostia, napr. „2:3“, „5:“, „:-3“, „0:0“)
Príklady: 2h_totals_1.5, q3_pts_totals_44.5, rt_pts_ah_-5.5, home_1h_totals_0.5, games_ah_-3.5, eh_-1.0,
          range (presný počet / rozpätie gólov), rt_margin (víťazný rozdiel v riadnom čase), pts_margin.
Kombinácie: x:<časť>&<časť> – súčin výsledkov 1X2 s remízou, polových súčtov a BTTS (x:h2h&totals_2.5,
  x:1h_h2h&h2h = polčas/zápas, x:totals_2.5&btts); výsledok „home+over“, „draw+away“ atď. v poradí častí.

Čiary .5 sa počítajú po kľúčoch (žiadny výsledok sa nevracia). Celé (2.0) a štvrtinové (2.25)
čiary môžu vrátiť vklad celý alebo z polovice; tie arbitráž páruje len cez čiary (`arbitrage._line_pairs`)
a ráta iba stavy, v ktorých noha vyhrá CELÁ – výnos je preto dolná hranica pri každom spôsobe vyhodnotenia.
"""
from __future__ import annotations

import functools
import itertools
import math
import re
from dataclasses import dataclass, replace

MAX_LINE = 10


def half_line(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(x) or abs(x) > MAX_LINE or abs((abs(x) % 1) - 0.5) > 1e-6:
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
    except (TypeError, ValueError, OverflowError):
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
    family: str = ""             # h2h / totals / ah / eh / dc / dnb / btts / oddeven / range / margin / cross_home… ; neznámy = celý kľúč
    way: int = 2                 # počet výsledkov trhu (2 alebo 3; 1 = intervalový trh); 0 = neznámy trh
    period: str = "match"        # match / regtime / sets / half1-2 / quarter1-4 / period1-3 / set1-7 / map1-5
    unit: str = ""               # "" = góly (sety kóduje perioda "sets"); pts = body; games = gemy; maps = mapy; corners = rohy
    side: str = ""               # home / away pri totals/range/oddeven jedného tímu
    line: float | None = None    # totals: kladná čiara; ah/eh: čiara domácich so znamienkom


_PERIOD_PRE = {"half1": "1h_", "half2": "2h_", "regtime": "rt_", "sets": "sets_",
               **{f"quarter{i}": f"q{i}_" for i in range(1, 5)},
               **{f"period{i}": f"p{i}_" for i in range(1, 4)},
               **{f"set{i}": f"set{i}_" for i in range(1, 8)},
               **{f"map{i}": f"map{i}_" for i in range(1, 6)}}
_PRE_PERIOD = {v: k for k, v in _PERIOD_PRE.items()}
_UNIT_PRE = {"pts": "pts_", "games": "games_", "maps": "maps_", "corners": "corners_"}
_HEAD = re.compile(r"(home_|away_)?(1h_|2h_|rt_|sets_|q[1-4]_|p[1-3]_|set[1-7]_|map[1-5]_)?(pts_|games_|maps_|corners_)?")
_LINE_RE = re.compile(r"(totals|ah|eh)_([+-]?[0-9]+(?:\.[0-9]+)?)\Z")
_COMBINED = ("cross_", "crossot_", "dnb_")     # kombinované trhy: nohy v dvoch trhoch (leg_market)
_INT = re.compile(r"(0|-?[1-9][0-9]*)\Z")      # kanonické celé číslo v hranici intervalu
# Kombinovaný výsledkový trh `x:časť&časť…` (1X2 a počet gólov, polčas/zápas…): časti sú kľúče trhov
# s úplnou sadou výsledkov (1X2 vždy trojcestné, totals iba polová čiara, btts), výsledok „home+over“.
_COMBO = "x:"
_COMBO_WAYS = {"h2h": 3, "totals": 2, "btts": 2}
_COMBO_OUT = {"h2h": ("home", "draw", "away"), "totals": ("over", "under"), "btts": ("yes", "no")}


def combo_parts(key: str) -> list[str] | None:
    """Kľúče častí kombinovaného trhu; None, ak kľúč nie je platný kombinovaný trh."""
    if not key.startswith(_COMBO):
        return None
    parts = key[len(_COMBO):].split("&")
    mks = [parse(p) for p in parts]
    ok = len(parts) >= 2 and len(set(parts)) == len(parts) and all(
        mk.family in _COMBO_WAYS and not mk.side and format(mk) == p and (mk.family != "totals" or is_half(mk.line))
        for p, mk in zip(parts, mks))
    return parts if ok else None


_SCORE_PERIODS = ("match", "regtime", "half1", "half2")


def _combo_token(mk: MarketKey, score: tuple[int, int, int, int]) -> str:
    """Výsledok časti pri skóre (domáci 1. polčas, hostia 1. polčas, domáci 2. polčas, hostia 2. polčas)."""
    h1, a1, h2, a2 = score
    h, a = {"half1": (h1, a1), "half2": (h2, a2)}.get(mk.period, (h1 + h2, a1 + a2))
    if mk.family == "h2h":
        return "home" if h > a else "away" if h < a else "draw"
    if mk.family == "totals":
        return "over" if h + a > mk.line else "under"
    return "yes" if h and a else "no"


@functools.lru_cache(maxsize=None)
def combo_outcomes(key: str, sport: str | None = None) -> tuple[str, ...] | None:
    """Možné výsledky kombinovaného trhu: súčin výsledkov častí bez logicky nemožných kombinácií (polčas
    domáci + zápas remíza + menej ako 1.5 gólu). Stávkovky nemožné kombinácie nevypisujú; možné sa hľadajú
    prechodom gólových skóre po polčasoch. Bez gólového modelu (iný úsek, body/rohy, čiara nad 10, miešanie
    riadneho času s predĺžením alebo OT-šport s časťou match) celý súčin."""
    parts = combo_parts(key)
    if parts is None:
        return None
    mks = [parse(p) for p in parts]
    full = tuple("+".join(c) for c in itertools.product(*(_COMBO_OUT[mk.family] for mk in mks)))
    periods = {mk.period for mk in mks}
    if "regtime" in periods and "match" in periods:
        return full
    if sport is not None and "match" in periods:
        from .ingestion.semantics import SPORTS
        sp = SPORTS.get(sport)
        if sp is None or sp.overtime:
            return full
    if any(mk.period not in _SCORE_PERIODS or mk.unit or (mk.line or 0) > 10 for mk in mks):
        return full
    top = int(max(mk.line or 0 for mk in mks)) + 4       # stačí: každá podmienka sa splní najviac čiarou + 3 gólmi
    seen = {"+".join(_combo_token(mk, s) for mk in mks) for s in itertools.product(range(top), repeat=4)}
    return tuple(o for o in full if o in seen)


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


@functools.lru_cache(maxsize=65536)     # čistá funkcia nad nemenným MarketKey; volá sa ~1M× za sken
def parse(key: str) -> MarketKey:
    """Kľúč trhu -> typové polia. Neznámy tvar -> family=key, way=0 (neznámy trh)."""
    if key.startswith(_COMBO):
        parts = combo_parts(key)
        return MarketKey(key, math.prod(_COMBO_WAYS[parse(p).family] for p in parts) if parts else 0)
    head = _HEAD.match(key)
    side, pre, unit = (g[:-1] if g else "" for g in head.groups())
    period = _PRE_PERIOD[pre + "_"] if pre else "match"
    rest = key[head.end():]
    if rest == "h2h_regtime" and not head.end():
        return MarketKey("h2h", 3, "regtime")
    if rest in ("h2h", "dc", "dnb", "btts") and not (side or unit) and \
            (pre not in ("rt", "sets") or rest == "btts" and pre == "rt"):
        return MarketKey(rest, 3 if rest in ("h2h", "dc") else 2, period)
    if rest == "oddeven" and not (pre == "sets" and (side or unit)) and not (unit == "maps" and (pre or side)):
        return MarketKey("oddeven", 2, period, unit, side)
    if rest in ("range", "margin") and pre != "sets" and unit != "maps" and not (side and rest == "margin"):
        return MarketKey(rest, 1, period, unit, side)
    m = _LINE_RE.match(rest)
    if m:
        fam, x = m.group(1), float(m.group(2))
        if math.isfinite(x):
            return MarketKey(fam, 3 if fam == "eh" else 2, period, unit, side, abs(x) if fam == "totals" else x)
    if rest.startswith(_COMBINED) and not head.end():
        return MarketKey(key, 2)      # kombinovaný trh: family nesie celý kľúč (cross_home, dnb_home…)
    return MarketKey(key, 0)          # neznámy trh: family=key, way=0


def format(mk: MarketKey) -> str:
    """Typové polia -> kľúč. format(parse(k)) == k pre každý kľúč, ktorý scanner vydáva."""
    if mk.family == "h2h":
        return "h2h_regtime" if mk.period == "regtime" else prefix(mk) + "h2h"
    if mk.family in ("dc", "dnb", "btts", "oddeven", "range", "margin"):
        return prefix(mk) + mk.family
    if mk.family == "totals":
        return f"{prefix(mk)}totals_{line_text(abs(mk.line or 0))}"
    if mk.family in ("ah", "eh"):
        return f"{prefix(mk)}{mk.family}_{line_text(mk.line or 0, True)}"
    return mk.family            # kombinované a neznáme trhy: family nesie celý kľúč


def role_interval(role: str) -> tuple[float, float] | None:
    """Výsledok intervalového trhu „od:do“ -> (od, do) vrátane; prázdna hranica = nekonečno.
    Len kanonický zápis (bez núl navyše a „+“), aby rovnaký interval mal vždy rovnaký text."""
    lo, sep, hi = role.partition(":") if isinstance(role, str) else ("", "", "")
    if not sep or not (lo or hi) or not all(_INT.match(x) for x in (lo, hi) if x):
        return None
    a, b = (int(lo) if lo else -math.inf), (int(hi) if hi else math.inf)
    return (a, b) if a <= b else None


def interval_role(lo: float, hi: float) -> str:
    return f"{'' if lo == -math.inf else int(lo)}:{'' if hi == math.inf else int(hi)}"


def leg_key(market: str, outcome: str) -> str:
    """Kľúč jednej nohy kombinovaného trhu. Pár čiar `horná~dolná`: over/home v prvom kľúči, under/away
    v druhom. Pokrytie osi `kľúč=výsledok~kľúč=výsledok~…`: kľúč časti s týmto výsledkom."""
    if "~" not in market:
        return market
    if "=" in market:
        for part in market.split("~"):
            key, _, out = part.rpartition("=")
            if out == outcome:
                return key
        return market
    upper, lower = market.split("~", 1)
    return upper if outcome in ("over", "home") else lower


def swapped_key(key: str) -> str:
    """Kľúč trhu po prehodení domácich a hostí (home_ <-> away_, znamienko handicapu)."""
    parts = combo_parts(key)
    if parts:
        return _COMBO + "&".join(swapped_key(p) for p in parts)
    mk = parse(key)
    if mk.way == 0:
        return key
    if mk.side:
        mk = replace(mk, side="away" if mk.side == "home" else "home")
    if mk.family in ("ah", "eh"):
        mk = replace(mk, line=-(mk.line or 0))
    return format(mk)


_SWAP_OUT = {"home": "away", "away": "home", "1X": "X2", "X2": "1X"}


def swapped_outcome(key: str, outcome: str) -> str:
    """Výsledok po prehodení domácich a hostí: home <-> away, 1X <-> X2, interval rozdielu so zmeneným znamienkom;
    kombinovaný trh po častiach („home+over“ -> „away+over“)."""
    parts = combo_parts(key)
    if parts:
        toks = outcome.split("+")
        return "+".join(swapped_outcome(p, t) for p, t in zip(parts, toks)) if len(toks) == len(parts) else outcome
    if parse(key).family == "margin":
        iv = role_interval(outcome)
        return interval_role(-iv[1], -iv[0]) if iv else outcome
    return _SWAP_OUT.get(outcome, outcome)


def side_free(key: str) -> bool:
    """Trh, na ktorom NEzáleží na poradí strán (WP1.1: hypotéza s nejasnou orientáciou
    smie rátať len tieto). totals/btts/oddeven/range áno (pts_ je totals s unit=pts, sets_totals sú sety);
    h2h, ah_, dc, dnb, margin, home_/away_ (góly jedného tímu) nie; cross_ sa viaže na strany.
    Kombinovaný trh `a~b` podľa nôh."""
    mks = [parse(k.rpartition("=")[0] or k) for k in key.split("~")]
    return all(mk.way != 0 and not mk.side and mk.family in ("totals", "btts", "oddeven", "range") for mk in mks)
