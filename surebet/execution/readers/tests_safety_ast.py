"""Static AST, JS-string, and CDP zero-click safety audit tests for ``surebet.execution.readers``.

Verifies BOTH:
1. Every non-test Python module in ``surebet/execution/readers/`` (plus
   ``deploy/phase-b/readonly-pilot/bin/phaseb-ro-probe`` if Python) passes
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
    FORBIDDEN_CALL_ATTRS,
    FORBIDDEN_STRING_PATTERNS,
    SafetyAuditReport,
    audit_readonly_package,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
READERS_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = READERS_DIR / "fixtures"
PILOT_PROBE_BIN = REPO_ROOT / "deploy" / "phase-b" / "readonly-pilot" / "bin" / "phaseb-ro-probe"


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

    def test_readers_package_passes_zero_violations(self) -> None:
        extra: tuple[Path, ...] = (PILOT_PROBE_BIN,) if _is_python_script(PILOT_PROBE_BIN) else ()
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
        for attr in ("click", "submit", "fill", "dispatch_event", "submit_leg", "cancel_ticket", "evaluate"):
            self.assertIn(attr, FORBIDDEN_CALL_ATTRS)
        for pat in (
            ".click(",
            ".submit(",
            ".requestSubmit(",
            "dispatchEvent(",
            "--no-sandbox",
            "--disable-setuid-sandbox",
            "--disable-web-security",
        ):
            self.assertIn(pat, FORBIDDEN_STRING_PATTERNS)


class TestStaticSafetyAuditNegativeMutations(unittest.TestCase):
    """Prove the AST + string auditor catches EVERY unsafe mutation pattern."""

    def _audit_snippet(self, source: str, filename: str = "unsafe_reader.py") -> SafetyAuditReport:
        with tempfile.TemporaryDirectory(prefix="phaseb_ast_neg_") as tmp_dir:
            target = Path(tmp_dir) / filename
            target.write_text(source, encoding="utf-8")
            return audit_readonly_package(package_dir=Path(tmp_dir))

    def test_clean_readonly_reader_passes_positive_control(self) -> None:
        clean_src = (
            "def read_slip(page, cdp):\n"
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
            "    return title, url, txt, vis, val, doc, frames, shot\n"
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


if __name__ == "__main__":
    unittest.main()
