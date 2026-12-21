"""Offline unit tests for R28 Track B browser-fastpath optimizations.

Covers:
- Shared interface contract with audit-fastpath (async_artifacts=True, minimal_prep_screenshots=True)
  verified statically and via mocks/stubs without calling unmerged APIs directly.
- Single atomic JS readiness predicate in phaseb-exec-broker (_settle_page_after_goto):
  0 query_all calls, 40ms polling, 0ms trailing sleep, MonacoBetSK bounded OOPIF metadata wait.
- Safe non-functional asset blocking via Network.setBlockedURLs and env opt-out.
- Adapter fixed-sleep tightening across fortuna, tipos, synottip, and monacobet while preserving
  total timeouts and fail-closed payout/safety semantics.
"""
from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from surebet.execution.adapters.base import BaseBrowserExecutionAdapter
from surebet.execution.adapters.driver import ActiveCdpPageDriver
from surebet.execution.adapters.fortuna import FortunaSKAdapter
from surebet.execution.adapters.monacobet import MonacoBetDryRunAdapter
from surebet.execution.adapters.nike import NikeSKAdapter
from surebet.execution.adapters.stake import StakeDryRunAdapter
from surebet.execution.adapters.synottip import SynottipDryRunAdapter
from surebet.execution.adapters.tipos import TiposDryRunAdapter
from surebet.execution.adapters.tipsport import TipsportDryRunAdapter

REPO_ROOT = Path(__file__).resolve().parents[3]
BROKER_PATH = REPO_ROOT / "deploy" / "phase-b" / "pilot-broker" / "phaseb-exec-broker"
ADAPTERS_DIR = REPO_ROOT / "surebet" / "execution" / "adapters"


def _load_broker_module(name: str = "_exec_broker_r28_test"):
    loader = importlib.machinery.SourceFileLoader(name, str(BROKER_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _StubEl:
    def __init__(self, *, text: str = "", visible: bool = True, enabled: bool = True, attrs=None, children=None) -> None:
        self._text = text
        self._visible = visible
        self._enabled = enabled
        self._attrs = dict(attrs or {})
        self._children = dict(children or {})
        self.clicks = 0

    def is_visible(self) -> bool:
        return self._visible

    def is_enabled(self) -> bool:
        return self._enabled

    def inner_text(self) -> str:
        return self._text

    def get_attribute(self, name: str):
        return self._attrs.get(name)

    def query_all(self, selector: str):
        return list(self._children.get(selector, ()))

    def scroll_into_view(self) -> None:
        return None

    def click(self) -> None:
        self.clicks += 1


class _FakeCdpEvalDriver:
    def __init__(self, verdicts, *, client=None) -> None:
        self._verdicts = list(verdicts)
        self.calls: list[str] = []
        self.query_all_calls = 0
        self._client = client

    def evaluate(self, js: str):
        self.calls.append(js)
        idx = min(len(self.calls) - 1, len(self._verdicts) - 1)
        val = self._verdicts[idx]
        if isinstance(val, Exception):
            raise val
        return val

    def query_all(self, _sel: str):
        self.query_all_calls += 1
        raise AssertionError("atomic settling predicate must not call query_all")


class _FakeClient:
    def __init__(self, targets_seq) -> None:
        self._targets_seq = list(targets_seq)
        self.calls = 0

    def send(self, method: str, params=None):
        del params
        assert method == "Target.getTargets"
        self.calls += 1
        idx = min(self.calls - 1, len(self._targets_seq) - 1)
        val = self._targets_seq[idx]
        if isinstance(val, Exception):
            raise val
        return {"targetInfos": list(val)}


class TestR28BrokerContractAndFastpath(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_broker_module()

    def test_warm_order_and_poll_interval_constants(self) -> None:
        self.assertEqual(self.mod.WARM_BOOKMAKER_ORDER, ("FortunaSK", "NikeSK", "Tipos"))
        self.assertEqual(self.mod.BROKER_ADAPTER_POLL_INTERVAL_S, 0.04)
        self.assertEqual(self.mod.SETTLING_POLL_INTERVAL_S, 0.04)
        self.assertEqual(self.mod.SETTLING_TIMEOUT_S, 7.0)
        self.assertLessEqual(self.mod.MONACOBET_OOPIF_SETTLE_CAP_S, 0.4)

    def test_broker_passes_shared_contract_kwargs_in_ast(self) -> None:
        tree = ast.parse(BROKER_PATH.read_text(encoding="utf-8"))
        start_attempt_calls = []
        adapter_ctors = {
            "FortunaSKAdapter",
            "NikeSKAdapter",
            "TiposDryRunAdapter",
            "SynottipDryRunAdapter",
            "TipsportDryRunAdapter",
            "StakeDryRunAdapter",
            "MonacoBetDryRunAdapter",
        }
        seen_ctors: dict[str, dict[str, object]] = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute) and node.func.attr == "start_attempt":
                kw = {k.arg: ast.unparse(k.value) for k in node.keywords if k.arg is not None}
                start_attempt_calls.append(kw)
            elif isinstance(node.func, ast.Name) and node.func.id in adapter_ctors:
                kw = {k.arg: ast.unparse(k.value) for k in node.keywords if k.arg is not None}
                seen_ctors[node.func.id] = kw

        self.assertEqual(len(start_attempt_calls), 1)
        self.assertEqual(start_attempt_calls[0].get("async_artifacts"), "True")
        self.assertEqual(set(seen_ctors.keys()), adapter_ctors)
        for name, kw in seen_ctors.items():
            with self.subTest(adapter=name):
                self.assertEqual(kw.get("minimal_prep_screenshots"), "True")
                self.assertEqual(kw.get("poll_interval_s"), "BROKER_ADAPTER_POLL_INTERVAL_S")

    def test_all_seven_adapters_forward_kwargs_to_base_init(self) -> None:
        for cls in (FortunaSKAdapter, NikeSKAdapter):
            self.assertIs(cls.__init__, BaseBrowserExecutionAdapter.__init__)

        for filename, cls_name in (
            ("tipos.py", "TiposDryRunAdapter"),
            ("synottip.py", "SynottipDryRunAdapter"),
            ("tipsport.py", "TipsportDryRunAdapter"),
            ("stake.py", "StakeDryRunAdapter"),
            ("monacobet.py", "MonacoBetDryRunAdapter"),
        ):
            with self.subTest(adapter=cls_name):
                tree = ast.parse((ADAPTERS_DIR / filename).read_text(encoding="utf-8"))
                cls_node = next(
                    n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name
                )
                init_node = next(
                    n for n in cls_node.body if isinstance(n, ast.FunctionDef) and n.name == "__init__"
                )
                self.assertIsNotNone(init_node.args.kwarg, f"{cls_name}.__init__ must accept **kwargs")
                kwarg_name = init_node.args.kwarg.arg
                forwarded = False
                for sub in ast.walk(init_node):
                    if (
                        isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "__init__"
                        and isinstance(sub.func.value, ast.Call)
                        and isinstance(sub.func.value.func, ast.Name)
                        and sub.func.value.func.id == "super"
                    ):
                        if any(k.arg is None and isinstance(k.value, ast.Name) and k.value.id == kwarg_name for k in sub.keywords):
                            forwarded = True
                self.assertTrue(forwarded, f"{cls_name}.__init__ must forward **{kwarg_name} to super().__init__")

    def test_broker_start_attempt_passes_async_artifacts_true(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            handler = self.mod.ExecBrokerHandler(audit_dir=td, lock_file="", browser_manager=MagicMock())
            handler._browsers.check_host_guard.return_value = (True, "", "")
            handler._browsers.active_bookmaker = None
            handler._browsers.has_unconfirmed_close = False
            handler._browsers.pause_background_warmup = MagicMock()
            fake_sess = MagicMock()
            fake_sess.attempt_dir = Path(td) / "a1"
            with patch.object(handler._audit_store, "start_attempt", return_value=fake_sess) as m_start:
                resp = handler.handle({"op": "start_attempt", "attempt_id": "20261219-190000_r28test1", "dry_run": True})
            self.assertTrue(resp["ok"], resp)
            self.assertEqual(m_start.call_count, 1)
            self.assertIs(m_start.call_args.kwargs.get("async_artifacts"), True)

    def test_settling_predicates_valid_js_and_selectors(self) -> None:
        expectations = {
            "FortunaSK": ("header#header svg.spinner", "div#user-box-view", "button.odds-button[data-id]", "button#login-btn"),
            "NikeSK": ('[data-atid=\\"infobox-username\\"]', 'a[data-atid=\\"n1-bet-box\\"]', 'button[data-atid=\\"header-login-button\\"]'),
            "Tipos": (".ticket-main-wrapper", ".event-detail-content"),
            "Synottip": (".ticket-main-wrapper", ".event-detail-content"),
            "TipsportSK": ("chyba", "button#loginBtn", "data-atid='odd'"),
            "Stake": ('[data-testid=\\"fixture-outcome\\"]', '[data-testid=\\"login-link\\"]'),
            "MonacoBetSK": ("iframe#dynamicIframe", "menu__toggle--player", '"auth"', '"guest"'),
        }
        node_bin = shutil.which("node")
        for bk, needles in expectations.items():
            js = self.mod._settling_ready_js(bk)
            with self.subTest(bookmaker=bk):
                for needle in needles:
                    self.assertIn(needle, js)
                if node_bin:
                    proc = subprocess.run(
                        [node_bin, "-e", f"new Function({js!r})"],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_settle_page_after_goto_polls_40ms_zero_trailing_sleep(self) -> None:
        sleeps: list[float] = []
        drv = _FakeCdpEvalDriver([RuntimeError("loading"), False, False, True])
        with patch.object(self.mod.time, "sleep", side_effect=sleeps.append):
            verdict = self.mod._settle_page_after_goto(drv, "FortunaSK")
        self.assertIs(verdict, True)
        self.assertEqual(drv.query_all_calls, 0)
        self.assertEqual(len(drv.calls), 4)
        self.assertEqual(sleeps, [0.04, 0.04, 0.04])

    def test_settle_page_after_goto_uses_cdp_send_without_evaluate_and_handles_exception_details(self) -> None:
        class _SendOnlyCdpDriver:
            def __init__(self, responses) -> None:
                self._responses = list(responses)
                self.sent: list[tuple[str, dict | None]] = []

            def _send(self, method: str, params=None):
                self.sent.append((method, params))
                idx = min(len(self.sent) - 1, len(self._responses) - 1)
                return self._responses[idx]

        # ActiveCdpPageDriver shape: _send("Runtime.evaluate", ...) and NO .evaluate() method.
        drv_ok = _SendOnlyCdpDriver([{"result": {"type": "boolean", "value": True}}])
        self.assertFalse(hasattr(drv_ok, "evaluate"))
        sleeps: list[float] = []
        with patch.object(self.mod.time, "sleep", side_effect=sleeps.append):
            verdict = self.mod._settle_page_after_goto(drv_ok, "FortunaSK")
        self.assertIs(verdict, True)
        self.assertEqual(sleeps, [])
        self.assertEqual(len(drv_ok.sent), 1)
        self.assertEqual(drv_ok.sent[0][0], "Runtime.evaluate")
        self.assertEqual(drv_ok.sent[0][1], {"expression": self.mod._settling_ready_js("FortunaSK"), "returnByValue": True})

        # exceptionDetails and non-Mapping responses must return False cleanly without crashing.
        drv_err = _SendOnlyCdpDriver([{"exceptionDetails": {"text": "ReferenceError"}, "result": {"value": True}}])
        self.assertIs(self.mod._eval_driver_js(drv_err, "1+1"), False)
        clock = [10.0]

        def fake_sleep(dt: float):
            sleeps.append(dt)
            clock[0] += dt

        sleeps.clear()
        with (
            patch.object(self.mod.time, "monotonic", side_effect=lambda: clock[0]),
            patch.object(self.mod.time, "sleep", side_effect=fake_sleep),
        ):
            self.assertIs(self.mod._settle_page_after_goto(drv_err, "FortunaSK", timeout_s=0.05), False)
        self.assertGreaterEqual(len(drv_err.sent), 2)

        drv_bad = _SendOnlyCdpDriver([None])
        self.assertIs(self.mod._eval_driver_js(drv_bad, "1+1"), False)
        drv_bad_result = _SendOnlyCdpDriver([{"result": "not-a-mapping"}])
        self.assertIs(self.mod._eval_driver_js(drv_bad_result, "1+1"), False)

    def test_settle_monacobet_guest_zero_wait_and_auth_bounded_oopif(self) -> None:
        sleeps: list[float] = []
        client = _FakeClient([])
        drv_guest = _FakeCdpEvalDriver(["guest"], client=client)
        with patch.object(self.mod.time, "sleep", side_effect=sleeps.append):
            verdict = self.mod._settle_page_after_goto(drv_guest, "MonacoBetSK")
        self.assertEqual(verdict, "guest")
        self.assertEqual(sleeps, [])
        self.assertEqual(client.calls, 0)

        # Auth with DualSoft iframe appearing on 2nd metadata check stops immediately.
        client_ready = _FakeClient([
            [{"type": "iframe", "url": "https://other.invalid/x"}],
            [{"type": "iframe", "url": "https://ibet-monaco.dualsoft.bet/offer/sk"}],
        ])
        sleeps.clear()
        drv_auth = _FakeCdpEvalDriver(["auth"], client=client_ready)
        with patch.object(self.mod.time, "sleep", side_effect=sleeps.append):
            verdict = self.mod._settle_page_after_goto(drv_auth, "MonacoBetSK")
        self.assertEqual(verdict, "auth")
        self.assertEqual(client_ready.calls, 2)
        self.assertEqual(sleeps, [0.04])

        # Auth with iframe never appearing is strictly capped at <= 0.4s (never 1.5s).
        client_missing = _FakeClient([[]])
        sleeps.clear()
        clock = [100.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(dt: float):
            sleeps.append(dt)
            clock[0] += dt

        drv_miss = _FakeCdpEvalDriver(["auth"], client=client_missing)
        with (
            patch.object(self.mod.time, "monotonic", side_effect=fake_monotonic),
            patch.object(self.mod.time, "sleep", side_effect=fake_sleep),
        ):
            self.mod._settle_page_after_goto(drv_miss, "MonacoBetSK")
        self.assertLessEqual(sum(sleeps), 0.44)
        self.assertLess(sum(sleeps), 1.5)

    def test_dualsoft_host_matching_strict(self) -> None:
        self.assertTrue(self.mod._has_dualsoft_oopif_target(_FakeClient([[{"type": "iframe", "url": "https://ibet-monaco.dualsoft.bet/offer"}]])))
        self.assertFalse(self.mod._has_dualsoft_oopif_target(_FakeClient([[{"type": "page", "url": "https://ibet-monaco.dualsoft.bet/offer"}]])))
        self.assertFalse(self.mod._has_dualsoft_oopif_target(_FakeClient([[{"type": "iframe", "url": "https://dualsoft.bet.evil.example/"}]])))

    def test_nonfunctional_asset_blocking_policy_and_opt_out(self) -> None:
        patterns = self.mod.NONFUNCTIONAL_BLOCKED_URL_PATTERNS
        for forbidden in ("fortuna", "nike", "etipos", "tipos", "synottip", "tipsport", "stake", "monacobet", "dualsoft", "cloudflare", "captcha", "turnstile", ".js", ".css", "wss"):
            for pat in patterns:
                self.assertNotIn(forbidden, pat.lower())

        sent: list[tuple[str, dict]] = []

        class _Drv:
            def _send(self, method: str, params=None):
                sent.append((method, params))

        self.assertTrue(self.mod._apply_nonfunctional_asset_blocks(_Drv(), env={}))
        self.assertEqual(sent, [("Network.setBlockedURLs", {"urls": list(patterns)})])

        sent.clear()
        self.assertFalse(self.mod._apply_nonfunctional_asset_blocks(_Drv(), env={"PHASEB_BLOCK_NONFUNCTIONAL_ASSETS": "0"}))
        self.assertEqual(sent, [])

        class _FailDrv:
            def _send(self, method: str, params=None):
                del method, params
                raise RuntimeError("unsupported")

        self.assertFalse(self.mod._apply_nonfunctional_asset_blocks(_FailDrv(), env={}))


class TestR28AdapterSleepTightening(unittest.TestCase):
    def test_fortuna_scroll_and_expand_poll_waits(self) -> None:
        drv = MagicMock()
        drv.query_all.return_value = []
        ad = object.__new__(FortunaSKAdapter)
        ad._driver = drv
        el = _StubEl()
        ad._scroll_element_center(el)
        drv.wait_ms.assert_called_once_with(40)

        drv.reset_mock()
        waits: list[int] = []
        drv.wait_ms.side_effect = waits.append
        hidden = _StubEl(visible=False)
        shown = _StubEl(visible=True, attrs={"data-id": "s1"})
        drv.query_all.side_effect = [[hidden], [hidden], [hidden], [shown]]
        with (
            patch.object(ad, "_expand_collapsed_market_card", return_value=True),
            patch.object(ad, "_native_pick_matches", return_value=True),
        ):
            _css, cands = ad._find_selection_candidates(market="1X2", selection="1", selection_id="s1")
        self.assertEqual(len(cands), 1)
        self.assertEqual(waits, [30, 30])

    def test_tipos_tab_scroll_poll_and_blur_payout_polling(self) -> None:
        src = (ADAPTERS_DIR / "tipos.py").read_text(encoding="utf-8")
        self.assertNotIn("wait_ms(80)", src)
        self.assertNotIn("wait_ms(100)", src)
        self.assertNotIn("wait_ms(250)", src)
        self.assertIn("for _ in range(50):", src)

        waits: list[int] = []
        drv = MagicMock(spec=ActiveCdpPageDriver)
        drv.wait_ms.side_effect = waits.append
        ad = object.__new__(TiposDryRunAdapter)
        ad._driver = drv
        stake_el = _StubEl()

        # Stale pre-blur payout (220) is ignored; updated post-blur payout (1540) returns in 1 poll (30ms).
        waits.clear()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch.object(ad, "_stake_field_matches", return_value=True),
            patch("surebet.execution.adapters.tipos._evaluate", side_effect=[True, True]),
            patch("surebet.execution.adapters.tipos._TiposPreparation._read_betslip_payout_cents", side_effect=[220, 220, 1540]),
        ):
            self.assertEqual(ad._read_betslip_payout_cents(), 1540)
        self.assertEqual(waits, [30])

        # Static unchanged payout after blur returns after bounded 240ms wait.
        waits.clear()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch.object(ad, "_stake_field_matches", return_value=True),
            patch("surebet.execution.adapters.tipos._evaluate", side_effect=[True, True]),
            patch("surebet.execution.adapters.tipos._TiposPreparation._read_betslip_payout_cents", return_value=1250),
        ):
            self.assertEqual(ad._read_betslip_payout_cents(), 1250)
        self.assertEqual(sum(waits), 240)
        self.assertTrue(all(w <= 30 for w in waits))

        # Delayed payout returns on first non-None poll (2 x 30ms = 60ms).
        waits.clear()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch.object(ad, "_stake_field_matches", return_value=True),
            patch("surebet.execution.adapters.tipos._evaluate", side_effect=[True, True]),
            patch("surebet.execution.adapters.tipos._TiposPreparation._read_betslip_payout_cents", side_effect=[None, None, None, 1250]),
        ):
            self.assertEqual(ad._read_betslip_payout_cents(), 1250)
        self.assertEqual(waits, [30, 30])

        # Unfocused stake input returns immediately with zero wait.
        waits.clear()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch.object(ad, "_stake_field_matches", return_value=True),
            patch("surebet.execution.adapters.tipos._evaluate", return_value=False),
            patch("surebet.execution.adapters.tipos._TiposPreparation._read_betslip_payout_cents", return_value=1250),
        ):
            self.assertEqual(ad._read_betslip_payout_cents(), 1250)
        self.assertEqual(waits, [])

        # Persistently absent payout caps at exactly 400ms and fails closed (None).
        waits.clear()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch.object(ad, "_stake_field_matches", return_value=True),
            patch("surebet.execution.adapters.tipos._evaluate", side_effect=[True, True]),
            patch("surebet.execution.adapters.tipos._TiposPreparation._read_betslip_payout_cents", return_value=None),
        ):
            self.assertIsNone(ad._read_betslip_payout_cents())
        self.assertEqual(sum(waits), 400)
        self.assertTrue(all(w <= 30 for w in waits))

    def test_synottip_blur_payout_polling_and_cap(self) -> None:
        waits: list[int] = []
        drv = MagicMock(spec=ActiveCdpPageDriver)
        drv.wait_ms.side_effect = waits.append
        ad = object.__new__(SynottipDryRunAdapter)
        ad._driver = drv
        stake_el = _StubEl()

        # Stale pre-blur payout (220) is ignored; updated post-blur payout (1540) returns in 1 poll (30ms).
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch.object(ad, "_stake_field_matches", return_value=True),
            patch("surebet.execution.adapters.synottip._evaluate", return_value=True),
            patch.object(ad, "_read_betslip_payout_once", side_effect=[220, 220, 1540]),
        ):
            self.assertEqual(ad._read_betslip_payout_cents(), 1540)
        self.assertEqual(waits, [30])

        # Static unchanged payout after blur returns after bounded 240ms wait.
        waits.clear()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch.object(ad, "_stake_field_matches", return_value=True),
            patch("surebet.execution.adapters.synottip._evaluate", return_value=True),
            patch.object(ad, "_read_betslip_payout_once", return_value=975),
        ):
            self.assertEqual(ad._read_betslip_payout_cents(), 975)
        self.assertEqual(sum(waits), 240)
        self.assertTrue(all(w <= 30 for w in waits))

        waits.clear()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch.object(ad, "_stake_field_matches", return_value=True),
            patch("surebet.execution.adapters.synottip._evaluate", return_value=True),
            patch.object(ad, "_read_betslip_payout_once", side_effect=[None, None, 975]),
        ):
            self.assertEqual(ad._read_betslip_payout_cents(), 975)
        self.assertEqual(waits, [30])

        waits.clear()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch.object(ad, "_stake_field_matches", return_value=True),
            patch("surebet.execution.adapters.synottip._evaluate", return_value=True),
            patch.object(ad, "_read_betslip_payout_once", return_value=None),
        ):
            self.assertIsNone(ad._read_betslip_payout_cents())
        self.assertEqual(sum(waits), 400)
        self.assertTrue(all(w <= 30 for w in waits))

    def test_monacobet_hydration_blur_and_clear_polling(self) -> None:
        src = (ADAPTERS_DIR / "monacobet.py").read_text(encoding="utf-8")
        self.assertNotIn("wait_ms(250)", src)
        self.assertNotIn("wait_ms(400)", src)

        waits: list[int] = []
        drv = MagicMock()
        drv.wait_ms.side_effect = waits.append
        ad = object.__new__(MonacoBetDryRunAdapter)
        ad._driver = drv
        ad._composite = MagicMock()
        class Frame:
            url = "https://offer.invalid/"
            def query_all(self, selector):
                return [_StubEl()] if selector == "ds-ticket .ticket-wrapper" else []

        frame = Frame()
        ad._composite.health_reader._driver = frame
        ad._composite.bound_frame = None
        ad._composite.read_frame.side_effect = [None, None, frame]
        with patch.object(ad, "_top_account_snapshot", return_value=[]):
            ok, _bal, _cur, _sel = ad._read_logged_in_and_balance()
        self.assertTrue(ok)
        self.assertEqual(waits, [40, 40])

        # Stale pre-blur payout (220) is ignored; updated post-blur payout (1540) returns in 1 poll (40ms).
        waits.clear()
        stake_el = _StubEl()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch("surebet.execution.adapters.monacobet._evaluate", return_value=True),
            patch.object(ad, "_read_betslip_payout_once", side_effect=[220, 220, 1540]),
        ):
            self.assertEqual(ad._read_betslip_payout_cents(), 1540)
        self.assertEqual(waits, [40])

        # Static unchanged payout after blur returns after bounded 240ms wait.
        waits.clear()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch("surebet.execution.adapters.monacobet._evaluate", return_value=True),
            patch.object(ad, "_read_betslip_payout_once", return_value=1400),
        ):
            self.assertEqual(ad._read_betslip_payout_cents(), 1400)
        self.assertEqual(sum(waits), 240)
        self.assertTrue(all(w <= 40 for w in waits))

        waits.clear()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch("surebet.execution.adapters.monacobet._evaluate", return_value=True),
            patch.object(ad, "_read_betslip_payout_once", side_effect=[None, None, 1400]),
        ):
            self.assertEqual(ad._read_betslip_payout_cents(), 1400)
        self.assertEqual(waits, [40])

        waits.clear()
        with (
            patch.object(ad, "_locate_stake_input", return_value=("input", stake_el, None)),
            patch("surebet.execution.adapters.monacobet._evaluate", return_value=True),
            patch.object(ad, "_read_betslip_payout_once", return_value=None),
        ):
            self.assertIsNone(ad._read_betslip_payout_cents())
        self.assertEqual(sum(waits), 400)
        self.assertTrue(all(w <= 40 for w in waits))

        waits.clear()
        close_btn = _StubEl(visible=True)
        drv.query_all.return_value = [close_btn]
        with (
            patch.object(ad, "_is_betslip_clean_empty", side_effect=[(False, "nonempty"), (False, "nonempty"), (True, "ok")]),
            patch.object(ad, "_on_event", return_value=True),
        ):
            ad._composite.oopif.side_effect = None
            ad._composite.oopif.return_value = frame
            self.assertTrue(ad.clear_betslip())
        self.assertEqual(close_btn.clicks, 1)
        # Immediate post-click read still nonempty; one delayed read confirms clear.
        self.assertEqual(waits, [60])


if __name__ == "__main__":
    unittest.main()
