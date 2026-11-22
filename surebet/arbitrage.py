"""Výpočet arbitráže (surebetov).

Princíp: pre každý výsledok vezmeme najlepší kurz naprieč stávkovkami.
Ak súčet 1/kurz < 1, existuje surebet.
    zisk  = 1 / súčet - 1
    vklad = celkový_vklad * (1/kurz) / súčet
Tým pádom je výplata rovnaká nech skončí zápas akokoľvek.
"""
from __future__ import annotations

import math
from functools import lru_cache

from .ingestion import registry
from .models import Event, Leg, Quote, Surebet

# Ktoré výsledky musí trh mať, aby pokrýval všetky možnosti
TWO_WAY_TOTALS = ("over", "under")


def required_outcomes(market: str, outcomes: dict[str, list[Quote]]) -> tuple[str, ...] | None:
    for pre in ("1h_", "rt_", "sets_", "home_", "away_", "set1_", "pts_"):   # 1. polčas / riadny čas / sety: rovnaké výsledky ako základný trh
        if market.startswith(pre):
            market = market[len(pre):]
    if market == "h2h_regtime":   # 1X2 v riadnom čase (hokej, basketbal…)
        return ("home", "draw", "away")
    if market == "h2h":
        # Ak niekto ponúka remízu, je to 3-cestný trh (1X2) a remíza je povinná
        return ("home", "draw", "away") if "draw" in outcomes else ("home", "away")
    if market.startswith("totals_"):
        return TWO_WAY_TOTALS
    if market.startswith("ah_"):
        return ("home", "away")
    if market == "btts":          # oba tímy dajú gól: áno / nie
        return ("yes", "no")
    return None  # neznámy trh -> preskočiť


def best_quote(quotes: list[Quote]) -> Quote:
    return max(quotes, key=lambda q: q.price)


def valid_price(price) -> bool:
    return isinstance(price, (int, float)) and math.isfinite(price) and price > 1


def _quick_profit(prices: list[float]) -> float:
    return (1 / sum(1 / p for p in prices) - 1) * 100 + 1e-9


def calc_stakes(prices: list[float], total_stake: float, round_to: float = 0) -> tuple[float, list[float]]:
    """Vráti (zisk v %, vklady). Funguje pre 2 aj 3 výsledky.
    round_to = zaokrúhliť vklady (napr. na celé eurá – nenápadnejšie pre stávkovku)."""
    inv_sum = sum(1 / p for p in prices)
    profit_pct = (1 / inv_sum - 1) * 100
    exact = [total_stake * (1 / p) / inv_sum for p in prices]
    stakes = exact
    gain = total_stake * profit_pct / 100        # zisk s presnými vkladmi (v €)

    def sure(c):
        return min(x * p for x, p in zip(c, prices)) - sum(c)
    # Celé eurá so súčtom presne total_stake: každý vklad nahor alebo nadol (61 + 39 alebo 60 + 40;
    # pri 3 stávkach 3 možnosti), vyber kombináciu s najväčším istým ziskom. Keď celé eurá zoberú
    # viac ako polovicu zisku (malý surebet s nerovnakými kurzami: 1 % -> +0,10 €), skús 0,50 € a 0,10 €;
    # ak ani to nevyjde, ostanú centy.
    import itertools
    for step in ((round_to, round_to / 2, round_to / 10) if round_to else ()):
        if not all(x >= step for x in exact):
            continue
        cands = [[round((math.floor(x / step + 1e-9) + u) * step, 2) for x, u in zip(exact, ups)]
                 for ups in itertools.product((0, 1), repeat=len(exact))]
        exact_sum = [c for c in cands if abs(sum(c) - total_stake) < 1e-6]
        if not exact_sum:
            continue
        best = max(exact_sum, key=sure)
        if sure(best) >= 0 and sure(best) >= 0.5 * gain - 1e-9:
            stakes = best
            break
    stakes = [round(s, 2) for s in stakes]
    if stakes != [round(x, 2) for x in exact]:
        # 10. 11. 2026: zisk v % pre ZAOKRÚHLENÉ vklady, nie teoretický pre presné centy. Cordova – Dillon: 5,19 % v správe,
        # ale 68 / 32 € dávali len +4,26 € (4,26 %); Bidan – Nara 3,66 % -> reálne 2,73 % prešlo cez filter 3 %.
        profit_pct = sure(stakes) / sum(stakes) * 100
    return profit_pct, stakes


# Krížové 2-cestné kombinácie: výsledok z 1X2 + opačná dvojitá šanca pokryjú všetky možnosti
#   domáci (1)  + X2  |  hostia (2) + 1X  |  remíza (X) + 12
CROSS_DC = (("home", "X2", "1 vs X2"), ("away", "1X", "2 vs 1X"), ("draw", "12", "X vs 12"))
# Hokej: víťaz vrátane predĺženia (h2h, Bet365 Money Line) + opačná dvojitá šanca v riadnom čase (Tipsport).
# Pokryje každý výsledok: domáci v 60 min -> h2h; remíza po 60 min -> X2 (a možno aj h2h); hostia -> X2.
CROSS_OT = (("home", "X2"), ("away", "1X"))
# Stávka bez remízy (DNB) vs. dvojitá šanca: domáci DNB + X2, hostia DNB + 1X. Pri výhre DNB tímu vyhrá DNB, pri remíze sa DNB
# vráti a vyhrá dvojtip, pri výhre druhého tímu vyhrá dvojtip -> zaručený zisk je ako pri dvoch výsledkoch
# (1/kurz1 + 1/kurz2 < 1), pri remíze je zisk navyše vyšší. Počíta sa teda konzervatívne.
DNB_CROSS = (("home", "X2"), ("away", "1X"))


# Rôzne zdroje tej istej stávkovky (Tipsport .cz cez PulseScore = .sk priamo) nesmú tvoriť surebet medzi sebou.
# Adaptéry v surebet/bookmakers svoju rodinu deklarujú samy (INFO.family).
BOOK_FAMILY = {"TipsportCZ": "Tipsport", "TipsportSK": "Tipsport", **registry.families()}


def book_family(bookmaker: str) -> str:
    return BOOK_FAMILY.get(bookmaker, bookmaker)


def _fresh(quotes: list[Quote], max_age_sec: float | None, now: float,
           books: list[str] | None = None, exclude: list[str] | None = None) -> list[Quote]:
    # expires stráži zdroj sám (potvrdenie + jeho max. vek) a platí aj pri vypnutom max_age_sec: zoznamy
    # eventov žijú v cache providerov dlhšie než jednotlivé kurzy
    quotes = [q for q in quotes if valid_price(q.price) and (q.expires is None or now <= q.expires)]
    if books:
        quotes = [q for q in quotes if book_ok(q.bookmaker, books)]
    if exclude:
        quotes = [q for q in quotes if not book_ok(q.bookmaker, exclude)]
    if not max_age_sec:
        return quotes
    return [q for q in quotes if q.updated is None or (isinstance(q.updated, (int, float))
            and math.isfinite(q.updated) and now - q.updated <= max_age_sec)]


def book_ok(bookmaker: str, books: list[str] | None) -> bool:
    """books = časti názvov ("bet365", "tipsport", "pinnacle"…); prázdne = všetky stávkovky."""
    return not books or _book_ok(bookmaker, tuple(books))


@lru_cache(maxsize=4096)
def _book_ok(bookmaker: str, books: tuple) -> bool:
    name = bookmaker.lower()
    return any(b in name for b in books)


def leg_market(market: str, outcome: str) -> str:
    """Kombinované trhy (víťaz vs. dvojitá šanca) majú nohy v dvoch rôznych trhoch."""
    if market.startswith(("cross_", "crossot_")):
        return "h2h" if outcome in ("home", "away", "draw") else "dc"
    if market.startswith("dnb_"):
        return "dnb" if outcome in ("home", "away") else "dc"
    return market


def _pair(ev, market, a_name, a_quotes, b_name, b_quotes, total_stake, min_profit, max_profit, round_to=0,
          family=book_family):
    if not a_quotes or not b_quotes:
        return None
    # najlepšia dvojica z RÔZNYCH stávkoviek (nie len najlepší kurz z každej strany)
    pairs = [(qa, qb) for qa in a_quotes for qb in b_quotes if family(qa.bookmaker) != family(qb.bookmaker)]
    if not pairs:
        return None
    qa, qb = min(pairs, key=lambda p: 1 / p[0].price + 1 / p[1].price)
    if not (min_profit <= _quick_profit([qa.price, qb.price]) <= max_profit):
        return None                    # rýchla kontrola pred výpočtom vkladov (zaokrúhľovanie je drahšie)
    profit, stakes = calc_stakes([qa.price, qb.price], total_stake, round_to)
    if not (min_profit <= profit <= max_profit):
        return None
    legs = [Leg(a_name, qa.bookmaker, qa.price, stakes[0], qa.link, qa.updated, qa.slip, qa.where),
            Leg(b_name, qb.bookmaker, qb.price, stakes[1], qb.link, qb.updated, qb.slip, qb.where)]
    return Surebet(ev, market, round(profit, 2), round(sum(stakes), 2), legs)


def _best_mixed(outcomes: dict[str, list[Quote]], needed: tuple[str, ...], top: int = 4,
                family=book_family) -> dict | None:
    """Najlepšia kombinácia (najmenší súčet 1/kurz) s aspoň dvoma rôznymi stávkovkami.
    Z každého výsledku stačí najlepší kurz každej stávkovky a z nich prvé `top` – max. 4^3 = 64 kombinácií."""
    import itertools
    cands = []
    for o in needed:
        per_family: dict[str, Quote] = {}
        for q in sorted(outcomes[o], key=lambda q: q.price, reverse=True):
            per_family.setdefault(family(q.bookmaker), q)
        cands.append(list(per_family.values())[:top])
    best, best_inv = None, math.inf
    for combo in itertools.product(*cands):
        if len({family(q.bookmaker) for q in combo}) < 2:
            continue
        inv = sum(1 / q.price for q in combo)
        if inv < best_inv:
            best, best_inv = dict(zip(needed, combo)), inv
    return best


FLIP_RATIO = 1.5          # o koľko musí byť jeden tím jasný favorit, aby sa strana brala ako „istá“
_MAIN_MARKETS = ("h2h_regtime", "h2h")


def flipped_books(ev: Event) -> set[str]:
    """Stávkovky, ktoré majú pri zápase favorita na OPAČNEJ strane než ostatné – tímy sú u nich prehodené
    (12. 11. 2026: hokej ženy Japonsko – Rakúsko, Tipsport domáci 3.89 vs Fortuna hostia 4.2 = falošný surebet 36 %).
    Skutočný trh sa v tom, kto je jasný favorit, nelíši; pri nerozhodnom pomere (1 : 1) sa vyradia obe strany."""
    for market in _MAIN_MARKETS:
        out = ev.markets.get(market) or {}
        side: dict[str, int] = {}
        for book in {q.bookmaker for q in out.get("home", [])} & {q.bookmaker for q in out.get("away", [])}:
            h = max((q.price for q in out["home"] if q.bookmaker == book and valid_price(q.price)), default=0)
            a = max((q.price for q in out["away"] if q.bookmaker == book and valid_price(q.price)), default=0)
            if h > 1 and a > 1:
                side[book] = 1 if a >= h * FLIP_RATIO else -1 if h >= a * FLIP_RATIO else 0
        home_fav = {b for b, s in side.items() if s == 1}
        away_fav = {b for b, s in side.items() if s == -1}
        if home_fav and away_fav:
            if len(home_fav) == len(away_fav):
                return home_fav | away_fav
            return home_fav if len(home_fav) < len(away_fav) else away_fav
    return set()


def find_surebets(
    events: list[Event],
    total_stake: float = 100.0,
    min_profit: float = 1.0,
    max_profit: float = float("inf"),
    max_age_sec: float | None = None,
    round_to: float = 0,
    books: list[str] | None = None,
    exclude: list[str] | None = None,
    family=book_family,
) -> list[Surebet]:
    # `family`: rozlíšenie rodín pre volajúceho s vlastnou (užšou) autoritou – dashboard; scanner = book_family
    import time
    now = time.time()
    found: list[Surebet] = []
    for ev in events:
        cache: dict[str, dict] = {}
        bad = flipped_books(ev)           # stávkovky s prehodenými tímami – ich kurzy sa pri tomto zápase nepoužijú

        def filt(m, ev=ev, cache=cache, bad=bad):
            if m not in cache:
                cache[m] = {o: [x for x in _fresh(q, max_age_sec, now, books, exclude) if x.bookmaker not in bad]
                            for o, q in ev.markets.get(m, {}).items()}
            return cache[m]
        h2h, dc = (filt("h2h"), filt("dc")) if "h2h" in ev.markets and "dc" in ev.markets else ({}, {})
        # Futbalový výsledok posielame výhradne ako tri samostatné stávky 1 / X / 2.
        if ev.sport == "icehockey" and h2h and dc and "draw" not in h2h:
            for single, double in CROSS_OT:
                sb = _pair(ev, f"crossot_{single}", single, h2h.get(single), double, dc.get(double),
                           total_stake, min_profit, max_profit, round_to, family)
                if sb:
                    found.append(sb)
        if ev.sport == "soccer" and "dnb" in ev.markets and "dc" in ev.markets:
            dnb_q, dc_q = filt("dnb"), filt("dc")
            for single, double in DNB_CROSS:
                sb = _pair(ev, f"dnb_{single}", single, dnb_q.get(single), double, dc_q.get(double),
                           total_stake, min_profit, max_profit, round_to, family)
                if sb:
                    found.append(sb)
        for market, raw in ev.markets.items():
            if market == "dnb":
                continue          # DNB sa nepáruje sám so sebou (pri remíze by bol zisk 0)
            needed = ("home", "draw", "away") if ev.sport == "soccer" and market in ("h2h", "1h_h2h") else required_outcomes(market, raw)
            if not needed or any(o not in raw or not raw[o] for o in needed):
                continue
            # horná hranica zo VŠETKÝCH kurzov: filter (stávkovky, vek) kurzy len uberá, takže keď ani
            # najlepšie kurzy nedajú min. zisk, trh netreba filtrovať ani počítať (99 % trhov)
            ceilings = [max((q.price for q in raw[o] if valid_price(q.price)), default=0) for o in needed]
            if any(p <= 1 for p in ceilings) or _quick_profit(ceilings) < min_profit:
                continue
            outcomes = filt(market)
            needed = ("home", "draw", "away") if ev.sport == "soccer" and market in ("h2h", "1h_h2h") else required_outcomes(market, outcomes)
            if not needed or any(o not in outcomes or not outcomes[o] for o in needed):
                continue

            best = {o: best_quote(outcomes[o]) for o in needed}
            if any(q is None for q in best.values()):
                continue

            # Všetky najlepšie kurzy u jednej stávkovky (napr. Tipsport CZ + SK) – taký surebet neplatí, ale
            # trh nezahodiť: najlepšia kombinácia aspoň dvoch rôznych stávkoviek môže byť skutočný surebet
            if len({family(q.bookmaker) for q in best.values()}) < 2:
                best = _best_mixed(outcomes, needed, family=family)
                if best is None:
                    continue

            prices = [best[o].price for o in needed]
            if not (min_profit <= _quick_profit(prices) <= max_profit):
                continue
            profit, stakes = calc_stakes(prices, total_stake, round_to)
            if not (min_profit <= profit <= max_profit):
                continue

            legs = [
                Leg(o, best[o].bookmaker, best[o].price, s, best[o].link, best[o].updated, best[o].slip,
                    best[o].where)
                for o, s in zip(needed, stakes)
            ]
            found.append(Surebet(ev, market, round(profit, 2), round(sum(stakes), 2), legs))

    found.sort(key=lambda s: s.profit_pct, reverse=True)
    return found


def alternative(sb: Surebet, total_stake: float = 100.0, max_age_sec: float | None = None,
                round_to: float = 0, books: list[str] | None = None) -> Surebet | None:
    """Záložná kombinácia na ten istý trh: najlepší surebet, ktorý aspoň v jednej nohe použije
    inú stávkovku (keď hlavný tip nevyjde – kurz sa zmenil, stávku neprijali, nemáš tam účet)."""
    ev = sb.event
    mks = {leg_market(sb.market, l.outcome) for l in sb.legs}
    best = None
    for leg in sb.legs:
        lm = leg_market(sb.market, leg.outcome)
        e2 = Event(ev.id, ev.sport, ev.league, ev.home, ev.away, ev.start, live=ev.live, score=ev.score,
                   clock=ev.clock)
        for mk in mks:
            for o, qs in ev.markets.get(mk, {}).items():
                for q in qs:
                    if not (mk == lm and o == leg.outcome and q.bookmaker == leg.bookmaker):
                        e2.add_quote(mk, o, q)
        for alt in find_surebets([e2], total_stake, 0, 1000, max_age_sec, round_to, books):
            if alt.market == sb.market and alt.key != sb.key and (best is None or alt.profit_pct > best.profit_pct):
                best = alt
    return best

