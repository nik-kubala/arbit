"""Chromium walkthrough §15.9: Classic -> BetTracker, all manual steps.

Launches `python -B -m surebet.inspector.tests_bettracker_v2 --serve <key_path>`
in a temp dir (PYTHONPATH=root). Readiness contract (Boundary): first stdout
line is the bare port, the ephemeral 64-hex owner key is written to the
sibling `<key_path>.key` (0600), the hash alone to `<key_path>`. The key is
typed only into the unlock password field and never logged, put in argv,
URL, storage or screenshots.

Network: every request is route-intercepted. Only loopback to the test
server and the trapped helper origin http://127.0.0.1:18791/prefill are
fulfilled (helper is answered from a stub, never forwarded); everything
else is aborted. No external egress, no real helper, no provider traffic.

Screenshots: optional argv dir (outside the repo), one PNG per viewport
step. Run: python -B tools/test_bettracker_ui.py [screenshot_dir]
"""
import select
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HELPER = 'http://127.0.0.1:18791/prefill'
VIEWPORTS = ({'width': 1440, 'height': 900}, {'width': 390, 'height': 844})
KEY_RE = re.compile(r'^[0-9a-f]{64}$')


class Server:
    def __init__(self):
        self.dir = tempfile.TemporaryDirectory(prefix='bt-ui-')
        self.key_path = Path(self.dir.name) / 'owner.hash'
        repo_root = str(Path(__file__).resolve().parents[1])
        prev_pp = os.environ.get('PYTHONPATH', '')
        py_path = repo_root + (os.pathsep + prev_pp if prev_pp else '')
        self.proc = subprocess.Popen(
            [sys.executable, '-B', '-m', 'surebet.inspector.tests_bettracker_v2', '--serve', str(self.key_path)],
            cwd=self.dir.name, env=dict(os.environ, TMPDIR=self.dir.name, PYTHONPATH=py_path),
            stdout=subprocess.PIPE, text=True)
        try:
            if not select.select([self.proc.stdout], [], [], 30)[0]:
                raise AssertionError('No local server port')
            self.port = int(self.proc.stdout.readline())
            self.key = Path(str(self.key_path) + '.key').read_text().strip()
            if not KEY_RE.fullmatch(self.key):
                raise AssertionError('Invalid synthetic key')
            self.base = f'http://127.0.0.1:{self.port}'
        except Exception:
            self.stop()
            raise

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()
        self.dir.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.stop()


def chromium_exe(pw):
    for c in (os.environ.get('CHROME_FOR_TESTING'), pw.chromium.executable_path,
              '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
              shutil.which('google-chrome'), shutil.which('chromium')):
        if c and Path(c).is_file():
            return c
    raise RuntimeError('No Chromium found: install Playwright Chromium or set CHROME_FOR_TESTING')


class BetTrackerUiTest(unittest.TestCase):
    shots = os.environ.get('BT_UI_SHOTS') or (sys.argv[1] if __name__ == '__main__' and len(sys.argv) > 1 and not sys.argv[1].startswith('-') else '')

    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        try:
            cls._browser = cls._pw.chromium.launch(
                executable_path=chromium_exe(cls._pw), headless=True,
                args=['--no-first-run', '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
        except Exception:
            cls._pw.stop(); raise

    @classmethod
    def tearDownClass(cls):
        cls._browser.close(); cls._pw.stop()

    def walk(self, ctx, srv, tag):
        helper, external, commands, errors = [], [], [], []
        page = ctx.new_page()
        page.set_default_timeout(7000)
        page.on('pageerror', lambda e: errors.append(str(e)[:160]))
        page.on('response', lambda r: errors.append((r.status, r.url.split('?')[0].split('/')[-1]))
                if r.status >= 400 and '/api/bettracker/' in r.url else None)

        def route(r):
            req = r.request
            if req.url == HELPER:
                self.assertNotIn('authorization', req.headers)
                preflight = req.method == 'OPTIONS'
                if not preflight:
                    self.assertEqual(req.method, 'POST')
                    helper.append(req.post_data_json)
                r.fulfill(status=204 if preflight else 200,
                          headers={'Access-Control-Allow-Origin': srv.base,
                                   'Access-Control-Allow-Methods': 'POST, OPTIONS',
                                   'Access-Control-Allow-Headers': 'Content-Type',
                                   'Access-Control-Allow-Private-Network': 'true'},
                          content_type='application/json', body='' if preflight else '{"added":true}')
            elif req.url.startswith(srv.base + '/') and srv.key not in req.url:
                r.continue_()
            else:
                external.append(req.resource_type)
                r.abort()
        ctx.route('**/*', route)
        loc = page.locator

        def shot(name):
            if self.shots:
                page.screenshot(path=str(Path(self.shots) / f'{tag}-{name}.png'), full_page=True)

        def send(action, button=None, *, consent=()):
            if button is None:
                button = loc(f'[data-action="{action}"]:enabled:visible')
            button.click()
            expect(loc('#confirm-overlay'), f'{action}: {errors}').to_be_visible(timeout=3000)
            for fact in consent:
                expect(loc('#confirm-body')).to_contain_text(fact)
            loc('#confirm-check').check()
            with page.expect_response(lambda r: r.request.method == 'POST' and r.url.endswith('/v2/command')) as post:
                loc('#confirm-ok').click()
            response = post.value
            request = response.request.post_data_json
            self.assertEqual(request['action'], action)
            commands.append(action)
            self.assertEqual(response.status, 200, (action, response.json().get('error'), response.json().get('reasons')))
            self.assertFalse(response.json()['duplicate'])
            return response.json()['detail']

        def unlock():
            loc('#key-input').fill(srv.key)
            loc('#unlock-form button').click()
            expect(loc('#appshell')).to_be_visible()
            expect(loc('#key-input')).to_have_value('')
            self.assertNotIn('#bt=', page.url)

        def audit(ticket):
            loc('[data-view="audit"]').click()
            loc('#a-ticket').fill(ticket)
            with page.expect_response('**/v2/audit?*') as response:
                loc('#audit-filters button').click()
            expect(loc('[data-action="audit-correct"]').first).to_be_visible()
            return response.value.json()['items']

        def open_op():
            loc('[data-view="operations"]').click()
            loc('[data-open-op]').first.click()
            expect(loc('#op-next')).to_contain_text(op)

        def totals():
            with page.expect_response('**/v2/report?*') as resp:
                loc('[data-view="report"]').click()
            expect(loc('#report-filters')).to_be_visible()
            return resp.value.json()['totals_by_currency'][0]

        page.goto(srv.base + '/#/arb')
        loc('a[href^="/operator/bettracker/#bt="]').first.click()
        unlock()
        op = send('select', loc('[data-action="intake-evaluate"]'))['op']
        loc('#q-budget').fill('100')
        for i in range(2):
            self.assertTrue(loc(f'#q-acct-{i}').input_value())
        send('quote')
        loc('input[name="plan-rev"]').first.check()
        expect(loc('#view')).to_contain_text('30 dní')
        shot('plans')
        send('reserve', consent=('47,60', '52,36'))
        for index, odds in enumerate(('2,20', '2,00')):
            prep = send('prepare')
            ticket = prep['ticket']
            card = loc(f'[data-ticket-card="{ticket}"]')
            card.locator('[data-action="helper-open"]:enabled').click()
            expect(card.locator('[data-action="prepared"]')).to_be_enabled()
            self.assertEqual(len(helper), index+1)
            self.assertEqual(helper[-1], prep['prefill'])
            self.assertEqual(helper[-1]['index'], index)
            loc('#prep-odds-' + ticket).fill(odds)
            loc('#prep-checked-' + ticket).check()
            send('prepared')
        expect(loc('#form-ready [data-action="ready"]')).to_be_enabled()
        loc('#form-ready').locator('xpath=../summary').click()
        for cb in loc('#form-ready input[type=checkbox]').all():
            cb.check()
        send('ready')
        expect(loc('[data-form="intent"]')).to_have_count(1)
        first = send('intent')['ticket']
        expect(loc('#banner')).to_contain_text('Intent je zapísaný')
        send('submitted')
        expect(loc('[data-form="submitted"]')).to_have_count(0)
        expect(loc('#banner')).not_to_contain_text('Intent je zapísaný', timeout=1000)
        loc('#acc-ext-' + first).fill('SYNTH-EXT-1')
        loc('#acc-minor-' + first).fill('47,60')
        loc('#acc-odds-' + first).fill('2,20')
        loc('#acc-ev-' + first + '-ref').fill('SYNTH-EXT-1')
        send('accept')
        expect(loc('section[aria-labelledby=op-next]')).to_contain_text('partially_submitted')
        expect(loc('section[aria-labelledby=op-next]')).to_contain_text('-47,60')
        shot('partial')
        # Synthetic tick <= 3 s, Scanner observation 2 s behind the clock.
        time.sleep(6)
        send('continuation')
        # Hide across the revalidation reply: render the new state, never a delayed go-ahead.
        page.evaluate("Object.defineProperty(document, 'hidden', {configurable:true, value:true})")
        second = send('intent', consent=('4,76', '-47,60', '57,12'))['ticket']
        self.assertNotEqual(second, first)
        expect(loc('#sub-at-' + second)).to_be_visible(timeout=5000)
        page.evaluate("delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))")
        expect(loc('#banner')).not_to_contain_text('Intent je zapísaný')
        send('submitted')
        expect(loc('[data-form="submitted"]')).to_have_count(0)
        loc('#unk-reason-' + second).fill('Strata odpovede')
        loc('#unk-ev-' + second + '-ref').fill('SYNTH-UNKNOWN-2')
        send('unknown')
        expect(loc('section[aria-labelledby=op-next]')).to_contain_text('submission_unknown')
        page.reload()
        unlock()
        open_op()
        expect(loc('section[aria-labelledby=op-next]')).to_contain_text('submission_unknown')
        expect(loc('[data-form="intent"]')).to_have_count(0)
        shot('recovery')
        card = loc(f'[data-ticket-card="{first}"]')
        outcome = card.locator('summary', has_text='Výsledok udalosti')
        outcome.click()
        loc('#dec-result-' + first).select_option('refunded')
        loc('#dec-cost-' + first).fill('18')
        loc('#dec-ev-' + first + '-ref').fill('SYNTH-DEC-1')
        decision = send('decision', card.locator('[data-action="decision"]'))['seq']
        expect(loc('#cred-seq-' + first)).to_have_value(str(decision))
        outcome.click()
        loc('#cred-cost-' + first).fill('18')
        loc('#cred-gross-' + first).fill('18')
        loc('#cred-ev-' + first + '-ref').fill('SYNTH-CRED-1')
        fee, posted = loc('#cred-fee-' + first), len(commands)
        fee.fill('1,2,3')
        card.locator('[data-action="credit"]').click()
        expect(fee).to_have_attribute('aria-invalid', 'true')
        expect(fee).to_be_focused()
        expect(loc('#confirm-overlay')).to_be_hidden()
        self.assertEqual(len(commands), posted)
        fee.fill('')
        send('credit', card.locator('[data-action="credit"]'))
        expect(card).to_contain_text('29,60')
        stats = totals()
        self.assertEqual([stats[k] for k in ('gross_turnover','net_turnover','settled_cost','pnl')], [4760,2960,1800,0])
        for amount in ('47,60','29,60','18,00'):
            expect(loc('#view')).to_contain_text(amount)
        shot('report')
        before = audit(first)
        credit, = [e for e in before if e['kind'] == 'credit']
        self.assertEqual(credit['data']['fee_minor'], 0)
        open_op()
        form = card.locator('[data-form="correct"]')
        form.locator('xpath=../summary').click()
        form.locator('select[id^="corr-kind-"]').select_option('credit')
        for name, value in {'seq': str(credit['seq']), 'reason': 'Oprava poplatku', 'minor': '18',
                            'gross': '18', 'fee': '1', 'decseq': str(decision)}.items():
            form.locator(f'input[id^="corr-{name}-"]').fill(value)
        form.locator('input[id$="-ref"]').fill('SYNTH-CRED-1')
        send('correct', form.locator('[data-action="correct"]'), consent=('fee_minor',))
        expect(card).to_contain_text('-1,00')
        after = audit(first)
        self.assertIn(credit, after)
        self.assertTrue(any(e['kind'] == 'correct' for e in after))
        self.assertEqual(sum(m['pnl'] for e in after for m in e['entries']), -100)
        self.assertEqual(totals()['pnl'], -100)
        expect(loc('#view')).to_contain_text('-1,00')
        loc('details').filter(has_text='Kontá v tomto období').first.locator('summary').click()
        for basis, amount in [('accepted', '47,60'), ('credited', '-1,00')]:
            button = loc(f'[data-action="report-drill"][data-basis="{basis}"]').filter(has_text=amount).first
            with page.expect_response('**/v2/tickets?*') as response:
                button.click()
            part, = response.value.json()['items']
            self.assertEqual(part['id'], first)
            self.assertEqual(part['period_pnl_minor'], -100)
            expect(loc('[data-drill-slot]').first).to_contain_text(amount)
        self.assertEqual(commands.count('intent'), 2)
        self.assertEqual(commands.count('submitted'), 2)
        self.assertEqual(len(helper), 2)
        self.assertEqual((external, errors), ([], []))
        print(tag, commands, 'helper:', len(helper), 'external:', len(external), 'P/L:', -100)

    def test_desktop_and_mobile_walkthrough(self):
        for viewport in VIEWPORTS:
            tag = f"{viewport['width']}x{viewport['height']}"
            with self.subTest(viewport=tag), Server() as server:
                with self._browser.new_context(viewport=viewport, service_workers='block',
                                               timezone_id='America/New_York') as ctx:
                    self.walk(ctx, server, tag)


if __name__ == '__main__':
    unittest.main(argv=[sys.argv[0]], verbosity=2)
