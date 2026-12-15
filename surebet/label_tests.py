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
    from .markets import parse
    legacy = {k for k in _rules_keys() if not notifier._generic(parse(k))}   # nové tvary: _generic_labels_ok
    assert legacy <= set(GOLDEN_LABELS), \
        f"RULES vydali kľúč, ktorý nie je v zlatej sade labelov – doplň label_golden.py: {legacy - set(GOLDEN_LABELS)}"
    assert len(GOLDEN_LABELS) >= 40, "zlatá sada labelov je príliš malá (chybný import?)"
    bad = []
    for market, expected in GOLDEN_LABELS.items():
        got = [notifier.market_label(market)]
        got += [notifier._label(market, o, "soccer", "Dom", "Host") for o in _OUTCOMES]
        if got != expected:                     # plné zoznamy: chýbajúci riadok = zlyhanie
            bad.append((market, expected, got))
    assert not bad, f"popisy trhov sa zmenili ({len(bad)}): {bad[:3]}"
    return True


# nové tvary kľúčov (úseky, gemy, európsky handicap, celé/štvrtinové čiary, páry čiar „~“)
_GENERIC = [
    ("2h_totals_1.5", "over", "soccer", "2. polčas: Počet gólov: Viac ako 1.5", "2. polčas O/U 1.5"),
    ("totals_2.25", "under", "soccer", "Počet gólov: Menej ako 2.25", "O/U 2.25"),
    ("eh_-1.0", "draw", "soccer", "Európsky handicap domácich -1.0: X – Remíza", "EH -1.0"),
    ("eh_-1.0", "away", "soccer", "Európsky handicap domácich -1.0: 2 – Host", "EH -1.0"),
    ("rt_eh_+1.0", "home", "icehockey", "Európsky handicap domácich +1.0 (riadny čas): 1 – Dom",
     "EH +1.0 (riadny čas)"),
    ("p2_h2h", "home", "icehockey", "2. tretina: Víťaz: Dom", "2. tretina víťaz"),
    ("q3_pts_ah_-2.5", "away", "basketball", "3. štvrtina: Handicap bodov: Host +2.5", "3. štvrtina Body AH -2.5"),
    ("pts_totals_180.5", "over", "basketball", "Počet bodov v zápase: Viac ako 180.5 (vrátane predĺženia)",
     "Body O/U 180.5"),
    ("games_totals_22.5", "over", "tennis", "Počet gemov: Viac ako 22.5", "Gemy O/U 22.5"),
    ("set1_games_ah_-2.5", "home", "tennis", "1. set: Handicap gemov: Dom -2.5", "1. set Gemy AH -2.5"),
    ("home_rt_totals_2.5", "under", "icehockey", "Počet gólov tímu Dom (riadny čas): Menej ako 2.5",
     "Domáci O/U 2.5 (riadny čas)"),
    ("away_1h_totals_0.5", "over", "soccer", "1. polčas: Počet gólov tímu Host: Viac ako 0.5",
     "1. polčas Hostia O/U 0.5"),
    ("totals_2.0~totals_3.0", "under", "soccer", "Počet gólov: Menej ako 3.0", "O/U 2.0 viac + O/U 3.0 menej"),
    ("ah_-0.75~ah_-1.5", "away", "soccer", "Handicap v zápase: Host +1.5", "AH -0.75 domáci + AH -1.5 hostia"),
    ("set2_h2h", "away", "tennis", "2. set: Víťaz: Host", "2. set víťaz"),
    ("map1_h2h", "home", "esports", "1. mapa: Víťaz: Dom", "1. mapa víťaz"),
    ("maps_totals_2.5", "over", "esports", "Počet máp: Viac ako 2.5", "Mapy O/U 2.5"),
    ("maps_ah_-1.5", "away", "esports", "Handicap máp: Host +1.5", "Mapy AH -1.5"),
    ("oddeven", "even", "soccer", "Pár/Nepár gólov: Párny", "Pár/Nepár"),
    ("1h_oddeven", "odd", "soccer", "1. polčas: Pár/Nepár gólov: Nepárny", "1. polčas Pár/Nepár"),
    ("corners_totals_9.5", "over", "soccer", "Počet rohov: Viac ako 9.5", "Rohy O/U 9.5"),
    ("1h_corners_totals_4.5", "under", "soccer", "1. polčas: Počet rohov: Menej ako 4.5", "1. polčas Rohy O/U 4.5"),
    ("home_corners_totals_4.5", "over", "soccer", "Počet rohov tímu Dom: Viac ako 4.5", "Domáci Rohy O/U 4.5"),
    ("corners_ah_-1.5", "home", "soccer", "Handicap rohov: Dom -1.5", "Rohy AH -1.5"),
    ("corners_oddeven", "odd", "soccer", "Pár/Nepár rohov: Nepárny", "Rohy Pár/Nepár"),
]


def _generic_labels_ok() -> bool:
    for market, outcome, sport, label, mlabel in _GENERIC:
        assert notifier._label(market, outcome, sport, "Dom", "Host") == label, \
            (market, notifier._label(market, outcome, sport, "Dom", "Host"))
        assert notifier.market_label(market) == mlabel, (market, notifier.market_label(market))
    # žiadny vydateľný kľúč nesmie skončiť surovým kľúčom namiesto popisu
    from .market_key_tests import _rules_keys
    from .markets import parse
    for k in _rules_keys():
        if notifier._generic(parse(k)):
            assert notifier.market_label(k) != k and k not in notifier._label(k, "home", "soccer", "Dom", "Host"), k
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
    assert _generic_labels_ok()
    assert _league_gaps_parity()
    print(f"notifier labely: {len(GOLDEN_LABELS)} kľúčov nezmenených, {len(_GENERIC)} nových tvarov; "
          "league_gaps: holé vs predponované totals OK")
