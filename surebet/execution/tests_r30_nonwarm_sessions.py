"""Focused offline tests for R30 Track B non-warm session classification & keeper recovery."""
from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path
from typing import Any
import unittest

from surebet.execution.pilot_session_keeper import PilotSessionKeeper
from surebet.execution.pilot_store import PilotStore

REPO_ROOT = Path(__file__).resolve().parents[2]
SESSION_PROBE_CLI = REPO_ROOT / "deploy" / "phase-b" / "readonly-pilot" / "bin" / "phaseb-session-probe"
NOW = 1797775000.0


def _load_probe_module():
    loader = importlib.machinery.SourceFileLoader("_r30_phaseb_session_probe_mod", str(SESSION_PROBE_CLI))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PROBE_MOD = _load_probe_module()


class _FakeBridge:
    def __init__(self, replies: dict[str, dict[str, Any]] | None = None) -> None:
        self.replies = dict(replies or {})
        self.calls: list[tuple[str, str]] = []

    def check(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("check", bookmaker))
        if bookmaker in self.replies:
            return dict(self.replies[bookmaker])
        return {
            "ok": True,
            "bookmaker": bookmaker,
            "status": "logged_in",
            "logged_in": True,
            "guest_detected": False,
            "checked_at": NOW,
        }

    def keepalive(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("keepalive", bookmaker))
        raise AssertionError(f"keepalive must not be called for non-live {bookmaker}")

    def relogin(self, bookmaker: str) -> dict[str, Any]:
        self.calls.append(("relogin", bookmaker))
        raise AssertionError(f"relogin must never be called for non-live {bookmaker}")


class _FakeTg:
    def __init__(self) -> None:
        self.alerts: list[dict[str, Any]] = []

    def notify_session_vnc_required(self, **kwargs: Any) -> None:
        self.alerts.append(dict(kwargs))


class _Node:
    def __init__(self, text: str = "") -> None:
        self._text = text

    def is_visible(self) -> bool:
        return True

    def is_disabled(self) -> bool:
        return False

    def inner_text(self) -> str:
        return self._text

    def get_attribute(self, _name: str):
        return None


class _Loc:
    def __init__(self, nodes) -> None:
        self._nodes = list(nodes)

    def count(self) -> int:
        return len(self._nodes)

    def nth(self, idx: int) -> "_Loc":
        return _Loc([self._nodes[idx]] if 0 <= idx < len(self._nodes) else [])

    @property
    def first(self) -> "_Loc":
        return self.nth(0)

    def is_visible(self) -> bool:
        return bool(self._nodes) and self._nodes[0].is_visible()

    def inner_text(self) -> str:
        return self._nodes[0].inner_text() if self._nodes else ""


class _Page:
    def __init__(self, url: str) -> None:
        self.url = url
        self.frames: list[Any] = []

    def title(self) -> str:
        return ""

    def locator(self, selector: str) -> _Loc:
        return _Loc([_Node("")] if selector == "body" else [])


class TestR30ProbeTransientClassification(unittest.TestCase):
    def test_probe_http_5xx_and_load_failed_emit_distinct_transient_gates(self) -> None:
        page = _Page("https://sport.synottip.sk/")
        r503 = PROBE_MOD._inspect_live_page_session(page, "Synottip", {"status": 503, "url": page.url})
        self.assertEqual(r503["gate"]["kind"], "http_5xx")
        self.assertEqual(r503["gate"]["reason"], "http_503")
        self.assertTrue(r503["gate"]["transient"])
        self.assertEqual(r503["reason"], "transient_load_failure")
        self.assertFalse(r503["logged_in"])

        rload = PROBE_MOD._inspect_live_page_session(page, "Synottip", {"status": None, "url": page.url, "loading_failed": True})
        self.assertEqual(rload["gate"]["kind"], "main_document_load_failed")
        self.assertEqual(rload["gate"]["reason"], "main_document_load_failed")
        self.assertTrue(rload["gate"]["transient"])
        self.assertFalse(rload["logged_in"])


class TestR30KeeperTransientAndStartupReconcile(unittest.TestCase):
    def _seed_logged_in(self, store: PilotStore, bk: str, ts: float) -> None:
        store.update_session_state(
            bk,
            {
                "status": "logged_in",
                "logged_in": True,
                "needs_attention": False,
                "attention_reason": None,
                "last_checked_at": ts,
                "keepalive_status": "ok",
                "manual_vnc_required": False,
            },
            now_ts=ts,
        )

    def test_transient_failures_defer_and_preserve_logged_in_without_latching_vnc(self) -> None:
        cases = (
            ("main_document_load_failed", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "needs_attention": True,
                "gate_blocked": True,
                "gate_kind": "main_document_load_failed",
                "attention_reason": "access_gate_blocked:main_document_load_failed",
            }),
            ("http_5xx", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "needs_attention": True,
                "gate_blocked": True,
                "gate_kind": "http_5xx",
                "attention_reason": "access_gate_blocked:http_5xx",
            }),
            ("transport_error", {
                "ok": False,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "error": "transport_error",
            }),
            ("probe_timeout", {
                "ok": False,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "attention_reason": "probe_failed",
                "detail": "Session probe timed out after 45s",
            }),
            ("probe_failed_transient_flag", {
                "ok": False,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "attention_reason": "probe_failed",
                "transient": True,
                "detail": "temporary navigation failure",
            }),
            ("legacy_unexpected_html_load_failed", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "gate_blocked": True,
                "gate_kind": "unexpected_html",
                "gate_reason": "main_document_load_failed",
            }),
            ("legacy_unexpected_html_http_502", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "gate_blocked": True,
                "gate_kind": "unexpected_html",
                "gate_reason": "http_502",
            }),
        )
        for label, reply in cases:
            with self.subTest(case=label):
                tg = _FakeTg()
                bridge = _FakeBridge({"Synottip": reply})
                with PilotStore(":memory:", clock=lambda: NOW) as store:
                    self._seed_logged_in(store, "Synottip", NOW - 1000.0)
                    keeper = PilotSessionKeeper(store, bridge, telegram_notifier=tg, clock=lambda: NOW, sleep_fn=lambda _: None)
                    res = keeper.run_cycle(now_ts=NOW, force=False, bookmakers=("Synottip",))
                    self.assertEqual(res["Synottip"]["outcome"], "deferred_busy")
                    sess = store.get_session("Synottip")
                    self.assertTrue(sess.logged_in)
                    self.assertFalse(sess.manual_vnc_required)
                    self.assertEqual(sess.keepalive_status, "deferred_busy")
                    self.assertEqual(sess.checked_at, NOW - 1000.0)
                    self.assertEqual(tg.alerts, [])

    def test_genuine_unexpected_html_and_hard_gates_stay_fail_closed(self) -> None:
        cases = (
            ("unexpected_html_body", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "gate_blocked": True,
                "gate_kind": "unexpected_html",
                "gate_reason": "unexpected_body",
            }),
            ("captcha", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "gate_blocked": True,
                "gate_kind": "captcha",
            }),
            ("challenge_2fa", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "gate_blocked": True,
                "gate_kind": "challenge_2fa",
            }),
            ("http_401", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "gate_blocked": True,
                "gate_kind": "http_401_unauthorized",
            }),
            ("http_403", {
                "ok": True,
                "bookmaker": "TipsportSK",
                "status": "needs_attention",
                "logged_in": False,
                "gate_blocked": True,
                "gate_kind": "http_403_forbidden",
            }),
            ("http_407", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "gate_blocked": True,
                "gate_kind": "http_407_proxy_auth",
            }),
            ("http_429", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "gate_blocked": True,
                "gate_kind": "http_429_rate_limit",
            }),
            ("probe_failed_config_error", {
                "ok": False,
                "bookmaker": "Stake",
                "status": "needs_attention",
                "logged_in": False,
                "attention_reason": "probe_failed",
                "detail": "Proxy config unreadable",
            }),
            ("active_browser_lock_with_gate_blocked", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "attention_reason": "active_browser_lock",
                "gate_blocked": True,
            }),
            ("guest_with_main_doc_load_failed", {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "logged_out",
                "logged_in": False,
                "guest_detected": True,
                "gate_kind": "main_document_load_failed",
            }),
        )
        for label, reply in cases:
            bk = reply["bookmaker"]
            with self.subTest(case=label):
                self.assertEqual(PilotSessionKeeper._is_deferred(reply), (False, "", ""))
                tg = _FakeTg()
                bridge = _FakeBridge({bk: reply})
                with PilotStore(":memory:", clock=lambda: NOW) as store:
                    self._seed_logged_in(store, bk, NOW - 1000.0)
                    keeper = PilotSessionKeeper(store, bridge, telegram_notifier=tg, clock=lambda: NOW, sleep_fn=lambda _: None)
                    res = keeper.run_cycle(now_ts=NOW, force=False, bookmakers=(bk,))
                    self.assertEqual(res[bk]["outcome"], "manual_vnc_required")
                    sess = store.get_session(bk)
                    self.assertFalse(sess.logged_in)
                    self.assertTrue(sess.manual_vnc_required)
                    self.assertEqual(len(tg.alerts), 1)

    def test_startup_reconcile_one_shot_for_recoverable_reasons(self) -> None:
        for reason in ("active_browser_lock", "unexpected_html", "probe_failed", "main_document_load_failed"):
            with self.subTest(reason=reason):
                bridge = _FakeBridge()
                with PilotStore(":memory:", clock=lambda: NOW) as store:
                    store.update_session_state(
                        "Synottip",
                        {
                            "status": "needs_attention",
                            "logged_in": False,
                            "needs_attention": True,
                            "attention_reason": reason,
                            "last_checked_at": NOW - 1500.0,
                            "manual_vnc_required": True,
                            "detail": reason,
                        },
                        now_ts=NOW - 1500.0,
                    )
                    keeper = PilotSessionKeeper(store, bridge, clock=lambda: NOW, sleep_fn=lambda _: None)
                    res1 = keeper.run_cycle(now_ts=NOW, force=False, bookmakers=("Synottip",))
                    self.assertEqual(res1["Synottip"]["outcome"], "ok")
                    self.assertTrue(store.get_session("Synottip").logged_in)
                    self.assertFalse(store.get_session("Synottip").manual_vnc_required)
                    self.assertEqual(bridge.calls, [("check", "Synottip")])

        # When the 1-shot startup reconcile hits a transient load failure, it must NOT loop every tick.
        bridge_t = _FakeBridge({
            "Synottip": {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "needs_attention",
                "logged_in": False,
                "gate_blocked": True,
                "gate_kind": "main_document_load_failed",
                "attention_reason": "access_gate_blocked:main_document_load_failed",
            }
        })
        with PilotStore(":memory:", clock=lambda: NOW) as store:
            store.update_session_state(
                "Synottip",
                {
                    "status": "needs_attention",
                    "logged_in": False,
                    "needs_attention": True,
                    "attention_reason": "unexpected_html",
                    "last_checked_at": NOW - 1500.0,
                    "manual_vnc_required": True,
                    "detail": "unexpected_html",
                },
                now_ts=NOW - 1500.0,
            )
            keeper = PilotSessionKeeper(store, bridge_t, clock=lambda: NOW, sleep_fn=lambda _: None)
            r1 = keeper.run_cycle(now_ts=NOW, force=False, bookmakers=("Synottip",))
            self.assertEqual(r1["Synottip"]["outcome"], "deferred_busy")
            self.assertEqual(len(bridge_t.calls), 1)
            r2 = keeper.run_cycle(now_ts=NOW + 60.0, force=False, bookmakers=("Synottip",))
            self.assertEqual(r2, {})
            self.assertEqual(len(bridge_t.calls), 1)

    def test_startup_reconcile_never_runs_for_forbidden_reasons(self) -> None:
        for bm, reason, manual_vnc in (
            ("Synottip", "session_logged_out", True),
            ("Synottip", "captcha", True),
            ("Synottip", "2fa", True),
            ("Synottip", "challenge_2fa", True),
            ("TipsportSK", "http_403_forbidden", False),
            ("TipsportSK", "access_gate_blocked:http_403_forbidden", False),
            ("MonacoBetSK", "session_logged_out", False),
            ("Synottip", "http_401_unauthorized", True),
        ):
            with self.subTest(bookmaker=bm, reason=reason, manual_vnc=manual_vnc):
                bridge = _FakeBridge()
                with PilotStore(":memory:", clock=lambda: NOW) as store:
                    store.update_session_state(
                        bm,
                        {
                            "status": "needs_attention",
                            "logged_in": False,
                            "needs_attention": True,
                            "attention_reason": reason,
                            "last_checked_at": NOW - 1500.0,
                            "manual_vnc_required": manual_vnc,
                            "detail": reason,
                        },
                        now_ts=NOW - 1500.0,
                    )
                    keeper = PilotSessionKeeper(store, bridge, clock=lambda: NOW, sleep_fn=lambda _: None)
                    res = keeper.run_cycle(now_ts=NOW, force=False, bookmakers=(bm,))
                    self.assertEqual(res, {})
                    self.assertEqual(bridge.calls, [])
                    self.assertFalse(store.get_session(bm).logged_in)

    def test_guest_after_unexpected_html_stays_parked_for_the_operator(self) -> None:
        bridge = _FakeBridge({
            "Synottip": {
                "ok": True,
                "bookmaker": "Synottip",
                "status": "logged_out",
                "logged_in": False,
                "guest_detected": True,
            }
        })
        tg = _FakeTg()
        with PilotStore(":memory:", clock=lambda: NOW) as store:
            store.update_session_state(
                "Synottip",
                {
                    "status": "needs_attention",
                    "logged_in": False,
                    "needs_attention": True,
                    "attention_reason": "unexpected_html",
                    "last_checked_at": NOW - 1500.0,
                    "manual_vnc_required": True,
                    "detail": "unexpected_html",
                },
                now_ts=NOW - 1500.0,
            )
            keeper = PilotSessionKeeper(store, bridge, telegram_notifier=tg, clock=lambda: NOW, sleep_fn=lambda _: None)
            r1 = keeper.run_cycle(now_ts=NOW, force=False, bookmakers=("Synottip",))
            self.assertEqual(r1["Synottip"]["outcome"], "manual_vnc_required")
            sess = store.get_session("Synottip")
            self.assertFalse(sess.logged_in)
            self.assertTrue(sess.manual_vnc_required)
            self.assertEqual(sess.attention_reason, "unexpected_html")
            self.assertEqual(tg.alerts, [])
            # Strictly 1-shot per boot.
            r2 = keeper.run_cycle(now_ts=NOW + 60.0, force=False, bookmakers=("Synottip",))
            self.assertEqual(r2, {})
            self.assertEqual(len(bridge.calls), 1)


if __name__ == "__main__":
    unittest.main()
