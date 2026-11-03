"""Ukážkové dáta na testovanie bez API kľúča.

Simuluje dva rôzne zdroje, ktoré píšu mená inak (aby sa otestovalo párovanie).
Kurzy sú prevzaté zo screenshotov BetBurger bota.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..models import Event, Quote

NOW = datetime.now(timezone.utc).replace(second=0, microsecond=0)


def _ev(id_, sport, league, home, away, start, odds):
    ev = Event(id_, sport, league, home, away, start)
    for market, outcome, book, price in odds:
        ev.add_quote(market, outcome, Quote(book, price, f"https://example.com/{book.lower()}/{id_}"))
    return ev


class DemoSourceA:
    """Zdroj A: Bet365 (mená vo formáte 'Priezvisko, Meno')."""

    def fetch(self):
        t = NOW + timedelta(hours=3)
        return [
            _ev("a1", "tennis", "ITF Gubbio. Singles", "Sardo, Gabriel", "Alfano, Filippo", t,
                [("h2h", "home", "Bet365", 2.375), ("h2h", "away", "Bet365", 1.55)]),
            _ev("a2", "basketball", "NBA Summer League", "Boston Celtics", "Atlanta Hawks", t,
                [("h2h", "home", "Bet365", 2.60), ("h2h", "away", "Bet365", 1.45)]),
            _ev("a3", "soccer", "England National League", "Woking", "Portsmouth", t,
                [("h2h", "home", "Bet365", 4.20), ("h2h", "draw", "Bet365", 3.60),
                 ("h2h", "away", "Bet365", 1.80),
                 ("totals_3.0", "over", "Bet365", 3.30), ("totals_3.0", "under", "Bet365", 1.30)]),
            _ev("a4", "tennis", "ATP Challenger", "Novak, Dennis", "Kovac, Peter", t,
                [("h2h", "home", "Bet365", 1.90), ("h2h", "away", "Bet365", 1.90)]),
        ]


class DemoSourceB:
    """Zdroj B: Tipsport + FortunaSK (mená 'Meno Priezvisko', iný čas o pár minút)."""

    def fetch(self):
        t = NOW + timedelta(hours=3, minutes=5)
        return [
            _ev("b1", "tennis", "ITF Gubbio", "Gabriel Sardo", "Filippo Alfano", t,
                [("h2h", "home", "Tipsport", 2.10), ("h2h", "away", "Tipsport", 1.86),
                 ("h2h", "away", "FortunaSK", 1.80)]),
            # Prehodení domáci/hostia – matcher to musí rozpoznať
            _ev("b2", "basketball", "NBA SL", "Atlanta Hawks", "Celtics Boston", t,
                [("h2h", "home", "FortunaSK", 1.79), ("h2h", "away", "FortunaSK", 2.20)]),
            _ev("b3", "soccer", "National League", "Woking FC", "Portsmouth FC", t,
                [("h2h", "home", "Tipsport", 3.90), ("h2h", "draw", "FortunaSK", 3.80),
                 ("h2h", "away", "Tipsport", 1.75),
                 ("totals_3.0", "under", "Tipsport", 1.55)]),
            # Podozrivý kurz (chyba) – mal by sa označiť varovaním
            _ev("b4", "tennis", "ATP Challenger", "Dennis Novak", "Peter Kovač", t,
                [("h2h", "away", "FortunaSK", 3.20)]),
        ]
