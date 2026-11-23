"""Parita kodeku kľúčov trhov (WP3.2/A2+A3): notifier._label aj market_label rozoberajú
kľúč výhradne cez markets.parse/format a main._league_gaps/_market_families tiež – výstup
sa NESMIE zmeniť (posiela sa do Telegramu, histórie, panelu aj diagnostík). Zlaté labely sú
zamrznutý výstup pôvodnej reťazcovej implementácie pre všetky kľúče semantics.RULES plus
diagnostické, kombinované a hraničné tvary. Beží: python -m surebet.tests."""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from . import main, notifier
from .label_golden import GOLDEN_LABELS
from .models import Event, Quote

_OUTCOMES = ("home", "draw", "away", "over", "under", "yes", "no", "1X", "X2")


def _labels_ok() -> bool:
    from .market_key_tests import _rules_keys
    assert set(_rules_keys()) <= set(GOLDEN_LABELS), \
        "RULES vydali kľúč, ktorý nie je v zlatej sade labelov – doplň label_golden.py"
    assert len(GOLDEN_LABELS) >= 40, "zlatá sada labelov je príliš malá (chybný import?)"
    bad = []
    for market, expected in GOLDEN_LABELS.items():
        got = [notifier.market_label(market)]
        got += [notifier._label(market, o, "soccer", "Dom", "Host") for o in _OUTCOMES]
        if got != expected:                     # plné zoznamy: chýbajúci riadok = zlyhanie
            bad.append((market, expected, got))
    assert not bad, f"popisy trhov sa zmenili ({len(bad)}): {bad[:3]}"
    return True


def _league_gaps_parity() -> bool:
    """Predponované totals (1h_/home_/pts_/rt_/set1_) nesmú tvoriť gap – len holé totals_."""
    from .providers.bet365_pulsescore import LEAGUE_OF_FI
    LEAGUE_OF_FI["FI_T1"] = "Parita League"
    now, T = time.time(), datetime(2030, 1, 1, tzinfo=timezone.utc)

    def ev(mkts):
        e = Event("g", "soccer", "L", "A", "B", T)
        for m, o, b in mkts:
            e.add_quote(m, o, Quote(b, 2.0, updated=now, ref="FI_T1" if b == "Bet365" else None))
        return e

    base = [("h2h", "home", "Bet365"), ("h2h", "away", "TipsportCZ")]
    try:
        prefixed = ev(base + [(f"{p}totals_2.5", "over", "TipsportCZ")
                              for p in ("1h_", "home_", "pts_", "rt_", "set1_")])
        assert main._league_gaps([prefixed])["gaps"] == [], "predponované totals nesmú tvoriť gap"
        bare = ev(base + [("totals_2.5", "over", "TipsportCZ"), ("totals_2.5", "under", "TipsportCZ")])
        assert main._league_gaps([bare])["gaps"] == [("Parita League", 1)], "holé totals_ má tvoriť gap"
    finally:
        LEAGUE_OF_FI.pop("FI_T1", None)
    return True


def run() -> None:
    assert _labels_ok()
    assert _league_gaps_parity()
    print(f"notifier labely: {len(GOLDEN_LABELS)} kľúčov nezmenených; "
          "league_gaps: holé vs predponované totals OK")
