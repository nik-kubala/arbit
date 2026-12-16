"""Full-stack offline Headless Chromium E2E test suite for AG-PREVIEW-18796.

Boots a real, strictly isolated local stack on 127.0.0.1:0:
1. Real isolated upstream Inspector + BetTracker v2 server (`surebet.inspector.server.make_server`
   + real `Ledger`, `Coordinator`, verified daily backup -> `MANUAL_BACKUP_VERIFIED`,
   real `/api/bettracker/v2/*`, real `ArbHistory`, real `/api/analytics/scorecard`,
   real `/api/arb-analytics`, real `/api/arb/history/{browse,recent}`, real
   `/api/execution-policy/presets`, real `/api/prefill/support-matrix`, plus
   deterministic R16-R20 `/api/arb`, `POST /api/arb/start`, and `/api/arb/leg` fixtures).
2. Local mock prefill helper server on 127.0.0.1:0 implementing `GET /status` and
   `POST /hud-pair` / `POST /hud` (strictly verifying `Origin == http://127.0.0.1:18790`),
   plus a dedicated offline-helper test asserting 200 `{reachable:false}` with 0 console errors.
3. Real `surebet.inspector.redesign.server` (`preview_tracker=True`, `upstream=...`,
   `helper_url=...`) on 127.0.0.1:0.

Network policy:
- Chromium launches with `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1`
  and every browser context installs a reject-all `context.route("**/*", ...)` guard
  that aborts and fails the test on any request outside the isolated preview origin.
- Zero external network egress, zero live bookmakers, zero proxmox2, zero real DBs,
  zero auto-betting.

Run:
    /Library/Frameworks/Python.framework/Versions/3.15/bin/python3 -m unittest -v tools/e2e/test_preview_18796_e2e.py
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright

from surebet import execution_policy
from surebet.ingestion.adapter import BookmakerInfo
from surebet.inspector import bettracker_http, hub as hub_mod
from surebet.inspector.arb_history import ArbHistory
from surebet.inspector.bettracker import Coordinator, register_bettracker_routes
from surebet.inspector.bettracker_test_server import _guard as bt_guard, _write_private
from surebet.inspector.redesign import server as redesign_server
from surebet.inspector.redesign.bettracker_schema import migrate as bt_migrate
from surebet.inspector.redesign.bettracker_store import Ledger
from surebet.inspector.server import RouteRegistry, make_server as make_inspector_server
from surebet.inspector.tests_bettracker_v2 import configure as bt_configure, request as bt_request

VIEWPORTS = {
    "desktop": {"width": 1440, "height": 900},
    "mobile": {"width": 390, "height": 844},
}

ALL_SEVEN_BOOKS = (
    "FortunaSK",
    "NikeSK",
    "Tipos",
    "Synottip",
    "TipsportSK",
    "Stake",
    "MonacoBetSK",
)

DEFAULT_POLICY = {
    "leg_limit": 15,
    "daily_limit": 4,
    "daily_cap": 0,
    "start": "08:00",
    "end": "22:00",
    "spacing": 0,
    "two_only": True,
}

HIST_META = {
    "profile": {"name": "preview-e2e", "version": 1, "digest": "p18796"},
    "config_revision": 1,
    "input": {"seq": 1, "digest": "in18796", "at": 1765795200.0},
}


def chromium_exe(pw) -> str:
    for candidate in (
        os.environ.get("CHROME_FOR_TESTING"),
        pw.chromium.executable_path,
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    raise RuntimeError("No Chromium executable found for Playwright")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _format_minor_sk(minor: int, scale: int = 2, currency: str = "EUR") -> str:
    neg = minor < 0
    val = abs(minor)
    factor = 10 ** scale
    int_part = f"{val // factor:,}".replace(",", " ")
    frac_part = f",{val % factor:0{scale}d}" if scale > 0 else ""
    sym = {"EUR": "€", "USD": "$", "GBP": "£", "CZK": "Kč"}.get(currency.upper(), currency)
    return f"{'-' if neg else ''}{int_part}{frac_part} {sym}"


def _atomic_write_json(path: Path, payload: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _silence_peer_reset(srv: ThreadingHTTPServer) -> None:
    orig = srv.handle_error

    def _handle(request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        orig(request, client_address)

    srv.handle_error = _handle  # type: ignore[method-assign]


class _MockHelperServer:
    """Local mock prefill helper on 127.0.0.1:0 enforcing strict 18790 Origin."""

    def __init__(self) -> None:
        self.status_calls: list[dict] = []
        self.post_calls: list[dict] = []
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def _send_json(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path != "/status":
                    return self._send_json(404, {"ok": False, "error": "not_found"})
                origin = self.headers.get("Origin")
                with outer._lock:
                    outer.status_calls.append({"origin": origin, "host": self.headers.get("Host")})
                if origin != redesign_server.HELPER_ORIGIN:
                    return self._send_json(403, {"ok": False, "error": "bad_origin"})
                books_map = {bk: True for bk in ALL_SEVEN_BOOKS}
                return self._send_json(
                    200,
                    {
                        "ok": True,
                        "reachable": True,
                        "status": "ready",
                        "version": "20.1",
                        "chrome_ready": True,
                        "busy": False,
                        "open_guest_windows": 0,
                        "open_guest_window_warning": False,
                        "empty_slip_guard": True,
                        "stake_input_guard": True,
                        "profile_empty_slip_click_supported": books_map,
                        "stake_input_prefill_supported": books_map,
                        "books": list(ALL_SEVEN_BOOKS),
                    },
                )

            def do_POST(self):
                if self.path not in ("/hud-pair", "/hud"):
                    return self._send_json(404, {"ok": False, "error": "not_found"})
                origin = self.headers.get("Origin")
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except ValueError:
                    return self._send_json(400, {"ok": False, "error": "invalid_json"})
                with outer._lock:
                    outer.post_calls.append({
                        "path": self.path,
                        "origin": origin,
                        "host": self.headers.get("Host"),
                        "body": payload,
                    })
                if origin != redesign_server.HELPER_ORIGIN:
                    return self._send_json(403, {"ok": False, "error": "bad_origin"})
                return self._send_json(200, {"ok": True, "message": "ok", "path": self.path})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        _silence_peer_reset(self.server)
        self.port = int(self.server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()

    def clear_calls(self) -> None:
        with self._lock:
            self.post_calls.clear()

    def snapshot_post_calls(self) -> list[dict]:
        with self._lock:
            return list(self.post_calls)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class _PreviewFixtureArb:
    """Deterministic R16-R20 ArbSearch-compatible provider backed by real ArbHistory."""

    def __init__(self, history: ArbHistory, owner_stake_path: Path) -> None:
        self.history = history
        self.owner_stake_path = owner_stake_path
        self._stats_lock = threading.Lock()
        self.running = True
        self.stake = 25.0
        self.min_profit = 0.5
        self.execution = execution_policy.validate(dict(DEFAULT_POLICY))
        self.start_calls: list[dict] = []
        self.leg_calls: list[tuple[str, str, str]] = []
        self.state_override = None
        self._base_start = time.time() + 7200.0
        self.revalidator = SimpleNamespace(min_profit_pct=0.5, state_for=lambda _k: None)

    def start(self, min_profit=None, stake=None, execution=None):
        with self._stats_lock:
            raw_min_profit = min_profit
            if min_profit is not None:
                self.min_profit = float(min_profit)
            if stake is not None:
                self.stake = float(stake)
            if execution is not None:
                self.execution = execution_policy.validate(dict(execution))
                _atomic_write_json(
                    self.owner_stake_path,
                    {"total_stake": self.stake, "execution": dict(self.execution)},
                )
            self.start_calls.append({
                "raw_min_profit": raw_min_profit,
                "min_profit": self.min_profit,
                "stake": self.stake,
                "execution": dict(self.execution),
            })
            self.running = True
        return True, "Aktualizované."

    def stop(self) -> bool:
        self.running = False
        return True

    def leg_view(self, bookmaker: str, source: str, fixture: str, market_id: str = "", selection_id: str = "") -> dict:
        with self._stats_lock:
            self.leg_calls.append((bookmaker, source, fixture))
        if bookmaker == "MonacoBetSK":
            return {"event_url": None, "capabilities": {"event_link": False}}
        urls = {
            "FortunaSK": f"https://www.ifortuna.sk/stavkovanie/udalost/{fixture}",
            "Tipos": f"https://tipkurz.etipos.sk/zapas/{fixture}",
            "NikeSK": f"https://www.nike.sk/tipovanie/zapas/{fixture}",
            "TipsportSK": f"https://www.tipsport.sk/kurzy/zapas/{fixture}",
            "Synottip": f"https://sport.synottip.sk/zapas/{fixture}",
            "Stake": f"https://stake.com/sports/event/{fixture}",
        }
        return {"event_url": urls.get(bookmaker)}

    def pending_view(self) -> dict:
        return {"now": time.time(), "running": self.running, "pending": []}

    def _build_opportunities(self, now: float) -> list[dict]:
        s = self._base_start
        # 1) Passive candidate aged 150.34s + FortunaSK x MonacoBetSK (MonacoBet listed first
        #    so UI storno reorder puts FortunaSK 1st) + 2-tier postponement warning + Return #3
        opp_passive = {
            "key": "arb:passive-mb-fortuna",
            "live": False,
            "state": "active",
            "market": "h2h",
            "canonical_market": "h2h",
            "label": "Víťaz zápasu (do rozhodnutia)",
            "payout_basis": "market_outcomes",
            "profit": 4.85,
            "best_profit": 5.42,
            "first_seen": now - 160.0,
            "active_since": now - 160.0,
            "detected_at": now - 160.0,
            "passive_age_sec": 150.34,
            "realizable": True,
            "actionable": True,
            "actionable_until": now + 150.0,
            "identity_verified": True,
            "settlement": "unverified",
            "settlement_status": "unknown",
            "settlement_tiers": {"completed": "verified", "postponement": "different"},
            "settlement_warning_reason": "Fortuna D+1 vs. MonacoBet 12h",
            "return_info": {
                "is_returning": True,
                "return_count": 3,
                "occurrence_count": 4,
                "first_seen_ago_sec": 3600,
                "peak_roi_pct": 5.42,
                "verified_occurrence_count": 3,
            },
            "revalidation": {"status": "detected"},
            "feasibility": {
                "realizable": True,
                "technical": {"valid": True},
                "verification": {
                    "freshness_status": "detected",
                    "quotes_confirmed": False,
                    "candidate_ttl_sec": 300.0,
                },
            },
            "event": {
                "id": "ev-hk-mb-1",
                "sport": "icehockey",
                "league": "Tipos Extraliga",
                "home": "HC Slovan Bratislava",
                "away": "HC Košice",
                "start": s,
                "live": False,
            },
            "legs": [
                {
                    "bookmaker": "MonacoBetSK",
                    "source": "prematch",
                    "fixture": "mb-hk-101",
                    "market_id": "mb-m-1",
                    "selection_id": "mb-s-2",
                    "outcome": "away",
                    "price": 2.08,
                    "stake": 13.0,
                    "updated": now - 150.34,
                    "event_name": "HC Slovan Bratislava - HC Košice",
                    "market_name": "Víťaz zápasu",
                    "selection_name": "HC Košice",
                    "native_start": s,
                    "native_competition": "Tipos Extraliga",
                    "deep_link": {
                        "schema": "surebet-deeplink/1",
                        "bookmaker": "MonacoBetSK",
                        "event_url": None,
                        "capabilities": {"event_link": False},
                    },
                },
                {
                    "bookmaker": "FortunaSK",
                    "source": "prematch",
                    "fixture": "ufo:mtch:hk101",
                    "market_id": "ufo:mkt:hk101",
                    "selection_id": "ufo:opt:hk101-1",
                    "outcome": "home",
                    "price": 2.18,
                    "stake": 12.0,
                    "updated": now - 90.0,
                    "event_name": "HC Slovan Bratislava - HC Košice",
                    "market_name": "Víťaz zápasu",
                    "selection_name": "HC Slovan Bratislava",
                    "native_start": s,
                    "native_competition": "Tipos Extraliga",
                    "deep_link": {
                        "schema": "surebet-deeplink/1",
                        "bookmaker": "FortunaSK",
                        "event_url": "https://www.ifortuna.sk/stavkovanie/hokej/slovensko/extraliga/slovan-kosice",
                        "capabilities": {"event_link": True},
                    },
                },
            ],
        }

        # 2) Confirmed 4s (ok) — Tipos x FortunaSK (Tipos listed first to verify storno order)
        #    Tipos omits deep_link so GET /api/arb/leg proxy is exercised too.
        opp_confirmed_ok = {
            "key": "arb:confirmed-4s-ft",
            "live": False,
            "state": "active",
            "market": "btts",
            "canonical_market": "btts",
            "label": "Obaja dajú gól",
            "payout_basis": "market_outcomes",
            "profit": 3.92,
            "first_seen": now - 40.0,
            "active_since": now - 40.0,
            "confirmed_at": now - 4.0,
            "confirmed_age_sec": 4.0,
            "realizable": True,
            "actionable": True,
            "actionable_until": now + 26.0,
            "identity_verified": True,
            "settlement": "verified",
            "settlement_status": "compatible",
            "settlement_tiers": {"completed": "verified", "postponement": "verified"},
            "revalidation": {
                "status": "confirmed",
                "quotes_fresh": True,
                "completed_at": now - 4.0,
                "confirmed_profit": 3.92,
            },
            "feasibility": {
                "realizable": True,
                "technical": {"valid": True},
                "verification": {
                    "freshness_status": "confirmed",
                    "quotes_confirmed": True,
                    "quotes_fresh": True,
                    "confirmed_at": now - 4.0,
                    "valid_until": now + 26.0,
                },
            },
            "event": {
                "id": "ev-soc-2",
                "sport": "soccer",
                "league": "Premier League",
                "home": "Liverpool",
                "away": "Everton",
                "start": s + 600,
                "live": False,
            },
            "legs": [
                {
                    "bookmaker": "Tipos",
                    "source": "prematch",
                    "fixture": "tipos-8802",
                    "market_id": "25",
                    "selection_id": "2502",
                    "outcome": "no",
                    "price": 2.05,
                    "stake": 13.0,
                    "updated": now - 4.0,
                    "confirmed_at": now - 4.0,
                    "event_name": "Liverpool - Everton",
                    "market_name": "Obaja dajú gól",
                    "selection_name": "Nie",
                    "native_start": s + 600,
                    "native_competition": "Premier League",
                },
                {
                    "bookmaker": "FortunaSK",
                    "source": "prematch",
                    "fixture": "ufo:mtch:liv2",
                    "market_id": "ufo:mkt:liv2",
                    "selection_id": "ufo:opt:liv2-y",
                    "outcome": "yes",
                    "price": 2.15,
                    "stake": 12.0,
                    "updated": now - 4.0,
                    "confirmed_at": now - 4.0,
                    "event_name": "Liverpool - Everton",
                    "market_name": "Každý z tímov dá gól",
                    "selection_name": "Áno",
                    "native_start": s + 600,
                    "native_competition": "Premier League",
                    "deep_link": {
                        "schema": "surebet-deeplink/1",
                        "bookmaker": "FortunaSK",
                        "event_url": "https://www.ifortuna.sk/stavkovanie/futbal/anglicko/premier-league/liverpool-everton",
                        "capabilities": {"event_link": True},
                    },
                },
            ],
        }

        # 3) Confirmed 11.5s (warn / elevated reaction window) — NikeSK x TipsportSK
        opp_confirmed_warn = {
            "key": "arb:confirmed-12s-nt",
            "live": False,
            "state": "active",
            "market": "h2h",
            "canonical_market": "h2h",
            "label": "Víťaz zápasu",
            "payout_basis": "market_outcomes",
            "profit": 3.45,
            "first_seen": now - 55.0,
            "active_since": now - 55.0,
            "confirmed_at": now - 11.5,
            "confirmed_age_sec": 11.5,
            "realizable": True,
            "actionable": True,
            "actionable_until": now + 18.5,
            "identity_verified": True,
            "settlement": "unverified",
            "settlement_status": "unknown",
            "settlement_tiers": {"completed": "verified", "postponement": "different"},
            "revalidation": {
                "status": "confirmed",
                "quotes_fresh": True,
                "completed_at": now - 11.5,
                "confirmed_profit": 3.45,
            },
            "feasibility": {
                "realizable": True,
                "technical": {"valid": True},
                "verification": {
                    "freshness_status": "confirmed",
                    "quotes_confirmed": True,
                    "confirmed_at": now - 11.5,
                    "valid_until": now + 18.5,
                },
            },
            "event": {
                "id": "ev-ten-3",
                "sport": "tennis",
                "league": "ATP Tour",
                "home": "Carlos Alcaraz",
                "away": "Jannik Sinner",
                "start": s + 1200,
                "live": False,
            },
            "legs": [
                {
                    "bookmaker": "NikeSK",
                    "source": "prematch",
                    "fixture": "nike-303",
                    "market_id": "303",
                    "selection_id": "3031",
                    "outcome": "home",
                    "price": 2.12,
                    "stake": 12.0,
                    "updated": now - 11.5,
                    "confirmed_at": now - 11.5,
                    "event_name": "Carlos Alcaraz - Jannik Sinner",
                    "market_name": "Víťaz zápasu",
                    "selection_name": "Carlos Alcaraz",
                },
                {
                    "bookmaker": "TipsportSK",
                    "source": "prematch",
                    "fixture": "ts-303",
                    "market_id": "303",
                    "selection_id": "3032",
                    "outcome": "away",
                    "price": 2.04,
                    "stake": 13.0,
                    "updated": now - 11.5,
                    "confirmed_at": now - 11.5,
                    "event_name": "Carlos Alcaraz - Jannik Sinner",
                    "market_name": "Víťaz zápasu",
                    "selection_name": "Jannik Sinner",
                },
            ],
        }

        # 4) Expired 18s (bad) & non-realizable — Synottip x FortunaSK
        opp_expired_bad = {
            "key": "arb:expired-18s-sf",
            "live": False,
            "state": "active",
            "market": "pts_totals_178.5",
            "canonical_market": "pts_totals_178.5",
            "label": "Počet bodov 178.5",
            "payout_basis": "market_outcomes",
            "profit": 2.90,
            "first_seen": now - 90.0,
            "active_since": now - 90.0,
            "confirmed_at": now - 18.0,
            "confirmed_age_sec": 18.0,
            "realizable": False,
            "actionable": False,
            "identity_verified": True,
            "settlement": "unverified",
            "settlement_status": "unknown",
            "settlement_tiers": {"completed": "verified", "postponement": "unverified"},
            "revalidation": {
                "status": "confirmed",
                "quotes_fresh": False,
                "completed_at": now - 18.0,
            },
            "feasibility": {
                "realizable": False,
                "technical": {"valid": True},
                "verification": {
                    "freshness_status": "expired",
                    "quotes_confirmed": True,
                    "confirmed_at": now - 18.0,
                },
            },
            "event": {
                "id": "ev-bb-4",
                "sport": "basketball",
                "league": "EuroLeague",
                "home": "Real Madrid",
                "away": "Barcelona",
                "start": s + 1800,
                "live": False,
            },
            "legs": [
                {
                    "bookmaker": "Synottip",
                    "source": "prematch",
                    "fixture": "syn-404",
                    "market_id": "404",
                    "selection_id": "4041",
                    "outcome": "over",
                    "price": 2.10,
                    "stake": 12.0,
                    "updated": now - 18.0,
                    "confirmed_at": now - 18.0,
                    "event_name": "Real Madrid - Barcelona",
                    "market_name": "Počet bodov 178.5",
                    "selection_name": "Viac ako 178.5",
                },
                {
                    "bookmaker": "FortunaSK",
                    "source": "prematch",
                    "fixture": "ufo:mtch:bb404",
                    "market_id": "ufo:mkt:bb404",
                    "selection_id": "ufo:opt:bb404-u",
                    "outcome": "under",
                    "price": 2.02,
                    "stake": 13.0,
                    "updated": now - 18.0,
                    "confirmed_at": now - 18.0,
                    "event_name": "Real Madrid - Barcelona",
                    "market_name": "Počet bodov 178.5",
                    "selection_name": "Menej ako 178.5",
                },
            ],
        }

        # 5) 3-leg realizable soccer arb — hidden when "Iba 2-nohové" is toggled ON
        opp_three_leg = {
            "key": "arb:three-leg-h2h",
            "live": False,
            "state": "active",
            "market": "h2h",
            "canonical_market": "h2h",
            "label": "1X2",
            "payout_basis": "market_outcomes",
            "profit": 3.15,
            "first_seen": now - 30.0,
            "active_since": now - 30.0,
            "confirmed_at": now - 5.0,
            "confirmed_age_sec": 5.0,
            "realizable": True,
            "actionable": True,
            "actionable_until": now + 25.0,
            "identity_verified": True,
            "settlement": "verified",
            "settlement_status": "compatible",
            "settlement_tiers": {"completed": "verified", "postponement": "verified"},
            "revalidation": {
                "status": "confirmed",
                "quotes_fresh": True,
                "completed_at": now - 5.0,
            },
            "feasibility": {
                "realizable": True,
                "technical": {"valid": True},
                "verification": {
                    "freshness_status": "confirmed",
                    "quotes_confirmed": True,
                    "confirmed_at": now - 5.0,
                    "valid_until": now + 25.0,
                },
            },
            "event": {
                "id": "ev-soc-5",
                "sport": "soccer",
                "league": "Niké liga",
                "home": "Slovan Bratislava",
                "away": "Spartak Trnava",
                "start": s + 2400,
                "live": False,
            },
            "legs": [
                {
                    "bookmaker": "FortunaSK",
                    "source": "prematch",
                    "fixture": "ufo:mtch:slv5",
                    "market_id": "ufo:mkt:slv5",
                    "selection_id": "ufo:opt:slv5-1",
                    "outcome": "home",
                    "price": 2.75,
                    "stake": 9.0,
                    "updated": now - 5.0,
                    "confirmed_at": now - 5.0,
                    "event_name": "Slovan Bratislava - Spartak Trnava",
                    "market_name": "1X2",
                    "selection_name": "1",
                },
                {
                    "bookmaker": "NikeSK",
                    "source": "prematch",
                    "fixture": "nike-505",
                    "market_id": "505",
                    "selection_id": "5050",
                    "outcome": "draw",
                    "price": 3.65,
                    "stake": 8.0,
                    "updated": now - 5.0,
                    "confirmed_at": now - 5.0,
                    "event_name": "Slovan Bratislava - Spartak Trnava",
                    "market_name": "1X2",
                    "selection_name": "X",
                },
                {
                    "bookmaker": "Tipos",
                    "source": "prematch",
                    "fixture": "tipos-505",
                    "market_id": "505",
                    "selection_id": "5052",
                    "outcome": "away",
                    "price": 4.60,
                    "stake": 8.0,
                    "updated": now - 5.0,
                    "confirmed_at": now - 5.0,
                    "event_name": "Slovan Bratislava - Spartak Trnava",
                    "market_name": "1X2",
                    "selection_name": "2",
                },
            ],
        }
        return [opp_passive, opp_confirmed_ok, opp_confirmed_warn, opp_expired_bad, opp_three_leg]

    def state(self) -> dict:
        if callable(self.state_override):
            return self.state_override()
        now = time.time()
        opps = self._build_opportunities(now)
        with self._stats_lock:
            stake = self.stake
            min_profit = self.min_profit
        return {
            "now": now,
            "running": self.running,
            "error": None,
            "params": {"min_profit": min_profit, "stake": stake},
            "started_at": now - 3600,
            "stopped_at": None,
            "last_run": now - 1,
            "runs": 12,
            "counts": {"prematch": len(opps), "live": 0},
            "opportunities": opps,
            "pending": [],
            "lanes": {"A": {"opportunities": None}, "B": {"opportunities": []}},
            "config": {
                "min_profit": min_profit,
                "live_min_profit": 0.0,
                "stake": stake,
                "round_to": 0.01,
                "max_age_prematch_sec": 300,
                "max_age_live_sec": 60,
                "live_sports": [],
            },
        }


class Preview18796E2EStack:
    """Isolated full-stack harness: upstream Inspector+BTv2 + MockHelper + redesign/server.py."""

    def __init__(self) -> None:
        # Resolve macOS /var -> /private/var symlink so BetTracker schema & backup checks pass.
        self._tmpdir = tempfile.TemporaryDirectory(prefix="preview-18796-e2e-")
        self.root = Path(self._tmpdir.name).resolve()
        os.chmod(self.root, 0o700)

        self._patches: list = []
        self.owner_stake_path = self.root / "owner_stake.json"
        self.arb_history_path = self.root / "arb_history.sqlite3"
        self.bt_db_path = self.root / "bettracker.db"
        self.bt_backups_dir = self.root / "bt_backups"
        self.bt_backups_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.bt_backups_dir, 0o700)
        self.bt_auth_path = self.root / "owner.hash"
        self.bt_scanner_path = self.root / "scanner-state.json"
        self.preview_data_dir = self.root / "preview_data"
        self.preview_data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.csv_fortuna_path = self.root / "fortuna_vypis.csv"
        self.csv_tipos_path = self.root / "tipos_vypis.csv"

        _atomic_write_json(
            self.owner_stake_path,
            {"total_stake": 25.0, "execution": dict(DEFAULT_POLICY)},
        )
        env_patch = patch.dict(
            os.environ, {"SUREBET_OWNER_STAKE_FILE": str(self.owner_stake_path)}
        )
        env_patch.start()
        self._patches.append(env_patch)

        # Synthetic 64-hex BetTracker owner key (ephemeral, never committed or logged).
        self.bt_key = secrets.token_hex(32)
        _write_private(
            self.bt_auth_path,
            hashlib.sha256(self.bt_key.encode("ascii")).hexdigest() + "\n",
        )

        self._seed_arb_history()
        self.arb_history = ArbHistory(str(self.arb_history_path), clock=time.time)
        self.arb = _PreviewFixtureArb(self.arb_history, self.owner_stake_path)
        self.coordinator = self._seed_bettracker()
        self._write_statement_csvs()

        self._start_upstream_inspector()
        self.helper = _MockHelperServer()
        self._start_preview_server()

    def _seed_arb_history(self) -> None:
        t0 = time.time() - 10800.0
        start_future = time.time() + 7200.0

        def _rec(
            key: str,
            home: str,
            away: str,
            sport: str,
            league: str,
            profit: float,
            b1: str,
            b2: str,
            first: float,
            last: float,
            *,
            state: str = "active",
            end_cause: str | None = None,
        ) -> dict:
            rec = {
                "key": key,
                "live": False,
                "market": "h2h",
                "label": "Víťaz zápasu",
                "profit": profit,
                "best_profit": profit,
                "stake": 25.0,
                "first_seen": first,
                "active_since": first,
                "last_seen": last,
                "state": state,
                "identity_verified": True,
                "publication_verified": True,
                "settlement": "verified",
                "settlement_status": "compatible",
                "settlement_tiers": {"completed": "verified", "postponement": "different"},
                "revalidation": {
                    "status": "confirmed",
                    "confirmed_profit": round(profit - 0.12, 2),
                    "completed_at": last,
                },
                "event": {
                    "id": f"ev-{key}",
                    "sport": sport,
                    "league": league,
                    "home": home,
                    "away": away,
                    "start": start_future,
                    "live": False,
                },
                "legs": [
                    {
                        "bookmaker": b1,
                        "source": "prematch",
                        "outcome": "home",
                        "fixture": f"h-{b1}",
                        "market_id": "m1",
                        "selection_id": "s1",
                        "market_name": "Víťaz zápasu",
                        "selection_name": home,
                        "price": 2.18,
                        "stake": 12.0,
                    },
                    {
                        "bookmaker": b2,
                        "source": "prematch",
                        "outcome": "away",
                        "fixture": f"h-{b2}",
                        "market_id": "m2",
                        "selection_id": "s2",
                        "market_name": "Víťaz zápasu",
                        "selection_name": away,
                        "price": 2.08,
                        "stake": 13.0,
                    },
                ],
            }
            if end_cause:
                rec["end_cause"] = end_cause
            if state != "active":
                rec["invalid_at"] = last
            return rec

        h = ArbHistory(str(self.arb_history_path), clock=lambda: t0 + 9000.0)
        try:
            # 4 episodes of same icehockey FortunaSK x MonacoBetSK -> episodes_total=4 -> Návrat č. 3!
            for idx in range(4):
                s = t0 + idx * 450.0
                p = round(4.20 + idx * 0.35, 2)
                h.write([("A", "run-1", _rec(
                    "hist:hk-mb", "HC Slovan Bratislava", "HC Košice", "icehockey",
                    "Tipos Extraliga", p, "FortunaSK", "MonacoBetSK", s, s + 20.0
                ), HIST_META)])
                h.write([("A", "run-1", _rec(
                    "hist:hk-mb", "HC Slovan Bratislava", "HC Košice", "icehockey",
                    "Tipos Extraliga", p, "FortunaSK", "MonacoBetSK", s, s + 65.0,
                    state="invalid", end_cause="quote_stale"
                ), HIST_META)])

            # 3 episodes of tennis NikeSK x TipsportSK -> Návrat č. 2
            for idx in range(3):
                s = t0 + 2500.0 + idx * 450.0
                p = round(3.30 + idx * 0.20, 2)
                h.write([("A", "run-1", _rec(
                    "hist:ten-nt", "Novak Djokovic", "Jannik Sinner", "tennis",
                    "ATP Masters", p, "NikeSK", "TipsportSK", s, s + 18.0
                ), HIST_META)])
                h.write([("A", "run-1", _rec(
                    "hist:ten-nt", "Novak Djokovic", "Jannik Sinner", "tennis",
                    "ATP Masters", p, "NikeSK", "TipsportSK", s, s + 55.0,
                    state="invalid", end_cause="price_moved_unprofitable"
                ), HIST_META)])

            # 2 episodes of soccer FortunaSK x Tipos -> Návrat č. 1
            for idx in range(2):
                s = t0 + 5000.0 + idx * 450.0
                h.write([("A", "run-1", _rec(
                    "hist:soc-ft", "Arsenal", "Chelsea", "soccer",
                    "Premier League", 3.65, "FortunaSK", "Tipos", s, s + 20.0
                ), HIST_META)])
                h.write([("A", "run-1", _rec(
                    "hist:soc-ft", "Arsenal", "Chelsea", "soccer",
                    "Premier League", 3.65, "FortunaSK", "Tipos", s, s + 50.0,
                    state="invalid", end_cause="quote_stale"
                ), HIST_META)])
        finally:
            h.close()

    def _seed_bettracker(self) -> Coordinator:
        now_us = int(time.time() * 1_000_000)
        day_us = 86_400_000_000
        bt_migrate(None, self.bt_db_path, now=now_us - 4 * day_us)
        store = Ledger(
            self.bt_db_path,
            now=lambda: int(time.time() * 1_000_000),
            backup_dir=self.bt_backups_dir,
        )

        # Configure 3 accounts (fortuna, tipos, synottip) with distinctive balances
        self.bt_accounts: dict[str, str] = {}
        for book in ("fortuna", "tipos", "synottip"):
            self.bt_accounts[book] = bt_configure(store, book, now_us - 120_000_000)

        def send(action: str, data: dict, *, op_id: str | None = None, ticket_id: str | None = None) -> dict:
            ov = store.read("overview", {})
            exp: dict = {
                "control": ov["control"],
                "accounts": {a["id"]: a["version"] for a in ov["accounts"]},
            }
            if op_id:
                op_row = store.read("operations", {"id": op_id})["items"][0]
                exp["op"] = op_row["version"]
                if ticket_id:
                    tk_row = next(t for t in op_row["tickets"] if t["id"] == ticket_id)
                    exp["ticket"] = tk_row["version"]
            return store.apply("owner", bt_request(action, data, **exp))["detail"]

        def ev(ref: str, ts: int) -> dict:
            return {"type": "account_history", "reference": ref, "at_us": ts}

        # Top up accounts so total available balance is distinctive (~2 700+ EUR)
        for book, extra_minor in (("fortuna", 115000), ("tipos", 74000), ("synottip", 52000)):
            dep_ts = now_us - 3 * day_us + 60_000_000
            send(
                "cash",
                {
                    "account": self.bt_accounts[book],
                    "kind": "deposit",
                    "amount_minor": extra_minor,
                    "effective_us": dep_ts,
                    "evidence": {"type": "account_statement", "reference": f"DEP-{book}", "at_us": dep_ts},
                },
            )

        # Op 1 (Day -2): Settled WIN on Fortuna (+12.00 EUR) — equity peak #1
        t1 = now_us - 2 * day_us
        self._bt_t1_us = t1
        r1 = send(
            "record_external",
            {
                "account": self.bt_accounts["fortuna"],
                "snapshot": {
                    "sport": "soccer",
                    "home": "Liverpool",
                    "away": "Everton",
                    "event_id": "e2e-bt-ev-1",
                    "canonical_market": "btts",
                },
                "native": {
                    "bookmaker": "fortuna",
                    "source": "prematch",
                    "fixture": "fx-bt-f1",
                    "market_id": "m-bt-1",
                    "selection_id": "s-bt-1",
                    "outcome": "yes",
                    "description": "Každý z tímov dá gól › Áno",
                },
                "submission": "accepted",
                "details": {
                    "external_id": "FORT-SYNTH-101",
                    "accepted_minor": 1000,
                    "accepted_odds": "2.2",
                    "accepted_us": t1,
                    "evidence": ev("FORT-SYNTH-101", t1),
                },
            },
        )
        d1 = send(
            "decision",
            {
                "op": r1["op"],
                "ticket": r1["ticket"],
                "result": "won",
                "cost_minor": 1000,
                "decided_us": t1 + 1_800_000_000,
                "evidence": ev("FORT-DEC-101", t1 + 1_800_000_000),
            },
            op_id=r1["op"],
            ticket_id=r1["ticket"],
        )
        send(
            "credit",
            {
                "op": r1["op"],
                "ticket": r1["ticket"],
                "decision_seq": d1["seq"],
                "cost_minor": 1000,
                "gross_minor": 2200,
                "fee_minor": 0,
                "credited_us": t1 + 3_600_000_000,
                "evidence": ev("FORT-CRED-101", t1 + 3_600_000_000),
            },
            op_id=r1["op"],
            ticket_id=r1["ticket"],
        )

        # Op 2 (Day -1): Settled LOSS on Tipos (-6.00 EUR) — real drawdown trough on equity curve!
        t2 = now_us - day_us
        self._bt_t2_us = t2
        r2 = send(
            "record_external",
            {
                "account": self.bt_accounts["tipos"],
                "snapshot": {
                    "sport": "hockey",
                    "home": "HC Slovan",
                    "away": "HC Košice",
                    "event_id": "e2e-bt-ev-2",
                    "canonical_market": "h2h",
                },
                "native": {
                    "bookmaker": "tipos",
                    "source": "prematch",
                    "fixture": "fx-bt-t2",
                    "market_id": "m-bt-2",
                    "selection_id": "s-bt-2",
                    "outcome": "home",
                    "description": "Víťaz zápasu › 1",
                },
                "submission": "accepted",
                "details": {
                    "external_id": "TIPOS-SYNTH-202",
                    "accepted_minor": 600,
                    "accepted_odds": "2.1",
                    "accepted_us": t2,
                    "evidence": ev("TIPOS-SYNTH-202", t2),
                },
            },
        )
        send(
            "decision",
            {
                "op": r2["op"],
                "ticket": r2["ticket"],
                "result": "lost",
                "cost_minor": 600,
                "decided_us": t2 + 1_800_000_000,
                "evidence": ev("TIPOS-DEC-202", t2 + 1_800_000_000),
            },
            op_id=r2["op"],
            ticket_id=r2["ticket"],
        )

        # Op 3 (Today): Settled WIN on Synottip (+9.50 EUR) — daily P/L + 3rd point on equity curve!
        t3 = now_us - 2_400_000_000
        r3 = send(
            "record_external",
            {
                "account": self.bt_accounts["synottip"],
                "snapshot": {
                    "sport": "soccer",
                    "home": "Bayern",
                    "away": "Dortmund",
                    "event_id": "e2e-bt-ev-3",
                    "canonical_market": "btts",
                },
                "native": {
                    "bookmaker": "synottip",
                    "source": "prematch",
                    "fixture": "fx-bt-s3",
                    "market_id": "m-bt-3",
                    "selection_id": "s-bt-3",
                    "outcome": "yes",
                    "description": "Obaja dajú gól › Áno",
                },
                "submission": "accepted",
                "details": {
                    "external_id": "SYNOT-SYNTH-303",
                    "accepted_minor": 1000,
                    "accepted_odds": "1.95",
                    "accepted_us": t3,
                    "evidence": ev("SYNOT-SYNTH-303", t3),
                },
            },
        )
        d3 = send(
            "decision",
            {
                "op": r3["op"],
                "ticket": r3["ticket"],
                "result": "won",
                "cost_minor": 1000,
                "decided_us": t3 + 600_000_000,
                "evidence": ev("SYNOT-DEC-303", t3 + 600_000_000),
            },
            op_id=r3["op"],
            ticket_id=r3["ticket"],
        )
        send(
            "credit",
            {
                "op": r3["op"],
                "ticket": r3["ticket"],
                "decision_seq": d3["seq"],
                "cost_minor": 1000,
                "gross_minor": 1950,
                "fee_minor": 0,
                "credited_us": t3 + 1_200_000_000,
                "evidence": ev("SYNOT-CRED-303", t3 + 1_200_000_000),
            },
            op_id=r3["op"],
            ticket_id=r3["ticket"],
        )

        # Op 4 (Today): Unsettled ticket (won decision, pending credit) ->
        # populates Action Center ("settled_unpaid") AND Attribution ("Nevyhodnotené", never 0,00 €)!
        t4 = now_us - 900_000_000
        r4 = send(
            "record_external",
            {
                "account": self.bt_accounts["fortuna"],
                "snapshot": {
                    "sport": "soccer",
                    "home": "Arsenal",
                    "away": "Chelsea",
                    "event_id": "e2e-bt-ev-4",
                    "canonical_market": "h2h",
                },
                "native": {
                    "bookmaker": "fortuna",
                    "source": "prematch",
                    "fixture": "fx-bt-f4",
                    "market_id": "m-bt-4",
                    "selection_id": "s-bt-4",
                    "outcome": "home",
                    "description": "Výsledok zápasu › 1",
                },
                "submission": "accepted",
                "details": {
                    "external_id": "FORT-SYNTH-404",
                    "accepted_minor": 1200,
                    "accepted_odds": "2.05",
                    "accepted_us": t4,
                    "evidence": ev("FORT-SYNTH-404", t4),
                },
            },
        )
        send(
            "decision",
            {
                "op": r4["op"],
                "ticket": r4["ticket"],
                "result": "won",
                "cost_minor": 1200,
                "decided_us": t4 + 300_000_000,
                "evidence": ev("FORT-DEC-404", t4 + 300_000_000),
            },
            op_id=r4["op"],
            ticket_id=r4["ticket"],
        )

        # Reconcile all accounts freshly so readiness backup + account freshness are realistic
        ov_now = store.read("overview", {})
        rec_ts = int(time.time() * 1_000_000) - 300_000_000
        for acc in ov_now["accounts"]:
            send(
                "reconcile",
                {
                    "account": acc["id"],
                    "statement_minor": acc["cash"],
                    "observed_us": rec_ts,
                    "reason": "e2e výpis",
                    "evidence": {"type": "account_statement", "reference": f"REC-{acc['book']}", "at_us": rec_ts},
                },
            )

        self.bt_scanner_path.write_text(
            json.dumps({"ts": time.time(), "surebets": [], "surebets_count": 0}),
            encoding="utf-8",
        )
        coordinator = Coordinator(store, self.arb, self.bt_scanner_path, bt_guard, time.time)
        coordinator.start()

        # Verify MANUAL_BACKUP_VERIFIED and record expected private wallet balance string
        rd = coordinator.read("readiness", {})
        assert rd["mode_label"] == "MANUAL_BACKUP_VERIFIED", rd
        assert rd["backup"]["verified"] is True, rd
        self.expected_backup_filename = str(rd["backup"]["latest_filename"])

        ov = coordinator.read("overview", {})
        eur_row = next(r for r in ov["totals_by_currency"] if r["currency"] == "EUR")
        self.expected_available_minor = int(eur_row["available"])
        self.expected_available_label = _format_minor_sk(self.expected_available_minor, eur_row["scale"], "EUR")
        self.expected_daily_limit_text = "2 / 4"
        return coordinator

    def _write_statement_csvs(self) -> None:
        tz = ZoneInfo("Europe/Bratislava")
        ts1 = datetime.fromtimestamp(self._bt_t1_us / 1_000_000, tz=tz).strftime("%Y-%m-%d %H:%M")
        ts2 = datetime.fromtimestamp(self._bt_t2_us / 1_000_000, tz=tz).strftime("%Y-%m-%d %H:%M")
        self.csv_fortuna_path.write_text(
            "ticket_id,stake,payout,odds,status,timestamp\n"
            f"FORT-SYNTH-101,10.00,22.00,2.20,won,{ts1}\n",
            encoding="utf-8",
        )
        self.csv_tipos_path.write_text(
            "ticket_id,stake,payout,odds,status,timestamp\n"
            f"TIPOS-SYNTH-202,6.00,0.00,2.10,lost,{ts2}\n",
            encoding="utf-8",
        )

    def _start_upstream_inspector(self) -> None:
        enabled = {bk: BookmakerInfo(bk.lower(), bk, bk, "") for bk in ALL_SEVEN_BOOKS}
        self.hub = hub_mod.Hub(
            [], enabled, clock=time.time, history_dir=str(self.root / "hub_history")
        )
        last_err = None
        for _ in range(5):
            port = _free_port()
            origin = f"http://127.0.0.1:{port}"
            routes = RouteRegistry()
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
            raise RuntimeError(f"Could not bind upstream Inspector server: {last_err}")

        self._prev_guest_origin = bettracker_http._GUEST_ORIGIN
        bettracker_http._GUEST_ORIGIN = self.upstream_origin
        self._upstream_thread = threading.Thread(
            target=self.upstream_server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._upstream_thread.start()

    def _start_preview_server(self) -> None:
        app = redesign_server.AppState(
            self.preview_data_dir,
            self.upstream_origin,
            seed=False,
            preview_tracker=True,
            helper_url=self.helper.url,
        )
        self.preview_server = redesign_server.make_server(app, host="127.0.0.1", port=0)
        _silence_peer_reset(self.preview_server)
        self.preview_port = int(self.preview_server.server_port)
        self.preview_origin = f"http://127.0.0.1:{self.preview_port}"
        self._preview_thread = threading.Thread(
            target=self.preview_server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._preview_thread.start()

    def close(self) -> None:
        for srv in (getattr(self, "preview_server", None), getattr(self, "upstream_server", None)):
            if srv is not None:
                try:
                    srv.shutdown()
                    srv.server_close()
                except Exception:
                    pass
        if hasattr(self, "helper"):
            self.helper.close()
        if hasattr(self, "_prev_guest_origin"):
            bettracker_http._GUEST_ORIGIN = self._prev_guest_origin
        if hasattr(self, "coordinator"):
            self.coordinator.close()
        if hasattr(self, "hub"):
            self.hub.close()
        if hasattr(self, "arb_history"):
            self.arb_history.close()
        for p in reversed(self._patches):
            p.stop()
        self._tmpdir.cleanup()


class Preview18796E2ETest(unittest.TestCase):
    """Headless Chromium E2E tests for all 4 tabs of AG-PREVIEW-18796."""

    SHOT_DIR = os.environ.get("PREVIEW_E2E_SHOTS", "")
    BRAIN_SHOT_DIR = os.environ.get("PREVIEW_E2E_BRAIN_SHOTS", "")

    @classmethod
    def setUpClass(cls) -> None:
        cls.stack = Preview18796E2EStack()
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

    def _new_guarded_page(self, viewport_name: str, *, origin: str | None = None):
        target_origin = origin or self.stack.preview_origin
        vp = VIEWPORTS[viewport_name]
        ctx = self._browser.new_context(
            viewport=vp,
            service_workers="block",
            timezone_id="Europe/Bratislava",
        )
        self.addCleanup(ctx.close)

        external_requests: list[str] = []
        console_errors: list[str] = []
        page_errors: list[str] = []
        bad_responses: list[tuple[int, str]] = []
        requests_log: list[tuple[str, str]] = []

        def guard(route):
            req = route.request
            parsed = urlparse(req.url)
            if req.url.startswith(target_origin + "/") or req.url == target_origin:
                if self.stack.bt_key in req.url:
                    external_requests.append(f"KEY_IN_URL:{req.url}")
                    route.abort()
                    return
                requests_log.append((req.method, parsed.path + (f"?{parsed.query}" if parsed.query else "")))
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

    def _assert_clean_telemetry(self, rec, *, allow_bad_responses: tuple[int, ...] = ()) -> None:
        self.assertEqual(rec.external, [], f"Blocked external requests: {rec.external}")
        self.assertEqual(rec.console_errors, [], f"Console errors: {rec.console_errors}")
        self.assertEqual(rec.page_errors, [], f"Uncaught pageerrors: {rec.page_errors}")
        unexpected = [r for r in rec.bad_responses if r[0] not in allow_bad_responses]
        self.assertEqual(unexpected, [], f"Unexpected 4xx/5xx responses: {unexpected}")

    def _assert_no_horizontal_overflow(self, page, label: str) -> None:
        dims = page.evaluate(
            "() => ({ sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth, iw: window.innerWidth })"
        )
        self.assertLessEqual(
            dims["sw"],
            dims["cw"],
            f"Horizontal overflow on {label}: scrollWidth={dims['sw']} > clientWidth={dims['cw']} (innerWidth={dims['iw']})",
        )

    def _save_shot(self, page, filename: str, *, brain_name: str | None = None, full_page: bool = True) -> None:
        if self.SHOT_DIR:
            out = Path(self.SHOT_DIR)
            out.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(out / filename), full_page=full_page)
        if brain_name and self.BRAIN_SHOT_DIR:
            bout = Path(self.BRAIN_SHOT_DIR)
            bout.mkdir(parents=True, exist_ok=True)
            # Full-window desktop copy
            page.screenshot(path=str(bout / brain_name), full_page=False)

    # ------------------------------------------------------------------ 1. Nav & Leakage
    def test_01_navigation_zero_operator_tab_leakage_and_support_matrix(self) -> None:
        # Verify P2-1 CSP & X-Frame-Options security headers + 7/7 support matrix through preview proxy
        conn = http.client.HTTPConnection("127.0.0.1", self.stack.preview_port, timeout=5)
        try:
            for doc_path in ("/", "/index.html", "/static/preview.html"):
                conn.request("GET", doc_path)
                dres = conn.getresponse()
                dres.read()
                self.assertEqual(dres.status, 200)
                self.assertEqual(dres.getheader("X-Frame-Options"), "DENY")
                csp = dres.getheader("Content-Security-Policy") or ""
                self.assertIn("default-src 'self'", csp)
                self.assertIn("script-src 'self'", csp)
                self.assertIn("frame-ancestors 'none'", csp)
                self.assertIn("form-action 'self'", csp)
            conn.request("GET", "/api/prefill/support-matrix")
            res = conn.getresponse()
            raw = res.read()
            self.assertEqual(res.status, 200, raw)
            matrix = json.loads(raw)
            self.assertIsInstance(matrix, dict)
        finally:
            conn.close()

        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                rec = self._new_guarded_page(vp)
                page = rec.page
                page.goto(f"{self.stack.preview_origin}/", wait_until="networkidle")
                expect(page.locator("#list .offer")).to_have_count(5)

                # Strictly 4 preview tabs, zero operator-tab leakage anywhere in DOM
                nav_texts = [t.strip() for t in page.locator("nav a").all_inner_texts()]
                self.assertEqual(nav_texts, ["Arbitráže", "Archív", "Kalkulačka", "BetTracker"])
                html_text = page.content()
                for forbidden in ("Kvalita zberu", "Prevádzka", "Identita", "Revízia"):
                    self.assertNotIn(forbidden, html_text, f"Operator tab leaked into DOM: {forbidden}")

                # Locked wallet & zero /api/app/balances requests on boot
                expect(page.locator("#wallet")).to_have_attribute("data-locked", "true")
                expect(page.locator("#wallet")).to_contain_text("Zamknuté")
                self.assertNotIn(self.stack.expected_available_label, html_text)
                self.assertFalse(
                    any(path.startswith("/api/app/balances") for _, path in rec.requests),
                    f"Unexpected /api/app/balances request on v2 preview: {rec.requests}",
                )

                self._assert_no_horizontal_overflow(page, f"boot-{vp}")
                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 2. Tab 1 (Arbitráže)
    def test_02_tab1_arbitraze_storno_freshness_settlement_prefill_and_policy(self) -> None:
        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                self.stack.helper.clear_calls()
                rec = self._new_guarded_page(vp)
                page = rec.page
                page.goto(f"{self.stack.preview_origin}/", wait_until="networkidle")
                expect(page.locator("#list .offer")).to_have_count(5)

                # Passive helper status dot -> online
                pill = page.locator("#helperStatusSlot .p-arb-helper-pill")
                expect(pill).to_be_visible()
                expect(pill).to_have_attribute("data-helper-state", "online")
                expect(pill).to_contain_text("Pomocník v20.1")

                # Open Opp 1 (passive 150.34s + FortunaSK x MonacoBetSK + 2-tier warning + Return #3)
                offer_passive = page.locator('#list .offer[data-key="arb:passive-mb-fortuna"]')
                offer_passive.click()
                expect(page.locator("#detail")).to_be_visible()
                expect(page.locator("#match")).to_contain_text("HC Slovan Bratislava")

                # Storno leg order: FortunaSK reordered BEFORE MonacoBetSK
                storno_steps = page.locator("#detail .p-arb-storno-step")
                expect(storno_steps).to_have_count(2)
                expect(storno_steps.nth(0)).to_contain_text("Fortuna")
                expect(storno_steps.nth(0)).to_contain_text("1. podať prvú (storno 10m)")
                expect(storno_steps.nth(1)).to_contain_text("MonacoBet")
                expect(storno_steps.nth(1)).to_contain_text("2. po prijatí")

                leg_cards = page.locator("#detail .breakdown .leg")
                expect(leg_cards).to_have_count(2)
                expect(leg_cards.nth(0)).to_contain_text("1. podať prvú (storno 10m)")
                expect(leg_cards.nth(1)).to_contain_text("2. po prijatí")
                expect(leg_cards.nth(1).locator(".destination")).to_have_text("Odkaz nie je dostupný")

                # R20 freshness badge for passive 150.34s candidate (advances live, zero raw float)
                fresh_badge = page.locator("#detail .p-arb-summary-badges .p-arb-freshness")
                expect(fresh_badge).to_have_attribute("data-freshness-phase", "passive_catalog")
                expect(fresh_badge).to_have_attribute("data-reaction-zone", "waiting")
                expect(fresh_badge).to_have_class(r"p-pill p-tone-neutral p-arb-freshness")
                expect(fresh_badge).to_contain_text(re.compile(r"Čaká na potvrdenie · vek v ponuke 2 m 3[0-5] s"))
                expect(page.locator("#detail .p-arb-banner")).to_have_count(0)

                detail_text = page.locator("#detail").inner_text()
                full_text = page.locator("body").inner_text()
                self.assertNotIn("150.34", full_text)
                self.assertNotIn("kalibrovaná simulácia", full_text.lower())
                self.assertNotIn("> 15 s", detail_text)
                self.assertNotIn(">15s", detail_text)

                # Two-tier settlement warning + Return #3 badge
                settle_badge = page.locator("#detail .p-arb-summary-badges .p-arb-settlement")
                expect(settle_badge).to_have_attribute("data-settlement-status", "postponement_different")
                expect(settle_badge).to_contain_text("Odloženie: odlišné pravidlá")

                ret_badge = page.locator("#detail .p-arb-summary-badges .p-arb-return")
                expect(ret_badge).to_have_attribute("data-return-count", "3")
                expect(ret_badge).to_contain_text("Návrat č. 3")

                # P1-7: Inline calculator leg 0 MUST match Storno leg 1 (Fortuna / HC Slovan Bratislava)
                opt_rows = page.locator("#detail .p-calc-optimizer .calc-row[data-leg-index]")
                expect(opt_rows).to_have_count(2)
                expect(opt_rows.nth(0)).to_have_attribute("data-bookmaker", "FortunaSK")
                expect(opt_rows.nth(0)).to_contain_text("HC Slovan Bratislava")
                expect(opt_rows.nth(1)).to_have_attribute("data-bookmaker", "MonacoBetSK")
                expect(opt_rows.nth(1)).to_contain_text("HC Košice")

                # Check recalc tab leg 1 == FortunaSK (2.18), leg 2 == MonacoBetSK (2.08), then switch back for clean shot
                page.locator('#detail button[data-mode="recalc"]').click()
                expect(page.locator("#detail .p-calc-recalc")).to_be_visible()
                expect(page.locator('#detail .p-calc-recalc select[aria-label="Stávkovka 1. nohy"]')).to_have_value("FortunaSK")
                expect(page.locator('#detail .p-calc-recalc select[aria-label="Stávkovka 2. nohy"]')).to_have_value("MonacoBetSK")
                expect(page.locator('#detail .p-calc-recalc input[aria-label="Kurz 1. nohy"]')).to_have_value("2,18")
                expect(page.locator('#detail .p-calc-recalc input[aria-label="Kurz 2. nohy"]')).to_have_value("2,08")
                page.locator('#detail button[data-mode="optimizer"]').click()

                # P1-2: Passive candidate MUST disable pair & single-leg prefill buttons with zero POSTs
                expect(page.locator("#detail .p-arb-prefill-pair")).to_be_disabled()
                expect(page.locator('#detail .p-arb-prefill-leg[data-bookmaker="MonacoBetSK"]')).to_be_disabled()
                expect(page.locator("#detail .p-arb-prefill-reason")).to_be_visible()
                self.assertEqual(self.stack.helper.snapshot_post_calls(), [])

                self._assert_no_horizontal_overflow(page, f"tab1-passive-{vp}")
                if vp == "desktop":
                    page.locator("#detail").evaluate("el => { el.scrollTop = 0; }")
                    self._save_shot(page, "desktop-arb.png", brain_name="after-desktop-arb.png")
                else:
                    self._save_shot(page, "mobile-arb.png")

                # Mobile back button to return to list before clicking other cards
                if vp == "mobile":
                    page.locator("#detail .back").click()
                    expect(page.locator("#list")).to_be_visible()

                # Confirmed 4s (ok) + FortunaSK -> Tipos storno + /api/arb/leg resolution + enabled prefill
                page.locator('#list .offer[data-key="arb:confirmed-4s-ft"]').click()
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_have_attribute(
                    "data-freshness-phase", "confirmed_window"
                )
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_have_attribute(
                    "data-reaction-zone", "optimal"
                )
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_have_class(
                    r"p-pill p-tone-ok p-arb-freshness"
                )
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_contain_text(
                    re.compile(r"Potvrdené pred [4-9] s · reakčné okno OK")
                )
                expect(page.locator("#detail .p-arb-storno-step").nth(0)).to_contain_text("Fortuna")
                expect(page.locator("#detail .p-arb-storno-step").nth(1)).to_contain_text("Tipos")
                # Tipos leg resolved via GET /api/arb/leg
                expect(page.locator("#detail .breakdown .leg").nth(1).locator(".destination a")).to_have_attribute(
                    "href", "https://tipkurz.etipos.sk/zapas/tipos-8802"
                )

                # Confirmed 2-leg row: BOTH pair prefill & single-leg prefill are ENABLED and hit /hud-pair & /hud
                expect(page.locator("#detail .p-arb-prefill-pair")).to_be_enabled()
                page.locator("#detail .p-arb-prefill-pair").click()
                expect(page.locator("#detail .p-arb-prefill-msg")).to_have_text("ok")

                page.locator('#detail .p-arb-prefill-leg[data-bookmaker="Tipos"]').click()
                expect(page.locator("#detail .p-arb-prefill-msg")).to_have_text("ok")

                helper_posts = self.stack.helper.snapshot_post_calls()
                self.assertGreaterEqual(len(helper_posts), 2)
                pair_call = next(c for c in helper_posts if c["path"] == "/hud-pair")
                leg_call = next(c for c in helper_posts if c["path"] == "/hud")
                self.assertEqual(pair_call["origin"], "http://127.0.0.1:18790")
                self.assertEqual(leg_call["origin"], "http://127.0.0.1:18790")
                self.assertIn("Tipos", [leg[0] for leg in pair_call["body"]["legs"]])
                self.assertEqual(leg_call["body"]["legs"][leg_call["body"]["index"]][0], "Tipos")

                if vp == "mobile":
                    page.locator("#detail .back").click()

                # Confirmed 11.5s (warn / elevated)
                page.locator('#list .offer[data-key="arb:confirmed-12s-nt"]').click()
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_have_attribute(
                    "data-freshness-phase", "confirmed_window"
                )
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_have_attribute(
                    "data-reaction-zone", "elevated"
                )
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_have_class(
                    r"p-pill p-tone-warn p-arb-freshness"
                )
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_contain_text(
                    re.compile(r"Potvrdené pred 1[1-5] s · spomaľuje sa")
                )
                expect(page.locator("#detail .p-arb-banner.p-tone-warn")).to_be_visible()

                if vp == "mobile":
                    page.locator("#detail .back").click()

                # Expired 18s (bad) + P1-2 disabled prefill & suppressed links
                # Note: with merged R20 /freshness.js (66278e85), 15s < age <= 30s publishMax
                # reports phase="confirmed_window" + reaction_zone="expired" + numeric age "(18-29 s > 15 s)".
                page.locator('#list .offer[data-key="arb:expired-18s-sf"]').click()
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_have_attribute(
                    "data-freshness-phase", re.compile(r"^(?:confirmed_window|expired)$")
                )
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_have_attribute(
                    "data-reaction-zone", "expired"
                )
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_have_class(
                    r"p-pill p-tone-bad p-arb-freshness"
                )
                expect(page.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_contain_text(
                    re.compile(r"Potvrdenie vypršalo \((?:(?:1[89]|2[0-9]) s )?> 15 s\) — nutná nová kontrola")
                )
                expect(page.locator("#detail .p-arb-banner.p-tone-bad")).to_contain_text(
                    re.compile(r"(?:1[89]|2[0-9]) s > 15 s")
                )
                expect(page.locator("#detail .p-arb-prefill-pair")).to_be_disabled()
                expect(page.locator("#detail .breakdown .leg").nth(0).locator(".destination")).to_have_text("Odkaz nie je dostupný")

                if vp == "mobile":
                    page.locator("#detail .back").click()

                # 3-leg confirmed row: pair prefill disabled (legs != 2), single-leg allowed
                page.locator('#list .offer[data-key="arb:three-leg-h2h"]').click()
                expect(page.locator("#detail .p-arb-prefill-pair")).to_be_disabled()
                expect(page.locator('#detail .p-arb-prefill-leg[data-bookmaker="FortunaSK"]')).to_be_enabled()

                if vp == "mobile":
                    page.locator("#detail .back").click()

                # Compact filters: Iba 2-nohové hides 3-leg arb; Realizovateľné hides expired non-realizable arb
                two_chip = page.locator("#twoOnlyChip")
                real_chip = page.locator("#realizableChip")
                two_chip.click()
                expect(two_chip).to_have_attribute("aria-pressed", "true")
                expect(page.locator('#list .offer[data-key="arb:three-leg-h2h"]')).to_have_count(0)
                expect(page.locator("#list .offer")).to_have_count(4)

                real_chip.click()
                expect(real_chip).to_have_attribute("aria-pressed", "true")
                expect(page.locator('#list .offer[data-key="arb:expired-18s-sf"]')).to_have_count(0)
                expect(page.locator("#list .offer")).to_have_count(3)

                # Reset quick chips back to all 5
                two_chip.click()
                real_chip.click()
                expect(page.locator("#list .offer")).to_have_count(5)

                # Inline execution policy panel (#policyToggle -> #policyPanel)
                page.locator("#policyToggle").click()
                expect(page.locator("#policyPanel")).to_be_visible()
                expect(page.locator('#policyPanel input[aria-label="Celkový vklad (€)"]')).to_have_value("25")
                expect(page.locator('#policyPanel input[aria-label="Limit na nohu (€)"]')).to_have_value("15")
                expect(page.locator('#policyPanel input[aria-label="Denný limit tiketov"]')).to_have_value("4")
                expect(page.locator('#policyPanel input[aria-label="Aktívne od"]')).to_have_value("08:00")
                expect(page.locator('#policyPanel input[aria-label="Aktívne do"]')).to_have_value("22:00")

                # Opt-in empty-slip & stake-input toggles default OFF, toggleable cleanly
                empty_chk = page.locator('#policyPanel label:has-text("Prázdny tiket") input[type="checkbox"]')
                stake_chk = page.locator('#policyPanel label:has-text("Predvyplnenie vkladu") input[type="checkbox"]')
                expect(empty_chk).not_to_be_checked()
                expect(stake_chk).not_to_be_checked()
                empty_chk.check()
                stake_chk.check()
                expect(empty_chk).to_be_checked()
                expect(stake_chk).to_be_checked()

                self._assert_no_horizontal_overflow(page, f"tab1-policy-{vp}")

                # Save via POST /api/arb/start (verify P1-4 preserves min_profit, then restore daily_limit=4)
                before_starts = len(self.stack.arb.start_calls)
                page.locator('#policyPanel input[aria-label="Denný limit tiketov"]').fill("5")
                page.locator("#policyPanel .p-policy-save").click()
                expect(page.locator("#policyPanel .p-policy-status")).to_have_text("Pravidlá uložené.")
                self.assertEqual(len(self.stack.arb.start_calls), before_starts + 1)
                self.assertEqual(self.stack.arb.start_calls[-1]["raw_min_profit"], 0.5)
                self.assertEqual(self.stack.arb.start_calls[-1]["stake"], 25.0)
                self.assertEqual(self.stack.arb.start_calls[-1]["execution"]["daily_limit"], 5)

                # Restore daily_limit=4 & uncheck opt-in flags cleanly
                page.locator('#policyPanel input[aria-label="Denný limit tiketov"]').fill("4")
                page.locator("#policyPanel .p-policy-save").click()
                expect(page.locator("#policyPanel .p-policy-status")).to_have_text("Pravidlá uložené.")
                empty_chk.uncheck()
                stake_chk.uncheck()

                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 3. Offline Helper
    def test_03_helper_offline_returns_200_reachable_false_zero_errors(self) -> None:
        # Allocate an unbound loopback port so helper connection is immediately refused
        dead_port = _free_port()
        with tempfile.TemporaryDirectory(prefix="preview-offline-helper-") as td:
            app = redesign_server.AppState(
                Path(td).resolve(),
                self.stack.upstream_origin,
                seed=False,
                preview_tracker=True,
                helper_url=f"http://127.0.0.1:{dead_port}",
            )
            srv = redesign_server.make_server(app, host="127.0.0.1", port=0)
            _silence_peer_reset(srv)
            self.addCleanup(srv.server_close)
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
            self.addCleanup(srv.shutdown)
            off_origin = f"http://127.0.0.1:{srv.server_port}"

            # Direct HTTP contract check: GET /api/helper/status -> 200 {reachable: false}
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
            try:
                conn.request("GET", "/api/helper/status")
                res = conn.getresponse()
                body = json.loads(res.read())
                self.assertEqual(res.status, 200)
                self.assertIs(body.get("reachable"), False)
                self.assertEqual(body.get("status"), "offline")
            finally:
                conn.close()

            # Browser check: shows Pomocník offline with ZERO console/page/4xx-5xx errors
            rec = self._new_guarded_page("desktop", origin=off_origin)
            page = rec.page
            page.goto(f"{off_origin}/", wait_until="networkidle")
            pill = page.locator("#helperStatusSlot .p-arb-helper-pill")
            expect(pill).to_be_visible()
            expect(pill).to_have_attribute("data-helper-state", "offline")
            expect(pill).to_contain_text("Pomocník offline")
            self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 4. Tab 2 (Archív)
    def test_04_tab2_archive_scorecard_summary_and_return_badges(self) -> None:
        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                rec = self._new_guarded_page(vp)
                page = rec.page
                page.goto(f"{self.stack.preview_origin}/static/preview.html#archiv", wait_until="networkidle")

                # Fast cached scorecard + arb-analytics summary bar
                summary = page.locator("#archiveSummarySlot .p-arch-summary")
                expect(summary).to_be_visible()
                expect(summary).to_contain_text("Priem. výnos")
                expect(summary).to_contain_text("Overené")
                expect(summary).to_contain_text("Epizódy")
                expect(summary).to_contain_text("MonacoBet")

                # Strictly read-only on Tab 2 (zero POST/PUT requests)
                mutating = [(m, p) for m, p in rec.requests if m not in ("GET", "HEAD")]
                self.assertEqual(mutating, [], f"Tab 2 must be strictly read-only, saw: {mutating}")
                self.assertTrue(
                    any(p.startswith("/api/analytics/scorecard") for _, p in rec.requests),
                    f"Expected /api/analytics/scorecard fetch, saw: {rec.requests}",
                )
                self.assertTrue(
                    any(p == "/api/arb-analytics" for _, p in rec.requests),
                    f"Expected /api/arb-analytics fetch, saw: {rec.requests}",
                )

                # Archive rows show Návrat č. X, MonacoBetSK badge, and icehockey icon cleanly
                expect(page.locator("#list .offer")).to_have_count(3)
                hk_row = page.locator("#list .offer", has_text="HC Slovan Bratislava")
                expect(hk_row).to_be_visible()
                expect(hk_row.locator(".p-arch-return")).to_have_text("Návrat č. 3")
                expect(hk_row.locator('[data-book="monacobet"]')).to_be_visible()
                expect(hk_row.locator(".sport.hockey")).to_be_visible()

                self._assert_no_horizontal_overflow(page, f"tab2-archive-{vp}")
                if vp == "desktop":
                    self._save_shot(page, "desktop-archive.png", brain_name="after-desktop-archive.png")
                else:
                    self._save_shot(page, "mobile-archive.png")
                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 5. Tab 3 (Kalkulačka)
    def test_05_tab3_calculator_classic_2_to_4_legs_and_bigint_recalc(self) -> None:
        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                rec = self._new_guarded_page(vp)
                page = rec.page
                page.goto(f"{self.stack.preview_origin}/static/preview.html#vypocet", wait_until="networkidle")
                calc = page.locator("#calculator")
                expect(calc).to_be_visible()

                # Classic 2-4 leg optimizer
                expect(calc.locator(".p-calc-optimizer")).to_be_visible()
                expect(calc.locator(".p-calc-optimizer .metrics.positive")).to_be_visible()
                leg_count = calc.locator('select[aria-label="Počet výberov"]')
                leg_count.select_option("3")
                expect(calc.locator('.p-calc-optimizer input[aria-label="Kurz 3"]')).to_be_visible()
                calc.locator('.p-calc-optimizer input[aria-label="Kurz 1"]').fill("2.8")
                calc.locator('.p-calc-optimizer input[aria-label="Kurz 2"]').fill("3.6")
                calc.locator('.p-calc-optimizer input[aria-label="Kurz 3"]').fill("4.2")
                expect(calc.locator(".p-calc-optimizer .metrics.positive")).to_be_visible()

                leg_count.select_option("4")
                expect(calc.locator('.p-calc-optimizer input[aria-label="Kurz 4"]')).to_be_visible()
                calc.locator('.p-calc-optimizer input[aria-label="Kurz 4"]').fill("6.0")
                expect(calc.locator(".p-calc-optimizer .metrics")).to_be_visible()
                leg_count.select_option("2")

                # Switch to BigInt reduced-stake & live odds-move recalculator ("Limit / zmena kurzu")
                calc.locator('button[data-mode="recalc"]').click()
                recalc = calc.locator(".p-calc-recalc")
                expect(recalc).to_be_visible()

                book0 = recalc.locator('select[aria-label="Stávkovka 1. nohy"]')
                book1 = recalc.locator('select[aria-label="Stávkovka 2. nohy"]')
                price0 = recalc.locator('input[aria-label="Kurz 1. nohy"]')
                price1 = recalc.locator('input[aria-label="Kurz 2. nohy"]')

                # Case A: Tipos cap 20 € -> 4 € => exact whole-euro leg 2 stake (4 €) & Pokračovať
                recalc.locator('button[data-leg-mode="cap"]').click()
                book0.select_option("Tipos")
                book1.select_option("FortunaSK")
                price0.fill("2,15")
                price1.fill("2,05")
                cap_input = recalc.locator('input[aria-label="Znížený limit 1. nohy (€)"]')
                cap_input.fill("20")
                expect(recalc.locator('.p-calc-verdict[data-verdict="cancel_none"]')).to_be_visible()

                cap_input.fill("4")
                expect(recalc.locator(".p-calc-paired-val")).to_have_text("4 €")
                expect(recalc.locator('.p-calc-verdict[data-verdict="continue"]')).to_contain_text("Pokračovať")
                expect(recalc.locator(".p-calc-verdict")).to_contain_text("+0,20 €")

                self._assert_no_horizontal_overflow(page, f"tab3-calc-cap-{vp}")
                if vp == "desktop":
                    self._save_shot(page, "desktop-calc.png", brain_name="after-desktop-calc.png")
                else:
                    self._save_shot(page, "mobile-calc.png")

                # Case B: Accepted 4.13 € => exact whole-euro leg 2 stake (4 €) & Pokračovať
                recalc.locator('button[data-leg-mode="accepted"]').click()
                acc_input = recalc.locator('input[aria-label="Prijatý vklad 1. nohy (€)"]')
                acc_input.fill("4.13")
                expect(recalc.locator(".p-calc-paired-val")).to_have_text("4 €")
                expect(recalc.locator('.p-calc-verdict[data-verdict="continue"]')).to_contain_text("Pokračovať")
                expect(recalc.locator(".p-calc-verdict")).to_contain_text("+0,07 €")

                # Case C: Live odds move dropping leg 2 (2.05 -> 1.95) => Stornovať 1. nohu
                price1.fill("1,95")
                expect(recalc.locator('.p-calc-verdict[data-verdict="cancel_first"]')).to_contain_text("Stornovať 1. nohu")
                expect(recalc.locator(".p-calc-verdict")).to_contain_text("-0,26 €")

                self._assert_no_horizontal_overflow(page, f"tab3-calc-cancel-{vp}")
                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 6. Tab 4 (BetTracker)
    def test_06_tab4_bettracker_lock_unlock_pro_views_and_complete_wipe(self) -> None:
        private_markers = (
            self.stack.expected_available_label,
            "1 250,00",
            "840,00",
            "FORT-SYNTH-101",
            "TIPOS-SYNTH-202",
            "Bayern – Dortmund",
        )

        for vp in ("desktop", "mobile"):
            with self.subTest(viewport=vp):
                rec = self._new_guarded_page(vp)
                page = rec.page
                page.goto(f"{self.stack.preview_origin}/static/preview.html#tracker", wait_until="networkidle")

                # 1) Initial locked state: zero private balances in DOM & #wallet, zero /api/app/balances
                expect(page.locator('[data-bt-state="locked"]')).to_be_visible()
                expect(page.locator("#wallet")).to_have_attribute("data-locked", "true")
                expect(page.locator("#wallet")).to_contain_text("Zamknuté")
                locked_html = page.content()
                for secret in private_markers:
                    self.assertNotIn(secret, locked_html, f"Private data leaked while locked: {secret}")
                self.assertFalse(
                    any(p.startswith("/api/app/balances") for _, p in rec.requests),
                    f"Must never call /api/app/balances in BetTracker v2 mode: {rec.requests}",
                )
                self._assert_no_horizontal_overflow(page, f"tab4-locked-{vp}")
                if vp == "desktop":
                    self._save_shot(page, "desktop-bt-locked.png")

                # 2) Unlock with synthetic 64-hex key
                key_input = page.locator("#p-bt-key-input")
                key_input.fill(self.stack.bt_key)
                page.locator('.p-bt-unlock-form button[type="submit"]').click()

                expect(page.locator('[data-bt-state="unlocked"]')).to_be_visible()
                expect(page.locator("#p-bt-key-input")).to_have_count(0)

                # MANUAL_BACKUP_VERIFIED + Readiness indicator + daily P/L & daily limit + #wallet
                expect(page.locator('[data-bt-mode="MANUAL_BACKUP_VERIFIED"]')).to_contain_text(
                    "MANUAL_BACKUP_VERIFIED"
                )
                rd_toggle = page.locator(".p-bt-rd-toggle")
                expect(rd_toggle).to_be_visible()
                rd_toggle.click()
                expect(page.locator("#p-bt-readiness-drawer")).to_be_visible()
                expect(page.locator("#p-bt-readiness-drawer")).to_contain_text("Centrum pripravenosti")
                expect(page.locator("#p-bt-readiness-drawer")).to_contain_text(self.stack.expected_backup_filename)
                rd_toggle.click()
                expect(page.locator("#p-bt-readiness-drawer")).to_have_count(0)

                tracker_el = page.locator("#tracker")
                expect(tracker_el).to_contain_text("Denný P/L")
                expect(tracker_el).to_contain_text("+9,50 €")
                expect(tracker_el).to_contain_text("Denný limit")
                expect(tracker_el).to_contain_text(self.stack.expected_daily_limit_text)

                expect(page.locator("#wallet")).to_have_attribute("data-locked", "false")
                expect(page.locator("#wallet")).to_contain_text(self.stack.expected_available_label)

                self._assert_no_horizontal_overflow(page, f"tab4-unlocked-{vp}")
                if vp == "desktop":
                    self._save_shot(page, "desktop-bt-unlocked.png", brain_name="after-desktop-bt.png")
                else:
                    self._save_shot(page, "mobile-bt-unlocked.png")

                # 3) Pro view: Bankroll (SVG equity curve + drawdown)
                page.locator('a[data-bt-view="bt-bankroll"]').click()
                expect(page.locator("#tracker svg.chart")).to_be_visible()
                self.assertGreater(page.locator("#tracker svg.chart path").count(), 0)
                expect(tracker_el).to_contain_text("Aktuálny drawdown")
                expect(tracker_el).to_contain_text("Max. drawdown")
                expect(tracker_el).to_contain_text("Koncentrácia podľa stávkovky")
                self._assert_no_horizontal_overflow(page, f"tab4-bankroll-{vp}")
                if vp == "desktop":
                    self._save_shot(page, "desktop-bt-bankroll.png")

                # 4) Pro view: Nedokončené (action queue, zero auto-retry)
                page.locator('a[data-bt-view="bt-actions"]').click()
                action_card = page.locator('.p-bt-action-card[data-action-category="settled_unpaid"]')
                expect(action_card).to_be_visible()
                expect(tracker_el).to_contain_text("auto-retry")
                for btn_txt in page.locator("#tracker .p-bt-action-card button").all_inner_texts():
                    self.assertNotIn("retry", btn_txt.lower())
                    self.assertNotIn("opakovať", btn_txt.lower())
                self._assert_no_horizontal_overflow(page, f"tab4-actions-{vp}")

                # 5) Pro view: Očak. vs Realita (unsettled rows -> "Nevyhodnotené", never "0,00 €")
                page.locator('a[data-bt-view="bt-attribution"]').click()
                unsettled_row = page.locator('.p-bt-attr-row[data-attr-status="unsettled"]', has_text="Arsenal – Chelsea")
                expect(unsettled_row).to_be_visible()
                expect(unsettled_row).to_contain_text("Nevyhodnotené")
                realita_cell = unsettled_row.locator(".p-bt-attr-metric", has_text="Realita")
                expect(realita_cell).to_contain_text("Nevyhodnotené")
                self.assertNotIn("0,00 €", realita_cell.inner_text())
                expect(page.locator('.p-bt-attr-row[data-attr-status="settled"]').first).to_be_visible()
                self._assert_no_horizontal_overflow(page, f"tab4-attribution-{vp}")

                # 6) Pro view: Výpisy (real CSV preview + manual confirm)
                page.locator('a[data-bt-view="bt-statements"]').click()
                if vp == "desktop":
                    page.locator("#p-bt-stmt-book").select_option("fortuna")
                    page.locator("#p-bt-stmt-file").set_input_files(str(self.stack.csv_fortuna_path))
                else:
                    page.locator("#p-bt-stmt-book").select_option("tipos")
                    page.locator("#p-bt-stmt-file").set_input_files(str(self.stack.csv_tipos_path))
                page.locator('.p-bt-stmt-form button[type="submit"]').click()

                expect(page.locator("#p-bt-stmt-preview")).to_be_visible()
                expect(page.locator('#p-bt-stmt-preview [data-stmt-class="exact_match"]')).to_have_count(1)
                self._assert_no_horizontal_overflow(page, f"tab4-stmt-preview-{vp}")

                page.locator("#p-bt-stmt-preview .p-bt-confirm-bar button.primary").click()
                expect(tracker_el).to_contain_text("Import výpisu bol potvrdený")
                self._assert_no_horizontal_overflow(page, f"tab4-stmt-confirmed-{vp}")

                # 7) Click Zamknúť -> immediate DOM + #wallet wipe back to Zamknuté
                page.locator(".p-bt-lock-btn").click()
                expect(page.locator('[data-bt-state="locked"]')).to_be_visible()
                expect(page.locator("#wallet")).to_have_attribute("data-locked", "true")
                expect(page.locator("#wallet")).to_contain_text("Zamknuté")

                after_lock_html = page.content()
                for secret in private_markers:
                    self.assertNotIn(secret, after_lock_html, f"Private data lingered after lock: {secret}")
                self.assertFalse(
                    any(p.startswith("/api/app/balances") for _, p in rec.requests),
                    f"Unexpected /api/app/balances request during BetTracker v2 flow: {rec.requests}",
                )

                self._assert_no_horizontal_overflow(page, f"tab4-relocked-{vp}")
                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 7. AG-REVIEW P1 Gates & Lifecycle
    def test_07_ag_review_prefill_gates_monacobet_confirmed_running_false_and_live_expiry(self) -> None:
        base_start = time.time() + 7200.0

        def _make_state(mode: str) -> dict:
            now = time.time()
            if mode == "stopped":
                return {
                    "now": now,
                    "running": False,
                    "error": None,
                    "params": {"min_profit": 0.5, "stake": 25.0},
                    "counts": {"prematch": 0, "live": 0},
                    "opportunities": [],
                    "pending": [],
                }
            if mode == "expiring":
                exp_at = now + 0.9
                return {
                    "now": now,
                    "running": True,
                    "error": None,
                    "params": {"min_profit": 0.5, "stake": 25.0},
                    "counts": {"prematch": 1, "live": 0},
                    "opportunities": [{
                        "key": "arb:expiring-soon",
                        "live": False,
                        "state": "active",
                        "market": "h2h",
                        "canonical_market": "h2h",
                        "label": "Víťaz zápasu",
                        "payout_basis": "market_outcomes",
                        "profit": 3.5,
                        "first_seen": now - 20.0,
                        "active_since": now - 20.0,
                        "confirmed_at": now - 3.0,
                        "actionable": True,
                        "actionable_until": exp_at,
                        "identity_verified": True,
                        "settlement": "verified",
                        "settlement_status": "compatible",
                        "settlement_tiers": {"completed": "verified", "postponement": "verified"},
                        "revalidation": {"status": "confirmed", "quotes_fresh": True, "completed_at": now - 3.0},
                        "event": {"id": "ev-exp", "sport": "soccer", "league": "Test", "home": "A", "away": "B", "start": base_start, "live": False},
                        "legs": [
                            {
                                "bookmaker": "FortunaSK", "source": "prematch", "fixture": "ufo:mtch:e1",
                                "market_id": "m1", "selection_id": "s1", "outcome": "home", "price": 2.15, "stake": 12.0,
                                "updated": now - 3.0, "confirmed_at": now - 3.0,
                                "event_name": "A - B", "market_name": "Víťaz zápasu", "selection_name": "A",
                                "native_start": base_start, "native_competition": "Test",
                                "deep_link": {"schema": "surebet-deeplink/1", "bookmaker": "FortunaSK",
                                              "event_url": "https://www.ifortuna.sk/stavkovanie/futbal/a-b",
                                              "capabilities": {"event_link": True}},
                            },
                            {
                                "bookmaker": "Tipos", "source": "prematch", "fixture": "9001",
                                "market_id": "m2", "selection_id": "s2", "outcome": "away", "price": 2.05, "stake": 13.0,
                                "updated": now - 3.0, "confirmed_at": now - 3.0,
                                "event_name": "A - B", "market_name": "Víťaz zápasu", "selection_name": "B",
                                "native_start": base_start, "native_competition": "Test",
                            },
                        ],
                    }],
                    "pending": [],
                }
            # Default "gates": confirmed MonacoBetSK x FortunaSK + pending + incompatible + invalidated
            return {
                "now": now,
                "running": True,
                "error": None,
                "params": {"min_profit": 0.5, "stake": 25.0},
                "counts": {"prematch": 4, "live": 0},
                "opportunities": [
                    {
                        "key": "arb:confirmed-mb",
                        "live": False,
                        "state": "active",
                        "market": "h2h",
                        "canonical_market": "h2h",
                        "label": "Víťaz zápasu",
                        "payout_basis": "market_outcomes",
                        "profit": 4.5,
                        "first_seen": now - 30.0,
                        "active_since": now - 30.0,
                        "confirmed_at": now - 3.0,
                        "actionable": True,
                        "actionable_until": now + 27.0,
                        "identity_verified": True,
                        "settlement": "verified",
                        "settlement_status": "compatible",
                        "settlement_tiers": {"completed": "verified", "postponement": "verified"},
                        "revalidation": {"status": "confirmed", "quotes_fresh": True, "completed_at": now - 3.0},
                        "event": {"id": "ev-mb", "sport": "icehockey", "league": "Extraliga", "home": "Slovan", "away": "Nitra", "start": base_start, "live": False},
                        "legs": [
                            {
                                "bookmaker": "MonacoBetSK", "source": "prematch", "fixture": "mb-701",
                                "market_id": "mb-m-7", "selection_id": "mb-s-7", "outcome": "away", "price": 2.1, "stake": 13.0,
                                "updated": now - 3.0, "confirmed_at": now - 3.0,
                                "event_name": "Slovan - Nitra", "market_name": "Víťaz zápasu", "selection_name": "Nitra",
                                "native_start": base_start, "native_competition": "",
                                "deep_link": {"schema": "surebet-deeplink/1", "bookmaker": "MonacoBetSK",
                                              "event_url": None, "capabilities": {"event_link": False}},
                            },
                            {
                                "bookmaker": "FortunaSK", "source": "prematch", "fixture": "ufo:mtch:mb7",
                                "market_id": "ufo:mkt:mb7", "selection_id": "ufo:opt:mb7-1", "outcome": "home", "price": 2.15, "stake": 12.0,
                                "updated": now - 3.0, "confirmed_at": now - 3.0,
                                "event_name": "Slovan - Nitra", "market_name": "Víťaz zápasu", "selection_name": "Slovan",
                                "native_start": base_start, "native_competition": "",
                                "deep_link": {"schema": "surebet-deeplink/1", "bookmaker": "FortunaSK",
                                              "event_url": "https://www.ifortuna.sk/stavkovanie/hokej/slovan-nitra",
                                              "capabilities": {"event_link": True}},
                            },
                        ],
                    },
                    {
                        "key": "arb:blocked-pending",
                        "live": False,
                        "state": "pending",
                        "market": "h2h",
                        "label": "Víťaz zápasu",
                        "payout_basis": "market_outcomes",
                        "profit": 3.2,
                        "first_seen": now - 25.0,
                        "active_since": now - 25.0,
                        "actionable": False,
                        "identity_verified": False,
                        "settlement": "unverified",
                        "revalidation": {"status": "detected"},
                        "event": {"id": "ev-p", "sport": "soccer", "league": "Liga", "home": "PendA", "away": "PendB", "start": base_start, "live": False},
                        "legs": [
                            {"bookmaker": "FortunaSK", "source": "prematch", "fixture": "pend-1", "market_id": "m1", "selection_id": "s1",
                             "outcome": "home", "price": 2.1, "stake": 12.0, "updated": now - 20.0,
                             "event_name": "PendA - PendB", "market_name": "Víťaz", "selection_name": "PendA", "native_start": base_start},
                            {"bookmaker": "Tipos", "source": "prematch", "fixture": "pend-2", "market_id": "m2", "selection_id": "s2",
                             "outcome": "away", "price": 2.1, "stake": 13.0, "updated": now - 20.0,
                             "event_name": "PendA - PendB", "market_name": "Víťaz", "selection_name": "PendB", "native_start": base_start},
                        ],
                    },
                    {
                        "key": "arb:blocked-incompatible",
                        "live": False,
                        "state": "active",
                        "market": "h2h",
                        "label": "Víťaz zápasu",
                        "payout_basis": "market_outcomes",
                        "profit": 3.1,
                        "first_seen": now - 24.0,
                        "active_since": now - 24.0,
                        "confirmed_at": now - 3.0,
                        "actionable": True,
                        "actionable_until": now + 27.0,
                        "identity_verified": True,
                        "settlement": "incompatible",
                        "settlement_status": "incompatible",
                        "settlement_tiers": {"completed": "incompatible", "postponement": "different"},
                        "revalidation": {"status": "confirmed", "quotes_fresh": True, "completed_at": now - 3.0},
                        "event": {"id": "ev-inc", "sport": "soccer", "league": "Liga", "home": "IncA", "away": "IncB", "start": base_start, "live": False},
                        "legs": [
                            {"bookmaker": "FortunaSK", "source": "prematch", "fixture": "inc-1", "market_id": "m1", "selection_id": "s1",
                             "outcome": "home", "price": 2.1, "stake": 12.0, "updated": now - 3.0, "confirmed_at": now - 3.0,
                             "event_name": "IncA - IncB", "market_name": "Víťaz", "selection_name": "IncA", "native_start": base_start},
                            {"bookmaker": "Tipos", "source": "prematch", "fixture": "inc-2", "market_id": "m2", "selection_id": "s2",
                             "outcome": "away", "price": 2.1, "stake": 13.0, "updated": now - 3.0, "confirmed_at": now - 3.0,
                             "event_name": "IncA - IncB", "market_name": "Víťaz", "selection_name": "IncB", "native_start": base_start},
                        ],
                    },
                    {
                        "key": "arb:blocked-invalidated",
                        "live": False,
                        "state": "active",
                        "market": "h2h",
                        "label": "Víťaz zápasu",
                        "payout_basis": "market_outcomes",
                        "profit": 3.0,
                        "first_seen": now - 23.0,
                        "active_since": now - 23.0,
                        "actionable": False,
                        "identity_verified": True,
                        "settlement": "verified",
                        "revalidation": {"status": "invalidated"},
                        "event": {"id": "ev-inv", "sport": "soccer", "league": "Liga", "home": "InvA", "away": "InvB", "start": base_start, "live": False},
                        "legs": [
                            {"bookmaker": "FortunaSK", "source": "prematch", "fixture": "inv-1", "market_id": "m1", "selection_id": "s1",
                             "outcome": "home", "price": 2.1, "stake": 12.0, "updated": now - 10.0,
                             "event_name": "InvA - InvB", "market_name": "Víťaz", "selection_name": "InvA", "native_start": base_start},
                            {"bookmaker": "Tipos", "source": "prematch", "fixture": "inv-2", "market_id": "m2", "selection_id": "s2",
                             "outcome": "away", "price": 2.1, "stake": 13.0, "updated": now - 10.0,
                             "event_name": "InvA - InvB", "market_name": "Víťaz", "selection_name": "InvB", "native_start": base_start},
                        ],
                    },
                ],
                "pending": [],
            }

        try:
            # (a) Confirmed MonacoBetSK (event_url: null) prefill + blocked states (pending / incompatible / invalidated)
            self.stack.helper.clear_calls()
            self.stack.arb.state_override = lambda: _make_state("gates")
            rec = self._new_guarded_page("desktop")
            page = rec.page
            page.goto(f"{self.stack.preview_origin}/", wait_until="networkidle")
            expect(page.locator("#list .offer")).to_have_count(4)

            page.locator('#list .offer[data-key="arb:confirmed-mb"]').click()
            expect(page.locator("#detail .p-arb-prefill-pair")).to_be_enabled()
            page.locator("#detail .p-arb-prefill-pair").click()
            expect(page.locator("#detail .p-arb-prefill-msg")).to_have_text("ok")
            page.locator('#detail .p-arb-prefill-leg[data-bookmaker="MonacoBetSK"]').click()
            expect(page.locator("#detail .p-arb-prefill-msg")).to_have_text("ok")
            posts = self.stack.helper.snapshot_post_calls()
            pair_call = next(c for c in posts if c["path"] == "/hud-pair")
            leg_call = next(c for c in posts if c["path"] == "/hud")
            self.assertEqual(pair_call["body"]["legs"][0][11], "")
            self.assertEqual(leg_call["body"]["legs"][leg_call["body"]["index"]][0], "MonacoBetSK")

            # Blocked rows MUST disable prefill AND suppress eventLink without calling /api/arb/leg
            self.stack.arb.leg_calls.clear()
            for key in ("arb:blocked-pending", "arb:blocked-incompatible", "arb:blocked-invalidated"):
                page.locator(f'#list .offer[data-key="{key}"]').click()
                expect(page.locator("#detail .p-arb-prefill-pair")).to_be_disabled()
                for leg_btn in page.locator("#detail .p-arb-prefill-leg").all():
                    expect(leg_btn).to_be_disabled()
                for dest in page.locator("#detail .breakdown .leg .destination").all():
                    expect(dest).to_have_text("Odkaz nie je dostupný")
            self.assertEqual(self.stack.arb.leg_calls, [], "Blocked rows must never query /api/arb/leg")
            self._assert_clean_telemetry(rec)

            # (b) P1-5: running=False & empty opportunities -> 'unavailable' (NOT 'empty')
            self.stack.arb.state_override = lambda: _make_state("stopped")
            rec_stop = self._new_guarded_page("desktop")
            p_stop = rec_stop.page
            p_stop.goto(f"{self.stack.preview_origin}/", wait_until="networkidle")
            expect(p_stop.locator("#notice")).to_be_visible()
            expect(p_stop.locator("#notice")).to_have_attribute("data-state", "unavailable")
            expect(p_stop.locator("#notice")).to_contain_text("Aktuálne kurzy sa nepodarilo overiť")
            expect(p_stop.locator("#stamp")).to_contain_text("Bez aktuálnych údajov")
            self._assert_clean_telemetry(rec_stop)

            # (c) P1-5: Live expiry timer transitions confirmed -> expired WITHOUT polling and disables controls
            self.stack.arb.state_override = lambda: _make_state("expiring")
            rec_exp = self._new_guarded_page("desktop")
            p_exp = rec_exp.page
            p_exp.goto(f"{self.stack.preview_origin}/", wait_until="networkidle")
            expect(p_exp.locator("#detail .p-arb-prefill-pair")).to_be_enabled()
            expect(p_exp.locator("#detail .breakdown .leg").nth(0).locator(".destination a")).to_be_visible()
            # Wait for client-side expiry timer (actionable_until was now + 0.9s) to auto-rebuild detail!
            expect(p_exp.locator("#detail .p-arb-summary-badges .p-arb-freshness")).to_have_attribute(
                "data-freshness-phase", "expired", timeout=4000
            )
            expect(p_exp.locator("#detail .p-arb-prefill-pair")).to_be_disabled()
            expect(p_exp.locator("#detail .breakdown .leg").nth(0).locator(".destination")).to_have_text("Odkaz nie je dostupný")
            self._assert_clean_telemetry(rec_exp)
        finally:
            self.stack.arb.state_override = None


if __name__ == "__main__":
    unittest.main(verbosity=2)
