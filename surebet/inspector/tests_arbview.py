"""Behaviorálne testy karty Arbitráž: deterministický DOM test (Node VM) v balíku.

Browser smoke (Chrome for Testing) je EXPLICITNÝ opt-in, nikdy súčasť generického
`python -m surebet.tests`: `python -m surebet.inspector.test_arbview_browser_smoke --out-dir <externý adresár>`.
Dôkaz ide mimo balíka (napr. ~/Projekty/surebet-scanner-evidence/arb-integration-20261208/).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def test_native_event_urls() -> None:
    from dataclasses import replace
    from ..ingestion.contract import Fixture
    from .arb import _prematch_event_url

    def fx(fid, url=None, **kw):
        return Fixture(fid, "A - B", "soccer", 100, 120, url=url, **kw)

    fortuna = "https://www.ifortuna.sk/stavkovanie/futbal/international-13/liga-narodov/turecko-belgicko"
    tipsport = "https://www.tipsport.sk/kurzy/zapas/hadzana-viborg-z-esbjerg-z/8424987"
    stake = "https://stake.com/sports/soccer/england/premier-league/1797179400000-coventry-aston-villa"
    tournament = "c94f5db7-4fd2-4407-a4fc-9a4e807f0ea1"
    st = fx("ab37c2f5-997b-480e-aea4-7a893a9fcd62", stake, competition_id=tournament,
            extra={"tournament_path": "england/premier-league", "tournament_id": tournament},
            refs={"stake-slug": "1797179400000-coventry-aston-villa"})
    ti = fx("2968621", "https://tipkurz.etipos.sk/zapas/2968621",
            competition_id="xx153", extra={"category_id": "xx153"})
    sy = fx("3925289", competition_id="xx179", extra={"category_id": "xx179"})
    fo = fx("ufo:mtch:1xn-014", fortuna, extra={"kind": "PREMATCH"})
    for book, fixture, expected in (
        ("FortunaSK", fo, fortuna + "?filter=all&tab=offer"),
        ("NikeSK", fx("1019828022", "https://www.nike.sk/tipovanie/futbal"),
         "https://www.nike.sk/tipovanie/zapas/1019828022"),
        ("Tipos", ti, "https://tipkurz.etipos.sk/zapas/2968621cxx153"),
        ("Synottip", sy, "https://sport.synottip.sk/zapas/3925289cxx179"),
        ("Tipos", replace(ti, competition_id="2"), "https://tipkurz.etipos.sk/zapas/2968621cxx153"),
        ("Synottip", replace(sy, competition_id=None), "https://sport.synottip.sk/zapas/3925289cxx179"),
        ("Stake", st, stake),
        ("TipsportSK", fx("8424987", tipsport), tipsport),
    ):
        assert _prematch_event_url(book, fixture) == expected
        assert _prematch_event_url(book, replace(fixture, identity_conflict=True)) is None
        assert _prematch_event_url(book, replace(fixture, live=True)) is None
    for book, fixture in (
        ("FortunaSK", replace(fo, url=fortuna + "?legs=x")),
        ("FortunaSK", replace(fo, url="https://www.ifortuna.sk/stavkovanie/futbal")),
        ("NikeSK", fx("0")), ("NikeSK", fx("1", "https://www.nike.sk/tipovanie/zapas/2")),
        ("Tipos", replace(ti, url=ti.url + "cxx152")), ("Synottip", replace(sy, extra={})),
        ("Tipos", replace(ti, extra={"category_id": "xx153?ticket=1"})),
        ("Stake", replace(st, refs={"stake-slug": "other"})),
        ("Stake", replace(st, url=stake.replace("england", "belgium"))),
        ("TipsportSK", fx("8424988", tipsport)), ("TipsportSK", fx("8424987")),
        ("TipsportSK", fx("8424987", tipsport.replace(".sk/", ".sk@evil.test/"))),
    ):
        assert _prematch_event_url(book, fixture) is None


def test_native_slip_targets() -> None:
    from .arb import _prematch_link

    fid, mid, sid = "ufo:mtch:1yi-0b9", "ufo:mkt:1yi-0b9-02l", "ufo:opt:1yi-0b9-02l-00"
    url = "https://www.ifortuna.sk/stavkovanie/futbal/anglicko/1-anglicko-1/coventry-city-aston-villa?filter=all&tab=offer"
    nike = "https://www.nike.sk/tipovanie/zapas/1016735749"
    for args, expected in (
        (("FortunaSK", fid, mid, sid, url), url + "&productSelections=PREMATCH-ufo%3Aopt%3A1yi-0b9-02l-00"),
        (("NikeSK", "1016735749", "966738787", "49", nike), nike + "?betId=966738787&selectionCode=49"),
    ):
        assert _prematch_link(*args)["betslip_url"] is None
        dl = _prematch_link(*args, actionable=True)
        assert dl["betslip_url"] == expected and dl["capabilities"]["prefill_betslip"]
        assert dl["best_navigation_url"] == dl["event_url"] == args[-1]
    for args in (
        ("FortunaSK", fid, mid, sid, None),
        ("FortunaSK", fid, mid, sid.replace("02l", "02m"), url),
        ("FortunaSK", fid + "a", mid, sid, url),
        ("FortunaSK", fid, mid, sid + ",other", url),
        ("NikeSK", "1016735749", "966738787", "49/0", nike),
        ("NikeSK", "1016735749", "966738787", "0", nike),
        ("NikeSK", "1016735749", "9007199254740993", "49", nike),
        ("NikeSK", "1016735749", "966738787&stake=5", "49", nike),
        ("Synottip", "3987048", "487660953", "1070361244", "https://sport.synottip.sk/zapas/3987048cxx89"),
    ):
        dl = _prematch_link(*args, actionable=True)
        assert dl["betslip_url"] is None and not dl["capabilities"]["prefill_betslip"]


def test_slip_only_in_confirmed_view() -> None:
    from .arb import _prematch_link
    from .tests import _Clock
    from .tests_proof_gates import _lane_with, _reval, _row

    clock = _Clock()
    row = _row(clock)
    leg = row["legs"][0]
    leg.update(bookmaker="NikeSK", fixture="1016735749", market_id="966738787", selection_id="49")
    url = "https://www.nike.sk/tipovanie/zapas/1016735749"
    leg["deep_link"] = _prematch_link("NikeSK", leg["fixture"], leg["market_id"], leg["selection_id"], url)
    lane = _lane_with(clock, row, _reval(clock, row))
    assert lane.view(True)[0]["legs"][0]["deep_link"]["betslip_url"] == url + "?betId=966738787&selectionCode=49"
    assert leg["deep_link"]["betslip_url"] is None
    assert lane.view(False)[0]["legs"][0]["deep_link"]["betslip_url"] is None
    clock.t += 31
    assert lane.view(True)[0]["legs"][0]["deep_link"]["betslip_url"] is None


def test_read_only_leg() -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace
    from ..ingestion.contract import Fixture, Market, Selection
    from .arb import ArbSearch

    fixture = Fixture("11", "A - B", "soccer", 100, 120, start=300, markets=(
        Market("12", "Zápas", (Selection("13", "1", 1.85), Selection("14", "2", None))),
        Market("15", "Iný", (Selection("13", "1", 3.2),))))
    def current(book, src, fid, now, market_id=None):
        if market_id in ("12", None):
            return fixture, 220, "token"
    # No lane, revalidator or archive writer: a single native read must suffice.
    search = SimpleNamespace(_clock=lambda: 110, hub=SimpleNamespace(
        snapshot=lambda now: nullcontext(), current_fixture=current))
    def read(mid, sid):
        return ArbSearch.leg_view(search, "NikeSK", "prematch", "11", mid, sid)
    leg = read("12", "13")
    assert leg["price"] == 1.85 and leg["selection_name"] == "1"
    assert leg["event_url"] == "https://www.nike.sk/tipovanie/zapas/11"
    for pair in (("12", "14"), ("12", ""), ("15", "13"), ("", "")):
        fallback = read(*pair)
        assert fallback["event_url"] == leg["event_url"] and "price" not in fallback
    search.hub.current_fixture = lambda *a, **kw: (fixture, None, "token")
    assert "price" not in read("12", "13")


def run() -> None:
    test_native_event_urls()
    test_native_slip_targets()
    test_slip_only_in_confirmed_view()
    test_read_only_leg()
    for name in ("test_arbview_dom.mjs", "test_arbview_histfeed_dom.mjs"):
        r = subprocess.run(["node", str(HERE / name)], capture_output=True, text=True, timeout=120)
        print(r.stdout, end="")
        if r.returncode != 0:
            print(r.stderr, file=sys.stderr)
            raise AssertionError(f"{name} zlyhal (rc={r.returncode})")
    print("arbview: OK")


if __name__ == "__main__":
    run()
