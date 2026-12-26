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


def _different_native_selections_have_distinct_keys():
    keys = []
    for market_id, selection_id in (("m/x", "y"), ("m", "x/y")):
        fixtures = _duo()
        fx = fixtures["AlphaSK"]
        market, = fx.markets
        home, away = market.selections
        fixtures["AlphaSK"] = replace(fx, markets=(replace(market, id=market_id,
            selections=(replace(home, id=selection_id), away)),))
        _, evidence, _, _, sb = _case(fixtures)
        assert publication.validate(sb, evidence, NOW) is None
        keys.append(sb.key)
    assert keys[0] != keys[1]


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


def _current_strict_confirmation():
    from .ingestion.contract import market_confirmed_at

    fixtures, evidence, _, _, sb = _case(_duo(), tokens={"AlphaSK": TOKEN, "BetaSK": TOKEN})
    original = fixtures["AlphaSK"]

    def validate(alpha):
        def current(book, source, fid, now, *, market_id):
            return (alpha if book == "AlphaSK" else fixtures[book]), NOW + 400, TOKEN
        return publication.validate(sb, evidence, NOW, current=current)

    # Tieto tvary už odmieta bridge; publikácia ich nesmie znovu otvoriť.
    for changed in (
        replace(original, confirmed_at=NOW, extra={"header_only_confirm": True}),
        replace(original, confirmed_at=NOW, markets=(
            replace(original.markets[0], extra={"confirmed_by_fixture": False}),)),
        replace(original, confirmed_at=NOW, markets=(
            replace(original.markets[0], extra={"unconfirmed": True}),)),
    ):
        assert validate(changed) == "native_unconfirmed"

    # Explicitné a vlastné potvrdenie trhu ostáva platné aj pri neúplnej hlavičke.
    assert validate(replace(original, confirmed_at=NOW)) is None
    explicit = replace(original, complete=False, confirmed_at=NOW, markets=(
        replace(original.markets[0], extra={"confirmed_by_fixture": True}),))
    assert validate(explicit) is None
    own = replace(original, complete=False, confirmed_at=NOW, extra={"header_only_confirm": True}, markets=(
        replace(original.markets[0], confirmed_at=NOW),))
    assert validate(own) is None
    own_market_header = replace(original, complete=False, confirmed_at=NOW, markets=(
        replace(original.markets[0], confirmed_at=NOW,
                extra={"header_only_confirm": True, "confirmed_by_fixture": True}),))
    assert market_confirmed_at(own_market_header, own_market_header.markets[0], strict=True) == (NOW, "market")
    assert validate(own_market_header) is None
    assert sb.identity_verified

    # LIVE má mimo PREMATCH strict politiky pôvodné správanie.
    live_fixtures = {book: replace(fx, live=True) for book, fx in _duo().items()}
    live_fixtures, live_evidence, _, _, live_sb = _case(
        live_fixtures, tokens={"AlphaSK": TOKEN, "BetaSK": TOKEN})
    live_original = live_fixtures["AlphaSK"]

    def validate_live(alpha):
        def current(book, source, fid, now, *, market_id):
            return (alpha if book == "AlphaSK" else live_fixtures[book]), NOW + 400, TOKEN
        return publication.validate(live_sb, live_evidence, NOW, current=current)

    assert validate_live(replace(live_original, complete=False, confirmed_at=NOW)) is None
    live_market_header = replace(live_original, complete=False, confirmed_at=NOW, markets=(
        replace(live_original.markets[0],
                extra={"header_only_confirm": True, "confirmed_by_fixture": True}),))
    assert validate_live(live_market_header) is None
    assert live_sb.identity_verified

    # Strict PREMATCH nesmie zdediť čerstvosť hlavičky bez dôveryhodného potvrdenia daného trhu.
    changed = {
        "incomplete": replace(original, complete=False, confirmed_at=NOW),
        "partial": replace(original, complete=False, confirmed_at=NOW, observed_at=NOW,
                           extra={"partial_overview": True}),
        "market_header": replace(original, confirmed_at=NOW, markets=(
            replace(original.markets[0], extra={"header_only_confirm": True}),)),
        "market_header_explicit": replace(original, confirmed_at=NOW, markets=(
            replace(original.markets[0],
                    extra={"header_only_confirm": True, "confirmed_by_fixture": True}),)),
        "observed_mismatch": replace(original, confirmed_at=NOW, observed_at=NOW, markets=(
            replace(original.markets[0], observed_at=NOW - 1),)),
    }
    for label, fx in changed.items():
        reason = validate(fx)
        assert (reason, sb.identity_verified) == ("native_unconfirmed", False), (
            label, reason, sb.identity_verified)
        assert market_confirmed_at(fx, fx.markets[0], strict=True) == (None, "unconfirmed"), label
    print("publication: strict potvrdenie aktuálneho trhu OK")


def _current_source_namespace():
    fixtures, evidence, _, _, sb = _case(_duo(), tokens={book: TOKEN for book in _duo()})
    # V Inspectore môže doplnkový prúd dodať trh pod rovnakým fixture ID. Jeho natívne
    # mená nemajú právo požičať si overené aliasy prúdu, ktorý dodal hlavičku.
    leg = sb.legs[0]
    leg.quote.trace = leg.quote.trace.replace(SOURCE + "|", "other|")
    def current(book, src, fid, now, *, market_id):
        return fixtures[book], NOW + 400, TOKEN
    assert publication.validate(sb, evidence, NOW, current=current) is not None
    assert not sb.identity_verified


def _registry_changes_between_publications():
    from contextlib import closing
    from unittest.mock import patch
    from . import config, main
    from .ingestion import runtime

    odds = OddsStore(lambda: NOW, identity_index=True)
    with tempfile.TemporaryDirectory() as td, closing(MatchStore(str(Path(td) / "registry"))) as registry, \
            patch.object(config, "MATCH_STORE_FILE", str(registry._file)), patch.object(runtime, "STORE", odds), \
            patch("time.time", return_value=NOW):
        sources = []
        for book, fx in _duo().items():
            odds.apply(Batch(book, SOURCE, "epoch", 0, SNAPSHOT, NOW, Health(True, "up"), fixtures=(fx,)))
            sources.append(bridge.export(odds, book, False, NOW)[0])
            for kind, key in (("competition", fx.competition_id), ("participant", "alpha one"),
                              ("participant", "alpha two")):
                registry.record_verified_binding(kind, book, SOURCE, fx.sport, key, key,
                                                 provenance="reviewed fixture", author="test")
        evidence, allowed = main.evidence_snapshot(), main._publication_guard(600)
        groups = matcher.resolve_verified(sources, evidence=evidence).confirmed
        sb, = arbitrage.find_surebets(groups, 100, 1, now=NOW)
        assert allowed(sb)
        registry.revoke_verified_binding("participant", "AlphaSK", SOURCE, "tennis", "alpha one",
                                         author="test", reason="homonym")
        assert not allowed(sb) and not sb.identity_verified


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
    from math import nextafter, inf
    fixtures = {b: replace(f, start=nextafter(f.start, inf)) for b, f in _duo().items()}
    fixtures, evidence, _, event, _ = _case(fixtures)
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
    # Dva rôzne natívne časy sa môžu zaokrúhliť na ten istý Python datetime.
    other = replace(fixtures["BetaSK"], start=START)
    inputs = [[_native(fixtures["AlphaSK"], "AlphaSK")], [_native(other, "BetaSK")]]
    assert not any(len(g.members) > 1 for g in matcher.resolve_verified(inputs, evidence=evidence).confirmed)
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
    # Konkurenčná hlavička môže existovať iba v novšom katalógu, trhy nesie iný čas.
    competing = replace(fx, id="competing", start=START - 3600,
                        identity_extra_headers=((fx.sport, fx.start, fx.home, fx.away, fx.competition),))
    snapshot("AlphaSK", SOURCE, fx, competing, seq=3)
    assert not coherent()
    native = _native(competing, "AlphaSK")
    sources = [[_native(fx, "AlphaSK"), native], [_native(fixtures["BetaSK"], "BetaSK")]]
    assert not any(len(g.members) > 1 for g in matcher.resolve_verified(sources, evidence=evidence).confirmed)


def _incomplete_alternate_anchor():
    from .match_store import EvidenceRecord, EvidenceSnapshot
    fixtures = {b: replace(fx, refs={"sportradar": "62001"}) for b, fx in
                zip(("FortunaSK", "Tipos"), _duo().values())}
    records = tuple(EvidenceRecord("external", book, SOURCE, "tennis", ref, "event:62001",
                                   1., "namespace audit", "reviewer", NOW - 1, None, None, True)
                    for book, ref in (("FortunaSK", "sportradar:62001"), ("Tipos", "sportradar:62001"),
                                      ("NikeSK", "nike-betradar:302")))
    evidence = EvidenceSnapshot(NOW, True, records, frozenset())
    sources = [[_native(fx, book)] for book, fx in fixtures.items()]
    group = next(g for g in matcher.resolve_verified(sources, evidence=evidence).confirmed if len(g.members) == 2)
    store = OddsStore(lambda: NOW, identity_index=True)
    for book, fx in fixtures.items():
        assert store.apply(Batch(book, SOURCE, "test", 0, SNAPSHOT, NOW, Health(True, "connected", ttl=600),
                                 fixtures=(fx,))).status == APPLIED
    assert matcher.current_cohort(group, evidence, NOW, store.identity_candidates)
    competing = replace(fixtures["Tipos"], id="other", start=None, refs={"sportradar": "62002"},
                        identity_extra_refs=(("tennis", "sportradar", "62001"),))
    assert store.apply(Batch("Tipos", SOURCE, "test", 1, SNAPSHOT, NOW, Health(True, "connected", ttl=600),
                             fixtures=(fixtures["Tipos"], competing))).status == APPLIED
    assert not matcher.current_cohort(group, evidence, NOW, store.identity_candidates)

    # Legacy hlavný zápas môže mať iný šport. Použi scope samotného protitvrdenia.
    cross = replace(_fixture("NikeSK", "3", "Iný", "Zápas", 1.3, 1.3),
                    sport="icehockey", start=START + 3600,
                    identity_extra_refs=(("tennis", "nike-betradar", "302"),))
    cross_sources = [*sources, [bridge.native_event(cross, "NikeSK", SOURCE)]]
    assert not any(len(g.members) > 1 for g in
                   matcher.resolve_verified(cross_sources, evidence=evidence).confirmed)
    clean_store = OddsStore(lambda: NOW, identity_index=True)
    for book, fx in fixtures.items():
        assert clean_store.apply(Batch(book, SOURCE, "test", 0, SNAPSHOT, NOW, Health(True, "connected", ttl=600),
                                       fixtures=(fx,))).status == APPLIED
    assert matcher.current_cohort(group, evidence, NOW, clean_store.identity_candidates)
    for seq, fx in enumerate((cross, replace(cross, start=None))):
        assert clean_store.apply(Batch("NikeSK", SOURCE, "test", seq, SNAPSHOT, NOW, Health(True, "connected", ttl=600),
                                       fixtures=(fx,))).status == APPLIED
        assert not matcher.current_cohort(group, evidence, NOW, clean_store.identity_candidates)


def _anchorless_market_carrier():
    from .match_store import EvidenceSnapshot
    fixtures = {b: replace(fx, refs={"sportradar": "62001"}) for b, fx in
                zip(("FortunaSK", "Tipos"), _duo().values())}
    evidence = EvidenceSnapshot(NOW, True, (), frozenset())
    sources = [[_native(fx, book, token=TOKEN)] for book, fx in fixtures.items()]
    groups = matcher.resolve_verified(sources, evidence=evidence).confirmed
    sb, = arbitrage.find_surebets(groups, 100., 1., now=NOW)
    leg = next(l for l in sb.legs if l.bookmaker == "FortunaSK")
    leg.quote.trace = leg.quote.trace.replace(SOURCE + "|", "browser-prematch|")
    def current(book, src, fid, now, *, market_id):
        return fixtures[book], NOW + 300, TOKEN
    assert publication.validate(sb, evidence, NOW, current=current) is None
    fixtures["FortunaSK"] = replace(fixtures["FortunaSK"], refs={})
    assert publication.validate(sb, evidence, NOW, current=current) is not None


def _disjoint_market_carriers():
    from .match_store import EvidenceRecord, EvidenceSnapshot
    fixtures = {b: replace(fx, refs={"x": "42", "y": "73"}) for b, fx in _duo().items()}
    rows = tuple(EvidenceRecord("external", b, src, "tennis", ns, ns, 1., "namespace audit",
                                "reviewer", NOW - 1, NOW + 17 if src == "other" else None, None, True) for b in fixtures
                 for src in (SOURCE, "other") for ns in ("x", "y"))
    evidence = EvidenceSnapshot(NOW, True, rows, frozenset())
    group, = matcher.resolve_verified([[_native(fx, b, token=TOKEN)] for b, fx in fixtures.items()],
                                      evidence=evidence).confirmed
    sb, = arbitrage.find_surebets([group], 100., 1., now=NOW)
    for leg in sb.legs:
        leg.quote.trace = leg.quote.trace.replace(SOURCE + "|", "other|")
    def current(book, src, fid, now, *, market_id):
        return fixtures[book], NOW + 300, TOKEN
    fixtures["AlphaSK"] = replace(fixtures["AlphaSK"], refs={"x": "42"})
    assert publication.validate(sb, evidence, NOW, current=current) is None
    assert sb.identity_valid_until == NOW + 17
    assert publication.validate(sb, evidence, NOW + 17, current=current) == "identity_expired"
    fixtures["BetaSK"] = replace(fixtures["BetaSK"], refs={"y": "73"})
    assert publication.validate(sb, evidence, NOW, current=current) is not None


def _source_scoped_participant_ids():
    from .match_store import EvidenceRecord, EvidenceSnapshot

    left = replace(_duo()["AlphaSK"], participant_ids=("10", "20"))
    right = replace(_duo()["BetaSK"], home="Druhý", away="Prvý", participant_ids=("10", "20"))
    inputs = [[_native(left, "AlphaSK")], [_native(right, "BetaSK")]]
    def binding(book, kind, native, canonical):
        return EvidenceRecord(kind, book, SOURCE, "tennis", native, canonical, 1., "labelled roster",
                              "reviewer", NOW - 1, None, None, True)
    comps = [binding(b, "competition", "atp-1", "tournament") for b in ("AlphaSK", "BetaSK")]
    rows = comps + [binding(b, "participant_id", i, p) for b, i, p in
                    (("AlphaSK", "10", "p1"), ("AlphaSK", "20", "p2"),
                     ("BetaSK", "10", "p2"), ("BetaSK", "20", "p1"))]
    def resolve(data, records):
        evidence = EvidenceSnapshot(NOW, True, tuple(records), frozenset())
        return [g for g in matcher.resolve_verified(data, evidence=evidence).confirmed if len(g.members) > 1]
    assert not resolve(inputs, comps)  # rovnaké čísla nie sú spoločný menný priestor
    group, = resolve(inputs, rows)
    assert group.orient == {"AlphaSK:1": "same", "BetaSK:2": "swapped"}
    assert not resolve(inputs, rows + [binding("BetaSK", "participant", "druhý", "other")])
    # Konflikt v tretej hlavičke: žiadna z čisto menovej ani čisto ID verzie nemá obe strany,
    # ale jedna strana podľa mena a druhá podľa ID tvoria presne pôvodnú dvojicu.
    third = replace(right, id="3", home="New Name", away="New Other")
    conflicting = rows + [binding("Third", k, raw, canon) for k, raw, canon in (
        ("participant", "new name", "p1"), ("participant_id", "10", "x"),
        ("participant", "new other", "y"), ("participant_id", "20", "p2"))]
    assert not resolve([*inputs, [_native(third, "Third")]], conflicting)
    both_names = [binding("Third", k, raw, canon) for k, raw, canon in (
        ("participant", "new name", "p1"), ("participant_id", "10", "p1"),
        ("participant", "new other", "p1"), ("participant_id", "20", "p2"))]
    assert not resolve([*inputs, [_native(third, "Third")]], rows + both_names)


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
    _different_native_selections_have_distinct_keys()
    _swapped_member()
    _current_checks()
    _current_strict_confirmation()
    _current_source_namespace()
    _anchorless_market_carrier()
    _disjoint_market_carriers()
    _registry_changes_between_publications()
    _bad_proofs()
    _expiry()
    _current_competitors()
    _incomplete_alternate_anchor()
    _source_scoped_participant_ids()
    _tracking()
