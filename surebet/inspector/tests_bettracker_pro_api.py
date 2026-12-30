"""Offline HTTP integration tests for BetTracker Pro APIs (Features 1–6).

Spins up real `make_server`, `register_bettracker_routes`, `Ledger`, and `Coordinator`
on loopback (127.0.0.1:0). Verifies:
  - Feature 1: GET /v2/readiness + backup_meta in /v2/overview & /v2/daily (never lowers backup safety)
  - Feature 2: GET /v2/bankroll (withdrawal-immune drawdown, profit_limit_risk, exposure, concentration, unlock)
  - Feature 3: GET /v2/actions + enriched /v2/overview alerts (auto_retry_allowed: false, Slovak instructions)
  - Feature 4: GET /v2/attribution (settled exact-cent reconciliation, unsettled final_pnl_minor: null)
  - Feature 5: POST /v2/statements/preview & /v2/statements/confirm HTTP auth, >64KiB body cap, double-auth
  - Feature 6: server-side /v2/audit filters, rejected-ticket drilldown, 1–52 week selector, open-review age
  - Security: 403 {"error":"forbidden"} with zero CORS / zero public leak on all endpoints; MANUAL mode only.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import uuid
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

from . import server as srv_mod
from . import tests_betproof as feed
from .bettracker import Coordinator, register_bettracker_routes
from .bettracker_test_server import _guard
from .redesign.bettracker_schema import migrate
from .redesign.bettracker_store import Ledger
from .server import RouteRegistry, make_server
from .tests_bettracker_v2 import configure, request

KEY = "cd" * 32
ORIGIN = "http://127.0.0.1:8790"
NETLOC = "127.0.0.1:8790"
CREDS = {"Host": NETLOC, "Authorization": f"Bearer {KEY}"}
POST_HDRS = {**CREDS, "Origin": ORIGIN, "Content-Type": "application/json"}


def _tmp_dir():
    base = "/private/tmp" if Path("/private/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(dir=base)


def _write_auth(path: Path, key: str = KEY) -> None:
    path.write_text(hashlib.sha256(key.encode("ascii")).hexdigest() + "\n", encoding="ascii")
    os.chmod(path, 0o600)


def _call(port: int, method: str, path: str, body=None, headers=None, raw: bytes | None = None):
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        payload = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        conn.request(method, path, payload, headers or {})
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, hdrs, data
    finally:
        conn.close()


@contextmanager
def _running(coord, auth_file: Path, static_dir: Path):
    old_static = srv_mod.STATIC
    srv_mod.STATIC = static_dir
    routes = RouteRegistry()
    register_bettracker_routes(routes, coord, ORIGIN, auth_file)
    hub = SimpleNamespace(books=lambda: [{"name": "FortunaSK"}])
    arb = SimpleNamespace()
    server = make_server(hub, arb, "127.0.0.1", 0, routes=routes, operator_origin=ORIGIN, bettracker_enabled=True)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        srv_mod.STATIC = old_static


def _make_static(root: Path) -> Path:
    sdir = root / "static"
    sdir.mkdir(exist_ok=True)
    (sdir / "index.html").write_text("<!doctype html><html><head></head><body></body></html>")
    (sdir / "bettracker.html").write_text("<!doctype html><html><head></head><body>BT</body></html>")
    (sdir / "bettracker.js").write_text('"use strict";')
    (sdir / "bettracker.css").write_text("body{}")
    return sdir


class _FakeStmtCoordinator:
    """Tests statement HTTP boundary (including >64KiB payloads and double-auth revocation)."""

    def __init__(self, rotate=None):
        self.rotate = rotate
        self.previews = []
        self.confirms = []

    def read(self, resource, filters):
        return {"resource": resource, "filters": filters}

    def command(self, command, *, authorize):
        authorize()
        return {"request_id": command["request_id"], "duplicate": False}

    def statement_preview(self, payload):
        self.previews.append(payload)
        return {
            "preview_id": "prev-123",
            "bookmaker": payload["bookmaker"],
            "row_count": 1,
            "summary": {"exact_match": 1, "discrepancy": 0, "ambiguous": 0,
                        "unmatched_statement": 0, "unmatched_ledger": 0, "balance_only_row": 0},
            "rows": [],
            "unmatched_ledger_tickets": [],
        }

    def statement_confirm(self, payload, *, authorize=None):
        if authorize:
            authorize()
        if self.rotate is not None:
            rot, self.rotate = self.rotate, None
            rot()
            if authorize:
                authorize()
        self.confirms.append(payload)
        return {
            "request_id": payload["request_id"],
            "duplicate": False,
            "preview_id": payload["preview_id"],
            "applied": {"attached_external_ids": 1, "reviews_opened": 0, "acknowledged": 0, "ignored": 0},
            "last_seq": 1,
        }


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


def test_full_pro_endpoints_and_security():
    with _tmp_dir() as tmp:
        root = Path(tmp).resolve()
        os.chmod(root, 0o700)
        static_dir = _make_static(root)
        auth = root / "auth.hash"
        _write_auth(auth)

        # --- Phase A: WITHOUT --bettracker-backups (MANUAL_FACTS_ONLY) ---
        clock = feed.MutableClock(1_767_268_800)  # Keep the whole lifecycle within one Bratislava backup day.
        db_path = root / "v2_nobackup.db"
        scanner_path = root / "scanner.json"
        migrate(None, db_path, now=clock.us())
        sel = feed.make_selection(clock)
        first_seen = clock.t - 50
        arb = feed.FakeArb(clock, *feed.make_inspector_row(clock, sel))
        arb.revalidator = SimpleNamespace(min_profit_pct=1.0)
        feed.refresh(arb, scanner_path, clock, sel, first_seen)

        store_no_bk = Ledger(db_path, now=clock.us, backup_dir=None)
        co_no_bk = Coordinator(store_no_bk, arb, scanner_path, _guard, clock)
        co_no_bk.recover(clock.us(), startup=True)
        try:
            with _running(co_no_bk, auth, static_dir) as port:
                # 1. Auth & zero public leak on ALL new endpoints
                for path in ("/api/bettracker/v2/readiness", "/api/bettracker/v2/bankroll",
                             "/api/bettracker/v2/actions", "/api/bettracker/v2/attribution"):
                    for bad_hdrs in (
                        {"Host": NETLOC},
                        {**CREDS, "Authorization": "Bearer " + "00" * 32},
                        {**CREDS, "Host": "evil.example"},
                        {**CREDS, "Origin": "http://127.0.0.1:9999"},
                    ):
                        st, hdrs, raw = _call(port, "GET", path, headers=bad_hdrs)
                        assert st == 403 and set(json.loads(raw)) == {"error"}, (path, st, raw)
                        assert "access-control-allow-origin" not in hdrs
                # Public route never leaks balances/BetTracker
                st, _, raw = _call(port, "GET", "/api/books", headers={"Host": NETLOC})
                assert st == 200 and json.loads(raw) == [{"name": "FortunaSK"}]

                # 2. Readiness without backup_dir -> MANUAL_FACTS_ONLY, new_exposure_allowed=False
                st, _, raw = _call(port, "GET", "/api/bettracker/v2/readiness", headers=CREDS)
                assert st == 200
                rd = json.loads(raw)
                assert rd["mode"] == "MANUAL"
                assert rd["mode_label"] == "MANUAL_FACTS_ONLY"
                assert rd["new_exposure_allowed"] is False
                assert rd["backup"]["configured"] is False
                assert rd["backup"]["verified"] is False
                assert rd["remediation_steps"]
        finally:
            co_no_bk.close()

        # --- Phase B: WITH --bettracker-backups and full lifecycle operations ---
        bdir = root / "backups"
        bdir.mkdir(mode=0o700)
        db2 = root / "v2.db"
        migrate(None, db2, now=clock.us())
        store = Ledger(db2, now=clock.us, backup_dir=bdir)
        co = Coordinator(store, arb, scanner_path, _guard, clock)
        co.recover(clock.us(), startup=True)
        try:
            acc_ids = [configure(store, b.lower(), clock.us()) for b, *_ in feed.BOOKS]
            # Add a second un-reconciled account without payout_verified to test readiness + stale_balance
            new_acc = _cmd(co, "account", book="fortuna", alias="extra", currency="EUR", scale=2)["detail"]["account"]

            # Owner deposit + withdrawal on acc_ids[0] (must NOT look like drawdown!)
            clock.advance(1)  # Both movements are later than the reconciled opening.
            ev_dep = {"type": "account_statement", "reference": "dep-1", "at_us": clock.us()}
            _cmd(co, "cash", account=acc_ids[0], kind="deposit", amount_minor=5000,
                 effective_us=clock.us(), evidence=ev_dep)
            ev_wd = {"type": "account_statement", "reference": "wd-1", "at_us": clock.us()}
            _cmd(co, "cash", account=acc_ids[0], kind="withdrawal", amount_minor=4000,
                 effective_us=clock.us(), evidence=ev_wd)

            # Execute a real 2-leg operation: leg 0 accepted & settled won (with 25c fee), leg 1 rejected!
            feed.refresh(arb, scanner_path, clock, sel, first_seen)
            op1 = _cmd(co, "select", **sel)["detail"]["op"]
            _cmd(co, "quote", op_id=op1, accounts=acc_ids, budget_minor=10000, order=[0, 1])
            plan = co.read("operations", {"id": op1})["items"][0]["plans"][0]
            _cmd(co, "reserve", op_id=op1, rev=plan["rev"], consent_hash=plan["consent_hash"])
            checks = []
            for i, tk in enumerate(co.read("operations", {"id": op1})["items"][0]["tickets"]):
                clock.advance(5)
                feed.refresh(arb, scanner_path, clock, sel, first_seen)
                prep = _cmd(co, "prepare", op_id=op1, ticket_idx=i, method="manual")["detail"]
                _cmd(co, "prepared", op_id=op1, ticket_idx=i, prepare_id=prep["prepare_id"],
                     observed_odds=tk["planned_odds"], selection_checked=True)
                checks.append({"ticket": tk["id"], "account": tk["account"],
                               "stake_minor": tk["planned_minor"], "odds": tk["planned_odds"],
                               "identity_checked": True})
            clock.advance(5)
            feed.refresh(arb, scanner_path, clock, sel, first_seen)
            _cmd(co, "ready", op_id=op1, checks=checks, consent_hash=plan["consent_hash"])
            clock.advance(5)
            feed.refresh(arb, scanner_path, clock, sel, first_seen)
            _cmd(co, "intent", op_id=op1, ticket_idx=0, declared_minor=4760,
                 declared_odds="2.2", consent_hash=plan["consent_hash"])
            clock.advance(5)
            _cmd(co, "accept", op_id=op1, ticket_idx=0, external_id="EXT-100",
                 accepted_minor=4760, accepted_odds="2.2", accepted_us=clock.us(),
                 submitted_us=clock.us(), evidence={"type": "account_history", "reference": "r-a0", "at_us": clock.us()})
            # Leg 1 intent -> reject (creates rejected ticket drilldown item!)
            clock.advance(5)
            feed.refresh(arb, scanner_path, clock, sel, first_seen)
            cont = _cmd(co, "continuation", op_id=op1)["detail"]
            _cmd(co, "intent", op_id=op1, ticket_idx=1, declared_minor=5236, declared_odds="2",
                 consent_hash=plan["consent_hash"], continuation_hash=cont["continuation_hash"])
            clock.advance(5)
            _cmd(co, "reject", op_id=op1, ticket_idx=1, reason="limit_stavkovky",
                 effective_us=clock.us(), attempted_minor=5236,
                 evidence={"type": "account_history", "reference": "r-rej1", "at_us": clock.us()})

            # Advance time by 120s so open reviews & waiting items have measurable age_seconds
            clock.advance(120)

            with _running(co, auth, static_dir) as port:
                # --- Feature 1: Readiness & backup metadata ---
                st, _, raw = _call(port, "GET", "/api/bettracker/v2/readiness", headers=CREDS)
                assert st == 200, raw
                rd = json.loads(raw)
                assert rd["mode"] == "MANUAL"
                assert rd["mode_label"] == "MANUAL_BACKUP_VERIFIED"
                assert rd["new_exposure_allowed"] is True
                assert rd["backup"]["verified"] is True
                assert rd["backup"]["latest_filename"]
                assert rd["backup"]["size_bytes"] > 0
                assert rd["backup"]["sha256_prefix"] and len(rd["backup"]["sha256_prefix"]) == 12
                extra_rd = next(a for a in rd["accounts_readiness"] if a["account"] == new_acc)
                assert extra_rd["statement_fresh"] is False and extra_rd["payout_verified"] is False
                assert {b["code"] for b in extra_rd["blockers"]} >= {"missing_policy", "stale_statement"}

                # Overview & daily include backup_meta
                ov = json.loads(_call(port, "GET", "/api/bettracker/v2/overview", headers=CREDS)[2])
                assert ov["backup_meta"]["verified"] is True
                daily = json.loads(_call(port, "GET", "/api/bettracker/v2/daily", headers=CREDS)[2])
                assert daily["backup_meta"]["verified"] is True

                # --- Feature 3: Action Center (/v2/actions) + Open-review age ---
                st, _, raw = _call(port, "GET", "/api/bettracker/v2/actions", headers=CREDS)
                assert st == 200, raw
                acts = json.loads(raw)
                assert acts["counts"]["total"] >= 2
                assert acts["counts"]["partial_leg_fill"] >= 1
                assert acts["counts"]["stale_balance"] >= 1
                for item in acts["items"]:
                    assert item["auto_retry_allowed"] is False, item
                    assert isinstance(item["exact_next_manual_check"], str) and item["exact_next_manual_check"]
                # Verify overview.alerts keeps `id` ONLY on real reviews
                for al in ov["alerts"]:
                    assert al["auto_retry_allowed"] is False
                    if "id" in al:
                        assert al["review_id"] == al["id"]
                        assert al["opened_us"] is not None
                        assert al["age_seconds"] >= 0

                # --- Feature 4: Unsettled operation MUST NOT show final P/L ---
                st, _, raw = _call(port, "GET", "/api/bettracker/v2/attribution", headers=CREDS)
                assert st == 200, raw
                attr_open = json.loads(raw)
                op_item = next(x for x in attr_open["items"] if x["op_id"] == op1)
                assert op_item["status"] == "unsettled"
                assert op_item["final_pnl_minor"] is None
                assert op_item["buckets"] is None

                # --- Settle leg 0 (decision without credit -> settled_unpaid!) ---
                _cmd(co, "decision", op_id=op1, ticket_idx=0, result="won",
                     decided_us=clock.us(), cost_minor=4760,
                     evidence={"type": "account_history", "reference": "r-dec0", "at_us": clock.us()})
                clock.advance(30)
                acts_unpaid = json.loads(_call(port, "GET", "/api/bettracker/v2/actions", headers=CREDS)[2])
                assert acts_unpaid["counts"]["settled_unpaid"] >= 1
                unpaid_item = next(x for x in acts_unpaid["items"] if x["category"] == "settled_unpaid")
                assert unpaid_item["amount_at_risk_minor"] == 4760
                assert unpaid_item["elapsed_wait_seconds"] >= 30
                assert unpaid_item["auto_retry_allowed"] is False

                # Still unsettled until credited!
                attr_unpaid = json.loads(_call(port, "GET", "/api/bettracker/v2/attribution", headers=CREDS)[2])
                op_unpaid = next(x for x in attr_unpaid["items"] if x["op_id"] == op1)
                assert op_unpaid["status"] == "unsettled" and op_unpaid["final_pnl_minor"] is None

                # Credit leg 0 with 25c fee -> op1 is now settled!
                dec_seq = co.read("operations", {"id": op1})["items"][0]["tickets"][0]["decisions"][0]["seq"]
                _cmd(co, "credit", op_id=op1, ticket_idx=0, decision_seq=dec_seq,
                     cost_minor=4760, gross_minor=10472, fee_minor=25, credited_us=clock.us(),
                     evidence={"type": "account_history", "reference": "r-cr0", "at_us": clock.us()})

                attr_done = json.loads(_call(port, "GET", "/api/bettracker/v2/attribution", headers=CREDS)[2])
                op_done = next(x for x in attr_done["items"] if x["op_id"] == op1)
                assert op_done["status"] == "settled"
                assert op_done["final_pnl_minor"] == 10472 - 25 - 4760  # +5687
                assert op_done["buckets"]["fees_deductions"] == -25
                assert op_done["buckets"]["partial_execution"] == 5236  # avoided losing leg 1!
                assert sum(op_done["buckets"].values()) == op_done["delta_plan_to_actual_minor"]

                # --- Feature 2: Bankroll & drawdown over HTTP ---
                st, _, raw = _call(port, "GET", "/api/bettracker/v2/bankroll", headers=CREDS)
                assert st == 200, raw
                bk = json.loads(raw)
                eur = bk["by_currency"][0]
                assert eur["withdrawals_minor"] == 4000
                assert eur["deposits_minor"] == 5000
                assert eur["realized_betting_pnl_minor"] == 5687
                assert eur["current_drawdown_minor"] == 0
                assert bk["profit_limit_risk"]
                assert all(p["alert_kind"] == "profit_limit_risk" for p in bk["profit_limit_risk"])

                # --- Feature 6: Quick Backend Fixes ---
                # 6a. Server-side audit filters (without requiring op or ticket!)
                st, _, raw = _call(port, "GET", "/api/bettracker/v2/audit?kind=reject&q=limit_stavkovky&limit=10&offset=0", headers=CREDS)
                assert st == 200, raw
                aud = json.loads(raw)
                assert aud["total"] == 1 and len(aud["items"]) == 1
                assert aud["items"][0]["kind"] == "reject"
                assert aud["offset"] == 0 and aud["limit"] == 10
                # Filter by bookmaker
                st, _, raw = _call(port, "GET", "/api/bettracker/v2/audit?book=fortuna&limit=5", headers=CREDS)
                assert st == 200 and json.loads(raw)["total"] >= 1
                # Invalid offset / overly long q (>256 chars) -> 400
                st, _, _ = _call(port, "GET", "/api/bettracker/v2/audit?offset=abc", headers=CREDS)
                assert st == 400
                st, _, raw = _call(port, "GET", "/api/bettracker/v2/audit?q=" + ("a" * 257), headers=CREDS)
                assert st == 400 and json.loads(raw)["error"] == "invalid_request", (st, raw)

                # P1-2 HTTP regression: huge scientific exponent in CSV preview returns 200 with row errors, NEVER 500
                huge_csv = b"ticket_id;stake;odds;status\nT-OVR;1e9999999;1e50000;won\n"
                st, _, raw = _call(
                    port, "POST", "/api/bettracker/v2/statements/preview",
                    {"bookmaker": "fortuna", "filename": "huge.csv",
                     "content_base64": base64.b64encode(huge_csv).decode("ascii"), "currency": "EUR"},
                    headers=POST_HDRS,
                )
                assert st == 200, (st, raw)
                huge_prev = json.loads(raw)
                assert huge_prev["row_count"] == 1
                assert huge_prev["rows"][0]["statement"]["parse_ok"] is False

                # 6b. Rejected-ticket drilldown
                st, _, raw = _call(port, "GET", "/api/bettracker/v2/tickets?basis=rejected", headers=CREDS)
                assert st == 200, raw
                rej = json.loads(raw)
                assert len(rej["items"]) == 1
                rt = rej["items"][0]
                assert rt["submission"] == "rejected"
                assert rt["reject_reason"] == "limit_stavkovky"
                assert rt["rejected_us"] is not None
                assert rt["attempted_minor"] == 5236
                assert rt["declared_minor"] == 5236
                assert rt["book"]

                # 6c. Full 1–52 week review selector
                for w in (1, 12, 52):
                    st, _, raw = _call(port, "GET", f"/api/bettracker/v2/report?period=week&weeks={w}", headers=CREDS)
                    assert st == 200, (w, st, raw)
                    rep_w = json.loads(raw)
                    assert len(rep_w["buckets"]) == w, (w, len(rep_w["buckets"]))
                for bad_w in ("0", "53", "-1", "abc"):
                    st, _, raw = _call(port, "GET", f"/api/bettracker/v2/report?period=week&weeks={bad_w}", headers=CREDS)
                    assert st == 400 and json.loads(raw)["error"] == "invalid_request", (bad_w, st, raw)

                # 6d. Rogue -wal sidecar next to backup immediately marks readiness unverified (NEVER weakens safety!)
                latest_file = bdir / rd["backup"]["latest_filename"]
                wal_file = Path(str(latest_file) + "-wal")
                wal_file.write_bytes(b"rogue")
                try:
                    rd_wal = json.loads(_call(port, "GET", "/api/bettracker/v2/readiness", headers=CREDS)[2])
                    assert rd_wal["backup"]["verified"] is False
                    assert rd_wal["new_exposure_allowed"] is False
                finally:
                    wal_file.unlink(missing_ok=True)
        finally:
            co.close()


def test_statement_http_boundary_auth_and_size_cap():
    with _tmp_dir() as tmp:
        root = Path(tmp).resolve()
        static_dir = _make_static(root)
        auth = root / "auth.hash"
        _write_auth(auth)
        coord = _FakeStmtCoordinator()
        with _running(coord, auth, static_dir) as port:
            # Payload > 64 KiB (would fail on /command!) succeeds on /statements/preview & /statements/confirm
            big_csv = ("ticket_id;stake;payout\n" + "T1;10.00;20.00\n" * 5000).encode("utf-8")
            assert len(big_csv) > 64 * 1024
            b64 = base64.b64encode(big_csv).decode("ascii")
            prev_body = {"bookmaker": "fortuna", "filename": "vypis.csv", "content_base64": b64, "currency": "EUR"}

            # Missing Origin / missing Bearer / wrong Host -> 403
            for bad_h in (
                {"Host": NETLOC, "Origin": ORIGIN, "Content-Type": "application/json"},
                {**CREDS, "Content-Type": "application/json"},
                {**POST_HDRS, "Origin": "http://localhost:8790"},
            ):
                st, hdrs, raw = _call(port, "POST", "/api/bettracker/v2/statements/preview", prev_body, headers=bad_h)
                assert st == 403 and set(json.loads(raw)) == {"error"}, (st, raw)
                assert "access-control-allow-origin" not in hdrs

            # X-Forwarded-For / query string / bad content-type -> 400
            st, _, _ = _call(port, "POST", "/api/bettracker/v2/statements/preview?x=1", prev_body, headers=POST_HDRS)
            assert st == 400
            st, _, _ = _call(port, "POST", "/api/bettracker/v2/statements/preview", prev_body,
                             headers={**POST_HDRS, "X-Forwarded-For": "1.2.3.4"})
            assert st == 400

            # Valid >64KiB preview -> 200
            st, _, raw = _call(port, "POST", "/api/bettracker/v2/statements/preview", prev_body, headers=POST_HDRS)
            assert st == 200 and json.loads(raw)["preview_id"] == "prev-123"

            # Valid >64KiB confirm -> 200; confirmed=False -> 400
            conf_body = {
                "request_id": str(uuid.uuid4()),
                "confirmed": True,
                "preview_id": "prev-123",
                "bookmaker": "fortuna",
                "filename": "vypis.csv",
                "content_base64": b64,
                "selections": [{"row_id": "r1", "action": "acknowledge_match", "ticket_id": None, "note": "ok"}],
            }
            st, _, _ = _call(port, "POST", "/api/bettracker/v2/statements/confirm",
                             {**conf_body, "confirmed": False}, headers=POST_HDRS)
            assert st == 400
            st, _, raw = _call(port, "POST", "/api/bettracker/v2/statements/confirm", conf_body, headers=POST_HDRS)
            assert st == 200 and json.loads(raw)["applied"]["attached_external_ids"] == 1

            # Revoked key between preflight and write -> 403, zero writes
            before_n = len(coord.confirms)
            coord.rotate = lambda: _write_auth(auth, "ef" * 32)
            st, _, raw = _call(port, "POST", "/api/bettracker/v2/statements/confirm",
                               {**conf_body, "request_id": str(uuid.uuid4())}, headers=POST_HDRS)
            assert st == 403 and json.loads(raw) == {"error": "forbidden"}
            assert len(coord.confirms) == before_n


def test_readiness_fallback_symlink_and_stray_sidecar():
    """P2-3 regression: fallback readiness rejects parent symlinks and stray sidecars."""
    from .redesign import bettracker_readiness as RD

    with _tmp_dir() as tmp:
        root = Path(tmp).resolve()
        os.chmod(root, 0o700)
        real_parent = root / "real_parent"
        real_parent.mkdir(mode=0o700)
        bdir = real_parent / "backups"
        bdir.mkdir(mode=0o700)

        # Parent symlink component must be rejected
        link_parent = root / "link_parent"
        link_parent.symlink_to(real_parent)
        res_link = RD._inspect_ledger_backup_fallback(
            link_parent / "backups", now_us=1_700_000_000_000_000, backed_up=True
        )
        assert res_link["backup_dir_ok"] is False and res_link["verified"] is False
        assert res_link["verify_status"] == "dir_invalid"

        # Stray -wal sidecar in empty dir must fail closed
        stray = bdir / "stray.sqlite3-wal"
        stray.write_bytes(b"rogue")
        res_stray = RD._inspect_ledger_backup_fallback(
            bdir, now_us=1_700_000_000_000_000, backed_up=True
        )
        assert res_stray["verified"] is False and res_stray["verify_status"] == "sidecar_rejected"
        stray.unlink()


def run():
    test_full_pro_endpoints_and_security()
    test_statement_http_boundary_auth_and_size_cap()
    test_readiness_fallback_symlink_and_stray_sidecar()
    print("tests_bettracker_pro_api OK")


if __name__ == "__main__":
    run()
