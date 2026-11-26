"""Deterministické regresie lievika engine (scanner): zamrznutý čas, čerstvosť, poistka prehodených tímov
a presné počítadlá dôvodov. Beží: python -m surebet.tests (alebo python -m surebet.scanner_funnel_tests)."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone

from . import settlement, settlement_rules
from .arbitrage import find_surebets
from .engine_funnel import as_of, funnel, parse_at
from .ingestion.contract import OPEN, WINNER, Fixture, Market, Selection, Semantics
from .main import _match_invalid_counts
from .models import Event, Quote

AT = 2_000_000_000.0                     # 2033-05-18, mimo reálnych hodín testu
T0 = datetime(2033, 5, 18, 18, 0, tzinfo=timezone.utc)
W3 = Semantics(WINNER, 3)


def _event(bookmaker: str, prices: dict, *, sport: str = "tennis", expires=None,
           updated: float | None = AT, home: str = "Zverev", away: str = "Alcaraz") -> Event:
    ev = Event(f"{bookmaker}:1", sport, "Liga", home, away, T0)
    for outcome, price in prices.items():
        ev.add_quote("h2h", outcome, Quote(bookmaker, price, updated=updated, expires=expires))
    return ev


def _market(mid: str, prices: dict) -> Market:
    return Market(mid, "Výsledok zápasu",
                  tuple(Selection(f"{mid}-{o}", o, p, OPEN, o) for o, p in prices.items()), semantics=W3)


def _fixture(fid: str, prices: dict, *, at: float = AT, max_age: float = 600.0,
             live: bool = False) -> Fixture:
    return Fixture(id=fid, name="Slovan - Spartak", sport_raw="soccer", confirmed_at=at, max_age=max_age,
                   markets=(_market("w", prices),), sport="soccer", competition="Liga", live=live,
                   home="Slovan", away="Spartak", start=AT + 3600)


class _Id:
    def __init__(self, ident: str):
        self.id = ident


def test_frozen_clock_is_deterministic() -> None:
    """`now` je vstup, nie skutočné hodiny: ten istý vstup pri dvoch časoch rozhodne inak a presne."""
    a = _event("BookA", {"home": 2.2, "draw": 3.6, "away": 4.2}, sport="soccer", expires=AT + 10)
    b = _event("BookB", {"home": 2.2, "draw": 3.3, "away": 4.0}, sport="soccer", expires=AT + 10)
    from .matcher import merge_sources
    merged = merge_sources([[a], [b]])
    assert len(find_surebets(merged, 100, 1.0, now=AT)) == 1
    stats = Counter()
    assert find_surebets(merged, 100, 1.0, now=AT + 20, stats=stats) == []
    assert stats["market_no_fresh"] == 1, dict(stats)


def test_flip_votes_only_with_fresh_quotes() -> None:
    """Expirovaný kurz nesmie vylúčiť stávkovku (falošné negatívum); čerstvý prehodený tím áno."""
    fresh = {"home": 1.5, "away": 2.6}
    other = {"home": 1.5, "away": 3.6}
    expired = Event("BookA:1", "tennis", "Liga", "Zverev", "Alcaraz", T0)
    for o, p in fresh.items():
        expired.add_quote("h2h", o, Quote("BookA", p, updated=AT, expires=AT + 600))
    expired.add_quote("h2h", "home", Quote("BookA", 5.0, updated=AT - 100, expires=AT - 1))
    for o, p in other.items():
        expired.add_quote("h2h", o, Quote("BookB", p, updated=AT, expires=AT + 600))
    stats = Counter()
    found = find_surebets([expired], 100, 0.5, now=AT, stats=stats)
    assert len(found) == 1 and {l.bookmaker for l in found[0].legs} == {"BookA", "BookB"}, found
    assert stats["events_flipped"] == 0, dict(stats)

    flipped = Event("BookA:1", "tennis", "Liga", "Zverev", "Alcaraz", T0)   # ten istý kurz, ale čerstvý
    for o, p in fresh.items():
        flipped.add_quote("h2h", o, Quote("BookA", p, updated=AT, expires=AT + 600))
    flipped.add_quote("h2h", "home", Quote("BookA", 5.0, updated=AT, expires=AT + 600))
    for o, p in other.items():
        flipped.add_quote("h2h", o, Quote("BookB", p, updated=AT, expires=AT + 600))
    stats = Counter()
    assert find_surebets([flipped], 100, 0.5, now=AT, stats=stats) == []
    assert stats["events_flipped"] == 1, dict(stats)


def test_match_invalid_counts_keep_reason() -> None:
    decisions = [
        {"a": "BookA:1", "b": "BookB:2", "outcome": "ambiguous", "reasons": ["ambiguous_orientation"]},
        {"a": "BookC:3", "b": "BookD:4", "outcome": "ambiguous", "reasons": ["ambiguous_event"]},
        {"a": "BookA:1", "b": "BookE:5", "outcome": "distinct", "reasons": ["gender_guard"]},
        {"a": "BookC:3", "b": "BookD:4", "outcome": "distinct", "reasons": ["filtered_out"]},
    ]
    counts = _match_invalid_counts(decisions, [_Id("BookA:1")])
    assert dict(counts) == {"ambiguous_orientation": 1, "ambiguous_event": 1, "gender_guard": 1}, counts


def test_market_reasons_in_stats() -> None:
    no_under = Event("m:1", "soccer", "Liga", "A", "B", T0)
    no_under.add_quote("totals_2.5", "over", Quote("BookA", 1.9, updated=AT))
    stats = Counter()
    assert find_surebets([no_under], 100, 1.0, now=AT, stats=stats) == []
    assert stats["market_no_outcomes"] == 1, dict(stats)

    one_family = Event("m:2", "soccer", "Liga", "A", "B", T0)
    for book, prices in {"TipsportSK": {"home": 2.2, "draw": 3.3, "away": 4.0},
                         "TipsportCZ": {"home": 2.1, "draw": 3.6, "away": 4.2}}.items():
        for o, p in prices.items():
            one_family.add_quote("h2h", o, Quote(book, p, updated=AT))
    stats = Counter()
    assert find_surebets([one_family], 100, 1.0, now=AT, stats=stats) == []
    assert stats["market_single_family"] == 1, dict(stats)


def test_funnel_counts_and_reasons() -> None:
    """Celý lievik nad fixtures pri zamrznutom čase: most vykáže stale trh, párovanie spojí dve
    stávkovky a engine nájde jeden potvrdený surebet; budúci stav sa do `at` nedostane."""
    a = _fixture("a1", {"home": 2.10, "draw": 3.60, "away": 4.20})
    b = _fixture("b1", {"home": 2.20, "draw": 3.30, "away": 4.00})
    stale = _fixture("a2", {"home": 1.90, "draw": 3.40, "away": 4.10}, at=AT - 1000)
    later = _fixture("a1", {"home": 9.00, "draw": 9.00, "away": 9.00}, at=AT + 60)
    old_ref, old_scopes = settlement_rules.REFERENCE_ONLY, settlement.ENFORCED_SCOPES
    settlement_rules.REFERENCE_ONLY, settlement.ENFORCED_SCOPES = frozenset(), frozenset()
    try:
        report = funnel({"BookA": [("first", [a, stale]), ("later", [later])],
                         "BookB": [("first", [b])]}, AT, max_age_sec=600, min_profit=1.0)
    finally:
        settlement_rules.REFERENCE_ONLY, settlement.ENFORCED_SCOPES = old_ref, old_scopes

    a_in = report["bookmakers"]["BookA"]["input"]
    assert a_in == {"rows": 2, "fixtures": 3, "selected": 2, "future": 1}, a_in
    a_pre = report["bookmakers"]["BookA"]["prematch"]
    assert (a_pre["fixtures"], a_pre["events"], a_pre["quotes"], a_pre["markets_exported"]) == (2, 1, 3, 1), a_pre
    assert a_pre["fixture_rejections"] == {"no_engine_markets": 1}, a_pre["fixture_rejections"]
    assert a_pre["market_rejections"] == {"stale": 1}, a_pre["market_rejections"]
    assert report["bookmakers"]["BookA"]["live"]["events"] == 0
    match = report["match"]
    assert (match["sources"], match["events"], match["confirmed_groups"], match["grouped"],
            match["singles"], match["pairs"]) == (2, 2, 1, 1, 0, 1), match
    assert match["provisional_groups"] == 0 and match["decisions"] == {}, match
    engine = report["engine"]
    assert (engine["confirmed"], engine["provisional"], engine["invalid"]["stale"]) == (1, 0, 0), engine
    assert engine["quotes_exported"] == 6, engine
    assert engine["stats"]["markets"] == 1 and engine["stats"]["quotes_candidate"] == 6, engine["stats"]
    legs = {l["outcome"]: (l["bookmaker"], l["price"]) for l in engine["surebets"][0]["legs"]}
    assert legs == {"home": ("BookB", 2.2), "draw": ("BookA", 3.6), "away": ("BookA", 4.2)}, legs


def test_as_of_never_looks_ahead() -> None:
    early = _fixture("x", {"home": 2.0, "draw": 3.2, "away": 3.6}, at=AT - 10)
    later = _fixture("x", {"home": 3.0, "draw": 3.2, "away": 2.6}, at=AT + 10)
    phases, counts = as_of([("early", [early]), ("later", [later])], AT)
    assert [f.confirmed_at for f in phases[False]] == [AT - 10] and phases[True] == [], phases
    assert counts["future"] == 1, counts
    assert parse_at("2026-11-17T13:47:00Z") == datetime(2026, 11, 17, 13, 47, tzinfo=timezone.utc).timestamp()


def test_live_shadows_prematch_per_phase() -> None:
    """Fáza nie je súčasťou identity zápasu: LIVE stav prebíja PREMATCH (a je to vidno v `shadowed`),
    ale LIVE stav po zamrznutom čase sa do `at` nedostane a prematch stav ostane."""
    pre = _fixture("p1", {"home": 2.10, "draw": 3.60, "away": 4.20}, at=AT - 10)
    report = funnel({"BookA": [("pre", [pre]), ("live", [_fixture(
        "p1", {"home": 1.90, "draw": 3.90, "away": 4.60}, at=AT - 5, live=True)])]}, AT, max_age_sec=600)
    book = report["bookmakers"]["BookA"]
    assert book["prematch"]["events"] == 0 and book["prematch"]["fixture_rejections"]["shadowed"] == 1, book
    assert book["live"]["events"] == 1 and book["live"]["quotes"] == 3, book["live"]
    assert report["match"]["events"] == 0, report["match"]

    later = _fixture("p1", {"home": 1.90, "draw": 3.90, "away": 4.60}, at=AT + 10, live=True)
    report = funnel({"BookA": [("pre", [pre]), ("live", [later])]}, AT, max_age_sec=600)
    book = report["bookmakers"]["BookA"]
    assert book["prematch"]["events"] == 1 and book["input"]["future"] == 1, book
    assert book["live"]["events"] == 0, book["live"]


def test_funnel_reference_only_is_provisional() -> None:
    """REFERENCE_ONLY_BOOKS sa uplatní už v classify_opportunities: tip s nohou len na porovnanie
    nie je `engine.confirmed`, ale provisional s dôvodom reference_only – lievik to vykáže."""
    a = _fixture("a1", {"home": 2.10, "draw": 3.60, "away": 4.20})
    b = _fixture("b1", {"home": 2.20, "draw": 3.30, "away": 4.00})
    saved = settlement_rules.REFERENCE_ONLY
    settlement_rules.REFERENCE_ONLY = frozenset({"bookb"})
    try:
        report = funnel({"BookA": [("first", [a])], "BookB": [("first", [b])]}, AT, max_age_sec=600)
    finally:
        settlement_rules.REFERENCE_ONLY = saved
    engine = report["engine"]
    assert engine["policy"]["reference_only_books"] == ["bookb"], engine["policy"]
    assert (engine["confirmed"], engine["provisional"]) == (0, 1), engine
    assert engine["provisional_reasons"] == {"reference_only": 1}, engine["provisional_reasons"]
    assert engine["provisional_surebets"][0]["reasons"] == ["reference_only"], engine["provisional_surebets"]
    assert engine["policy"]["publish_gates_not_replayed"]["refresh"].startswith("main._verify_ingest"), \
        engine["policy"]


def test_one_shot_scan_capture() -> None:
    import os
    import time
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from . import scan_capture

    a = _event("BookA", {"home": 2.1, "draw": 3.6, "away": 4.2},
               sport="soccer", expires=AT + 60)
    b = _event("BookB", {"home": 2.2, "draw": 3.3, "away": 4.0},
               sport="soccer", expires=AT + 60)
    a.markets["h2h"]["home"][0].slip = "https://example.test/?secret=really-secret"
    a.markets["h2h"]["home"][0].trace = "raw-trace-to-drop"
    with TemporaryDirectory() as tmp, patch.multiple(
        scan_capture.config, MATCH_TIER3=False, MATCH_V2=False, MIN_PROFIT=1.0,
        MAX_HOURS_AHEAD=168, MAX_ODDS_AGE_MIN=10, TOTAL_STAKE=100, STAKE_ROUND=1, MY_BOOKS=[],
    ), patch.object(settlement_rules, "REFERENCE_ONLY", frozenset()), \
            patch.object(settlement, "ENFORCED_SCOPES", frozenset()):
        root = Path(tmp)
        request = root / "request"
        result = root / "prematch.jsonl"
        assert scan_capture.capture([[a], [b]], AT, root=root) is False
        assert not result.exists()
        request.touch()
        old = time.time() - scan_capture.REQUEST_TTL_SEC - 1
        os.utime(request, (old, old))
        assert scan_capture.capture([[a], [b]], AT, root=root) is False
        assert not request.exists() and not result.exists()
        request.touch()
        with patch.object(scan_capture, "MAX_BYTES", 128):
            assert scan_capture.capture([[a], [b]], AT, root=root) is False
        assert not request.exists() and not result.exists()
        assert not list(root.iterdir())
        request.touch()
        assert scan_capture.capture([[a], [b]], AT, root=root)
        assert (result.stat().st_mode & 0o777) == 0o600
        text = result.read_text()
        assert "really-secret" not in text and "raw-trace-to-drop" not in text
        replay = scan_capture.replay(result)
        assert replay["match"]["groups"] == 1 and replay["engine"]["confirmed"] == 1, replay
        request.touch()
        assert scan_capture.capture([[a], [b]], AT, root=root) is False
        assert result.read_text() == text
        torn = root / "torn.jsonl"
        torn.write_text("\n".join(text.splitlines()[:-1]) + "\n")
        try:
            scan_capture.replay(torn)
        except ValueError as exc:
            assert "neúplná" in str(exc), exc
        else:
            assert False, "Skrátený záznam sa nesmie prehrať"

        fifo = root / "fifo"
        os.mkfifo(fifo)
        try:
            scan_capture.replay(fifo)
        except ValueError as exc:
            assert "bežný súbor" in str(exc), exc
        else:
            assert False, "FIFO nesmie byť vstupom"

        expired_root = root / "expired"
        expired_root.mkdir()
        for quotes in b.markets["h2h"].values():
            quotes[0].expires = AT - 1
        (expired_root / "request").touch()
        assert scan_capture.capture([[a], [b]], AT, root=expired_root)
        expired = scan_capture.replay(expired_root / "prematch.jsonl")
        assert expired["match"]["groups"] == 1 and expired["engine"]["confirmed"] == 0, expired


def run() -> None:
    test_frozen_clock_is_deterministic()
    test_flip_votes_only_with_fresh_quotes()
    test_match_invalid_counts_keep_reason()
    test_market_reasons_in_stats()
    test_funnel_counts_and_reasons()
    test_as_of_never_looks_ahead()
    test_live_shadows_prematch_per_phase()
    test_funnel_reference_only_is_provisional()
    test_one_shot_scan_capture()
    print("scanner_funnel_tests: OK")


if __name__ == "__main__":
    run()
