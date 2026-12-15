"""Real live-server headless Chromium desktop (1440x900) & mobile (390x844) E2E tests
for all 6 BetTracker Pro features (ZERO stubbed API responses).

Spins up real loopback `make_server`, `register_bettracker_routes`, `Ledger`,
`Coordinator`, real `bettracker_backup.create_verified_backup`, real static
`bettracker.{html,js,css}` with production CSP, and real CSV + XLSX uploads to
`POST /api/bettracker/v2/statements/{preview,confirm}`.

Run:
  TMPDIR=/private/tmp PYTHONPATH="$(pwd):$(pwd)/tools" \\
    python3 -B tools/test_bettracker_pro_live_e2e.py [screenshot_dir]
"""
from __future__ import annotations

import hashlib
import io
import os
import secrets
import shutil
import socket
import sys
import tempfile
import time
import unittest
import zipfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from xml.sax.saxutils import escape as xml_escape
from zoneinfo import ZoneInfo

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from surebet.inspector import tests_betproof as feed
from surebet.inspector.bettracker import Coordinator, register_bettracker_routes
from surebet.inspector.bettracker_test_server import _guard
from surebet.inspector.redesign.bettracker_backup import create_verified_backup
from surebet.inspector.redesign.bettracker_schema import migrate
from surebet.inspector.redesign.bettracker_store import Ledger
from surebet.inspector.server import RouteRegistry, make_server
from surebet.inspector.tests_bettracker_v2 import configure, request

VIEWPORTS = (
    {"width": 1440, "height": 900},
    {"width": 390, "height": 844},
)
TZ = ZoneInfo("Europe/Bratislava")


def chromium_exe(pw):
    for c in (
        os.environ.get("CHROME_FOR_TESTING"),
        pw.chromium.executable_path,
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
    ):
        if c and Path(c).is_file():
            return c
    raise RuntimeError("No Chromium found")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _tmp_dir():
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(prefix="bt-pro-live-", dir=base)


def _write_auth(path: Path, key: str) -> None:
    path.write_text(hashlib.sha256(key.encode("ascii")).hexdigest() + "\n", encoding="ascii")
    os.chmod(path, 0o600)


def _cmd(co: Coordinator, action: str, op_id=None, ticket_idx=None, **data):
    ov = co.read("overview", {})
    expected = {"control": ov["control"], "accounts": {a["id"]: a["version"] for a in ov["accounts"]}}
    if op_id is not None:
        op = co.read("operations", {"id": op_id})["items"][0]
        expected["op"] = op["version"]
        if action not in ("correct", "resolve_review", "stop", "resume"):
            data["op"] = op_id
        if ticket_idx is not None:
            t = op["tickets"][ticket_idx]
            expected["ticket"] = t["version"]
            if action not in ("correct", "resolve_review"):
                data["ticket"] = t["id"]
    return co.command(request(action, data, **expected))


def _make_xlsx(rows: list[list[str]]) -> bytes:
    """Build a minimal valid OOXML .xlsx file using Python stdlib zipfile."""
    sheet_rows = []
    for r_idx, cols in enumerate(rows, start=1):
        cells = []
        for c_idx, val in enumerate(cols):
            col_ref = chr(ord("A") + c_idx)
            cells.append(f'<c r="{col_ref}{r_idx}" t="inlineStr"><is><t>{xml_escape(str(val))}</t></is></c>')
        sheet_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    ws_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(sheet_rows)}</sheetData></worksheet>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            "</Types>",
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Vypis" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>',
        )
        zf.writestr("xl/worksheets/sheet1.xml", ws_xml)
    return buf.getvalue()


@contextmanager
def live_server(*, with_backup: bool = True):
    """Launch a real BetTracker Pro HTTP server with real SQLite ledger state."""
    with _tmp_dir() as tmp:
        root = Path(tmp).resolve()
        os.chmod(root, 0o700)
        key = secrets.token_hex(32)
        auth_file = root / "owner.hash"
        _write_auth(auth_file, key)

        now_s = float(int(time.time()))
        clock = feed.MutableClock(t0=now_s - 300)
        db_path = root / "book.db"
        scanner_path = root / "scanner.json"
        bdir = (root / "backups") if with_backup else None
        if bdir is not None:
            bdir.mkdir(mode=0o700)

        migrate(None, db_path, now=clock.us())
        sel = feed.make_selection(clock)
        first_seen = clock.t - 50
        arb = feed.FakeArb(clock, *feed.make_inspector_row(clock, sel))
        arb.revalidator = SimpleNamespace(min_profit_pct=1.0)
        feed.refresh(arb, scanner_path, clock, sel, first_seen)

        store = Ledger(db_path, now=clock.us, backup_dir=bdir)
        co = Coordinator(store, arb, scanner_path, _guard, clock)
        co.recover(clock.us(), startup=True)

        meta = {}
        try:
            if with_backup:
                acc_ids = [configure(store, b.lower(), clock.us()) for b, *_ in feed.BOOKS]
                tipos_acc, syn_acc = acc_ids[0], acc_ids[1]
                # Unconfigured/stale 3rd account -> real Readiness blockers + stale_balance action
                extra_acc = _cmd(co, "account", book="fortuna", alias="zalozny", currency="EUR", scale=2)["detail"]["account"]

                # Owner deposit + withdrawal (must NOT distort true drawdown)
                _cmd(co, "cash", account=tipos_acc, kind="deposit", amount_minor=5000,
                     effective_us=clock.us(),
                     evidence={"type": "account_statement", "reference": "live-dep-1", "at_us": clock.us()})
                _cmd(co, "cash", account=tipos_acc, kind="withdrawal", amount_minor=4000,
                     effective_us=clock.us(),
                     evidence={"type": "account_statement", "reference": "live-wd-1", "at_us": clock.us()})

                # --- Op 1: Settled operation (Leg 0 won w/ 25c fee, Leg 1 rejected) ---
                feed.refresh(arb, scanner_path, clock, sel, first_seen)
                op1 = _cmd(co, "select", **sel)["detail"]["op"]
                _cmd(co, "quote", op_id=op1, accounts=acc_ids, budget_minor=10000, order=[0, 1])
                plan1 = co.read("operations", {"id": op1})["items"][0]["plans"][0]
                _cmd(co, "reserve", op_id=op1, rev=plan1["rev"], consent_hash=plan1["consent_hash"])
                checks1 = []
                for i, tk in enumerate(co.read("operations", {"id": op1})["items"][0]["tickets"]):
                    clock.advance(5)
                    feed.refresh(arb, scanner_path, clock, sel, first_seen)
                    prep = _cmd(co, "prepare", op_id=op1, ticket_idx=i, method="manual")["detail"]
                    _cmd(co, "prepared", op_id=op1, ticket_idx=i, prepare_id=prep["prepare_id"],
                         observed_odds=tk["planned_odds"], selection_checked=True)
                    checks1.append({"ticket": tk["id"], "account": tk["account"],
                                    "stake_minor": tk["planned_minor"], "odds": tk["planned_odds"],
                                    "identity_checked": True})
                clock.advance(5)
                feed.refresh(arb, scanner_path, clock, sel, first_seen)
                _cmd(co, "ready", op_id=op1, checks=checks1, consent_hash=plan1["consent_hash"])
                clock.advance(5)
                feed.refresh(arb, scanner_path, clock, sel, first_seen)
                _cmd(co, "intent", op_id=op1, ticket_idx=0, declared_minor=4760,
                     declared_odds="2.2", consent_hash=plan1["consent_hash"])
                clock.advance(5)
                op1_acc_us = clock.us()
                _cmd(co, "accept", op_id=op1, ticket_idx=0, external_id="LIVE-TIP-100",
                     accepted_minor=4760, accepted_odds="2.2", accepted_us=op1_acc_us,
                     submitted_us=op1_acc_us,
                     evidence={"type": "account_history", "reference": "ev-live-a0", "at_us": op1_acc_us})
                clock.advance(5)
                feed.refresh(arb, scanner_path, clock, sel, first_seen)
                cont1 = _cmd(co, "continuation", op_id=op1)["detail"]
                _cmd(co, "intent", op_id=op1, ticket_idx=1, declared_minor=5236, declared_odds="2",
                     consent_hash=plan1["consent_hash"], continuation_hash=cont1["continuation_hash"])
                clock.advance(5)
                _cmd(co, "reject", op_id=op1, ticket_idx=1, reason="limit_stavkovky",
                     effective_us=clock.us(), attempted_minor=5236,
                     evidence={"type": "account_history", "reference": "ev-live-rej1", "at_us": clock.us()})
                clock.advance(5)
                dec1 = _cmd(co, "decision", op_id=op1, ticket_idx=0, result="won", cost_minor=4760,
                            decided_us=clock.us(),
                            evidence={"type": "account_history", "reference": "ev-live-dec1", "at_us": clock.us()})["detail"]["seq"]
                clock.advance(5)
                _cmd(co, "credit", op_id=op1, ticket_idx=0, decision_seq=dec1, cost_minor=4760,
                     gross_minor=10472, fee_minor=25, credited_us=clock.us(),
                     evidence={"type": "account_statement", "reference": "ev-live-cred1", "at_us": clock.us()})
                _cmd(co, "close", op_id=op1)

                # --- Op 2: Unsettled / Uncertain operation (Leg 0 accepted open, Leg 1 unknown!) ---
                clock.advance(10)
                sel2 = feed.make_selection(clock)
                for leg in sel2["legs"]:
                    leg[2] = "fx-live-2"
                    leg[7] = "Slovan - Sparta"
                arb2_row, arb2_proof = feed.make_inspector_row(clock, sel2)
                arb.row, arb.proof = arb2_row, arb2_proof
                first_seen2 = clock.t - 20
                feed.refresh(arb, scanner_path, clock, sel2, first_seen2)
                op2 = _cmd(co, "select", **sel2)["detail"]["op"]
                _cmd(co, "quote", op_id=op2, accounts=acc_ids, budget_minor=8000, order=[0, 1])
                plan2 = co.read("operations", {"id": op2})["items"][0]["plans"][0]
                _cmd(co, "reserve", op_id=op2, rev=plan2["rev"], consent_hash=plan2["consent_hash"])
                checks2 = []
                for i, tk in enumerate(co.read("operations", {"id": op2})["items"][0]["tickets"]):
                    clock.advance(5)
                    feed.refresh(arb, scanner_path, clock, sel2, first_seen2)
                    prep = _cmd(co, "prepare", op_id=op2, ticket_idx=i, method="manual")["detail"]
                    _cmd(co, "prepared", op_id=op2, ticket_idx=i, prepare_id=prep["prepare_id"],
                         observed_odds=tk["planned_odds"], selection_checked=True)
                    checks2.append({"ticket": tk["id"], "account": tk["account"],
                                    "stake_minor": tk["planned_minor"], "odds": tk["planned_odds"],
                                    "identity_checked": True})
                clock.advance(5)
                feed.refresh(arb, scanner_path, clock, sel2, first_seen2)
                _cmd(co, "ready", op_id=op2, checks=checks2, consent_hash=plan2["consent_hash"])
                op2_tks = co.read("operations", {"id": op2})["items"][0]["tickets"]
                clock.advance(5)
                feed.refresh(arb, scanner_path, clock, sel2, first_seen2)
                _cmd(co, "intent", op_id=op2, ticket_idx=0, declared_minor=op2_tks[0]["planned_minor"],
                     declared_odds=op2_tks[0]["planned_odds"], consent_hash=plan2["consent_hash"])
                clock.advance(5)
                op2_acc_us = clock.us()
                _cmd(co, "accept", op_id=op2, ticket_idx=0, external_id="LIVE-TIP-200",
                     accepted_minor=op2_tks[0]["planned_minor"], accepted_odds=op2_tks[0]["planned_odds"],
                     accepted_us=op2_acc_us, submitted_us=op2_acc_us,
                     evidence={"type": "account_history", "reference": "ev-live-op2-a0", "at_us": op2_acc_us})
                clock.advance(5)
                feed.refresh(arb, scanner_path, clock, sel2, first_seen2)
                cont2 = _cmd(co, "continuation", op_id=op2)["detail"]
                _cmd(co, "intent", op_id=op2, ticket_idx=1, declared_minor=op2_tks[1]["planned_minor"],
                     declared_odds=op2_tks[1]["planned_odds"],
                     consent_hash=plan2["consent_hash"], continuation_hash=cont2["continuation_hash"])
                clock.advance(5)
                _cmd(co, "unknown", op_id=op2, ticket_idx=1, reason="strata_odpovede",
                     effective_us=clock.us(), upper_minor=op2_tks[1]["planned_minor"],
                     evidence={"type": "operator_attestation", "reference": "ev-live-unk2", "at_us": clock.us()})

                # --- Two identical external tickets on Tipos to create a REAL ambiguous row in statement preview ---
                amb_us = clock.us()
                for idx in (1, 2):
                    _cmd(co, "record_external", account=tipos_acc,
                         snapshot={"sport": "tennis", "canonical_market": "winner",
                                   "home": f"Hrac{idx}A", "away": f"Hrac{idx}B"},
                         native={"bookmaker": "tipos", "outcome": "home",
                                 "description": f"Hrac{idx}A - Hrac{idx}B"},
                         submission="accepted",
                         details={
                             "external_id": f"EXT-AMB-{idx}", "accepted_minor": 2000, "accepted_odds": "2",
                             "accepted_us": amb_us,
                             "evidence": {"type": "operator_receipt", "reference": f"ev-amb-{idx}", "at_us": amb_us},
                         })

                # --- Non-EUR (USD) account + accepted ticket for P1-3 non-EUR statement confirm regression ---
                usd_acc = _cmd(co, "account", book="stake", alias="usd-main", currency="USD", scale=2)["detail"]["account"]
                _cmd(co, "cash", account=usd_acc, kind="opening", amount_minor=50000,
                     effective_us=clock.us(),
                     evidence={"type": "account_statement", "reference": "ev-usd-open", "at_us": clock.us()})
                usd_ts = clock.us()
                _cmd(co, "record_external", account=usd_acc,
                     snapshot={"sport": "tennis", "canonical_market": "winner",
                               "home": "PlayerA", "away": "PlayerB"},
                     native={"bookmaker": "stake", "outcome": "home",
                             "description": "PlayerA - PlayerB"},
                     submission="accepted",
                     details={
                         "external_id": "STAKE-USD-101", "accepted_minor": 3500, "accepted_odds": "1.95",
                         "accepted_us": usd_ts,
                         "evidence": {"type": "operator_receipt", "reference": "ev-usd-t1", "at_us": usd_ts},
                     })

                clock.advance(400)
                # Real verified daily backup AFTER Ledger's daily backup (keeps Ledger.backed_up=True)
                time.sleep(0.05)
                bk_res = create_verified_backup(db_path, bdir, now_us=clock.us())
                assert bk_res["verified"] is True

                meta = {
                    "op_settled": op1, "op_unsettled": op2,
                    "tipos_acc": tipos_acc, "syn_acc": syn_acc, "extra_acc": extra_acc,
                    "usd_acc": usd_acc, "usd_ts": usd_ts,
                    "op1_acc_us": op1_acc_us, "op2_acc_us": op2_acc_us, "amb_us": amb_us,
                    "op2_stake_minor": op2_tks[0]["planned_minor"],
                    "backup_filename": bk_res["filename"],
                }

            port = _free_port()
            origin = f"http://127.0.0.1:{port}"
            routes = RouteRegistry()
            register_bettracker_routes(routes, co, origin, auth_file)
            hub = SimpleNamespace(books=lambda: [{"name": "Tipos"}, {"name": "SYNOTtip"}])
            server = make_server(hub, arb, "127.0.0.1", port, routes=routes,
                                 operator_origin=origin, bettracker_enabled=True)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            try:
                yield {"base": origin, "key": key, "meta": meta, "clock": clock}
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
        finally:
            co.close()


class BetTrackerProLiveE2ETest(unittest.TestCase):
    shots = os.environ.get("BT_LIVE_SHOTS") or (
        sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else ""
    )

    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(
            executable_path=chromium_exe(cls._pw),
            headless=True,
            args=["--no-first-run", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
        )

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()

    def _assert_no_overflow(self, page, label):
        dims = page.evaluate("() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth })")
        self.assertLessEqual(dims["sw"], dims["iw"], f"Horizontal overflow on {label}: {dims}")

    def test_degraded_no_backup_readiness_live(self):
        """Phase A: Real server without --bettracker-backups enforces MANUAL_FACTS_ONLY."""
        with live_server(with_backup=False) as srv:
            with self._browser.new_context(viewport=VIEWPORTS[0], service_workers="block") as ctx:
                page = ctx.new_page()
                page.set_default_timeout(10000)
                console_errors, page_errors, bad_http, external = [], [], [], []
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("response", lambda r: bad_http.append((r.status, r.url)) if r.status >= 400 else None)

                def guard(r):
                    if r.request.url.startswith(srv["base"] + "/") and srv["key"] not in r.request.url:
                        r.continue_()
                    else:
                        external.append(r.request.url)
                        r.abort()

                ctx.route("**/*", guard)
                page.goto(srv["base"] + "/operator/bettracker/")
                expect(page.locator("#backup-meta-badge")).to_be_hidden()
                page.locator("#key-input").fill(srv["key"])
                page.locator("#unlock-form button").click()
                expect(page.locator("#appshell")).to_be_visible()
                expect(page.locator("#backup-meta-badge")).to_contain_text("Záloha: chýba/neoverená")
                rd = page.locator("#readiness-center")
                expect(rd).to_be_visible()
                expect(rd).to_contain_text("MANUAL · len evidencia faktov")
                expect(rd).to_contain_text("Nová expozícia blokovaná")
                expect(rd).to_contain_text("Automatické podávanie: VYPNUTÉ")
                self._assert_no_overflow(page, "degraded-1440x900")
                self.assertEqual((console_errors, page_errors, bad_http, external), ([], [], [], []))

    def test_full_six_features_live_desktop_and_mobile(self):
        """Phase B: Real server with verified backup, settled/unsettled/rejected/unknown ops, CSV & XLSX."""
        shot_dir = Path(self.shots) if self.shots else None
        if shot_dir:
            shot_dir.mkdir(parents=True, exist_ok=True)

        for vp in VIEWPORTS:
            tag = f"{vp['width']}x{vp['height']}"
            with self.subTest(viewport=tag), live_server(with_backup=True) as srv:
                meta = srv["meta"]
                with self._browser.new_context(viewport=vp, service_workers="block") as ctx:
                    page = ctx.new_page()
                    page.set_default_timeout(10000)
                    console_errors, page_errors, bad_http, external = [], [], [], []
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda e: page_errors.append(str(e)))
                    page.on("response", lambda r: bad_http.append((r.status, r.url)) if r.status >= 400 else None)

                    def guard(r):
                        if r.request.url.startswith(srv["base"] + "/") and srv["key"] not in r.request.url:
                            r.continue_()
                        else:
                            external.append(r.request.url)
                            r.abort()

                    ctx.route("**/*", guard)

                    def shot(name):
                        if shot_dir:
                            page.screenshot(path=str(shot_dir / f"live-pro-{tag}-{name}.png"), full_page=True)

                    page.goto(srv["base"] + "/operator/bettracker/")
                    expect(page.locator("#backup-meta-badge")).to_be_hidden()
                    page.locator("#key-input").fill(srv["key"])
                    page.locator("#unlock-form button").click()
                    expect(page.locator("#appshell")).to_be_visible()

                    # 1. Real Readiness Center + Verified Backup Metadata
                    expect(page.locator("#backup-meta-badge")).to_be_visible()
                    expect(page.locator("#backup-meta-badge")).to_contain_text("Záloha: overená")
                    rd = page.locator("#readiness-center")
                    expect(rd).to_be_visible()
                    expect(rd).to_contain_text("MANUAL · záloha overená")
                    expect(rd).to_contain_text(meta["backup_filename"])
                    expect(rd).to_contain_text("FortunaSK")
                    expect(rd).to_contain_text("Automatické podávanie: VYPNUTÉ")

                    # 3. Real Action Center (unknown_submission + partial_leg_fill + stale_balance, ZERO auto-retry)
                    ac = page.locator("#action-center")
                    expect(ac).to_be_visible()
                    expect(ac).to_contain_text("Najprv vyrieš toto")
                    expect(ac).to_contain_text("Neisté podanie")
                    expect(ac).to_contain_text("Bez automatického opakovania")
                    for txt in ac.locator("button, a").all_inner_texts():
                        self.assertNotIn("retry", txt.lower())
                        self.assertNotIn("opakovať", txt.lower())
                    self._assert_no_overflow(page, f"live-{tag}/overview")
                    shot("overview")

                    # 2. Real Bankroll & True Drawdown Control Panel (net of deposits/withdrawals)
                    page.locator('[data-view="bankroll"]').click()
                    expect(page.locator('[data-bankroll-currency="EUR"]')).to_be_visible()
                    expect(page.locator("#view")).to_contain_text("Skutočná strata a drawdown")
                    expect(page.locator("#view")).to_contain_text("50,00")  # deposit separated
                    expect(page.locator("#view")).to_contain_text("40,00")  # withdrawal separated
                    expect(page.locator("#gubbing-risk-panel")).to_contain_text("Riziko limitu zisku / obmedzenia účtu (gubbing)")
                    expect(page.locator("#gubbing-risk-panel")).to_contain_text("Kladný zisk — nie strata bankrollu")
                    self._assert_no_overflow(page, f"live-{tag}/bankroll")
                    shot("bankroll")

                    # 2b + 6. Real Accounts view: gubbing relabel + 1-52 weeks selector
                    page.locator('[data-view="accounts"]').click()
                    expect(page.locator(f'[data-account-card="{meta["tipos_acc"]}"]')).to_contain_text("Riziko limitu zisku (gubbing)")
                    self.assertEqual(page.locator(f'select[id="rule-health_weeks-{meta["tipos_acc"]}"] option').count(), 52)
                    self._assert_no_overflow(page, f"live-{tag}/accounts")

                    # 4 + 6. Real Reports: P/L Attribution (settled vs unsettled) + rejected drilldown + 1-52 weeks
                    page.locator('[data-view="report"]').click()
                    rep_attr = page.locator("#report-attribution")
                    expect(rep_attr).to_be_visible()
                    expect(page.locator(f'tr[data-attr-op="{meta["op_settled"]}"]')).to_contain_text("vyrovnané")
                    expect(page.locator(f'tr[data-attr-op="{meta["op_settled"]}"]')).to_contain_text("+56,87")
                    unsettled_row = page.locator(f'tr[data-attr-op="{meta["op_unsettled"]}"]')
                    expect(unsettled_row).to_contain_text("nevyrovnané")
                    self.assertNotIn("56,87", unsettled_row.inner_text())

                    # Click real rejected-ticket drilldown in Reports (rejected leg is on synottip)
                    page.locator("details").filter(has_text="Kontá v tomto období").first.locator("summary").click()
                    page.locator(f'[data-action="report-drill"][data-basis="rejected"][data-account="{meta["syn_acc"]}"]').first.click()
                    expect(page.locator("[data-drill-slot]").first).to_contain_text("limit_stavkovky")
                    self._assert_no_overflow(page, f"live-{tag}/report")
                    shot("report")

                    # Real 1-52 week selector query against real /v2/report?period=week&weeks=12
                    page.locator("#r-period").select_option("week")
                    page.locator("#r-weeks").select_option("12")
                    with page.expect_response(lambda r: "/v2/report?" in r.url and "weeks=12" in r.url) as rep_resp:
                        page.locator("#report-filters button[type=submit]").click()
                    self.assertEqual(rep_resp.value.status, 200)

                    # Open real unsettled Op 2 detail from Operations -> MUST NEVER show final P/L
                    page.locator('[data-view="operations"]').click()
                    page.locator(f'tr[data-open-op="{meta["op_unsettled"]}"]').click()
                    expect(page.locator("#op-attribution")).to_be_visible()
                    expect(page.locator("#op-attribution")).to_contain_text("Nevyrovnané — konečný P/L sa nezobrazuje")
                    self._assert_no_overflow(page, f"live-{tag}/op-unsettled")

                    # 5a. Real Offline CSV upload -> real /v2/statements/preview -> explicit Confirm -> real /v2/statements/confirm
                    page.locator('[data-view="statements"]').click()
                    t1_str = datetime.fromtimestamp(meta["op1_acc_us"] / 1_000_000, TZ).strftime("%Y-%m-%d %H:%M:%S")
                    t2_str = datetime.fromtimestamp(meta["op2_acc_us"] / 1_000_000, TZ).strftime("%Y-%m-%d %H:%M:%S")
                    ta_str = datetime.fromtimestamp(meta["amb_us"] / 1_000_000, TZ).strftime("%Y-%m-%d %H:%M:%S")
                    op2_stake_str = f"{meta['op2_stake_minor'] / 100:.2f}".replace(".", ",")
                    csv_text = (
                        "\ufeffČíslo tiketu;Dátum;Typ;Vklad;Kurz;Výhra;Poplatok;Stav;Zostatok\n"
                        f"LIVE-TIP-100;{t1_str};Stávka;47,60;2,20;104,72;0,25;Vyhratý;\n"
                        f"LIVE-TIP-200;{t2_str};Stávka;{op2_stake_str};2,20;88,00;0,00;Vyhratý;\n"
                        f";{ta_str};Stávka;20,00;2,00;;;Otvorený;\n"
                        f";{ta_str};Zostatok;;;;;;150,00\n"
                    )
                    page.locator("#stmt-book").select_option("tipos")
                    page.locator("#stmt-account").select_option(meta["tipos_acc"])
                    page.locator("#stmt-file").set_input_files({
                        "name": "tipos_live_vypis.csv",
                        "mimeType": "text/csv",
                        "buffer": csv_text.encode("utf-8"),
                    })
                    with page.expect_response("**/v2/statements/preview") as prev_resp:
                        page.locator("#stmt-preview-btn").click()
                    self.assertEqual(prev_resp.value.status, 200, prev_resp.value.text())
                    prev_json = prev_resp.value.json()
                    self.assertEqual(prev_json["summary"]["exact_match"], 1, prev_json["summary"])
                    self.assertEqual(prev_json["summary"]["discrepancy"], 1, prev_json["summary"])
                    self.assertEqual(prev_json["summary"]["ambiguous"], 1, prev_json["summary"])
                    self.assertEqual(prev_json["summary"]["balance_only_row"], 1, prev_json["summary"])

                    prev_card = page.locator("#stmt-preview-card")
                    expect(prev_card).to_be_visible()
                    expect(prev_card).to_contain_text("Presná zhoda")
                    expect(prev_card).to_contain_text("Rozdiel polí")
                    expect(prev_card).to_contain_text("Nejednoznačné (ručný výber)")
                    expect(prev_card).to_contain_text("Len informačné")
                    bal_tr = prev_card.locator('tr[data-stmt-class="balance_only_row"]')
                    self.assertEqual(bal_tr.locator("select").count(), 0)
                    self._assert_no_overflow(page, f"live-{tag}/statements-csv")
                    shot("statements")

                    # Explicit Confirm against real /v2/statements/confirm
                    page.locator('[data-action="stmt-confirm"]').click()
                    expect(page.locator("#confirm-overlay")).to_be_visible()
                    page.locator("#confirm-check").check()
                    with page.expect_response("**/v2/statements/confirm") as conf_resp:
                        page.locator("#confirm-ok").click()
                    self.assertEqual(conf_resp.value.status, 200, conf_resp.value.text())
                    expect(page.locator("#stmt-confirm-result")).to_be_visible()
                    expect(page.locator("#stmt-confirm-result")).to_contain_text("Potvrdenie výpisu zapísané")

                    # 5b. Real Offline .xlsx upload -> real /v2/statements/preview
                    page.locator("#stmt-book").select_option("tipos")
                    page.locator("#stmt-account").select_option(meta["tipos_acc"])
                    xlsx_bytes = _make_xlsx([
                        ["ticket_id", "timestamp", "type", "stake", "odds", "payout", "fee", "status", "balance"],
                        ["LIVE-TIP-100", t1_str, "bet", "47.60", "2.2", "104.72", "0.25", "won", ""],
                        ["", ta_str, "balance", "", "", "", "", "", "150.00"],
                    ])
                    page.locator("#stmt-file").set_input_files({
                        "name": "tipos_live_vypis.xlsx",
                        "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        "buffer": xlsx_bytes,
                    })
                    with page.expect_response("**/v2/statements/preview") as xlsx_resp:
                        page.locator("#stmt-preview-btn").click()
                    self.assertEqual(xlsx_resp.value.status, 200, xlsx_resp.value.text())
                    xlsx_json = xlsx_resp.value.json()
                    self.assertEqual(xlsx_json["summary"]["exact_match"], 1, xlsx_json["summary"])
                    self.assertEqual(xlsx_json["summary"]["balance_only_row"], 1, xlsx_json["summary"])
                    expect(page.locator("#stmt-preview-card")).to_contain_text("tipos_live_vypis.xlsx")

                    # 6. Real Server-side Audit Filters (without requiring op/ticket!)
                    page.locator('[data-view="audit"]').click()
                    expect(page.locator("#audit-filters")).to_be_visible()
                    page.locator("#a-book").select_option("synottip")
                    page.locator("#a-kind").fill("reject")
                    page.locator("#a-q").fill("limit_stavkovky")
                    with page.expect_response(lambda r: "/v2/audit?" in r.url and "kind=reject" in r.url) as aud_resp:
                        page.locator("#audit-filters button[type=submit]").click()
                    self.assertEqual(aud_resp.value.status, 200)
                    aud_json = aud_resp.value.json()
                    self.assertGreaterEqual(len(aud_json["items"]), 1)
                    self.assertTrue(all(ev["kind"] == "reject" for ev in aud_json["items"]))
                    self._assert_no_overflow(page, f"live-{tag}/audit")

                    # Lock wipes all BetTracker Pro data from DOM & storage
                    page.locator("#lock-btn").click()
                    expect(page.locator("#lockscreen")).to_be_visible()
                    expect(page.locator("#appshell")).to_be_hidden()
                    expect(page.locator("#backup-meta-badge")).to_be_hidden()
                    self.assertEqual(page.locator("#view").inner_html(), "")
                    self.assertEqual(page.evaluate("() => [localStorage.length, sessionStorage.length]"), [0, 0])

                    self.assertEqual(console_errors, [], f"Console errors ({tag}): {console_errors}")
                    self.assertEqual(page_errors, [], f"Page errors ({tag}): {page_errors}")
                    self.assertEqual(bad_http, [], f"HTTP >=400 ({tag}): {bad_http}")
                    self.assertEqual(external, [], f"External requests ({tag}): {external}")

    def test_non_eur_usd_statement_preview_and_confirm_live(self):
        """Regression P1-3: Non-EUR (USD) statement preview -> confirm preserves currency (200, never 409)."""
        with live_server(with_backup=True) as srv:
            meta = srv["meta"]
            with self._browser.new_context(viewport=VIEWPORTS[0], service_workers="block") as ctx:
                page = ctx.new_page()
                page.set_default_timeout(10000)
                console_errors, page_errors, bad_http, external = [], [], [], []
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("response", lambda r: bad_http.append((r.status, r.url)) if r.status >= 400 else None)

                def guard(r):
                    if r.request.url.startswith(srv["base"] + "/") and srv["key"] not in r.request.url:
                        r.continue_()
                    else:
                        external.append(r.request.url)
                        r.abort()

                ctx.route("**/*", guard)
                page.goto(srv["base"] + "/operator/bettracker/")
                page.locator("#key-input").fill(srv["key"])
                page.locator("#unlock-form button").click()
                expect(page.locator("#appshell")).to_be_visible()

                page.locator('[data-view="statements"]').click()
                page.locator("#stmt-book").select_option("stake")
                page.locator("#stmt-account").select_option(meta["usd_acc"])
                page.locator("#stmt-currency").fill("USD")

                usd_ts_str = datetime.fromtimestamp(meta["usd_ts"] / 1_000_000, TZ).strftime("%Y-%m-%d %H:%M:%S")
                usd_csv = (
                    "ticket_id,timestamp,type,stake,odds,status,currency,balance\n"
                    f"STAKE-USD-101,{usd_ts_str},bet,35.00,1.95,open,USD,\n"
                    f",{usd_ts_str},balance,,,,USD,465.00\n"
                ).encode("utf-8")
                page.locator("#stmt-file").set_input_files({
                    "name": "stake_usd_statement.csv",
                    "mimeType": "text/csv",
                    "buffer": usd_csv,
                })
                with page.expect_response("**/v2/statements/preview") as prev_resp:
                    page.locator("#stmt-preview-btn").click()
                self.assertEqual(prev_resp.value.status, 200, prev_resp.value.text())
                prev_json = prev_resp.value.json()
                self.assertEqual(prev_json["currency"], "USD")
                self.assertEqual(prev_json["summary"]["exact_match"], 1, prev_json["summary"])
                self.assertEqual(prev_json["summary"]["balance_only_row"], 1, prev_json["summary"])

                page.locator('[data-action="stmt-confirm"]').click()
                expect(page.locator("#confirm-overlay")).to_be_visible()
                expect(page.locator("#confirm-body")).to_contain_text("USD")
                page.locator("#confirm-check").check()
                with page.expect_response("**/v2/statements/confirm") as conf_resp:
                    page.locator("#confirm-ok").click()
                self.assertEqual(conf_resp.value.status, 200, conf_resp.value.text())
                sent = conf_resp.value.request.post_data_json
                self.assertEqual(sent.get("currency"), "USD")
                conf_json = conf_resp.value.json()
                self.assertEqual(conf_json["applied"]["acknowledged"], 1)
                self.assertEqual(conf_json["applied"]["ignored"], 1)
                expect(page.locator("#stmt-confirm-result")).to_be_visible()
                expect(page.locator("#stmt-confirm-result")).to_contain_text("Potvrdenie výpisu zapísané")
                self.assertEqual((console_errors, page_errors, bad_http, external), ([], [], [], []))


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
