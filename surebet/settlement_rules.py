"""Pravidlá vyhodnotenia podľa oficiálnych herných plánov – úzke, doložené výnimky (D5).

Engine (arbitrage) ráta zisk zo stavov zápasu, v ktorých noha vyhrá CELÁ podľa bežného čítania trhu.
Tento modul ku každému tipu doplní, čo k nemu hovoria herné plány stávkoviek v nohách:

- strict       – každá noha má oficiálny herný plán, výplata platí v každom stave zápasu a herné plány
                 sa nelíšia v situáciách, ktoré tip môžu zmeniť (odloženie, skreč…);
- conditional  – zisk platí len za vymenovaných predpokladov (`assumptions`);
- incompatible – noha sa podľa pravidiel vyhodnocuje inak, než engine predpokladá -> tip sa zahodí;
- unknown      – niektorá stávkovka nemá v repozitári overený herný plán.

Predpoklady sú dvoch druhov: PAYOFF mení výplatu v bežnom priebehu zápasu (tip ide medzi neisté),
EVENT sa týka mimoriadnych udalostí (odloženie, prerušenie, skreč) alebo výkladu, ktorý pri bežnom
čítaní trhu výplatu nemení – tip ostáva v triede, ale
nikdy sa neoznačí ako zaručený. Zdroje sú len oficiálne herné plány; sekundárne súhrny (help stránky
cez vyhľadávač) smú výpočet iba zúžiť, nie rozšíriť. Čo nie je doložené, je neznáme.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import config
from .markets import parse


@dataclass(frozen=True)
class Rulebook:
    book: str            # rodina stávkoviek (arbitrage.book_family)
    title: str
    decision: str        # rozhodnutie Úradu pre reguláciu hazardných hier
    effective: str       # účinnosť znenia, ktoré sme čítali
    url: str
    postponement: str    # okno pre odložený / prerušený zápas – dve rôzne okná = asymetrické vrátenie vkladu
    clauses: str         # články, o ktoré sa opiera výsledok (riadny čas, handicap, počty)


RULEBOOKS = {
    "Fortuna": Rulebook(
        "Fortuna", "Herný plán kurzových stávok FORTUNA SK", "000884/2025 (schválený 23. 12. 2025)",
        "2026-01-03", "https://api.ifortuna.sk/cms-client/file/695ba1e87a17ba1f5b6ac2a6",
        "do polnoci nasledujúceho dňa (13.1.f, 14.1, 14.2)",
        "15.2 oficiálny výsledok = základná hracia doba; 14.11 „v zápase“; 14.14 handicap; 14.15 tiebreak = 1 gem"),
    "Tipos": Rulebook(
        "Tipos", "Herný plán kurzových stávok TIPOS", "000350/2026 + dodatok č. 1 000632/2026",
        "2026-05-11 / 2026-09-08",
        "https://www.tipos.sk/stranky/spolocnost-tipos/pravne-informacie/herne-plany/kurzove-stavky",
        "dva nasledujúce kalendárne dni (14/9, 14/10)",
        "11/6 1X2 a dvojtip v riadnom čase; 11/8/a–d,h víťazný rozdiel, handicapy, góly; 14/2a; 14/7"),
}

# Predpoklad -> (druh, text). Kódy idú do Surebet.assumptions a cez notifier.reason_sk do správ.
PAYOFF, EVENT = "payoff", "event"
ASSUMPTIONS = {
    "tipos_ah_half": (PAYOFF, "Tipos ázijský handicap domácich: čl. 11/8/d bod 1 a bod 2 si odporujú pri "
                              "rozdiele +0,5 a +0,25 neuvádza – predpoklad: bežné ázijské vyhodnotenie"),
    "bet365_regulation_only": (PAYOFF, "Bet365 hokej s predĺžením: súťaž nesmie byť na zozname "
                                       "„Regulation Only“ (tam sa všetko vyhodnotí po riadnom čase)"),
    "postponement_window": (EVENT, "zápas sa odohrá v termíne – stávkovky majú rôzne lehoty pre odložený "
                                   "a prerušený zápas (vrátenie vkladu len na jednej strane)"),
    "fortuna_retirement": (EVENT, "bez skreču – herný plán Fortuny pri skreči v tenise uvádza vrátenie "
                                  "(13.1.a) aj prehru odstupujúceho (14.6)"),
    "tipos_ah_units": (EVENT, "Tipos ázijský handicap na body/gemy/sety: čl. 11/8/d „primerane“, porovnávané "
                              "hodnoty môžu byť určené odlišne (podrobnosti len v herni) – predpoklad: bežný výklad"),
}
INCOMPATIBLE_TEXT = {
    "bet365_live_handicap": "Bet365 LIVE handicap sa vyhodnocuje od skóre v čase stávky",
    "bet365_live_period_ot": "Bet365 LIVE basketbal: 4. štvrtina a 2. polčas zahŕňajú predĺženie",
    "settlement_payoff": "výplata podľa herného plánu nedáva zisk v každom výsledku",
}
REFERENCE_ONLY = frozenset(b.lower() for b in config.REFERENCE_ONLY_BOOKS)


@dataclass
class Assessment:
    basis: str = "unknown"                       # strict / conditional / incompatible / unknown
    assumptions: list[str] = field(default_factory=list)
    incompatible: str | None = None
    reference_only: list[str] = field(default_factory=list)   # rodiny bez spôsobilosti na SK stávku
    strict_profit: float | None = None           # najhorší zisk v % pri doslovnom čítaní pravidiel

    @property
    def payoff(self) -> bool:
        return any(ASSUMPTIONS[a][0] == PAYOFF for a in self.assumptions)


def assess(sb, family) -> Assessment:
    """Posúdenie tipu podľa herných plánov stávkoviek v nohách. `family` = arbitrage.book_family."""
    from .arbitrage import leg_market        # cyklický import: arbitrage používa tento modul
    ev, out = sb.event, Assessment()
    fams = [family(l.bookmaker) for l in sb.legs]
    keys = [leg_market(sb.market, l.outcome) for l in sb.legs]
    for fam, key in zip(fams, keys):
        bad = _incompatible(fam, ev.sport, ev.live, key)
        if bad:
            out.basis, out.incompatible = "incompatible", bad
            return out
        if fam == "Bet365" and _bet365_ot(ev.sport, key):
            _add(out, "bet365_regulation_only")
    out.reference_only = sorted({f for f in fams if f.lower() in REFERENCE_ONLY})
    tipos_hc = [mk for f, mk in zip(fams, map(parse, keys)) if f == "Tipos" and mk.family == "ah"]
    if tipos_hc:
        out.strict_profit = worst_profit(sb, fams, keys, assume=False)
        if out.strict_profit is not None and out.strict_profit < sb.profit_pct - 0.01:
            assumed = worst_profit(sb, fams, keys, assume=True)
            if assumed is None or assumed < sb.profit_pct - 0.01:
                out.basis, out.incompatible = "incompatible", "settlement_payoff"
                return out
            _add(out, "tipos_ah_half")
        if any(mk.unit or mk.period == "sets" for mk in tipos_hc):
            _add(out, "tipos_ah_units")
    books = {f: RULEBOOKS.get(f) for f in fams}
    if ev.sport in ("tennis", "tabletennis") and "Fortuna" in books:
        _add(out, "fortuna_retirement")
    if len({b.postponement for b in books.values() if b}) > 1:
        _add(out, "postponement_window")
    if not all(books.values()):
        out.basis = "unknown"
    else:
        out.basis = "conditional" if out.assumptions else "strict"
    return out


def _add(out: Assessment, code: str) -> None:
    if code not in out.assumptions:
        out.assumptions.append(code)


def _incompatible(fam: str, sport: str, live: bool, key: str) -> str | None:
    if fam != "Bet365" or not live:
        return None
    mk = parse(key)
    if mk.family in ("ah", "eh"):
        return "bet365_live_handicap"
    if sport == "basketball" and mk.period in ("quarter4", "half2"):
        return "bet365_live_period_ot"
    return None


def _bet365_ot(sport: str, key: str) -> bool:
    """Hokejový trh vrátane predĺženia (náš kľúč bez rt_/úseku: víťaz h2h, súčty, AH) – pri súťaži
    „Regulation Only“ by Bet365 vyhodnotil po riadnom čase. Trojcestné trhy a úseky sú v riadnom čase aj tak."""
    mk = parse(key)
    return sport == "icehockey" and mk.period == "match" and mk.family.split("_")[0] in ("h2h", "totals", "ah")


def tipos_ah(x: int, line: float, outcome: str, price: float, assume: bool) -> float:
    """Násobok vkladu pre ázijský handicap Tipos (čl. 11/8/d) pri rozdiele skóre domáci − hostia `x`.
    H = handicap domácich (náš kľúč ah_<H>), d = x + H. Domáci: bod 1 (d ≥ +0,5 výhra) a bod 2 (d = +0,5
    výhra (1+k)/2) si odporujú a d = +0,25 herný plán neuvádza -> doslovne horšia možnosť, resp. nula.
    Hostia sú v hernom pláne bez rozporu."""
    d = x + line
    if outcome == "home":
        if d >= 0.75 or (d == 0.5 and assume):
            return price
        if d == 0.5:
            return (1 + price) / 2
        if d == 0.25:
            return (1 + price) / 2 if assume else 0.0
        return {0.0: 1.0, -0.25: 0.5}.get(d, 0.0)
    if d <= -0.5:
        return price
    return {0.25: 0.5, 0.0: 1.0, -0.25: (1 + price) / 2}.get(d, 0.0)


def worst_profit(sb, fams, keys, assume: bool) -> float | None:
    """Najhorší čistý zisk v % zo všetkých celých stavov osi; None = niektorá noha nie je na osi.
    Bežná noha vypláca len pri celej výhre (leg_interval), noha Tipos AH podľa tipos_ah."""
    from .arbitrage import leg_interval
    count = parse(keys[0]).family in ("totals", "range")
    payouts, bounds = [], []
    for fam, key, leg in zip(fams, keys, sb.legs):
        iv = leg_interval(key, leg.outcome)
        if iv is None:
            return None
        mk = parse(key)
        if fam == "Tipos" and mk.family == "ah":
            payouts.append(lambda x, h=mk.line, o=leg.outcome, p=leg.price, s=leg.stake: s * tipos_ah(x, h, o, p, assume))
            bounds += [math.floor(-mk.line) - 1, math.ceil(-mk.line) + 1]
        else:
            payouts.append(lambda x, iv=iv, p=leg.price, s=leg.stake: s * p if iv[0] <= x <= iv[1] else 0.0)
        bounds += [b for b in iv if not math.isinf(b)]
    lo, hi = min(bounds, default=0) - 1, max(bounds, default=0) + 1
    states = range(max(int(lo), 0) if count else int(lo), int(hi) + 1)
    total = sum(l.stake for l in sb.legs)
    worst = min(sum(f(x) for f in payouts) for x in states)
    return round((worst / total - 1) * 100, 2)


def text(code: str) -> str | None:
    if code in ASSUMPTIONS:
        return ASSUMPTIONS[code][1]
    from .settlement import RISKS
    return INCOMPATIBLE_TEXT.get(code) or RISKS.get(code)
