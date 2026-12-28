"""Offline headless Chromium E2E test for R20 Latency UX & Freshness Clarity (18790).

Runs a real localhost Inspector `make_server` wired to real `ArbSearch`, real
`Lane.view()` + `freshness_ux.build_opportunity_freshness()`, real
`SUREBET_OWNER_STAKE_FILE` execution policy, and production static assets
(`index.html`, `app.css`, `freshness.js`, `execution.js`, `assisted.js`,
`analytics.js`, `prep_panel.js`, `app.js`).

Verifies all 4 required browser scenarios across desktop (1440x900) and mobile (390x844):
  1. Un-revalidated passive catalog quote at ~150 s (150.34 s Tipos, 12 s Niké) with
     100 % match identity shows neutral waiting state ("Čaká na potvrdenie · vek v ponuke 2 m 30 s"),
     clarified "zhoda zápasu 100 %", per-leg neutral badges, and ZERO "kritický vek/latencia",
     ZERO raw float "150.34", ZERO "kalibrovaná simulácia".
  2. Freshly revalidated quote at 4 s (despite passive `updated` still 120–150 s old)
     shows green "Potvrdené pred 4 s · reakčné okno OK", green per-leg badges, and clean
     #manual-calc without false alarms or simulation text.
  3. Post-revalidation reaction window at 12 s shows amber "spomaľuje sa", at 18 s (>15 s)
     shows red "Potvrdenie vypršalo (18 s > 15 s) — nutná nová kontrola", mixed per-leg
     card shows Niké confirmed (green) vs Tipos waiting (neutral) on both card and Prep Panel,
     and invalidated/timeout card shows honest invalidated/timeout status with zero reaction alarm.
  4. Simulation disclaimer stays neatly in Analytics / Shadow Replay (`[data-testid="shadow-disclaimer"]`).

Run:
    TMPDIR=/private/tmp python3 -m unittest -v tools/e2e/test_latency_ux_e2e.py
"""
from __future__ import annotations

import argparse
import json
import os
import re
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
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from surebet import match_store
from surebet.ingestion.freshness import PrematchFreshnessPolicy
from surebet.inspector.arb import ArbSearch
from surebet.inspector.arb_history import ArbHistory
from surebet.inspector.hub import Hub
from surebet.inspector.outages import OutageMonitor, register_outage_routes
from surebet.inspector.prefill_telemetry import PrefillTelemetryStore
from surebet.inspector.server import RouteRegistry, make_server
from surebet.review_queue import ReviewQueue, register_review_routes

VIEWPORTS = (
    ("desktop", {"width": 1440, "height": 900}),
    ("mobile", {"width": 390, "height": 844}),
)
SHOTS_DIR: Path | None = None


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


def _deep_link(book: str, fid: str, mid: str, sid: str, url: str) -> dict[str, Any]:
    return {
        "schema": "surebet-deeplink/1",
        "bookmaker": book,
        "native_event_id": fid,
        "native_market_id": mid,
        "native_selection_id": sid,
        "event_url": url,
        "betslip_url": None,
        "capabilities": {"event_link": True, "prefill_betslip": False},
        "limitations": [],
    }


def _reval_confirmed(
    row: dict[str, Any],
    *,
    confirmed_at: float,
    leg_confirmed_ats: tuple[float, float] | None = None,
    statuses: tuple[str, str] = ("refreshed", "fresh_enough"),
) -> dict[str, Any]:
    p = float(row["profit"])
    legs = [
        {
            "bookmaker": l["bookmaker"],
            "source": l["source"],
            "fixture_id": l["fixture"],
            "market_id": l["market_id"],
            "selection_id": l["selection_id"],
            "outcome": l["outcome"],
            "price": l["price"],
            "confirmed_at": leg_confirmed_ats[i] if leg_confirmed_ats else confirmed_at,
            "quote_age_sec": 0.0,
            "quote_updated_at": leg_confirmed_ats[i] if leg_confirmed_ats else confirmed_at,
            "status": statuses[i] if i < len(statuses) else "refreshed",
        }
        for i, l in enumerate(row["legs"])
    ]
    alloc_legs = [
        {
            "bookmaker": l["bookmaker"],
            "fixture": l["fixture"],
            "market_id": l["market_id"],
            "selection_id": l["selection_id"],
            "outcome": l["outcome"],
            "price": l["price"],
            "stake": 13.0 if i == 0 else 12.0,
            "payout": round((13.0 if i == 0 else 12.0) * float(l["price"]), 2),
        }
        for i, l in enumerate(row["legs"])
    ]
    return {
        "opp_key": row["key"],
        "key": row["key"],
        "status": "confirmed",
        "reason": "confirmed",
        "quotes_fresh": True,
        "confirmed_profit": p,
        "completed_at": confirmed_at,
        "episode_since": row["active_since"],
        "legs": legs,
        "allocation": {
            "valid": True,
            "profitable": p > 0,
            "guarantee_safe": True,
            "preliminary": False,
            "total_stake": 25.0,
            "worst_payout": 26.2,
            "worst_profit": 1.2,
            "profit_eur": 1.2,
            "profit_pct": p,
            "theoretical_profit_pct": p,
            "delta_pct": 0.0,
            "rounding_note": "cents_recomputed",
            "payout_basis": "market_outcomes",
            "constraints": [],
            "uncertainty": [],
            "states": [
                {"state": "home", "payout": 26.4, "profit_eur": 1.4, "profit_pct": 5.6},
                {"state": "away", "payout": 26.2, "profit_eur": 1.2, "profit_pct": 4.8},
            ],
            "legs": alloc_legs,
        },
    }


def _reval_mixed_pending(row: dict[str, Any], *, confirmed_at: float) -> dict[str, Any]:
    l0 = row["legs"][0]
    return {
        "opp_key": row["key"],
        "key": row["key"],
        "status": "invalidated",
        "reason": "partial_unconfirmed",
        "quotes_fresh": False,
        "completed_at": confirmed_at,
        "episode_since": row["active_since"],
        "legs": [
            {
                "bookmaker": l0["bookmaker"],
                "source": l0["source"],
                "fixture_id": l0["fixture"],
                "market_id": l0["market_id"],
                "selection_id": l0["selection_id"],
                "outcome": l0["outcome"],
                "price": l0["price"],
                "confirmed_at": confirmed_at,
                "quote_age_sec": 0.0,
                "quote_updated_at": confirmed_at,
                "status": "refreshed",
            }
        ],
    }


def _reval_invalidated_timeout(row: dict[str, Any], *, now: float) -> dict[str, Any]:
    l0 = row["legs"][0]
    return {
        "opp_key": row["key"],
        "key": row["key"],
        "status": "invalidated",
        "reason": "revalidation_timeout",
        "quotes_fresh": False,
        "completed_at": now - 1.0,
        "episode_since": row["active_since"],
        "legs": [
            {
                "bookmaker": l0["bookmaker"],
                "source": l0["source"],
                "fixture_id": l0["fixture"],
                "market_id": l0["market_id"],
                "selection_id": l0["selection_id"],
                "outcome": l0["outcome"],
                "price": l0["price"],
                "confirmed_at": None,
                "quote_age_sec": 284.15,
                "quote_updated_at": now - 284.15,
                "status": "timeout",
            }
        ],
    }


class _ControlledRevalidator:
    """Offline revalidator keeping per-card confirmation offsets deterministic against wall clock."""

    def __init__(self, specs: dict[str, tuple[dict[str, Any], str, float]], clock):
        self._specs = specs
        self._clock = clock
        self.policy = PrematchFreshnessPolicy()

    def state_for(self, key: str) -> dict[str, Any] | None:
        item = self._specs.get(key)
        if not item:
            return None
        row, mode, age_sec = item
        now = self._clock()
        if mode == "confirmed":
            return _reval_confirmed(row, confirmed_at=now - age_sec)
        if mode == "confirmed_mixed":
            # Leg 0 freshly refreshed (3 s, green) vs leg 1 fresh_enough bottleneck (age_sec, amber)
            return _reval_confirmed(
                row,
                confirmed_at=now - age_sec,
                leg_confirmed_ats=(now - 3.0, now - age_sec),
                statuses=("refreshed", "fresh_enough"),
            )
        if mode == "mixed":
            return _reval_mixed_pending(row, confirmed_at=now - age_sec)
        if mode == "invalidated_timeout":
            return _reval_invalidated_timeout(row, now=now)
        return None

    def stats(self) -> dict[str, Any]:
        return {"enabled": True, "queue": 0, "in_flight": 0, "confirmed": 3}


def _base_opp(
    *,
    key: str,
    home: str,
    away: str,
    profit: float,
    now: float,
    legs: list[dict[str, Any]],
    confirmed_at: float | None,
) -> dict[str, Any]:
    return {
        "key": key,
        "sig": key,
        "state": "active",
        "live": False,
        "profit": profit,
        "best_profit": profit,
        "event": {
            "home": home,
            "away": away,
            "sport": "soccer",
            "league": "Niké liga",
            "start": now + 7200.0,
            "live": False,
            "score": "",
        },
        "market": "h2h_regtime",
        "label": "Víťaz zápasu (1X2)",
        "identity_verified": True,
        "identity_valid_until": now + 3600.0,
        "identity_provisional": False,
        "settlement": "verified",
        "settlement_status": "compatible",
        "settlement_tiers": {"completed": "verified", "postponement": "verified"},
        "settlement_warning": None,
        "settlement_warning_reason": None,
        "high_roi_review": False,
        "pending_recheck": False,
        "anomalies": {"has_anomaly": False, "reasons": []},
        "klass": "confirmed",
        "changes": 1,
        "first_seen": now - 180.0,
        "active_since": now - 180.0,
        "last_seen": now - 1.0,
        "confirmed_at": confirmed_at,
        "budget": 25.0,
        "stake": 25.0,
        "match_confidence": {"score": 100, "pairs": []},
        "legs": legs,
    }


def _leg(
    book: str,
    outcome: str,
    price: float,
    updated: float,
    fid: str,
    mid: str,
    sid: str,
    url: str,
    now: float,
) -> dict[str, Any]:
    return {
        "bookmaker": book,
        "source": "prematch",
        "fixture": fid,
        "market_id": mid,
        "selection_id": sid,
        "outcome": outcome,
        "price": price,
        "stake": None,
        "updated": updated,
        "event_name": f"{book} Event",
        "market_name": "Zápas",
        "selection_name": "1" if outcome == "home" else "2",
        "type_id": "19",
        "native_start": now + 7200.0,
        "native_competition": "Niké liga",
        "deep_link": _deep_link(book, fid, mid, sid, url),
    }


@contextmanager
def _latency_ux_server(td: Path):
    td.mkdir(parents=True, exist_ok=True)
    # One snapshot for both viewports. Loading a slow page must not age the passive legs.
    now = time.time()

    def clock():
        return now

    reg = str(td / "reg.sqlite3")
    match_store.MatchStore(reg).close()
    rq = ReviewQueue(td / "rq.sqlite3", registry_path=reg)
    hist = ArbHistory(str(td / "arb_history.sqlite3"), clock=clock)
    telemetry = PrefillTelemetryStore(td / "prefill_telemetry.jsonl")
    hub = Hub([], {}, clock=clock, history_dir=str(td / "hub_hist"))
    arb = ArbSearch(hub, clock=clock, review_queue=rq, registry_path=reg, history=hist)

    stake_file = td / "owner_stake.json"
    stake_file.write_text(
        json.dumps(
            {
                "total_stake": 25,
                "execution": {
                    "leg_limit": 15,
                    "daily_limit": 4,
                    "daily_cap": 0,
                    "start": "00:00",
                    "end": "23:59",
                    "spacing": 0,
                    "two_only": True,
                    "double_no_storno_action": "warn",
                    "blocked_pairs": [],
                    "pair_risk_overrides": {},
                    "latency_warn_soft_sec": 10.0,
                    "latency_warn_hard_sec": 15.0,
                },
            }
        ),
        encoding="utf-8",
    )

    # Scenario 1: passive un-revalidated 150.34 s Tipos + 12 s Niké with 100 % match identity
    opp_passive = _base_opp(
        key="r20:passive:150s",
        home="Slovan Passive",
        away="Trnava Passive",
        profit=5.4,
        now=now,
        confirmed_at=None,
        legs=[
            _leg("NikeSK", "home", 2.15, now - 12.0, "101670001", "96670001", "49", "https://www.nike.sk/tipovanie/zapas/101670001", now),
            _leg("Tipos", "away", 2.10, now - 150.34, "7770001", "8880001", "9990001", "https://tipkurz.etipos.sk/zapas/7770001cxx1", now),
        ],
    )
    # Scenario 2: confirmed 4 s ago (optimal) while passive updated is 120–150 s old
    opp_conf_4s = _base_opp(
        key="r20:confirmed:4s",
        home="Arsenal Fresh",
        away="Chelsea Fresh",
        profit=4.8,
        now=now,
        confirmed_at=now - 4.0,
        legs=[
            _leg("FortunaSK", "home", 2.10, now - 120.0, "ufo:mtch:r20-4a", "ufo:mkt:r20-4a-01", "ufo:opt:r20-4a-01-00", "https://www.ifortuna.sk/stavkovanie/futbal/sk/liga/arsenal-chelsea?filter=all&tab=offer", now),
            _leg("NikeSK", "away", 2.15, now - 150.34, "101670002", "96670002", "50", "https://www.nike.sk/tipovanie/zapas/101670002", now),
        ],
    )
    # Scenario 3a: confirmed 12 s ago (elevated, amber "spomaľuje sa")
    opp_conf_12s = _base_opp(
        key="r20:confirmed:12s",
        home="Napoli Slow",
        away="Roma Slow",
        profit=4.2,
        now=now,
        confirmed_at=now - 12.0,
        legs=[
            _leg("FortunaSK", "home", 2.08, now - 90.0, "ufo:mtch:r20-12a", "ufo:mkt:r20-12a-01", "ufo:opt:r20-12a-01-00", "https://www.ifortuna.sk/stavkovanie/futbal/sk/liga/napoli-roma?filter=all&tab=offer", now),
            _leg("Tipos", "away", 2.12, now - 110.0, "7770003", "8880003", "9990003", "https://tipkurz.etipos.sk/zapas/7770003cxx1", now),
        ],
    )
    # Scenario 3b: confirmed 18 s ago (>15 s expired reaction window inside 30 s publish TTL)
    opp_conf_18s = _base_opp(
        key="r20:confirmed:18s",
        home="Porto Late",
        away="Benfica Late",
        profit=3.9,
        now=now,
        confirmed_at=now - 18.0,
        legs=[
            _leg("FortunaSK", "home", 2.06, now - 90.0, "ufo:mtch:r20-18a", "ufo:mkt:r20-18a-01", "ufo:opt:r20-18a-01-00", "https://www.ifortuna.sk/stavkovanie/futbal/sk/liga/porto-benfica?filter=all&tab=offer", now),
            _leg("NikeSK", "away", 2.14, now - 95.0, "101670004", "96670004", "51", "https://www.nike.sk/tipovanie/zapas/101670004", now),
        ],
    )
    # Scenario 3c: mixed per-leg (Niké confirmed 4 s vs Tipos passive waiting 20 s)
    opp_mixed = _base_opp(
        key="r20:mixed:legs",
        home="Zilina Mixed",
        away="Kosice Mixed",
        profit=3.6,
        now=now,
        confirmed_at=None,
        legs=[
            _leg("NikeSK", "home", 2.12, now - 80.0, "101670005", "96670005", "52", "https://www.nike.sk/tipovanie/zapas/101670005", now),
            _leg("Tipos", "away", 2.08, now - 20.0, "7770005", "8880005", "9990005", "https://tipkurz.etipos.sk/zapas/7770005cxx1", now),
        ],
    )
    # Scenario 3d: invalidated/timeout (AG-OPS ep 5300 pattern)
    opp_timeout = _base_opp(
        key="r20:invalidated:timeout",
        home="Dunajska Timeout",
        away="Michalovce Timeout",
        profit=3.1,
        now=now,
        confirmed_at=None,
        legs=[
            _leg("NikeSK", "home", 2.10, now - 284.15, "101670006", "96670006", "53", "https://www.nike.sk/tipovanie/zapas/101670006", now),
            _leg("FortunaSK", "away", 2.05, now - 40.0, "ufo:mtch:r20-to", "ufo:mkt:r20-to-01", "ufo:opt:r20-to-01-00", "https://www.ifortuna.sk/stavkovanie/futbal/sk/liga/dac-michalovce?filter=all&tab=offer", now),
        ],
    )

    arb.running = True
    arb.params["stake"] = 25.0
    arb.started_at = now - 600.0
    lane_a = arb.lanes["A"]
    lane_a.opps = {
        opp_passive["key"]: opp_passive,
        opp_conf_4s["key"]: opp_conf_4s,
        opp_conf_12s["key"]: opp_conf_12s,
        opp_conf_18s["key"]: opp_conf_18s,
        opp_mixed["key"]: opp_mixed,
        opp_timeout["key"]: opp_timeout,
    }
    lane_a._active = {}
    lane_a._blocked_rows = {}
    arb.revalidator = _ControlledRevalidator(
        {
            opp_conf_4s["key"]: (opp_conf_4s, "confirmed", 4.0),
            opp_conf_12s["key"]: (opp_conf_12s, "confirmed_mixed", 12.0),
            opp_conf_18s["key"]: (opp_conf_18s, "confirmed", 18.0),
            opp_mixed["key"]: (opp_mixed, "mixed", 4.0),
            opp_timeout["key"]: (opp_timeout, "invalidated_timeout", 0.0),
        },
        clock,
    )

    outage = OutageMonitor(hub, state_path=td / "outages.json", clock=clock, max_history=10)
    routes = RouteRegistry()
    register_review_routes(routes, rq, registry_path=reg)
    register_outage_routes(routes, outage)
    routes.add_get("/api/proxies", lambda *_: (200, {"proxies": []}))

    port = _free_port()
    origin = f"http://127.0.0.1:{port}"
    with patch.dict(os.environ, {"SUREBET_OWNER_STAKE_FILE": str(stake_file)}):
        srv = make_server(
            hub,
            arb,
            "127.0.0.1",
            port,
            routes=routes,
            operator_origin=origin,
            telemetry_store=telemetry,
        )
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            yield origin, now
        finally:
            srv.shutdown()
            thread.join()
            srv.server_close()
            hub.close()
            hist.close()


class LatencyUxBrowserE2ETest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(
            executable_path=chromium_exe(cls._pw),
            headless=True,
            args=["--no-first-run", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls._browser.close()
        cls._pw.stop()

    def _assert_no_horizontal_overflow(self, page, label: str) -> None:
        overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
        self.assertLessEqual(overflow, 1, f"{label}: horizontal overflow {overflow}px")

    def _assert_no_freshness_pill_clipping(self, page, label: str) -> None:
        clipped = page.evaluate(
            """() => {
                const vw = window.innerWidth;
                const bad = [];
                for (const card of document.querySelectorAll('.opp')) {
                    const cr = card.getBoundingClientRect();
                    for (const el of card.querySelectorAll('[data-fresh-pill], [data-leg-fresh-pill], [data-leg-cell-pill], .leg-fresh-pill')) {
                        const r = el.getBoundingClientRect();
                        if (r.width === 0 && r.height === 0) continue;
                        if (r.right > cr.right - 1 || r.right > vw - 1 || r.left < cr.left) {
                            bad.push({
                                card: card.getAttribute('data-opp-key'),
                                text: (el.textContent || '').trim(),
                                pillRight: Math.round(r.right),
                                cardRight: Math.round(cr.right),
                                vw,
                            });
                        }
                    }
                }
                return bad;
            }"""
        )
        self.assertEqual(clipped, [], f"{label}: clipped freshness pills: {clipped}")

    def test_four_latency_freshness_scenarios_desktop_and_mobile(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r20-latency-ux-") as td:
            with _latency_ux_server(Path(td)) as (origin, now):
                for vp_name, vp_size in VIEWPORTS:
                    with self.subTest(viewport=vp_name):
                        console_errors: list[str] = []
                        page_errors: list[str] = []
                        http_errors: list[str] = []
                        freshness_js_status: list[int] = []

                        with self._browser.new_context(viewport=vp_size, color_scheme="dark") as ctx:
                            page = ctx.new_page()
                            page.clock.set_fixed_time(now)
                            page.set_default_timeout(12000)

                            def _route(route):
                                url = route.request.url
                                if url.startswith(origin):
                                    route.continue_()
                                elif url.startswith("http://127.0.0.1:18791/"):
                                    route.fulfill(status=200, content_type="application/json", body='{"ok":true,"status":"idle","helper_version":"1.0.0"}')
                                else:
                                    route.abort()

                            page.route("**/*", _route)
                            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                            page.on("pageerror", lambda e: page_errors.append(str(e)))
                            page.on(
                                "response",
                                lambda r: (
                                    freshness_js_status.append(r.status) if r.url.endswith("/freshness.js") else None,
                                    http_errors.append(f"{r.status} {r.url}") if r.status >= 400 and r.url.startswith(origin) else None,
                                ),
                            )

                            page.goto(f"{origin}/classic#/arb")
                            expect(page.locator("#arblist")).to_be_visible()

                            # Shared zero-build helper loaded cleanly
                            self.assertEqual(freshness_js_status, [200], f"/freshness.js statuses: {freshness_js_status}")
                            has_helper = page.evaluate(
                                "() => Boolean(window.SurebetFreshness && typeof window.SurebetFreshness.classifyOpportunityFreshness === 'function')"
                            )
                            self.assertTrue(has_helper)

                            # --- SCENARIO 1: Passive 150.34 s un-revalidated quote ---
                            c_passive = page.locator('[data-opp-key="r20:passive:150s"]')
                            expect(c_passive).to_be_visible()
                            p_pill = c_passive.locator("[data-fresh-pill]")
                            expect(p_pill).to_be_visible()
                            expect(p_pill).to_have_class(re.compile(r"\btag\b.*\bstale\b"))
                            expect(p_pill).to_contain_text("Čaká na potvrdenie · vek v ponuke 2 m 3")
                            expect(c_passive.locator(".opp-h .conf")).to_contain_text("zhoda zápasu 100 %")
                            expect(c_passive.locator("[data-actionable-window]")).to_contain_text("Čaká na potvrdenie (limit 30 s)")
                            expect(c_passive.locator("[data-opp-fresh-strip]")).to_contain_text("Niké · ponuka")
                            expect(c_passive.locator("[data-opp-fresh-strip]")).to_contain_text("Tipos · ponuka 2 m 3")
                            passive_text = c_passive.inner_text()
                            self.assertNotRegex(passive_text.lower(), r"kritický vek|kritické oneskorenie|latencia >|150\.34|kalibrovaná.*simulácia")
                            expect(c_passive.locator("[data-fresh-banner]")).to_have_count(0)

                            # --- SCENARIO 2: Freshly revalidated 4 s quote ---
                            c_4s = page.locator('[data-opp-key="r20:confirmed:4s"]')
                            expect(c_4s).to_be_visible()
                            pill_4s = c_4s.locator("[data-fresh-pill]")
                            expect(pill_4s).to_have_class(re.compile(r"\btag\b.*\bok\b"))
                            expect(pill_4s).to_contain_text(re.compile(r"Potvrdené pred [45] s · reakčné okno OK"))
                            expect(c_4s.locator("[data-opp-fresh-strip]")).to_contain_text(re.compile(r"Fortuna · potvrdené [45] s"))
                            expect(c_4s.locator("[data-opp-fresh-strip]")).to_contain_text(re.compile(r"Niké · potvrdené [45] s"))
                            expect(c_4s.locator("[data-fresh-banner]")).to_have_count(0)
                            self.assertNotRegex(c_4s.inner_text().lower(), r"kritický vek|kalibrovaná.*simulácia|150\.34")

                            # Interactive manual calculator (#manual-calc) also uses confirmed age (no false alarm / simulation text)
                            c_4s.locator('button[data-calc="r20:confirmed:4s"]').click()
                            calc_panel = page.locator("#manual-calc")
                            expect(calc_panel).to_be_visible()
                            self.assertNotRegex(calc_panel.inner_text().lower(), r"kritický vek|vypršalo|kalibrovaná.*simulácia")
                            calc_panel.locator("button[data-manual-calc-close]").click()
                            expect(calc_panel).to_be_hidden()

                            # --- SCENARIO 3a: Elevated 12 s confirmed quote (amber) with mixed refreshed 3 s vs fresh_enough 12 s ---
                            c_12s = page.locator('[data-opp-key="r20:confirmed:12s"]')
                            expect(c_12s).to_be_visible()
                            pill_12s = c_12s.locator("[data-fresh-pill]")
                            expect(pill_12s).to_have_class(re.compile(r"\btag\b.*\bwarn\b"))
                            expect(pill_12s).to_contain_text(re.compile(r"Potvrdené pred 1[23] s · spomaľuje sa"))
                            expect(c_12s.locator("[data-opp-fresh-strip] .leg-fresh-pill.ok")).to_contain_text(re.compile(r"Fortuna · potvrdené [34] s"))
                            expect(c_12s.locator("[data-opp-fresh-strip] .leg-fresh-pill.warn")).to_contain_text(re.compile(r"Tipos · potvrdené 1[23] s"))
                            expect(c_12s.locator("[data-fresh-banner]")).to_contain_text("spomaľuje sa (> 10 s)")
                            self.assertNotRegex(c_12s.inner_text().lower(), r"kalibrovaná.*simulácia|kritický vek")

                            # --- SCENARIO 3b: >15 s (18 s) expired reaction window (red) ---
                            c_18s = page.locator('[data-opp-key="r20:confirmed:18s"]')
                            expect(c_18s).to_be_visible()
                            pill_18s = c_18s.locator("[data-fresh-pill]")
                            expect(pill_18s).to_have_class(re.compile(r"\btag\b.*\bbad\b"))
                            expect(pill_18s).to_contain_text(re.compile(r"Potvrdenie vypršalo \(1[89] s > 15 s\) — nutná nová kontrola"))
                            expect(c_18s.locator("[data-fresh-banner]")).to_contain_text("nutná nová kontrola kurzu pred podaním")
                            self.assertNotRegex(c_18s.inner_text().lower(), r"kalibrovaná.*simulácia")

                            # --- SCENARIO 3c: Mixed per-leg badges (Niké confirmed vs Tipos passive waiting) ---
                            c_mixed = page.locator('[data-opp-key="r20:mixed:legs"]')
                            expect(c_mixed).to_be_visible()
                            expect(c_mixed.locator("[data-opp-fresh-strip] .leg-fresh-pill.ok")).to_contain_text(re.compile(r"Niké · potvrdené [45] s"))
                            expect(c_mixed.locator("[data-opp-fresh-strip] .leg-fresh-pill.neutral")).to_contain_text(re.compile(r"Tipos · ponuka 2[01] s"))
                            expect(c_mixed.locator("[data-fresh-banner]")).to_have_count(0)

                            # Prep panel drawer shows per-leg freshness badges cleanly
                            c_mixed.locator('button[data-open-prep="r20:mixed:legs"]').click()
                            drawer = page.locator(".pp-drawer")
                            expect(drawer).to_be_visible()
                            expect(drawer).to_contain_text(re.compile(r"potvrdené [45] s"))
                            expect(drawer).to_contain_text(re.compile(r"ponuka 2[01] s"))
                            drawer.locator("#pp-close-btn").click()
                            expect(drawer).to_be_hidden()

                            # --- SCENARIO 3d: Invalidated/timeout edge case (ep 5300) ---
                            c_to = page.locator('[data-opp-key="r20:invalidated:timeout"]')
                            expect(c_to).to_be_visible()
                            expect(c_to).to_contain_text("zneplatnená")
                            expect(c_to.locator("[data-opp-fresh-strip]")).to_contain_text("Niké · timeout")
                            expect(c_to.locator("[data-fresh-banner]")).to_have_count(0)

                            # Zero simulation boilerplate across ALL active opportunity cards
                            all_cards_text = page.locator("#arblist").inner_text().lower()
                            self.assertNotIn("kalibrovaná", all_cards_text)
                            self.assertNotIn("150.34", all_cards_text)

                            self._assert_no_horizontal_overflow(page, f"#/arb ({vp_name})")
                            self._assert_no_freshness_pill_clipping(page, f"#/arb ({vp_name})")
                            if SHOTS_DIR is not None:
                                SHOTS_DIR.mkdir(parents=True, exist_ok=True)
                                page.evaluate("() => { const box = document.querySelector('div.arb'); if (box) box.scrollTop = 0; window.scrollTo(0, 0); }")
                                page.screenshot(path=str(SHOTS_DIR / f"r20-arb-{vp_name}.png"), full_page=False)

                            # --- SCENARIO 4: Honest simulation disclaimer stays neatly in Analytics / Shadow Replay ---
                            page.goto(f"{origin}/classic#/analytics/shadow")
                            disc = page.locator('[data-testid="shadow-disclaimer"]')
                            expect(disc).to_be_visible()
                            expect(disc).to_contain_text("Kalibrovaná offline simulácia — nie záruka živého zisku")
                            self._assert_no_horizontal_overflow(page, f"#/analytics/shadow ({vp_name})")
                            if SHOTS_DIR is not None:
                                page.screenshot(path=str(SHOTS_DIR / f"r20-shadow-{vp_name}.png"), full_page=False)

                            self.assertEqual(console_errors, [], f"{vp_name} console errors: {console_errors}")
                            self.assertEqual(page_errors, [], f"{vp_name} page errors: {page_errors}")
                            self.assertEqual(http_errors, [], f"{vp_name} HTTP errors: {http_errors}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--shots", type=Path, default=None)
    ns, remaining = parser.parse_known_args()
    SHOTS_DIR = ns.shots
    unittest.main(argv=[sys.argv[0], *remaining], verbosity=2)
