"""Testy publikačnej brány (`publication.validate`): dôkaz skupiny, presný kurz každej nohy,
transformácia trhu pri prehodených stranách, spojitosť aktuálneho stavu a stabilný kľúč overeného tipu.

Testy používajú natívne `Fixture`, dočasný register a pri kontrole konkurentov skutočný `OddsStore`.
Beží: `python -m surebet.tests`.
"""
from __future__ import annotations

import tempfile
from dataclasses import replace
from pathlib import Path

from . import arbitrage, matcher, publication
from .ingestion import bridge
from .ingestion.contract import (
    NOT_APPLICABLE, SNAPSHOT, SUSPENDED, WINNER, Batch, Fixture, Health, Market, Selection, Semantics,
)
from .ingestion.store import APPLIED, OddsStore
from .match_store import MatchStore, evidence_snapshot
from .identity import exact_name
from .models import Leg, Surebet

NOW = 1_800_000_000.0
START = NOW + 7200
SOURCE = "prematch"
TOKEN = ("store-1", 3, 7)


def _fixture(book, fid, home, away, home_price, away_price, *, start=START):
    """Jeden tenisový zápas jednej stávkovky s dvojcestným víťazom a natívnymi ID trhu/výberov."""
    return Fixture(id=fid, name=f"{home} - {away}", sport_raw="tennis", confirmed_at=NOW - 5, max_age=600,
                   markets=(Market(f"{book}-m1", f"{book} víťaz",
                                   (Selection(f"{book}-home", home, home_price, role="home"),
                                    Selection(f"{book}-away", away, away_price, role="away")),
                                   semantics=Semantics(WINNER, 2, scope=NOT_APPLICABLE)),),
                   sport="tennis", competition="ATP", competition_id="atp-1",
                   home=home, away=away, start=start, url=f"https://example.test/{fid}")


def _native(fx, book, *, token=None):
    """Natívny zápas presne cestou mosta (trace, expires, ref aj token spojitosti)."""
    return bridge._event(fx, SOURCE, book, NOW, bridge.Report(book, fx.live, NOW), token=token)


def _case(fixtures: dict, *, tokens: dict | None = None, valid_until: float | None = None):
    """(fixtures, evidence, natives, skupina, tip) z reálneho registra, resolvera a hľadania."""
    tokens = tokens or {}
    natives = [_native(fx, book, token=tokens.get(book)) for book, fx in fixtures.items()]
    with tempfile.TemporaryDirectory(prefix="pub-gate-") as td:
        path = Path(td) / "registry.sqlite3"
        store = MatchStore(path=str(path))
        for book in fixtures:
            store.record_verified_binding("competition", book, SOURCE, "tennis", "atp-1", "atp-1",
                                          provenance="publication_tests", author="test",
                                          valid_until=valid_until)
            for name in ("Alpha One", "Alpha Two"):
                native = exact_name(name)
                store.record_verified_binding("participant", book, SOURCE, "tennis", native, native,
                                              provenance="publication_tests", author="test")
        store.close()
        evidence = evidence_snapshot(path=path, now=NOW)
        assert evidence.available
        groups = [ev for ev in matcher.resolve_verified([[n] for n in natives], evidence=evidence).confirmed
                  if len(ev.members) >= 2]
        assert len(groups) == 1, [ev.members for ev in groups]
        tips = arbitrage.find_surebets([groups[0]], 100.0, 1.0)
        assert len(tips) == 1, [(t.market, t.profit_pct) for t in tips]
    return fixtures, evidence, natives, groups[0], tips[0]


def _duo(extra_founder=False):
    fixtures = {"AlphaSK": _fixture("AlphaSK", "1", "Alpha One", "Alpha Two", 2.1, 1.8),
                "BetaSK": _fixture("BetaSK", "2", "Alpha One", "Alpha Two", 1.8, 2.1)}
    if extra_founder:      # tretia kniha s lexikograficky skorším ID a prehodenými stranami = iný zakladateľ
        fixtures["AaaSK"] = _fixture("AaaSK", "0", "Alpha Two", "Alpha One", 1.3, 1.3)
    return fixtures


def _happy_path():
    fixtures, evidence, natives, group, sb = _case(_duo())
    legacy = sb.key
    assert publication.validate(sb, evidence, NOW) is None
    assert sb.identity_verified and sb.key.startswith("ver:") and sb.key != legacy
    assert sb.identity_valid_until == NOW - 5 + 600            # najbližší zdroj/vek kurzu, začiatok je neskôr
    by_book = {leg.bookmaker: leg for leg in sb.legs}
    assert set(by_book) == {"AlphaSK", "BetaSK"}
    fields = publication.native_fields(by_book["AlphaSK"])
    quote = by_book["AlphaSK"].quote
    assert fields == {"source": SOURCE, "fixture": "1", "market_id": "AlphaSK-m1",
                      "selection_id": quote.trace.split("|")[2], "trace": quote.trace, "expires": quote.expires}
    assert publication.native_fields(Leg("home", "AlphaSK", 2.1, 10.0)) == {}
    # ten istý tip sa po pridaní skoršieho zakladateľa (skupina sa otočí) nesmie stať novým kľúčom
    _, evidence3, _n, _g, sb3 = _case(_duo(extra_founder=True))
    assert publication.validate(sb3, evidence3, NOW) is None
    assert sb3.key == sb.key, (sb.key, sb3.key)
    print("publication: overený tip, natívne polia aj kľúč nezávislý od zakladateľa OK")


def _swapped_member():
    fixtures = {"AlphaSK": _fixture("AlphaSK", "1", "Alpha One", "Alpha Two", 2.1, 1.8),
                "BetaSK": _fixture("BetaSK", "2", "Alpha Two", "Alpha One", 2.1, 1.8)}
    _f, evidence, _n, _g, sb = _case(fixtures)
    assert publication.validate(sb, evidence, NOW) is None
    leg = next(l for l in sb.legs if l.bookmaker == "BetaSK")
    assert leg.quote.trace.endswith("|BetaSK-m1|BetaSK-home")     # natívna noha prehodená do poradia skupiny
    print("publication: prehodené strany člena (transformácia trhu aj výberu) OK")


def _current_checks():
    fixtures, evidence, _natives, _group, sb = _case(_duo(), tokens={"AlphaSK": TOKEN, "BetaSK": TOKEN})

    def current(book, source, fid, now, *, market_id, deadline=NOW + 400, token=TOKEN):
        assert market_id == f"{book}-m1"
        return fixtures[book], deadline, token

    assert publication.validate(sb, evidence, NOW, current=current) is None
    assert sb.identity_valid_until == NOW + 400
    assert publication.validate(sb, evidence, NOW, current=lambda b, s, f, n, **kw: (fixtures[b], None, ("store-1", 3, 8))) \
        == "continuity_changed"
    assert publication.validate(sb, evidence, NOW, current=lambda b, s, f, n, **kw: (fixtures[b], None, None)) \
        == "continuity_unverified"
    assert publication.validate(sb, evidence, NOW) is None          # offline dôkaz token spojitosti nepotrebuje
    fx = fixtures["AlphaSK"]
    stale = lambda b, s, f, n, **kw: (fixtures[b], NOW - 1, TOKEN)
    assert publication.validate(sb, evidence, NOW, current=stale) == "native_stale"
    assert publication.validate(sb, evidence, NOW, current=lambda b, s, f, n, **kw: None) == "native_unavailable"
    moved = replace(fx, home="Cudzí", away="Tím")
    assert publication.validate(sb, evidence, NOW, current=lambda b, s, f, n, **kw: (moved, None, TOKEN)) \
        == "native_header"
    market = replace(fx.markets[0], status=SUSPENDED)
    stopped = replace(fx, markets=(market,))
    assert publication.validate(sb, evidence, NOW, current=lambda b, s, f, n, **kw: (stopped, None, TOKEN)) \
        == "native_market_suspended"
    dearer = replace(fx, markets=(replace(fx.markets[0],
                                          selections=tuple(replace(s, price=3.3) for s in fx.markets[0].selections)),))
    assert publication.validate(sb, evidence, NOW, current=lambda b, s, f, n, **kw: (dearer, None, TOKEN)) \
        == "native_price"
    print("publication: aktuálny stav zdroja, token spojitosti, cena a stav trhu OK")


def _bad_proofs():
    fixtures, evidence, natives, group, sb = _case(_duo())
    lone = natives[0]
    q = lone.markets["h2h"]["home"][0]
    solo = Surebet(lone, "h2h", 5.0, 100.0, [Leg("home", q.bookmaker, q.price, 100.0, quote=q)])
    assert publication.validate(solo, evidence, NOW) == "identity_unverified"
    assert publication.validate(sb, evidence, NOW + 10_000) == "started"       # PREMATCH po začiatku

    leg = sb.legs[0]
    member = f"{leg.quote.bookmaker}:{leg.quote.ref}"
    proof = group.identity_proof
    saved = proof.native[member]
    try:
        proof.native[member] = replace(saved, markets={})
        assert publication.validate(sb, evidence, NOW) == "native_missing"    # dôkaz bez kurzov, bez current
        proof.native[member] = replace(saved, markets={
            key: {o: [x for x in qs if x is not leg.quote] for o, qs in outs.items()}
            for key, outs in saved.markets.items()})
        assert publication.validate(sb, evidence, NOW) == "native_provenance"
    finally:
        proof.native[member] = saved

    unquoted = Surebet(sb.event, sb.market, sb.profit_pct, sb.total_stake,
                       [Leg(l.outcome, l.bookmaker, l.price, l.stake) for l in sb.legs])
    assert publication.validate(unquoted, evidence, NOW) == "leg_unquoted"
    copied = Surebet(sb.event, sb.market, sb.profit_pct, sb.total_stake,
                     [Leg(l.outcome, l.bookmaker, l.price, l.stake, quote=replace(l.quote)) for l in sb.legs])
    assert publication.validate(copied, evidence, NOW) == "quote_not_merged"
    assert publication.validate(sb, evidence, NOW + 1000, max_age=300) == "quote_stale"
    print("publication: chýbajúci dôkaz, pôvod, presný objekt kurzu aj čerstvosť OK")


def _expiry():
    fixtures, evidence, _n, _g, sb = _case(_duo(), valid_until=NOW + 100)
    assert publication.validate(sb, evidence, NOW) is None
    assert sb.identity_valid_until == NOW + 100
    assert publication.validate(sb, evidence, NOW + 150) == "identity_expired"
    # začiatok PREMATCH zápasu je strop platnosti overenia
    early = {"AlphaSK": _fixture("AlphaSK", "1", "Alpha One", "Alpha Two", 2.1, 1.8, start=NOW + 300),
             "BetaSK": _fixture("BetaSK", "2", "Alpha One", "Alpha Two", 1.8, 2.1, start=NOW + 300)}
    _f, evidence2, _n2, _g2, sb2 = _case(early)
    assert publication.validate(sb2, evidence2, NOW) is None
    assert sb2.identity_valid_until == NOW + 300
    print("publication: strop platnosti (register aj začiatok zápasu) OK")


def _current_competitors():
    fixtures, evidence, _, event, _ = _case(_duo())
    store = OddsStore(lambda: NOW, identity_index=True)

    def snapshot(book, source, *rows, seq=0, usable=True):
        assert store.apply(Batch(book, source, "test", seq, SNAPSHOT, NOW,
                                 Health(usable, "connected" if usable else "stale", ttl=600),
                                 fixtures=rows)).status == APPLIED

    for book, fx in fixtures.items():
        snapshot(book, SOURCE, fx)
    def coherent():
        return matcher.current_cohort(event, evidence, NOW, store.identity_candidates)
    assert coherent()
    # Rovnaké ceny zostávajú, ale tou istou stávkovkou ponúkaný druhý zápas robí priradenie sporným.
    fx = fixtures["AlphaSK"]
    snapshot("AlphaSK", SOURCE, fx, replace(fx, id="competing"), seq=1)
    assert not coherent()
    snapshot("AlphaSK", SOURCE, fx, seq=2)
    assert coherent()
    # Mladšia kópia bez úplných trhov nesmie skryť protirečivé natívne hlavičky.
    snapshot("AlphaSK", "parallel", replace(fx, home="Iný hráč", confirmed_at=NOW, markets=()))
    assert not coherent()
    snapshot("AlphaSK", "parallel", seq=1, usable=False)
    assert coherent()


def _tracking():
    from unittest.mock import patch
    from .tracker import TipTracker, load

    _, evidence, _, _, sb = _case(_duo())
    assert publication.validate(sb, evidence, NOW) is None
    fixtures = _duo(extra_founder=True)
    _f, _e, _n, swapped, _sb = _case(fixtures)
    assert swapped.home == "Alpha Two"
    # Zakladateľ sa otočí. Pokles na pôvodnom natívnom výbere musí ukončiť ten istý tip.
    native = swapped.identity_proof.native["AlphaSK:1"]
    for outcomes in native.markets.values():
        for q in outcomes["home"]:
            q.price = 1.5
    with tempfile.TemporaryDirectory() as td, patch("surebet.tracker.time.time", return_value=NOW):
        path = Path(td) / "tips.jsonl"
        tracker = TipTracker(path)
        tracker.add(sb, live=False, sent_at=NOW - 10)
        tracker.update([swapped], False)
        (row,) = load(path)
        assert row["key"] == sb.key and row["alive_end"] is False
        assert any(leg["market_id"] == "AlphaSK-m1" for leg in row["legs"])



def run() -> None:
    _happy_path()
    _swapped_member()
    _current_checks()
    _bad_proofs()
    _expiry()
    _current_competitors()
    _tracking()
