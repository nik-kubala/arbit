"""R32b unit tests: Chrome-autofill auto-relogin for all 6 SK bookmakers, TipsportSK direct isolation, and BindReadOnlyPaths."""
from __future__ import annotations

import importlib.machinery
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from surebet.execution.adapters import relogin
from surebet.execution.pilot_contracts import (
    AUTO_RELOGIN_BOOKMAKERS,
    AUTO_RELOGIN_BOOKMAKERS_SET,
    PILOT_BOOKMAKERS,
    PilotValidationError,
    validate_auto_relogin_bookmaker,
)
from surebet.execution.pilot_session_keeper import PilotSessionKeeper
from surebet.execution.pilot_store import PilotStore


def _load_script(name: str, rel_path: str):
    path = REPO_ROOT / rel_path
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


RELOGIN_CLI = _load_script("r32b_session_relogin_cli", "deploy/phase-b/pilot-broker/phaseb-session-relogin")
BROKER_MOD = _load_script("r32b_pilot_broker_mod", "deploy/phase-b/pilot-broker/phaseb-pilot-broker")


class TestAutoReloginContractsAndAll6(unittest.TestCase):
    def test_contracts_keep_live_pair_strict_and_allow_6_sk_relogin(self) -> None:
        self.assertEqual(PILOT_BOOKMAKERS, ("FortunaSK", "NikeSK"))
        self.assertEqual(
            AUTO_RELOGIN_BOOKMAKERS,
            ("FortunaSK", "NikeSK", "Tipos", "TipsportSK", "Synottip", "MonacoBetSK"),
        )
        for bm in AUTO_RELOGIN_BOOKMAKERS:
            self.assertEqual(validate_auto_relogin_bookmaker(bm), bm)
        for bad in ("Stake", "Bet365", "", None):
            with self.assertRaises(PilotValidationError):
                validate_auto_relogin_bookmaker(bad)

    def test_monaco_stop_precedes_navigation_even_with_recognizable_account_dom(self) -> None:
        bm = "MonacoBetSK"
        drv = Mock(spec=["goto", "url", "query_all", "eval_json_readonly", "_send"])
        drv.url = relogin.DEFAULT_BOOKMAKER_SESSION_URLS[bm]
        drv.goto.side_effect = AssertionError("unexpected navigation")
        with self.assertRaisesRegex(RuntimeError, "access_stop"):
            relogin.run_autofill_relogin(drv, bm)
        drv.goto.assert_not_called()
        drv.query_all.assert_not_called()
        drv.eval_json_readonly.assert_not_called()
        drv._send.assert_not_called()

        # Preserve provider-specific recognition on a static snapshot only.
        drv.eval_json_readonly.return_value = {"gateKind": None, "gateReason": "ok"}
        account = 'a.shf-button[data-test-role="menu__toggle menu__toggle--player"] .monacobet-icon--user'
        for selector, expected in ((relogin.MONACOBET_VISIBLE_GUEST_SELECTORS[0], False), (account, True)):
            with self.subTest(logged_in=expected):
                drv.query_all.side_effect = lambda sel: [Mock(is_visible=lambda: True)] if sel == selector else []
                snap = relogin.inspect_session_dom(drv, bm, {"status": 200, "url": drv.url})
                self.assertIs(snap["logged_in"], expected)
                self.assertIs(snap["guest_detected"], not expected)
        drv.goto.assert_not_called()
        drv._send.assert_not_called()

    def test_all6_relogin_happy_path_and_fail_closed_guards(self) -> None:
        self.assertIn("tipsport.sk | chyba", relogin.SITE_ERROR_TITLE_MARKERS)
        self.assertEqual(set(relogin._LOGIN_FORM_SPECS.keys()), AUTO_RELOGIN_BOOKMAKERS_SET)
        for bm in ("FortunaSK", "NikeSK", "TipsportSK"):
            self.assertEqual(relogin._LOGIN_FORM_SPECS[bm]["allowedMethods"], ["get", "post"])
        for bm in ("Tipos", "Synottip", "MonacoBetSK"):
            self.assertEqual(relogin._LOGIN_FORM_SPECS[bm]["allowedMethods"], ["post"])
        self.assertIn("login-dialog-sign-in", relogin._LOGIN_FORM_SPECS["FortunaSK"]["submitSel"])
        self.assertTrue(relogin._LOGIN_FORM_SPECS["FortunaSK"]["allowImplicitSubmit"])
        self.assertIn("el.matches(submitSel)", relogin._GUARDED_TARGET_JS)
        self.assertIn("['post', 'get'].includes", relogin._LOGIN_FORM_JS)

        # Exercise the full simulated flow on permitted accounts. Monaco is STOP even for a fake driver.
        for bm in ("Tipos", "Synottip", "FortunaSK", "TipsportSK"):
            with self.subTest(bookmaker=bm):
                url = relogin.DEFAULT_BOOKMAKER_SESSION_URLS[bm]
                drv = Mock(spec=["goto", "url", "query_all", "eval_json_readonly", "wait_ms", "_send", "_client"])
                drv.url = url
                drv.goto.return_value = {"status": 200, "url": url}
                drv._client = Mock()
                # Track pre-submit vs post-submit session state.
                submitted = {"done": False}
                guest_sel = {
                    "Tipos": relogin.TIPOS_VISIBLE_GUEST_SELECTORS[0],
                    "Synottip": relogin.SYNOTTIP_VISIBLE_GUEST_SELECTORS[0],
                    "FortunaSK": relogin.FORTUNA_VISIBLE_GUEST_SELECTORS[0],
                    "TipsportSK": relogin.TIPSPORT_VISIBLE_GUEST_SELECTORS[0],
                }[bm]

                def qall(sel, _bm=bm, _gs=guest_sel, _sub=submitted):
                    if sel == 'input[type="password"]':
                        return [] if _sub["done"] else [Mock(is_visible=Mock(return_value=True))]
                    if not _sub["done"]:
                        return [Mock(is_visible=Mock(return_value=True))] if sel == _gs else []
                    # Authenticated state per bookmaker
                    if _bm == "Tipos":
                        if 'a.header__btn--secondary[href="#"]' in sel:
                            return [Mock(is_visible=Mock(return_value=True), inner_text=Mock(return_value="Môj účet"))]
                        if ".user-information__logged-in-time" in sel:
                            return [Mock(is_visible=Mock(return_value=True), inner_text=Mock(return_value="Doba prihlásenia: 0 h 5 m"))]
                    elif _bm == "Synottip":
                        if sel in ('a[data-test-role="menu__toggle menu__toggle--player"]', 'a[data-test-role="header--deposit"]'):
                            return [Mock(is_visible=Mock(return_value=True))]
                    elif _bm == "FortunaSK":
                        if sel == "button#my-account-button":
                            return [Mock(is_visible=Mock(return_value=True))]
                    elif _bm == "TipsportSK":
                        if sel in ('div[class*="ClientMenu-styled__Avatar"]', 'a[href="/moj-ucet/vlozit-peniaze"]'):
                            return [Mock(is_visible=Mock(return_value=True))]
                    return []

                drv.query_all.side_effect = qall

                def eval_ro(expr):
                    if "_BOOLEAN_AUTOFILL_CHECK_PARAM_JS" in expr or "userFilled" in expr:
                        return {"hasForm": True, "userFilled": True, "passFilled": True, "passAutofillPseudo": True}
                    if "hasError" in expr:
                        return {"hasError": False}
                    return {"gateKind": None, "gateReason": "ok"}

                drv.eval_json_readonly.side_effect = eval_ro

                def send(method, params=None):
                    if method == "Network.disable":
                        return {}
                    if method == "Runtime.evaluate":
                        return {"result": {"type": "function", "objectId": "obj-1"}}
                    if method == "Runtime.callFunctionOn":
                        return {"result": {"value": {"x": 20, "y": 30}}}
                    if method == "Input.dispatchMouseEvent" and params and params.get("type") == "mouseReleased":
                        submitted["done"] = True
                    return {}

                drv._send.side_effect = send
                res = relogin.run_autofill_relogin(drv, bm, autofill_wait_sec=0.5, post_submit_wait_sec=1.2)
                self.assertTrue(res["logged_in"], res)
                self.assertEqual(res["submit_clicks"], 1)
                self.assertEqual(res["auto_relogin_status"], "ok")
                self.assertTrue(drv._client.drain_events.called)

                # Fail closed on ÚRHH blocking modal & empty autofill
                submitted["done"] = False
                drv.eval_json_readonly.side_effect = lambda _e: {
                    "gateKind": "urhh_blocking_modal", "gateReason": "urhh:povinná prestávka"
                }
                drv._send.reset_mock()
                res_urhh = relogin.run_autofill_relogin(drv, bm, autofill_wait_sec=0.5, post_submit_wait_sec=1.0)
                self.assertTrue(res_urhh["manual_vnc_required"])
                self.assertEqual(res_urhh["attention_reason"], "urhh_blocking_modal")
                self.assertEqual(res_urhh["submit_clicks"], 0)

                # Fail closed on network disable failure
                drv.eval_json_readonly.side_effect = eval_ro
                drv._send.side_effect = lambda m, p=None: (_ for _ in ()).throw(RuntimeError("boom")) if m == "Network.disable" else {}
                res_net = relogin.run_autofill_relogin(drv, bm, autofill_wait_sec=0.5, post_submit_wait_sec=1.0)
                self.assertTrue(res_net["manual_vnc_required"])
                self.assertEqual(res_net["attention_reason"], "network_disable_failed")
                self.assertEqual(res_net["submit_clicks"], 0)

                # Stake always rejected
                with self.assertRaises(ValueError):
                    relogin.run_autofill_relogin(drv, "Stake")


class TestReloginCliAndBrokerAll6(unittest.TestCase):
    def test_cli_allows_6_sk_and_isolates_tipsport_direct_mode(self) -> None:
        self.assertEqual(RELOGIN_CLI.ALLOWED_BOOKMAKERS, AUTO_RELOGIN_BOOKMAKERS_SET)
        self.assertEqual(RELOGIN_CLI.DIRECT_EGRESS_ALLOWED_BOOKMAKERS, frozenset({"TipsportSK"}))
        with self.assertRaises(SystemExit):
            RELOGIN_CLI._build_parser().parse_args(["--action", "relogin", "--bookmaker", "Stake"])

    def test_broker_checks_account_stop_and_binds_release_root(self) -> None:
        self.assertEqual(BROKER_MOD.AUTO_RELOGIN_BOOKMAKERS, AUTO_RELOGIN_BOOKMAKERS_SET)
        captured = []

        def fake_run(cmd, **_kw):
            captured.append(cmd)
            return Mock(returncode=0, stdout='{"ok": true, "logged_in": true}', stderr="")

        handler = BROKER_MOD.SessionBrokerHandler(
            helper_path="/usr/bin/true",
            relogin_helper_path="/usr/bin/true",
            run_fn=fake_run,
            use_systemd_run_for_probe=True,
            release_root="/opt/surebet-phase-b/releases/r32b-1221-1100-abcdef123456",
            exec_broker_socket="",
            cpu_psi_path="/nonexistent",
            meminfo_path="/nonexistent",
        )
        with patch.object(BROKER_MOD.shutil, "which", return_value="/usr/bin/systemd-run"):
            res_stake = handler.handle({"action": "relogin", "bookmaker": "Stake"})
            self.assertEqual(res_stake["http_status"], 400)
            self.assertEqual(res_stake["error"], "invalid_bookmaker")
            stopped = handler.handle({"action": "relogin", "bookmaker": "MonacoBetSK"})
            self.assertEqual((stopped["http_status"], stopped["error"]), (409, "access_stop"))
            self.assertEqual(captured, [])
            for bm in ("Tipos", "TipsportSK", "Synottip", "FortunaSK"):
                res_ok = handler.handle({"action": "relogin", "bookmaker": bm})
                self.assertTrue(res_ok["ok"], res_ok)
        self.assertEqual(len(captured), 4)
        for cmd in captured:
            self.assertIn(
                "BindReadOnlyPaths=/opt/surebet-phase-b/releases/r32b-1221-1100-abcdef123456:/opt/surebet-phase-b/current",
                cmd,
            )

        # Path traversal or arbitrary directory rejected fail-closed!
        for bad_rr in (
            "/tmp/evil",
            "/opt/surebet-phase-b/releases/../evil",
            "/opt/surebet-phase-b/releases/foo:bar",
        ):
            bad_h = BROKER_MOD.SessionBrokerHandler(
                helper_path="/usr/bin/true",
                relogin_helper_path="/usr/bin/true",
                run_fn=fake_run,
                use_systemd_run_for_probe=True,
                release_root=bad_rr,
                exec_broker_socket="",
            )
            with patch.object(BROKER_MOD.shutil, "which", return_value="/usr/bin/systemd-run"):
                with self.assertRaises(RuntimeError):
                    bad_h._wrap_systemd_run_transient(
                        unit_prefix="surebet-phase-b-sess-relogin",
                        bookmaker="NikeSK",
                        inner=["/usr/bin/true"],
                        runtime_max=30,
                    )

    def test_keeper_relogins_expired_new_sk_book_but_never_stake(self) -> None:
        with tempfile.TemporaryDirectory(prefix="r32b_keeper_") as td:
            now = [1797000000.0]
            store = PilotStore(Path(td) / "pilot.sqlite3", env={"PHASE_B_LIVE_EXECUTION": "0"}, clock=lambda: now[0])
            store.update_config({"auto_keepalive_enabled": True, "auto_relogin_enabled": True}, now_ts=now[0])
            for bm in ("Tipos", "Stake"):
                store.update_session_state(
                    bm,
                    {"status": "logged_in", "logged_in": True, "last_checked_at": now[0] - 1000},
                    now_ts=now[0] - 1000,
                )

            calls = []

            class _Bridge:
                def check(self, bm):
                    return {
                        "ok": True, "bookmaker": bm, "status": "logged_out",
                        "logged_in": False, "guest_detected": True, "needs_attention": False,
                    }

                def relogin(self, bm):
                    calls.append(bm)
                    return {
                        "ok": True, "bookmaker": bm, "status": "logged_in",
                        "logged_in": True, "relogin_attempted": True, "checked_at": now[0],
                    }

            keeper = PilotSessionKeeper(store, _Bridge(), clock=lambda: now[0])
            out = keeper.run_cycle(force=True, bookmakers=("Tipos", "Stake"))
            self.assertEqual(calls, ["Tipos"])
            self.assertEqual(out["Tipos"]["outcome"], "relogin_ok")
            self.assertTrue(out["Tipos"]["logged_in"])
            self.assertEqual(out["Stake"]["outcome"], "manual_vnc_required")
            self.assertFalse(out["Stake"]["relogin_attempted"])
            store.close()


class TestPostSubmitTransientHydrationR32d(unittest.TestCase):
    def _make_relogin_driver(self) -> Mock:
        url = relogin.DEFAULT_BOOKMAKER_SESSION_URLS["NikeSK"]
        drv = Mock(spec=["goto", "url", "query_all", "eval_json_readonly", "wait_ms", "_send", "_client"])
        drv.url = url
        drv.goto.return_value = {"status": 200, "url": url}
        drv._client = Mock()
        drv.query_all.side_effect = lambda sel: (
            [Mock(is_visible=Mock(return_value=True))] if sel == 'input[type="password"]' else []
        )
        drv.eval_json_readonly.side_effect = lambda expr: (
            {"hasForm": True, "userFilled": True, "passFilled": True, "passAutofillPseudo": True}
            if "userFilled" in expr
            else ({"hasError": False} if "hasError" in expr else {"gateKind": None, "gateReason": "ok"})
        )
        drv._send.side_effect = lambda method, _p=None: (
            {"result": {"type": "function", "objectId": "obj-1"}}
            if method == "Runtime.evaluate"
            else ({"result": {"value": {"x": 20, "y": 30}}} if method == "Runtime.callFunctionOn" else {})
        )
        return drv

    def test_transient_ambiguous_header_then_logged_in_succeeds(self) -> None:
        drv = self._make_relogin_driver()
        transient = {
            "status": "needs_attention", "logged_in": False, "needs_attention": True,
            "attention_reason": "ambiguous_header", "gate_blocked": False, "gate_kind": "none",
        }
        authed = {
            "status": "logged_in", "logged_in": True, "needs_attention": False,
            "attention_reason": None, "gate_blocked": False, "gate_kind": "none",
            "checked_at": 1.0, "observed_at": 1.0, "balance_minor": None,
            "balance_eur": None, "balance_display": None,
        }
        seq = [
            {"status": "logged_out", "logged_in": False, "needs_attention": False, "attention_reason": None, "gate_blocked": False, "gate_kind": "none"},
            transient,
            transient,
            authed,
            authed,
        ]
        with patch.object(relogin, "wait_for_header_hydration"), \
             patch.object(relogin, "detect_blocking_gate", return_value=(None, "ok")), \
             patch.object(relogin, "check_autofill_booleans", return_value=relogin.AutofillState(True, True, True, True)), \
             patch.object(relogin, "_guarded_click", return_value=None), \
             patch.object(relogin, "_has_visible_login_error", return_value=False), \
             patch.object(relogin, "inspect_session_dom", side_effect=seq) as mock_inspect:
            res = relogin.run_autofill_relogin(drv, "NikeSK", autofill_wait_sec=0.5, post_submit_wait_sec=2.0)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["logged_in"])
        self.assertFalse(res["manual_vnc_required"])
        self.assertEqual(res["submit_clicks"], 1)
        self.assertEqual(mock_inspect.call_count, 5)

    def test_persistent_ambiguous_header_past_deadline_fails_closed(self) -> None:
        drv = self._make_relogin_driver()
        transient = {
            "status": "needs_attention", "logged_in": False, "needs_attention": True,
            "attention_reason": "ambiguous_header", "gate_blocked": False, "gate_kind": "none",
        }
        clock = [0.0]

        def fake_wait(_ms):
            clock[0] += 0.4

        drv.wait_ms.side_effect = fake_wait
        seq = [
            {"status": "logged_out", "logged_in": False, "needs_attention": False, "attention_reason": None, "gate_blocked": False, "gate_kind": "none"},
            transient,
            transient,
            transient,
            transient,
        ]
        with patch.object(relogin, "wait_for_header_hydration"), \
             patch.object(relogin, "detect_blocking_gate", return_value=(None, "ok")), \
             patch.object(relogin, "check_autofill_booleans", return_value=relogin.AutofillState(True, True, True, True)), \
             patch.object(relogin, "_guarded_click", return_value=None), \
             patch.object(relogin, "_has_visible_login_error", return_value=False), \
             patch.object(relogin.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(relogin, "inspect_session_dom", side_effect=seq):
            res = relogin.run_autofill_relogin(drv, "NikeSK", autofill_wait_sec=0.5, post_submit_wait_sec=1.0)
        self.assertTrue(res["manual_vnc_required"])
        self.assertEqual(res["auto_relogin_reason"], "ambiguous_header")
        self.assertEqual(res["submit_clicks"], 1)

    def test_blocking_gate_after_submit_aborts_immediately(self) -> None:
        drv = self._make_relogin_driver()
        seq = [
            {"status": "logged_out", "logged_in": False, "needs_attention": False, "attention_reason": None, "gate_blocked": False, "gate_kind": "none"},
            {"status": "needs_attention", "logged_in": False, "needs_attention": True, "attention_reason": "two_factor_challenge", "gate_blocked": True, "gate_kind": "two_factor"},
        ]
        with patch.object(relogin, "wait_for_header_hydration"), \
             patch.object(relogin, "detect_blocking_gate", return_value=(None, "ok")), \
             patch.object(relogin, "check_autofill_booleans", return_value=relogin.AutofillState(True, True, True, True)), \
             patch.object(relogin, "_guarded_click", return_value=None), \
             patch.object(relogin, "_has_visible_login_error", return_value=False), \
             patch.object(relogin, "inspect_session_dom", side_effect=seq) as mock_inspect:
            res = relogin.run_autofill_relogin(drv, "NikeSK", autofill_wait_sec=0.5, post_submit_wait_sec=5.0)
        self.assertTrue(res["manual_vnc_required"])
        self.assertEqual(res["auto_relogin_reason"], "two_factor_challenge")
        self.assertEqual(res["submit_clicks"], 1)
        # 1 pre-submit + strictly 1 post-submit check (zero extra polling!).
        self.assertEqual(mock_inspect.call_count, 2)


if __name__ == "__main__":
    unittest.main()
