"""Full-stack offline Headless Chromium E2E test suite for AG-UI-SESSIONS (R21 Micro-Pilot & Sessions).

Boots a real, strictly isolated local stack on 127.0.0.1:0:
1. Real isolated upstream Inspector + BetTracker v2 server (`surebet.inspector.server.make_server`)
   extended with `_PilotRouteRegistry` serving the exact locked `AG-PILOT-CORE` v1 `/api/pilot/*`
   contract (stateful sessions for `FortunaSK`/`NikeSK`, VNC login-start/login-stop/check/logout,
   config/live-enable/acknowledge-halt/allow_unverified_pilot, 1-click emergency-stop, forensic
   audits list/detail with `timeline.jsonl` rows, and real PNG bytes for
   `/api/pilot/audits/{attempt_id}/screenshot/{filename}`).
2. Local mock prefill helper server on 127.0.0.1:0.
3. Real `surebet.inspector.redesign.server` (`preview_tracker=True`, `upstream=...`, `helper_url=...`).

Network policy:
- Chromium launches with `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1`
  and every browser context installs a reject-all `context.route("**/*", ...)` guard
  that aborts and fails the test on any request outside the isolated preview origin
  (and rejects any URL leaking the BetTracker owner key).
- Zero external network egress, zero live bookmakers, zero proxmox2, zero real DBs.

Run:
    /Library/Frameworks/Python.framework/Versions/3.15/bin/python3 -m unittest -v tools/e2e/test_preview_18796_pilot_e2e.py
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import struct
import threading
import time
import unittest
import zlib
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright

from surebet.ingestion.adapter import BookmakerInfo
from surebet.inspector import bettracker_http, hub as hub_mod
from surebet.inspector.bettracker import register_bettracker_routes
from surebet.inspector.bettracker_test_server import _guard as bt_guard
from surebet.inspector.server import RouteRegistry, make_server as make_inspector_server
from tools.e2e.test_preview_18796_e2e import (
    ALL_SEVEN_BOOKS,
    VIEWPORTS,
    Preview18796E2EStack,
    _free_port,
    _silence_peer_reset,
    chromium_exe,
)

CANONICAL_PILOT_BOOKS = ("FortunaSK", "NikeSK")
CANONICAL_SESSION_BOOKS = ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK")
_ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,127}$")
_SCREENSHOT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\.png$")
_FORWARDED_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded")

MODE_LABELS_SK = {
    "off": "VYPNUTÝ",
    "dry_run": "DRY-RUN",
    "live": "AKTÍVNY",
    "halted": "ZASTAVENÝ CHYBOU",
}

SESSION_STATUS_LABELS_SK = {
    "logged_in": "Prihlásený",
    "logged_out": "Odhlásený",
    "needs_attention": "Vyžaduje kontrolu",
    "login_in_progress": "Prebieha prihlásenie (VNC)",
}


def _iso_utc(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _today_bratislava() -> str:
    return datetime.now(ZoneInfo("Europe/Bratislava")).strftime("%Y-%m-%d")


def make_synthetic_png(
    width: int = 320,
    height: int = 180,
    *,
    variant: str = "before",
    click_xy: tuple[int, int] | None = None,
) -> bytes:
    """Generate a valid RGB PNG image (pure stdlib) with distinct forensic visuals."""
    bg = (15, 23, 42)          # dark slate #0f172a
    card = (30, 41, 59)        # slate card #1e293b
    accent = (16, 185, 129)    # emerald #10b981
    banner = (5, 150, 105) if variant == "after" else (37, 99, 235)
    ring = (239, 68, 68)       # red click ring #ef4444
    cx, cy = click_xy if click_xy is not None else (int(width * 0.68), int(height * 0.56))

    rows: list[bytes] = []
    for y in range(height):
        row = bytearray(1 + width * 3)
        row[0] = 0  # filter type None
        in_banner = 10 <= y <= 34
        in_card_y = 48 <= y <= height - 18
        in_btn_y = int(height * 0.44) <= y <= int(height * 0.68)
        for x in range(width):
            r, g, b = bg
            if in_banner and 14 <= x <= width - 14:
                r, g, b = banner
            elif in_card_y and 14 <= x <= width - 14:
                r, g, b = card
                if in_btn_y and int(width * 0.52) <= x <= width - 28:
                    r, g, b = accent
                elif variant == "after" and 54 <= y <= 76 and 26 <= x <= width - 26:
                    r, g, b = accent
            if variant == "marked":
                dx = x - cx
                dy = y - cy
                d2 = dx * dx + dy * dy
                if 196 <= d2 <= 324 or (abs(dx) <= 1 and abs(dy) <= 10) or (abs(dy) <= 1 and abs(dx) <= 10):
                    r, g, b = ring
            idx = 1 + x * 3
            row[idx] = r
            row[idx + 1] = g
            row[idx + 2] = b
        rows.append(bytes(row))

    raw = b"".join(rows)

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(raw, level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


class MockPilotUpstream:
    """Stateful mock `:18790` `/api/pilot/*` handler implementing `AG-PILOT-CORE` v1 contract."""

    def __init__(self, expected_netloc: str, expected_origin: str, bt_auth_path: Path) -> None:
        self.expected_netloc = expected_netloc
        self.expected_origin = expected_origin
        self.bt_auth_path = bt_auth_path
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self._png_cache: dict[str, bytes] = {
            "before": make_synthetic_png(320, 180, variant="before"),
            "after": make_synthetic_png(320, 180, variant="after"),
            "marked": make_synthetic_png(320, 180, variant="marked", click_xy=(216, 102)),
        }
        self._seed_audits()
        self.reset()

    def _seed_audits(self) -> None:
        today = _today_bratislava()
        t_start_1 = _iso_utc(time.time() - 1800)
        t_end_1 = _iso_utc(time.time() - 1792)
        t_start_2 = _iso_utc(time.time() - 3600)
        t_end_2 = _iso_utc(time.time() - 3594)
        t_start_3 = _iso_utc(time.time() - 5400)
        t_end_3 = _iso_utc(time.time() - 5389)
        t_start_4 = _iso_utc(time.time() - 7200)
        t_end_4 = _iso_utc(time.time() - 7188)

        att1_id = "att_20261216_121000_fn01"
        att2_id = "att_20261216_114500_fn02"
        att3_id = "att_20261216_113000_fn03"
        att4_id = "att_20261216_111500_fn04"

        att1_summary = {
            "attempt_id": att1_id,
            "started_at": t_start_1,
            "finished_at": t_end_1,
            "duration_ms": 8120,
            "date_bratislava": today,
            "mode": "live",
            "status": "HEDGED",
            "execution_state": "HEDGED",
            "match": "Slovan Bratislava – Spartak Trnava",
            "sport": "soccer",
            "market": "Obaja dajú gól",
            "roi_pct": 3.85,
            "unverified_pilot_override": False,
            "total_stake_eur": 14,
            "guaranteed_net_profit_eur": 0.54,
            "leg1": {
                "bookmaker": "FortunaSK",
                "selection": "Áno",
                "expected_odds": 2.15,
                "observed_odds": 2.15,
                "stake_eur": 7,
                "ticket_id": "FT-992841",
                "outcome": "accepted",
            },
            "leg2": {
                "bookmaker": "NikeSK",
                "selection": "Nie",
                "expected_odds": 2.02,
                "observed_odds": 2.02,
                "stake_eur": 7,
                "ticket_id": "NK-774120",
                "outcome": "accepted",
            },
            "storno": {
                "triggered": False,
                "status": "not_needed",
                "dual_proof_confirmed": False,
                "ticket_id": None,
            },
            "error_code": None,
            "error_message": None,
            "step_count": 4,
            "screenshot_count": 7,
            "latency_waterfall": {
                "schema_version": "surebet.pilot.latency_waterfall.v1",
                "mode": "live",
                "browser_mode": "warm",
                "leg1_bookmaker": "FortunaSK",
                "leg2_bookmaker": "NikeSK",
                "leg1_odds_observed_at": 1765958400.100,
                "leg2_odds_observed_at": 1765958400.420,
                "oldest_odds_at": 1765958400.100,
                "arb_detected_at": 1765958400.650,
                "leg1_age_at_detection_ms": 550,
                "leg2_age_at_detection_ms": 230,
                "pilot_dispatched_at": 1765958400.665,
                "exec_broker_received_at": 1765958400.671,
                "parallel_prep_started_at": 1765958400.675,
                "barrier_passed_at": 1765958402.180,
                "finished_at": 1765958403.015,
                "legs": {
                    "FortunaSK": {
                        "browser_mode": "warm",
                        "browser_ready_ms": 12,
                        "open_match_started_at": 1765958400.687,
                        "open_match_done_ms": 640,
                        "check_login_ms": 45,
                        "select_and_odds_ms": 390,
                        "fill_stake_ms": 180,
                        "ready_for_submit_at": 1765958401.942,
                        "total_prep_ms": 1267,
                        "outcome": "READY",
                    },
                    "NikeSK": {
                        "browser_mode": "warm",
                        "browser_ready_ms": 15,
                        "open_match_started_at": 1765958400.690,
                        "open_match_done_ms": 780,
                        "check_login_ms": 52,
                        "select_and_odds_ms": 448,
                        "fill_stake_ms": 210,
                        "ready_for_submit_at": 1765958402.180,
                        "total_prep_ms": 1505,
                        "outcome": "READY",
                    },
                },
                "live_submit": {
                    "leg1_submit_started_at": 1765958402.185,
                    "leg1_confirmed_at": 1765958402.525,
                    "leg1_submit_ms": 340,
                    "leg2_submit_started_at": 1765958402.610,
                    "leg2_confirmed_at": 1765958403.015,
                    "leg2_submit_ms": 405,
                    "leg1_to_leg2_gap_ms": 85,
                },
                "detected_to_ready_ms": 1530,
                "oldest_odds_to_ready_ms": 2080,
                "dispatch_to_broker_ms": 6,
                "parallel_prep_wall_ms": 1505,
                "peak_cpu_psi_avg10": 14.2,
                "peak_mem_mib": 818.4,
            },
        }

        att1_timeline = [
            {
                "step_seq": 1,
                "ts_utc": _iso_utc(time.time() - 1800),
                "elapsed_ms": 420,
                "bookmaker": "FortunaSK",
                "leg": "LEG1",
                "state": "leg1_opening",
                "action": "click_selection",
                "selector": "button.odds-btn[data-sel='btts-yes']",
                "frame_url": "https://www.ifortuna.sk/stavkovanie/futbal/slovan-spartak",
                "element_text": "Áno 2.15",
                "click_xy": {"x": 412, "y": 268},
                "expected_odds": 2.15,
                "observed_odds": 2.15,
                "stake_cents": 700,
                "stake_eur": 7.0,
                "ticket_id": None,
                "outcome": "ok",
                "error_code": None,
                "error": None,
                "before_screenshot": "0001_click_selection_before.png",
                "after_screenshot": "0001_click_selection_after.png",
                "marked_screenshot": "0001_click_selection_marked.png",
                "before_screenshot_url": f"/api/pilot/audits/{att1_id}/screenshot/0001_click_selection_before.png",
                "after_screenshot_url": f"/api/pilot/audits/{att1_id}/screenshot/0001_click_selection_after.png",
                "marked_screenshot_url": f"/api/pilot/audits/{att1_id}/screenshot/0001_click_selection_marked.png",
                "dom_snapshot": "0001_click_selection_dom.html",
                "meta": {"leg": "LEG1", "dom_outline": "<button><svg><use></use></svg></button>"},
            },
            {
                "step_seq": 2,
                "ts_utc": _iso_utc(time.time() - 1798),
                "elapsed_ms": 1950,
                "bookmaker": "FortunaSK",
                "leg": "LEG1",
                "state": "leg1_submitted",
                "action": "submit_click",
                "selector": "button[data-testid='betslip-submit']",
                "frame_url": "https://www.ifortuna.sk/stavkovanie/futbal/slovan-spartak",
                "element_text": "Podať tiket 7 €",
                "click_xy": {"x": 1185, "y": 640},
                "expected_odds": 2.15,
                "observed_odds": 2.15,
                "stake_cents": 700,
                "stake_eur": 7.0,
                "ticket_id": "FT-992841",
                "outcome": "ok",
                "error_code": None,
                "error": None,
                "before_screenshot": None,
                "after_screenshot": "0002_submit_click_after.png",
                "marked_screenshot": None,
                "before_screenshot_url": None,
                "after_screenshot_url": f"/api/pilot/audits/{att1_id}/screenshot/0002_submit_click_after.png",
                "marked_screenshot_url": None,
                "dom_snapshot": None,
                "meta": {"receipt": "FT-992841"},
            },
            {
                "step_seq": 3,
                "ts_utc": _iso_utc(time.time() - 1795),
                "elapsed_ms": 4820,
                "bookmaker": "NikeSK",
                "leg": "LEG2",
                "state": "leg2_opening",
                "action": "click_selection",
                "selector": "div.bet-offer button[data-outcome='btts-no']",
                "frame_url": "https://www.nike.sk/tipovanie/futbal/slovan-spartak",
                "element_text": "Nie 2.02",
                "click_xy": {"x": 528, "y": 314},
                "expected_odds": 2.02,
                "observed_odds": 2.02,
                "stake_cents": 700,
                "stake_eur": 7.0,
                "ticket_id": None,
                "outcome": "ok",
                "error_code": None,
                "error": None,
                "before_screenshot": "0003_click_selection_before.png",
                "after_screenshot": None,
                "marked_screenshot": "0003_click_selection_marked.png",
                "before_screenshot_url": f"/api/pilot/audits/{att1_id}/screenshot/0003_click_selection_before.png",
                "after_screenshot_url": None,
                "marked_screenshot_url": f"/api/pilot/audits/{att1_id}/screenshot/0003_click_selection_marked.png",
                "dom_snapshot": None,
                "meta": {"leg": "LEG2"},
            },
            {
                "step_seq": 4,
                "ts_utc": _iso_utc(time.time() - 1792),
                "elapsed_ms": 8120,
                "bookmaker": "NikeSK",
                "leg": "LEG2",
                "state": "completed",
                "action": "read_receipt",
                "selector": "section.ticket-receipt .ticket-code",
                "frame_url": "https://www.nike.sk/tipovanie/futbal/slovan-spartak",
                "element_text": "NK-774120",
                "click_xy": None,
                "expected_odds": 2.02,
                "observed_odds": 2.02,
                "stake_cents": 700,
                "stake_eur": 7.0,
                "ticket_id": "NK-774120",
                "outcome": "ok",
                "error_code": None,
                "error": None,
                "before_screenshot": None,
                "after_screenshot": "0004_read_receipt_after.png",
                "marked_screenshot": None,
                "before_screenshot_url": None,
                "after_screenshot_url": f"/api/pilot/audits/{att1_id}/screenshot/0004_read_receipt_after.png",
                "marked_screenshot_url": None,
                "dom_snapshot": None,
                "meta": {"receipt": "NK-774120"},
            },
        ]

        att2_summary = {
            "attempt_id": att2_id,
            "started_at": t_start_2,
            "finished_at": t_end_2,
            "duration_ms": 5940,
            "date_bratislava": today,
            "mode": "dry_run",
            "status": "DRY_RUN_COMPLETE",
            "execution_state": "DRY_RUN_COMPLETE",
            "match": "HC Košice – HK Nitra",
            "sport": "icehockey",
            "market": "Víťaz zápasu",
            "roi_pct": 2.94,
            "unverified_pilot_override": True,
            "total_stake_eur": 10,
            "guaranteed_net_profit_eur": 0.29,
            "leg1": {
                "bookmaker": "FortunaSK",
                "selection": "HC Košice",
                "expected_odds": 2.10,
                "observed_odds": 2.08,
                "stake_eur": 5,
                "ticket_id": "DRY-FT-01",
                "outcome": "dry_run_halt",
            },
            "leg2": {
                "bookmaker": "NikeSK",
                "selection": "HK Nitra",
                "expected_odds": 2.04,
                "observed_odds": 2.04,
                "stake_eur": 5,
                "ticket_id": None,
                "outcome": "skipped",
            },
            "storno": {
                "triggered": False,
                "status": "not_needed",
                "dual_proof_confirmed": False,
                "ticket_id": None,
            },
            "error_code": None,
            "error_message": None,
            "step_count": 1,
            "screenshot_count": 2,
            "latency_waterfall": {
                "schema_version": "surebet.pilot.latency_waterfall.v1",
                "mode": "dry_run",
                "browser_mode": "mixed",
                "leg1_bookmaker": "FortunaSK",
                "leg2_bookmaker": "NikeSK",
                "leg1_odds_observed_at": 1765954800.120,
                "leg2_odds_observed_at": 1765954800.510,
                "oldest_odds_at": 1765954800.120,
                "arb_detected_at": 1765954800.700,
                "leg1_age_at_detection_ms": 580,
                "leg2_age_at_detection_ms": 190,
                "pilot_dispatched_at": 1765954800.712,
                "exec_broker_received_at": 1765954800.720,
                "parallel_prep_started_at": 1765954800.724,
                "barrier_passed_at": 1765954805.084,
                "finished_at": 1765954805.240,
                "legs": {
                    "FortunaSK": {
                        "browser_mode": "warm",
                        "browser_ready_ms": 14,
                        "open_match_started_at": 1765954800.738,
                        "open_match_done_ms": 610,
                        "check_login_ms": 40,
                        "select_and_odds_ms": 360,
                        "fill_stake_ms": 175,
                        "ready_for_submit_at": 1765954801.923,
                        "total_prep_ms": 1199,
                        "outcome": "READY",
                    },
                    "NikeSK": {
                        "browser_mode": "cold_fallback",
                        "browser_ready_ms": 2680,
                        "open_match_started_at": 1765954803.404,
                        "open_match_done_ms": 880,
                        "check_login_ms": 110,
                        "select_and_odds_ms": 480,
                        "fill_stake_ms": 210,
                        "ready_for_submit_at": 1765954805.084,
                        "total_prep_ms": 4360,
                        "outcome": "READY",
                    },
                },
                "live_submit": None,
                "detected_to_ready_ms": 4384,
                "oldest_odds_to_ready_ms": 4964,
                "dispatch_to_broker_ms": 8,
                "parallel_prep_wall_ms": 4360,
                "peak_cpu_psi_avg10": 19.6,
                "peak_mem_mib": 842.0,
            },
        }

        att2_timeline = [
            {
                "step_seq": 1,
                "ts_utc": t_start_2,
                "elapsed_ms": 1100,
                "bookmaker": "FortunaSK",
                "leg": "LEG1",
                "state": "dry_run_halt",
                "action": "dry_run_halt",
                "selector": "input.stake-input",
                "frame_url": "https://www.ifortuna.sk/stavkovanie/hokej/kosice-nitra",
                "element_text": "5 €",
                "click_xy": {"x": 1120, "y": 510},
                "expected_odds": 2.10,
                "observed_odds": 2.08,
                "stake_cents": 500,
                "stake_eur": 5.0,
                "ticket_id": "DRY-FT-01",
                "outcome": "dry_run_halt",
                "error_code": None,
                "error": None,
                "before_screenshot": "0001_dry_run_before.png",
                "after_screenshot": None,
                "marked_screenshot": "0001_dry_run_marked.png",
                "before_screenshot_url": f"/api/pilot/audits/{att2_id}/screenshot/0001_dry_run_before.png",
                "after_screenshot_url": None,
                "marked_screenshot_url": f"/api/pilot/audits/{att2_id}/screenshot/0001_dry_run_marked.png",
                "dom_snapshot": None,
                "meta": {"dry_run": True},
            },
        ]

        att3_summary = {
            "attempt_id": att3_id,
            "started_at": t_start_3,
            "finished_at": t_end_3,
            "duration_ms": 11200,
            "date_bratislava": today,
            "mode": "live",
            "status": "STORNO_CONFIRMED",
            "execution_state": "STORNO_CONFIRMED",
            "match": "MŠK Žilina – DAC Dunajská Streda",
            "sport": "soccer",
            "market": "Víťaz zápasu",
            "roi_pct": 2.65,
            "unverified_pilot_override": False,
            "total_stake_eur": 12,
            "guaranteed_net_profit_eur": 0.0,
            "leg1": {
                "bookmaker": "FortunaSK",
                "selection": "Žilina",
                "expected_odds": 2.20,
                "observed_odds": 2.20,
                "stake_eur": 6,
                "ticket_id": "FT-881204",
                "outcome": "storno_confirmed",
            },
            "leg2": {
                "bookmaker": "NikeSK",
                "selection": "DAC",
                "expected_odds": 1.98,
                "observed_odds": 1.85,
                "stake_eur": 6,
                "ticket_id": None,
                "outcome": "drift",
            },
            "storno": {
                "triggered": True,
                "status": "confirmed",
                "dual_proof_confirmed": True,
                "ticket_id": "FT-881204",
            },
            "error_code": None,
            "error_message": None,
            "step_count": 1,
            "screenshot_count": 1,
        }

        att3_timeline = [
            {
                "step_seq": 1,
                "ts_utc": t_end_3,
                "elapsed_ms": 11200,
                "bookmaker": "FortunaSK",
                "leg": "STORNO",
                "state": "storno_confirmed",
                "action": "storno_confirm",
                "selector": "button.storno-confirm",
                "frame_url": "https://www.ifortuna.sk/moje-tikety",
                "element_text": "Stornovať tiket",
                "click_xy": {"x": 860, "y": 412},
                "expected_odds": 2.20,
                "observed_odds": 2.20,
                "stake_cents": 600,
                "stake_eur": 6.0,
                "ticket_id": "FT-881204",
                "outcome": "ok",
                "error_code": None,
                "error": None,
                "before_screenshot": None,
                "after_screenshot": "0001_storno_after.png",
                "marked_screenshot": None,
                "before_screenshot_url": None,
                "after_screenshot_url": f"/api/pilot/audits/{att3_id}/screenshot/0001_storno_after.png",
                "marked_screenshot_url": None,
                "dom_snapshot": None,
                "meta": {"dual_proof": True},
            },
        ]

        att4_summary = {
            "attempt_id": att4_id,
            "started_at": t_start_4,
            "finished_at": t_end_4,
            "duration_ms": 12450,
            "date_bratislava": today,
            "mode": "live",
            "status": "MANUAL_INTERVENTION_REQUIRED",
            "execution_state": "MANUAL_INTERVENTION_REQUIRED",
            "match": "Real Madrid – FC Barcelona",
            "sport": "basketball",
            "market": "Počet bodov 178.5",
            "roi_pct": 4.10,
            "unverified_pilot_override": False,
            "total_stake_eur": 14,
            "guaranteed_net_profit_eur": 0.0,
            "leg1": {
                "bookmaker": "FortunaSK",
                "selection": "Viac ako 178.5",
                "expected_odds": 2.12,
                "observed_odds": 2.12,
                "stake_eur": 7,
                "ticket_id": "FT-771009",
                "outcome": "accepted",
            },
            "leg2": {
                "bookmaker": "NikeSK",
                "selection": "Menej ako 178.5",
                "expected_odds": 2.05,
                "observed_odds": 1.90,
                "stake_eur": 7,
                "ticket_id": None,
                "outcome": "rejected",
            },
            "storno": {
                "triggered": True,
                "status": "unconfirmed",
                "dual_proof_confirmed": False,
                "ticket_id": "FT-771009",
            },
            "error_code": "storno_unconfirmed",
            "error_message": "Storno 1. nohy sa nepodarilo potvrdiť — skontroluj tiket FT-771009 ručne.",
            "step_count": 1,
            "screenshot_count": 1,
        }

        att4_timeline = [
            {
                "step_seq": 1,
                "ts_utc": t_end_4,
                "elapsed_ms": 12450,
                "bookmaker": "FortunaSK",
                "leg": "STORNO",
                "state": "manual_intervention_required",
                "action": "storno_confirm",
                "selector": "button.storno-confirm",
                "frame_url": "https://www.ifortuna.sk/moje-tikety",
                "element_text": "Stornovať tiket",
                "click_xy": {"x": 860, "y": 412},
                "expected_odds": 2.12,
                "observed_odds": 2.12,
                "stake_cents": 700,
                "stake_eur": 7.0,
                "ticket_id": "FT-771009",
                "outcome": "halted",
                "error_code": "storno_unconfirmed",
                "error": "Okno na storno vypršalo pred dvojitým potvrdením.",
                "before_screenshot": None,
                "after_screenshot": "0001_storno_halted_after.png",
                "marked_screenshot": None,
                "before_screenshot_url": None,
                "after_screenshot_url": f"/api/pilot/audits/{att4_id}/screenshot/0001_storno_halted_after.png",
                "marked_screenshot_url": None,
                "dom_snapshot": None,
                "meta": {"manual_intervention": True},
            },
        ]

        self.audits: dict[str, dict[str, Any]] = {
            att1_id: {
                "summary": att1_summary,
                "timeline": att1_timeline,
                "screenshots": {
                    "0001_click_selection_before.png": self._png_cache["before"],
                    "0001_click_selection_after.png": self._png_cache["after"],
                    "0001_click_selection_marked.png": self._png_cache["marked"],
                    "0002_submit_click_after.png": self._png_cache["after"],
                    "0003_click_selection_before.png": self._png_cache["before"],
                    "0003_click_selection_marked.png": self._png_cache["marked"],
                    "0004_read_receipt_after.png": self._png_cache["after"],
                },
            },
            att2_id: {
                "summary": att2_summary,
                "timeline": att2_timeline,
                "screenshots": {
                    "0001_dry_run_before.png": self._png_cache["before"],
                    "0001_dry_run_marked.png": self._png_cache["marked"],
                },
            },
            att3_id: {
                "summary": att3_summary,
                "timeline": att3_timeline,
                "screenshots": {
                    "0001_storno_after.png": self._png_cache["after"],
                },
            },
            att4_id: {
                "summary": att4_summary,
                "timeline": att4_timeline,
                "screenshots": {
                    "0001_storno_halted_after.png": self._png_cache["after"],
                },
            },
        }
        self.audit_order = [att1_id, att2_id, att3_id, att4_id]

    def reset(
        self,
        *,
        fortuna_status: str = "logged_in",
        nike_status: str = "logged_out",
        fortuna_stale: bool = False,
        nike_stale: bool = False,
        live_enabled: bool = False,
        dry_run: bool = False,
        master_env_live_allowed: bool = True,
        allow_unverified_pilot: bool = False,
        auto_keepalive_enabled: bool = True,
        auto_relogin_enabled: bool = False,
        keepalive_interval_sec: int = 1200,
        keepalive_stagger_sec: int = 25,
        relogin_cooldown_sec: int = 1200,
        active_hours_enabled: bool = True,
        active_hours_cutoff_local: str = "00:42",
        active_hours_in_window: bool = True,
        warm_pool: dict[str, Any] | None = None,
        last_skip: dict[str, Any] | None = None,
        fortuna_extra: dict[str, Any] | None = None,
        nike_extra: dict[str, Any] | None = None,
        keepalive_mode: str = "ok",
        halted: bool = False,
        halted_code: str | None = None,
        halted_reason: str | None = None,
        today_count: int = 1,
        max_stake_eur: int = 15,
    ) -> None:
        with self._lock:
            self.calls.clear()
            self.live_enabled = live_enabled
            self.dry_run = dry_run
            self.master_env_live_allowed = master_env_live_allowed
            self.allow_unverified_pilot = allow_unverified_pilot
            self.auto_keepalive_enabled = auto_keepalive_enabled
            self.auto_relogin_enabled = auto_relogin_enabled
            self.keepalive_interval_sec = keepalive_interval_sec
            self.keepalive_stagger_sec = keepalive_stagger_sec
            self.relogin_cooldown_sec = relogin_cooldown_sec
            self.active_hours_enabled = active_hours_enabled
            self.active_hours_cutoff_local = active_hours_cutoff_local
            self.active_hours_in_window = active_hours_in_window
            self.warm_pool = deepcopy(warm_pool) if warm_pool is not None else None
            self.last_skip = deepcopy(last_skip) if last_skip is not None else None
            self.keepalive_mode = keepalive_mode
            self.halted = halted
            self.halted_code = halted_code
            self.halted_reason = halted_reason
            self.halted_at = _iso_utc() if halted else None
            self.halted_attempt_id = self.audit_order[0] if halted else None
            self.active_attempt_id = None
            self.today_count = today_count
            self.daily_limit = 3
            self.max_stake_eur = max_stake_eur
            self.hard_max_stake_eur = 15

            now_sec = time.time()
            now_iso = _iso_utc(now_sec - 45)
            login_iso = _iso_utc(now_sec - 7200)
            fn_sess = self._make_session(
                "FortunaSK",
                fortuna_status,
                balance_minor=48500 if fortuna_status == "logged_in" else None,
                last_checked_at=now_iso,
                last_login_at=login_iso if fortuna_status == "logged_in" else None,
                session_stale=fortuna_stale,
                last_keepalive_at=int(now_sec - 240) if fortuna_status == "logged_in" else None,
                keepalive_status="ok" if fortuna_status == "logged_in" else "idle",
            )
            nk_sess = self._make_session(
                "NikeSK",
                nike_status,
                balance_minor=31250 if nike_status == "logged_in" else None,
                last_checked_at=now_iso,
                last_login_at=login_iso if nike_status == "logged_in" else None,
                session_stale=nike_stale,
                last_keepalive_at=int(now_sec - 180) if nike_status == "logged_in" else None,
                keepalive_status="ok" if nike_status == "logged_in" else "idle",
            )
            if fortuna_extra:
                fn_sess.update(fortuna_extra)
            if nike_extra:
                nk_sess.update(nike_extra)
            self.sessions: dict[str, dict[str, Any]] = {
                "FortunaSK": fn_sess,
                "NikeSK": nk_sess,
            }
            for _bk in CANONICAL_SESSION_BOOKS:
                if _bk not in self.sessions:
                    self.sessions[_bk] = self._make_session(
                        _bk,
                        "logged_out",
                        balance_minor=None,
                        last_checked_at=now_iso,
                        last_login_at=None,
                    )

    @staticmethod
    def _make_session(
        bookmaker: str,
        status: str,
        *,
        balance_minor: int | None,
        last_checked_at: str | None,
        last_login_at: str | None,
        needs_attention: bool = False,
        attention_reason: str | None = None,
        session_stale: bool = False,
        last_keepalive_at: float | None = None,
        keepalive_status: str = "idle",
        keepalive_reason: str | None = None,
        auto_relogin_status: str = "idle",
        auto_relogin_reason: str | None = None,
        auto_relogin_attempted_at: float | None = None,
        auto_relogin_cooldown_until: float | None = None,
        auto_relogin_cooldown_remaining_sec: int = 0,
        manual_vnc_required: bool = False,
    ) -> dict[str, Any]:
        logged_in = status == "logged_in"
        bal_eur = f"{balance_minor / 100:.2f}" if balance_minor is not None else None
        bal_disp = (
            f"{balance_minor // 100},{balance_minor % 100:02d} €"
            if balance_minor is not None
            else None
        )
        return {
            "bookmaker": bookmaker,
            "status": status,
            "status_label_sk": SESSION_STATUS_LABELS_SK[status],
            "logged_in": logged_in,
            "needs_attention": needs_attention or status == "needs_attention" or bool(manual_vnc_required),
            "attention_reason": attention_reason,
            "session_stale": bool(session_stale),
            "balance_minor": balance_minor,
            "balance_eur": bal_eur,
            "balance_display": bal_disp,
            "currency": "EUR",
            "last_checked_at": last_checked_at,
            "last_login_at": last_login_at,
            "login_active": status == "login_in_progress",
            "last_keepalive_at": last_keepalive_at,
            "keepalive_status": keepalive_status,
            "keepalive_reason": keepalive_reason,
            "auto_relogin_status": auto_relogin_status,
            "auto_relogin_reason": auto_relogin_reason,
            "auto_relogin_attempted_at": auto_relogin_attempted_at,
            "auto_relogin_cooldown_until": auto_relogin_cooldown_until,
            "auto_relogin_cooldown_remaining_sec": int(auto_relogin_cooldown_remaining_sec),
            "manual_vnc_required": bool(manual_vnc_required),
            "vnc": {
                "active": False,
                "bind": None,
                "port": None,
                "vnc_url": None,
                "ssh_tunnel_cmd": None,
                "started_at": None,
                "idle_timeout_sec": 300,
            },
        }

    def _compute_mode_and_blockers(self) -> tuple[str, list[str], str | None]:
        vnc_bk = next(
            (bk for bk in CANONICAL_SESSION_BOOKS if self.sessions[bk]["vnc"]["active"]),
            None,
        )
        blockers: list[str] = []
        if not self.master_env_live_allowed:
            blockers.append("master_env_disabled")
        if self.halted:
            blockers.append("halted")
        if not self.sessions["FortunaSK"]["logged_in"]:
            blockers.append("session_FortunaSK_not_logged_in")
        elif self.sessions["FortunaSK"].get("session_stale"):
            blockers.append("session_FortunaSK_stale")
        if not self.sessions["NikeSK"]["logged_in"]:
            blockers.append("session_NikeSK_not_logged_in")
        elif self.sessions["NikeSK"].get("session_stale"):
            blockers.append("session_NikeSK_stale")
        if vnc_bk is not None:
            blockers.append("vnc_login_active")
        if self.today_count >= self.daily_limit:
            blockers.append("daily_limit_reached")

        if self.halted:
            mode = "halted"
        elif self.live_enabled:
            mode = "live"
        elif self.dry_run:
            mode = "dry_run"
        else:
            mode = "off"
        return mode, blockers, vnc_bk

    def _default_warm_pool_locked(self) -> dict[str, Any]:
        if self.warm_pool is not None:
            return deepcopy(self.warm_pool)
        want_warm = (self.live_enabled or self.dry_run) and not self.halted and self.active_hours_in_window
        reason = (
            "pilot_halted" if self.halted
            else "outside_active_hours" if (self.live_enabled or self.dry_run) and not self.active_hours_in_window
            else "mode_live" if self.live_enabled
            else "mode_dry_run" if self.dry_run
            else "mode_off"
        )
        now_ts = time.time()
        if want_warm:
            return {
                "desired_warm": True,
                "reason": reason,
                "state": "ready",
                "browsers": {
                    "FortunaSK": {
                        "state": "ready",
                        "browser_mode": "warm",
                        "parked_url": "about:blank",
                        "rss_mib": 412.5,
                        "tab_count": 1,
                        "warmed_at": now_ts - 120.0,
                        "last_used_at": now_ts - 30.0,
                        "last_error": None,
                    },
                    "NikeSK": {
                        "state": "ready",
                        "browser_mode": "warm",
                        "parked_url": "about:blank",
                        "rss_mib": 398.2,
                        "tab_count": 1,
                        "warmed_at": now_ts - 115.0,
                        "last_used_at": now_ts - 30.0,
                        "last_error": None,
                    },
                },
                "total_rss_mib": 810.7,
                "updated_at": now_ts,
            }
        return {
            "desired_warm": False,
            "reason": reason,
            "state": "off",
            "browsers": {
                bk: {
                    "state": "off",
                    "browser_mode": "off",
                    "parked_url": None,
                    "rss_mib": None,
                    "tab_count": 0,
                    "warmed_at": None,
                    "last_used_at": None,
                    "last_error": None,
                }
                for bk in CANONICAL_PILOT_BOOKS
            },
            "total_rss_mib": None,
            "updated_at": now_ts,
        }

    def _status_view_locked(self) -> dict[str, Any]:
        mode, blockers, vnc_bk = self._compute_mode_and_blockers()
        return {
            "schema": "surebet.pilot.status.v1",
            "now": _iso_utc(),
            "mode": mode,
            "mode_label_sk": MODE_LABELS_SK[mode],
            "live_enabled": self.live_enabled,
            "dry_run": self.dry_run,
            "master_env_live_allowed": self.master_env_live_allowed,
            "allow_unverified_pilot": self.allow_unverified_pilot,
            "auto_keepalive_enabled": self.auto_keepalive_enabled,
            "auto_relogin_enabled": self.auto_relogin_enabled,
            "keepalive_interval_sec": self.keepalive_interval_sec,
            "effective_keepalive_interval_sec": min(self.keepalive_interval_sec, 600),
            "keepalive_stagger_sec": self.keepalive_stagger_sec,
            "relogin_cooldown_sec": self.relogin_cooldown_sec,
            "active_hours_enabled": self.active_hours_enabled,
            "active_hours": {
                "enabled": self.active_hours_enabled,
                "timezone": "Europe/Bratislava",
                "service_day": _today_bratislava(),
                "start_local": "08:00",
                "cutoff_local": self.active_hours_cutoff_local,
                "cutoff_at": float(int(time.time()) + 3600),
                "in_window": self.active_hours_in_window,
                "next_open_at": None if self.active_hours_in_window else float(int(time.time()) + 7200),
                "window_label": f"08:00 – {self.active_hours_cutoff_local}",
            },
            "warm_pool": self._default_warm_pool_locked(),
            "last_skip": deepcopy(self.last_skip),
            "recent_skips": [deepcopy(self.last_skip)] if self.last_skip is not None else [],
            "halted": self.halted,
            "halted_code": self.halted_code,
            "halted_reason": self.halted_reason,
            "halted_at": self.halted_at,
            "halted_attempt_id": self.halted_attempt_id,
            "active_attempt_id": self.active_attempt_id,
            "allowed_pair": list(CANONICAL_PILOT_BOOKS),
            "leg_order": list(CANONICAL_PILOT_BOOKS),
            "timezone": "Europe/Bratislava",
            "today_date": _today_bratislava(),
            "today_count": self.today_count,
            "daily_limit": self.daily_limit,
            "max_stake_eur": self.max_stake_eur,
            "hard_max_stake_eur": self.hard_max_stake_eur,
            "whole_euro_only": True,
            "can_enable_live": len(blockers) == 0,
            "enable_live_blockers": blockers,
            "vnc_active_bookmaker": vnc_bk,
            "recent_audit_count": len(self.audit_order),
            "sessions": {
                bk: deepcopy(self.sessions[bk]) for bk in CANONICAL_SESSION_BOOKS
            },
        }

    def snapshot_calls(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy(self.calls)

    def clear_calls(self) -> None:
        with self._lock:
            self.calls.clear()

    def _check_auth(self, headers, *, post: bool) -> tuple[int, dict[str, Any]] | None:
        if headers.get_all("Host") != [self.expected_netloc]:
            return 403, {"error": "forbidden"}
        if any(headers.get_all(name) for name in _FORWARDED_HEADERS):
            return 403, {"error": "forbidden"}
        origins = headers.get_all("Origin", [])
        if post:
            if origins != [self.expected_origin]:
                return 403, {"error": "origin"}
        elif origins not in ([], [self.expected_origin]):
            return 403, {"error": "origin"}
        auth = headers.get_all("Authorization", [])
        if not auth:
            return 401, {"error": "auth_required"}
        if len(auth) != 1 or not auth[0].startswith("Bearer "):
            return 403, {"error": "forbidden"}
        candidate = auth[0][len("Bearer "):]
        if not re.fullmatch(r"[0-9a-f]{64}", candidate):
            return 403, {"error": "forbidden"}
        expected_hash = self.bt_auth_path.read_text(encoding="ascii").strip()
        digest = hashlib.sha256(candidate.encode("ascii")).hexdigest()
        if not hmac.compare_digest(digest, expected_hash):
            return 403, {"error": "forbidden"}
        return None

    def handle_get(self, path: str, q: dict[str, str], headers):
        auth_err = self._check_auth(headers, post=False)
        with self._lock:
            self.calls.append({
                "method": "GET",
                "path": path,
                "query": dict(q),
                "auth_ok": auth_err is None,
                "host": headers.get("Host"),
                "origin": headers.get("Origin"),
            })
        if auth_err is not None:
            return auth_err

        with self._lock:
            if path == "/api/pilot/status":
                if q:
                    return 400, {"error": "unexpected_query"}
                return 200, self._status_view_locked()

            if path == "/api/pilot/audits":
                try:
                    limit = int(q.get("limit", "50"))
                    offset = int(q.get("offset", "0"))
                except ValueError:
                    return 400, {"error": "invalid_query"}
                if not (1 <= limit <= 200) or offset < 0:
                    return 400, {"error": "invalid_query"}
                status_f = q.get("status", "all")
                mode_f = q.get("mode", "all")
                date_f = q.get("date")
                items = [deepcopy(self.audits[aid]["summary"]) for aid in self.audit_order]
                if status_f != "all":
                    items = [it for it in items if it["status"] == status_f]
                if mode_f != "all":
                    items = [it for it in items if it["mode"] == mode_f]
                if date_f:
                    items = [it for it in items if it["date_bratislava"] == date_f]
                total = len(items)
                page_items = items[offset : offset + limit]
                return 200, {
                    "schema": "surebet.pilot.audits.list.v1",
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                    "items": page_items,
                }

            m_shot = re.fullmatch(r"/api/pilot/audits/([^/]+)/screenshot/([^/]+)", path)
            if m_shot:
                aid, fname = m_shot.group(1), m_shot.group(2)
                if not _ATTEMPT_ID_RE.fullmatch(aid) or not _SCREENSHOT_NAME_RE.fullmatch(fname):
                    return 400, {"error": "invalid_path"}
                rec = self.audits.get(aid)
                if rec is None or fname not in rec["screenshots"]:
                    return 404, {"error": "screenshot_not_found"}
                return (
                    200,
                    rec["screenshots"][fname],
                    "image/png",
                    {
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                        "Referrer-Policy": "no-referrer",
                    },
                )

            m_detail = re.fullmatch(r"/api/pilot/audits/([^/]+)", path)
            if m_detail:
                if q:
                    return 400, {"error": "unexpected_query"}
                aid = m_detail.group(1)
                if not _ATTEMPT_ID_RE.fullmatch(aid):
                    return 400, {"error": "invalid_attempt_id"}
                rec = self.audits.get(aid)
                if rec is None:
                    return 404, {"error": "audit_not_found"}
                return 200, {
                    "schema": "surebet.pilot.audit.detail.v1",
                    "attempt_id": aid,
                    "summary": deepcopy(rec["summary"]),
                    "screenshots": sorted(rec["screenshots"].keys()),
                    "timeline_truncated": False,
                    "timeline": deepcopy(rec["timeline"]),
                }

        return 404, {"error": "not_found"}

    def handle_post(self, path: str, body: Any, q: dict[str, str], headers):
        auth_err = self._check_auth(headers, post=True)
        with self._lock:
            self.calls.append({
                "method": "POST",
                "path": path,
                "query": dict(q),
                "body": deepcopy(body),
                "auth_ok": auth_err is None,
                "host": headers.get("Host"),
                "origin": headers.get("Origin"),
            })
        if auth_err is not None:
            return auth_err
        if q:
            return 400, {"error": "unexpected_query"}
        if not isinstance(body, dict):
            return 400, {"error": "invalid_body"}

        with self._lock:
            if path == "/api/pilot/emergency-stop":
                reason = body.get("reason")
                if reason is not None and (not isinstance(reason, str) or len(reason) > 256):
                    return 400, {"error": "invalid_field"}
                self.live_enabled = False
                self.dry_run = False
                self.halted = True
                self.halted_code = "emergency_stop"
                self.halted_reason = (reason or "").strip() or "Núdzové zastavenie operátorom"
                self.halted_at = _iso_utc()
                self.active_attempt_id = None
                return 200, {"ok": True, "halted": True, "status": self._status_view_locked()}

            if path == "/api/pilot/config":
                if not body:
                    return 400, {"error": "empty_config"}
                immutable = {"daily_limit", "hard_max_stake_eur", "allowed_pair", "leg_order", "whole_euro_only"}
                allowed = {
                    "mode",
                    "live_enabled",
                    "dry_run",
                    "max_stake_eur",
                    "allow_unverified_pilot",
                    "auto_keepalive_enabled",
                    "auto_relogin_enabled",
                    "keepalive_interval_sec",
                    "active_hours_enabled",
                    "acknowledge_halt",
                    "acknowledge_reason",
                }
                if set(body) & immutable:
                    return 400, {"error": "immutable_cap_field"}
                if set(body) - allowed:
                    return 400, {"error": "invalid_field"}

                req_ack = body.get("acknowledge_halt")
                req_live = body.get("live_enabled")
                req_mode = body.get("mode")
                req_dry = body.get("dry_run")

                if req_ack is True and (req_live is True or req_mode == "live"):
                    return 400, {"error": "cannot_resume_and_enable_together"}

                if "acknowledge_reason" in body:
                    ar = body["acknowledge_reason"]
                    if not isinstance(ar, str) or len(ar) > 256:
                        return 400, {"error": "invalid_field"}

                if "max_stake_eur" in body:
                    ms = body["max_stake_eur"]
                    if isinstance(ms, bool) or not isinstance(ms, int):
                        return 400, {"error": "invalid_field"}
                    if ms < 2 or ms > self.hard_max_stake_eur:
                        return 422, {"error": "cap_exceeded"}

                if "allow_unverified_pilot" in body and not isinstance(body["allow_unverified_pilot"], bool):
                    return 400, {"error": "invalid_field"}

                if "auto_keepalive_enabled" in body and not isinstance(body["auto_keepalive_enabled"], bool):
                    return 400, {"error": "invalid_field"}

                if "auto_relogin_enabled" in body and not isinstance(body["auto_relogin_enabled"], bool):
                    return 400, {"error": "invalid_field"}

                if "active_hours_enabled" in body and not isinstance(body["active_hours_enabled"], bool):
                    return 400, {"error": "invalid_field"}

                if "keepalive_interval_sec" in body:
                    ki = body["keepalive_interval_sec"]
                    if isinstance(ki, bool) or not isinstance(ki, int):
                        return 400, {"error": "invalid_field"}
                    if ki < 300 or ki > 3600:
                        return 422, {"error": "invalid_field"}

                if req_mode is not None and req_mode not in ("off", "dry_run", "live"):
                    return 400, {"error": "invalid_field"}

                want_live = req_live is True or req_mode == "live"
                if want_live:
                    _, blockers, _ = self._compute_mode_and_blockers()
                    if self.halted:
                        return 409, {"error": "pilot_halted", "blockers": blockers}
                    if not self.master_env_live_allowed:
                        return 422, {"error": "live_locked_by_env", "blockers": blockers}
                    if blockers:
                        return 422, {"error": "precondition_failed", "blockers": blockers}

                if req_ack is True:
                    self.halted = False
                    self.halted_code = None
                    self.halted_reason = None
                    self.halted_at = None
                    self.halted_attempt_id = None
                    self.live_enabled = False
                    self.dry_run = False
                if "max_stake_eur" in body:
                    self.max_stake_eur = int(body["max_stake_eur"])
                if "allow_unverified_pilot" in body:
                    self.allow_unverified_pilot = bool(body["allow_unverified_pilot"])
                if "auto_keepalive_enabled" in body:
                    self.auto_keepalive_enabled = bool(body["auto_keepalive_enabled"])
                if "auto_relogin_enabled" in body:
                    self.auto_relogin_enabled = bool(body["auto_relogin_enabled"])
                if "active_hours_enabled" in body:
                    self.active_hours_enabled = bool(body["active_hours_enabled"])
                if "keepalive_interval_sec" in body:
                    self.keepalive_interval_sec = int(body["keepalive_interval_sec"])
                if want_live:
                    self.live_enabled = True
                    self.dry_run = False
                elif req_mode == "dry_run" or req_dry is True:
                    self.live_enabled = False
                    self.dry_run = True
                elif req_mode == "off" or req_live is False:
                    self.live_enabled = False
                    if req_mode == "off":
                        self.dry_run = False

                return 200, {"ok": True, "status": self._status_view_locked()}

            if path == "/api/pilot/sessions/keepalive":
                if any(self.sessions[bk]["vnc"]["active"] for bk in CANONICAL_SESSION_BOOKS):
                    return 409, {"error": "vnc_session_active"}
                if self.active_attempt_id is not None:
                    return 409, {"error": "execution_in_progress"}
                req_bk = body.get("bookmaker")
                if req_bk is not None and req_bk not in CANONICAL_PILOT_BOOKS:
                    return 400, {"error": "invalid_bookmaker", "allowed": list(CANONICAL_PILOT_BOOKS)}
                targets = (req_bk,) if req_bk else CANONICAL_PILOT_BOOKS
                now_sec = int(time.time())
                now_iso = _iso_utc(now_sec)
                results: dict[str, dict[str, Any]] = {}
                for bk in targets:
                    sess = self.sessions[bk]
                    if bk == "NikeSK" and not sess["logged_in"] and self.auto_relogin_enabled:
                        if self.keepalive_mode == "manual_vnc":
                            sess.update(
                                self._make_session(
                                    bk,
                                    "needs_attention",
                                    balance_minor=None,
                                    last_checked_at=now_iso,
                                    last_login_at=sess.get("last_login_at"),
                                    needs_attention=True,
                                    attention_reason="challenge_2fa",
                                    last_keepalive_at=now_sec,
                                    keepalive_status="relogin_failed",
                                    keepalive_reason="challenge_2fa",
                                    auto_relogin_status="manual_vnc_required",
                                    auto_relogin_reason="challenge_2fa",
                                    auto_relogin_attempted_at=now_sec,
                                    auto_relogin_cooldown_until=now_sec + self.relogin_cooldown_sec,
                                    auto_relogin_cooldown_remaining_sec=self.relogin_cooldown_sec,
                                    manual_vnc_required=True,
                                )
                            )
                            results[bk] = {
                                "bookmaker": bk,
                                "outcome": "relogin_failed",
                                "logged_in": False,
                                "relogin_attempted": True,
                                "manual_vnc_required": True,
                                "detail": "challenge_2fa",
                            }
                        else:
                            sess.update(
                                self._make_session(
                                    bk,
                                    "logged_in",
                                    balance_minor=31250,
                                    last_checked_at=now_iso,
                                    last_login_at=now_iso,
                                    last_keepalive_at=now_sec,
                                    keepalive_status="relogin_ok",
                                    auto_relogin_status="ok",
                                    auto_relogin_reason="ok",
                                    auto_relogin_attempted_at=now_sec,
                                    manual_vnc_required=False,
                                )
                            )
                            results[bk] = {
                                "bookmaker": bk,
                                "outcome": "relogin_ok",
                                "logged_in": True,
                                "relogin_attempted": True,
                                "manual_vnc_required": False,
                                "detail": "ok",
                            }
                    elif sess["logged_in"]:
                        sess["last_checked_at"] = now_iso
                        sess["session_stale"] = False
                        sess["last_keepalive_at"] = now_sec
                        sess["keepalive_status"] = "ok"
                        sess["manual_vnc_required"] = False
                        results[bk] = {
                            "bookmaker": bk,
                            "outcome": "ok",
                            "logged_in": True,
                            "relogin_attempted": False,
                            "manual_vnc_required": False,
                            "detail": "ok",
                        }
                    else:
                        sess["last_checked_at"] = now_iso
                        sess["last_keepalive_at"] = now_sec
                        sess["keepalive_status"] = "logged_out"
                        results[bk] = {
                            "bookmaker": bk,
                            "outcome": "logged_out",
                            "logged_in": False,
                            "relogin_attempted": False,
                            "manual_vnc_required": bool(sess.get("manual_vnc_required")),
                            "detail": "logged_out",
                        }
                return 200, {
                    "ok": True,
                    "action": "keepalive",
                    "results": results,
                    "status": self._status_view_locked(),
                }

            m_sess = re.fullmatch(r"/api/pilot/session/([^/]+)/([^/]+)", path)
            if m_sess:
                bookmaker, action = m_sess.group(1), m_sess.group(2)
                if bookmaker not in CANONICAL_SESSION_BOOKS:
                    return 400, {
                        "error": "invalid_bookmaker",
                        "allowed": list(CANONICAL_SESSION_BOOKS),
                    }
                if action not in ("login-start", "login-stop", "check", "logout"):
                    return 404, {"error": "not_found"}

                sess = self.sessions[bookmaker]
                now_iso = _iso_utc()

                if action == "login-start":
                    # Akékoľvek VNC (aj mimopilotné) je konflikt so živým pilotom -> fail closed.
                    self.live_enabled = False
                    vnc = {
                        "active": True,
                        "bind": "127.0.0.1:5999",
                        "port": 5999,
                        "vnc_url": "vnc://127.0.0.1:5999",
                        "ssh_tunnel_cmd": "ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2",
                        "started_at": now_iso,
                        "idle_timeout_sec": 300,
                    }
                    sess["status"] = "login_in_progress"
                    sess["status_label_sk"] = SESSION_STATUS_LABELS_SK["login_in_progress"]
                    sess["login_active"] = True
                    sess["vnc"] = vnc
                    return 200, {
                        "ok": True,
                        "bookmaker": bookmaker,
                        "action": "login-start",
                        "vnc": deepcopy(vnc),
                        "session": deepcopy(sess),
                        "status": self._status_view_locked(),
                    }

                if action == "login-stop":
                    sess["login_active"] = False
                    sess["vnc"] = {
                        "active": False,
                        "bind": None,
                        "port": None,
                        "vnc_url": None,
                        "ssh_tunnel_cmd": None,
                        "started_at": None,
                        "idle_timeout_sec": 300,
                    }
                    if sess["status"] == "login_in_progress":
                        next_st = "logged_in" if sess["logged_in"] else "logged_out"
                        sess["status"] = next_st
                        sess["status_label_sk"] = SESSION_STATUS_LABELS_SK[next_st]
                    return 200, {
                        "ok": True,
                        "bookmaker": bookmaker,
                        "action": "login-stop",
                        "stopped": True,
                        "session": deepcopy(sess),
                        "status": self._status_view_locked(),
                    }

                if action == "check":
                    if sess["vnc"]["active"]:
                        return 409, {"error": "vnc_session_active"}
                    bal_minor = {"FortunaSK": 48500, "NikeSK": 31250}.get(bookmaker)
                    sess.update(
                        self._make_session(
                            bookmaker,
                            "logged_in",
                            balance_minor=bal_minor,
                            last_checked_at=now_iso,
                            last_login_at=sess.get("last_login_at") or now_iso,
                        )
                    )
                    return 200, {
                        "ok": True,
                        "bookmaker": bookmaker,
                        "action": "check",
                        "checked_at": now_iso,
                        "session": deepcopy(sess),
                        "status": self._status_view_locked(),
                    }

                if action == "logout":
                    if bookmaker in CANONICAL_PILOT_BOOKS:
                        self.live_enabled = False
                    sess.update(
                        self._make_session(
                            bookmaker,
                            "logged_out",
                            balance_minor=None,
                            last_checked_at=now_iso,
                            last_login_at=None,
                        )
                    )
                    return 200, {
                        "ok": True,
                        "bookmaker": bookmaker,
                        "action": "logout",
                        "cookies_wiped": True,
                        "pilot_disabled": bookmaker not in CANONICAL_PILOT_BOOKS or not self.live_enabled,
                        "session": deepcopy(sess),
                        "status": self._status_view_locked(),
                    }

        return 404, {"error": "not_found"}


class _PilotRouteRegistry(RouteRegistry):
    """RouteRegistry subclass adding `/api/pilot/*` dynamic dispatch to the upstream Inspector."""

    def __init__(self, pilot: MockPilotUpstream) -> None:
        super().__init__()
        self._pilot = pilot

    def get_handler(self, path: str, *, raw_query: str = ""):
        fn = super().get_handler(path, raw_query=raw_query)
        if fn is not None:
            return fn
        if path.startswith("/api/pilot/"):
            return lambda q, h, p=path: self._pilot.handle_get(p, q, h)
        return None

    def post_handler(self, path: str, *, raw_query: str = ""):
        entry = super().post_handler(path, raw_query=raw_query)
        if entry is not None:
            return entry
        if path.startswith("/api/pilot/"):
            return (
                lambda body, q, h, p=path: self._pilot.handle_post(p, body, q, h),
                False,
                8192,
                None,
            )
        return None


class Pilot18796E2EStack(Preview18796E2EStack):
    """Full `:18796` preview stack backed by real BetTracker v2 + mock `/api/pilot/*` upstream."""

    def _start_upstream_inspector(self) -> None:
        enabled = {bk: BookmakerInfo(bk.lower(), bk, bk, "") for bk in ALL_SEVEN_BOOKS}
        self.hub = hub_mod.Hub(
            [], enabled, clock=time.time, history_dir=str(self.root / "hub_history")
        )
        last_err = None
        for _ in range(5):
            port = _free_port()
            netloc = f"127.0.0.1:{port}"
            origin = f"http://{netloc}"
            self.pilot = MockPilotUpstream(netloc, origin, self.bt_auth_path)
            routes = _PilotRouteRegistry(self.pilot)
            routes.add_get("/api/collection", lambda _q, _h: bt_guard())
            register_bettracker_routes(routes, self.coordinator, origin, self.bt_auth_path)
            try:
                self.upstream_server = make_inspector_server(
                    self.hub,
                    self.arb,
                    "127.0.0.1",
                    port,
                    routes=routes,
                    operator_origin=origin,
                    bettracker_enabled=True,
                )
                self.upstream_port = port
                self.upstream_origin = origin
                _silence_peer_reset(self.upstream_server)
                break
            except OSError as exc:
                last_err = exc
        else:
            raise RuntimeError(f"Could not bind upstream Inspector+Pilot server: {last_err}")

        self._prev_guest_origin = bettracker_http._GUEST_ORIGIN
        bettracker_http._GUEST_ORIGIN = self.upstream_origin
        self._upstream_thread = threading.Thread(
            target=self.upstream_server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._upstream_thread.start()


class Preview18796PilotE2ETest(unittest.TestCase):
    """Headless Chromium E2E tests for AG-UI-SESSIONS (Micro-Pilot, VNC Sessions & Forensic Viewer)."""

    SHOT_DIR = os.environ.get("PILOT_E2E_SHOTS", "")
    BRAIN_SHOT_DIR = os.environ.get("PILOT_E2E_BRAIN_SHOTS", "")

    @classmethod
    def setUpClass(cls) -> None:
        cls.stack = Pilot18796E2EStack()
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
            cls.stack.close()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls._browser.close()
        finally:
            cls._pw.stop()
            cls.stack.close()

    def _new_guarded_page(self, viewport_name: str, *, track_blobs: bool = False):
        target_origin = self.stack.preview_origin
        vp = VIEWPORTS[viewport_name]
        ctx = self._browser.new_context(
            viewport=vp,
            service_workers="block",
            timezone_id="Europe/Bratislava",
        )
        self.addCleanup(ctx.close)

        if track_blobs:
            ctx.add_init_script(
                """
                (() => {
                  const created = [];
                  const revoked = [];
                  const origCreate = URL.createObjectURL.bind(URL);
                  const origRevoke = URL.revokeObjectURL.bind(URL);
                  URL.createObjectURL = (blob) => {
                    const u = origCreate(blob);
                    created.push(u);
                    return u;
                  };
                  URL.revokeObjectURL = (u) => {
                    revoked.push(u);
                    return origRevoke(u);
                  };
                  window.__pilotBlobSpy = { created, revoked };
                })();
                """
            )

        external_requests: list[str] = []
        console_errors: list[str] = []
        page_errors: list[str] = []
        bad_responses: list[tuple[int, str]] = []
        requests_log: list[tuple[str, str]] = []

        def guard(route):
            req = route.request
            parsed = urlparse(req.url)
            if req.url.startswith("blob:") or req.url.startswith("data:"):
                route.continue_()
                return
            if req.url.startswith(target_origin + "/") or req.url == target_origin:
                if self.stack.bt_key in req.url:
                    external_requests.append(f"KEY_IN_URL:{req.url}")
                    route.abort()
                    return
                requests_log.append(
                    (req.method, parsed.path + (f"?{parsed.query}" if parsed.query else ""))
                )
                route.continue_()
            else:
                external_requests.append(f"{req.method} {req.url}")
                route.abort()

        ctx.route("**/*", guard)
        page = ctx.new_page()
        page.set_default_timeout(10_000)
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        page.on(
            "response",
            lambda resp: bad_responses.append((resp.status, resp.url)) if resp.status >= 400 else None,
        )
        return SimpleNamespace(
            page=page,
            external=external_requests,
            console_errors=console_errors,
            page_errors=page_errors,
            bad_responses=bad_responses,
            requests=requests_log,
        )

    def _assert_clean_telemetry(self, rec) -> None:
        self.assertEqual(rec.external, [], f"Blocked external requests: {rec.external}")
        self.assertEqual(rec.console_errors, [], f"Console errors: {rec.console_errors}")
        self.assertEqual(rec.page_errors, [], f"Uncaught pageerrors: {rec.page_errors}")
        self.assertEqual(rec.bad_responses, [], f"Unexpected 4xx/5xx responses: {rec.bad_responses}")

    def _assert_no_horizontal_overflow(self, page, label: str) -> None:
        dims = page.evaluate(
            "() => ({ sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth, iw: window.innerWidth })"
        )
        self.assertLessEqual(
            dims["sw"],
            dims["cw"],
            f"Horizontal overflow on {label}: scrollWidth={dims['sw']} > clientWidth={dims['cw']} (innerWidth={dims['iw']})",
        )

    def _unlock_bettracker(self, page) -> None:
        page.goto(f"{self.stack.preview_origin}/static/preview.html#tracker", wait_until="networkidle")
        expect(page.locator('[data-bt-state="locked"]')).to_be_visible()
        page.locator("#p-bt-key-input").fill(self.stack.bt_key)
        page.locator('.p-bt-unlock-form button[type="submit"]').click()
        expect(page.locator('[data-bt-state="unlocked"]')).to_be_visible()
        expect(page.locator("#p-bt-pilot-section")).to_be_visible()

    def _save_shot(
        self,
        page,
        filename: str,
        *,
        brain_name: str | None = None,
        full_page: bool = True,
        scroll_selector: str | None = None,
        wait_modal_settled: bool = False,
    ) -> None:
        if scroll_selector:
            page.locator(scroll_selector).scroll_into_view_if_needed()
        if wait_modal_settled:
            page.wait_for_function(
                """() => {
                  const modals = Array.from(document.querySelectorAll('.p-pl-modal'));
                  return modals.every((m) => getComputedStyle(m).opacity === '1');
                }"""
            )
        if self.SHOT_DIR:
            out = Path(self.SHOT_DIR)
            out.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(out / filename), full_page=full_page)
        if brain_name and self.BRAIN_SHOT_DIR:
            bout = Path(self.BRAIN_SHOT_DIR)
            bout.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(bout / brain_name), full_page=False)

    # ------------------------------------------------------------------ 1. CSP & Proxy Security
    def test_01_csp_headers_meta_probe_and_proxy_security(self) -> None:
        self.stack.pilot.reset()
        origin = self.stack.preview_origin
        auth = f"Bearer {self.stack.bt_key}"

        def req(method: str, path: str, body: bytes | None = None, headers: dict | None = None):
            conn = http.client.HTTPConnection("127.0.0.1", self.stack.preview_port, timeout=5)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                res = conn.getresponse()
                return res.status, {k.lower(): v for k, v in res.getheaders()}, res.read()
            finally:
                conn.close()

        for doc_path in ("/", "/index.html", "/static/preview.html"):
            st, hdrs, _ = req("GET", doc_path)
            self.assertEqual(st, 200, doc_path)
            self.assertEqual(hdrs.get("x-frame-options"), "DENY")
            csp = hdrs.get("content-security-policy", "")
            self.assertIn("frame-ancestors 'none'", csp)
            self.assertIn("img-src 'self' data: blob:", csp)
            self.assertIn("script-src 'self'", csp)
            self.assertIn("connect-src 'self'", csp)

        st, _, raw = req("GET", "/api/app/meta")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["pilot_available"])

        # [P1-4] Uniform 403 {"error":"forbidden"} BEFORE parse (0 upstream hits) on ALL unauthenticated probes:
        # missing auth, traversal, empty query values, invalid bookmaker, malformed JSON, oversized (>8192 B) body
        self.stack.pilot.clear_calls()
        unauth_probes = (
            ("GET", "/api/pilot/status", None, {}),
            ("GET", "/api/pilot/audits?status=", None, {}),
            ("GET", "/api/pilot/audits/att_20261216_121000_fn01/screenshot/..%2f..%2fsecret.png", None, {}),
            ("POST", "/api/pilot/session/fortuna/login-start", b"{}", {"Origin": origin}),
            ("POST", "/api/pilot/sessions/keepalive", b"{}", {"Origin": origin}),
            ("POST", "/api/pilot/sessions/keepalive?bad=1", b"{bad-json", {"Origin": origin}),
            ("POST", "/api/pilot/config", b"{bad-json", {"Origin": origin}),
            ("POST", "/api/pilot/config", b'{"x":"' + (b"a" * 9000) + b'"}', {"Origin": origin}),
        )
        for method, path, body, hdrs_in in unauth_probes:
            st, hdrs, raw = req(method, path, body, hdrs_in)
            self.assertEqual(st, 403, (method, path, raw))
            self.assertEqual(json.loads(raw), {"error": "forbidden"}, (method, path, raw))
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
            self.assertFalse(any(k.startswith("access-control-") for k in hdrs))
        self.assertEqual(
            self.stack.pilot.snapshot_calls(),
            [],
            f"Unauthenticated /api/pilot/* probes must NEVER reach upstream: {self.stack.pilot.snapshot_calls()}",
        )

        # Authenticated invalid bookmaker slug -> upstream 400 invalid_bookmaker
        st, _, raw = req(
            "POST",
            "/api/pilot/session/fortuna/login-start",
            b"{}",
            {"Origin": origin, "Authorization": auth},
        )
        self.assertEqual(st, 400)
        self.assertEqual(json.loads(raw), {"error": "invalid_bookmaker", "allowed": ["FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"]})

        # Authenticated manual keep-alive passthrough
        st, hdrs, raw = req(
            "POST",
            "/api/pilot/sessions/keepalive",
            b"{}",
            {"Origin": origin, "Authorization": auth},
        )
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        ka_body = json.loads(raw)
        self.assertTrue(ka_body["ok"])
        self.assertEqual(ka_body["action"], "keepalive")
        self.assertEqual(sorted(ka_body["results"].keys()), ["FortunaSK", "NikeSK"])

        # Authenticated empty query value -> local 400 invalid_request (P2)
        st, _, raw = req("GET", "/api/pilot/audits?status=", headers={"Authorization": auth})
        self.assertEqual(st, 400)
        self.assertEqual(json.loads(raw), {"error": "invalid_request"})

        # Authenticated raw binary PNG passthrough + path traversal block
        shot_url = "/api/pilot/audits/att_20261216_121000_fn01/screenshot/0001_click_selection_marked.png"
        st, hdrs, raw = req("GET", shot_url, headers={"Authorization": auth})
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("content-type"), "image/png")
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))

        st, _, _ = req(
            "GET",
            "/api/pilot/audits/att_20261216_121000_fn01/screenshot/..%2f..%2fsecret.png",
            headers={"Authorization": auth},
        )
        self.assertEqual(st, 400)

    # ------------------------------------------------------------------ 2. Locked Gate, Sessions, Metrics, Unverified
    def test_02_locked_gate_unlocked_sessions_metrics_and_unverified_toggle(self) -> None:
        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                self.stack.pilot.reset(
                    fortuna_status="logged_in",
                    nike_status="logged_out",
                    today_count=1,
                    max_stake_eur=15,
                    allow_unverified_pilot=False,
                )
                rec = self._new_guarded_page(vp)
                page = rec.page
                page.goto(f"{self.stack.preview_origin}/static/preview.html#tracker", wait_until="networkidle")

                # 4 tabs intact, zero operator-tab leakage
                nav_texts = [t.strip() for t in page.locator("nav a").all_inner_texts()]
                self.assertEqual(nav_texts, ["Arbitráže", "Archív", "Kalkulačka", "BetTracker"])
                locked_html = page.content()
                for forbidden in ("Kvalita zberu", "Prevádzka", "Identita", "Revízia"):
                    self.assertNotIn(forbidden, locked_html)

                # Locked BetTracker MUST completely hide pilot & session controls and fire 0 /api/pilot/* calls
                expect(page.locator('[data-bt-state="locked"]')).to_be_visible()
                expect(page.locator("#p-bt-pilot-section")).to_have_count(0)
                expect(page.locator('[data-pilot-action="emergency-stop"]')).to_have_count(0)
                self.assertNotIn("485,00 €", locked_html)
                self.assertNotIn("FT-992841", locked_html)
                self.assertFalse(
                    any(p.startswith("/api/pilot/") for _, p in rec.requests),
                    f"Must fire zero /api/pilot/* requests while locked: {rec.requests}",
                )
                self._assert_no_horizontal_overflow(page, f"pilot-locked-{vp}")

                # Unlock BetTracker -> pilot section mounts cleanly
                page.locator("#p-bt-key-input").fill(self.stack.bt_key)
                page.locator('.p-bt-unlock-form button[type="submit"]').click()
                expect(page.locator('[data-bt-state="unlocked"]')).to_be_visible()

                pilot_sec = page.locator("#p-bt-pilot-section")
                expect(pilot_sec).to_be_visible()
                expect(pilot_sec).to_have_attribute("data-pilot-mode", "off")
                expect(pilot_sec.locator(".p-pl-mode-badge")).to_contain_text("VYPNUTÝ")
                expect(pilot_sec.locator('input[type="password"]')).to_have_count(0)
                expect(page.locator('[data-pilot-action="emergency-stop-compact"]')).to_have_count(0)

                # FortunaSK logged_in + NikeSK logged_out cards (dots, labels, timestamps, balances)
                fn_card = pilot_sec.locator('[data-pilot-session="FortunaSK"]')
                expect(fn_card).to_have_attribute("data-session-status", "logged_in")
                expect(fn_card.locator(".dot.ok")).to_be_visible()
                expect(fn_card.locator("[data-session-label]")).to_contain_text("Prihlásený")
                expect(fn_card.locator("[data-session-checked]")).not_to_have_text("–")
                expect(fn_card.locator("[data-session-balance]")).to_have_text("485,00 €")

                nk_card = pilot_sec.locator('[data-pilot-session="NikeSK"]')
                expect(nk_card).to_have_attribute("data-session-status", "logged_out")
                expect(nk_card.locator(".dot.bad")).to_be_visible()
                expect(nk_card.locator("[data-session-label]")).to_contain_text("Odhlásený")
                expect(nk_card.locator("[data-session-checked]")).not_to_have_text("–")
                expect(nk_card.locator("[data-session-balance]")).to_have_text("–")

                # Live toggle disabled when NikeSK logged out + clear gate hint
                live_sw = pilot_sec.locator("#p-pl-live-switch")
                expect(live_sw).to_be_disabled()
                expect(live_sw).to_have_attribute("aria-checked", "false")
                expect(pilot_sec.locator("#p-pl-gate-hint")).to_contain_text("NikeSK")

                # Metrics pills
                expect(pilot_sec.locator('[data-pilot-metric="daily"]')).to_have_text("Dnes: 1 / 3 arbitráží")
                expect(pilot_sec.locator('[data-pilot-metric="max-stake"]')).to_have_text("Max vklad: 15 €")

                # Capture pristine unlocked pilot section before mutating checkbox
                self._assert_no_horizontal_overflow(page, f"pilot-unlocked-{vp}")
                if vp == "desktop":
                    self._save_shot(
                        page,
                        "desktop-pilot-unlocked.png",
                        brain_name="after-desktop-pilot-unlocked.png",
                        scroll_selector="#p-bt-pilot-section",
                    )
                else:
                    self._save_shot(page, "mobile-pilot-unlocked.png")

                # Unverified toggle + INCOMPATIBLE tooltip
                tip_btn = pilot_sec.locator(".p-pl-tip-btn")
                tip_note = pilot_sec.locator("#p-pl-unverified-tip")
                expect(tip_note).to_be_hidden()
                tip_btn.click()
                expect(tip_note).to_be_visible()
                expect(tip_note).to_contain_text("INCOMPATIBLE")
                tip_btn.click()
                expect(tip_note).to_be_hidden()

                unv_chk = pilot_sec.locator("#p-pl-allow-unverified")
                expect(unv_chk).not_to_be_checked()
                unv_chk.check()
                expect(unv_chk).to_be_checked()
                cfg_posts = [c for c in self.stack.pilot.snapshot_calls() if c["method"] == "POST" and c["path"] == "/api/pilot/config"]
                self.assertEqual(cfg_posts[-1]["body"], {"allow_unverified_pilot": True})
                unv_chk.uncheck()
                expect(unv_chk).not_to_be_checked()
                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 3. VNC Login, Live Confirm, 1-Click E-STOP, Halt Ack, Logout
    def test_03_vnc_login_live_confirm_emergency_stop_halt_ack_and_logout(self) -> None:
        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                self.stack.pilot.reset(fortuna_status="logged_in", nike_status="logged_out")
                rec = self._new_guarded_page(vp)
                page = rec.page
                self._unlock_bettracker(page)

                pilot_sec = page.locator("#p-bt-pilot-section")
                nk_card = pilot_sec.locator('[data-pilot-session="NikeSK"]')
                fn_card = pilot_sec.locator('[data-pilot-session="FortunaSK"]')
                live_sw = pilot_sec.locator("#p-pl-live-switch")
                expect(live_sw).to_be_disabled()

                # 1) Click Prihlásiť on NikeSK -> VNC panel with clickable/copyable vnc://127.0.0.1:5999 + 0 password inputs
                self.stack.pilot.clear_calls()
                nk_card.get_by_role("button", name="Prihlásiť", exact=True).click()
                vnc_panel = nk_card.locator('[data-pilot-vnc="NikeSK"]')
                expect(vnc_panel).to_be_visible()
                expect(vnc_panel.locator(".p-pl-vnc-steps li")).to_have_count(3)
                vnc_link = vnc_panel.locator('a[data-pilot-vnc-link="NikeSK"]')
                expect(vnc_link).to_have_attribute("href", "vnc://127.0.0.1:5999")
                expect(vnc_link).to_have_text("vnc://127.0.0.1:5999")
                expect(vnc_panel).to_contain_text("BetTracker-VNC.command")
                expect(vnc_panel.locator(".p-pl-ssh-cmd")).to_contain_text("ssh -N -L 127.0.0.1:5999:127.0.0.1:5999 proxmox2")
                expect(pilot_sec.locator('input[type="password"]')).to_have_count(0)
                expect(live_sw).to_be_disabled()

                # Capture VNC panel screenshot cleanly, then verify Kopírovať button feedback
                self._assert_no_horizontal_overflow(page, f"pilot-vnc-{vp}")
                if vp == "desktop":
                    self._save_shot(
                        page,
                        "desktop-pilot-vnc.png",
                        brain_name="after-desktop-pilot-vnc.png",
                        scroll_selector='[data-pilot-vnc="NikeSK"]',
                    )
                else:
                    self._save_shot(page, "mobile-pilot-vnc.png")

                vnc_panel.locator("summary").click()
                vnc_panel.get_by_role("button", name="Kopírovať", exact=True).click()
                expect(vnc_panel.get_by_role("button", name="Skopírované")).to_be_visible()

                # 2) Hotovo / Skontrolovať -> strictly sequential POST login-stop THEN POST check
                self.stack.pilot.clear_calls()
                vnc_panel.get_by_role("button", name="Hotovo / Skontrolovať", exact=True).click()
                expect(vnc_panel).to_have_count(0)
                expect(nk_card).to_have_attribute("data-session-status", "logged_in")
                expect(nk_card.locator("[data-session-label]")).to_contain_text("Prihlásený")
                expect(nk_card.locator("[data-session-balance]")).to_have_text("312,50 €")
                expect(live_sw).to_be_enabled()

                post_paths = [c["path"] for c in self.stack.pilot.snapshot_calls() if c["method"] == "POST"]
                self.assertEqual(
                    post_paths[:2],
                    ["/api/pilot/session/NikeSK/login-stop", "/api/pilot/session/NikeSK/check"],
                    f"Expected 2-step login-stop -> check order, got: {post_paths}",
                )

                # 3) OFF -> ON opens confirmation dialog with exact limits summary BEFORE calling /api/pilot/config
                self.stack.pilot.clear_calls()
                live_sw.click()
                confirm_live = page.locator('[data-pilot-modal="confirm-live"]')
                expect(confirm_live).to_be_visible()
                expect(confirm_live.locator(".p-pl-confirm-summary")).to_have_text(
                    "FortunaSK × NikeSK · max 15 € · max 3/deň · okamžitý STOP pri chybe"
                )
                self.assertEqual(
                    [c for c in self.stack.pilot.snapshot_calls() if c["path"] == "/api/pilot/config"],
                    [],
                    "Opening confirmation modal must NOT post /api/pilot/config prematurely",
                )
                self._assert_no_horizontal_overflow(page, f"pilot-confirm-live-{vp}")
                if vp == "desktop":
                    self._save_shot(
                        page,
                        "desktop-pilot-confirm-live.png",
                        brain_name="after-desktop-pilot-confirm-live.png",
                        full_page=False,
                        wait_modal_settled=True,
                    )
                else:
                    self._save_shot(
                        page,
                        "mobile-pilot-confirm-live.png",
                        full_page=False,
                        wait_modal_settled=True,
                    )

                # ESC cancels cleanly without activating
                page.keyboard.press("Escape")
                expect(confirm_live).to_have_count(0)
                expect(live_sw).to_have_attribute("aria-checked", "false")

                # Re-open and confirm live activation
                live_sw.click()
                expect(confirm_live).to_be_visible()
                confirm_live.get_by_role("button", name="Aktivovať živý pilot (ON)").click()
                expect(confirm_live).to_have_count(0)
                expect(pilot_sec).to_have_attribute("data-pilot-mode", "live")
                expect(pilot_sec.locator(".p-pl-mode-badge")).to_contain_text("AKTÍVNY")
                expect(live_sw).to_have_attribute("aria-checked", "true")
                expect(live_sw).to_contain_text("ON")

                # Compact header NÚDZOVÝ STOP pill visible even on Bankroll sub-tab
                compact_estop = page.locator('[data-pilot-action="emergency-stop-compact"]')
                expect(compact_estop).to_be_visible()
                if vp == "desktop":
                    self._save_shot(page, "desktop-pilot-live.png", scroll_selector="#p-bt-pilot-section")
                page.locator('a[data-bt-view="bt-bankroll"]').click()
                expect(compact_estop).to_be_visible()
                page.locator('a[data-bt-view="tracker"]').click()
                expect(pilot_sec).to_be_visible()

                # 4) 1-click red NÚDZOVÝ STOP -> ZERO confirmation modal, immediate POST /api/pilot/emergency-stop
                self.stack.pilot.clear_calls()
                pilot_sec.locator('[data-pilot-action="emergency-stop"]').click()
                expect(page.locator("[data-pilot-modal]")).to_have_count(0)
                expect(pilot_sec).to_have_attribute("data-pilot-mode", "halted")
                expect(pilot_sec.locator(".p-pl-mode-badge")).to_contain_text("ZASTAVENÝ CHYBOU")
                expect(pilot_sec.locator('[data-pilot-halt-banner="true"]')).to_be_visible()
                expect(compact_estop).to_have_count(0)
                expect(live_sw).to_be_disabled()
                expect(pilot_sec.locator("#p-pl-gate-hint")).to_contain_text("potvrď zastavenie")

                estop_posts = [
                    c for c in self.stack.pilot.snapshot_calls()
                    if c["method"] == "POST" and c["path"] == "/api/pilot/emergency-stop"
                ]
                self.assertEqual(len(estop_posts), 1)
                self._assert_no_horizontal_overflow(page, f"pilot-halted-{vp}")
                if vp == "desktop":
                    self._save_shot(page, "desktop-pilot-halted.png", scroll_selector="#p-bt-pilot-section")

                # 5) Acknowledge circuit-breaker halt -> standalone {acknowledge_halt: true} -> OFF
                self.stack.pilot.clear_calls()
                pilot_sec.locator('[data-pilot-halt-banner="true"]').get_by_role("button", name="Potvrdiť zastavenie").click()
                expect(pilot_sec.locator('[data-pilot-halt-banner="true"]')).to_have_count(0)
                expect(pilot_sec).to_have_attribute("data-pilot-mode", "off")
                expect(pilot_sec.locator(".p-pl-mode-badge")).to_contain_text("VYPNUTÝ")
                expect(live_sw).to_be_enabled()
                ack_posts = [
                    c for c in self.stack.pilot.snapshot_calls()
                    if c["method"] == "POST" and c["path"] == "/api/pilot/config"
                ]
                self.assertEqual(len(ack_posts), 1)
                self.assertEqual(ack_posts[0]["body"], {"acknowledge_halt": True})

                # 6) Odhlásiť on FortunaSK -> confirmation modal -> POST /api/pilot/session/FortunaSK/logout
                self.stack.pilot.clear_calls()
                fn_card.get_by_role("button", name="Odhlásiť", exact=True).click()
                confirm_logout = page.locator('[data-pilot-modal="confirm-logout"]')
                expect(confirm_logout).to_be_visible()
                self.assertEqual(
                    [c for c in self.stack.pilot.snapshot_calls() if c["path"].endswith("/logout")],
                    [],
                    "Opening logout confirmation modal must NOT post /logout prematurely",
                )
                confirm_logout.get_by_role("button", name="Odhlásiť FortunaSK", exact=True).click()
                expect(confirm_logout).to_have_count(0)
                expect(fn_card).to_have_attribute("data-session-status", "logged_out")
                expect(fn_card.locator("[data-session-label]")).to_contain_text("Odhlásený")
                expect(fn_card.locator("[data-session-balance]")).to_have_text("–")
                expect(live_sw).to_be_disabled()
                logout_posts = [
                    c for c in self.stack.pilot.snapshot_calls()
                    if c["method"] == "POST" and c["path"] == "/api/pilot/session/FortunaSK/logout"
                ]
                self.assertEqual(len(logout_posts), 1)

                self._assert_no_horizontal_overflow(page, f"pilot-after-logout-{vp}")
                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 4. Forensic Viewer, Authenticated PNGs, Lightbox, Blob Revocation & Re-Lock Wipe
    def test_04_forensic_viewer_timeline_png_lightbox_and_relock_wipe(self) -> None:
        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                self.stack.pilot.reset(fortuna_status="logged_in", nike_status="logged_in")
                rec = self._new_guarded_page(vp, track_blobs=True)
                page = rec.page
                self._unlock_bettracker(page)

                pilot_sec = page.locator("#p-bt-pilot-section")
                audits_box = pilot_sec.locator('[data-pilot-audits="true"]')
                expect(audits_box).to_be_visible()
                expect(audits_box).to_contain_text("História pokusov & klikov")

                row1 = audits_box.locator('button[data-pilot-audit-id="att_20261216_121000_fn01"]')
                row2 = audits_box.locator('button[data-pilot-audit-id="att_20261216_114500_fn02"]')
                row3 = audits_box.locator('button[data-pilot-audit-id="att_20261216_113000_fn03"]')
                row4 = audits_box.locator('button[data-pilot-audit-id="att_20261216_111500_fn04"]')
                expect(row1).to_be_visible()
                expect(row1).to_contain_text("Slovan Bratislava – Spartak Trnava")
                expect(row1.locator(".pill.ok", has_text="Zaistené")).to_be_visible()
                expect(row1).to_contain_text("L1: FT-992841")
                expect(row1).to_contain_text("L2: NK-774120")

                expect(row2).to_be_visible()
                expect(row2).to_contain_text("HC Košice – HK Nitra")
                expect(row2.locator(".pill.info", has_text="Dry-run dokončený")).to_be_visible()
                expect(row2).to_contain_text("L1: DRY-FT-01")

                expect(row3).to_be_visible()
                expect(row3.locator(".pill.warn", has_text="Storno potvrdené")).to_be_visible()

                # [P1-3] MANUAL_INTERVENTION_REQUIRED renders urgent red "bad" pill!
                expect(row4).to_be_visible()
                expect(row4.locator(".pill.bad", has_text="Vyžaduje ručný zásah")).to_be_visible()

                # Open forensic drawer for attempt 1
                row1.click()
                drawer = page.locator('[data-pilot-modal="audit-detail"]')
                expect(drawer).to_be_visible()
                expect(drawer).to_contain_text("FT-992841")
                expect(drawer).to_contain_text("NK-774120")

                steps = drawer.locator('[data-pilot-timeline="true"] article[data-step-seq]')
                expect(steps).to_have_count(4)
                step1 = steps.nth(0)
                expect(step1.locator('[data-step-leg="LEG1"]')).to_have_text("Leg 1")
                expect(step1).to_contain_text("button.odds-btn[data-sel='btts-yes']")
                expect(step1).to_contain_text("(412, 268)")
                step1.locator("details summary").click()
                expect(step1.locator("details code")).to_have_text("<button><svg><use></use></svg></button>")
                expect(step1.locator("details svg")).to_have_count(0)
                expect(step1).to_contain_text("2.15 → 2.15")
                expect(step1).to_contain_text("OK")
                expect(steps.nth(2).locator('[data-step-leg="LEG2"]')).to_have_text("Leg 2")

                # Wait for all authenticated PNG thumbnails (before, marked, after) to load with naturalWidth > 0
                thumb_imgs = drawer.locator("img.p-pl-thumb-img")
                expect(thumb_imgs).to_have_count(7)
                page.wait_for_function(
                    """() => {
                      const imgs = Array.from(document.querySelectorAll('[data-pilot-modal="audit-detail"] img.p-pl-thumb-img'));
                      return imgs.length === 7 && imgs.every((img) => img.complete && img.naturalWidth > 0 && img.src.startsWith('blob:'));
                    }"""
                )
                thumb_dims = page.evaluate(
                    """() => Array.from(document.querySelectorAll('[data-pilot-modal="audit-detail"] img.p-pl-thumb-img')).map((img) => ({
                      w: img.naturalWidth, h: img.naturalHeight, blob: img.src.startsWith('blob:')
                    }))"""
                )
                self.assertTrue(all(d["w"] == 320 and d["h"] == 180 and d["blob"] for d in thumb_dims), thumb_dims)

                self._assert_no_horizontal_overflow(page, f"pilot-forensic-drawer-{vp}")
                if vp == "desktop":
                    self._save_shot(
                        page,
                        "desktop-pilot-forensic-drawer.png",
                        brain_name="after-desktop-pilot-forensic-drawer.png",
                        full_page=False,
                        wait_modal_settled=True,
                    )
                else:
                    self._save_shot(
                        page,
                        "mobile-pilot-forensic-drawer.png",
                        full_page=False,
                        wait_modal_settled=True,
                    )

                # Verify forensic modal node & scrollTop survive lightbox open/ESC-close without teardown
                page.evaluate(
                    """() => {
                      const modal = document.querySelector('[data-pilot-modal="audit-detail"] .p-pl-modal');
                      const body = document.querySelector('[data-pilot-modal="audit-detail"] .p-pl-modal-body');
                      window.__pilotDetailModalRef = modal;
                      if (body) body.scrollTop = 48;
                    }"""
                )

                # Click marked red-ring thumbnail -> click-to-zoom lightbox
                drawer.locator('button[data-pilot-thumb="0001_click_selection_marked.png"]').click()
                lb = page.locator('[data-pilot-lightbox="true"]')
                expect(lb).to_be_visible()
                lb_img = lb.locator("img.p-pl-lightbox-img")
                expect(lb_img).to_be_visible()
                page.wait_for_function(
                    """() => {
                      const img = document.querySelector('[data-pilot-lightbox="true"] img.p-pl-lightbox-img');
                      return Boolean(img && img.complete && img.naturalWidth === 320 && img.naturalHeight === 180 && img.src.startsWith('blob:'));
                    }"""
                )
                if vp == "desktop":
                    self._save_shot(
                        page,
                        "desktop-pilot-lightbox.png",
                        brain_name="after-desktop-pilot-lightbox.png",
                        full_page=False,
                    )
                else:
                    self._save_shot(page, "mobile-pilot-lightbox.png", full_page=False)

                # Layered ESC: 1st ESC closes lightbox only (preserving detail modal DOM identity & scrollTop)
                page.keyboard.press("Escape")
                expect(lb).to_have_count(0)
                expect(drawer).to_be_visible()
                same_node = page.evaluate(
                    "() => document.querySelector('[data-pilot-modal=\"audit-detail\"] .p-pl-modal') === window.__pilotDetailModalRef"
                )
                self.assertTrue(same_node, "Forensic detail modal DOM node must not be torn down on lightbox open/close")

                page.keyboard.press("Escape")
                expect(drawer).to_have_count(0)
                spy = page.evaluate("() => window.__pilotBlobSpy")
                self.assertEqual(len(spy["created"]), 7, spy)
                self.assertEqual(set(spy["revoked"]), set(spy["created"]), spy)

                # [P1-3] Open MANUAL_INTERVENTION_REQUIRED attempt -> urgent red badge + STORNO leg + halted outcome ("bad")
                row4.click()
                expect(drawer).to_be_visible()
                expect(drawer.locator(".pill.bad", has_text="Vyžaduje ručný zásah")).to_be_visible()
                storno_step = drawer.locator('[data-pilot-timeline="true"] article[data-step-seq="1"]')
                expect(storno_step).to_have_class(re.compile(r"\bis-bad\b"))
                expect(storno_step.locator('[data-step-leg="STORNO"].pill.warn')).to_have_text("Storno")
                expect(storno_step.locator(".pill.bad", has_text="Zastavené")).to_be_visible()
                page.keyboard.press("Escape")
                expect(drawer).to_have_count(0)

                # Re-lock BetTracker -> complete pilot DOM & state wipe, zero subsequent /api/pilot/* calls
                req_count_before_lock = len(rec.requests)
                page.locator(".p-bt-lock-btn").click()
                expect(page.locator('[data-bt-state="locked"]')).to_be_visible()
                expect(page.locator("#p-bt-pilot-section")).to_have_count(0)
                expect(page.locator("#p-pl-overlays")).to_have_count(0)
                relocked_html = page.content()
                for secret in ("485,00 €", "312,50 €", "FT-992841", "NK-774120", "Slovan Bratislava – Spartak Trnava"):
                    self.assertNotIn(secret, relocked_html, f"Pilot data leaked after re-lock: {secret}")
                post_lock_pilot_reqs = [
                    r for r in rec.requests[req_count_before_lock:] if r[1].startswith("/api/pilot/")
                ]
                self.assertEqual(post_lock_pilot_reqs, [], f"Unexpected /api/pilot/* after re-lock: {post_lock_pilot_reqs}")

                self._assert_no_horizontal_overflow(page, f"pilot-relocked-{vp}")
                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 5. Stale / Needs-Attention States & Compact Header E-STOP
    def test_05_stale_needs_attention_status_and_compact_header_estop_on_subtab(self) -> None:
        # (a) [P1-2] FortunaSK session_stale=True + NikeSK needs_attention -> amber stale badge/hint, amber dot, live switch disabled
        self.stack.pilot.reset(
            fortuna_status="logged_in",
            fortuna_stale=True,
            nike_status="needs_attention",
        )
        rec_warn = self._new_guarded_page("desktop")
        page = rec_warn.page
        self._unlock_bettracker(page)
        fn_card = page.locator('#p-bt-pilot-section [data-pilot-session="FortunaSK"]')
        expect(fn_card).to_have_attribute("data-session-status", "logged_in")
        expect(fn_card).to_have_attribute("data-session-stale", "true")
        expect(fn_card).to_have_class(re.compile(r"\bis-warn\b"))
        expect(fn_card.locator('[data-session-stale-badge="true"].pill.warn')).to_have_text("Zastaraná kontrola")
        expect(fn_card.locator('[data-session-stale-hint="true"]')).to_contain_text("zastaraná")

        nk_card = page.locator('#p-bt-pilot-section [data-pilot-session="NikeSK"]')
        expect(nk_card).to_have_attribute("data-session-status", "needs_attention")
        expect(nk_card.locator(".dot.warn")).to_be_visible()
        expect(nk_card.locator("[data-session-label]")).to_contain_text("Vyžaduje kontrolu")
        expect(page.locator("#p-pl-live-switch")).to_be_disabled()
        self._save_shot(
            page,
            "desktop-pilot-stale-and-manual-intervention.png",
            brain_name="after-desktop-pilot-stale-and-manual-intervention.png",
            scroll_selector="#p-bt-pilot-section",
        )
        self._assert_clean_telemetry(rec_warn)

        # (b) [P1-2] Single stale session (both logged in, FortunaSK stale) -> blocker hint explicitly names FortunaSK stale
        self.stack.pilot.reset(fortuna_status="logged_in", fortuna_stale=True, nike_status="logged_in")
        rec_stale = self._new_guarded_page("desktop")
        p_stale = rec_stale.page
        self._unlock_bettracker(p_stale)
        expect(p_stale.locator("#p-pl-live-switch")).to_be_disabled()
        expect(p_stale.locator("#p-pl-gate-hint")).to_contain_text("FortunaSK")
        expect(p_stale.locator("#p-pl-gate-hint")).to_contain_text("zastaraná")
        self._assert_clean_telemetry(rec_stale)

        # (c) When live, clicking compact header NÚDZOVÝ STOP from Bankroll sub-tab immediately halts pilot
        self.stack.pilot.reset(fortuna_status="logged_in", nike_status="logged_in", live_enabled=True)
        rec_live = self._new_guarded_page("mobile")
        p2 = rec_live.page
        self._unlock_bettracker(p2)
        p2.locator('a[data-bt-view="bt-bankroll"]').click()
        compact_estop = p2.locator('[data-pilot-action="emergency-stop-compact"]')
        expect(compact_estop).to_be_visible()
        self.stack.pilot.clear_calls()
        compact_estop.click()
        expect(p2.locator("[data-pilot-modal]")).to_have_count(0)
        expect(compact_estop).to_have_count(0)
        estop_posts = [
            c for c in self.stack.pilot.snapshot_calls()
            if c["method"] == "POST" and c["path"] == "/api/pilot/emergency-stop"
        ]
        self.assertEqual(len(estop_posts), 1)
        p2.locator('a[data-bt-view="tracker"]').click()
        expect(p2.locator("#p-bt-pilot-section")).to_have_attribute("data-pilot-mode", "halted")
        self._assert_no_horizontal_overflow(p2, "pilot-mobile-compact-estop")
        self._assert_clean_telemetry(rec_live)

    # ------------------------------------------------------------------ 6. R22 Keep-Alive, Chrome Autofill Auto-Relogin & Manual VNC Alert
    def test_06_session_keepalive_auto_relogin_controls_and_manual_vnc_alert(self) -> None:
        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                self.stack.pilot.reset(
                    fortuna_status="logged_in",
                    nike_status="logged_out",
                    auto_keepalive_enabled=True,
                    auto_relogin_enabled=False,
                    keepalive_interval_sec=1200,
                    keepalive_mode="ok",
                )
                rec = self._new_guarded_page(vp)
                page = rec.page
                self._unlock_bettracker(page)

                pilot_sec = page.locator("#p-bt-pilot-section")
                res_bar = pilot_sec.locator('[data-pilot-resilience-bar="true"]')
                expect(res_bar).to_be_visible()
                expect(pilot_sec.locator('input[type="password"]')).to_have_count(0)

                ka_chk = res_bar.locator("#p-pl-auto-keepalive")
                rl_chk = res_bar.locator("#p-pl-auto-relogin")
                expect(ka_chk).to_be_checked()
                expect(rl_chk).not_to_be_checked()
                expect(res_bar.locator('[data-keepalive-interval="600"]')).to_have_text("približne každých 10 min")

                # FortunaSK shows Keep-alive OK · pred 4 min; NikeSK shows idle keep-alive subline
                fn_card = pilot_sec.locator('[data-pilot-session="FortunaSK"]')
                nk_card = pilot_sec.locator('[data-pilot-session="NikeSK"]')
                expect(fn_card.locator('[data-session-resilience="keepalive_ok"]')).to_contain_text("Keep-alive OK · pred 4 min")
                expect(nk_card.locator('[data-session-resilience="idle_out"]')).to_contain_text("Keep-alive neaktívny")

                # Info tooltip explains 1-attempt Chrome autofill, zero stored passwords, and instant VNC fallback
                rl_tip_btn = res_bar.locator("#p-pl-auto-relogin-tip-btn")
                rl_tip = res_bar.locator("#p-pl-auto-relogin-tip")
                expect(rl_tip).to_be_hidden()
                rl_tip_btn.click()
                expect(rl_tip).to_be_visible()
                expect(rl_tip).to_contain_text("1 pokus")
                expect(rl_tip).to_contain_text("Chrome autofill")
                expect(rl_tip).to_contain_text("Žiadne heslá")
                expect(rl_tip).to_contain_text("2FA")
                expect(rl_tip).to_contain_text("VNC")
                self._assert_no_horizontal_overflow(page, f"pilot-r22-tip-{vp}")
                rl_tip_btn.click()
                expect(rl_tip).to_be_hidden()

                # Toggle keep-alive OFF then ON, and opt-in auto-relogin ON -> exact /api/pilot/config payloads
                self.stack.pilot.clear_calls()
                ka_chk.uncheck()
                expect(ka_chk).not_to_be_checked()
                ka_chk.check()
                expect(ka_chk).to_be_checked()
                rl_chk.check()
                expect(rl_chk).to_be_checked()
                cfg_bodies = [
                    c["body"] for c in self.stack.pilot.snapshot_calls()
                    if c["method"] == "POST" and c["path"] == "/api/pilot/config"
                ]
                self.assertEqual(
                    cfg_bodies,
                    [
                        {"auto_keepalive_enabled": False},
                        {"auto_keepalive_enabled": True},
                        {"auto_relogin_enabled": True},
                    ],
                )

                # Manual Obnoviť relácie -> POST /api/pilot/sessions/keepalive {} -> NikeSK recovers with Auto-relogin OK
                self.stack.pilot.clear_calls()
                res_bar.locator('[data-pilot-action="sessions-keepalive"]').click()
                expect(nk_card).to_have_attribute("data-session-status", "logged_in")
                expect(nk_card.locator('[data-session-resilience="relogin_ok"]')).to_contain_text("Auto-relogin OK")
                expect(fn_card.locator('[data-session-resilience="keepalive_ok"]')).to_contain_text("Keep-alive OK")
                ka_posts = [
                    c for c in self.stack.pilot.snapshot_calls()
                    if c["method"] == "POST" and c["path"] == "/api/pilot/sessions/keepalive"
                ]
                self.assertEqual(len(ka_posts), 1)
                self.assertEqual(ka_posts[0]["body"], {})
                self._assert_no_horizontal_overflow(page, f"pilot-r22-relogin-ok-{vp}")
                self._assert_clean_telemetry(rec)

                # Now verify urgent manual_vnc_required badge + cooldown alert (2FA / failed auto-relogin)
                now_sec = int(time.time())
                self.stack.pilot.reset(
                    fortuna_status="logged_in",
                    nike_status="needs_attention",
                    auto_keepalive_enabled=True,
                    auto_relogin_enabled=True,
                    keepalive_interval_sec=1200,
                    nike_extra={
                        "needs_attention": True,
                        "attention_reason": "challenge_2fa",
                        "keepalive_status": "relogin_failed",
                        "keepalive_reason": "challenge_2fa",
                        "auto_relogin_status": "manual_vnc_required",
                        "auto_relogin_reason": "challenge_2fa",
                        "auto_relogin_attempted_at": now_sec - 120,
                        "auto_relogin_cooldown_until": now_sec + 1080,
                        "auto_relogin_cooldown_remaining_sec": 1080,
                        "manual_vnc_required": True,
                    },
                )
                rec_vnc = self._new_guarded_page(vp)
                p_vnc = rec_vnc.page
                self._unlock_bettracker(p_vnc)

                sec_vnc = p_vnc.locator("#p-bt-pilot-section")
                nk_vnc = sec_vnc.locator('[data-pilot-session="NikeSK"]')
                fn_vnc = sec_vnc.locator('[data-pilot-session="FortunaSK"]')
                expect(fn_vnc.locator('[data-session-resilience="keepalive_ok"]')).to_contain_text("Keep-alive OK · pred 4 min")
                expect(nk_vnc).to_have_attribute("data-manual-vnc-required", "true")
                expect(nk_vnc).to_have_class(re.compile(r"\bis-bad\b"))
                expect(nk_vnc.locator('[data-session-vnc-required-badge="true"].pill.bad')).to_have_text("Vyžaduje VNC")
                alert_box = nk_vnc.locator('[data-manual-vnc-alert="true"]')
                expect(alert_box).to_be_visible()
                expect(alert_box).to_contain_text("Skontroluj účet cez VNC")
                expect(alert_box).to_contain_text("2FA / SMS")
                expect(alert_box).to_contain_text("cooldown ešte 18 min")
                expect(sec_vnc.locator("#p-pl-live-switch")).to_be_disabled()
                expect(sec_vnc.locator("#p-pl-gate-hint")).to_contain_text("NikeSK")
                expect(sec_vnc.locator("#p-pl-gate-hint")).to_contain_text("VNC")
                expect(sec_vnc.locator('input[type="password"]')).to_have_count(0)
                self._assert_no_horizontal_overflow(p_vnc, f"pilot-r22-manual-vnc-{vp}")
                if vp == "desktop":
                    self._save_shot(
                        p_vnc,
                        "desktop-pilot-r22-manual-vnc.png",
                        brain_name="after-desktop-pilot-r22-manual-vnc.png",
                        scroll_selector="#p-bt-pilot-section",
                    )
                else:
                    self._save_shot(
                        p_vnc,
                        "mobile-pilot-r22-manual-vnc.png",
                        brain_name="after-mobile-pilot-r22-manual-vnc.png",
                        scroll_selector="#p-bt-pilot-section",
                    )
                self._assert_clean_telemetry(rec_vnc)

    # ------------------------------------------------------------------ 7. R23 Owner Availability Active Hours
    def test_07_r23_active_hours_toggle_sleep_pill_and_skip_label(self) -> None:
        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                self.stack.pilot.reset(
                    fortuna_status="logged_in",
                    nike_status="logged_in",
                    active_hours_enabled=True,
                    active_hours_cutoff_local="00:42",
                    active_hours_in_window=False,
                    last_skip={
                        "skipped_at": int(time.time()) - 30,
                        "opportunity_key": "opp-ah-1",
                        "match": "Slovan Bratislava – Spartak Trnava",
                        "sport": "soccer",
                        "market": "totals_2.5",
                        "roi_pct": 2.35,
                        "mode": "LIVE",
                        "reason_code": "outside_active_hours",
                        "reason_label_sk": "Mimo aktívnych hodín",
                        "detail": "Mimo aktívnych hodín (08:00 – 00:42 Europe/Bratislava)",
                    },
                )
                rec = self._new_guarded_page(vp)
                page = rec.page
                self._unlock_bettracker(page)

                pilot_sec = page.locator("#p-bt-pilot-section")
                ah_row = pilot_sec.locator('[data-pilot-active-hours-row="true"]')
                expect(ah_row).to_be_visible()
                expect(ah_row).to_have_attribute("data-active-hours-state", "sleep")
                expect(ah_row).to_contain_text("Aktívne hodiny (08:00–~00:00)")
                expect(ah_row.locator('[data-pilot-metric="active-hours"]')).to_contain_text("Aktívne dnes: 08:00 – 00:42")
                expect(ah_row.locator('[data-pilot-metric="active-hours-sleep"]')).to_have_text("Spánkový pokoj do 08:00")

                # Skip telemetry displays Slovak label "Mimo aktívnych hodín"
                skip_row = pilot_sec.locator('[data-pilot-last-skip="true"]')
                expect(skip_row).to_be_visible()
                expect(skip_row).to_have_attribute("data-skip-reason", "outside_active_hours")
                expect(skip_row).to_contain_text("Mimo aktívnych hodín")
                expect(pilot_sec.locator('input[type="password"]')).to_have_count(0)
                self._assert_no_horizontal_overflow(page, f"pilot-r23-active-hours-sleep-{vp}")

                # Toggle active_hours_enabled OFF -> sleep pill hides & exact POST payload verified
                self.stack.pilot.clear_calls()
                ah_chk = ah_row.locator("#p-pl-active-hours")
                expect(ah_chk).to_be_checked()
                ah_chk.uncheck()
                expect(ah_chk).not_to_be_checked()
                expect(ah_row).to_have_attribute("data-active-hours-state", "disabled")
                expect(ah_row.locator('[data-pilot-metric="active-hours-sleep"]')).to_have_count(0)
                expect(ah_row.locator('[data-pilot-metric="active-hours"]')).to_contain_text("vypnuté · 24/7")

                # Toggle back ON -> sleep pill reappears
                ah_chk.check()
                expect(ah_chk).to_be_checked()
                expect(ah_row).to_have_attribute("data-active-hours-state", "sleep")
                expect(ah_row.locator('[data-pilot-metric="active-hours-sleep"]')).to_have_text("Spánkový pokoj do 08:00")

                cfg_bodies = [
                    c["body"] for c in self.stack.pilot.snapshot_calls()
                    if c["method"] == "POST" and c["path"] == "/api/pilot/config"
                ]
                self.assertEqual(
                    cfg_bodies,
                    [
                        {"active_hours_enabled": False},
                        {"active_hours_enabled": True},
                    ],
                )
                self._assert_no_horizontal_overflow(page, f"pilot-r23-active-hours-on-{vp}")
                self._save_shot(
                    page,
                    f"{vp}-pilot-r23-active-hours.png",
                    brain_name=f"after-{vp}-pilot-r23-active-hours.png",
                    scroll_selector="#p-bt-pilot-section",
                )
                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 8. R24 Warm Pool Status Pill & Millisecond Latency Waterfall
    def test_08_r24_warm_pool_pill_and_latency_waterfall_drawer(self) -> None:
        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                # (a) Warm pool READY (Fortuna + Niké) + ~811 MB in DRY-RUN mode
                self.stack.pilot.reset(
                    fortuna_status="logged_in",
                    nike_status="logged_in",
                    dry_run=True,
                )
                rec = self._new_guarded_page(vp)
                page = rec.page
                self._unlock_bettracker(page)

                pilot_sec = page.locator("#p-bt-pilot-section")
                wp_pill = pilot_sec.locator('[data-pilot-metric="warm-pool"]')
                expect(wp_pill).to_be_visible()
                expect(wp_pill).to_have_attribute("data-warm-pool-state", "ready")
                expect(wp_pill).to_have_attribute("data-warm-pool-tone", "ok")
                expect(wp_pill).to_contain_text("Prehliadače:")
                expect(wp_pill).to_contain_text("Predhriate (Fortuna + Niké)")
                expect(wp_pill.locator('[data-warm-pool-ram="true"]')).to_have_text("~811 MB")
                expect(pilot_sec.locator('input[type="password"]')).to_have_count(0)
                self._assert_no_horizontal_overflow(page, f"pilot-r24-warm-ready-{vp}")

                page.evaluate("() => document.querySelector('#p-bt-pilot-section').scrollIntoView({block:'start'})")
                self._save_shot(
                    page,
                    f"{vp}-pilot-r24-warm-pool.png",
                    brain_name=f"after-{vp}-pilot-warm.png",
                    full_page=False,
                )

                # (b) Open LIVE warm attempt drawer -> full Latency Waterfall
                pilot_sec.locator('button[data-pilot-audit-id="att_20261216_121000_fn01"]').click()
                drawer = page.locator('[data-pilot-modal="audit-detail"]')
                expect(drawer).to_be_visible()
                wf = drawer.locator('[data-pilot-waterfall="ready"]')
                expect(wf).to_be_visible()
                expect(wf).to_have_attribute("data-waterfall-mode", "live")
                expect(wf).to_have_attribute("data-waterfall-browser-mode", "warm")
                expect(wf).to_contain_text("Časový vodopád latencie")
                expect(wf.locator('[data-waterfall-badge="browser-mode"]')).to_have_text("Predhriate (warm)")
                expect(wf.locator('[data-waterfall-badge="resources"]')).to_have_text("Peak CPU PSI 14,2 % · RAM 818 MB")
                expect(wf.locator('[data-waterfall-kpi="detected-to-ready"]')).to_contain_text("1,53 s (1530 ms)")
                expect(wf.locator('[data-waterfall-kpi="oldest-odds-to-ready"]')).to_contain_text("2,08 s (2080 ms)")
                expect(wf.locator('[data-waterfall-row="leg1-odds"]')).to_contain_text("550 ms")
                expect(wf.locator('[data-waterfall-row="leg2-odds"]')).to_contain_text("230 ms")
                expect(wf.locator('[data-waterfall-row="dispatch"]')).to_contain_text("6 ms")
                expect(wf.locator('[data-waterfall-leg="FortunaSK"]')).to_contain_text("1267 ms")
                expect(wf.locator('[data-waterfall-leg="FortunaSK"]')).to_contain_text("640 ms")
                expect(wf.locator('[data-waterfall-leg="NikeSK"]')).to_contain_text("1505 ms")
                expect(wf.locator('[data-waterfall-leg="NikeSK"]')).to_contain_text("780 ms")
                expect(wf.locator('[data-waterfall-row="barrier"]')).to_contain_text("Synchronizačná bariéra")
                expect(wf.locator('[data-waterfall-submit="leg1"]')).to_contain_text("340 ms")
                expect(wf.locator('[data-waterfall-submit="gap"]')).to_contain_text("85 ms")
                expect(wf.locator('[data-waterfall-submit="leg2"]')).to_contain_text("405 ms")
                self._assert_no_horizontal_overflow(page, f"pilot-r24-waterfall-live-{vp}")
                self._save_shot(
                    page,
                    f"{vp}-pilot-r24-waterfall-live.png",
                    brain_name=f"after-{vp}-waterfall-live.png",
                    full_page=False,
                    wait_modal_settled=True,
                )
                page.keyboard.press("Escape")
                expect(drawer).to_have_count(0)

                # (c) Open DRY-RUN mixed attempt drawer -> "Zastavené 1 mm pred Podať (0 klikov)"
                pilot_sec.locator('button[data-pilot-audit-id="att_20261216_114500_fn02"]').click()
                expect(drawer).to_be_visible()
                wf_dry = drawer.locator('[data-pilot-waterfall="ready"]')
                expect(wf_dry).to_be_visible()
                expect(wf_dry).to_have_attribute("data-waterfall-mode", "dry_run")
                expect(wf_dry).to_have_attribute("data-waterfall-browser-mode", "mixed")
                expect(wf_dry.locator('[data-waterfall-badge="browser-mode"]')).to_have_text("Zmiešané")
                expect(wf_dry.locator('[data-waterfall-row="submit"]')).to_contain_text("Zastavené 1 mm pred Podať (0 klikov)")
                self._assert_no_horizontal_overflow(page, f"pilot-r24-waterfall-dryrun-{vp}")
                if vp == "desktop":
                    self._save_shot(
                        page,
                        "desktop-pilot-r24-waterfall-dryrun.png",
                        brain_name="after-desktop-waterfall-dryrun.png",
                        full_page=False,
                        wait_modal_settled=True,
                    )
                page.keyboard.press("Escape")
                expect(drawer).to_have_count(0)

                # (d) Open legacy pre-R24 attempt WITHOUT latency_waterfall -> graceful fallback
                pilot_sec.locator('button[data-pilot-audit-id="att_20261216_113000_fn03"]').click()
                expect(drawer).to_be_visible()
                expect(drawer.locator('[data-pilot-waterfall="ready"]')).to_have_count(0)
                expect(drawer.locator('[data-pilot-waterfall="unavailable"]')).to_be_visible()
                expect(drawer.locator('[data-pilot-timeline="true"] article[data-step-seq]')).to_have_count(1)
                self._assert_no_horizontal_overflow(page, f"pilot-r24-waterfall-legacy-{vp}")
                page.keyboard.press("Escape")
                expect(drawer).to_have_count(0)
                self._assert_clean_telemetry(rec)

                # (e) Warm pool WARMING and DEGRADED states render accurately without overflow
                for wp_state, wp_reason, exp_tone, exp_text in (
                    ("warming", "mode_live", "warn", "Predhrievajú sa…"),
                    ("degraded", "exec_broker_unavailable", "bad", "Studený štart / Degradované"),
                    ("off", "mode_off", "muted", "Vypnuté"),
                ):
                    self.stack.pilot.reset(
                        fortuna_status="logged_in",
                        nike_status="logged_in",
                        dry_run=(wp_state != "off"),
                        warm_pool={
                            "desired_warm": wp_state != "off",
                            "reason": wp_reason,
                            "state": wp_state,
                            "browsers": {
                                "FortunaSK": {"state": "error" if wp_state == "degraded" else wp_state, "browser_mode": "off", "parked_url": None, "rss_mib": None, "tab_count": 0, "warmed_at": None, "last_used_at": None, "last_error": "socket_closed" if wp_state == "degraded" else None},
                                "NikeSK": {"state": "error" if wp_state == "degraded" else "off", "browser_mode": "off", "parked_url": None, "rss_mib": None, "tab_count": 0, "warmed_at": None, "last_used_at": None, "last_error": "socket_closed" if wp_state == "degraded" else None},
                            },
                            "total_rss_mib": None,
                            "updated_at": time.time(),
                        },
                    )
                    rec_st = self._new_guarded_page(vp)
                    p_st = rec_st.page
                    self._unlock_bettracker(p_st)
                    pill = p_st.locator('#p-bt-pilot-section [data-pilot-metric="warm-pool"]')
                    expect(pill).to_be_visible()
                    expect(pill).to_have_attribute("data-warm-pool-state", wp_state)
                    expect(pill).to_have_attribute("data-warm-pool-tone", exp_tone)
                    expect(pill).to_contain_text(exp_text)
                    self._assert_no_horizontal_overflow(p_st, f"pilot-r24-warm-{wp_state}-{vp}")
                    self._assert_clean_telemetry(rec_st)

    # ------------------------------------------------------------------ 9. Seven session cards, manual VNC conflicts & pair-only scope
    def test_09_seven_session_cards_manual_vnc_conflicts_and_pair_scope(self) -> None:
        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                self.stack.pilot.reset(fortuna_status="logged_in", nike_status="logged_in")
                rec = self._new_guarded_page(vp)
                page = rec.page
                self._unlock_bettracker(page)
                pilot_sec = page.locator("#p-bt-pilot-section")

                cards = pilot_sec.locator("[data-pilot-session]")
                expect(cards).to_have_count(len(CANONICAL_SESSION_BOOKS))
                books = pilot_sec.locator("[data-pilot-session]").evaluate_all(
                    "els => els.map(e => e.getAttribute('data-session-book'))"
                )
                self.assertEqual(books, list(CANONICAL_SESSION_BOOKS))

                # Pair-only warm & execution labels; extra books never expose balances
                expect(pilot_sec.locator('[data-pilot-metric="warm-pool"]')).to_have_attribute("data-warm-scope", "pair-only")
                for extra in ("Tipos", "TipsportSK", "Synottip", "Stake", "MonacoBetSK"):
                    extra_card = pilot_sec.locator(f'[data-pilot-session="{extra}"]')
                    expect(extra_card).to_have_attribute("data-session-status", "logged_out")
                    expect(extra_card.locator("[data-session-balance]")).to_have_text("–")
                expect(pilot_sec.locator('[data-pilot-session="FortunaSK"] [data-session-balance]')).to_have_text("485,00 €")

                # Starting VNC on an extra book blocks every other session action & the pilot gate
                tipos = pilot_sec.locator('[data-pilot-session="Tipos"]')
                self.stack.pilot.clear_calls()
                tipos.get_by_role("button", name="Prihlásiť", exact=True).click()
                expect(tipos.locator('[data-pilot-vnc="Tipos"]')).to_be_visible()
                expect(pilot_sec.locator('[data-pilot-session="NikeSK"]').get_by_role("button", name="Prihlásiť", exact=True)).to_be_disabled()
                expect(pilot_sec.locator('[data-pilot-session="FortunaSK"]').get_by_role("button", name="Skontrolovať", exact=True)).to_be_disabled()
                expect(pilot_sec.locator("#p-pl-live-switch")).to_be_disabled()
                expect(pilot_sec.locator("#p-pl-gate-hint")).to_contain_text("VNC")

                # Finish the manual VNC: strict login-stop -> check, session-only for the extra book
                vnc = tipos.locator('[data-pilot-vnc="Tipos"]')
                vnc.get_by_role("button", name="Hotovo / Skontrolovať", exact=True).click()
                expect(vnc).to_have_count(0)
                expect(tipos).to_have_attribute("data-session-status", "logged_in")
                expect(tipos.locator("[data-session-balance]")).to_have_text("–")
                post_paths = [c["path"] for c in self.stack.pilot.snapshot_calls() if c["method"] == "POST"]
                self.assertEqual(post_paths[-2:], ["/api/pilot/session/Tipos/login-stop", "/api/pilot/session/Tipos/check"])
                self._assert_no_horizontal_overflow(page, f"pilot-r25-seven-cards-{vp}")

                # Logging out an extra book never disables the live pilot
                self.stack.pilot.clear_calls()
                tipos.get_by_role("button", name="Odhlásiť", exact=True).click()
                confirm_logout = page.locator('[data-pilot-modal="confirm-logout"]')
                expect(confirm_logout).to_contain_text("Exekúcia zostáva len FortunaSK × NikeSK")
                confirm_logout.get_by_role("button", name="Odhlásiť Tipos", exact=True).click()
                expect(tipos).to_have_attribute("data-session-status", "logged_out")

                # Pair-only execution: confirmation summary stays FortunaSK × NikeSK
                pilot_sec.locator("#p-pl-live-switch").click()
                confirm_live = page.locator('[data-pilot-modal="confirm-live"]')
                expect(confirm_live.locator(".p-pl-confirm-summary")).to_have_text(
                    "FortunaSK × NikeSK · max 15 € · max 3/deň · okamžitý STOP pri chybe"
                )
                page.keyboard.press("Escape")
                expect(confirm_live).to_have_count(0)
                if vp == "desktop":
                    self._save_shot(page, "desktop-pilot-r25-seven-cards.png", scroll_selector="#p-bt-pilot-section")
                self._assert_clean_telemetry(rec)


if __name__ == "__main__":
    unittest.main(verbosity=2)
