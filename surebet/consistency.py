"""Tienová kontrola cenovej konzistencie (WP1.5a, D7): počíta, ale nič nemení.

Pre hlavný trh (h2h_regtime/h2h) porovná de-vigovanú implicitnú pravdepodobnosť každého výsledku
u každej stávkovky s mediánom ostatných (leave-one-out; pri dvoch stávkovkách priamy rozdiel –
samostatná vrstva podľa počtu stávkoviek). Alternatívna štatistika: rozdiel v log-odds (plán 11.4).
Vynútenie prahov (WP1.5c) až po empirickej kalibrácii a schválení vlastníka (D7): ENFORCE mapuje
vrstvu -> prah; prázdne = čisto tieň. Odchýlka nad prahom demotuje príležitosť na PROVISIONAL
(price_inconsistent), nikdy ju nezahodí.
"""
from __future__ import annotations

import math

from .models import Quote

# schválené prahy (WP1.5c): vrstva "šport|fáza|počet rodín stávkoviek" -> prah max. odchýlky;
# prázdne, kým vlastník po kalibrácii (WP1.5b) prahy neschváli
ENFORCE: dict[str, float] = {}

_MAIN_MARKETS = ("h2h_regtime", "h2h")


def _price(price) -> float | None:
    if isinstance(price, (int, float)) and math.isfinite(price) and price > 1:
        return float(price)
    return None


def shadow(ev, fam=None) -> dict | None:
    """Tienový záznam hlavného trhu k jednému zápasu; None, ak sa nedá porovnať (menej než 2 rodiny).

    `fam` = funkcia rodiny stávkovky (arbitrage.book_family); None = každá stávkovka je sama rodinou.
    """
    market = next((m for m in _MAIN_MARKETS if ev.markets.get(m)), None)
    if market is None:
        return None
    outs = ev.markets[market]
    outcomes = [o for o in ("home", "draw", "away") if outs.get(o)]
    if len(outcomes) < 2:
        return None
    fam = fam or (lambda b: b)
    best: dict[str, dict[str, float]] = {}
    for o in outcomes:
        for q in outs[o]:
            p = _price(q.price)
            if p is not None:
                d = best.setdefault(fam(q.bookmaker), {})
                d[o] = max(d.get(o, 0.0), p)
    books = sorted(f for f, d in best.items() if len(d) == len(outcomes))
    if len(books) < 2:
        return None
    # de-vig: 1/kurz / súčet 1/kurz rodiny = implicitná pravdepodobnosť bez marže stávkovky
    inv = {f: sum(1 / best[f][o] for o in outcomes) for f in books}
    probs = {f: {o: (1 / best[f][o]) / inv[f] for o in outcomes} for f in books}
    max_dev = max_log = 0.0
    for o in outcomes:
        # Medián po vynechaní i: v raz zoradenom poli preskoč jeho pozíciu.
        ordered = sorted(probs[f][o] for f in books)
        lo, hi = (len(ordered) - 2) // 2, (len(ordered) - 1) // 2
        for i, p in enumerate(ordered):
            a = ordered[lo + (i <= lo)]
            ref = a if lo == hi else (a + ordered[hi + (i <= hi)]) / 2
            max_dev = max(max_dev, abs(p - ref))
            if 0 < p < 1 and 0 < ref < 1:
                max_log = max(max_log, abs(math.log(p / (1 - p))
                                           - math.log(ref / (1 - ref))))
    return {"market": market, "stratum": f"{ev.sport}|{'live' if ev.live else 'prematch'}|{len(books)}",
            "books": books, "max_dev": round(max_dev, 6), "max_log": round(max_log, 6),
            "probs": {f: {o: round(probs[f][o], 4) for o in outcomes} for f in books}}


def exceeds(rec: dict | None) -> bool:
    """WP1.5c: odchýlka nad schváleným prahom vrstvy -> demote na PROVISIONAL (price_inconsistent)."""
    thr = ENFORCE.get(rec["stratum"]) if rec else None
    return thr is not None and rec["max_dev"] > thr
