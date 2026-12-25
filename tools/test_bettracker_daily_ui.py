"""Daily + prospective policy UI checks for BetTracker (no real money).

Serves the static inspector page with a tiny fake /api/bettracker/v2 backend
in the browser (route fulfilment) so the test stays hermetic: unlocking,
daily card numbers, same-direction unknown warning, locked wipe and the
Classic link are asserted without touching a real store.
"""
import json
import unittest
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "surebet/inspector/static/bettracker.js").read_text()
CSS = (ROOT / "surebet/inspector/static/bettracker.css").read_text()
HTML = (ROOT / "surebet/inspector/static/bettracker.html").read_text()

OVERVIEW = {
    "control": 1, "last_seq": 3, "as_of_us": 1765795200000000, "stopped": False,
    "backup_verified": True, "restore_pending": False, "alerts": [], "accounts": [],
    "totals_by_currency": [{"currency": "EUR", "scale": 2, "cash": 0, "held": 0,
                            "open_cost": 0, "available": 0, "capital": 0}],
}
DAILY = {
    "timezone": "Europe/Bratislava", "date": "2026-12-15",
    "from_us": 1765753200000000, "to_us": 1765839600000000,
    "as_of_us": 1765795200000000, "as_of_seq": 3,
    "backup_verified": True, "stopped": False,
    "policy": {"leg_limit": 15, "daily_limit": 4, "daily_cap": 0, "start": "08:00",
               "end": "22:00", "spacing": 0, "two_only": True, "stake": 25},
    "placed_vs_limit": {"count": 1, "limit": 4, "remaining": 3, "exceeded": False},
    "expected_roi_pct": "4.52", "expected_n": 1,
    "totals_by_currency": [{
        "currency": "EUR", "scale": 2, "pnl_minor": 1250, "settled_cost_minor": 5000,
        "roi_pct": "25.00", "turnover_minor": 5000, "net_turnover": 5000,
        "avg_stake_minor": 2500, "accepted": 2, "rejected": 1,
        "rejected_volume_minor": 1000, "unknown_count": 0, "unknown_volume_minor": 0,
        "failed_count": 1, "cancelled_count": 0, "cancelled_cost_minor": 0,
        "refunds_count": 0, "voids_count": 0, "cashouts_count": 0, "credits_count": 1,
        "fees_minor": 0, "open_count": 1, "open_stake_minor": 1000,
        "active_exposure_minor": 2500}],
    "accounts": [], "same_direction_unknown_count": 2,
}
KEY = "a" * 64


def chromium_exe(pw):
    import os
    import shutil
    for c in (os.environ.get("CHROME_FOR_TESTING"), pw.chromium.executable_path,
              "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
              shutil.which("google-chrome"), shutil.which("chromium")):
        if c and Path(c).is_file():
            return c
    raise RuntimeError("No Chromium found")


class DailyUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch(
            executable_path=chromium_exe(cls._pw), headless=True,
            args=["--no-first-run", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()

    def _page(self, ctx):
        page = ctx.new_page()
        page.set_default_timeout(7000)
        calls = []

        def route(r):
            url, method = r.request.url, r.request.method
            if url.endswith("/operator/bettracker/bettracker.js"):
                return r.fulfill(status=200, content_type="text/javascript", body=JS)
            if url.endswith("/operator/bettracker/bettracker.css"):
                return r.fulfill(status=200, content_type="text/css", body=CSS)
            if "/api/bettracker/v2/" in url:
                calls.append((method, url))
                path = url.split("/api/bettracker/v2/")[-1].split("?")[0]
                auth = r.request.headers.get("authorization", "")
                if auth != f"Bearer {KEY}":
                    return r.fulfill(status=403, content_type="application/json",
                                     body='{"error":"forbidden"}')
                if path == "overview":
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps(OVERVIEW))
                if path == "daily":
                    return r.fulfill(status=200, content_type="application/json", body=json.dumps(DAILY))
                if path == "command" and method == "GET":
                    return r.fulfill(status=404, content_type="application/json", body='{"error":"not_found"}')
                return r.fulfill(status=404, content_type="application/json", body='{"error":"not_found"}')
            if "/operator/bettracker/" in url:
                return r.fulfill(status=200, content_type="text/html", body=HTML)
            return r.abort()

        ctx.route("**/*", route)
        return page, calls

    def test_daily_card_and_lock_wipe(self):
        with self._browser.new_context(viewport={"width": 1280, "height": 900}) as ctx:
            page, calls = self._page(ctx)
            page.goto("http://127.0.0.1:8790/operator/bettracker/")
            page.locator("#key-input").fill(KEY)
            page.locator("#unlock-form button").click()
            expect(page.locator("#appshell")).to_be_visible()
            expect(page.locator(".daily-card")).to_contain_text("Dnes — 2026-12-15")
            expect(page.locator(".daily-card")).to_contain_text("12,50")
            expect(page.locator(".daily-card")).to_contain_text("1/4")
            expect(page.locator(".daily-card")).to_contain_text("25,00")
            expect(page.locator(".daily-card")).to_contain_text("4.52 %")
            # same-direction unknown warning (neutral wording: no claim that unknown counts as exposure)
            expect(page.locator(".daily-card")).to_contain_text("smer neznámy")
            expect(page.locator(".daily-card")).to_contain_text("2×")
            expect(page.locator(".daily-card")).to_contain_text("25,00")  # active_exposure = open+held, not open_stake 10,00
            # Classic link to policy settings
            link = page.locator('.daily-card a[href="/classic#/arb"]')
            expect(link).to_have_count(1)
            expect(link).to_contain_text("Nastavenia limitu v Classicu")
            self.assertTrue(any("/daily" in u for _, u in calls))
            # lock wipes daily numbers from DOM and state
            page.locator("#lock-btn").click()
            expect(page.locator("#lockscreen")).to_be_visible()
            expect(page.locator("#appshell")).to_be_hidden()
            self.assertNotIn("12,50", page.content())
            self.assertNotIn("1/4", page.content())
            gone = page.evaluate("""() => {
                const el = document.querySelector('#view');
                return !!el && el.innerHTML === '';
            }""")
            self.assertTrue(gone)




if __name__ == "__main__":
    unittest.main(verbosity=2)
