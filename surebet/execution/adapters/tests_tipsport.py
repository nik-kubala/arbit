"""Synthetic authenticated UI; route interception plus offline context, never a real session."""
import tempfile
import unittest
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright

from ..audit import AuditRecorder, read_attempt
from .base import AdapterSubmitStatus, PilotLockError
from .driver import BrowserDriverError
from .tipsport import TipsportSKAdapter

URL = 'https://www.tipsport.sk/kurzy/zapas/futbal-a-b/123/co-sa-tipuje'
HTML = '''<!doctype html><meta charset=utf-8>
<header data-logged-in="true"><span data-atid="account-balance">50 EUR</span></header>
<div id="tp-cookie" style="position:fixed;inset:0;background:white;z-index:3">
<button type="button" onclick="this.parentElement.remove()">Odmietnuť všetko</button></div>
<button type=button data-id="789" data-event-id="456" data-atid="content||ODD||789||456||2.10||123"
 onclick="document.querySelector('aside').innerHTML=document.querySelector('template').innerHTML">Alpha<br>2.10</button>
<aside data-atid="ticket">Tiket je prázdny.</aside>
<template><div data-atid="oppRow||789||456||2.10||123">Alpha - Beta<br>Výsledok: Alpha<br>2.10</div>
<input data-atid="txtAmountPaid"><span data-atid="txtPossibleWin">10.50 EUR</span>
<button data-atid="btnSubmit" onclick="window.submitted=true">Podať</button></template>'''


class TipsportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(channel='chrome', args=['--disable-background-networking'])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        ctx = self.browser.new_context(offline=True, service_workers='block')
        self.addCleanup(ctx.close)
        self.html = HTML
        ctx.route('**/*', lambda r: r.fulfill(content_type='text/html; charset=utf-8', body=self.html)
                  if r.request.url == URL else r.abort())
        self.page = ctx.new_page()
        self.adapter = TipsportSKAdapter(self.page, action_timeout_s=.35, poll_interval_s=.01)

    def prepare(self, stake=5, **kwargs):
        return self.adapter.prepare_leg(URL, 'Výsledok', 'Alpha', stake, '2.00', selection_id='789',
                                        market_id='456', event_name='Alpha - Beta', **kwargs)

    def test_audited_halt_and_recheck(self):
        with tempfile.TemporaryDirectory() as tmp, AuditRecorder(
                audit_root=Path(tmp), bookmaker='TipsportSK', dry_run=True) as rec:
            prep = self.prepare(audit=rec)
            self.assertTrue(prep.ready, prep)
            self.assertEqual(self.page.locator('input').input_value(), '5')
            result = self.adapter.submit_leg(prep, audit=rec)
            self.assertEqual(result.status, AdapterSubmitStatus.DRY_RUN_HALT, result)
            self.assertIsNotNone(result.submit_xy)
            self.assertIn('dry_run_halt', [s['action'] for s in read_attempt(rec.attempt_dir).steps])
            with self.assertRaises(PilotLockError):
                self.adapter.submit_leg(prep, dry_run=False)
            self.page.locator('aside div').evaluate("e=>e.innerText='Alpha - Beta\\nVýsledok: Alpha\\n1.90'")
            self.assertEqual(self.adapter.submit_leg(prep).status, AdapterSubmitStatus.ABORTED)
            self.assertFalse(self.page.evaluate('!!window.submitted'))

    def test_negative(self):
        self.assertFalse(self.prepare(1.5).ready)
        for before, after in [('||123', '||999'), ('oppRow||789||456', 'oppRow||789||555'),
                              ('Alpha - Beta', 'Beta - Alpha'), ('2.10', '1.89'),
                              ('Odmietnuť všetko', 'Prijať'),
                              ('50 EUR', 'Prihlásiť'), ('Tiket je prázdny.', 'Iný tiket')]:
            with self.subTest(after=after):
                self.html = HTML.replace(before, after)
                self.assertFalse(self.prepare().ready)
                self.assertFalse(self.page.evaluate('!!window.submitted'))

    def test_unknown_overlay_intercepts_click(self):
        self.html = HTML.replace('tp-cookie', 'other')
        # R24 Playwright propagates its timeout; the shared hardened driver uses BrowserDriverError.
        with self.assertRaises((BrowserDriverError, PlaywrightTimeout)):
            self.prepare()
        self.assertTrue(self.page.locator('#other').is_visible())
        self.assertEqual(self.page.locator('aside').inner_text(), 'Tiket je prázdny.')
        self.assertFalse(self.page.evaluate('!!window.submitted'))

    def test_receipt_and_conditional_storno(self):
        self.page.set_content('<div data-atid="ticketReceipt" data-ticket-id="TS-12345" data-status="accepted" data-odds="2.10" data-stake-cents="500">Prijatý</div>')
        self.assertEqual(self.adapter._inspect_receipt_modal()['ticket_id'], 'TS-12345')
        self.assertFalse(self.adapter.cancel_leg_online('TS-12345').verified)
        with self.assertRaises(PilotLockError):
            self.adapter.cancel_leg_online('TS-12345', dry_run=False)
