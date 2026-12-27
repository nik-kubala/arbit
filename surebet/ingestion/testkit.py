"""Spoločné pomôcky pre testy adaptérov (`surebet/bookmakers/<kľúč>/tests.py`).

Testy adaptéra majú prejsť tou istou cestou ako scanner (dávka -> store -> most -> párovanie -> arbitráž),
nie porovnávať vlastné medzivýsledky. Tieto funkcie tú cestu skracujú na jeden riadok.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterable
from unittest.mock import patch

from ..arbitrage import find_surebets
from ..matcher import merge_sources
from ..models import Event, Quote, Surebet
from . import bridge
from .contract import Batch, Fixture, Health, bad_markets, fixture_problems, iter_json
from .store import Applied, OddsStore


def pump(source, store: OddsStore) -> list[Applied]:
    """Jedno collect() do store; výsledky `apply` v poradí dávok. `source` = Adapter alebo zdroj na strane
    zberača (napr. `HubSource`) – stačí mu metóda `collect() -> Iterable[Batch]`."""
    return [store.apply(b) for b in source.collect()]


def batch_digest(batches: Iterable[Batch]) -> str:
    """Presné bajty kontraktu vrátane poradia, s pevnou epochou namiesto náhodného UUID."""
    digest = hashlib.sha256()
    for batch in batches:
        for chunk in iter_json(replace(batch, epoch="fixed")):
            digest.update(chunk)
    return digest.hexdigest()


def recorded_digest(bookmaker: str, rows: Iterable[tuple[str, Iterable[Fixture]]]) -> str:
    """Každý záznam vo vlastnej stálej obálke, aj pri opakovaní ID medzi záznamami."""
    return batch_digest(Batch(bookmaker, label, "fixed", 1, "snapshot", 1., Health(True, "ok"),
                              fixtures=tuple(fixtures)) for label, fixtures in rows)


def reader_replay(reader, store: OddsStore, source: str) -> tuple[Batch, Batch, Batch]:
    """Skutočný čítač nad lokálnym /odds/v1: snímka, prázdna delta, resync."""
    from .tests import Loopback

    reader._http, reader._clock = Loopback(store), store.now
    assert not reader.ready(False)
    first, = reader.collect()
    assert reader.ready(False) and first.source == source and first.health.usable and first.fixtures
    same, = reader.collect()
    reader.resync(source)
    restored, = reader.collect()
    assert first.kind == restored.kind == "snapshot" and first.fixtures == restored.fixtures
    assert same.kind == "delta" and not same.fixtures and first.seq == same.after == restored.seq
    assert first.epoch == same.epoch == restored.epoch
    return first, same, restored


def assert_runner_blocked(key: str, *, restriction: str | None = None) -> None:
    """Vypnutie alebo veto rozpočtu platí aj pre explicitný export."""
    from .. import config
    from ..bookmaker_config import SCHEMA, load_bookmaker_config
    from . import runtime

    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "bookmakers.json"
        entry = {"enabled": restriction is not None}  # Aj explicitné povolenie musí rešpektovať veto.
        path.write_text(json.dumps({"schema": SCHEMA, "bookmakers": {key: entry}}), encoding="utf-8")
        central = load_bookmaker_config(path, env={})
    assert central.get(key).source_authorization.active_restriction == restriction
    with patch.object(runtime, "load_bookmaker_config", return_value=central), patch.object(runtime, "_RUNNERS", {}):
        for remote in ({}, {key: "https://export.invalid"}):
            with patch.object(config, "INGEST_REMOTE", remote):
                try:
                    runtime.runner(key)
                except SystemExit as exc:
                    assert f"{key}: disabled" in str(exc)
                else:
                    raise AssertionError(f"{key}: runner povolil zakázaný zdroj")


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
