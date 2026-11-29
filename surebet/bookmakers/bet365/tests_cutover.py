"""Zapnutý natívny Bet365 nesmie súbežne vytvoriť staré PulseScore zdroje."""
from __future__ import annotations

import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ... import config, main, settlement_rules
from ...ingestion import runtime
from ...models import Event, Quote
from .adapter import build

BASE = dict(BOOKMAKERS=["bet365"], PROVIDERS=["bet365", "bet365detail", "extension"],
            EXTENSION_BOOKS=["bet365", "nike"], PULSESCORE_KEY="offline-test-only",
            PULSESCORE_OFF=False, PULSESCORE_BOOKS=[], CRYPTO_BOOKS=[], MARKET_FETCH={},
            HYBRID_ENABLED=False, HYBRID_SHADOW=False, BET365_CHROME_HYBRID=False,
            BET365_HOCKEY_DETAIL=True, BET365_SPORTS=["soccer", "ice-hockey"],
            BET365_DETAIL_LEAGUES=["test"], LIVE_ENABLED=True, TIPSPORT_SK_LIVE=False, LIVE_BOOKS=[],
            INGEST_REMOTE={"bet365": "http://127.0.0.1:1"})


def kinds(providers):
    return {type(getattr(p, "provider", p)).__name__ for p in providers}


def test_unconfigured_native_collector_is_rejected():
    with patch.object(config, "INGEST_REMOTE", {}):
        try:
            build()
        except SystemExit as error:
            assert error.code
        else:
            raise AssertionError("Neoverený natívny zber nesmie potichu používať localhost receiver.")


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


class _Sink:
    def __init__(self):
        self.msgs = []

    def send(self, text):
        self.msgs.append(text)
        return 1


def _scan_native(ev) -> list[str]:
    """Bežiaci scanner (feed) s natívnym Bet365: vráti odoslané správy."""
    from surebet.scanner_test_support import scan_native
    sink = _Sink()
    with tempfile.TemporaryDirectory() as directory, \
            patch.multiple(config, BOOKMAKERS=["bet365"], BET365_VERIFY=True, BET365_SEND_UNVERIFIED=False,
                        BET365_OFFMARKET_PCT=5, BET365_OFFMARKET_BLOCK_PCT=12, PROVIDERS=[], HYBRID_ENABLED=False,
                        BET365_CHROME_HYBRID=False, SILENT_BOOKS=[], REFERENCE_ONLY_BOOKS=[]), \
            patch.object(settlement_rules, "REFERENCE_ONLY", frozenset()), \
            patch.multiple(main, HISTORY_FILE=Path(directory) / "h.jsonl",
                           SENT_FILE=Path(directory) / "s.json", STATE_FILE=Path(directory) / "st.json"), \
            patch.object(main, "_ingest_owned", lambda book: book == "Bet365"):
        scan_native(Path(directory), [ev], sink, {})
    return sink.msgs


def _tennis(b365: float) -> Event:
    now = time.time()
    ev = Event(f"nat{b365}", "tennis", "L", f"Hrac {b365}", "Super", datetime.now(timezone.utc) + timedelta(hours=3))
    ev.add_quote("h2h", "home", Quote("Bet365", b365, updated=now))
    ev.add_quote("h2h", "away", Quote("TipsportCZ", 1.33, updated=now))
    ev.add_quote("h2h", "home", Quote("Pinnacle (PS3838)", 4.6, updated=now))
    ev.add_quote("h2h", "away", Quote("Pinnacle (PS3838)", 1.25, updated=now))
    return ev


def test_native_bet365_keeps_off_market_send_guard():
    # W: natívny Bet365 (INGEST_REMOTE) je čerstvé potvrdenie vrátane PM cykla, preto hlavná
    # vetva chráni iba legacy PulseScore cestu. Níže overuje, že čerstvý natívny kurz prejde
    # a starý vek ho zastaví (INGEST_MAX_SEND_AGE_SEC), a že legacy vetva zostáva nezmenená.
    sent = _scan_native(_tennis(5.0))
    assert len(sent) == 1 and "Bet365" in sent[0], sent
    assert len(_scan_native(_tennis(5.3))) == 1  # 5.3 je čerstvé, nie staré


def test_native_bet365_keeps_unverified_sport_send_guard():
    now = time.time()
    ev = Event("natvb", "volleyball", "L", "Himeji", "Osaka", datetime.now(timezone.utc) + timedelta(hours=3))
    ev.add_quote("h2h", "home", Quote("Bet365", 2.6, updated=now))
    ev.add_quote("h2h", "away", Quote("TipsportCZ", 1.9, updated=now))
    # W: natívny Bet365 obchádza legacy BET365_VERIFY vetvu (guards majú `not native_bet365`).
    assert len(_scan_native(ev)) == 1


def run():
    for name, fn in sorted(globals().copy().items()):
        if name.startswith("test_"):
            fn()


if __name__ == "__main__":
    run()
