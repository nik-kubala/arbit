"""Testy kotiev párovania (WP2.A, plán 6.A/8.1): spojenie zápasov rôznych stávkoviek
podľa spoločného menovaného ID tretej strany (menný priestor -> ID, napr. sportradar).

Tier 1 rozhoduje len IDENTITU; orientácia strana sa odvodzuje z účastníkov s vlastnou
maržou (tu len náznak pre resolve()). Sanity: rovnaký šport a fáza, začiatok v okne
športu, žiadny konflikt účastníkov – zlyhanie = AMBIGUOUS s dôvodom anchor_conflict,
nikdy MATCH. Duplicitné ID v rámci jednej stávkovky kotvu ruší celú.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from . import anchors
from .models import Event

T0 = datetime(2030, 1, 1, 18, 0, tzinfo=timezone.utc)


def _ev(book: str, fid: str, home: str, away: str, refs: dict | None = None,
        sport: str = "soccer", dt: float = 0, live: bool = False,
        start_real: bool = False, league: str = "") -> Event:
    return Event(f"{book}:{fid}", sport, league, home, away, T0 + timedelta(minutes=dt),
                 live=live, start_real=start_real, refs=dict(refs or {}))


def _snapshot(events: list[Event]) -> list:
    return [(e.id, e.home, e.away, e.start, e.live, e.start_real, dict(e.refs), e.league) for e in events]


def test_anchor_join() -> None:
    """Spoločné ID tretej strany spája zápasy dvoch stávkoviek; výsledok je MATCH."""
    a = _ev("Tipos", "2973805", "Bosna a Hercegovina", "Rumunsko", {"sportradar": "68932630"})
    b = _ev("Synottip", "58601", "Bosna a Hercegovina", "Rumunsko", {"sportradar": "68932630"})
    out = anchors.anchor_pairs([a, b])
    assert len(out) == 1
    an = out[0]
    # pár (a, b) je zoradený podľa stávkovky; ID oboch strán musia sedieť
    assert {an.a.id, an.b.id} == {"Tipos:2973805", "Synottip:58601"}
    assert an.namespace == "sportradar" and an.ref == "68932630"
    assert an.outcome == "match" and an.reason is None
    assert an.orientation == "same"


def test_anchor_three_books_all_pairs() -> None:
    """Tri stávkovky s tým istým ID -> všetky medziknižné páry (3), nie len jeden."""
    evs = [_ev(f"B{i}", f"f{i}", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "99"}) for i in range(3)]
    out = anchors.anchor_pairs(evs)
    assert sorted((x.a.id, x.b.id) for x in out) == [("B0:f0", "B1:f1"), ("B0:f0", "B2:f2"), ("B1:f1", "B2:f2")]


def test_anchor_sanity_fail_sport() -> None:
    """Rovnaké ID, iný šport = konflikt kotvy -> AMBIGUOUS, nikdy MATCH."""
    a = _ev("Tipos", "1", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "1"})
    b = _ev("FortunaSK", "2", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "1"}, sport="icehockey")
    out = anchors.anchor_pairs([a, b])
    assert len(out) == 1 and out[0].outcome == "ambiguous" and out[0].reason == "anchor_conflict"


def test_anchor_sanity_fail_phase() -> None:
    """Rovnaké ID, prematch vs LIVE -> AMBIGUOUS (rôzna fáza = iný dôkaz)."""
    a = _ev("Tipos", "1", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "1"})
    b = _ev("Synottip", "2", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "1"}, live=True, start_real=True)
    out = anchors.anchor_pairs([a, b])
    assert out[0].outcome == "ambiguous" and out[0].reason == "anchor_conflict"


def test_anchor_sanity_fail_time_window() -> None:
    """Rovnaké ID, začiatok mimo okna športu (futbal 3 h) -> AMBIGUOUS."""
    a = _ev("Tipos", "1", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "1"}, dt=0)
    b = _ev("Synottip", "2", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "1"}, dt=360)
    out = anchors.anchor_pairs([a, b])
    assert out[0].outcome == "ambiguous" and out[0].detail == "time_window"


def test_anchor_sanity_fail_names() -> None:
    """Rovnaké ID, úplne cudzie mená = bookmaker prilepil nesprávne ID -> AMBIGUOUS."""
    a = _ev("Tipos", "1", "Liverpool", "West Ham United", {"sportradar": "1"})
    b = _ev("Synottip", "2", "Real Madrid", "Barcelona", {"sportradar": "1"})
    out = anchors.anchor_pairs([a, b])
    assert out[0].outcome == "ambiguous" and out[0].detail == "names"


def test_anchor_sanity_fail_squad_class() -> None:
    """Rovnaké ID, juniori proti seniorom = známy konflikt triedy -> AMBIGUOUS."""
    a = _ev("Tipos", "1", "Slavia Praha U21", "Sparta Praha", {"sportradar": "1"})
    b = _ev("Synottip", "2", "Slavia Praha", "Sparta Praha", {"sportradar": "1"})
    out = anchors.anchor_pairs([a, b])
    assert out[0].outcome == "ambiguous" and out[0].detail == "squad_class"


def test_anchor_live_window_only_with_real_start() -> None:
    """LIVE bez reálneho začiatku (legacy si ho vymýšľa): okno sa neuplatní -> kotva platí."""
    a = _ev("Tipos", "1", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "1"}, dt=0, live=True)
    b = _ev("Synottip", "2", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "1"},
            dt=300, live=True)
    out = anchors.anchor_pairs([a, b])
    assert out[0].outcome == "match"
    # reálny začiatok na oboch stranách -> okno platí a 5 h je mimo
    b.start_real = True
    a.start_real = True
    out = anchors.anchor_pairs([a, b])
    assert out[0].outcome == "ambiguous" and out[0].detail == "time_window"


def test_anchor_duplicate_ref_one_book() -> None:
    """ID zdieľané dvomi RÔZNYMI zápasmi jednej stávkovky = nejednoznačné, žiadna kotva."""
    a1 = _ev("Tipos", "f1", "Liverpool", "West Ham United", {"sportradar": "99"})
    a2 = _ev("Tipos", "f2", "Real Madrid", "Barcelona", {"sportradar": "99"})
    b = _ev("Synottip", "f3", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "99"})
    assert anchors.anchor_pairs([a1, a2, b]) == []


def test_anchor_same_fixture_listed_twice_still_anchors() -> None:
    """Ten istý zápas (rovnaké ID) uvedený dvakrát v zdroji nie je duplicita zápasu."""
    a = _ev("Tipos", "f1", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "99"})
    b = _ev("Synottip", "f3", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "99"})
    out = anchors.anchor_pairs([a, a, b])
    assert len(out) == 1 and out[0].outcome == "match"


def test_anchor_distinct_namespaces_never_join() -> None:
    """Rôzne menné priestory sa nikdy nespájajú (plán 13.3/2: nerovnosť je [U])."""
    a = _ev("Tipos", "1", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "123"})
    b = _ev("FortunaSK", "2", "Slovan Bratislava", "Spartak Trnava", {"fortuna": "123"})
    out = anchors.anchor_pairs([a, b])
    assert out == []


def test_anchor_no_refs_no_pairs() -> None:
    """Zápasy bez refs sa do kotiev nedostanú (aj keď sú inak identické)."""
    a = _ev("Tipos", "1", "Slovan Bratislava", "Spartak Trnava")
    b = _ev("Synottip", "2", "Slovan Bratislava", "Spartak Trnava")
    assert anchors.anchor_pairs([a, b]) == []


def test_anchor_orientation_hint() -> None:
    """Orientácia je len náznak z účastníkov: same / swapped / unknown; identita je
    rozhodnutá ID, preto unknown nezmení výsledok páru."""
    same = anchors.anchor_pairs([
        _ev("Tipos", "1", "Bayern München", "Baskonia", {"sportradar": "5"}),
        _ev("Synottip", "2", "Bayern München", "Baskonia", {"sportradar": "5"})])
    assert same[0].orientation == "same" and same[0].outcome == "match"
    swapped = anchors.anchor_pairs([
        _ev("Tipos", "1", "Bayern München", "Baskonia", {"sportradar": "5"}),
        _ev("Synottip", "2", "Baskonia", "Bayern München", {"sportradar": "5"})])
    assert swapped[0].orientation == "swapped" and swapped[0].outcome == "match"
    unknown = anchors.anchor_pairs([
        _ev("Tipos", "1", "Bayern München", "Baskonia", {"sportradar": "5"}),
        _ev("Synottip", "2", "Baskonia", "Bayern München", {"sportradar": "5"}),
        _ev("FortunaSK", "3", "Baskonia", "Bayern München", {"sportradar": "5"})])
    assert {x.orientation for x in unknown} == {"same", "swapped"}


def test_anchor_does_not_mutate_inputs() -> None:
    """Vstupné zápasy (cache zdrojov) ani ich refs sa nesmú zmeniť."""
    evs = [
        _ev("Tipos", "1", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "7"}),
        _ev("Synottip", "2", "Slovan Bratislava", "Spartak Trnava", {"sportradar": "7"})]
    before = _snapshot(evs)
    anchors.anchor_pairs(evs)
    assert _snapshot(evs) == before


def test_anchor_unverified_namespace_pair_stays_separate() -> None:
    """Fortuna vs Tipos: rovnaké ČÍSLO v rozdielnych menných priestoroch sa nikdy
    nespojí (plán 13.3/2: zhoda priestorov je [U], preto Fortuna má vlastný)."""
    a = _ev("FortunaSK", "ufo:mtch:1xn-022", "Seattle Kraken", "Carolina Hurricanes",
            {"fortuna_sportradar": "68932630"}, sport="icehockey")
    b = _ev("Tipos", "2973805", "Bosna a Hercegovina", "Rumunsko", {"sportradar": "68932630"})
    c = _ev("Synottip", "58601", "Bosna a Hercegovina", "Rumunsko", {"sportradar": "68932630"})
    out = anchors.anchor_pairs([a, b, c])
    # lenTipos×Synottip sa spoja; Fortuna má vlastný priestor – číselná kolízia kotvu nedá
    assert len(out) == 1 and {out[0].a.id, out[0].b.id} == {"Tipos:2973805", "Synottip:58601"}
    assert out[0].namespace == "sportradar"


def test_recorded_namespace_isolation() -> None:
    """Adaptéry exportujú oprávnené priestory: Tipos športradar, Fortuna vlastný
    (fortuna_sportradar); nič iného dnes nikto nevie doložiť."""
    from surebet.bookmakers.fortuna.tests import recorded as fortuna_rec
    from surebet.bookmakers.tipos.tests import recorded as tipos_rec
    fortuna_ns = {ns for label, fx in fortuna_rec() for f in fx for ns in f.refs}
    assert fortuna_ns <= {"fortuna_sportradar"}, fortuna_ns
    assert any(f.refs for label, fx in fortuna_rec() for f in fx)          # nie je len deklarácia
    tipos_ns = {ns for label, fx in tipos_rec() for f in fx for ns in f.refs}
    assert tipos_ns <= {"sportradar"}, tipos_ns


def run() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
    print(f"anchors: OK – {len(tests)} scenárov")


if __name__ == "__main__":
    run()
