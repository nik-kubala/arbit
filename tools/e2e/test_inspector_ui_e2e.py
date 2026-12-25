"""Full-stack offline Chromium E2E test suite for Inspector and BetTracker UI.

Boots a real, strictly isolated local Inspector + BetTracker HTTP server on
127.0.0.1 backed ONLY by fresh temporary SQLite databases (Registry, ArbHistory,
ReviewQueue, BetTracker v2 Ledger) and a temporary owner_stake.json file.

Network policy:
- Chromium is launched with `--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1`
  and every browser context installs a reject-all `context.route("**/*", ...)`
  handler that aborts any request outside the isolated test server origin and
  fails the test if any external request is ever attempted.
- Zero external network egress, zero live bookmakers, zero proxmox2, zero
  Telegram, zero real SQLite stores, zero real user Chrome profiles, and ZERO
  auto-betting / fake BetTracker command writes during UI tests.

Run:
    python3 -m unittest -v tools/e2e/test_inspector_ui_e2e.py
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright

from surebet import config, execution_policy, match_profiles, settlement as settlement_mod
from surebet import settlement_tiers as settlement_tiers_mod
from surebet.identity import exact_name
from surebet.ingestion import contract, refresh as refresh_mod
from surebet.ingestion.adapter import BookmakerInfo
from surebet.ingestion.contract import (
    Batch,
    Fixture,
    Health,
    Market,
    Selection,
    Semantics,
)
from surebet.ingestion.store import OddsStore
from surebet.ingestion.transport.proxy import ProxyConfigStore, register_proxy_routes
from surebet.inspector import arb as arb_mod
from surebet.inspector import bettracker_http, hub as hub_mod, revalidator as reval_mod
from surebet.inspector.arb_history import ArbHistory
from surebet.inspector.devsource import DevSource
from surebet.inspector.bettracker import Coordinator, register_bettracker_routes
from surebet.inspector.bettracker_test_server import _guard as bt_guard, _write_private
from surebet.inspector.outages import OutageMonitor, register_outage_routes
from surebet.inspector.overlap_export import OverlapProducer, register_overlap_route
from surebet.inspector.redesign.bettracker_schema import migrate as bt_migrate
from surebet.inspector.redesign.bettracker_store import Ledger
from surebet.inspector.server import RouteRegistry, make_server
from surebet.inspector.tests_betproof import make_selection
from surebet.inspector.tests_bettracker_v2 import configure as bt_configure, request as bt_request
from surebet.match_store import MatchStore
from surebet.review_queue import ReviewQueue, register_review_routes

VIEWPORTS = {
    "desktop": {"width": 1440, "height": 900},
    "mobile": {"width": 390, "height": 844},
}

DEFAULT_R16_POLICY = {
    "leg_limit": 15,
    "daily_limit": 4,
    "daily_cap": 0,
    "start": "08:00",
    "end": "22:00",
    "spacing": 0,
    "two_only": True,
}

HIST_META = {
    "profile": {"name": "e2e-prod", "version": 1, "digest": "e2e0001"},
    "config_revision": 1,
    "input": {"seq": 1, "digest": "in0001", "at": 1765795200.0},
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


def _css_attr(name: str, value: str) -> str:
    return f"[{name}={json.dumps(value)}]"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class _LocalOddsExport:
    """Tiny local /odds/v1 export + /odds/v1/refresh endpoint on 127.0.0.1:0."""

    def __init__(self, dev: DevSource, on_refresh):
        self.dev = dev
        self.on_refresh = on_refresh
        self.refresh_calls: list[dict] = []

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def _send(self, code: int, obj) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/odds/v1/sources":
                    return self._send(
                        200,
                        [
                            {"bookmaker": v.bookmaker, "source": v.source}
                            for v in outer.dev.store.sources()
                        ],
                    )
                if self.path.startswith("/odds/v1/changes"):
                    q = parse_qs(urlparse(self.path).query)
                    bk, src = q["bookmaker"][0], q["source"][0]
                    epoch = q.get("epoch", [None])[0]
                    after = q.get("after", [None])[0]
                    after_i = int(after) if after not in (None, "") else None
                    batch = outer.dev.store.changes(
                        bk, src, epoch=epoch, after=after_i, market_level=True
                    )
                    if batch is None:
                        return self._send(404, {"error": "unknown_source"})
                    return self._send(200, contract.to_json(batch))
                return self._send(404, {"error": "not_found"})

            def do_POST(self):
                if self.path == "/odds/v1/refresh":
                    n = int(self.headers.get("Content-Length") or "0")
                    body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                    req = refresh_mod.RefreshRequest.from_json(body)
                    outer.refresh_calls.append(
                        {"bookmaker": req.bookmaker, "fixture_id": req.fixture_id}
                    )
                    return self._send(200, outer.on_refresh(req).to_json())
                return self._send(404, {"error": "not_found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class IsolatedInspectorStack:
    """Boots a real local Inspector + BetTracker server in an isolated temp dir."""

    def __init__(self):
        # Resolve macOS /var -> /private/var symlink so BetTracker schema path checks pass.
        self._tmpdir = tempfile.TemporaryDirectory(prefix="inspector-ui-e2e-")
        self.root = Path(self._tmpdir.name).resolve()
        os.chmod(self.root, 0o700)

        self.now_base = time.time()
        self.start_at = self.now_base + 7200.0
        self._seq = 100
        self._patches: list = []

        self.owner_stake_path = self.root / "owner_stake.json"
        self.registry_path = self.root / "registry.sqlite3"
        self.profiles_path = self.root / "match_profiles.json"
        self.history_dir = self.root / "history"
        self.history_dir.mkdir(parents=True, exist_ok=True)
        self.arb_history_path = self.root / "arb_history.sqlite3"
        self.review_db_path = self.root / "review_queue.sqlite3"
        self.proxies_path = self.root / "proxies.json"
        self.outages_path = self.root / "outage_incidents.json"
        self.overlap_path = self.root / "overlap.json"
        self.bt_db_path = self.root / "bettracker.db"
        self.bt_backups_dir = self.root / "bt_backups"
        self.bt_backups_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.bt_auth_path = self.root / "owner.hash"
        self.bt_scanner_path = self.root / "scanner-state.json"

        # Seed initial R16 policy file.
        self.owner_stake_path.write_text(
            json.dumps({"total_stake": 25.0, "execution": dict(DEFAULT_R16_POLICY)}),
            encoding="utf-8",
        )

        # Ephemeral synthetic BetTracker owner key (never logged or saved outside tmp).
        self.bt_key = secrets.token_hex(32)
        _write_private(
            self.bt_auth_path,
            hashlib.sha256(self.bt_key.encode("ascii")).hexdigest() + "\n",
        )

        self._seed_match_store()
        self._build_fixtures_and_export()
        self._seed_arb_history()
        self._start_inspector_and_bettracker()

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _snap(self, bk: str, src: str, fixtures: tuple[Fixture, ...], at: float) -> Batch:
        return Batch(
            bookmaker=bk,
            source=src,
            epoch="e2e-ep1",
            seq=self._next_seq(),
            kind=contract.SNAPSHOT,
            at=at,
            health=Health(True, "connected", (), ttl=600.0),
            fixtures=fixtures,
        )

    def _seed_match_store(self) -> None:
        ms = MatchStore(str(self.registry_path))
        try:
            books = ("FortunaSK", "NikeSK", "Tipos", "Synottip")
            competitions = [
                ("soccer", "Premier League", "premier-league"),
                ("soccer", "Niké liga", "nike-liga"),
                ("handball", "Handball League", "handball-league"),
                ("basketball", "EuroLeague", "euroleague"),
            ]
            participants = [
                ("soccer", "Arsenal"),
                ("soccer", "Chelsea"),
                ("soccer", "Slovan Bratislava"),
                ("soccer", "Spartak Trnava"),
                ("handball", "Viking TIF"),
                ("handball", "Elverum"),
                ("basketball", "Real Madrid"),
                ("basketball", "Barcelona"),
            ]
            for book in books:
                for sport, native_comp, canon_comp in competitions:
                    ms.record_verified_binding(
                        "competition",
                        book,
                        "prematch",
                        sport,
                        exact_name(native_comp),
                        canon_comp,
                        provenance="Offline E2E fixture",
                        author="e2e",
                    )
                for sport, team in participants:
                    norm = exact_name(team)
                    ms.record_verified_binding(
                        "participant",
                        book,
                        "prematch",
                        sport,
                        norm,
                        norm,
                        provenance="Offline E2E fixture",
                        author="e2e",
                    )
        finally:
            ms.close()

    def _make_book_fixtures(self, now: float) -> dict[str, tuple[Fixture, ...]]:
        s = self.start_at

        # 1) Strictly verified two-tier compatible soccer BTTS (FortunaSK + Synottip)
        btts_sem = Semantics(family="btts", way=2, period="match", scope="regulation")
        m_btts_f = Market(
            id="ufo:mkt:btts1-01",
            name="Každý z tímov dá gól",
            type_id="ufo:mtyp:00-1c",
            status="open",
            semantics=btts_sem,
            selections=(
                Selection("ufo:opt:btts1-01-y", "Áno", 2.22, "open", "yes"),
                Selection("ufo:opt:btts1-01-n", "Nie", 1.72, "open", "no"),
            ),
            observed_at=now,
            confirmed_at=now,
        )
        fx_btts_f = Fixture(
            id="ufo:mtch:btts1",
            name="Arsenal - Chelsea",
            sport_raw="soccer",
            confirmed_at=now,
            max_age=300.0,
            markets=(m_btts_f,),
            sport="soccer",
            competition="Premier League",
            home="Arsenal",
            away="Chelsea",
            start=s,
            live=False,
            status="open",
            refs={"sportradar": "sr-btts-1"},
            url="https://www.ifortuna.sk/stavkovanie/futbal/anglicko/premier-league/arsenal-chelsea?filter=all&tab=offer",
        )
        m_btts_s = Market(
            id="90011",
            name="Obaja dajú gól",
            type_id="36",
            status="open",
            semantics=btts_sem,
            selections=(
                Selection("900111", "Áno", 1.74, "open", "yes"),
                Selection("900112", "Nie", 2.18, "open", "no"),
            ),
            observed_at=now,
            confirmed_at=now,
        )
        fx_btts_s = Fixture(
            id="70011",
            name="Arsenal - Chelsea",
            sport_raw="soccer",
            confirmed_at=now,
            max_age=300.0,
            markets=(m_btts_s,),
            sport="soccer",
            competition="Premier League",
            home="Arsenal",
            away="Chelsea",
            start=s,
            live=False,
            status="open",
            refs={"synottip-statistics": "sr-btts-1"},
            url="https://sport.synottip.sk/zapas/70011cxx1",
        )

        # 2) Two-tier warning case (real settlement_tiers: completed=verified, postponement=different)
        #    Handball totals 62.5: FortunaSK (D+1) vs Tipos (D+2)
        hb_sem = Semantics(
            family="totals",
            way=2,
            period="match",
            scope="regulation",
            unit="goals",
            line=62.5,
        )
        m_hb_f = Market(
            id="ufo:mkt:hb1-05",
            name="Počet gólov v zápase 62.5",
            type_id="ufo:mtyp:0y-05",
            status="open",
            semantics=hb_sem,
            selections=(
                Selection("ufo:opt:hb1-05-o", "Viac ako 62.5", 1.82, "open", "over"),
                Selection("ufo:opt:hb1-05-u", "Menej ako 62.5", 2.20, "open", "under"),
            ),
            observed_at=now,
            confirmed_at=now,
        )
        fx_hb_f = Fixture(
            id="ufo:mtch:hb1",
            name="Viking TIF - Elverum",
            sport_raw="handball",
            confirmed_at=now,
            max_age=300.0,
            markets=(m_hb_f,),
            sport="handball",
            competition="Handball League",
            home="Viking TIF",
            away="Elverum",
            start=s + 600,
            live=False,
            status="open",
            refs={"sportradar": "sr-hb-1"},
            url="https://www.ifortuna.sk/stavkovanie/hadzana/norsko/handball-league/viking-elverum?filter=all&tab=offer",
        )
        m_hb_t = Market(
            id="25001",
            name="Celkový počet gólov",
            type_id="25",
            status="open",
            semantics=hb_sem,
            selections=(
                Selection("250011", "Nad (62.5)", 2.16, "open", "over"),
                Selection("250012", "Pod (62.5)", 1.78, "open", "under"),
            ),
            observed_at=now,
            confirmed_at=now,
        )
        fx_hb_t = Fixture(
            id="80011",
            name="Viking TIF - Elverum",
            sport_raw="handball",
            confirmed_at=now,
            max_age=300.0,
            markets=(m_hb_t,),
            sport="handball",
            competition="Handball League",
            home="Viking TIF",
            away="Elverum",
            start=s + 600,
            live=False,
            status="open",
            refs={"sportradar": "sr-hb-1"},
            url="https://tipkurz.etipos.sk/zapas/80011cxx1",
        )

        # 3) Incompatible settlement case: Basketball totals 178.5 (FortunaSK + NikeSK)
        bb_sem = Semantics(
            family="totals",
            way=2,
            period="match",
            scope="overtime",
            unit="points",
            line=178.5,
        )
        m_bb_f = Market(
            id="ufo:mkt:bb1-07",
            name="Počet bodov (vrátane predĺženia) 178.5",
            type_id="ufo:mtyp:0i-07",
            status="open",
            semantics=bb_sem,
            selections=(
                Selection("ufo:opt:bb1-07-o", "Viac ako 178.5", 2.18, "open", "over"),
                Selection("ufo:opt:bb1-07-u", "Menej ako 178.5", 1.78, "open", "under"),
            ),
            observed_at=now,
            confirmed_at=now,
        )
        fx_bb_f = Fixture(
            id="ufo:mtch:bb1",
            name="Real Madrid - Barcelona",
            sport_raw="basketball",
            confirmed_at=now,
            max_age=300.0,
            markets=(m_bb_f,),
            sport="basketball",
            competition="EuroLeague",
            home="Real Madrid",
            away="Barcelona",
            start=s + 1200,
            live=False,
            status="open",
            refs={"sportradar": "sr-bb-1"},
            url="https://www.ifortuna.sk/stavkovanie/basketbal/europa/euroleague/real-barcelona?filter=all&tab=offer",
        )
        m_bb_n = Market(
            id="312601",
            name="Real Madrid-Barcelona: Počet bodov vrátane predĺženia",
            type_id="3126",
            status="open",
            semantics=bb_sem,
            selections=(
                Selection("3126011", "Viac ako 178.5", 1.79, "open", "over"),
                Selection("3126012", "Menej ako 178.5", 2.15, "open", "under"),
            ),
            observed_at=now,
            confirmed_at=now,
        )
        fx_bb_n = Fixture(
            id="60011",
            name="Real Madrid - Barcelona",
            sport_raw="basketball",
            confirmed_at=now,
            max_age=300.0,
            markets=(m_bb_n,),
            sport="basketball",
            competition="EuroLeague",
            home="Real Madrid",
            away="Barcelona",
            start=s + 1200,
            live=False,
            status="open",
            refs={"nike-betradar": "sr-bb-1"},
            url="https://www.nike.sk/tipovanie/zapas/60011",
        )

        # 4) 3-way Duplicate-bookmaker top combo + Feasible distinct-bookmaker alternative!
        #    Slovan Bratislava - Spartak Trnava (soccer h2h):
        #    Top combo: FortunaSK home (2.75) + Tipos draw (3.85) + Tipos away (4.60) [DUPLICATE Tipos!]
        #    Feasible alt: FortunaSK home (2.75) + NikeSK draw (3.65) + Tipos away (4.60) [3 DISTINCT BOOKS!]
        h2h_sem = Semantics(family="winner", way=3, period="match", scope="regulation")
        m_dup_f = Market(
            id="ufo:mkt:dup1-00",
            name="Výsledok zápasu",
            type_id="ufo:mtyp:00-00",
            status="open",
            semantics=h2h_sem,
            selections=(
                Selection("ufo:opt:dup1-00-1", "1", 2.75, "open", "home"),
                Selection("ufo:opt:dup1-00-0", "0", 3.20, "open", "draw"),
                Selection("ufo:opt:dup1-00-2", "2", 3.50, "open", "away"),
            ),
            observed_at=now,
            confirmed_at=now,
        )
        fx_dup_f = Fixture(
            id="ufo:mtch:dup1",
            name="Slovan Bratislava - Spartak Trnava",
            sport_raw="soccer",
            confirmed_at=now,
            max_age=300.0,
            markets=(m_dup_f,),
            sport="soccer",
            competition="Niké liga",
            home="Slovan Bratislava",
            away="Spartak Trnava",
            start=s + 1800,
            live=False,
            status="open",
            refs={"sportradar": "sr-dup-1"},
            url="https://www.ifortuna.sk/stavkovanie/futbal/slovensko/nike-liga/slovan-spartak?filter=all&tab=offer",
        )
        m_dup_n = Market(
            id="36401",
            name="Zápas",
            type_id="364",
            status="open",
            semantics=h2h_sem,
            selections=(
                Selection("364011", "Slovan Bratislava", 2.40, "open", "home"),
                Selection("364012", "remíza", 3.65, "open", "draw"),
                Selection("364013", "Spartak Trnava", 3.20, "open", "away"),
            ),
            observed_at=now,
            confirmed_at=now,
        )
        fx_dup_n = Fixture(
            id="60022",
            name="Slovan Bratislava - Spartak Trnava",
            sport_raw="soccer",
            confirmed_at=now,
            max_age=300.0,
            markets=(m_dup_n,),
            sport="soccer",
            competition="Niké liga",
            home="Slovan Bratislava",
            away="Spartak Trnava",
            start=s + 1800,
            live=False,
            status="open",
            refs={"nike-betradar": "sr-dup-1"},
            url="https://www.nike.sk/tipovanie/zapas/60022",
        )
        m_dup_t = Market(
            id="19001",
            name="Zápas",
            type_id="19",
            status="open",
            semantics=h2h_sem,
            selections=(
                Selection("190011", "1", 2.30, "open", "home"),
                Selection("190012", "X", 3.85, "open", "draw"),
                Selection("190013", "2", 4.60, "open", "away"),
            ),
            observed_at=now,
            confirmed_at=now,
        )
        fx_dup_t = Fixture(
            id="80022",
            name="Slovan Bratislava - Spartak Trnava",
            sport_raw="soccer",
            confirmed_at=now,
            max_age=300.0,
            markets=(m_dup_t,),
            sport="soccer",
            competition="Niké liga",
            home="Slovan Bratislava",
            away="Spartak Trnava",
            start=s + 1800,
            live=False,
            status="open",
            refs={"sportradar": "sr-dup-1"},
            url="https://tipkurz.etipos.sk/zapas/80022cxx1",
        )

        return {
            "FortunaSK": (fx_btts_f, fx_hb_f, fx_bb_f, fx_dup_f),
            "Synottip": (fx_btts_s,),
            "Tipos": (fx_hb_t, fx_dup_t),
            "NikeSK": (fx_bb_n, fx_dup_n),
        }

    def _build_fixtures_and_export(self) -> None:
        now = time.time()
        self.dev = DevSource(clock=time.time)
        health = Health(True, "connected", (), ttl=600.0)
        fixtures_by_book = self._make_book_fixtures(now)
        for bk, fxs in fixtures_by_book.items():
            self.dev.publish(bk, "prematch", list(fxs), health=health)

        refresh_lock = threading.Lock()

        def on_refresh(req: refresh_mod.RefreshRequest) -> refresh_mod.RefreshResult:
            # Refresh only the requested fixture. Restamping the whole catalogue
            # invalidates the other opportunity's already confirmed fingerprint
            # on the next scan (BTTS and handball share FortunaSK).
            with refresh_lock:
                t = time.time()
                fresh = self._make_book_fixtures(t).get(req.bookmaker, ())
                matching_fx = next((fx for fx in fresh if fx.id == req.fixture_id), None)
                if matching_fx is not None:
                    fxs = tuple(matching_fx if fx.id == req.fixture_id else fx
                                for fx in fixtures_by_book[req.bookmaker])
                    fixtures_by_book[req.bookmaker] = fxs
                    self.dev.publish(req.bookmaker, "prematch", list(fxs), health=health)
            markets_map = (
                {m.id: {"confirmed_at": t} for m in matching_fx.markets}
                if matching_fx is not None
                else {}
            )
            return refresh_mod.RefreshResult(
                req.request_id,
                req.candidate_id,
                req.bookmaker,
                req.fixture_id,
                refresh_mod.STATUS_REFRESHED,
                fixture_confirmed_at=t,
                markets=markets_map,
                matched_requested_markets=True,
                matched_requested_selections=True,
            )

        self.export = _LocalOddsExport(self.dev, on_refresh)

    def _seed_arb_history(self) -> None:
        t0 = self.now_base - 3600.0

        def _legs(a: str, b: str, pa: float = 2.15, pb: float = 2.10):
            return [
                {
                    "bookmaker": a,
                    "source": "prematch",
                    "outcome": "home",
                    "fixture": f"h-{a}",
                    "market_id": "m1",
                    "selection_id": "s1",
                    "market_name": "Zápas",
                    "selection_name": "1",
                    "price": pa,
                    "stake": 12.0,
                },
                {
                    "bookmaker": b,
                    "source": "prematch",
                    "outcome": "away",
                    "fixture": f"h-{b}",
                    "market_id": "m2",
                    "selection_id": "s2",
                    "market_name": "Zápas",
                    "selection_name": "2",
                    "price": pb,
                    "stake": 13.0,
                },
            ]

        def _hist_rec(
            key: str,
            home: str,
            away: str,
            profit: float,
            legs: list[dict],
            *,
            state: str = "active",
            first: float = t0,
            last: float = t0,
            live: bool = False,
            revalidation: dict | None = None,
            end_cause: str | None = None,
            reason: str | None = None,
            settlement: str = "verified",
            settlement_status: str = "compatible",
            settlement_tiers: dict | None = None,
            identity_verified: bool = True,
            publication_verified: bool = True,
        ) -> dict:
            rec = {
                "key": key,
                "live": live,
                "market": "h2h",
                "label": "1X2",
                "profit": profit,
                "best_profit": profit,
                "stake": 25.0,
                "first_seen": first,
                "active_since": first,
                "last_seen": last,
                "state": state,
                "reason": reason,
                "identity_verified": identity_verified,
                "publication_verified": publication_verified,
                "settlement": settlement,
                "settlement_status": settlement_status,
                "settlement_tiers": settlement_tiers
                or {"completed": "verified", "postponement": "verified"},
                "revalidation": revalidation or {"status": "detected"},
                "event": {
                    "id": f"ev-{key}",
                    "sport": "soccer",
                    "league": "Premier League",
                    "home": home,
                    "away": away,
                    "start": self.start_at,
                    "live": live,
                },
                "legs": legs,
            }
            if end_cause:
                rec["end_cause"] = end_cause
            return rec

        h = ArbHistory(str(self.arb_history_path), clock=lambda: t0 + 500)
        try:
            # Episode 1: confirmed then expired (verified two-tier)
            l1 = _legs("FortunaSK", "Tipos", 2.20, 2.05)
            h.write([("A", "hist-run-1", _hist_rec("hist:e1", "Liverpool", "Everton", 4.10, l1, first=t0, last=t0), HIST_META)])
            h.write([("A", "hist-run-1", _hist_rec("hist:e1", "Liverpool", "Everton", 4.20, l1, first=t0, last=t0 + 20,
                                                   revalidation={"status": "confirmed", "confirmed_profit": 3.90, "attempts": 1, "completed_at": t0 + 20}), HIST_META)])
            h.write([("A", "hist-run-1", _hist_rec("hist:e1", "Liverpool", "Everton", 4.20, l1, state="invalid", first=t0, last=t0 + 40,
                                                   revalidation={"status": "detected"}, end_cause="quote_stale", reason="stale kurz"), HIST_META)])

            # Episode 2: estimated then ended (two-tier warning)
            l2 = _legs("FortunaSK", "NikeSK", 2.30, 2.00)
            tiers_warn = {"completed": "verified", "postponement": "different"}
            h.write([("A", "hist-run-1", _hist_rec("hist:e2", "Inter", "Milan", 6.50, l2, first=t0 + 50, last=t0 + 50,
                                                   settlement="unverified", settlement_status="unknown", settlement_tiers=tiers_warn), HIST_META)])
            h.write([("A", "hist-run-1", _hist_rec("hist:e2", "Inter", "Milan", 6.50, l2, first=t0 + 50, last=t0 + 70,
                                                   settlement="unverified", settlement_status="unknown", settlement_tiers=tiers_warn,
                                                   revalidation={"status": "estimated", "confirmed_profit": 5.80, "attempts": 1, "completed_at": t0 + 70}), HIST_META)])
            h.write([("A", "hist-run-1", _hist_rec("hist:e2", "Inter", "Milan", 6.50, l2, state="invalid", first=t0 + 50, last=t0 + 90,
                                                   settlement="unverified", settlement_status="unknown", settlement_tiers=tiers_warn,
                                                   revalidation={"status": "estimated", "confirmed_profit": 5.80, "attempts": 1, "completed_at": t0 + 70},
                                                   end_cause="price_moved_unprofitable", reason="cena sa pohla"), HIST_META)])

            # Episode 3: invalidated then rejected (incompatible)
            l3 = _legs("Tipos", "Synottip", 2.12, 2.08)
            tiers_bad = {"completed": "incompatible", "postponement": "different"}
            h.write([("A", "hist-run-1", _hist_rec("hist:e3", "Ajax", "PSV", 3.10, l3, first=t0 + 100, last=t0 + 100,
                                                   settlement="incompatible", settlement_status="incompatible", settlement_tiers=tiers_bad), HIST_META)])
            h.write([("A", "hist-run-1", _hist_rec("hist:e3", "Ajax", "PSV", 3.10, l3, first=t0 + 100, last=t0 + 115,
                                                   settlement="incompatible", settlement_status="incompatible", settlement_tiers=tiers_bad,
                                                   revalidation={"status": "invalidated", "confirmed_profit": -1.20, "attempts": 1, "completed_at": t0 + 115}), HIST_META)])
            h.write([("A", "hist-run-1", _hist_rec("hist:e3", "Ajax", "PSV", 3.10, l3, state="invalid", first=t0 + 100, last=t0 + 130,
                                                   settlement="incompatible", settlement_status="incompatible", settlement_tiers=tiers_bad,
                                                   end_cause="operator_incorrect_match", reason="nesprávny zápas"), HIST_META)])

            # Excluded rows (must appear in analytics.excluded, never in averages):
            h.write([("B", "hist-run-1", _hist_rec("hist:shadow", "Shadow A", "Shadow B", 99.0, l1, state="invalid", first=t0 + 140, last=t0 + 150, end_cause="quote_stale"), HIST_META)])
            h.write([("A", "hist-run-1", _hist_rec("hist:live", "Live A", "Live B", 88.0, l1, state="invalid", live=True, first=t0 + 160, last=t0 + 170, end_cause="quote_stale"), HIST_META)])
        finally:
            h.close()

        # Scanner producer episode (must be counted in by_producer["scanner"])
        sca = ArbHistory(str(self.arb_history_path), clock=lambda: t0 + 600, producer="scanner")
        try:
            sca.record(
                "scanner",
                "scanner",
                "scan-1",
                _hist_rec("hist:scan1", "Napoli", "Roma", 2.80, _legs("FortunaSK", "Tipos", 2.10, 2.04), state="invalid", first=t0 + 180, last=t0 + 200, end_cause="quote_stale"),
                HIST_META,
            )
        finally:
            sca.close()

    def _seed_bettracker(self, arb) -> Coordinator:
        now_us = int(time.time() * 1_000_000)
        bt_migrate(None, self.bt_db_path, now=now_us)
        store = Ledger(
            self.bt_db_path,
            now=lambda: int(time.time() * 1_000_000),
            backup_dir=self.bt_backups_dir,
        )
        # Configure 3 realistic EUR bookmaker accounts (fortuna, tipos, synottip)
        self.bt_accounts: dict[str, str] = {}
        for book in ("fortuna", "tipos", "synottip"):
            self.bt_accounts[book] = bt_configure(store, book, int(time.time() * 1_000_000))

        # Write minimal scanner-state.json for Coordinator
        self.bt_scanner_path.write_text(
            json.dumps({"ts": time.time(), "surebets": [], "surebets_count": 0}),
            encoding="utf-8",
        )
        coordinator = Coordinator(store, arb, self.bt_scanner_path, bt_guard, time.time)
        coordinator.start()

        # Seed realistic synthetic BetTracker records directly in the temp DB
        # (BEFORE any browser test runs — UI tests never submit fake live bets!)
        def ev(ref: str) -> dict:
            return {"type": "account_history", "reference": ref, "at_us": int(time.time() * 1_000_000)}

        def send(action: str, data: dict, *, op_id: str | None = None, ticket_id: str | None = None) -> dict:
            ov = coordinator.read("overview", {})
            exp: dict = {
                "control": ov["control"],
                "accounts": {a["id"]: a["version"] for a in ov["accounts"]},
            }
            if op_id:
                op_row = coordinator.read("operations", {"id": op_id})["items"][0]
                exp["op"] = op_row["version"]
                if ticket_id:
                    tk_row = next(t for t in op_row["tickets"] if t["id"] == ticket_id)
                    exp["ticket"] = tk_row["version"]
            return coordinator.command(bt_request(action, data, **exp))["detail"]

        # Record 1: Accepted & settled/credited WIN on Fortuna (10.00 @ 2.20 -> +12.00 P/L)
        now_t = int(time.time() * 1_000_000)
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
                    "accepted_us": now_t - 60_000_000,
                    "evidence": ev("FORT-SYNTH-101"),
                },
            },
        )
        self.bt_op1 = r1["op"]
        self.bt_tk1 = r1["ticket"]
        dec1 = send(
            "decision",
            {
                "op": self.bt_op1,
                "ticket": self.bt_tk1,
                "result": "won",
                "cost_minor": 1000,
                "decided_us": now_t - 30_000_000,
                "evidence": ev("FORT-DEC-101"),
            },
            op_id=self.bt_op1,
            ticket_id=self.bt_tk1,
        )
        send(
            "credit",
            {
                "op": self.bt_op1,
                "ticket": self.bt_tk1,
                "decision_seq": dec1["seq"],
                "cost_minor": 1000,
                "gross_minor": 2200,
                "fee_minor": 0,
                "credited_us": now_t - 15_000_000,
                "evidence": ev("FORT-CRED-101"),
            },
            op_id=self.bt_op1,
            ticket_id=self.bt_tk1,
        )

        # Record 2: Open accepted ticket on Tipos (12.00 @ 2.15, handball)
        r2 = send(
            "record_external",
            {
                "account": self.bt_accounts["tipos"],
                "snapshot": {
                    "sport": "handball",
                    "home": "Viking TIF",
                    "away": "Elverum",
                    "event_id": "e2e-bt-ev-2",
                    "canonical_market": "rt_totals_62.5",
                },
                "native": {
                    "bookmaker": "tipos",
                    "source": "prematch",
                    "fixture": "fx-bt-t1",
                    "market_id": "m-bt-2",
                    "selection_id": "s-bt-2",
                    "outcome": "over",
                    "description": "Celkový počet gólov › Nad (62.5)",
                },
                "submission": "accepted",
                "details": {
                    "external_id": "TIPOS-SYNTH-202",
                    "accepted_minor": 1200,
                    "accepted_odds": "2.15",
                    "accepted_us": now_t - 10_000_000,
                    "evidence": ev("TIPOS-SYNTH-202"),
                },
            },
        )
        self.bt_op2 = r2["op"]
        self.bt_tk2 = r2["ticket"]
        return coordinator

    def _start_inspector_and_bettracker(self) -> None:
        # Patch isolated config paths & env vars for the lifetime of this stack.
        real_tiers = settlement_tiers_mod.settlement_tiers

        def _e2e_settlement_tiers(sport: str, market: str, legs):
            # Keep real settlement_tiers for handball/soccer h2h/basketball;
            # mark the synthetic soccer btts (FortunaSK + Synottip) strictly verified on both tiers
            # so the UI renders ALL three tier states (strictly verified, postponement warning, incompatible).
            if sport == "soccer" and market == "btts":
                books = {l.get("bookmaker") for l in legs if isinstance(l, dict)}
                if books == {"FortunaSK", "Synottip"}:
                    return {"completed": "verified", "postponement": "verified"}
            return real_tiers(sport, market, legs)

        self._real_evidence = dict(settlement_mod.EVIDENCE)
        settlement_mod.EVIDENCE[("soccer", "btts", ("Fortuna", "Synottip"))] = settlement_mod.VERIFIED
        settlement_mod.EVIDENCE[("basketball", "totals", ("Fortuna", "Nike"))] = settlement_mod.INCOMPATIBLE

        env_patch = patch.dict(
            os.environ, {"SUREBET_OWNER_STAKE_FILE": str(self.owner_stake_path)}
        )
        ms_patch = patch.object(config, "MATCH_STORE_FILE", str(self.registry_path))
        mp_patch = patch.object(config, "MATCH_PROFILES_FILE", str(self.profiles_path))
        tiers_patch = patch.object(arb_mod, "settlement_tiers", side_effect=_e2e_settlement_tiers)
        for p in (env_patch, ms_patch, mp_patch, tiers_patch):
            p.start()
            self._patches.append(p)

        enabled = {
            "FortunaSK": BookmakerInfo("fortuna", "FortunaSK", "Fortuna", ""),
            "NikeSK": BookmakerInfo("nike", "NikeSK", "Nike", ""),
            "Tipos": BookmakerInfo("tipos", "Tipos", "Tipos", ""),
            "Synottip": BookmakerInfo("synottip", "Synottip", "Synottip", ""),
        }
        self.hub = hub_mod.Hub(
            [hub_mod.Endpoint(self.export.url, "e2e-export")],
            enabled,
            clock=time.time,
            history_dir=str(self.history_dir),
            families={"FortunaSK": "Fortuna", "NikeSK": "Nike", "Tipos": "Tipos", "Synottip": "Synottip"},
        )
        self.hub.poll(self.hub.endpoints[0])

        profiles = match_profiles.ProfileStore(str(self.profiles_path))
        profiles.ensure()
        self.arb_history = ArbHistory(str(self.arb_history_path), clock=time.time)
        self.review_q = ReviewQueue(str(self.review_db_path), registry_path=str(self.registry_path))
        self.revalidator = reval_mod.ArbRevalidator(
            self.hub, clock=time.time, review_queue=self.review_q, auto_enabled=False
        )
        self.arb = arb_mod.ArbSearch(
            self.hub,
            clock=time.time,
            profiles=profiles,
            history=self.arb_history,
            revalidator=self.revalidator,
            review_queue=self.review_q,
            registry_path=str(self.registry_path),
        )
        ok, msg = self.arb.start(
            min_profit=0.5, stake=25.0, execution=execution_policy.validate(dict(DEFAULT_R16_POLICY))
        )
        assert ok, f"ArbSearch.start failed: {msg}"
        # Run a deterministic scan synchronously and revalidate the verified & warning 2-leg opps.
        self.arb.run_once()
        st = self.arb.state()
        opps = st["opportunities"]
        self.btts_key = next(o["key"] for o in opps if o["market"] == "btts")
        self.hb_key = next(o["key"] for o in opps if o["market"] == "rt_totals_62.5")
        self.bb_key = next(o["key"] for o in opps if o["market"] == "pts_totals_178.5")
        h2h_opps = [o for o in opps if o["market"] == "h2h"]
        self.dup_key = next(
            o["key"] for o in h2h_opps if len({l["bookmaker"] for l in o["legs"]}) < len(o["legs"])
        )
        self.alt_key = next(
            o["key"] for o in h2h_opps if len({l["bookmaker"] for l in o["legs"]}) == len(o["legs"])
        )
        # Revalidate the strictly verified BTTS and the two-tier warning handball opp so both
        # display confirmed/estimated stakes, storno execution order, and whole-euro calc!
        rv_btts = self.arb.revalidate_opportunity(self.btts_key, force=True)
        assert rv_btts["revalidation"]["status"] == "confirmed", rv_btts
        rv_hb = self.arb.revalidate_opportunity(self.hb_key, force=True)
        assert rv_hb["revalidation"]["status"] in ("confirmed", "estimated"), rv_hb

        # Setup BetTracker v2 on the isolated temp SQLite DB.
        self.coordinator = self._seed_bettracker(self.arb)

        # Register all standard Inspector routes so zero frontend fetches hit 404.
        self.proxy_store = ProxyConfigStore(str(self.proxies_path))
        self.outage_mon = OutageMonitor(self.hub, state_path=str(self.outages_path))
        self.overlap = OverlapProducer(output_path=str(self.overlap_path))
        self.arb.overlap_producer = self.overlap

        last_err = None
        for _ in range(5):
            port = _free_port()
            origin = f"http://127.0.0.1:{port}"
            routes = RouteRegistry()
            register_overlap_route(routes, self.overlap)
            register_review_routes(routes, self.review_q, registry_path=str(self.registry_path))
            register_proxy_routes(routes, self.proxy_store)
            register_outage_routes(routes, self.outage_mon)
            routes.add_get("/api/collection", lambda _q, _h: bt_guard())
            register_bettracker_routes(routes, self.coordinator, origin, self.bt_auth_path)
            try:
                self.server = make_server(
                    self.hub,
                    self.arb,
                    "127.0.0.1",
                    port,
                    routes=routes,
                    operator_origin=origin,
                    bettracker_enabled=True,
                )
                self.port = port
                self.origin = origin
                break
            except OSError as exc:
                last_err = exc
        else:
            raise RuntimeError(f"Could not bind isolated Inspector server: {last_err}")

        self._prev_guest_origin = bettracker_http._GUEST_ORIGIN
        bettracker_http._GUEST_ORIGIN = self.origin
        self._srv_thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._srv_thread.start()

    def close(self) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
        finally:
            bettracker_http._GUEST_ORIGIN = self._prev_guest_origin
            self.coordinator.close()
            self.arb.stop()
            self.revalidator.close(wait=False)
            self.hub.close()
            self.arb_history.close()
            self.export.close()
            settlement_mod.EVIDENCE.clear()
            settlement_mod.EVIDENCE.update(self._real_evidence)
            for p in reversed(self._patches):
                p.stop()
            self._tmpdir.cleanup()


class InspectorAndBetTrackerE2ETest(unittest.TestCase):
    """Full-stack headless Chromium E2E tests for Inspector + BetTracker."""

    SHOT_DIR = os.environ.get("INSPECTOR_E2E_SHOTS", "")

    @classmethod
    def setUpClass(cls) -> None:
        cls.stack = IsolatedInspectorStack()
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

    def _new_guarded_page(self, viewport_name: str):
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
        bt_post_commands: list[dict] = []

        def guard(route):
            req = route.request
            if req.url.startswith(self.stack.origin + "/"):
                if self.stack.bt_key in req.url:
                    external_requests.append(f"KEY_IN_URL:{req.url}")
                    route.abort()
                    return
                if req.method == "POST" and "/api/bettracker/v2/command" in req.url:
                    try:
                        bt_post_commands.append(req.post_data_json)
                    except Exception:
                        bt_post_commands.append({"raw": True})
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
            lambda resp: bad_responses.append((resp.status, resp.url))
            if resp.status >= 400
            else None,
        )
        rec = SimpleNamespace(
            page=page,
            external=external_requests,
            console_errors=console_errors,
            page_errors=page_errors,
            bad_responses=bad_responses,
            bt_post_commands=bt_post_commands,
        )
        return rec

    def _assert_clean_telemetry(self, rec, *, allow_bad_responses: tuple[int, ...] = ()) -> None:
        self.assertEqual(rec.external, [], f"Blocked external requests: {rec.external}")
        self.assertEqual(rec.console_errors, [], f"Console errors: {rec.console_errors}")
        self.assertEqual(rec.page_errors, [], f"Uncaught pageerrors: {rec.page_errors}")
        unexpected = [r for r in rec.bad_responses if r[0] not in allow_bad_responses]
        self.assertEqual(unexpected, [], f"Unexpected 4xx/5xx responses: {unexpected}")

    def _assert_no_horizontal_overflow(self, page, label: str) -> None:
        metrics = page.evaluate(
            """() => {
                const doc = document.documentElement;
                const body = document.body;
                const offenders = [];
                const clipped = [];
                const vw = window.innerWidth;
                for (const el of document.querySelectorAll('main, div.arb, .arb-in, .card, .opp, .next-step, header.top, #lockscreen')) {
                    const style = getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden') continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    if (rect.right > vw + 2) {
                        offenders.push({
                            tag: el.tagName,
                            id: el.id || '',
                            cls: el.className || '',
                            right: Math.round(rect.right),
                            vw,
                        });
                    }
                }
                for (const tbl of document.querySelectorAll('table.tbl')) {
                    const st = getComputedStyle(tbl);
                    if (st.display === 'none' || st.visibility === 'hidden') continue;
                    const tr = tbl.getBoundingClientRect();
                    if (tr.width === 0 || tr.height === 0) continue;
                    // Check if table exceeds viewport AND has no horizontally scrollable ancestor
                    if (tr.right > vw + 2) {
                        let scrollable = false;
                        for (let p = tbl.parentElement; p && p !== document.body; p = p.parentElement) {
                            const ps = getComputedStyle(p);
                            if (ps.overflowX === 'hidden' || ps.overflowX === 'clip') break;
                            if ((ps.overflowX === 'auto' || ps.overflowX === 'scroll') && p.clientWidth <= vw + 2) {
                                scrollable = true;
                                break;
                            }
                        }
                        if (!scrollable) {
                            clipped.push({
                                cls: tbl.className || '',
                                parentCls: tbl.parentElement?.className || '',
                                width: Math.round(tr.width),
                                right: Math.round(tr.right),
                                vw,
                            });
                        }
                    }
                }
                return {
                    innerWidth: vw,
                    docScrollWidth: doc.scrollWidth,
                    bodyScrollWidth: body ? body.scrollWidth : 0,
                    offenders,
                    clipped,
                };
            }"""
        )
        self.assertLessEqual(
            metrics["docScrollWidth"],
            metrics["innerWidth"] + 1,
            f"{label}: horizontal overflow on documentElement: {metrics}",
        )
        self.assertLessEqual(
            metrics["bodyScrollWidth"],
            metrics["innerWidth"] + 1,
            f"{label}: horizontal overflow on body: {metrics}",
        )
        self.assertEqual(
            metrics["offenders"],
            [],
            f"{label}: elements extend past viewport right edge: {metrics['offenders']}",
        )
        self.assertEqual(
            metrics["clipped"],
            [],
            f"{label}: tables overflow viewport without scroll wrapper: {metrics['clipped']}",
        )

    def _maybe_screenshot(self, page, filename: str) -> None:
        if self.SHOT_DIR:
            out = Path(self.SHOT_DIR)
            out.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(out / filename), full_page=False)

    def _reset_r16_policy(self) -> None:
        self.stack.owner_stake_path.write_text(
            json.dumps({"total_stake": 25.0, "execution": dict(DEFAULT_R16_POLICY)}),
            encoding="utf-8",
        )
        ok, msg = self.stack.arb.start(
            min_profit=0.5,
            stake=25.0,
            execution=execution_policy.validate(dict(DEFAULT_R16_POLICY)),
        )
        self.assertTrue(ok, msg)
        self.stack.arb.run_once()
        self.stack.arb.revalidate_opportunity(self.stack.btts_key, force=True)
        self.stack.arb.revalidate_opportunity(self.stack.hb_key, force=True)
        # Exercise the next scan before the browser can observe a transient proof.
        self.stack.arb.run_once()

    # ------------------------------------------------------------------ 1) Two-tier settlement & storno badges + whole-euro calc
    def test_01_two_tier_settlement_and_storno_badges_desktop_and_mobile(self) -> None:
        self._reset_r16_policy()
        for vp_name in ("desktop", "mobile"):
            with self.subTest(viewport=vp_name):
                rec = self._new_guarded_page(vp_name)
                page = rec.page
                page.goto(self.stack.origin + "/#/arb")
                expect(page).to_have_url(self.stack.origin + "/classic#/arb")
                expect(page.locator("#arblist")).to_be_visible()
                expect(page.locator('meta[name="surebet-bettracker"]')).to_have_attribute("content", "enabled")
                btts_sel = _css_attr("data-opp-key", self.stack.btts_key)
                hb_sel = _css_attr("data-opp-key", self.stack.hb_key)
                bb_sel = _css_attr("data-opp-key", self.stack.bb_key)
                expect(page.locator(btts_sel)).to_be_visible()

                # A) Strictly compatible / verified card (Arsenal - Chelsea, FortunaSK + Synottip)
                btts_card = page.locator(btts_sel)
                expect(btts_card).to_contain_text("✅ Pravidlá dohraného zápasu zhodné")
                expect(btts_card).to_contain_text("✅ Odklad a prerušenie: zhodné pravidlá")
                expect(btts_card).to_contain_text("✅ Overená identita")
                # Storno execution order: FortunaSK rank 1 first (online storno), Synottip rank 5 second (phone only)
                expect(btts_card).to_contain_text("FortunaSK · 1. najprv — podmienené online storno")
                expect(btts_card).to_contain_text("Synottip · 2. až po prijatí 1. nohy — iba telefonická žiadosť")
                # BetTracker handoff link present only on verified actionable card
                expect(btts_card.locator('a[href^="/operator/bettracker/#bt="]')).to_have_count(1)

                # Interactive whole-euro calculator (`SurebetExecution.mount`) on verified 2-leg card
                btts_card.locator("button" + _css_attr("data-calc", self.stack.btts_key)).click()
                calc_panel = page.locator("#manual-calc")
                expect(calc_panel).to_be_visible()
                expect(calc_panel).to_contain_text("Kontrola stávok")
                expect(calc_panel).to_contain_text("noha ≤ 15 €")
                expect(calc_panel).to_contain_text("spolu ≤ 25 €")
                calc_panel.locator("button", has_text="Zavrieť prepočet").click()
                expect(calc_panel).to_be_hidden()

                # B) Two-tier warning card (Viking TIF - Elverum, FortunaSK + Tipos, real settlement_tiers)
                hb_card = page.locator(hb_sel)
                expect(hb_card).to_be_visible()
                expect(hb_card).to_contain_text("✅ Pravidlá dohraného zápasu zhodné")
                expect(hb_card).to_contain_text("⚠️ Rozdiel pri odložení alebo prerušení zápasu")
                expect(hb_card).to_contain_text("✅ Overená identita")
                expect(hb_card).to_contain_text("FortunaSK · 1. najprv — podmienené online storno")
                expect(hb_card).to_contain_text("Tipos · 2. až po prijatí 1. nohy — podmienené online storno")
                # Postponement is a warning. A confirmed, actionable offer can
                # still be handed off as an untrusted proposal for manual review.
                expect(hb_card.locator('a[href^="/operator/bettracker/#bt="]')).to_have_count(1)

                # C) Incompatible settlement card (Real Madrid - Barcelona, FortunaSK + NikeSK)
                bb_card = page.locator(bb_sel)
                expect(bb_card).to_be_visible()
                expect(bb_card.locator(".tag.bad")).to_contain_text("Nekompatibilné pravidlá · nepoužiť")
                # Incompatible card MUST suppress storno guidance, calc button, and BetTracker handoff
                expect(bb_card).not_to_contain_text("podmienené online storno")
                expect(bb_card.locator("[data-calc]")).to_have_count(0)
                expect(bb_card.locator('a[href^="/operator/bettracker/#bt="]')).to_have_count(0)

                # Expand matching evidence & payouts details and verify layout stays intact (incl. mobile!)
                payouts_det = btts_card.locator("details.conf-d", has_text="Výplaty podľa výsledkov")
                conf_det = btts_card.locator("details.conf-d", has_text="istota párovania")
                payouts_det.locator("summary").click()
                expect(payouts_det).to_have_attribute("open", "")
                expect(conf_det).not_to_have_attribute("open", "")
                # Trigger a poll re-render: Výplaty podľa výsledkov must stay open and not flip open istota párovania!
                page.evaluate("() => loadArb(true)")
                page.wait_for_timeout(200)
                expect(payouts_det).to_have_attribute("open", "")
                expect(conf_det).not_to_have_attribute("open", "")
                conf_det.locator("summary").click()
                expect(conf_det).to_have_attribute("open", "")

                # Wait for history cards to load and assert no layout overflow (including expanded tables!).
                expect(page.locator("#histbody .histgroup").first).to_be_visible()
                self._assert_no_horizontal_overflow(page, f"Inspector /#/arb expanded ({vp_name})")
                # Collapse details and scroll verified card cleanly into frame for screenshots
                conf_det.locator("summary").click()
                payouts_det.locator("summary").click()
                page.evaluate(
                    """(sel) => {
                        const card = document.querySelector(sel);
                        const box = document.querySelector('div.arb');
                        if (card && box) {
                            const top = card.offsetTop - 44;
                            box.scrollTop = Math.max(0, top);
                        }
                    }""",
                    btts_sel,
                )
                self.assertEqual(rec.bt_post_commands, [])
                self._maybe_screenshot(page, f"inspector-{vp_name}.png")
                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 2) R16 execution policy persistence + 3-leg duplicate/alternative interaction
    def test_02_r16_policy_persistence_and_duplicate_alternatives(self) -> None:
        self._reset_r16_policy()
        rec = self._new_guarded_page("desktop")
        page = rec.page
        page.goto(self.stack.origin + "/#/arb")

        rules_panel = page.locator("#rules-panel")
        expect(rules_panel).to_be_visible()
        rules_panel.locator("summary").click()

        # Verify initial R16 baseline policy rendered in UI
        expect(page.locator("#arbstake")).to_have_value("25")
        expect(page.locator('#plan-rules input[name="leg_limit"]')).to_have_value("15")
        expect(page.locator('#plan-rules input[name="daily_limit"]')).to_have_value("4")
        expect(page.locator('#plan-rules input[name="start"]')).to_have_value("08:00")
        expect(page.locator('#plan-rules input[name="end"]')).to_have_value("22:00")
        expect(page.locator('#plan-rules input[name="two_only"]')).to_be_checked()

        # With two_only=True, 3-leg duplicate & alternative cards MUST be filtered out.
        dup_sel = _css_attr("data-opp-key", self.stack.dup_key)
        alt_sel = _css_attr("data-opp-key", self.stack.alt_key)
        expect(page.locator(dup_sel)).to_have_count(0)
        expect(page.locator(alt_sel)).to_have_count(0)

        # Edit policy -> save -> verify UI & full page reload & API & disk persistence!
        page.locator("#arbstake").fill("30")
        page.locator('#plan-rules input[name="leg_limit"]').fill("18")
        page.locator('#plan-rules input[name="daily_limit"]').fill("6")
        page.locator('#plan-rules input[name="start"]').fill("09:00")
        page.locator('#plan-rules input[name="end"]').fill("21:30")
        page.locator('#plan-rules input[name="two_only"]').uncheck()

        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/arb/start")
        ) as save_resp:
            page.locator('#plan-rules button[type="submit"], #plan-rules button.primary').click()
        self.assertEqual(save_resp.value.status, 200, save_resp.value.text())
        expect(page.locator("#arbctl")).to_contain_text("Pravidlá uložené")

        # Full page reload -> verify persisted values in DOM
        page.reload()
        expect(page.locator("#rules-panel")).to_be_visible()
        page.locator("#rules-panel summary").click()
        expect(page.locator("#arbstake")).to_have_value("30")
        expect(page.locator('#plan-rules input[name="leg_limit"]')).to_have_value("18")
        expect(page.locator('#plan-rules input[name="daily_limit"]')).to_have_value("6")
        expect(page.locator('#plan-rules input[name="start"]')).to_have_value("09:00")
        expect(page.locator('#plan-rules input[name="end"]')).to_have_value("21:30")
        expect(page.locator('#plan-rules input[name="two_only"]')).not_to_be_checked()

        # Verify GET /api/arb and owner_stake.json on disk match saved values
        api_state = page.evaluate("() => fetch('/api/arb', {cache:'no-store'}).then(r => r.json())")
        self.assertEqual(api_state["execution"]["stake"], 30.0)
        self.assertEqual(api_state["execution"]["leg_limit"], 18)
        self.assertEqual(api_state["execution"]["daily_limit"], 6)
        self.assertEqual(api_state["execution"]["start"], "09:00")
        self.assertEqual(api_state["execution"]["end"], "21:30")
        self.assertIs(api_state["execution"]["two_only"], False)

        disk_record = json.loads(self.stack.owner_stake_path.read_text(encoding="utf-8"))
        self.assertEqual(disk_record["total_stake"], 30)
        self.assertEqual(disk_record["execution"]["leg_limit"], 18)
        self.assertEqual(disk_record["execution"]["daily_limit"], 6)
        self.assertEqual(disk_record["execution"]["start"], "09:00")
        self.assertEqual(disk_record["execution"]["end"], "21:30")
        self.assertIs(disk_record["execution"]["two_only"], False)

        # Now with two_only=False, BOTH duplicate-bookmaker combo AND feasible distinct alternative appear!
        dup_card = page.locator(dup_sel)
        alt_card = page.locator(alt_sel)
        expect(dup_card).to_be_visible()
        expect(alt_card).to_be_visible()

        # Duplicate card lists Tipos twice (draw + away) + FortunaSK (home)
        dup_books = dup_card.locator("table.arb-legs tbody tr td:nth-child(2)").all_inner_texts()
        self.assertEqual(dup_books.count("Tipos"), 2, dup_books)
        self.assertEqual(set(dup_books), {"FortunaSK", "Tipos"}, dup_books)

        # Feasible alternative lists 3 distinct bookmakers: FortunaSK + NikeSK + Tipos
        alt_books = alt_card.locator("table.arb-legs tbody tr td:nth-child(2)").all_inner_texts()
        self.assertEqual(len(set(alt_books)), 3, alt_books)
        self.assertEqual(set(alt_books), {"FortunaSK", "NikeSK", "Tipos"}, alt_books)

        # Expand matching confidence details & trigger manual revalidation on the feasible alternative!
        alt_conf = alt_card.locator("details.conf-d", has_text="istota párovania")
        alt_conf.locator("summary").click()
        expect(alt_conf).to_have_attribute("open", "")
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/arb/revalidate")
        ) as rev_resp:
            alt_card.locator("button" + _css_attr("data-reval-opp", self.stack.alt_key)).click()
        self.assertEqual(rev_resp.value.status, 200, rev_resp.value.text())

        # Restore canonical R16 policy (25 € / 15 € / 4 / 08:00-22:00 / two_only=True) via UI and confirm reload!
        page.locator("#arbstake").fill("25")
        page.locator('#plan-rules input[name="leg_limit"]').fill("15")
        page.locator('#plan-rules input[name="daily_limit"]').fill("4")
        page.locator('#plan-rules input[name="start"]').fill("08:00")
        page.locator('#plan-rules input[name="end"]').fill("22:00")
        page.locator('#plan-rules input[name="two_only"]').check()
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/api/arb/start")
        ) as restore_resp:
            page.locator('#plan-rules button.primary').click()
        self.assertEqual(restore_resp.value.status, 200)

        page.reload()
        expect(page.locator("#rules-panel")).to_be_visible()
        page.locator("#rules-panel summary").click()
        expect(page.locator("#arbstake")).to_have_value("25")
        expect(page.locator('#plan-rules input[name="leg_limit"]')).to_have_value("15")
        expect(page.locator('#plan-rules input[name="daily_limit"]')).to_have_value("4")
        expect(page.locator('#plan-rules input[name="start"]')).to_have_value("08:00")
        expect(page.locator('#plan-rules input[name="end"]')).to_have_value("22:00")
        expect(page.locator('#plan-rules input[name="two_only"]')).to_be_checked()
        expect(page.locator(dup_sel)).to_have_count(0)
        expect(page.locator(alt_sel)).to_have_count(0)

        self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 3) Analytics read-only verification (desktop + mobile)
    def test_03_analytics_loads_cleanly_without_side_effects(self) -> None:
        self._reset_r16_policy()
        # Capture exact DB bytes & /api/arb snapshot BEFORE opening analytics.
        # Stop arb worker momentarily only? No, keep live server running and verify
        # analytics endpoint itself does zero writes by comparing SQLite data_version + file hash!
        for vp_name in ("desktop", "mobile"):
            with self.subTest(viewport=vp_name):
                rec = self._new_guarded_page(vp_name)
                page = rec.page
                page.goto(self.stack.origin + "/#/arb")
                expect(page.locator("#arblist")).to_be_visible()

                arb_before = page.evaluate(
                    "() => fetch('/api/arb', {cache:'no-store'}).then(r => r.json())"
                )
                db_sha_before = _file_sha256(self.stack.arb_history_path)
                refresh_before = len(self.stack.export.refresh_calls)

                analytics_details = page.locator("details.card", has_text="Analytika príležitostí")
                analytics_details.locator("summary").click()
                with page.expect_response(
                    lambda r: r.url.endswith("/api/arb-analytics")
                ) as an_resp:
                    page.locator("#load-analytics").click()
                self.assertEqual(an_resp.value.status, 200)
                an_json = an_resp.value.json()
                self.assertTrue(an_json["available"])
                self.assertGreaterEqual(an_json["episodes_total"], 4)
                self.assertEqual(an_json["excluded"]["shadow_B"], 1)
                self.assertEqual(an_json["excluded"]["live"], 1)

                body = page.locator("#analytics-body")
                expect(body).to_contain_text("Analytika arbitráže")
                expect(body).to_contain_text("Epizódy spolu")
                expect(body).to_contain_text("tieň B 1")
                expect(body).to_contain_text("LIVE 1")
                expect(body).to_contain_text("FortunaSK × Tipos")
                expect(body).to_contain_text("Raw ROI verzus potvrdené ROI")
                self.assertNotIn("undefined", body.inner_text())
                self.assertNotIn("NaN", body.inner_text())

                # Assert ZERO side effects: DB file unchanged, no extra collector refresh, /api/arb untouched.
                self.assertEqual(_file_sha256(self.stack.arb_history_path), db_sha_before)
                self.assertEqual(len(self.stack.export.refresh_calls), refresh_before)
                arb_after = page.evaluate(
                    "() => fetch('/api/arb', {cache:'no-store'}).then(r => r.json())"
                )
                self.assertEqual(
                    sorted(o["key"] for o in arb_after["opportunities"]),
                    sorted(o["key"] for o in arb_before["opportunities"]),
                )
                self.assertEqual(arb_after["execution"], arb_before["execution"])

                self._assert_no_horizontal_overflow(page, f"Inspector Analytics ({vp_name})")
                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 4) BetTracker UI (desktop + mobile, read-only viewing/filtering/validation)
    def test_04_bettracker_desktop_and_mobile_views_and_filters(self) -> None:
        self._reset_r16_policy()
        for vp_name in ("desktop", "mobile"):
            with self.subTest(viewport=vp_name):
                rec = self._new_guarded_page(vp_name)
                page = rec.page
                page.goto(self.stack.origin + "/operator/bettracker/")
                expect(page.locator("#lockscreen")).to_be_visible()
                expect(page.locator("#appshell")).to_be_hidden()
                self._assert_no_horizontal_overflow(page, f"BetTracker Lockscreen ({vp_name})")

                # Validation check: invalid short key must fail client validation without unlocking.
                page.locator("#key-input").fill("deadbeef")
                page.locator("#unlock-form button").click()
                expect(page.locator("#appshell")).to_be_hidden()
                self.assertEqual(rec.bt_post_commands, [])

                # Unlock with the ephemeral synthetic key
                page.locator("#key-input").fill(self.stack.bt_key)
                page.locator("#unlock-form button").click()
                expect(page.locator("#appshell")).to_be_visible()
                expect(page.locator("#key-input")).to_have_value("")
                # Security invariant: key never stored in web storage
                self.assertEqual(
                    page.evaluate("() => [localStorage.length, sessionStorage.length]"),
                    [0, 0],
                )

                # 1) Overview & Daily card
                expect(page.locator(".daily-card")).to_be_visible()
                expect(page.locator(".daily-card")).to_contain_text("12,00")  # P/L +12,00 € from settled win
                expect(page.locator(".daily-card")).to_contain_text("2/4")    # 2 accepted tickets vs daily_limit=4
                expect(page.locator(".daily-card")).to_contain_text("25,00")  # R16 stake 25 €
                expect(page.locator(".daily-card")).to_contain_text("15,00")  # R16 leg_limit 15 €
                expect(page.locator(".daily-card")).to_contain_text("08:00–22:00")
                expect(page.locator("#view")).to_contain_text("Kapitál podľa meny")
                expect(page.locator("#view")).to_contain_text("Kontá – peniaze a limity")
                self._assert_no_horizontal_overflow(page, f"BetTracker Overview ({vp_name})")
                self._maybe_screenshot(page, f"bettracker-{vp_name}.png")

                # 2) Accounts view
                page.locator('#mainnav button[data-view="accounts"]').click()
                expect(page.locator("#view")).to_contain_text("fortuna")
                expect(page.locator("#view")).to_contain_text("tipos")
                expect(page.locator("#view")).to_contain_text("synottip")
                self._assert_no_horizontal_overflow(page, f"BetTracker Accounts ({vp_name})")

                # 3) Operations view + bookmaker filter
                page.locator('#mainnav button[data-view="operations"]').click()
                expect(page.locator("#ops-filters")).to_be_visible()
                expect(page.locator("[data-open-op]")).to_have_count(2)
                page.locator("#o-book").select_option("fortuna")
                with page.expect_response("**/api/bettracker/v2/operations?*"):
                    page.locator("#ops-filters button[type='submit']").click()
                expect(page.locator("[data-open-op]")).to_have_count(1)
                expect(page.locator("#view")).to_contain_text("Liverpool – Everton")
                self._assert_no_horizontal_overflow(page, f"BetTracker Operations ({vp_name})")

                # 4) Tickets view + filter by bookmaker & result + inspect Ticket Detail
                page.locator('#mainnav button[data-view="tickets"]').click()
                expect(page.locator("#ticket-filters")).to_be_visible()
                expect(page.locator("[data-open-ticket]")).to_have_count(2)
                page.locator("#f-book").select_option("tipos")
                with page.expect_response("**/api/bettracker/v2/tickets?*"):
                    page.locator("#ticket-filters button[type='submit']").click()
                expect(page.locator("[data-open-ticket]")).to_have_count(1)
                page.locator("[data-open-ticket]").first.click()
                expect(page.locator("#ticket-detail-slot")).to_contain_text("TIPOS-SYNTH-202")
                expect(page.locator("#ticket-detail-slot")).to_contain_text("12,00")
                self._assert_no_horizontal_overflow(page, f"BetTracker Tickets ({vp_name})")

                # 5) Report view + summary stats + expand accounts
                with page.expect_response("**/api/bettracker/v2/report?*"):
                    page.locator('#mainnav button[data-view="report"]').click()
                expect(page.locator("#report-filters")).to_be_visible()
                expect(page.locator("#view")).to_contain_text("Súhrn za celé zvolené obdobie")
                expect(page.locator("#view")).to_contain_text("12,00")
                expect(page.locator("#view")).to_contain_text("22,00")  # gross turnover 10 + 12 = 22 €
                page.locator("details", has_text="Kontá v tomto období").first.locator("summary").click()
                self._assert_no_horizontal_overflow(page, f"BetTracker Report ({vp_name})")

                # 6) Audit view: test filtering by account, by kind, and by ticket
                page.locator('#mainnav button[data-view="audit"]').click()
                expect(page.locator("#audit-filters")).to_be_visible()
                page.locator("#a-account").select_option(self.stack.bt_accounts["fortuna"])
                with page.expect_response("**/api/bettracker/v2/audit?*") as aud_acc_resp:
                    page.locator("#audit-filters button[type='submit']").click()
                self.assertEqual(aud_acc_resp.value.status, 200)
                expect(page.locator("#view")).to_contain_text("credit")
                page.locator("#a-account").select_option("")
                page.locator("#a-kind").fill("decision")
                with page.expect_response("**/api/bettracker/v2/audit?*") as aud_kind_resp:
                    page.locator("#audit-filters button[type='submit']").click()
                self.assertEqual(aud_kind_resp.value.status, 200)
                expect(page.locator("#view")).to_contain_text("decision")
                self._assert_no_horizontal_overflow(page, f"BetTracker Audit ({vp_name})")

                # Lock wipes all financial data cleanly from DOM
                page.locator("#lock-btn").click()
                expect(page.locator("#lockscreen")).to_be_visible()
                expect(page.locator("#appshell")).to_be_hidden()
                self.assertEqual(page.locator("#view").inner_html(), "")
                self.assertNotIn("TIPOS-SYNTH-202", page.content())

                # Non-negotiable invariant: ZERO BetTracker write commands issued during UI tests
                self.assertEqual(
                    rec.bt_post_commands,
                    [],
                    f"Unexpected BetTracker POST commands: {rec.bt_post_commands}",
                )
                self._assert_clean_telemetry(rec)

    # ------------------------------------------------------------------ 5) All Inspector navigation tabs (desktop + mobile)
    def test_05_inspector_navigation_tabs_desktop_and_mobile(self) -> None:
        self._reset_r16_policy()
        for vp_name in ("desktop", "mobile"):
            with self.subTest(viewport=vp_name):
                rec = self._new_guarded_page(vp_name)
                page = rec.page
                for route_hash, expected_text in (
                    ("#/books", "Stávkovky"),
                    ("#/odds/FortunaSK", "FortunaSK"),
                    ("#/ops", "Prevádzka"),
                    ("#/quality", "Kvalita zberu"),
                    ("#/review", "Na kontrolu:"),
                    ("#/proxy", "Proxy konfigurácia stávkoviek"),
                ):
                    page.goto(self.stack.origin + "/" + route_hash)
                    expect(page.locator("#app")).to_contain_text(expected_text)
                    self._assert_no_horizontal_overflow(page, f"Inspector {route_hash} ({vp_name})")
                self._assert_clean_telemetry(rec)


if __name__ == "__main__":
    unittest.main(verbosity=2)
