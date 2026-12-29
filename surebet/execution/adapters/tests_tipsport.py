"""Synthetic authenticated UI; route interception plus offline context, never a real session."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from ..audit import AuditRecorder, read_attempt
from ..adapter import CancelTicketRequest
from .base import AdapterPrepareStatus, AdapterSubmitStatus, PilotLockError, StornoStatus
from .tipsport import TipsportSKAdapter
from .tests_r33_tt import ARGS, OfflineCase, SPORT_HTML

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
        # Shared hardened driver pre-checks the hit target, so an unknown overlay aborts
        # prepare instead of letting Playwright press it: no selection click, no stake
        # write, no submit, and the obstruction is recorded as audit evidence.
        with tempfile.TemporaryDirectory() as tmp, AuditRecorder(
                audit_root=Path(tmp), bookmaker='TipsportSK', dry_run=True) as rec:
            prep = self.prepare(audit=rec)
            self.assertFalse(prep.ready, prep.reason)
            self.assertEqual(prep.status, AdapterPrepareStatus.SELECTION_NOT_FOUND, prep.reason)
            self.assertIn('hit_target_blocked', prep.reason)
            self.assertTrue(self.page.locator('#other').is_visible())
            self.assertEqual(self.page.locator('aside').inner_text(), 'Tiket je prázdny.')
            self.assertEqual(self.page.locator('input').count(), 0, 'no stake field may be prepared')
            self.assertFalse(self.page.evaluate('!!window.submitted'))
            bundle = read_attempt(rec.attempt_dir)
            blocked = [s for s in bundle.steps if s['outcome'] == 'hit_target_blocked']
            self.assertTrue(blocked, [s['action'] for s in bundle.steps])
            step = blocked[-1]
            self.assertEqual(step['action'], 'click_selection')
            meta = step['meta']
            self.assertEqual(meta['hit_target'], 'blocked')
            self.assertEqual(meta['hit_reason'], 'occluded')
            self.assertEqual(meta['occluder']['tag'], 'div')
            self.assertEqual(meta['hit_target_selector'], '[data-id="789"][data-event-id="456"]')
            self.assertIsInstance(meta['cx'], int)
            self.assertIsInstance(meta['cy'], int)

    def test_obscured_known_button(self):
        self.html += '<div style="position:fixed;inset:0;z-index:10"></div>'
        self.assertFalse(self.prepare().ready)
        self.assertTrue(self.page.locator('#tp-cookie').is_visible())
        self.assertEqual(self.page.locator('aside').inner_text(), 'Tiket je prázdny.')

    def test_wrong_url_audited_before_navigation(self):
        with tempfile.TemporaryDirectory() as tmp, AuditRecorder(
                audit_root=Path(tmp), bookmaker='TipsportSK', dry_run=True) as rec:
            for url in (None, 'https://example.invalid/kurzy/zapas/a/123', 'https://www.tipsport.sk/'):
                result = self.adapter.prepare_leg(url, 'Výsledok', 'Alpha', 5, '2.00', audit=rec)
                self.assertEqual(result.status, AdapterPrepareStatus.NAVIGATION_ERROR)
                self.assertIsNotNone(result.audit_step_seq)
            self.assertEqual(self.page.url, 'about:blank')
            self.assertEqual([s['outcome'] for s in read_attempt(rec.attempt_dir).steps], ['unsafe_url'] * 3)

    def test_receipt_requires_one_visible_ticket_id(self):
        receipt = '<div data-atid="ticketReceipt" data-ticket-id="TS-12345" data-status="accepted" data-odds="2.10" data-stake-cents="500">Prijatý</div>'
        hidden = receipt.replace('<div ', '<div hidden ')
        for html in (hidden, receipt.replace('TS-12345', '   ')):
            self.page.set_content(html)
            self.assertIsNone(self.adapter._inspect_receipt_modal())
        self.page.set_content(receipt + receipt)
        ambiguous = self.adapter._inspect_receipt_modal()
        self.assertIsNone(ambiguous["ticket_id"])
        self.assertEqual(ambiguous["raw_status"], "multiple_receipts")
        self.page.set_content(hidden + receipt)
        self.assertEqual(self.adapter._inspect_receipt_modal()['ticket_id'], 'TS-12345')

    def test_wrapped_storno_keeps_the_conditional_ticket_deadline(self):
        from ..pilot_contracts import KwargPilotAdapterWrapper, PilotCancelStatus

        self.page.set_content('''<header data-logged-in="true">Účet</header>
            <div data-atid="openTicketRow" data-ticket-id="TS-12345" data-stake-cents="500"
                 data-storno-activated="true">
            <button data-atid="btnStorno" onclick="window.cancelled=true">Storno</button>
            <span data-atid="stornoCountdown">00:12</span></div>''')
        req = CancelTicketRequest('exec', 'intent', 'cmd', 'TipsportSK', 'TS-12345', 500, 100, 145,
                                  event_start_at=200, ticket_storno_deadline_at=157)
        # The conditional 30 s minimum is not an upper bound on this active ticket.
        for now, expected in ((145, PilotCancelStatus.DRY_RUN_STOPPED), (157, PilotCancelStatus.REJECTED)):
            with self.subTest(now=now):
                adapter = TipsportSKAdapter(self.page, clock=lambda: now)
                wrapped = KwargPilotAdapterWrapper(adapter, bookmaker='TipsportSK', clock=lambda: now)
                result = wrapped.cancel_leg_online(req, dry_run=True)
                self.assertEqual(result.status, expected)
                if now == 157:
                    self.assertEqual(result.reason, 'storno_window_expired')
        for now, limit in ((145, 145), (157, 180)):
            result = self.adapter.cancel_leg_online(req, now_ts=now, ticket_storno_deadline_at=limit)
            self.assertEqual(result.reason, 'storno_window_expired')
        invalid = self.adapter.cancel_leg_online(req, ticket_storno_deadline_at=float('nan'))
        self.assertEqual(invalid.status, StornoStatus.STORNO_FAILED)
        with self.assertRaises(PilotLockError):
            self.adapter.cancel_leg_online(req, dry_run=False, ticket_storno_deadline_at=180)
        self.assertFalse(self.page.evaluate('!!window.cancelled'))

    def test_conditional_storno(self):
        header = '<header data-logged-in="true"><span data-atid="account-balance">50 EUR</span></header>'
        row = '''<div data-atid="openTicketRow" data-ticket-id="TS-12345" data-stake-cents="500" {}>
        <button data-atid="btnStorno" onclick="window.cancelled=true">Storno</button>
        <span data-atid="stornoCountdown">00:12</span></div>'''
        active = row.format('data-storno-activated="true"')
        for attr in ('', 'data-storno-activated="false"'):
            self.page.set_content(header + row.format(attr) + active.replace('TS-12345', 'TS-67890'))
            failed = self.adapter.cancel_leg_online('TS-12345')
            self.assertTrue(failed.session_health.healthy)
            self.assertEqual(failed.status, StornoStatus.STORNO_FAILED)
            self.assertEqual(failed.reason, 'storno_button_not_found')
        self.page.set_content(header + active)
        req = CancelTicketRequest('exec', 'intent', 'cmd', 'TipsportSK', 'TS-12345', 500, 100, 145,
                                  ticket_storno_deadline_at=157)
        for halt in (self.adapter.cancel_leg_online('TS-12345', accepted_at=100, now_ts=145),
                     self.adapter.cancel_leg_online(req)):
            self.assertEqual(halt.status, StornoStatus.DRY_RUN_HALT, halt)
            self.assertIsNotNone(halt.storno_xy)
            self.assertFalse(halt.verified)
        self.assertEqual(self.adapter.cancel_leg_online(req, now_ts=158).reason, 'storno_window_expired')
        self.assertEqual(self.adapter.cancel_leg_online(req, event_start_at=140).reason, 'event_already_started')
        self.assertEqual(self.adapter.cancel_leg_online(req, now_ts=99).reason, 'invalid_timestamps')
        self.page.set_content(header + active.replace('00:12', '00:00'))
        self.assertEqual(self.adapter.cancel_leg_online('TS-12345').reason, 'storno_window_expired')
        self.assertFalse(self.page.evaluate('!!window.cancelled'))
        with self.assertRaises(PilotLockError):
            self.adapter.cancel_leg_online('TS-12345', dry_run=False)


class TipsportDryRunBlurPayoutTests(OfflineCase):
    def test_delayed_payout_requires_unchanged_pick(self):
        self.docs[URL] = SPORT_HTML.replace(
            '<span data-atid="txtPossibleWin">10.50 EUR</span>',
            '<span id="win">Možná výhra 10,05 €</span>').replace(
                '<input ', '<input onblur="window.recalculating=true" ')
        for swap in ('', 'r.dataset.atid = "oppRow||788||456||2.10||123"',
                     'r.innerHTML = r.innerHTML.replace("2.10", "1.89")'):
            with self.subTest(swap=swap):
                def advance(_ms):
                    self.assertTrue(self.page.evaluate('window.recalculating'))
                    self.page.locator('[data-atid^=oppRow]').evaluate(
                        'r => {document.querySelector("#win").textContent="Možná výhra 10,50 €";' + swap + '}')

                with patch.object(self.driver, 'wait_ms', advance):
                    leg = self.adapter(URL).prepare_leg(URL, **ARGS)
                self.assertEqual(leg.ready, not swap, leg.reason)
                if not swap:
                    self.assertEqual(leg.potential_payout_cents, 1050)
                    self.assertEqual(self.page.locator('input').input_value(), '5')
                self.assertEqual(self.page.evaluate('[picks, submits]'), [1, 0])
