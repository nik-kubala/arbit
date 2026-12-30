"""Offline Classic: two tabs, revoked keys and actual loss of a committed response."""
import unittest
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
try:
    from tools.test_bettracker_ui import Server, chromium_exe
except ImportError:
    from test_bettracker_ui import Server, chromium_exe


class OperatorSafety(unittest.TestCase):
    def setUp(self):
        self.server = self.enterContext(Server())
        self.base = self.server.base
        pw = self.enterContext(sync_playwright())
        browser = pw.chromium.launch(executable_path=chromium_exe(pw), args=[
            '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1'])
        self.addCleanup(browser.close)
        self.context = browser.new_context(service_workers='block')
        self.external = []
        self.posts = []
        self.context.route('**/*', self.guard)

    def guard(self, route):
        req = route.request
        if not req.url.startswith(self.base + '/') or self.server.key in req.url:
            self.external.append(req.resource_type)
            route.abort()
        else:
            if req.method == 'POST' and req.url.endswith('/v2/command'):
                self.posts.append(req.post_data_json['action'])
            route.continue_()

    def tearDown(self):
        self.assertEqual(self.external, [])

    def unlock(self, card=False):
        p = self.context.new_page()
        p.set_default_timeout(12000)
        if card:
            p.goto(self.base + '/#/arb')
            p.locator('a[href^="/operator/bettracker/#bt="]').first.click()
        else:
            p.goto(self.base + '/operator/bettracker/')
        p.locator('#key-input').fill(self.server.key)
        p.locator('#unlock-form button').click()
        expect(p.locator('#appshell')).to_be_visible()
        self.assertNotIn('#bt=', p.url)
        self.assertEqual(p.evaluate('() => [localStorage.length,sessionStorage.length]'), [0, 0])
        return p

    @staticmethod
    def confirm(p, action):
        p.locator(f'[data-action="{action}"]').first.click()
        p.locator('#confirm-check').check()
        p.locator('#confirm-ok').click()

    def test_two_tabs_keep_edits_until_comparison(self):
        a = self.unlock(card=True)
        self.confirm(a, 'intake-evaluate')
        a.locator('#q-budget').fill('100')
        b = self.unlock()
        b.locator('[data-view="operations"]').click()
        b.locator('[data-open-op]').first.click()
        budget = b.locator('#q-budget')
        budget.fill('81,25')
        b.locator('#op-next').click()  # input blur must not discard an edited stake
        self.confirm(a, 'quote')
        expect(a.locator('[name="plan-rev"]').first).to_be_visible()
        compare = b.locator('[data-action="op-compare-refresh"]')
        expect(compare).to_be_visible(timeout=12000)
        expect(budget).to_have_value('81,25')
        compare.click()
        expect(b.locator('[name="plan-rev"]').first).to_be_visible()
        expect(budget).to_have_value('81,25')
        # Unedited defaults (including any future proof IDs) belong to the new revision.
        self.assertEqual(b.locator('#view [data-edited]').evaluate_all('(xs) => xs.map(x => x.id)'), ['q-budget'])
        self.assertEqual(self.posts, ['select', 'quote'])

    def test_bratislava_clock_needs_offset_only_in_repeated_hour(self):
        p = self.unlock()
        p.locator('[data-view="accounts"]').click()
        form = p.locator('form[data-form="cash"]').first
        amount = form.locator('input[id^="cash-amount-"]')
        def reopen():
            amount.wait_for(state='attached')
            form.evaluate("f => {for(let e=f.parentElement;e;e=e.parentElement) if(e.tagName==='DETAILS')e.open=true}")
            amount.fill('1')
            form.locator('select[name="kind"]').select_option('deposit')
        reopen()
        form.locator('[id$="-ref"]').fill('dst-test')
        when = form.locator('input[id^="cash-at-"]')
        for date in ('2026-03-29T02:30', '2026-10-25T02:30'):
            when.fill(date)
            form.locator('[type="submit"]').click()
            expect(p.locator('#confirm-ok')).not_to_be_visible()
        when_id = when.get_attribute('id')
        for offset, expected in [('120', 1792888200000000), ('60', 1792891800000000)]:
            p.locator(f'#{when_id}-offset').select_option(offset)
            with p.expect_response('**/v2/command') as response:
                form.locator('[type="submit"]').click()
                p.locator('#confirm-check').check()
                p.locator('#confirm-ok').click()
            self.assertEqual(response.value.status, 200, response.value.text())
            self.assertEqual(response.value.request.post_data_json['data']['effective_us'], expected)
            if offset == '120':
                expect(amount).to_have_value('')
                reopen()
                form.locator('[id$="-ref"]').fill('dst-test-2')
                when.fill('2026-10-25T02:30')
        self.assertEqual(self.posts, ['cash', 'cash'])

    def test_lost_quote_reads_commit_never_reissues(self):
        page = self.unlock(card=True)
        self.confirm(page, 'intake-evaluate')
        page.locator('#q-budget').fill('100')
        replies = []

        def lose(route):
            req = route.request.post_data_json
            self.posts.append(req['action'])
            result = route.fetch(max_redirects=0)
            replies.append((result.status, result.json()['request_id'] == req['request_id']))
            route.abort()

        page.route(self.base + '/api/bettracker/v2/command', lose, times=1)
        with page.expect_response('**/v2/command?request_id=*') as saved:
            self.confirm(page, 'quote')
        self.assertEqual(replies, [(200, True)])
        self.assertEqual(saved.value.status, 200)
        expect(page.locator('[name="plan-rev"]').first).to_be_visible()
        expect(page.locator('[data-form="prepare"]')).to_have_count(0)
        self.assertEqual(self.posts, ['select', 'quote'])

    def test_guest_requires_positive_current_response_in_original_tab(self):
        page = self.unlock(card=True)
        self.confirm(page, 'intake-evaluate')
        page.locator('#q-budget').fill('100')
        self.confirm(page, 'quote')
        page.locator('[name="plan-rev"]').first.check()
        self.confirm(page, 'reserve')
        self.confirm(page, 'prepare')
        prepared = page.locator('[data-action="prepared"]:visible')
        expect(prepared).to_be_disabled()
        calls = []

        def deny(route):
            req = route.request
            if req.method == 'POST':
                calls.append(req.post_data_json)
                self.assertNotIn('authorization', req.headers)
            route.fulfill(status=204 if req.method == 'OPTIONS' else 403,
                          headers={'Access-Control-Allow-Origin': self.base,
                                   'Access-Control-Allow-Methods': 'POST, OPTIONS',
                                   'Access-Control-Allow-Headers': 'Content-Type',
                                   'Access-Control-Allow-Private-Network': 'true'})

        page.route('http://127.0.0.1:18791/prefill', deny)
        page.locator('[data-action="helper-open"]:enabled').click()
        expect(page.locator('#banner')).to_contain_text('403')
        expect(prepared).to_be_disabled()
        expect(page.locator('[data-action="helper-open"]:enabled')).to_have_count(0)
        other = self.unlock()
        other.locator('[data-view="operations"]').click()
        other.locator('[data-open-op]').first.click()
        expect(other.locator('[data-action="prepared"]:visible')).to_be_disabled()
        self.assertEqual(len(calls), 1)
        self.assertEqual(set(calls[0]), {'key', 'episode', 'legs', 'index', 'until'})
        self.assertEqual(self.posts, ['select', 'quote', 'reserve', 'prepare'])

    def test_external_ticket_remains_settleable_without_a_scanner_plan(self):
        page = self.unlock()
        page.locator('[data-view="tickets"]').click()
        page.locator('[data-action="open-external-tickets"]').click()
        book = page.locator('#ext-account option:checked').inner_text().split(' · ')[0]
        page.locator('#ext-book').select_option(book)
        for field, value in {'sport': 'tennis', 'market': 'winner', 'home': 'A', 'away': 'B',
                             'outcome': 'home', 'desc': 'A', 'extid': 'LOCAL-47',
                             'minor': '47,60', 'odds': '2,20', 'ev-ref': 'LOCAL-47'}.items():
            page.locator('#ext-' + field).fill(value)
        with page.expect_response('**/v2/command') as response:
            self.confirm(page, 'record-external')
        self.assertEqual(response.value.status, 200, response.value.text())
        page.locator('a[data-open-op]').first.click()
        expect(page.locator('[data-ticket-card]')).to_contain_text('LOCAL-47')
        page.locator('details > summary', has_text='Výsledok udalosti').click()
        expect(page.locator('[data-action="decision"]')).to_be_enabled()
        expect(page.locator('[data-action="intent"]')).to_have_count(0)
        self.assertEqual(self.posts, ['record_external'])

    def test_partial_risk_uses_the_receipt_even_without_continuation(self):
        import tempfile
        from surebet.inspector.tests_bettracker_flow import Flow

        with tempfile.TemporaryDirectory() as tmp:
            flow = Flow(tmp)
            try:
                flow.ready()
                flow.accept(0, 4760, '2.2')
                partial = flow.detail()
                flow.refresh(12, prices={0: 2.14})
                flow.act('continuation')
                fresh = flow.detail()
            finally:
                flow.co.close()
        p = self.unlock()
        # Replay the two real SQLite snapshots in the card; no server clock override.
        show = '(o) => { S.view="operation"; S.op=o; S.opId=o.id; renderOperationDetail(); }'
        p.evaluate(show, partial)
        p.locator('summary', has_text='Simulovať').click(timeout=2500)
        expect(p.locator('#sim-odds-acc-0')).to_have_count(0)
        p.locator('#sim-odds-rem-0').fill('1,90')
        p.locator('#sim-stake-rem-0').fill('55,12')
        p.locator('#sim-cashout').fill('43')
        run = p.locator('[data-action="sim-run"]')
        run.click()
        out = p.locator('#sim-out')
        for number in ['102,72', 'neprípustné', '2,00', '-4,60', '-47,60', '57,12']:
            expect(out).to_contain_text(number)
        p.locator('#sim-stake-rem-0').fill('52,40')
        run.click()
        expect(out).to_contain_text('-0,44')
        p.evaluate(show, fresh)
        p.locator('[data-action="intent"]').click()
        for number in ['4,76', '-47,60', '57,12', '52,36']:
            expect(p.locator('#confirm-body')).to_contain_text(number)
        self.assertEqual(self.posts, [])

    def test_key_rotation_and_pagehide_clear_financial_data(self):
        a, b = self.unlock(), self.unlock()
        a.evaluate('window.dispatchEvent(new PageTransitionEvent("pagehide", {persisted:true}))')
        expect(a.locator('#lockscreen')).to_be_visible()
        Path(self.server.key_path).write_text('0' * 64 + '\n')
        b.locator('[data-view="accounts"]').click()
        for page in (a, b):
            expect(page.locator('#appshell')).to_be_hidden()
            expect(page.locator('#view')).to_be_empty()
            expect(page.locator('#key-input')).to_have_value('')
        self.assertEqual(self.posts, [])

    def _hud_fragment(self, *, since=1700000000.0, index=1):
        import json as _json, urllib.parse as _url
        start = (since + 3600) if since else 1700003600.0
        legs = [
            ["Tipos", "prematch", "11", "12", "13", "home", 2.2, "A - B", "Zápas", "1", start, "Liga"],
            ["Synottip", "prematch", "21", "22", "23", "away", 2.0, "A – B", "Zápas", "2", start, "Liga"],
        ]
        payload = {"key": "k-test", "inspector_since": since, "legs": legs, "index": index}
        return "/operator/bettracker/#bt=" + _url.quote(_json.dumps(payload), safe="")

    def test_preview_has_no_account_or_submission_path(self):
        page = self.context.new_page()
        page.goto(self.base + '/operator/bettracker/#hud-demo')
        self.assertEqual(page.locator('#key-input').count(), 0)
        self.assertEqual(page.locator('#ext-book').input_value(), 'tipos')
        self.assertEqual(page.locator('#form-external :enabled').count(), 0)
        self.assertEqual(self.posts, [])

    def test_hud_handoff_opens_only_explicit_manual_form_with_selected_leg(self):
        page = self.context.new_page()
        page.set_default_timeout(12000)
        page.goto(self.base + self._hud_fragment())
        page.locator('#key-input').fill(self.server.key)
        page.locator('#unlock-form button').click()
        expect(page.locator('#appshell')).to_be_visible()
        self.assertNotIn('#bt=', page.url)
        expect(page.locator('[aria-current="true"]', has_text='Synottip')).to_be_visible()
        expect(page.locator('[data-action="hud-open-external"]')).to_be_enabled()
        self.assertEqual(self.posts, [])
        page.locator('[data-action="hud-open-external"]').click()
        expect(page.locator('#form-external')).to_be_visible()
        self.assertEqual(page.locator('#ext-book').input_value(), 'synottip')
        self.assertEqual(page.locator('#ext-fid').input_value(), '21')
        self.assertEqual(page.locator('#ext-mid').input_value(), '22')
        self.assertEqual(page.locator('#ext-sid').input_value(), '23')
        # HUD neposiela kanonické poradie účastníkov ani pri jednoduchom názve.
        self.assertEqual(page.locator('#ext-outcome').input_value(), '')
        self.assertEqual(page.locator('#ext-evname').input_value(), 'A – B')
        self.assertEqual(page.locator('#ext-sname').input_value(), '2')
        self.assertEqual(page.locator('#ext-home').input_value(), '')
        self.assertEqual(page.locator('#ext-away').input_value(), '')
        self.assertEqual(page.locator('#ext-comp').input_value(), 'Liga')
        self.assertEqual(page.locator('#ext-minor').input_value(), '')
        self.assertEqual(page.locator('#ext-odds').input_value(), '')
        self.assertEqual(page.locator('#ext-mode').input_value(), 'standalone')
        self.assertEqual(self.posts, [])

    def test_hud_handoff_stale_is_readonly_context_without_evaluate(self):
        page = self.context.new_page()
        page.set_default_timeout(12000)
        page.goto(self.base + self._hud_fragment(since=None))
        page.locator('#key-input').fill(self.server.key)
        page.locator('#unlock-form button').click()
        expect(page.locator('#appshell')).to_be_visible()
        expect(page.locator('[aria-labelledby=hud-h] [role=alert]')).to_be_visible()
        expect(page.locator('[data-action="hud-open-external"]')).to_be_disabled()
        expect(page.locator('[data-action="intake-evaluate"]')).to_be_disabled()
        self.assertEqual(self.posts, [])


if __name__ == '__main__':
    unittest.main()
