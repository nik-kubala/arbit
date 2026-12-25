"""Offline testy ROI-jump bypassu Telegram alertov: mockovaná HTTP, žiadna sieť/token.

Pokrýva: +3,0 pb default (env `TELEGRAM_ROI_JUMP_DELTA_PCT`), bypass 60 min cooldownu
pre čerstvý potvrdený aj ručný odhad s rovnakým kľúčom a natívnymi nohami,
presnú hlavičku, zamietnutia pre opakovaný, starý či neplatný dôkaz a anonymné
thread-safe countery (`stats_snapshot()`).
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
from unittest.mock import patch

from . import telegram_alerts as tg
from .telegram_alerts import TelegramAlerter

NOW = 1_800_000_000.0
TOKEN = "1" * 9 + ":" + "a" * 32          # generovaný fake, bez literálu pripomínajúceho reálny token
CHAT = "42"


class _Resp:
    status = 200

    def __init__(self, body=b'{"ok":true,"result":{"message_id":7}}'):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body


class _FakeHTTP:
    """mode: ok | http (HTTPError) | error (RuntimeError) | ok_false (200 s ok:false)."""

    def __init__(self, mode="ok"):
        self.mode = mode
        self.calls = []

    def __call__(self, req, timeout=None):
        self.calls.append((req.full_url, json.loads(req.data.decode())))
        if self.mode == "http":
            error = urllib.error.HTTPError(req.full_url, 500, "Server Error", {}, None)
            error.close()
            raise error
        if self.mode == "error":
            raise RuntimeError(f"falošný transport {TOKEN}")
        if self.mode == "ok_false":
            return _Resp(b'{"ok":false,"description":"chat not found"}')
        return _Resp()


def _row(now=NOW, *, roi=10.0, key="opp1", sel2="s2", completed=None, requested=None,
         cats=None, actionable_until=None):
    completed = now - 4 if completed is None else completed
    requested = now - 5 if requested is None else requested
    cats = (now - 2, now - 2) if cats is None else cats
    alloc_legs = [
        {"bookmaker": "BookA", "fixture": "f1", "market_id": "m1", "selection_id": "s1",
         "price": 2.20, "stake": 45.45},
        {"bookmaker": "BookB", "fixture": "f2", "market_id": "m2", "selection_id": sel2,
         "price": 2.20, "stake": 45.45},
    ]
    return {
        "key": key, "live": False, "state": "active",
        "identity_verified": True, "identity_provisional": False,
        "identity_valid_until": now + 3600,
        "settlement": "verified", "klass": "confirmed", "settlement_status": "compatible",
        "settlement_tiers": {"completed": "verified", "postponement": "verified"},
        "pending_recheck": False,
        "profit": roi, "confirmed_profit": roi, "stake": 90.90,
        "actionable": True,
        "actionable_until": now + 25 if actionable_until is None else actionable_until,
        "market": "h2h", "label": "1X2/víťaz", "active_since": now - 60, "first_seen": now - 60,
        "event": {"sport": "soccer", "league": "Liga", "home": "Domáci FC", "away": "Hostia United",
                  "start": now + 86400, "live": False},
        "legs": [
            {**alloc_legs[0], "outcome": "home", "market_name": "1X2", "selection_name": "Domáci"},
            {**alloc_legs[1], "outcome": "away", "market_name": "1X2", "selection_name": "Hostia"},
        ],
        "allocation": {"valid": True, "guarantee_safe": True, "profit_pct": roi,
                       "total_stake": 90.90, "legs": [dict(l) for l in alloc_legs]},
        "revalidation": {
            "status": "confirmed", "guarantee_verified": True, "quotes_fresh": True,
            "force_fresh": True, "episode_since": now - 60,
            "confirmed_profit": roi, "requested_at": requested, "completed_at": completed,
            "legs": [
                {"bookmaker": "BookA", "fixture_id": "f1", "market_id": "m1", "selection_id": "s1",
                 "price": 2.20, "confirmed_at": cats[0], "quote_updated_at": now - 100},
                {"bookmaker": "BookB", "fixture_id": "f2", "market_id": "m2", "selection_id": sel2,
                 "price": 2.20, "confirmed_at": cats[1], "quote_updated_at": cats[1]},
            ],
        },
    }


def _manual_row(now=NOW, *, roi=10.0):
    row = _row(now, roi=roi)
    alloc_legs = [
        {"bookmaker": "BookA", "fixture": "f1", "market_id": "m1", "selection_id": "s1",
         "price": 2.20, "stake": 45.45},
        {"bookmaker": "BookB", "fixture": "f2", "market_id": "m2", "selection_id": "s2",
         "price": 2.20, "stake": 45.45},
    ]
    row["actionable"] = False
    row["actionable_until"] = None
    row["manual_review_until"] = now + 25
    row["allocation"] = None
    row["stake"] = None
    row["settlement"] = "unverified"
    row["settlement_status"] = "unknown"
    row["settlement_tiers"] = {"completed": "verified", "postponement": "different"}
    row["legs"] = [{**alloc_legs[0], "outcome": "home", "market_name": "1X2",
                    "selection_name": "Domáci", "stake": None},
                   {**alloc_legs[1], "outcome": "away", "market_name": "1X2",
                    "selection_name": "Hostia", "stake": None}]
    row["revalidation"] = {
        "status": "estimated", "guarantee_verified": False, "quotes_fresh": True,
        "force_fresh": True, "episode_since": now - 60,
        "confirmed_profit": None, "estimated_profit": roi,
        "requested_at": now - 5, "completed_at": now - 4,
        "legs": [
            {"bookmaker": "BookA", "fixture_id": "f1", "market_id": "m1", "selection_id": "s1",
             "price": 2.20, "confirmed_at": now - 2, "quote_updated_at": now - 100},
            {"bookmaker": "BookB", "fixture_id": "f2", "market_id": "m2", "selection_id": "s2",
             "price": 2.20, "confirmed_at": now - 2, "quote_updated_at": now - 2},
        ],
        "allocation": {"valid": True, "preliminary": True, "guarantee_safe": False,
                       "payout_basis": "market_outcomes", "states": [{"k": 1}], "profit_pct": roi,
                       "total_stake": 90.90, "legs": [dict(l) for l in alloc_legs]},
    }
    return row


def _alerter(clock, http=None, **kw):
    return TelegramAlerter(TOKEN, CHAT, clock=lambda: clock[0],
                           opener=http or _FakeHTTP(), background=False, **kw)


def test_jump_bypass_heading_and_stats() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)
    assert a.notify(_row(NOW, roi=10.0), _row(NOW, roi=10.0)) is True
    assert len(http.calls) == 1 and "📈" not in http.calls[0][1]["text"]
    clock[0] = NOW + 120                                  # stále vnútri 60 min cooldownu
    jump = _row(NOW + 120, roi=13.05)
    assert a.notify(jump, jump) is True                   # bypass: delta +3,05 pb, čerstvý proof
    assert len(http.calls) == 2
    text = http.calls[1][1]["text"]
    assert text.splitlines()[0] == "📈 ZVÝŠENIE ROI: +10.00 % → +13.05 %", text.splitlines()[0]
    snap = a.stats_snapshot()
    assert snap["attempted"] == 2 and snap["successes"] == 2
    assert snap["http_errors"] == 0 and snap["errors"] == 0 and snap["cooldown"] == 0
    assert snap["gate_rejections"] == {}


def test_jump_threshold_boundary_and_custom_delta() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)                            # default delta 3.0
    assert a.roi_jump_delta == 3.0
    assert a.notify(_row(NOW, roi=10.0), _row(NOW, roi=10.0)) is True
    clock[0] = NOW + 120
    low = _row(NOW + 120, roi=12.99)                     # +2,99 pb: pod prahom
    assert a.notify(low, low) is False and len(http.calls) == 1
    snap = a.stats_snapshot()
    assert snap["cooldown"] == 1
    assert snap["gate_rejections"].get("roi_jump_below_threshold") == 1
    edge = _row(NOW + 120, roi=13.0)                     # presne +3,00 pb: inclusive
    assert a.notify(edge, edge) is True and len(http.calls) == 2
    assert http.calls[1][1]["text"].splitlines()[0] == "📈 ZVÝŠENIE ROI: +10.00 % → +13.00 %"
    # Vlastná delta cez konštruktor:
    clock2, http2 = [NOW], _FakeHTTP()
    b = _alerter(clock2, http2, roi_jump_delta=5.0)
    assert b.notify(_row(NOW, roi=10.0), _row(NOW, roi=10.0)) is True
    clock2[0] = NOW + 120
    under = _row(NOW + 120, roi=14.0)
    assert b.notify(under, under) is False and len(http2.calls) == 1
    over = _row(NOW + 120, roi=15.0)
    assert b.notify(over, over) is True and len(http2.calls) == 2


def test_jump_replayed_and_older_proof_rejected() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)
    assert a.notify(_row(NOW, roi=10.0), _row(NOW, roi=10.0)) is True   # completed_at = NOW-4
    clock[0] = NOW + 2
    replay = _row(NOW + 2, roi=15.0, completed=NOW - 4, requested=NOW - 5,
                  cats=(NOW - 4, NOW - 4))            # rovnaký proof ako posledný alert
    assert a.notify(replay, replay) is False and len(http.calls) == 1
    older = _row(NOW + 2, roi=15.0, completed=NOW - 10, requested=NOW - 15,
                 cats=(NOW - 10, NOW - 10))               # starší completed_at než posledný alert
    assert a.notify(older, older) is False and len(http.calls) == 1
    snap = a.stats_snapshot()
    assert snap["gate_rejections"].get("roi_jump_replayed_proof") == 2, snap
    assert snap["cooldown"] == 2


def test_manual_jump() -> None:
    def candidate(roi):
        row = _manual_row(clock[0], roi=roi)
        row.update(budget=50.0, identity_verified=False, identity_provisional=True,
                   identity_valid_until=None, klass="provisional", match_confidence={"score": 92})
        proof = row["revalidation"]
        proof["allocation"]["total_stake"] = 50.0
        for leg, checked, allocated in zip(row["legs"], proof["legs"], proof["allocation"]["legs"]):
            allocated["stake"] = 25.0
            leg["price"] = checked["price"] = allocated["price"] = 2 * (1 + roi / 100)
        return row

    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http, manual_review=True)
    assert a.notify(candidate(6.96))
    clock[0] += 10
    assert not a.notify(candidate(9.95))
    reused = candidate(18.42)
    reused["revalidation"]["legs"][0]["confirmed_at"] = NOW
    assert not a.notify(candidate(18.42), refresh=lambda _: reused)
    assert a.notify(candidate(9.96))
    clock[0] += 10
    assert not a.notify(candidate(12.95))
    bad = candidate(18.42)
    bad["revalidation"]["allocation"]["legs"][0]["stake"] = 1.0
    assert not a.notify(bad)
    assert not a.notify(dict(candidate(18.42), budget=100.0))
    assert not a.notify(dict(candidate(18.42), settlement_status="incompatible"))
    high = candidate(20.0)
    high["revalidation"]["legs"][0]["confirmed_at"] = clock[0] - 6
    assert not a.notify(high)
    assert a.notify(candidate(18.42))
    clock[0] += 10
    assert a.notify(candidate(21.42))
    assert len(http.calls) == 4
    for _, payload in http.calls[1:]:
        text = payload["text"]
        assert text.startswith("📈 ZVÝŠENIE ROI:") and "PLNE OVERENÁ" not in text
        assert "RUČNÁ KONTROLA PRAVIDIEL" in text and "RUČNÁ KONTROLA ZÁPASU" in text
        assert "Odhad bez garancie" in text
    assert "+9.96 % → +18.42 %" in http.calls[2][1]["text"]
    assert a.stats_snapshot()["gate_rejections"] == {
        "roi_jump_below_threshold": 2, "roi_jump_reused_leg": 1, "stake_invalid": 2,
        "manual_axes": 1, "high_roi_unconfirmed": 1}
    assert not _alerter(clock, http, manual_review=False).notify(candidate(24.42))


def test_jump_expired_proof_and_window_rejected() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)
    assert a.notify(_row(NOW, roi=10.0), _row(NOW, roi=10.0)) is True
    clock[0] = NOW + 120
    stale_cat = _row(NOW + 120, roi=15.0, cats=(NOW + 118 - 7200, NOW + 118 - 7200))
    assert a.notify(stale_cat, stale_cat) is False and len(http.calls) == 1
    assert a.stats_snapshot()["gate_rejections"].get("cat_expired") == 1
    expired_window = _row(NOW + 120, roi=15.0, actionable_until=NOW + 119)
    assert a.notify(expired_window, expired_window) is False and len(http.calls) == 1
    assert a.stats_snapshot()["gate_rejections"].get("window_expired") == 1


def test_jump_high_roi_gate_still_applies() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)
    assert a.notify(_row(NOW, roi=21.0), _row(NOW, roi=21.0)) is True
    clock[0] = NOW + 120
    bad = _row(NOW + 120, roi=25.0, requested=NOW + 115, cats=(NOW + 112, NOW + 112))
    assert a.notify(bad, bad) is False and len(http.calls) == 1   # >=20 %: cat pred requested_at
    assert a.stats_snapshot()["gate_rejections"].get("high_roi_unconfirmed") == 1
    good = _row(NOW + 120, roi=25.0)                              # cats po requested_at
    assert a.notify(good, good) is True and len(http.calls) == 2
    assert http.calls[1][1]["text"].splitlines()[0] == "📈 ZVÝŠENIE ROI: +21.00 % → +25.00 %"


def test_jump_fake_proof_rejected() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)
    assert a.notify(_row(NOW, roi=10.0), _row(NOW, roi=10.0)) is True
    clock[0] = NOW + 120
    no_guarantee = _row(NOW + 120, roi=15.0)
    no_guarantee["revalidation"]["guarantee_verified"] = False
    assert a.notify(no_guarantee, no_guarantee) is False and len(http.calls) == 1
    future = _row(NOW + 120, roi=15.0, completed=NOW + 120 + 3600)
    assert a.notify(future, future) is False and len(http.calls) == 1
    price_lie = _row(NOW + 120, roi=15.0)
    price_lie["allocation"]["legs"][0]["price"] = 2.21   # alokácia ≠ riadok/revalidácia
    assert a.notify(price_lie, price_lie) is False and len(http.calls) == 1
    snap = a.stats_snapshot()
    assert snap["gate_rejections"].get("unconfirmed_proof") == 1, snap
    assert snap["gate_rejections"].get("proof_age") == 1, snap
    assert snap["gate_rejections"].get("price_mismatch") == 1, snap
    assert snap["successes"] == 1 and snap["attempted"] == 1


def test_jump_unverified_row_rejected() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)
    assert a.notify(_row(NOW, roi=10.0), _row(NOW, roi=10.0)) is True
    clock[0] = NOW + 120
    unver = _row(NOW + 120, roi=15.0)
    unver["settlement"] = "unverified"
    unver["settlement_status"] = "unknown"               # confirmed status, ale pravidlá neoverené
    assert a.notify(unver, unver) is False and len(http.calls) == 1
    assert a.stats_snapshot()["gate_rejections"].get("not_verified_actionable") == 1


def test_env_delta_config() -> None:
    base = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": CHAT}
    with patch.dict(os.environ, dict(base), clear=True):
        assert TelegramAlerter.from_env(opener=_FakeHTTP(), background=False).roi_jump_delta == 3.0
    with patch.dict(os.environ, {**base, "TELEGRAM_ROI_JUMP_DELTA_PCT": "2.5"}, clear=True):
        assert TelegramAlerter.from_env(opener=_FakeHTTP(), background=False).roi_jump_delta == 2.5
    for bad in ("abc", "0", "-1", "nan", "inf"):
        with patch.dict(os.environ, {**base, "TELEGRAM_ROI_JUMP_DELTA_PCT": bad}, clear=True):
            assert TelegramAlerter.from_env(opener=_FakeHTTP(), background=False).roi_jump_delta == 0.0, bad
    clock, http = [NOW], _FakeHTTP()
    with patch.dict(os.environ, {**base, "TELEGRAM_ROI_JUMP_DELTA_PCT": "abc"}, clear=True):
        a = TelegramAlerter.from_env(clock=lambda: clock[0], opener=http, background=False)
    assert a.notify(_row(NOW, roi=10.0), _row(NOW, roi=10.0)) is True
    clock[0] = NOW + 120
    big = _row(NOW + 120, roi=30.0)
    assert a.notify(big, big) is False and len(http.calls) == 1
    assert a.stats_snapshot()["gate_rejections"].get("roi_jump_disabled") == 1
    with patch.dict(os.environ, {**base, "TELEGRAM_ROI_JUMP_DELTA_PCT": "9"}, clear=True):
        b = TelegramAlerter.from_env(opener=_FakeHTTP(), background=False, roi_jump_delta=1.0)
    assert b.roi_jump_delta == 1.0


def test_stats_kinds_and_fail_cooldown() -> None:
    clock, http = [NOW], _FakeHTTP(mode="http")
    a = _alerter(clock, http)
    assert a.notify(_row(NOW), _row(NOW)) is False
    snap = a.stats_snapshot()
    assert (snap["attempted"], snap["successes"], snap["http_errors"], snap["errors"]) == (1, 0, 1, 0), snap
    assert a.notify(_row(NOW), _row(NOW)) is False and len(http.calls) == 1
    snap = a.stats_snapshot()
    assert snap["gate_rejections"].get("fail_cooldown") == 1 and snap["cooldown"] == 1, snap
    b = _alerter([NOW], _FakeHTTP(mode="error"))
    assert b.notify(_row(NOW), _row(NOW)) is False
    snap = b.stats_snapshot()
    assert (snap["attempted"], snap["successes"], snap["http_errors"], snap["errors"]) == (1, 0, 0, 1), snap
    c = _alerter([NOW], _FakeHTTP(mode="ok_false"))
    assert c.notify(_row(NOW), _row(NOW)) is False
    snap = c.stats_snapshot()
    assert (snap["attempted"], snap["successes"], snap["http_errors"], snap["errors"]) == (1, 0, 1, 0), snap


def test_stats_snapshot_shape_and_anonymity() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)
    assert a.notify(_row(NOW), _row(NOW)) is True
    snap = a.stats_snapshot()
    assert set(snap) == {
        "attempted", "successes", "http_errors", "errors", "cooldown",
        "gate_rejections", "last_digest_at",
    }, snap
    assert snap["last_digest_at"] is None
    assert all(isinstance(snap[k], int) for k in ("attempted", "successes", "http_errors", "errors", "cooldown"))
    assert all(isinstance(v, int) for v in snap["gate_rejections"].values())
    blob = repr(snap)
    assert TOKEN not in blob and CHAT not in blob and "opp1" not in blob and "BookA" not in blob
    snap["attempted"] = 999                                # kópia: mutácia snapshotu alerter nemení
    snap["gate_rejections"]["x"] = 1
    fresh = a.stats_snapshot()
    assert fresh["attempted"] == 1 and "x" not in fresh["gate_rejections"]
    # send_test sa do attempted/activity counterov neráta:
    assert a.send_test() is True
    assert a.stats_snapshot()["attempted"] == 1


def test_concurrent_claim_single_success() -> None:
    http = _FakeHTTP()
    a = TelegramAlerter(TOKEN, CHAT, clock=lambda: NOW, opener=http, background=False)
    barrier = threading.Barrier(8)
    results = []

    def worker():
        barrier.wait(timeout=5)
        r = _row(NOW)
        results.append(a.notify(r, r))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert sorted(results) == [False] * 7 + [True], results
    assert len(http.calls) == 1
    snap = a.stats_snapshot()
    assert snap["attempted"] == 1 and snap["successes"] == 1, snap
    assert sum(snap["gate_rejections"].values()) == 7, snap


def test_deliver_time_recheck_kills_jump() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)
    assert a.notify(_row(NOW, roi=10.0), _row(NOW, roi=10.0)) is True
    clock[0] = NOW + 120
    jump = _row(NOW + 120, roi=13.05)
    decayed = _row(NOW + 120, roi=10.5)                    # refresh tesne pred HTTP: už žiadny jump
    assert a.notify(jump, jump, refresh=lambda k: decayed) is False
    assert len(http.calls) == 1                            # žiadny HTTP pokus
    snap = a.stats_snapshot()
    assert snap["attempted"] == 1
    assert snap["gate_rejections"].get("roi_jump_below_threshold") == 1, snap
    stale = _row(NOW + 120, roi=13.05)
    stale["actionable"] = False
    assert a.notify(jump, jump, refresh=lambda k: stale) is False and len(http.calls) == 1
    assert a.stats_snapshot()["gate_rejections"].get("not_verified_actionable") == 1


def test_new_key_sends_without_jump_heading() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)
    assert a.notify(_row(NOW, roi=10.0), _row(NOW, roi=10.0)) is True
    clock[0] = NOW + 120
    other = _row(NOW + 120, roi=15.0, sel2="sX")           # iná natívna noha = iný kľúč: normálny alert
    assert a.notify(other, other) is True and len(http.calls) == 2
    text = http.calls[1][1]["text"]
    assert "📈" not in text and "PLNE OVERENÁ ARBITRÁŽ" in text


def test_jump_background_delivery() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = TelegramAlerter(TOKEN, CHAT, clock=lambda: clock[0], opener=http, background=True)
    try:
        assert a.notify(_row(NOW, roi=10.0), _row(NOW, roi=10.0)) is True
        import time
        deadline = time.time() + 2.0
        while len(http.calls) < 1 and time.time() < deadline:
            time.sleep(0.01)
        assert len(http.calls) == 1
        clock[0] = NOW + 120
        jump = _row(NOW + 120, roi=13.05)
        assert a.notify(jump, jump) is True
        while len(http.calls) < 2 and time.time() < deadline:
            time.sleep(0.01)
        assert len(http.calls) == 2
        assert http.calls[1][1]["text"].splitlines()[0] == "📈 ZVÝŠENIE ROI: +10.00 % → +13.05 %"
    finally:
        a.close(wait=True)
    snap = a.stats_snapshot()
    assert snap["attempted"] == 2 and snap["successes"] == 2, snap


def test_mixed_legs_and_last_delivered_baseline():
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)
    assert a.notify(_row(roi=6.96))
    clock[0] += 8
    for roi in (18.42, 20.0):
        assert not a.notify(_row(clock[0], roi=roi, cats=(NOW - 5, NOW + 7)))
    assert a.notify(_row(clock[0], roi=20.0))
    clock[0] += 3601
    manual = _manual_row(clock[0], roi=30.0)
    manual['revalidation']['confirmed_profit'] = 5.0
    assert a.notify(manual)
    clock[0] += 10
    assert not a.notify(_row(clock[0], roi=24.0))
    assert len(http.calls) == 3


def run() -> None:
    test_mixed_legs_and_last_delivered_baseline()
    test_jump_bypass_heading_and_stats()
    test_jump_threshold_boundary_and_custom_delta()
    test_jump_replayed_and_older_proof_rejected()
    test_manual_jump()
    test_jump_expired_proof_and_window_rejected()
    test_jump_high_roi_gate_still_applies()
    test_jump_fake_proof_rejected()
    test_jump_unverified_row_rejected()
    test_env_delta_config()
    test_stats_kinds_and_fail_cooldown()
    test_stats_snapshot_shape_and_anonymity()
    test_concurrent_claim_single_success()
    test_deliver_time_recheck_kills_jump()
    test_new_key_sends_without_jump_heading()
    test_jump_background_delivery()


if __name__ == "__main__":
    run()
