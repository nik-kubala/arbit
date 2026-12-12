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


def run() -> None:
    test_native_event_urls()
    for name in ("test_arbview_dom.mjs", "test_arbview_histfeed_dom.mjs"):
        r = subprocess.run(["node", str(HERE / name)], capture_output=True, text=True, timeout=120)
        print(r.stdout, end="")
        if r.returncode != 0:
            print(r.stderr, file=sys.stderr)
            raise AssertionError(f"{name} zlyhal (rc={r.returncode})")
    print("arbview: OK")


if __name__ == "__main__":
    run()
