"""Zapnutý natívny Bet365 nesmie súbežne vytvoriť staré PulseScore zdroje."""
from __future__ import annotations

import sys
from unittest.mock import patch

from ... import config, main
from ...ingestion import runtime

BASE = dict(BOOKMAKERS=["bet365"], PROVIDERS=["bet365", "bet365detail", "extension"],
            EXTENSION_BOOKS=["bet365", "nike"], PULSESCORE_KEY="offline-test-only",
            PULSESCORE_OFF=False, PULSESCORE_BOOKS=[], CRYPTO_BOOKS=[], MARKET_FETCH={},
            HYBRID_ENABLED=False, HYBRID_SHADOW=False, BET365_CHROME_HYBRID=False,
            BET365_HOCKEY_DETAIL=True, BET365_SPORTS=["soccer", "ice-hockey"],
            BET365_DETAIL_LEAGUES=["test"], LIVE_ENABLED=True, TIPSPORT_SK_LIVE=False, LIVE_BOOKS=[])


def kinds(providers):
    return {type(getattr(p, "provider", p)).__name__ for p in providers}


def test_prematch_replaces_all_three_legacy_sources_only_for_bet365():
    with patch.multiple(config, **BASE), patch.object(runtime, "_RUNNERS", {}):
        actual = kinds(main.build_providers(False))
        assert not {"Bet365Main", "Bet365HockeyDetail", "Bet365Detail"} & actual, actual
        assert "IngestProvider" in actual
        assert any(getattr(getattr(p, "provider", p), "book", None) == "nike" for p in main.build_providers(False))


def test_live_replaces_bet365_but_keeps_tipsport_in_both_transports():
    with patch.multiple(config, **BASE), patch.object(runtime, "_RUNNERS", {}), \
            patch("surebet.providers.live_ws.threading.Thread.start"):
        actual = kinds(main.build_live_providers())
        assert "Bet365LiveWS" not in actual and "TipsportLiveWS" in actual, actual
        with patch.dict(sys.modules, {"websocket": None}):
            fallback = kinds(main.build_live_providers())
        assert "Bet365Live" not in fallback and "TipsportLive" in fallback, fallback


def test_legacy_hybrid_precondition_does_not_require_pulsescore_for_native_source():
    settings = {**BASE, "PROVIDERS": [], "PULSESCORE_KEY": "", "BET365_CHROME_HYBRID": True}
    with patch.multiple(config, **settings), patch.object(runtime, "_RUNNERS", {}):
        assert kinds(main.build_providers(False)) == {"IngestProvider"}


def test_native_ownership_does_not_create_verifier_or_prefetch_thread():
    settings = {**BASE, "BET365_VERIFY": True, "BET365_VERIFY_FETCH": True, "BET365_NEAR_PREFETCH": True}
    with patch.multiple(config, **settings), patch.object(runtime, "_RUNNERS", {}), \
            patch.object(main, "_b365_verifier", None), patch.object(main, "_B365_NEAR", {"targets": [], "at": 0, "started": False}):
        main.build_providers(False)
        assert main._verify_bet365([], [], lambda: []) == []
        assert main._b365_verifier is None
        main._b365_near_update([])
        assert not main._B365_NEAR["started"]


def run():
    for name, fn in sorted(globals().copy().items()):
        if name.startswith("test_"):
            fn()


if __name__ == "__main__":
    run()
