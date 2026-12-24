"""Static AST, JS-string, and CDP zero-click safety audit tests for ``surebet.execution.readers``.

Verifies BOTH:
1. Every non-test Python module in ``surebet/execution/readers/`` (plus
   every Python executable in ``deploy/phase-b/readonly-pilot/bin/``, including
   ``phaseb-ro-probe`` and ``vnc-login-profile``) passes
   ``audit_readonly_package()`` with ZERO violations.
2. Synthetic negative mutation tests in an isolated ``TemporaryDirectory``
   prove that ``audit_readonly_package()`` catches every forbidden Playwright
   write/click/fill/submit/eval call, adapter submit/cancel call, mutating HTTP
   call, forbidden JS/Chrome flag string (including ``--no-sandbox``), and
   forbidden CDP write/input/eval method.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from surebet.execution.readers.safety_audit import (
    FORBIDDEN_BARE_CALLS,
    FORBIDDEN_CALL_ATTRS,
    FORBIDDEN_STRING_PATTERNS,
    SafetyAuditReport,
    audit_readonly_package,
    audit_readonly_shell_scripts,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
READERS_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = READERS_DIR / "fixtures"
PILOT_BIN_DIR = REPO_ROOT / "deploy" / "phase-b" / "readonly-pilot" / "bin"
PILOT_PROBE_BIN = PILOT_BIN_DIR / "phaseb-ro-probe"
PILOT_VNC_LOGIN_BIN = PILOT_BIN_DIR / "vnc-login-profile"


def _is_python_script(path: Path) -> bool:
    if not path.is_file():
        return False
    if path.suffix == ".py":
        return True
    try:
        first_line = path.read_text(encoding="utf-8", errors="replace").splitlines()[0]
    except (OSError, IndexError):
        return False
    return "python" in first_line.lower()


class TestStaticSafetyAuditPackage(unittest.TestCase):
    """Verify the real ``surebet/execution/readers`` package passes with 0 violations."""

    def test_supervised_adapter_boundary(self):
        from surebet.execution.pilot_contracts import LIVE_CAPABILITIES
        from surebet.execution.live_policy import valid_pair
        self.assertEqual({k for k, v in LIVE_CAPABILITIES.items() if v.live_adapter_unlocked},
                         {'FortunaSK','NikeSK','Tipos','TipsportSK','MonacoBetSK','Synottip'})
        for book in LIVE_CAPABILITIES:
            self.assertFalse(valid_pair(('Synottip',book), 'LIVE'))
            self.assertFalse(valid_pair((book,'Stake'), 'LIVE'))

    def test_readers_package_passes_zero_violations(self) -> None:
        extra: tuple[Path, ...] = (
            tuple(sorted(p for p in PILOT_BIN_DIR.iterdir() if _is_python_script(p)))
            if PILOT_BIN_DIR.is_dir()
            else ()
        )
        report = audit_readonly_package(package_dir=READERS_DIR, extra_paths=extra)
        self.assertIsInstance(report, SafetyAuditReport)
        self.assertTrue(
            report.passed,
            f"Expected 0 safety audit violations, got: {report.violations!r}",
        )
        self.assertEqual(len(report.violations), 0)
        audited_names = {Path(p).name for p in report.files_audited}
        for required_module in (
            "models.py",
            "waf.py",
            "selectors.py",
            "base.py",
            "bookmakers.py",
            "registry.py",
            "safety_audit.py",
            "cdp.py",
            "cli.py",
            "phaseb-ro-probe",
            "vnc-login-profile",
        ):
            self.assertIn(
                required_module,
                audited_names,
                f"Expected {required_module} to be audited; audited={sorted(audited_names)}",
            )

    def test_fixtures_package_also_passes_zero_violations(self) -> None:
        report = audit_readonly_package(package_dir=FIXTURES_DIR)
        self.assertTrue(
            report.passed,
            f"Fixtures modules must stay free of forbidden calls/patterns; got: {report.violations!r}",
        )
        self.assertEqual(len(report.violations), 0)
        self.assertGreaterEqual(len(report.files_audited), 4)

    def test_forbidden_constants_cover_core_hazards(self) -> None:
        for attr in (
            "click",
            "submit",
            "fill",
            "dispatch_event",
            "submit_leg",
            "cancel_ticket",
            "evaluate",
            "down",
            "up",
            "move",
            "wheel",
            "insert_text",
            "keyboard",
            "mouse",
            "touchscreen",
            "eval",
            "exec",
            "compile",
            "__import__",
            "methodcaller",
            "attrgetter",
            "setattr",
            "delattr",
        ):
            self.assertIn(attr, FORBIDDEN_CALL_ATTRS)
        for bare in (
            "submit_leg",
            "cancel_ticket",
            "eval",
            "exec",
            "compile",
            "__import__",
            "methodcaller",
            "attrgetter",
            "setattr",
            "delattr",
        ):
            self.assertIn(bare, FORBIDDEN_BARE_CALLS)
        for pat in (
            ".click(",
            ".submit(",
            ".requestSubmit(",
            "dispatchEvent(",
            "javascript:",
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-web-security",
        ):
            self.assertIn(pat, FORBIDDEN_STRING_PATTERNS)

    def test_pilot_shell_scripts_pass_zero_violations(self) -> None:
        """Audit deploy/phase-b/readonly-pilot/bin/*.sh via audit_readonly_shell_scripts."""
        shell_paths = sorted(PILOT_BIN_DIR.glob("*.sh"))
        self.assertGreaterEqual(len(shell_paths), 3, f"Expected pilot .sh scripts in {PILOT_BIN_DIR}")
        report = audit_readonly_shell_scripts(shell_paths)
        self.assertIsInstance(report, SafetyAuditReport)
        self.assertTrue(
            report.passed,
            f"Expected 0 shell script safety violations in {PILOT_BIN_DIR}, got: {report.violations!r}",
        )
        self.assertEqual(len(report.violations), 0)


class TestStaticSafetyAuditNegativeMutations(unittest.TestCase):
    """Prove the AST + string auditor catches EVERY unsafe mutation pattern."""

    def _audit_snippet(self, source: str, filename: str = "unsafe_reader.py") -> SafetyAuditReport:
        with tempfile.TemporaryDirectory(prefix="phaseb_ast_neg_") as tmp_dir:
            target = Path(tmp_dir) / filename
            target.write_text(source, encoding="utf-8")
            return audit_readonly_package(package_dir=Path(tmp_dir))

    def test_clean_readonly_reader_passes_positive_control(self) -> None:
        clean_src = (
            "import os\n"
            "import re\n"
            "PAT = re.compile(r'^[0-9]+$')\n"
            "def read_slip(page, cdp):\n"
            "    flags = getattr(os, 'O_NOFOLLOW', 0)\n"
            "    title = page.title()\n"
            "    url = page.url\n"
            "    loc = page.locator('[data-test=\"betslip-leg\"]')\n"
            "    n = loc.count()\n"
            "    txt = loc.first.inner_text() if n else ''\n"
            "    vis = loc.first.is_visible() if n else False\n"
            "    val = page.locator('input[data-test=\"betslip-payin-input\"]').input_value()\n"
            "    doc = cdp.send('DOM.getDocument', {'depth': -1})\n"
            "    frames = cdp.send('Page.getFrameTree')\n"
            "    shot = cdp.send('Page.captureScreenshot', {'format': 'png'})\n"
            "    return flags, PAT, title, url, txt, vis, val, doc, frames, shot\n"
        )
        report = self._audit_snippet(clean_src, filename="clean_reader.py")
        self.assertTrue(report.passed, f"Clean read-only snippet failed audit: {report.violations!r}")
        self.assertEqual(len(report.violations), 0)

    def test_catches_playwright_click_and_pointer_actions(self) -> None:
        cases = {
            "page_click": "def bad(page):\n    page.click('[data-test=\"betslip-submit\"]')\n",
            "locator_dblclick": "def bad(loc):\n    loc.dblclick()\n",
            "locator_tap": "def bad(loc):\n    loc.tap()\n",
            "locator_drag_to": "def bad(loc, other):\n    loc.drag_to(other)\n",
        }
        for name, src in cases.items():
            with self.subTest(case=name):
                report = self._audit_snippet(src)
                self.assertFalse(report.passed, f"Auditor failed to catch {name}")
                self.assertGreater(len(report.violations), 0)

    def test_catches_playwright_input_and_form_mutations(self) -> None:
        cases = {
            "page_fill": "def bad(page):\n    page.fill('input[data-test=\"betslip-payin-input\"]', '10')\n",
            "locator_type": "def bad(loc):\n    loc.type('10')\n",
            "locator_press": "def bad(loc):\n    loc.press('Enter')\n",
            "locator_press_sequentially": "def bad(loc):\n    loc.press_sequentially('10')\n",
            "locator_check": "def bad(loc):\n    loc.check()\n",
            "locator_uncheck": "def bad(loc):\n    loc.uncheck()\n",
            "locator_select_option": "def bad(loc):\n    loc.select_option('1')\n",
            "locator_set_input_files": "def bad(loc):\n    loc.set_input_files('/tmp/a.txt')\n",
            "locator_submit": "def bad(loc):\n    loc.submit()\n",
            "form_request_submit": "def bad(form):\n    form.request_submit()\n",
            "page_dispatch_event": "def bad(page):\n    page.dispatch_event('button', 'click')\n",
        }
        for name, src in cases.items():
            with self.subTest(case=name):
                report = self._audit_snippet(src)
                self.assertFalse(report.passed, f"Auditor failed to catch {name}")
                self.assertGreater(len(report.violations), 0)

    def test_catches_js_eval_and_script_injection(self) -> None:
        cases = {
            "evaluate_btn_click": 'def bad(page):\n    page.evaluate("btn.click()")\n',
            "evaluate_plain": 'def bad(page):\n    page.evaluate("1 + 1")\n',
            "evaluate_all": 'def bad(loc):\n    loc.evaluate_all("els => els.length")\n',
            "evaluate_handle": 'def bad(page):\n    page.evaluate_handle("window")\n',
            "add_init_script": 'def bad(ctx):\n    ctx.add_init_script("window.x = 1")\n',
            "add_script_tag": 'def bad(page):\n    page.add_script_tag(content="1")\n',
        }
        for name, src in cases.items():
            with self.subTest(case=name):
                report = self._audit_snippet(src)
                self.assertFalse(report.passed, f"Auditor failed to catch {name}")
                self.assertGreater(len(report.violations), 0)

    def test_catches_adapter_submit_and_cancel_and_http_mutations(self) -> None:
        cases = {
            "submit_leg": "def bad(adapter, req):\n    return adapter.submit_leg(req)\n",
            "cancel_ticket": "def bad(adapter, req):\n    return adapter.cancel_ticket(req)\n",
            "http_post": "def bad(http, url):\n    return http.post(url, data={'stake': 10})\n",
            "http_put": "def bad(http, url):\n    return http.put(url)\n",
            "http_patch": "def bad(http, url):\n    return http.patch(url)\n",
            "http_delete": "def bad(http, url):\n    return http.delete(url)\n",
        }
        for name, src in cases.items():
            with self.subTest(case=name):
                report = self._audit_snippet(src)
                self.assertFalse(report.passed, f"Auditor failed to catch {name}")
                self.assertGreater(len(report.violations), 0)

    def test_catches_forbidden_js_strings_and_no_sandbox_flag(self) -> None:
        cases = {
            "js_click_str": 'SNIPPET = "document.querySelector(\'#go\').click()"\n',
            "js_submit_str": 'SNIPPET = "document.forms[0].submit()"\n',
            "js_request_submit_str": 'SNIPPET = "form.requestSubmit()"\n',
            "js_dispatch_event_str": 'SNIPPET = "btn.dispatchEvent(new MouseEvent(\'click\'))"\n',
            "chrome_no_sandbox": 'CHROME_ARGS = ["--headless", "--no-sandbox"]\n',
            "chrome_disable_setuid_sandbox": 'CHROME_ARGS = ["--headless", "--disable-setuid-sandbox"]\n',
            "chrome_disable_web_security": 'CHROME_ARGS = ["--headless", "--disable-web-security"]\n',
        }
        for name, src in cases.items():
            with self.subTest(case=name):
                report = self._audit_snippet(src)
                self.assertFalse(report.passed, f"Auditor failed to catch {name}")
                self.assertGreater(len(report.violations), 0)

    def test_catches_forbidden_cdp_mutation_input_and_eval_methods(self) -> None:
        cdp_cases = {
            "cdp_dispatch_mouse": 'def bad(cdp):\n    cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed"})\n',
            "cdp_dispatch_key": 'def bad(cdp):\n    cdp.send("Input.dispatchKeyEvent", {"type": "keyDown"})\n',
            "cdp_insert_text": 'def bad(cdp):\n    cdp.send("Input.insertText", {"text": "10"})\n',
            "cdp_runtime_eval": 'def bad(cdp):\n    cdp.send("Runtime.evaluate", {"expression": "1+1"})\n',
            "cdp_runtime_call": 'def bad(cdp):\n    cdp.send("Runtime.callFunctionOn", {"functionDeclaration": "f"})\n',
            "cdp_dom_set_attr": 'def bad(cdp):\n    cdp.send("DOM.setAttributeValue", {"nodeId": 1, "name": "v", "value": "10"})\n',
            "cdp_dom_focus": 'def bad(cdp):\n    cdp.send("DOM.focus", {"nodeId": 1})\n',
            "cdp_dom_remove": 'def bad(cdp):\n    cdp.send("DOM.removeNode", {"nodeId": 1})\n',
            "cdp_add_script_new_doc": (
                'def bad(cdp):\n'
                '    cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": "1"})\n'
            ),
        }
        for name, src in cdp_cases.items():
            with self.subTest(case=name):
                report = self._audit_snippet(src)
                self.assertFalse(report.passed, f"Auditor failed to catch CDP write method {name}")
                self.assertGreater(len(report.violations), 0)

    def test_catches_playwright_mouse_keyboard_touchscreen_mutators(self) -> None:
        cases = {
            "mouse_down": "def bad(page):\n    page.mouse.down()\n",
            "mouse_up": "def bad(page):\n    page.mouse.up()\n",
            "mouse_move": "def bad(page):\n    page.mouse.move(10, 20)\n",
            "mouse_wheel": "def bad(page):\n    page.mouse.wheel(0, 120)\n",
            "bare_mouse_down": "def bad(m):\n    m.down()\n",
            "bare_mouse_up": "def bad(m):\n    m.up()\n",
            "bare_mouse_move": "def bad(m):\n    m.move(5, 5)\n",
            "bare_mouse_wheel": "def bad(m):\n    m.wheel(0, 50)\n",
            "keyboard_insert_text": "def bad(page):\n    page.keyboard.insert_text('10')\n",
            "bare_insert_text": "def bad(kb):\n    kb.insert_text('10')\n",
            "touchscreen_access": "def bad(page):\n    return page.touchscreen\n",
            "mouse_attr_access": "def bad(page):\n    return page.mouse\n",
            "keyboard_attr_access": "def bad(page):\n    return page.keyboard\n",
        }
        for name, src in cases.items():
            with self.subTest(case=name):
                report = self._audit_snippet(src)
                self.assertFalse(report.passed, f"Auditor failed to catch {name}")
                self.assertGreater(len(report.violations), 0)

    def test_catches_dynamic_execution_dispatch_and_nonliteral_getattr(self) -> None:
        cases = {
            "bare_eval": 'def bad():\n    return eval("1 + 1")\n',
            "bare_exec": 'def bad():\n    exec("x = 1")\n',
            "bare_compile": 'def bad():\n    return compile("x = 1", "<str>", "exec")\n',
            "builtins_compile": 'import builtins\ndef bad():\n    return builtins.compile("x=1", "s", "exec")\n',
            "aliased_re_compile": 'import builtins as re\ndef bad():\n    return re.compile("x=1", "s", "exec")\n',
            "bare_import": 'def bad():\n    return __import__("os")\n',
            "methodcaller_bare": 'from operator import methodcaller\ndef bad(page):\n    return methodcaller("click")(page)\n',
            "operator_methodcaller": 'import operator\ndef bad(page):\n    return operator.methodcaller("click")(page)\n',
            "operator_attrgetter": 'import operator\ndef bad(page):\n    return operator.attrgetter("click")(page)\n',
            "bare_setattr": 'def bad(obj):\n    setattr(obj, "x", 1)\n',
            "bare_delattr": 'def bad(obj):\n    delattr(obj, "x")\n',
            "nonliteral_getattr_var": 'def bad(page, fn):\n    return getattr(page, fn)()\n',
            "nonliteral_getattr_concat": 'def bad(page):\n    return getattr(page, "cli" + "ck")()\n',
            "builtins_nonliteral_getattr": 'import builtins\ndef bad(page, fn):\n    return builtins.getattr(page, fn)()\n',
            "literal_forbidden_getattr": 'def bad(page):\n    return getattr(page, "click")()\n',
            "literal_forbidden_getattr_mouse": 'def bad(page):\n    return getattr(page, "mouse")\n',
        }
        for name, src in cases.items():
            with self.subTest(case=name):
                report = self._audit_snippet(src)
                self.assertFalse(report.passed, f"Auditor failed to catch {name}")
                self.assertGreater(len(report.violations), 0)

    def test_catches_javascript_uri_and_string_concat_or_fstring_obfuscation(self) -> None:
        cases = {
            "literal_javascript_uri": 'URL = "javascript:alert(1)"\n',
            "mixed_case_javascript_uri": 'URL = "JavaScript:document.forms[0].submit()"\n',
            "concat_javascript_uri": 'URL = "java" + "script:alert(1)"\n',
            "concat_javascript_with_var": 'def bad(payload):\n    return "java" + ("script:" + payload)\n',
            "concat_dot_click": 'JS = ".cli" + "ck()"\n',
            "concat_cdp_mouse": 'CMD = "Input." + "dispatchMouseEvent"\n',
            "concat_cdp_eval": 'CMD = "Runtime." + "evaluate"\n',
            "concat_no_sandbox": 'FLAG = "--no-" + "sandbox"\n',
            "fstring_javascript": 'URL = f"java{\'script:\'}alert(1)"\n',
            "fstring_dot_click": 'JS = f"btn.cli{\'ck(\'})"\n',
            "fstring_cdp_mouse": 'CMD = f"{\'Input.\'}{\'dispatchMouseEvent\'}"\n',
        }
        for name, src in cases.items():
            with self.subTest(case=name):
                report = self._audit_snippet(src)
                self.assertFalse(report.passed, f"Auditor failed to catch obfuscated pattern {name}")
                self.assertGreater(len(report.violations), 0)

    def test_shell_script_auditor_accepts_clean_and_catches_dirty_scripts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="phaseb_shell_audit_") as tmp_dir:
            tmp = Path(tmp_dir)
            clean_sh = tmp / "clean.sh"
            clean_sh.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "cookie='deadbeef'\n"
                "printf 'add :99 MIT-MAGIC-COOKIE-1 %s\\n' \"$cookie\" | xauth -q -f \"$auth_tmp\" source - # safe stdin\n"
                "exec /usr/bin/Xvfb :99 -nolisten tcp -auth \"$auth_tmp\"\n",
                encoding="utf-8",
            )
            clean_report = audit_readonly_shell_scripts([clean_sh])
            self.assertTrue(
                clean_report.passed,
                f"Clean shell script failed audit: {clean_report.violations!r}",
            )
            self.assertEqual(len(clean_report.violations), 0)

            dirty_cases = {
                "xauth_cli_add_var": (
                    "#!/usr/bin/env bash\n"
                    "xauth -q -f \"$auth_tmp\" add \":${DISPLAY_NUM}\" MIT-MAGIC-COOKIE-1 \"$cookie\"\n"
                ),
                "xauth_cli_add_subshell": (
                    "#!/usr/bin/env bash\n"
                    "xauth -q -f \"$auth_tmp\" add :99 MIT-MAGIC-COOKIE-1 \"$(od -An -N16 -tx1 /dev/urandom | tr -d ' \\n')\"\n"
                ),
                "xauth_cli_add_multiline": (
                    "#!/usr/bin/env bash\n"
                    "xauth -q -f \"$auth_tmp\" \\\n"
                    "  add :99 . \"$cookie\"\n"
                ),
                "no_sandbox": "#!/usr/bin/env bash\n/usr/bin/chromium --no-sandbox https://example.com\n",
                "disable_setuid_sandbox": "#!/usr/bin/env bash\n/usr/bin/chromium --disable-setuid-sandbox\n",
                "disable_web_security": "#!/usr/bin/env bash\n/usr/bin/chromium --disable-web-security\n",
                "javascript_uri": "#!/usr/bin/env bash\n/usr/bin/chromium 'javascript:alert(1)'\n",
            }
            for name, content in dirty_cases.items():
                with self.subTest(shell_case=name):
                    dirty_sh = tmp / f"{name}.sh"
                    dirty_sh.write_text(content, encoding="utf-8")
                    rep = audit_readonly_shell_scripts([dirty_sh])
                    self.assertFalse(rep.passed, f"Shell auditor failed to catch {name}")
                    self.assertGreater(len(rep.violations), 0)


if __name__ == "__main__":
    unittest.main()
