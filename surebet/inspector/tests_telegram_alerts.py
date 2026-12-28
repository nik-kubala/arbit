"""Offline testy Telegram alertov (R7/W7): mockovaná HTTP, žiadna reálna sieť ani token."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from ..ingestion import contract, refresh as refresh_mod
from ..match_store import EvidenceSnapshot
from . import arb as arb_mod
from . import telegram_alerts as tg
from .arb import ArbSearch, Lane
from .devsource import _totals
from .fleet import Fleet, PROTOCOL, StreamInfo
from .hub import Endpoint, Hub
from .revalidator import ArbRevalidator
from .telegram_alerts import TelegramAlerter, alertable, format_alert, main

NOW = 1_800_000_000.0
TOKEN = "1" * 9 + ":" + "a" * 32          # generovaný fake, bez literálu pripomínajúceho reálny token


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return b'{"ok":true,"result":{"message_id":7}}'


class _FakeHTTP:
    def __init__(self, fail=False, delay=0.0):
        self.calls = []
        self.fail = fail
        self.delay = delay

    def __call__(self, req, timeout=None):
        self.calls.append((req.full_url, json.loads(req.data.decode())))
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError(f"falošný transport {TOKEN}")
        return _Resp()


def _row(now=NOW, **over):
    alloc_legs = [
        {"bookmaker": "BookA", "fixture": "f1", "market_id": "m1", "selection_id": "s1",
         "price": 2.20, "stake": 45.45},
        {"bookmaker": "BookB", "fixture": "f2", "market_id": "m2", "selection_id": "s2",
         "price": 2.20, "stake": 45.45},
    ]
    row = {
        "key": "opp1", "live": False, "state": "active",
        "identity_verified": True, "identity_provisional": False,
        "identity_valid_until": now + 3600,
        "settlement": "verified", "klass": "confirmed", "settlement_status": "compatible",
        "settlement_tiers": {"completed": "verified", "postponement": "verified"},
        "pending_recheck": False,
        "profit": 10.0, "confirmed_profit": 10.0, "stake": 90.90,
        "actionable": True, "actionable_until": now + 25,
        "market": "h2h", "label": "1X2/víťaz", "active_since": now - 60, "first_seen": now - 60,
        "event": {"sport": "soccer", "league": "Liga", "home": "Domáci FC", "away": "Hostia United",
                  "start": now + 86400, "live": False},
        "legs": [
            {**alloc_legs[0], "outcome": "home", "market_name": "1X2", "selection_name": "Domáci"},
            {**alloc_legs[1], "outcome": "away", "market_name": "1X2", "selection_name": "Hostia"},
        ],
        "allocation": {"valid": True, "guarantee_safe": True, "profit_pct": 10.0,
                       "total_stake": 90.90, "legs": [dict(l) for l in alloc_legs]},
        "revalidation": {
            "status": "confirmed", "guarantee_verified": True, "quotes_fresh": True,
            "force_fresh": True, "episode_since": now - 60,
            "confirmed_profit": 10.0, "requested_at": now - 5, "completed_at": now - 4,
            "legs": [
                {"bookmaker": "BookA", "fixture_id": "f1", "market_id": "m1", "selection_id": "s1",
                 "price": 2.20, "confirmed_at": now - 2, "quote_updated_at": now - 100},
                {"bookmaker": "BookB", "fixture_id": "f2", "market_id": "m2", "selection_id": "s2",
                 "price": 2.20, "confirmed_at": now - 2, "quote_updated_at": now - 2},
            ],
        },
    }
    row.update(over)
    return row


def _alerter(clock, http=None, **kw):
    return TelegramAlerter(TOKEN, "42", clock=lambda: clock[0], opener=http or _FakeHTTP(),
                           background=False, **kw)


def test_send_format_and_links() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = _alerter(clock, http)
    row = _row()
    assert a.notify(row, row) is True
    assert len(http.calls) == 1
    url, body = http.calls[0]
    assert url.endswith("/sendMessage") and TOKEN in url
    text = body["text"]
    assert TOKEN not in text and body["chat_id"] == "42" and body["parse_mode"] == "HTML"
    for must in ("PLNE OVERENÁ ARBITRÁŽ", "Domáci FC", "Hostia United", "Futbal", tg.ARB_URL, tg.BETTRACKER_URL,
                 "BookA", "2.20", "45.45", "10.00"):
        assert must in text, (must, text)


def test_disabled_no_network() -> None:
    http = _FakeHTTP()
    assert TelegramAlerter("", "", opener=http, background=False).notify(_row(), _row()) is False
    with patch.dict(os.environ, {}, clear=True):
        al = TelegramAlerter.from_env(opener=http, background=False)
        assert al.enabled is False and al.notify(_row(), _row()) is False
    assert http.calls == []


def test_gating_table() -> None:
    def mut(**kw):
        r = _row()
        for k, v in kw.items():
            if k == "reval":
                r["revalidation"].update(v)
            elif k == "rleg":
                for l in r["revalidation"]["legs"]:
                    l.update(v)
            elif k == "cat":
                for l in r["revalidation"]["legs"]:
                    l["confirmed_at"] = NOW + v
            elif k == "event":
                r["event"].update(v)
            elif k == "allocleg":
                r["allocation"]["legs"][0].update(v)
            elif k == "leg0":
                r["legs"][0].update(v)
            else:
                r[k] = v
        if "profit" in kw:
            r["revalidation"]["confirmed_profit"] = kw["profit"]
            r["allocation"]["profit_pct"] = kw["profit"]
        return r

    bad = [
        mut(actionable=False), mut(live=True), mut(state="invalid"),
        mut(identity_verified=False), mut(identity_provisional=True),
        mut(identity_valid_until=None), mut(identity_valid_until=NOW - 1),
        mut(settlement="unverified"), mut(settlement_status="unknown"),
        mut(settlement_status="incompatible"), mut(klass="provisional"),
        mut(pending_recheck=True, reval={"force_fresh": False}),
        mut(pending_recheck=True, cat=-8),                # force_fresh, ale cat < requested_at
        mut(reval={"episode_since": NOW - 999}),          # epizóda z iného života
        mut(active_since=None, first_seen=None),
        mut(actionable_until=NOW - 1),
        mut(event={"live": True}), mut(event={"start": None}), mut(event={"start": NOW - 10}),
        mut(reval={"status": "refreshing"}), mut(reval={"status": "estimated"}),
        mut(reval={"status": "invalidated"}), mut(reval={"guarantee_verified": False}),
        mut(reval={"quotes_fresh": False}), mut(reval={"requested_at": None}),
        mut(reval={"completed_at": None}), mut(reval={"confirmed_profit": 0.0}),
        mut(allocation={"valid": True, "guarantee_safe": False, "profit_pct": 10.0, "legs": []}),
        mut(allocleg={"stake": 1.0}),                       # stake nesedí s riadkom
        mut(leg0={"price": 2.50}),                          # cena riadka ≠ alokácia
        mut(cat=-40),                                       # staršie než limit (ROI 10% → 15s)
    ]
    http = _FakeHTTP()
    a = _alerter([NOW], http)
    for r in bad:
        assert alertable(r, NOW) is False, r.get("key")
        assert a.notify(r, r) is False
    assert http.calls == []
    # starý immutable kurz (quote_updated_at=now-100) s čerstvým confirmed_at PREJDE:
    assert alertable(_row(), NOW) is True
    # pending_recheck (ROI>=10% anomália) s force_fresh + cat>=requested_at PREJDE:
    assert alertable(mut(pending_recheck=True), NOW) is True
    # ROI 25 %: potvrdenie pred requested_at zlé, po ňom dobré
    hi = mut(profit=25.0, cat=-8)
    assert alertable(hi, NOW) is False
    ok_hi = mut(profit=25.0)
    assert alertable(ok_hi, NOW) is True


def test_dedup_identity_only_and_episode_recheck() -> None:
    clock, http = [NOW], _FakeHTTP()
    a = TelegramAlerter(TOKEN, "42", clock=lambda: clock[0], opener=http, background=False)
    assert a.notify(_row(), _row()) is True
    assert a.notify(_row(), _row()) is False
    churn = _row(active_since=NOW - 5)                    # nová epizóda + iná cena/ROI
    churn["legs"][0]["price"] = 2.30
    churn["allocation"]["legs"][0]["price"] = 2.30
    churn["revalidation"]["legs"][0]["price"] = 2.30
    churn["allocation"]["legs"][0]["stake"] = churn["legs"][0]["stake"] = 44.0
    churn["profit"] = churn["confirmed_profit"] = 11.0
    churn["revalidation"]["confirmed_profit"] = 11.0
    churn["allocation"]["profit_pct"] = 11.0
    churn["revalidation"]["episode_since"] = NOW - 5
    assert alertable(churn, NOW)
    assert a.notify(churn, churn) is False                # cooldown len na identitu (key), nie epizódu/cenu
    renamed = _row()
    renamed["event"] = {**renamed["event"], "home": "Úplne Iný Názov", "away": "Druhý Iný"}
    clock2_http = _FakeHTTP()
    b = TelegramAlerter(TOKEN, "42", clock=lambda: NOW, opener=clock2_http, background=False)
    assert b.notify(renamed, renamed) is True              # nový alerter: názov vo formáte nevadí
    # Display zmena nesmie obísť existujúci cooldown toho istého alertera:
    assert a.notify(renamed, renamed) is False
    clock[0] = NOW + 3601
    later = _row(now=clock[0])
    later["actionable_until"] = clock[0] + 25
    later["event"] = {**later["event"], "start": clock[0] + 86400}
    later["identity_valid_until"] = clock[0] + 3600
    later["active_since"] = later["first_seen"] = clock[0] - 60
    later["revalidation"]["requested_at"] = clock[0] - 5
    later["revalidation"]["completed_at"] = clock[0] - 4
    for l in later["revalidation"]["legs"]:
        l["confirmed_at"] = clock[0] - 2
        l["quote_updated_at"] = clock[0] - 2
    assert a.notify(later, later) is True
    assert len(http.calls) == 2
    a.close()


def test_worker_recheck_and_backlog_reject() -> None:
    """Worker tesne pred HTTP refreshne pohľad; backlog odmieta namiesto rastu fronty."""
    clock, http = [NOW], _FakeHTTP(delay=0.5)
    a = TelegramAlerter(TOKEN, "42", clock=lambda: clock[0], opener=http, background=True)
    try:
        def row_i(i):
            r = _row(key=f"opp{i}")
            r["event"] = {**r["event"], "home": f"Domáci {i}"}
            return r
        # obsadí jediný worker; ďalšie 3 vstúpia do fronty (semafór 4), 5. je odmietnutá
        results = [a.notify(row_i(i), row_i(i)) for i in range(6)]
        assert results.count(True) <= 4, results
        assert results[-1] is False, results
        rejected = row_i(5)
        time.sleep(2.5)
        assert 1 <= len(http.calls) <= 4, len(http.calls)
        # odmietnutý backlog: žiadny 1h claim → po uvoľnení fronty smie prejsť
        assert a.notify(rejected, rejected) is True
        time.sleep(1.0)
    finally:
        a.close()
    # finálny recheck: refresh vracia stale pohľad → worker nič nepošle
    http2 = _FakeHTTP()
    b = TelegramAlerter(TOKEN, "42", clock=lambda: NOW, opener=http2, background=False)
    try:
        stale = _row(actionable=False)
        assert b.notify(_row(), refresh=lambda k: stale) is False
        assert _alerter([NOW], http2).notify(_row(), refresh=lambda k: _row(active_since=NOW-1)) is False
        assert http2.calls == []
        good = _row()
        assert _alerter([NOW], http2).notify(good, refresh=lambda k: good) is True
        assert len(http2.calls) == 1
    finally:
        b.close()


def test_send_time_recheck_sync() -> None:
    http = _FakeHTTP()
    a = _alerter([NOW], http)
    assert a.notify(_row(), _row(actionable=False)) is False
    assert a.notify(_row(), None, refresh=lambda k: _row(actionable=False)) is False
    # failed refresh nesmie otráviť 1h cooldown — rovnaký alerter smie skúsiť znova
    assert a.notify(_row(), _row(), refresh=lambda k: _row()) is True
    assert len(http.calls) == 1


def test_daily_limit_delay_without_inspector_callback():
    for remaining in (5.0, 4.99):
        clock, http = [NOW], _FakeHTTP()
        checks = []

        def limit():
            checks.append(clock[0])
            if len(checks) == 2:
                clock[0] += 8 - remaining

        alerts = _alerter(clock, http, daily_limit_provider=limit)
        assert alerts.notify(_row(actionable_until=NOW + 8)) == (remaining == 5)
        assert len(checks) == 2 and len(http.calls) == int(remaining == 5)
        if remaining < 5:
            assert alerts.stats_snapshot()["gate_rejections"] == {"window_too_short": 1}


def test_exception_never_raises_or_leaks() -> None:
    records = []

    class _H(logging.Handler):
        def emit(self, r):
            records.append(r.getMessage())

    http = _FakeHTTP(fail=True)
    a = _alerter([NOW], http)
    lg = logging.getLogger(tg.__name__)
    lg.addHandler(_H())
    lg.setLevel(logging.DEBUG)
    try:
        assert a.notify(_row(), _row()) is False
    finally:
        lg.handlers = [h for h in lg.handlers if not isinstance(h, _H)]
    assert len(http.calls) == 1
    assert all(TOKEN not in m and "falošný transport" not in m for m in records), records


def test_cli_test_sends_once() -> None:
    http = _FakeHTTP()
    with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "42"}):
        assert main(["--test"], opener=http) == 0
    assert len(http.calls) == 1
    _url, body = http.calls[0]
    assert "Test" in body["text"] and TOKEN not in body["text"]
    with patch.dict(os.environ, {}, clear=True):
        assert main(["--test"], opener=http) != 0
    assert len(http.calls) == 1
    assert main([], opener=http) == 2
    assert tg._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.test/") is None


def test_format_direct() -> None:
    text = format_alert(_row())
    assert tg.ARB_URL in text and tg.BETTRACKER_URL in text and "Platné do" in text


# ---------- reálny offline integration test: Lane.view + skutočný ArbRevalidator ----------

class _Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


class _FakeHub:
    """In-memory store pre skutočný ArbRevalidator (rovnaký povrch ako tests_revalidation)."""

    def __init__(self, clock):
        self.clock, self.fixtures = clock, {}

    def current_fixture(self, bk, src, fid, now, *, market_id=None):
        fx = self.fixtures.get((bk, src, fid))
        return (fx, None, None) if fx is not None else None

    def source_state(self, bk, src, now=None):
        return {"bookmaker": bk, "source": src, "usable": True, "state": "usable",
                "reasons": [], "age": 1.0, "deadline": None, "epoch": "e1", "seq": 1}

    def refresh_market(self, bk, src, req):
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, bk, req.fixture_id,
                                         refresh_mod.STATUS_REFRESHED, matched_requested_markets=True,
                                         matched_requested_selections=True)


def _fx(fid, now, price):
    m = contract.Market("m1", "Winner", (contract.Selection("s1" if fid == "f1" else "s2", "Sel", price),),
                        status=contract.OPEN, confirmed_at=now, observed_at=now)
    return contract.Fixture(fid, f"{fid} event", "soccer", now, 3600.0, (m,), sport="tennis",
                            home="Domáci FC", away="Hostia United", start=now + 86400, complete=True)


def test_real_lane_view_and_revalidator_integration() -> None:
    """Skutočný Lane + ArbRevalidator: potvrdený PREMATCH → presne 1 mock HTTP; bloky → 0."""
    clock = _Clock()
    now = clock.t
    hub = _FakeHub(clock)
    hub.fixtures[("BookA", "prematch", "f1")] = _fx("f1", now, 2.20)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx("f2", now, 2.20)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)

    arb = ArbSearch.__new__(ArbSearch)
    arb.hub, arb._clock, arb.running = hub, clock, True
    arb._lock = threading.Lock()
    arb._wake = threading.Event()
    arb._worker_id, arb._worker_stopping = 0, False
    arb._thread = arb._worker_owner = None
    arb.error = None
    arb.revalidator = rev
    arb._reval_last, arb._reval_runs = {}, {}
    arb.lanes = {}
    arb.telegram_alerter = None

    lane = Lane.__new__(Lane)
    lane.search, lane.key, lane.opps = arb, "A", {}
    arb.lanes["A"] = lane

    opp = {"key": "opp-real", "live": False, "state": "active", "profit": 10.0,
           "market": "h2h", "label": "1X2/víťaz", "settlement": "verified", "klass": "confirmed",
           "settlement_status": "compatible", "pending_recheck": True,
           "settlement_tiers": {"completed": "verified", "postponement": "verified"},
           "identity_verified": True, "identity_provisional": False,
           "identity_valid_until": now + 3600, "stake": 90.90,
           "active_since": now - 60, "first_seen": now - 60, "last_seen": now, "max_age": 300.0,
           "event": {"sport": "tennis", "league": "ATP Test", "home": "Domáci FC", "away": "Hostia United",
                     "start": now + 86400, "live": False},
           "legs": [
               {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
                "selection_id": "s1", "price": 2.20, "outcome": "home", "updated": now - 100,
                "selection_name": "Domáci", "market_name": "1X2"},
               {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m1",
                "selection_id": "s2", "price": 2.20, "outcome": "away", "updated": now - 100,
                "selection_name": "Hostia", "market_name": "1X2"},
           ]}
    lane.opps["opp-real"] = opp

    http = _FakeHTTP()
    alerter = TelegramAlerter(TOKEN, "42", clock=clock, opener=http, background=False)
    arb.history = SimpleNamespace(write=lambda rows: True)
    arb.compare = SimpleNamespace(run=None)
    lane.last_input = None
    arb._meta = lambda *args: {}
    arb.telegram_alerter = TelegramAlerter(TOKEN, "42", clock=clock, opener=http)
    rev.set_transition_hook(arb._on_revalidation_transition)

    # 1) Detekcia (bez revalidácie): view nie je actionable → žiadny HTTP.
    rows = lane.view(True)
    assert rows and rows[0].get("actionable") is not True, rows
    assert alerter.notify(opp, next((r for r in rows if r["key"] == "opp-real"), None)) is False
    assert http.calls == []

    # 2) Skutočná revalidácia (sync) s čerstvým confirmed_at → confirmed + guarantee_safe.
    res = rev.revalidate_sync(opp, None, now=now, force=True)
    assert res["status"] == "confirmed" and res.get("guarantee_verified") is True, res
    assert res.get("allocation") and res["allocation"].get("guarantee_safe") is True, res
    rows = lane.view(True)
    view_row = next(r for r in rows if r["key"] == "opp-real")
    assert view_row.get("actionable") is True, view_row
    arb.telegram_alerter.close(wait=True)
    assert len(http.calls) == 1, (arb.error, res["status"])

    # 3) Blok: rovnaký riadok so settlement unknown → view nie je actionable, 0 nových HTTP.
    opp2 = {**opp, "key": "opp-blocked", "settlement": "unverified", "settlement_status": "unknown"}
    lane.opps["opp-blocked"] = opp2
    rows2 = lane.view(True)
    blocked = next(r for r in rows2 if r["key"] == "opp-blocked")
    assert blocked.get("actionable") is not True
    assert alerter.notify(opp2, blocked) is False
    assert len(http.calls) == 1
    rev.close(wait=False)



def test_sync_hook_no_deadlock_and_pending_recheck() -> None:
    """_on_revalidation_transition s background=False alerterom nesmie deadlocknúť
    a pending_recheck=True riadok po force revalidácii prejde bránou."""
    import threading as _th
    clock = _Clock()
    now = clock.t
    hub = _FakeHub(clock)
    hub.fixtures[("BookA", "prematch", "f1")] = _fx("f1", now, 2.20)
    hub.fixtures[("BookB", "prematch", "f2")] = _fx("f2", now, 2.20)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False)
    arb = ArbSearch.__new__(ArbSearch)
    arb.hub, arb._clock, arb.running = hub, clock, True
    arb._lock = _th.Lock()
    arb._wake = _th.Event()
    arb._worker_id, arb._worker_stopping = 0, False
    arb._thread = arb._worker_owner = None
    arb.error = None
    arb.revalidator = rev
    arb._reval_last, arb._reval_runs = {}, {}
    arb.lanes = {}
    lane = Lane.__new__(Lane)
    lane.search, lane.key, lane.opps = arb, "A", {}
    arb.lanes["A"] = lane
    arb.history = SimpleNamespace(write=lambda rows: True)
    arb.compare = SimpleNamespace(run=None)
    arb._meta = lambda *a: {}
    lane.last_input = None
    opp = {"key": "opp-sync", "live": False, "state": "active", "profit": 12.0,
           "market": "h2h", "label": "1X2", "settlement": "verified", "klass": "confirmed",
           "settlement_status": "compatible", "pending_recheck": True,
           "settlement_tiers": {"completed": "verified", "postponement": "verified"},
           "identity_verified": True, "identity_provisional": False,
           "identity_valid_until": now + 3600, "stake": 90.90,
           "active_since": now - 60, "first_seen": now - 60, "last_seen": now, "max_age": 300.0,
           "event": {"sport": "tennis", "league": "ATP", "home": "H", "away": "A",
                     "start": now + 86400, "live": False},
           "legs": [
               {"bookmaker": "BookA", "source": "prematch", "fixture": "f1", "market_id": "m1",
                "selection_id": "s1", "price": 2.20, "outcome": "home", "updated": now - 100},
               {"bookmaker": "BookB", "source": "prematch", "fixture": "f2", "market_id": "m1",
                "selection_id": "s2", "price": 2.20, "outcome": "away", "updated": now - 100}]}
    lane.opps["opp-sync"] = opp
    http = _FakeHTTP()
    arb.telegram_alerter = TelegramAlerter(TOKEN, "42", clock=clock, opener=http, background=False)
    rev.set_transition_hook(arb._on_revalidation_transition)
    done = _th.Event()
    def run_sync():
        try:
            rev.revalidate_sync(opp, None, now=now, force=True)
        finally:
            done.set()
    th = _th.Thread(target=run_sync, daemon=True)
    th.start()
    assert done.wait(timeout=10), "sync hook deadlockol (background=False cez _lock)"
    th.join(timeout=5)
    assert len(http.calls) == 1, http.calls
    arb.telegram_alerter.close()
    rev.close(wait=False)

def _manual_row(now=NOW, **over):
    row = _row(now)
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
    row["legs"] = [{**alloc_legs[0], "outcome": "home", "market_name": "1X2", "selection_name": "Domáci", "stake": None},
                   {**alloc_legs[1], "outcome": "away", "market_name": "1X2", "selection_name": "Hostia", "stake": None}]
    row["revalidation"] = {
        "status": "estimated", "guarantee_verified": False, "quotes_fresh": True,
        "force_fresh": True, "episode_since": now - 60,
        "confirmed_profit": None, "estimated_profit": 10.0, "requested_at": now - 5, "completed_at": now - 4,
        "legs": [
            {"bookmaker": "BookA", "fixture_id": "f1", "market_id": "m1", "selection_id": "s1",
             "price": 2.20, "confirmed_at": now - 2, "quote_updated_at": now - 100},
            {"bookmaker": "BookB", "fixture_id": "f2", "market_id": "m2", "selection_id": "s2",
             "price": 2.20, "confirmed_at": now - 2, "quote_updated_at": now - 2},
        ],
        "allocation": {"valid": True, "preliminary": True, "guarantee_safe": False,
                       "payout_basis": "market_outcomes", "states": [{"k": 1}], "profit_pct": 10.0,
                       "total_stake": 90.90, "legs": [dict(l) for l in alloc_legs]},
    }
    row.update(over)
    return row


def test_manual_review_accepts_each_unverified_axis() -> None:
    # pravidlá neoverené, identita overená
    r = _manual_row(settlement="unverified", settlement_status="unknown")
    assert alertable(r, NOW) is True
    assert alertable(r, NOW, manual_review=False) is False
    text = format_alert(r)
    assert "RUČNÁ KONTROLA PRAVIDIEL" in text and "PLNE OVERENÁ" not in text
    assert "RUČNÁ KONTROLA ZÁPASU" not in text
    assert "Domáci FC" in text and "Hostia United" in text and "45.45" in text
    # identita diagnostická (nízke skóre), pravidlá overené
    d = _manual_row(identity_verified=False, identity_provisional=True, klass="provisional",
                    identity_valid_until=None, match_confidence={"score": 42, "pairs": []})
    assert alertable(d, NOW) is True
    text = format_alert(d)
    assert "RUČNÁ KONTROLA ZÁPASU" in text and "42 %" in text
    assert "RUČNÁ KONTROLA PRAVIDIEL" not in text
    assert "Domáci FC" in text and "Hostia United" in text
    # overená cesta rozlíši hlavičku
    assert "PLNE OVERENÁ ARBITRÁŽ" in format_alert(_row())
    assert "RUČNÁ KONTROLA" not in format_alert(_row())


def test_postponement_variance_never_guaranteed() -> None:
    tiers = {"completed": "verified", "postponement": "different"}
    for status in ("different", "unverified"):
        confirmed = dict(_row(), settlement_tiers=dict(tiers, postponement=status))
        assert alertable(confirmed, NOW)
        assert "odložení" in format_alert(confirmed) or "Odklad" in format_alert(confirmed)
        assert not alertable(dict(confirmed, settlement_tiers=dict(tiers, completed="unverified")), NOW)
    assert not alertable(dict(_row(), settlement_tiers=None), NOW)
    row = _manual_row(settlement="unverified", settlement_status="unknown", settlement_tiers=tiers)
    assert alertable(row, NOW) and not alertable(row, NOW, manual_review=False)
    text = format_alert(row)
    assert "RUČNÁ KONTROLA PRAVIDIEL" in text and "PLNE OVERENÁ" not in text
    assert "dohraného zápasu" in text and "odložení" in text
    tiers["completed"] = "incompatible"
    assert not alertable(row, NOW)


def test_manual_review_rejects_closed_gates() -> None:
    def mut(**kw):
        r = _manual_row(settlement="unverified", settlement_status="unknown")
        for k, v in kw.items():
            if k == "reval":
                r["revalidation"].update(v)
            elif k == "alloc":
                r["revalidation"]["allocation"].update(v)
            elif k == "cat":
                for l in r["revalidation"]["legs"]:
                    l["confirmed_at"] = NOW + v
            elif k == "event":
                r["event"].update(v)
            else:
                r[k] = v
        if "profit" in kw:
            r["revalidation"]["estimated_profit"] = kw["profit"]
            r["revalidation"]["allocation"]["profit_pct"] = kw["profit"]
        return r
    bad = [
        mut(manual_review_until=None), mut(manual_review_until=NOW - 1),
        mut(settlement_status="incompatible"), mut(settlement="incompatible"),
        mut(settlement_status="compatible"), mut(klass="provisional"),
        mut(identity_verified=False, identity_provisional=True),
        mut(reval={"status": "invalidated"}), mut(reval={"status": "confirmed"}),
        mut(reval={"status": "refreshing"}), mut(reval={"status": "detected"}),
        mut(reval={"guarantee_verified": True}), mut(reval={"quotes_fresh": False}),
        mut(reval={"episode_since": NOW - 999}),
        mut(alloc={"preliminary": False}), mut(alloc={"guarantee_safe": True}),
        mut(alloc={"valid": False}), mut(alloc={"payout_basis": "legs_only"}),
        mut(alloc={"states": []}), mut(alloc={"profit_pct": 9.0}),
        mut(live=True), mut(event={"live": True}), mut(event={"start": NOW - 10}),
        mut(cat=-40), mut(profit=25.0, cat=-8),
        mut(pending_recheck=True, reval={"force_fresh": False}),
        mut(pending_recheck=True, cat=-8),
    ]
    for r in bad:
        assert alertable(r, NOW) is False
    # both-verified estimated: žiadna garancia → odmietni
    both = _manual_row()
    assert alertable(both, NOW) is False
    # >=20 % s potvrdením po požiadavke prejde
    assert alertable(mut(profit=25.0), NOW) is True
    # diagnostika bez skóre/tímov → odmietni
    diag = _manual_row(identity_verified=False, identity_provisional=True, klass="provisional",
                       identity_valid_until=None, match_confidence={"score": None, "pairs": []})
    assert alertable(diag, NOW) is False
    diag2 = _manual_row(identity_verified=False, identity_provisional=True, klass="provisional",
                        identity_valid_until=None, match_confidence={"score": 80, "pairs": []},
                        event={"sport": "soccer", "league": "Liga", "home": "", "away": "",
                               "start": NOW + 86400, "live": False})
    assert alertable(diag2, NOW) is False


def test_manual_review_strict_flag_and_env() -> None:
    http = _FakeHTTP()
    clock = [NOW]
    strict = TelegramAlerter(TOKEN, "42", clock=lambda: clock[0], opener=http,
                             background=False, manual_review=False)
    assert strict.notify(_manual_row(settlement="unverified", settlement_status="unknown"),
                         _manual_row(settlement="unverified", settlement_status="unknown")) is False
    assert strict.notify(_row(), _row()) is True
    assert len(http.calls) == 1
    with patch.dict(os.environ, {"TELEGRAM_MANUAL_REVIEW": "0"}):
        env_off = TelegramAlerter.from_env(opener=_FakeHTTP(), background=False)
        assert env_off.manual_review is False
    with patch.dict(os.environ, {"TELEGRAM_MANUAL_REVIEW": "1"}):
        env_on = TelegramAlerter.from_env(opener=_FakeHTTP(), background=False)
        assert env_on.manual_review is True


def test_manual_review_dedup_and_send_time_freshness() -> None:
    http = _FakeHTTP()
    a = _alerter([NOW], http)
    r = _manual_row(settlement="unverified", settlement_status="unknown")
    assert a.notify(r, r) is True
    assert a.notify(r, r) is False               # 60 min cooldown na key+native nohy
    assert len(http.calls) == 1
    stale = _manual_row(settlement="unverified", settlement_status="unknown", manual_review_until=NOW - 1)
    b = _alerter([NOW], _FakeHTTP())
    assert b.notify(stale, stale) is False
    ghost = _manual_row(settlement="unverified", settlement_status="unknown", state="invalid")
    assert alertable(ghost, NOW) is False


@contextmanager
def _queued_alert(mode, *, price=2.10, before_transition=None, before_apply=None, late_apply=False,
                  market_only=False):
    """Real scan and revalidation. Hold only the Telegram worker's submission."""
    clock = _Clock()
    ep = Endpoint("offline", "synthetic")
    hub = Hub([ep], {}, clock, min_free_mb=0)
    rev = ArbRevalidator(hub, clock=clock, auto_enabled=False, max_workers=1)
    jobs, sent, locked, five_seconds = [], [], [], []
    books = ("FortunaSK", "Tipos")
    batches, originals, tokens = {}, {}, {}

    def push(i, fx=None, *, remove=False, health=None):
        book = books[i]
        prev = batches.get(i)
        b = contract.Batch(book, "prematch", "test", prev.seq + 1 if prev else 1,
                           contract.DELTA if prev else contract.SNAPSHOT, clock(), health or contract.Health(True, "ok"),
                           after=prev.seq if prev else None, fixtures=() if remove else (fx,),
                           removed=(originals[i].id,) if remove else ())
        assert hub.push(book, b.source, contract.to_json(b)).status == "applied"
        batches[i] = b

    def current(i):
        return hub.current_fixture(books[i], "prematch", originals[i].id, clock(), market_id="ou2.5")

    def offered():
        for i in range(2):
            hit = current(i)
            if not hit or hit[2] != tokens[i] or hit[0].live or hit[0].status != contract.OPEN:
                return False
            if len(hit[0].markets) != 1:
                return False
            m, = hit[0].markets
            sel = originals[i].markets[0].selections[i]
            if (m.status != contract.OPEN or m.semantics.line != 2.5 or sel not in m.selections
                    or contract.market_min_multiple(m) > 1
                    or (not market_only and not contract.selection_stamp(m.selections[i]))
                    or clock() - m.confirmed_at > (m.max_age or hit[0].max_age)):
                return False
        return True

    def change(i, kind):
        fx = originals[i]
        m, = fx.markets
        sels = list(m.selections)
        if kind == "continuity":
            push(i, remove=True)
        elif kind == "removed":
            return push(i, remove=True)
        elif kind == "unrelated":
            return push(i, replace(fx, id="other-match", name="Gamma - Delta", home="Gamma", away="Delta", refs={}))
        elif kind in ("interrupted", "short_health"):
            other = replace(fx, id="other", refs={})
            if kind == "short_health":
                return push(i, other, health=contract.Health(True, "ok", ttl=2))
            push(i, other, health=contract.Health(False, "stopped"))
            return push(i, other)
        elif kind == "epoch":
            batch = replace(batches[i], epoch="next", kind=contract.SNAPSHOT, after=None, seq=1)
            assert hub.push(books[i], batch.source, contract.to_json(batch)).status == "applied"
            return
        elif kind == "market_confirmed":
            prev = batches[i]
            batch = replace(prev, seq=prev.seq + 1, after=prev.seq, kind=contract.DELTA, at=clock(),
                            fixtures=(), market_confirmed=((fx.id, m.id, clock()),))
            assert hub.push(books[i], batch.source, contract.to_json(batch)).status == "applied"
            batches[i] = batch
            return
        elif kind == "no_market":
            return push(i, replace(fx, markets=()))
        elif kind == "source":
            ep.listed.remove((books[i], "prematch"))
            return
        elif kind == "live":
            fx = replace(fx, live=True)
        elif kind == "fixture":
            fx = replace(fx, status=contract.SUSPENDED)
        elif kind == "market":
            m = replace(m, status=contract.SUSPENDED)
        elif kind == "combo_only":
            m = replace(m, extra={"min_multiple": 2})
        elif kind == "duplicate":
            return push(i, replace(fx, markets=(m, replace(m, id="second-total"))))
        elif kind in ("empty_stream", "competing"):
            # The original stream still has the same price and continuity,
            # but a newer stream now owns this market.
            ep.listed.add((books[i], "other"))
            newer = replace(fx, markets=(replace(m, confirmed_at=clock()),))
            batch = contract.Batch(books[i], "other", "test", 1 if kind == "empty_stream" else 2,
                                   contract.SNAPSHOT, clock(), contract.Health(True, "ok"),
                                   fixtures=() if kind == "empty_stream" else (newer,))
            assert hub.push(books[i], "other", contract.to_json(batch)).status == "applied"
            return
        elif kind == "line":
            m = replace(m, semantics=replace(m.semantics, line=3.5))
        elif kind == "expired":
            m = replace(m, max_age=0.5)
        elif kind == "expires_soon":
            m = replace(m, max_age=2)
        elif kind == "six_seconds":
            m = replace(m, max_age=6)
        elif kind == "missing":
            sels[i] = replace(sels[i], id="replacement")
        elif kind == "price":
            sels[i] = replace(sels[i], price=1.50)
        elif kind == "neighbor":
            sels[1-i] = replace(sels[1-i], price=1.50)
        elif kind == "selection":
            sels[i] = replace(sels[i], status=contract.SUSPENDED)
        elif kind == "role":
            sels[0], sels[1] = replace(sels[0], role="under"), replace(sels[1], role="over")
        elif kind == "receipt":
            sels[i] = replace(sels[i], extra={})
        elif kind == "retained":
            m = replace(m, confirmed_at=clock())
            sels[1-i] = replace(sels[1-i], extra={"confirmed_at": clock()})
        elif kind == "partial":
            m = replace(m, confirmed_at=clock(), extra={"partial_source": "overview"})
            fx = replace(fx, complete=False)
        elif kind in ("reconfirm", "short_reconfirm"):
            m = replace(m, confirmed_at=clock(), max_age=6 if kind == "short_reconfirm" else m.max_age)
            if not market_only:
                sels = [replace(s, extra={"confirmed_at": clock()}) for s in sels]
        else:
            raise AssertionError(kind)
        push(i, replace(fx, markets=(replace(m, selections=tuple(sels)),)))

    def opener(req, **kwargs):
        locked.extend((search._lock.locked(), alerts._lock.locked(), hub._stores_lock._is_owned()))
        text = json.loads(req.data)["text"]
        sent.append((offered(), "RUČNÁ KONTROLA" in text))
        five_seconds.append("zostáva 5 s" in text)
        return _Resp()

    def context(*args, **kwargs):
        locked.append(search._lock.locked())
        return {}

    def refresh(book, source, req):
        return refresh_mod.RefreshResult(req.request_id, req.candidate_id, book, req.fixture_id,
                                         refresh_mod.STATUS_REFRESHED, matched_requested_markets=True,
                                         matched_requested_selections=True)

    def scan(interrupt=None):
        inp = search._input()
        check = search._check(inp)
        if interrupt:
            interrupt()
        search._lane_run(search.lanes["A"], inp, check, search.compare.run["id"])

    def deliver():
        assert len(jobs) == 1
        fn, args = jobs.pop()
        return fn(*args)

    hub._refresh_fn = refresh
    alerts = TelegramAlerter(TOKEN, "offline", clock=clock, opener=opener, config={"quiet_hours_enabled": False})
    history = SimpleNamespace(write=lambda rows: True, save_run=lambda record: True, active_episode_context=context,
                              active_records=lambda *a, **kw: [], stats=lambda: {})
    search = ArbSearch(hub, clock, revalidator=rev, history=history, telegram_alerter=alerts)
    search.params["stake"] = 100.0
    search.running = search._hub_computing = True  # no background wake or scan
    try:
        evidence = EvidenceSnapshot(NOW, True, (), frozenset())
        with patch.object(arb_mod, "evidence_snapshot", return_value=evidence), \
                patch.object(alerts._pool, "submit", lambda fn, *args: jobs.append((fn, args))):
            for i, book in enumerate(books):
                ep.listed.add((book, "prematch"))
                m = _totals(2.5, 1.8 if i else price, price if i else 1.8)
                labels = ("Nad (2.5)", "Pod (2.5)") if i else ("Viac ako 2.5", "Menej ako 2.5")
                m = replace(m, type_id="25" if i else "ufo:mtyp:00-0u", confirmed_at=NOW, observed_at=NOW,
                            name="Celkový počet gólov" if i else m.name,
                            selections=tuple(replace(s, name=n, extra={} if market_only else {"confirmed_at": NOW})
                                             for s, n in zip(m.selections, labels)))
                if mode == "unknown":
                    m = replace(m, type_id="unknown")
                originals[i] = contract.Fixture(
                    f"f{i}", "Alfa FC - Beta United", "soccer", NOW, 300.0, (m,), sport="soccer",
                    home="Alfa FC", away="Beta United", start=NOW + 3600, competition="Liga",
                    refs={} if mode == "provisional" else {"sportradar": "999"})
                push(i, originals[i])
                tokens[i] = current(i)[2]
            search._begin_run(search.profiles.snapshot(), NOW)
            assert offered()
            scan((lambda: change(*before_apply)) if before_apply else None)
            row, = search.opps.values()
            if late_apply:
                # The next scan is already computing when this episode's proof arrives.
                inp = search._input()
                check = search._check(inp)
                clock.t += 1
            if before_transition:
                def transition(rec):
                    change(*before_transition)
                    search._on_revalidation_transition(rec)
                rev.set_transition_hook(transition)
            if price >= 2.2:
                clock.t += 1
                for i in range(2):
                    change(i, "reconfirm")
            proof = rev.revalidate_sync(row)
            assert proof["status"] == ("confirmed" if mode == "confirmed" else "estimated")
            assert len(jobs) == 1 and not sent
            clock.t += 1
            if late_apply:
                assert inp.now < proof["completed_at"] < clock()
                search._lane_run(search.lanes["A"], inp, check, search.compare.run["id"])
                row, = search.opps.values()
            yield SimpleNamespace(clock=clock, search=search, alerts=alerts, rev=rev, row=row, proof=proof,
                                  change=change, offered=offered, scan=scan, deliver=deliver,
                                  sent=sent, jobs=jobs, locked=locked, five_seconds=five_seconds)
    finally:
        alerts.close()
        rev.close()
        hub.close()


def _change_while_waiting(case, change):
    """Block the real search lock between the bounded snapshot and final proof."""
    search = case.search
    lock, snapshot = search._lock, search._alert_snapshot
    ready, held, waiting = threading.Event(), threading.Event(), threading.Event()
    result = []

    def capture(legs):
        snap = snapshot(legs)
        ready.set()
        assert held.wait(5)
        return snap

    def enter():
        if not lock.acquire(blocking=False):
            waiting.set()
            assert lock.acquire(timeout=5)

    with patch.object(search, "_alert_snapshot", capture), patch.object(search, "_lock", wraps=lock) as observed:
        observed.__enter__.side_effect = enter
        observed.__exit__.side_effect = lock.__exit__
        worker = threading.Thread(target=lambda: result.append(case.deliver()))
        worker.start()
        try:
            assert ready.wait(5)
            with lock:
                held.set()
                assert waiting.wait(5)
                change()
        finally:
            worker.join(5)
        assert not worker.is_alive() and len(result) == 1
    return result[0]


def test_telegram_late_apply_after_proof():
    with _queued_alert("confirmed", late_apply=True) as case:
        view, = case.search.lanes["A"].view(True)
        assert view["publication_verified"] and case.offered()
        delivered = case.deliver()
        assert case.row["publication_verified"] and delivered and case.sent == [(True, False)]


def test_telegram_late_apply_expired_proof():
    with _queued_alert("confirmed") as case:
        case.scan(lambda: setattr(case.clock, "t", NOW + 31))
        row, = case.search.opps.values()
        assert not row["publication_verified"]
        assert not case.deliver() and not case.sent


def test_telegram_lock_wait_unrelated_delta():
    with _queued_alert("confirmed") as case:
        delivered = _change_while_waiting(case, lambda: case.change(0, "unrelated"))
        assert case.offered() and not any(case.locked)
        assert delivered and case.sent == [(True, False)]


def test_telegram_lock_wait_relevant_changes():
    for kind in ("price", "removed", "continuity", "epoch", "source", "competing", "interrupted", "short_health"):
        with _queued_alert("confirmed") as case:
            if kind == "competing":
                case.change(0, "empty_stream")  # already in catalogue, no copy of f0 yet
            assert case.offered()
            assert not _change_while_waiting(case, lambda: case.change(0, kind)), kind
            assert not case.sent and case.alerts.stats_snapshot()["gate_rejections"] == {"offer_changed": 1}


def test_telegram_identity_renewal():
    with _queued_alert("confirmed") as case:
        until = case.row["identity_valid_until"]

        def renew():
            case.change(0, "reconfirm")
            case.change(1, "reconfirm")
            case.search.state()

        case.alerts._daily_limit_provider = renew
        delivered = case.deliver()
        assert case.row["identity_valid_until"] == until + 1 and case.offered()
        assert delivered and case.sent == [(True, False)]


def test_telegram_identity_revoked():
    for kind in ("expired", "different", "missing", "unbacked"):
        with _queued_alert("confirmed") as case:
            def revoke():
                if kind in ("different", "unbacked"):
                    if kind == "different":
                        case.row["event"] = dict(case.row["event"], home="Other")
                    case.row["identity_valid_until"] += 1
                else:
                    case.row["identity_valid_until"] = case.clock() if kind == "expired" else None

            case.alerts._daily_limit_provider = revoke
            assert not case.deliver() and not case.sent, kind


def test_telegram_native_ttl():
    for mode in ("confirmed", "provisional"):
        with _queued_alert(mode) as case:
            case.change(1, "expires_soon")  # 2 s maximum age, 1 s left
            assert case.offered()
            assert not case.deliver() and not case.sent
            assert case.alerts.stats_snapshot()["gate_rejections"] == {"window_too_short": 1}


def test_telegram_native_ttl_boundary():
    for delay, expected in ((0, True), (0.01, False)):
        with _queued_alert("confirmed") as case:
            case.change(0, "six_seconds")
            delivered = _change_while_waiting(case, lambda: setattr(case.clock, "t", case.clock() + delay))
            assert delivered == expected and len(case.sent) == int(expected)
            if expected:
                assert case.five_seconds == [True]


def test_telegram_fleet_bye_while_waiting():
    for kind in ("heartbeat", "bye", "withdrawn"):
        with _queued_alert("confirmed") as case:
            hub = case.search.hub
            producers = SimpleNamespace(allowed=lambda *_: True, priority=lambda _: 0, producers=lambda: {"offline"})
            fleet = Fleet(hub, producers, case.clock)
            envelope = dict(protocol=PROTOCOL, instance="main", run="test", sent_at=case.clock())
            assert fleet.receive("offline", envelope)[0] == 200
            stream = "offline/main/prematch"
            fleet.instances["offline", "main"].streams["FortunaSK", "prematch"] = StreamInfo(stream, "test")
            available = fleet.available
            reads, after_wait = [], []

            def observe(book, source, now):
                # Bind the queued leg's native source name to a real Fleet stream.
                reads.append((case.search._lock.locked(), hub._stores_lock._is_owned()))
                if kind == "withdrawn" and after_wait and book == "FortunaSK":
                    case.change(0, "removed")
                return available(book, stream if book == "FortunaSK" else source, now)

            def heartbeat():
                assert fleet.receive("offline", dict(envelope, bye=kind == "bye"))[0] == 200
                after_wait.append(True)

            with patch.object(fleet, "available", observe):
                delivered = _change_while_waiting(case, heartbeat)
            assert available("FortunaSK", stream, case.clock())[0] == ("producer_bye" if kind == "bye" else None)
            assert delivered == (kind == "heartbeat") and len(case.sent) == int(kind == "heartbeat"), kind
            assert reads and not any(search or store for search, store in reads)


def test_telegram_disabled_while_waiting():
    for update, reason in (({"alerts_enabled": False}, "alerts_disabled"),
                           ({"min_ttl_sec": 6}, "window_too_short")):
        with _queued_alert("confirmed") as case:
            case.change(0, "six_seconds")
            assert not _change_while_waiting(case, lambda: case.alerts.update_config(update))
            assert not case.sent and case.alerts.stats_snapshot()["gate_rejections"] == {reason: 1}


def test_telegram_market_only_confirmation():
    for mode in ("confirmed", "provisional"):
        for renewed in (None, "market_confirmed", "reconfirm"):
            with _queued_alert(mode, market_only=True) as case:
                assert all(leg["selection_confirmed_at"] is None for leg in case.proof["legs"])
                if renewed:
                    case.change(0, renewed)
                assert case.offered() and not case.row["publication_verified"]
                assert case.deliver() and case.sent == [(True, mode == "provisional")], (mode, renewed)


def test_telegram_market_only_no_extension():
    for kind in ("retained", "partial", "short_reconfirm", "price"):
        with _queued_alert("confirmed", market_only=True) as case:
            case.clock.t += 0.01
            case.change(0, kind)
            assert not case.deliver() and not case.sent, kind


def test_telegram_native_changes_while_queued():
    stale = []
    for mode in ("confirmed", "provisional"):
        for i in range(2):
            for kind in ("selection", "market", "fixture", "live", "price", "missing", "removed",
                         "line", "source", "continuity", "expired", "role", "receipt", "no_market"):
                with _queued_alert(mode) as case:
                    case.change(i, kind)
                    assert not case.offered(), (mode, i, kind)
                    if case.deliver() or case.sent or case.alerts.stats_snapshot()["attempted"]:
                        stale.append((mode, i, kind))
                    else:
                        assert case.alerts.stats_snapshot()["gate_rejections"] == {"offer_changed": 1}
    assert not stale, stale


def test_telegram_late_delta_before_callback_or_apply():
    for mode in ("confirmed", "provisional"):
        with _queued_alert(mode, before_transition=(1, "market")) as case:
            assert not case.offered()
            assert not case.deliver() and not case.sent
        with _queued_alert(mode) as case:
            case.scan(lambda: case.change(1, "neighbor"))
            assert case.rev.stats()["deduped_opp"] == 1
            assert case.offered() and case.deliver()
            assert case.sent == [(True, mode == "provisional")]
        with _queued_alert(mode) as case:
            case.scan(lambda: case.change(0, "selection"))
            assert case.rev.stats()["deduped_opp"] == 1
            assert not case.offered()
            assert not case.deliver() and not case.sent


def test_telegram_fresh_proof_after_continuity_break():
    # Same IDs/price reappear between _check and first apply: the new proof
    # alone cannot attest continuity with the detected offer.
    for mode in ("confirmed", "provisional"):
        with _queued_alert(mode, before_apply=(0, "continuity")) as case:
            assert not case.offered()
            assert not case.deliver() and not case.sent


def test_telegram_late_delta_and_state_while_queued():
    # apply reuses _check. A subsequent state() can withdraw the publication
    # while the original Telegram job and the revalidator's proof still exist.
    for kind in ("price", "market", "removed", "combo_only", "duplicate"):
        with _queued_alert("confirmed") as case:
            case.scan(lambda: case.change(0, kind))
            row, = case.search.opps.values()
            assert row["publication_verified"] and row["state"] == "active", kind
            observed = []

            def read_state():
                view, = case.search.state()["opportunities"]
                observed.append((view["state"], view["publication_verified"]))

            case.alerts._daily_limit_provider = read_state
            assert not case.deliver() and not case.sent, kind
            assert observed == [("invalid", False)], kind
            assert not row["publication_verified"] and row["state"] == "invalid"
            assert case.rev.state_for(row["key"])["status"] == "confirmed"
            assert case.alerts.stats_snapshot()["attempted"] == 0


def test_telegram_withdrawn_scan_or_publication():
    for kind in ("publication", "active"):
        with _queued_alert("confirmed") as case:
            assert case.row["publication_verified"]
            if kind == "publication":
                case.row["publication_verified"] = False
            else:
                case.search.lanes["A"]._active.pop(case.row["key"])
            assert not case.deliver() and not case.sent, kind


def test_telegram_market_excluded_without_state_read():
    for kind in ("combo_only", "duplicate", "competing"):
        with _queued_alert("confirmed") as case:
            case.change(0, kind)
            assert not case.deliver() and not case.sent, kind
            assert case.alerts.stats_snapshot()["attempted"] == 0


def test_telegram_retained_selection_does_not_inherit_market_refresh():
    for mode in ("confirmed", "provisional"):
        for price in (2.1, 2.5):
            with _queued_alert(mode, price=price) as case:
                case.change(0, "retained")
                assert not case.deliver() and not case.sent, (mode, price)


def test_telegram_dispatch_ignores_enclosing_check_snapshot():
    with _queued_alert("confirmed") as case:
        with case.search.hub.snapshot(case.clock()):
            case.change(1, "market")
            assert not case.deliver() and not case.sent


def test_telegram_valid_dispatch_reads_only_target_fixtures():
    with _queued_alert("confirmed") as case:
        # Observe until the transport boundary; the test's own offered() oracle
        # uses a full Hub snapshot after that boundary.
        hub = case.search.hub
        opener = case.alerts._opener
        reads = []
        with patch.object(hub, "lanes", wraps=hub.lanes) as all_lanes:
            def send(*args, **kwargs):
                reads.append(all_lanes.call_count)
                return opener(*args, **kwargs)

            case.alerts._opener = send
            assert case.deliver() and case.sent == [(True, False)]
        assert reads == [0] and not any(case.locked)


def test_telegram_delta_during_final_proof_read():
    for kind in ("removed", "expires_soon"):
        with _queued_alert("confirmed") as case:
            if kind == "expires_soon":
                case.change(1, kind)
            assert case.offered()
            state_for = case.rev.state_for

            def revoke(key):
                proof = state_for(key)
                if kind == "removed":
                    case.change(1, kind)
                else:
                    case.clock.t += 2
                return proof

            def after_format(*args, **kwargs):
                text = format_alert(*args, **kwargs)
                case.rev.state_for = revoke
                return text

            with patch.object(tg, "format_alert", after_format):
                assert not case.deliver() and not case.sent, kind
                assert not case.offered()


def test_telegram_proof_revoked_during_format():
    with _queued_alert("confirmed") as case:
        def revoke(*args, **kwargs):
            text = format_alert(*args, **kwargs)
            case.rev.prune(set())
            return text
        with patch.object(tg, "format_alert", revoke):
            assert not case.deliver() and case.offered() and not case.sent


def test_telegram_final_boundary_and_retry():
    for mode in ("confirmed", "provisional", "unknown"):
        with _queued_alert(mode) as case:
            case.alerts._daily_limit_provider = lambda: case.change(1, "line")
            assert not case.deliver() and not case.offered() and not case.sent
            case.alerts._daily_limit_provider = None
            case.change(0, "reconfirm")
            case.change(1, "reconfirm")
            case.rev.revalidate_sync(case.row, force=True)
            assert case.deliver()
            case.search._alert(case.row["key"], case.row["active_since"])
            assert not case.jobs and case.sent == [(True, mode != "confirmed")]
            assert not any(case.locked)


def test_telegram_final_ttl_and_high_roi():
    for mode in ("confirmed", "provisional"):
        for price, limit in ((2.10, 30), (2.20, 15), (2.50, 15)):
            for margin in (5, 4):
                with _queued_alert(mode, price=price) as case:
                    def delayed_limit():
                        case.clock.t = case.proof["completed_at"] + limit - margin
                    case.alerts._daily_limit_provider = delayed_limit
                    assert case.deliver() == (margin == 5), (mode, price, margin)
                    assert len(case.sent) == int(margin == 5)
                    if margin == 5:
                        assert case.five_seconds == [True]


def run() -> None:
    test_send_format_and_links()
    test_disabled_no_network()
    test_gating_table()
    test_dedup_identity_only_and_episode_recheck()
    test_worker_recheck_and_backlog_reject()
    test_send_time_recheck_sync()
    test_daily_limit_delay_without_inspector_callback()
    test_exception_never_raises_or_leaks()
    test_cli_test_sends_once()
    test_format_direct()
    test_real_lane_view_and_revalidator_integration()
    test_sync_hook_no_deadlock_and_pending_recheck()
    test_manual_review_accepts_each_unverified_axis()
    test_postponement_variance_never_guaranteed()
    test_manual_review_rejects_closed_gates()
    test_manual_review_strict_flag_and_env()
    test_manual_review_dedup_and_send_time_freshness()
    test_telegram_late_apply_after_proof()
    test_telegram_late_apply_expired_proof()
    test_telegram_lock_wait_unrelated_delta()
    test_telegram_lock_wait_relevant_changes()
    test_telegram_identity_renewal()
    test_telegram_identity_revoked()
    test_telegram_native_ttl()
    test_telegram_native_ttl_boundary()
    test_telegram_fleet_bye_while_waiting()
    test_telegram_disabled_while_waiting()
    test_telegram_market_only_confirmation()
    test_telegram_market_only_no_extension()
    test_telegram_native_changes_while_queued()
    test_telegram_late_delta_before_callback_or_apply()
    test_telegram_fresh_proof_after_continuity_break()
    test_telegram_late_delta_and_state_while_queued()
    test_telegram_withdrawn_scan_or_publication()
    test_telegram_market_excluded_without_state_read()
    test_telegram_retained_selection_does_not_inherit_market_refresh()
    test_telegram_dispatch_ignores_enclosing_check_snapshot()
    test_telegram_valid_dispatch_reads_only_target_fixtures()
    test_telegram_delta_during_final_proof_read()
    test_telegram_proof_revoked_during_format()
    test_telegram_final_boundary_and_retry()
    test_telegram_final_ttl_and_high_roi()
    print("telegram_alerts: OK")


if __name__ == "__main__":
    run()
