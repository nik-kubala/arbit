"""12. 11. 2026: Rakúsko Ž – Japonsko Ž (Tipsport) vs. Japonsko – Rakúsko (Fortuna) – prehodené strany."""
from surebet.matcher import orientation


def test_women_marker_one_side_swapped():
    assert orientation("Rakúsko Ž", "Japonsko Ž", "Japonsko", "Rakúsko") == "swapped"


def test_women_marker_one_side_same():
    assert orientation("Japonsko Ž", "Rakúsko Ž", "Japonsko", "Rakúsko") == "same"


def test_plain_cases():
    assert orientation("Sparta Praha", "Slavia Praha", "Sparta Praha", "Slavia Praha") == "same"
    assert orientation("Slavia Praha", "Sparta Praha", "Sparta Praha", "Slavia Praha") == "swapped"
    assert orientation("Bayern München", "Dortmund", "Borussia Dortmund", "Bayern Munich") == "swapped"


def test_unclear_is_none():
    assert orientation("Liverpool", "Chelsea", "Arsenal", "Tottenham") is None


def test_overlay_keeps_sides(tmp_path, monkeypatch):
    """Čerstvé kurzy z tipsport.sk (Rakúsko Ž doma) sa zapíšu na správne strany zápasu Japonsko – Rakúsko."""
    import json, time
    from datetime import datetime, timezone
    from surebet import main
    from surebet.models import Event, Quote
    from surebet.providers import extension as ext
    d = tmp_path / "tipsport"
    d.mkdir()
    (d / "m8763082.json").write_text(json.dumps({"ts": time.time(), "data": {}}), encoding="utf-8")
    monkeypatch.setattr(ext, "ROOT", tmp_path)
    monkeypatch.setattr(ext, "tipsport_markets",
                        lambda raw, sport: ("Rakúsko Ž", "Japonsko Ž", {"h2h_regtime": {"home": 3.89, "draw": 3.92, "away": 1.77}}))
    main._TS_MARKETS.clear()
    link = "https://www.tipsport.sk/kurzy/zapas/hokej-rakusko-z-japonsko-z/8763082"
    ev = Event(id="f", sport="icehockey", home="Japonsko", away="Rakúsko", league="MS-ženy",
               start=datetime(2026, 11, 13, 10, tzinfo=timezone.utc))
    for o, p in (("home", 1.8), ("draw", 3.9), ("away", 3.8)):
        ev.add_quote("h2h_regtime", o, Quote("TipsportCZ", p, link, 0))
    main._tipsport_overlay([ev])
    got = {o: qs[0].price for o, qs in ev.markets["h2h_regtime"].items()}
    assert got == {"home": 1.77, "draw": 3.92, "away": 3.89}
