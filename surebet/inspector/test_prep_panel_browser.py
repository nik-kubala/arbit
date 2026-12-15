"""Offline headless Chromium E2E test for feat/unified-prep-panel (Features 1-5).

Runs a real localhost Inspector `make_server` wired to real `ArbSearch`, real
SQLite `ArbHistory`, real `PrefillTelemetryStore`, real `prefill_support`,
`ReviewQueue`, and `OutageMonitor`, serving the production static assets
(`index.html`, `app.css`, `execution.js`, `assisted.js`, `prep_panel.js`, `app.js`).

Network isolation:
- Chromium launches with `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1`.
- Every browser request is route-intercepted: only the local test server and
  a trapped in-memory stub for `http://127.0.0.1:18791/*` are answered; any
  external request is aborted and fails the test loudly.
- Zero live bookmaker traffic, zero SSH, zero real profiles.

Run:
    python3 -m surebet.inspector.test_prep_panel_browser [--shots /abs/dir]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from surebet import match_store
from surebet.ingestion.freshness import PrematchFreshnessPolicy
from surebet.inspector import prefill_support
from surebet.inspector.arb import ArbSearch
from surebet.inspector.arb_history import ArbHistory, group_key as history_group_key
from surebet.inspector.hub import Hub
from surebet.inspector.outages import OutageMonitor, register_outage_routes
from surebet.inspector.prefill_telemetry import PrefillTelemetryStore
from surebet.inspector.server import RouteRegistry, make_server
from surebet.review_queue import ReviewQueue, register_review_routes

HELPER_ORIGIN = "http://127.0.0.1:18791"
VIEWPORTS = (
    ("desktop", {"width": 1440, "height": 900}),
    ("mobile", {"width": 390, "height": 844}),
)


def chromium_exe(pw) -> str:
    for cand in (
        os.environ.get("SUREBET_TEST_CHROME"),
        os.environ.get("CHROME_FOR_TESTING"),
        pw.chromium.executable_path,
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
    ):
        if cand and Path(cand).is_file():
            return cand
    raise RuntimeError("No Chromium/Chrome binary found for headless E2E test.")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _deep_link(book: str, fid: str, mid: str, sid: str, url: str, *, betslip_url: str | None = None,
               prefill: bool = True) -> dict[str, Any]:
    return {
        "schema": "surebet-deeplink/1",
        "bookmaker": book,
        "native_event_id": fid,
        "native_market_id": mid,
        "native_selection_id": sid,
        "event_url": url,
        "betslip_url": betslip_url,
        "capabilities": {"event_link": True, "prefill_betslip": bool(prefill and betslip_url)},
        "limitations": [],
    }


def _reval_confirmed(row: dict[str, Any], *, confirmed_at: float, profit: float | None = None) -> dict[str, Any]:
    p = float(row["profit"] if profit is None else profit)
    legs = [
        {
            "bookmaker": l["bookmaker"],
            "fixture_id": l["fixture"],
            "market_id": l["market_id"],
            "selection_id": l["selection_id"],
            "outcome": l["outcome"],
            "price": l["price"],
            "status": "refreshed",
            "confirmed_at": confirmed_at,
            "quote_age_sec": 0.0,
            "quote_updated_at": confirmed_at,
        }
        for l in row["legs"]
    ]
    alloc_legs = [
        {
            "bookmaker": l["bookmaker"],
            "fixture": l["fixture"],
            "market_id": l["market_id"],
            "selection_id": l["selection_id"],
            "outcome": l["outcome"],
            "price": l["price"],
            "stake": l.get("stake") or 50.0,
            "payout": round((l.get("stake") or 50.0) * l["price"], 2),
        }
        for l in row["legs"]
    ]
    return {
        "opp_key": row["key"],
        "key": row["key"],
        "status": "confirmed",
        "confirmed_profit": p,
        "completed_at": confirmed_at,
        "episode_since": row["active_since"],
        "allocation": {
            "valid": True,
            "profitable": p > 0,
            "guarantee_safe": True,
            "profit_pct": p,
            "worst_profit": round(p, 2),
            "total_stake": 100.0,
            "payout_basis": "market_outcomes",
            "states": [{"state": "home", "payout": 104.2, "profit_eur": 4.2, "profit_pct": 4.2}],
            "legs": alloc_legs,
        },
        "legs": legs,
    }


class _DynamicRevalidator:
    """Offline revalidator keeping fresh confirmation timestamps synced to wall clock."""

    def __init__(self, confirmed_keys: dict[str, dict[str, Any]], clock):
        self._confirmed = confirmed_keys
        self._clock = clock
        self.policy = PrematchFreshnessPolicy()
        self.age_offset_sec = 4.0

    def state_for(self, key: str) -> dict[str, Any] | None:
        row = self._confirmed.get(key)
        if row is None:
            return None
        return _reval_confirmed(row, confirmed_at=self._clock() - self.age_offset_sec)

    def stats(self) -> dict[str, Any]:
        return {"enabled": True, "queue": 0, "in_flight": 0, "confirmed": len(self._confirmed)}


def _build_fixture_opps(now: float) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    ns = now + 7200.0
    ev_start = ns

    # Opp A: Fully realizable PREMATCH + returning (#7) + FortunaSK (1st storno) vs NikeSK (2nd storno)
    f_url_a = "https://www.ifortuna.sk/stavkovanie/futbal/sk/liga/slovan-sparta?filter=all&tab=offer"
    f_sid_a = "ufo:opt:abcd1234-ef56-mkt9-s1"
    f_bs_a = f_url_a + "&productSelections=PREMATCH-" + f_sid_a.replace(":", "%3A")
    n_url_a = "https://www.nike.sk/tipovanie/zapas/1016735749"
    n_bs_a = n_url_a + "?betId=966738787&selectionCode=49"
    opp_a = {
        "key": "ver:slovan-sparta:h2h",
        "live": False,
        "market": "h2h",
        "label": "Víťaz zápasu",
        "identity_verified": True,
        "identity_provisional": False,
        "identity_valid_until": now + 3600.0,
        "settlement": "verified",
        "settlement_status": "compatible",
        "settlement_warning": None,
        "klass": "confirmed",
        "match_confidence": {"score": 100, "pairs": []},
        "profit": 4.2,
        "best_profit": 4.2,
        "stake": 100.0,
        "state": "active",
        "reason": None,
        "invalid_at": None,
        "first_seen": now - 90.0,
        "active_since": now - 90.0,
        "detected_at": now - 90.0,
        "verified_at": now - 85.0,
        "confirmed_at": now - 4.0,
        "last_seen": now - 1.0,
        "max_age": 300.0,
        "high_roi_review": False,
        "pending_recheck": False,
        "event": {
            "id": "ev-slovan-sparta",
            "sport": "soccer",
            "league": "Niké liga",
            "home": "Slovan Bratislava",
            "away": "Sparta Praha",
            "start": ev_start,
            "live": False,
        },
        # Intentionally place NikeSK before FortunaSK to verify storno ordering flips FortunaSK -> 1st, NikeSK -> 2nd!
        "legs": [
            {
                "bookmaker": "NikeSK",
                "family": "NikeSK",
                "source": "prematch",
                "fixture": "1016735749",
                "market_id": "966738787",
                "selection_id": "49",
                "outcome": "away",
                "event_name": "Slovan Bratislava - Sparta Praha",
                "market_name": "Zápas",
                "selection_name": "Sparta Praha",
                "native_competition": "Niké liga",
                "price": 2.20,
                "stake": 47.0,
                "updated": now - 2.0,
                "native_start": ns,
                "deep_link": _deep_link("NikeSK", "1016735749", "966738787", "49", n_url_a, betslip_url=n_bs_a),
            },
            {
                "bookmaker": "FortunaSK",
                "family": "FortunaSK",
                "source": "prematch",
                "fixture": "ufo:mtch:abcd1234-ef56",
                "market_id": "ufo:mkt:abcd1234-ef56-mkt9",
                "selection_id": f_sid_a,
                "outcome": "home",
                "event_name": "Slovan Bratislava - Sparta Praha",
                "market_name": "Zápas",
                "selection_name": "Slovan Bratislava",
                "selection_long": "Výhra Slovan Bratislava",
                "native_competition": "Niké liga",
                "price": 1.98,
                "stake": 53.0,
                "updated": now - 2.0,
                "native_start": ns,
                "deep_link": _deep_link(
                    "FortunaSK", "ufo:mtch:abcd1234-ef56", "ufo:mkt:abcd1234-ef56-mkt9",
                    f_sid_a, f_url_a, betslip_url=f_bs_a,
                ),
            },
        ],
    }

    # Opp B: Fresh ("Nová") + Partial support (FortunaSK full, Synottip open_only for Totals) + Unverified Tier 2
    f_url_b = "https://www.ifortuna.sk/stavkovanie/futbal/sk/liga/trnava-zilina?filter=all&tab=offer"
    f_sid_b = "ufo:opt:bbbb1234-ef56-mkt2-s1"
    s_url_b = "https://sport.synottip.sk/zapas/555001cxx12"
    opp_b = {
        "key": "ver:trnava-zilina:totals_2.5",
        "live": False,
        "market": "totals_2.5",
        "label": "Počet gólov 2.5",
        "identity_verified": True,
        "identity_provisional": False,
        "identity_valid_until": now + 3600.0,
        "settlement": "verified",
        "settlement_status": "compatible",
        "settlement_warning": None,
        "klass": "confirmed",
        "match_confidence": {"score": 100, "pairs": []},
        "profit": 3.1,
        "best_profit": 3.1,
        "stake": 100.0,
        "state": "active",
        "reason": None,
        "invalid_at": None,
        "first_seen": now - 20.0,
        "active_since": now - 20.0,
        "detected_at": now - 20.0,
        "verified_at": now - 20.0,
        "confirmed_at": None,
        "last_seen": now - 1.0,
        "max_age": 300.0,
        "high_roi_review": False,
        "pending_recheck": False,
        "event": {
            "id": "ev-trnava-zilina",
            "sport": "soccer",
            "league": "Niké liga",
            "home": "Trnava",
            "away": "Žilina",
            "start": ev_start + 3600.0,
            "live": False,
        },
        "legs": [
            {
                "bookmaker": "FortunaSK",
                "family": "FortunaSK",
                "source": "prematch",
                "fixture": "ufo:mtch:bbbb1234-ef56",
                "market_id": "ufo:mkt:bbbb1234-ef56-mkt2",
                "selection_id": f_sid_b,
                "outcome": "over",
                "event_name": "Trnava - Žilina",
                "market_name": "Počet gólov 2.5",
                "selection_name": "Viac ako 2.5",
                "native_competition": "Niké liga",
                "price": 2.08,
                "stake": 49.0,
                "updated": now - 2.0,
                "native_start": ns + 3600.0,
                "deep_link": _deep_link("FortunaSK", "ufo:mtch:bbbb1234-ef56", "ufo:mkt:bbbb1234-ef56-mkt2", f_sid_b, f_url_b),
            },
            {
                "bookmaker": "Synottip",
                "family": "Synottip",
                "source": "prematch",
                "fixture": "555001",
                "market_id": "666001",
                "selection_id": "777001",
                "outcome": "under",
                "event_name": "Trnava - Žilina",
                "market_name": "Počet gólov 2.5",
                "selection_name": "Menej ako 2.5",
                "native_competition": "Niké liga",
                "price": 2.05,
                "stake": 51.0,
                "updated": now - 2.0,
                "native_start": ns + 3600.0,
                "deep_link": _deep_link("Synottip", "555001", "666001", "777001", s_url_b, prefill=False),
            },
        ],
    }

    # Opp C: Technically blocked (Stake jurisdiction_blocked) even though math + verification pass
    f_url_c = "https://www.ifortuna.sk/stavkovanie/futbal/sk/liga/kosice-dac?filter=all&tab=offer"
    f_sid_c = "ufo:opt:cccc1234-ef56-mkt3-s1"
    st_fid = "12345678-1234-1234-1234-1234567890ab"
    st_url = f"https://stake.com/sports/soccer/sk/liga/{int((ns + 7200.0) * 1000)}-kosice-dac"
    opp_c = {
        "key": "ver:kosice-dac:h2h",
        "live": False,
        "market": "h2h",
        "label": "Víťaz zápasu",
        "identity_verified": True,
        "identity_provisional": False,
        "identity_valid_until": now + 3600.0,
        "settlement": "verified",
        "settlement_status": "compatible",
        "settlement_warning": None,
        "klass": "confirmed",
        "match_confidence": {"score": 100, "pairs": []},
        "profit": 5.4,
        "best_profit": 5.4,
        "stake": 100.0,
        "state": "active",
        "reason": None,
        "invalid_at": None,
        "first_seen": now - 40.0,
        "active_since": now - 40.0,
        "detected_at": now - 40.0,
        "verified_at": now - 38.0,
        "confirmed_at": now - 4.0,
        "last_seen": now - 1.0,
        "max_age": 300.0,
        "high_roi_review": False,
        "pending_recheck": False,
        "event": {
            "id": "ev-kosice-dac",
            "sport": "soccer",
            "league": "Niké liga",
            "home": "Košice",
            "away": "DAC",
            "start": ev_start + 7200.0,
            "live": False,
        },
        "legs": [
            {
                "bookmaker": "FortunaSK",
                "family": "FortunaSK",
                "source": "prematch",
                "fixture": "ufo:mtch:cccc1234-ef56",
                "market_id": "ufo:mkt:cccc1234-ef56-mkt3",
                "selection_id": f_sid_c,
                "outcome": "home",
                "event_name": "Košice - DAC",
                "market_name": "Zápas",
                "selection_name": "Košice",
                "native_competition": "Niké liga",
                "price": 2.15,
                "stake": 49.0,
                "updated": now - 2.0,
                "native_start": ns + 7200.0,
                "deep_link": _deep_link("FortunaSK", "ufo:mtch:cccc1234-ef56", "ufo:mkt:cccc1234-ef56-mkt3", f_sid_c, f_url_c),
            },
            {
                "bookmaker": "Stake",
                "family": "Stake",
                "source": "prematch",
                "fixture": st_fid,
                "market_id": f"{st_fid}:mkt1",
                "selection_id": "3",
                "outcome": "away",
                "event_name": "Košice - DAC",
                "market_name": "1x2",
                "selection_name": "DAC",
                "native_competition": "Niké liga",
                "price": 2.10,
                "stake": 51.0,
                "updated": now - 2.0,
                "native_start": ns + 7200.0,
                "deep_link": _deep_link("Stake", st_fid, f"{st_fid}:mkt1", "3", st_url, prefill=False),
            },
        ],
    }
    return opp_a, opp_b, opp_c


def _seed_return_history(hist: ArbHistory, opp_a: dict[str, Any], now: float) -> None:
    """Seed 7 historical terminated episodes + current active 8th episode for Opp A (return_count=7)."""
    run_id = "e2e-run-1"
    # 7 past terminated episodes -> return_count = 7 once active 8th episode is counted
    for i in range(7):
        ep_start = now - 2400.0 + i * 240.0
        ep_end = ep_start + 22.0
        verified = i < 5
        profit = 4.8 if i == 2 else (3.6 + i * 0.1)
        cause = "quote_stale" if i < 5 else "price_moved_unprofitable"
        active_rec = dict(
            opp_a,
            first_seen=ep_start,
            active_since=ep_start,
            detected_at=ep_start,
            verified_at=ep_start + 1.0,
            confirmed_at=(ep_start + 2.0) if verified else None,
            last_seen=ep_start + 10.0,
            profit=profit,
            best_profit=profit,
            state="active",
            invalid_at=None,
            reason=None,
            revalidation=_reval_confirmed(
                dict(opp_a, active_since=ep_start, profit=profit),
                confirmed_at=ep_start + 2.0,
                profit=profit,
            ) if verified else None,
            publication_verified=verified,
        )
        hist.record("inspector", "A", run_id, active_rec)
        ended_rec = dict(
            active_rec,
            state="expired" if cause == "quote_stale" else "invalid",
            last_seen=ep_end,
            invalid_at=ep_end,
            reason="zastaralý kurz" if cause == "quote_stale" else "kurz klesol pod zisk",
            end_cause=cause,
        )
        hist.record("inspector", "A", run_id, ended_rec)
    # Current active 8th episode
    cur_rec = dict(
        opp_a,
        revalidation=_reval_confirmed(opp_a, confirmed_at=opp_a["confirmed_at"]),
        publication_verified=True,
    )
    hist.record("inspector", "A", run_id, cur_rec)


@contextmanager
def _inspector_backend(td: Path):
    td.mkdir(parents=True, exist_ok=True)
    reg = str(td / "reg.sqlite3")
    match_store.MatchStore(reg).close()
    rq = ReviewQueue(td / "rq.sqlite3", registry_path=reg)
    hist = ArbHistory(str(td / "arb_history.sqlite3"), clock=time.time)
    telemetry = PrefillTelemetryStore(td / "prefill_telemetry.jsonl")
    hub = Hub([], {}, clock=time.time, history_dir=str(td / "hub_hist"))
    arb = ArbSearch(hub, clock=time.time, review_queue=rq, registry_path=reg, history=hist)

    now = time.time()
    opp_a, opp_b, opp_c = _build_fixture_opps(now)
    _seed_return_history(hist, opp_a, now)

    arb.running = True
    arb.started_at = now - 600.0
    lane_a = arb.lanes["A"]
    lane_a.opps = {opp_a["key"]: opp_a, opp_b["key"]: opp_b, opp_c["key"]: opp_c}
    lane_a._active = {}
    lane_a._blocked_rows = {}
    reval = _DynamicRevalidator({opp_a["key"]: opp_a, opp_c["key"]: opp_c}, time.time)
    arb.revalidator = reval

    # Supply R16 whole-euro execution policy on /api/arb (without any private BetTracker balances!)
    orig_state = arb.state
    def _state_with_policy():
        st = orig_state()
        st = dict(st, execution={"stake": 25, "leg_limit": 15, "daily_limit": 4, "daily_cap": 0,
                                 "start": "00:00", "end": "23:59", "spacing": 0, "two_only": True})
        return st
    arb.state = _state_with_policy

    outage = OutageMonitor(hub, state_path=td / "outages.json", clock=time.time, max_history=10)
    routes = RouteRegistry()
    register_review_routes(routes, rq, registry_path=reg)
    register_outage_routes(routes, outage)
    # Stub /api/collection & /api/servers & /api/proxies cleanly if ever queried (zero 404s)
    routes.add_get("/api/proxies", lambda *_: (200, {"proxies": []}))

    port = _free_port()
    srv = make_server(
        hub, arb, "127.0.0.1", port, routes=routes,
        operator_origin=f"http://127.0.0.1:{port}", telemetry_store=telemetry,
    )
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "origin": f"http://127.0.0.1:{port}",
            "arb": arb,
            "history": hist,
            "telemetry": telemetry,
            "telemetry_path": td / "prefill_telemetry.jsonl",
            "opp_a": opp_a,
            "opp_b": opp_b,
            "opp_c": opp_c,
            "reval": reval,
        }
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
        hist.close()
        hub.close()


class PrepPanelBrowserE2ETest(unittest.TestCase):
    shots_dir: Path | None = None

    @classmethod
    def setUpClass(cls):
        env_dir = os.environ.get("PREP_PANEL_SHOTS")
        if cls.shots_dir is None and env_dir:
            cls.shots_dir = Path(env_dir)
        if cls.shots_dir is not None:
            cls.shots_dir.mkdir(parents=True, exist_ok=True)
        cls._pw = sync_playwright().start()
        try:
            cls._browser = cls._pw.chromium.launch(
                executable_path=chromium_exe(cls._pw),
                headless=True,
                args=[
                    "--no-first-run",
                    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
                ],
            )
        except Exception:
            cls._pw.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()

    def _run_viewport_e2e(self, tag: str, viewport: dict[str, int]):
        with tempfile.TemporaryDirectory(prefix=f"prep-e2e-{tag}-") as tmp, _inspector_backend(Path(tmp)) as be:
            origin = be["origin"]
            hist: ArbHistory = be["history"]
            opp_a = be["opp_a"]
            helper_mode = {"mode": "healthy"}
            helper_calls: list[tuple[str, str, dict | None]] = []
            external_reqs: list[str] = []
            console_errors: list[str] = []
            page_errors: list[str] = []
            http_errors: list[tuple[int, str]] = []

            def helper_status_json() -> tuple[int, dict[str, Any]]:
                m = helper_mode["mode"]
                base = {
                    "status": "ok",
                    "ok": True,
                    "passive": True,
                    "version": "1.0.0",
                    "support_matrix_version": prefill_support.MATRIX_VERSION,
                    "chrome_ready": True,
                    "busy": False,
                    "state": "idle",
                    "open_guest_windows": 0,
                    "open_guest_window_warning": False,
                    "active_books": [],
                    "profile_empty_slip_click_supported": False,
                    "empty_slip_guard": False,
                }
                if m == "healthy":
                    return 200, base
                if m == "busy":
                    return 200, {**base, "busy": True, "state": "busy", "active_books": ["FortunaSK"]}
                if m == "guest_warning":
                    return 200, {**base, "open_guest_windows": 2, "open_guest_window_warning": True}
                if m == "matrix_mismatch":
                    return 200, {**base, "support_matrix_version": "2026-01-01.0"}
                if m == "optin_supported":
                    return 200, {
                        **base,
                        "empty_slip_guard": True,
                        "profile_empty_slip_click_supported": {"FortunaSK": True, "NikeSK": False},
                    }
                if m == "unreachable_soft":
                    return 200, {"status": "unavailable", "ok": False}
                return 200, base

            ctx = self._browser.new_context(
                viewport=viewport,
                color_scheme="dark",
                service_workers="block",
                timezone_id="Europe/Bratislava",
            )
            page = ctx.new_page()
            page.set_default_timeout(7000)

            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("console", lambda msg: console_errors.append(f"{msg.type}: {msg.text}") if msg.type == "error" else None)
            page.on("response", lambda r: http_errors.append((r.status, r.url)) if r.status >= 400 and r.url.startswith(origin) else None)

            def route_handler(route):
                req = route.request
                url = req.url
                if url.startswith(HELPER_ORIGIN + "/"):
                    path = url[len(HELPER_ORIGIN):]
                    cors_headers = {
                        "Access-Control-Allow-Origin": origin,
                        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                        "Access-Control-Allow-Headers": "Content-Type",
                        "Cache-Control": "no-store",
                    }
                    if req.method == "OPTIONS":
                        return route.fulfill(status=204, headers=cors_headers, body="")
                    if path == "/status":
                        helper_calls.append(("GET", "/status", None))
                        if helper_mode["mode"] == "unreachable_abort":
                            return route.abort("connectionrefused")
                        code, payload = helper_status_json()
                        return route.fulfill(
                            status=code,
                            headers=cors_headers,
                            content_type="application/json",
                            body=json.dumps(payload),
                        )
                    body_json = req.post_data_json if req.method == "POST" else None
                    helper_calls.append((req.method, path, body_json))
                    if path == "/attempt":
                        return route.fulfill(
                            status=200,
                            headers=cors_headers,
                            content_type="application/json",
                            body=json.dumps({"added": False, "price": 1.98, "message": "Overený kurz 1.98 (pokus)."}),
                        )
                    if path in ("/hud", "/hud-pair", "/prefill"):
                        return route.fulfill(
                            status=200,
                            headers=cors_headers,
                            content_type="application/json",
                            body=json.dumps({"ok": True, "added": path == "/prefill", "price": 1.98, "message": f"{path}: OK"}),
                        )
                    return route.fulfill(status=404, headers=cors_headers, content_type="application/json", body='{"error":"not_found"}')
                if url.startswith(origin + "/"):
                    return route.continue_()
                external_reqs.append(url)
                return route.abort()

            ctx.route("**/*", route_handler)
            page.add_init_script(f"window.SUREBET_HELPER_ORIGIN = {json.dumps(HELPER_ORIGIN)};")

            def save_shot(name: str):
                if self.shots_dir is not None:
                    out_path = self.shots_dir / f"prep-{tag}-{name}-{viewport['width']}x{viewport['height']}.png"
                    page.screenshot(path=str(out_path), full_page=False)

            try:
                # 1. Navigate to Inspector /#/arb
                page.goto(origin + "/#/arb", wait_until="domcontentloaded")
                expect(page.locator("#arblist")).to_be_visible()
                expect(page.locator(f'.opp[data-opp-key="{opp_a["key"]}"]')).to_be_visible()

                # Assert no unintended horizontal overflow at this viewport
                overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                self.assertLessEqual(overflow, 2, f"{tag} horizontal overflow on arb cards: {overflow}px")

                # --- FEATURE 1: 3-tier feasibility badges + "Zobraziť iba realizovateľné" filter ---
                card_a = page.locator(f'.opp[data-opp-key="{opp_a["key"]}"]')
                card_b = page.locator(f'.opp[data-opp-key="{be["opp_b"]["key"]}"]')
                card_c = page.locator(f'.opp[data-opp-key="{be["opp_c"]["key"]}"]')
                expect(card_a).to_be_visible()
                expect(card_b).to_be_visible()
                expect(card_c).to_be_visible()

                for card in (card_a, card_b, card_c):
                    expect(card.locator('[data-feas-tier="math"]')).to_be_visible()
                    expect(card.locator('[data-feas-tier="verification"]')).to_be_visible()
                    expect(card.locator('[data-feas-tier="technical"]')).to_be_visible()

                expect(card_a.locator(".feas-strip")).to_have_attribute("data-realizable", "1")
                expect(card_a.locator('[data-feas-tier="math"]')).to_contain_text("Matematicky platná")
                expect(card_a.locator('[data-feas-tier="verification"]')).to_contain_text("Overené")
                expect(card_a.locator('[data-feas-tier="technical"]')).to_contain_text("Technicky realizovateľná")
                expect(card_a.locator('[data-feas-tier="technical"]')).to_contain_text("1. Fortuna → 2. Niké")

                expect(card_b.locator(".feas-strip")).to_have_attribute("data-realizable", "0")
                expect(card_b.locator('[data-feas-tier="technical"]')).to_contain_text("Čiastočná podpora")

                expect(card_c.locator(".feas-strip")).to_have_attribute("data-realizable", "0")
                expect(card_c.locator('[data-feas-tier="technical"]')).to_contain_text("Technicky blokovaná")

                # Filter toggle: "Zobraziť iba realizovateľné"
                page.locator("#afrealizable").check()
                expect(card_a).to_be_visible()
                expect(card_b).to_have_count(0)
                expect(card_c).to_have_count(0)
                page.locator("#afrealizable").uncheck()
                expect(card_b).to_be_visible()
                expect(card_c).to_be_visible()

                # --- FEATURE 3: Smart return badge vs fresh badge ---
                expect(card_a.locator('[data-return-state="returning"]')).to_be_visible()
                expect(card_a.locator('[data-return-state="returning"]')).to_contain_text("Návrat č. 7")
                expect(card_a.locator('[data-return-state="returning"]')).to_contain_text("prvýkrát pred")
                expect(card_a.locator('[data-return-state="returning"]')).to_contain_text("najlepšie ROI 4,80 %")
                expect(card_a.locator('[data-return-state="returning"]')).to_contain_text("overených výskytov: 6")
                expect(card_a.locator('[data-return-state="returning"]')).to_contain_text("zastaralý kurz")
                # Never emit raw English "expired" or "invalid" in Slovak return badge
                ret_text = card_a.locator('[data-return-state="returning"]').inner_text().lower()
                self.assertNotIn("expired", ret_text)
                self.assertNotIn("invalid", ret_text)

                expect(card_b.locator('[data-return-state="fresh"]')).to_have_text("Nová")

                # Verify zero history deletion in SQLite
                gk_a = history_group_key(opp_a)
                self.assertEqual(hist.group_return_stats([gk_a], producer="inspector", lane="A")[gk_a]["occurrence_count"], 8)

                # --- FEATURE 2 (Phase A): Remaining confirmation validity + "Nedostatok meraní" ---
                expect(card_a.locator("[data-actionable-window]")).to_contain_text("limit 30 s")
                expect(card_a.locator("[data-prep-insufficient='1']")).to_contain_text("Nedostatok meraní")
                expect(card_a.locator("[data-prep-insufficient='1']")).to_contain_text("n=0/5")
                # Hard invariant: unconfirmed Opp B (with identity_valid_until=+3600s) MUST NEVER show a green countdown from identity TTL!
                expect(card_b.locator("[data-actionable-window]")).to_contain_text("Čaká na potvrdenie (limit 30 s)")
                self.assertNotIn("Zostáva", card_b.locator("[data-actionable-window]").inner_text())

                # --- FEATURE 5: Passive helper health badge states ---
                badge = page.locator("#helper-health-badge")
                expect(badge).to_contain_text("Pomocník v1.0.0 · voľný")
                expect(page.locator("#arb-helper-inline")).to_contain_text("Pomocník v1.0.0 · voľný")
                # Default opt-in empty-slip toggle MUST be unchecked and disabled when empty_slip_guard=false
                expect(page.locator("#arb-optin-empty-slip")).not_to_be_checked()
                expect(page.locator("#arb-optin-empty-slip")).to_be_disabled()

                # --- FEATURE 4: Unified Multi-Leg Prep Panel flow ---
                with page.expect_response(lambda r: r.url.endswith("/api/arb/prep/start") and r.status == 200):
                    card_a.locator('[data-open-prep]').click()

                drawer = page.locator(".pp-drawer")
                expect(drawer).to_be_visible()
                expect(drawer).to_contain_text("Príprava arbitráže · Slovan Bratislava – Sparta Praha")
                expect(drawer).to_contain_text("Návrat č. 7")
                expect(drawer.locator("[data-pp-countdown]")).to_contain_text("limit 30 s")
                expect(drawer).to_contain_text("Nedostatok meraní")

                # Verify storno ordering inside drawer: 1st leg FortunaSK, 2nd leg NikeSK
                leg0 = drawer.locator('[data-pp-leg="0"]')
                leg1 = drawer.locator('[data-pp-leg="1"]')
                expect(leg0).to_contain_text("1. noha · najprv")
                expect(leg0).to_contain_text("Fortuna")
                expect(leg1).to_contain_text("2. noha · po prijatí 1. nohy")
                expect(leg1).to_contain_text("Niké")
                # Verify validated https event link rendered
                expect(leg0.locator('a[href^="https://www.ifortuna.sk/"]')).to_be_visible()
                expect(leg1.locator('a[href^="https://www.nike.sk/"]')).to_be_visible()

                # Verify expected vs live odds + drift warning
                price1 = drawer.locator('input[data-pp-price="1"]')
                price1.fill("2,08")
                expect(drawer.locator('[data-pp-drift="1"]')).to_contain_text("Kurz klesol")
                price1.fill("2,20")
                expect(drawer.locator('[data-pp-drift="1"]')).to_contain_text("Zhoda s Inspectorom")

                # Verify R16 whole-euro calculator + regression fix (un-accept clamps 10,45 -> 10,00 €)
                expect(drawer.locator("[data-pp-calc]")).to_contain_text("Súkromné zostatky účtov sa tu nezobrazujú")
                drawer.locator("#pp-calc-mode").select_option("0")
                stake0 = drawer.locator('input[data-pp-stake="0"]')
                stake0.fill("10,45")
                expect(drawer.locator('[data-pp-leg-note="0"]')).to_contain_text("Prijatá suma ponechaná presne na centy")
                drawer.locator("#pp-calc-mode").select_option("none")
                expect(drawer.locator('[data-pp-leg-note="0"]')).to_contain_text("Celé eurá: 10,00 €")
                stake0.fill("12")
                expect(drawer.locator("[data-pp-verdict]")).to_contain_text("Pokračovať (celé eurá sú ziskové)")

                # Verify /attempt inside prep panel logs telemetry as attempt and NEVER counts as verified prep
                with page.expect_response(lambda r: r.url.endswith("/api/prefill/telemetry") and r.status == 200):
                    leg0.locator('button[data-pp-action="attempt"]').click()
                expect(leg0).to_contain_text("Pokus (/attempt) — nepočíta sa ako overená príprava")
                self.assertEqual(hist.prep_time_stats()["sample_count"], 0)
                self.assertEqual(be["telemetry"].query()["summary"]["attempt_count"], 1)
                self.assertEqual(be["telemetry"].query()["summary"]["verified_prep_count"], 0)

                # Tick all 6 per-leg checkboxes; verify Pripravený tiket enabled while Prijatá stávka stays disabled
                expect(drawer.locator("#pp-mark-prepared")).to_be_disabled()
                expect(drawer.locator("#pp-mark-accepted")).to_be_disabled()
                for chk in drawer.locator("input[data-pp-chk]").all():
                    chk.check()
                expect(drawer.locator("#pp-mark-prepared")).to_be_enabled()
                expect(drawer.locator("#pp-mark-accepted")).to_be_disabled()

                # Capture full-window Prep Panel drawer screenshot (legs + storno + odds) and scrolled lifecycle/R16 view
                drawer.locator(".pp-body").evaluate("el => { el.scrollTop = 0; }")
                save_shot("drawer")

                # Step A: Mark "Pripravený tiket" -> fires prep/finish(status=prepared, verified_prep=true) + prep_verified telemetry
                with page.expect_response(lambda r: r.url.endswith("/api/arb/prep/finish") and r.status == 200) as fin_prep:
                    drawer.locator("#pp-mark-prepared").click()
                fin_prep_data = fin_prep.value.json()
                self.assertEqual(fin_prep_data["status"], "prepared")
                self.assertTrue(fin_prep_data["counted_as_sample"])
                expect(drawer.locator('[data-stage-card="prepared"]')).to_contain_text("Stav: Pripravený tiket")
                expect(drawer.locator("#pp-mark-accepted")).to_be_disabled()

                # Capture R16 whole-euro calculator + separated Pripravený tiket vs Prijatá stávka view
                if tag == "desktop":
                    drawer.locator(".pp-body").evaluate("el => { el.scrollTop = el.scrollHeight; }")
                    save_shot("drawer-calc-lifecycle")

                # Step B: Explicit manual-placement confirmation -> "Prijatá stávka" (separate, no double counting!)
                drawer.locator("#pp-accepted-confirm").check()
                expect(drawer.locator("#pp-mark-accepted")).to_be_enabled()
                with page.expect_response(lambda r: r.url.endswith("/api/arb/prep/finish") and r.status == 200) as fin_acc:
                    drawer.locator("#pp-mark-accepted").click()
                fin_acc_data = fin_acc.value.json()
                self.assertEqual(fin_acc_data["status"], "accepted")
                self.assertFalse(fin_acc_data["counted_as_sample"])
                expect(drawer.locator('[data-stage-card="accepted"]')).to_contain_text("Stav: Prijatá stávka")
                self.assertEqual(hist.prep_time_stats()["sample_count"], 1)

                drawer.locator("#pp-close-btn").click()
                expect(drawer).to_have_count(0)

                # --- FEATURE 2 (Phase B): Real measured median prep time once n >= 5 (zero TTL extension!) ---
                # Record 4 additional verified prep completions (total = 5) via real ArbHistory
                for k_i, dur in enumerate((9.0, 11.0, 13.0, 15.0)):
                    t0 = time.time() - 120.0 + k_i * 20.0
                    st = hist.record_prep_start(
                        key=opp_a["key"], group_key=gk_a, sport="soccer",
                        market_family="1X2/Moneyline", books=["FortunaSK", "NikeSK"],
                        source="prep_panel", started_at=t0,
                    )
                    hist.record_prep_finish(
                        prep_id=st["prep_id"], status="prepared", verified_prep=True,
                        source="prep_panel", finished_at=t0 + dur,
                    )
                stats_now = hist.prep_time_stats()
                self.assertEqual(stats_now["sample_count"], 5)
                self.assertFalse(stats_now["insufficient_samples"])
                self.assertIsNotNone(stats_now["median_prep_sec"])

                # Trigger fresh /api/arb poll (re-navigating or waiting for 2s poll)
                with page.expect_response(lambda r: "/api/arb" in r.url and r.url.endswith("/api/arb") and r.status == 200):
                    page.reload(wait_until="domcontentloaded")
                expect(card_a.locator("[data-prep-insufficient='0']")).to_be_visible()
                expect(card_a.locator("[data-prep-insufficient='0']")).to_contain_text("(n=5)")
                expect(card_a.locator("[data-actionable-window]")).to_contain_text("limit 30 s")
                expect(card_a.locator("[data-actionable-window]")).to_contain_text("rezerva +")

                # Capture full-window arb cards screenshot scrolled cleanly to show Opp A + Opp B cards (3-tier feasibility, real median prep time, smart return #7, fresh badge, helper healthy)
                card_a.evaluate("el => el.scrollIntoView({block: 'start'})")
                save_shot("arb-cards")

                # --- FEATURE 5 (Deep check): Support Matrix, Helper Health states, Opt-in Guard & Safe Telemetry viewer ---
                # 5a: Test busy state
                helper_mode["mode"] = "busy"
                page.evaluate("PrepPanel.pollHelperStatus({force: true})")
                expect(badge).to_contain_text("zaneprázdnený")

                # 5b: Test matrix mismatch state
                helper_mode["mode"] = "matrix_mismatch"
                page.evaluate("PrepPanel.pollHelperStatus({force: true})")
                expect(badge).to_contain_text("nesúlad verzie")

                # 5c: Test open guest window warning + open Support Matrix modal
                helper_mode["mode"] = "guest_warning"
                page.evaluate("PrepPanel.pollHelperStatus({force: true})")
                expect(badge).to_contain_text("hosť. okná: 2")
                badge.click()

                modal = page.locator(".sm-modal")
                expect(modal).to_be_visible()
                expect(modal).to_contain_text("Pozor: lokálny pomocník hlási otvorené hosťovské okná (2)")
                expect(modal).to_contain_text(prefill_support.MATRIX_VERSION)
                expect(modal).to_contain_text("Fortuna")
                expect(modal).to_contain_text("SYNOTtip")
                # Filter support matrix by bookmaker
                modal.locator("#sm-f-book").select_option("Synottip")
                expect(modal.locator("[data-sm-matrix] tbody")).to_contain_text("SYNOTtip")
                modal.locator("#sm-f-book").select_option("")

                # Capture full-window Support Matrix modal on desktop (guest warning + matrix table)
                if tag == "desktop":
                    save_shot("support-modal")

                # 5d: Switch to Telemetry tab -> verify /attempt vs prep_verified counts + zero secrets
                modal.locator('[data-sm-tab="telemetry"]').click()
                expect(modal.locator("[data-sm-telemetry]")).to_be_visible()
                expect(modal.locator("[data-sm-telemetry]")).to_contain_text("Pokus (/attempt)")
                expect(modal.locator("[data-sm-telemetry]")).to_contain_text("Overená príprava")
                if tag == "mobile":
                    save_shot("support-modal")

                # 5e: Opt-in empty-slip guard enabled when helper advertises empty_slip_guard=true + map
                helper_mode["mode"] = "optin_supported"
                page.evaluate("PrepPanel.pollHelperStatus({force: true})")
                expect(modal.locator("#sm-optin-empty-slip")).to_be_enabled()
                modal.locator("#sm-optin-empty-slip").check()
                modal.locator("#sm-close-btn").click()
                expect(modal).to_have_count(0)

                # Verify /hud sends allow_profile_empty_slip_click: true for FortunaSK (supported) and false for NikeSK (unsupported),
                # while /prefill NEVER includes allow_profile_empty_slip_click!
                card_a.locator('[data-open-prep]').click()
                expect(drawer).to_be_visible()
                helper_calls.clear()
                drawer.locator('[data-pp-leg="0"] button[data-pp-action="hud"]').click()
                expect(drawer.locator('[data-pp-leg="0"]')).to_contain_text("/hud: OK")
                drawer.locator('[data-pp-leg="1"] button[data-pp-action="hud"]').click()
                expect(drawer.locator('[data-pp-leg="1"]')).to_contain_text("/hud: OK")
                drawer.locator('[data-pp-leg="0"] button[data-pp-action="prefill"]').click()
                expect(drawer.locator('[data-pp-leg="0"]')).to_contain_text("/prefill: OK")

                hud_calls = [body for m, p, body in helper_calls if m == "POST" and p == "/hud"]
                prefill_calls = [body for m, p, body in helper_calls if m == "POST" and p == "/prefill"]
                self.assertEqual(len(hud_calls), 2)
                self.assertIs(hud_calls[0]["allow_profile_empty_slip_click"], True)
                self.assertIs(hud_calls[1]["allow_profile_empty_slip_click"], False)
                self.assertEqual(len(prefill_calls), 1)
                self.assertNotIn("allow_profile_empty_slip_click", prefill_calls[0])
                drawer.locator("#pp-close-btn").click()

                # 5f: Unreachable fallback (soft non-ok response -> zero console errors!)
                helper_mode["mode"] = "unreachable_soft"
                page.evaluate("PrepPanel.pollHelperStatus({force: true})")
                expect(badge).to_contain_text("Pomocník: nedostupný")
                expect(page.locator("#arb-optin-empty-slip")).to_be_disabled()

                # Assert ZERO console errors, ZERO uncaught page errors, ZERO Inspector HTTP >=400, ZERO external traffic!
                self.assertEqual(external_reqs, [], f"External requests attempted: {external_reqs}")
                self.assertEqual(http_errors, [], f"Inspector HTTP errors: {http_errors}")
                self.assertEqual(page_errors, [], f"Uncaught page errors: {page_errors}")
                self.assertEqual(console_errors, [], f"Console errors: {console_errors}")

                # 5g: True network-abort unreachable fallback -> must stay graceful with ZERO uncaught page errors
                helper_mode["mode"] = "unreachable_abort"
                page.evaluate("PrepPanel.pollHelperStatus({force: true})")
                expect(badge).to_contain_text("Pomocník: nedostupný")
                self.assertEqual(page_errors, [], f"Uncaught page errors after network abort: {page_errors}")

                # Verify telemetry JSONL file permissions (0600) and zero secret strings
                tpath: Path = be["telemetry_path"]
                self.assertTrue(tpath.is_file())
                self.assertEqual(tpath.stat().st_mode & 0o777, 0o600)
                raw_log = tpath.read_text(encoding="utf-8").lower()
                for forbidden in ("cookie", "authorization", "bearer ", "password", "https://"):
                    self.assertNotIn(forbidden, raw_log)
            finally:
                ctx.close()

    def test_desktop_1440x900(self):
        self._run_viewport_e2e("desktop", {"width": 1440, "height": 900})

    def test_mobile_390x844(self):
        self._run_viewport_e2e("mobile", {"width": 390, "height": 844})


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--shots", default=None, help="Directory outside repo to save full-window screenshots")
    args, rest = ap.parse_known_args()
    if args.shots:
        PrepPanelBrowserE2ETest.shots_dir = Path(args.shots)
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(PrepPanelBrowserE2ETest)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
