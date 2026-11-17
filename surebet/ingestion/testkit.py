"""Spoločné pomôcky pre testy adaptérov (`surebet/bookmakers/<kľúč>/tests.py`).

Testy adaptéra majú prejsť tou istou cestou ako scanner (dávka -> store -> most -> párovanie -> arbitráž),
nie porovnávať vlastné medzivýsledky. Tieto funkcie tú cestu skracujú na jeden riadok.
"""
from __future__ import annotations

from typing import Iterable

from ..arbitrage import find_surebets
from ..matcher import merge_sources
from ..models import Event, Quote, Surebet
from . import bridge
from .contract import Fixture, bad_markets, fixture_problems
from .store import Applied, OddsStore


def pump(source, store: OddsStore) -> list[Applied]:
    """Jedno collect() do store; výsledky `apply` v poradí dávok. `source` = Adapter alebo zdroj na strane
    zberača (napr. `HubSource`) – stačí mu metóda `collect() -> Iterable[Batch]`."""
    return [store.apply(b) for b in source.collect()]


def prices(store: OddsStore, bookmaker: str, live: bool, now: float,
           sports: frozenset[str] | None = None) -> dict[str, dict[str, dict[str, float]]]:
    """Čo by dostala arbitráž: ID zápasu u stávkovky -> kľúč trhu scannera -> rola -> kurz."""
    events, _ = bridge.export(store, bookmaker, live, now, sports)
    return {ev.id.split(":", 1)[1]: {key: {role: qs[0].price for role, qs in outs.items()}
                                     for key, outs in ev.markets.items()} for ev in events}


def rival(ev: Event, bookmaker: str, quotes: dict[str, dict[str, float]], updated: float | None = None,
          swapped: bool = False) -> Event:
    """Ten istý zápas u inej stávkovky (rovnaké mená a čas; `swapped` = opačné poradie účastníkov)."""
    home, away = (ev.away, ev.home) if swapped else (ev.home, ev.away)
    out = Event(f"{bookmaker}:rival", ev.sport, ev.league, home, away, ev.start, live=ev.live)
    for key, outs in quotes.items():
        for role, price in outs.items():
            out.add_quote(key, role, Quote(bookmaker, price, updated=updated))
    return out


def surebets(*sources: Iterable[Event], min_profit: float = 0.5) -> list[Surebet]:
    """Párovanie a arbitráž nad zdrojmi tak, ako ich robí scanner. Pozor: arbitráž číta skutočné hodiny,
    takže kurzy v týchto testoch musia mať `confirmed_at` z `time.time()`, nie z času záznamu."""
    return find_surebets(merge_sources([list(s) for s in sources]), min_profit=min_profit)


def recorded_problems(rows: Iterable[tuple[str, Iterable[Fixture]]]) -> list[str]:
    """Kontrola výstupu `recorded()`: platný kontrakt, žiadny prázdny záznam, každý trh bez významu má dôvod
    a žiadny trh sa nestratil pre duplicitné ID."""
    out = []
    for label, fixtures in rows:
        fixtures = list(fixtures)
        if not fixtures:
            out.append(f"{label}: žiadny zápas")
        ids = [f.id for f in fixtures]
        if len(set(ids)) != len(ids):
            out.append(f"{label}: duplicitné ID zápasu")
        for fx in fixtures:
            out += [f"{label} {fx.id}: {p}" for p in fixture_problems(fx)]
            out += [f"{label} {fx.id} trh {mid}: {'; '.join(ps)}" for mid, ps in bad_markets(fx).items()]
            out += [f"{label} {fx.id} trh {m.id}: bez významu aj bez dôvodu (note)"
                    for m in fx.markets if m.semantics is None and not m.note]
    return out
