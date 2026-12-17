"""Offline Chromium only: every navigation intercepted, no external traffic."""
from pathlib import Path
from .synottip import SynottipAdapter
from .base import PilotLockError

URL = 'https://sport.synottip.sk/zapas/3987048cxx89'
HTML = '''<!doctype html><meta charset=utf-8>
<header data-logged-in=true><span class=balance>100,00 €</span></header>
<button type=button data-event-id=3987048 data-market-id=487660953 data-selection-id=1070361244
 data-event="A - B" data-market="Výsledok" data-selection="Domáci"
 onclick="picked++;empty.remove();row.hidden=false">2.10</button>
<div class=ticket-main-wrapper><span id=empty data-test-role=tips__empty>Váš tiket neobsahuje žiadne tipy.</span>
<div hidden id=row data-test-role=tips__item data-selection-id=1070361244 data-market-id=487660953 data-event-id=3987048>
<div class=event-name>A - B</div><div class=game-name>Výsledok: Domáci</div><div class=tip-rate>2.10</div></div>
<input data-test-role=summary__total-stake oninput="win.textContent=(this.value*2.1).toFixed(2)+' €'">
<div id=win data-test-role=summary__possible-win></div><button data-test-role=summary__submit onclick="sent++">Podať</button></div>
<script>let picked=0,sent=0</script>'''


class Audit:
    def __init__(self):
        self.steps = []

    def record_step(self, **kw):
        self.steps.append(kw)
        return len(self.steps)


def run():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        chrome = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
        browser = pw.chromium.launch(executable_path=chrome if Path(chrome).exists() else None)
        ctx = browser.new_context(offline=True, service_workers='block')
        html = HTML
        ctx.route('**/*', lambda r: r.fulfill(content_type='text/html', body=html) if r.request.url == URL else r.abort())
        page = ctx.new_page()
        audit = Audit()
        adapter = SynottipAdapter(page, audit=audit, poll_interval_s=.01, action_timeout_s=.5)

        def prepare(stake=5):
            return adapter.prepare_leg(URL, 'Výsledok', 'Domáci', stake, '2.00', expected_odds='2.10',
                                       market_id='487660953', selection_id='1070361244', event_name='A - B')

        ready = prepare()
        assert ready.ready, (ready.status, ready.reason)
        assert page.locator('input').input_value() == '5'
        assert adapter.submit_leg(ready).status == 'DRY_RUN_HALT'
        assert page.evaluate('[picked,sent]') == [1, 0] and audit.steps
        try:
            adapter.submit_leg(ready, dry_run=False)
        except PilotLockError:
            pass
        else:
            raise AssertionError('live submission allowed')
        for dry in (True, False):
            result = adapter.cancel_leg_online('T12345', dry_run=dry)
            assert result.reason == 'no_online_storno' and not result.verified
            assert audit.steps[-1]['outcome'] == result.reason
        assert not prepare(1.5).ready
        for html in (HTML.replace('logged-in=true', 'logged-in=false'), HTML.replace('A - B', 'B - A'),
                     HTML.replace('2.10', '2.20'), HTML.replace('487660953', '487660954'),
                     HTML + '<dialog open><button onclick="sent++">Súhlasím</button></dialog>'):
            assert not prepare().ready and page.evaluate('[picked,sent]') == [0, 0]
        html = HTML + '<div data-test-role=ticket-receipt data-ticket-id=T12345 data-ticket-status=accepted data-stake-cents=500 data-odds=2.10>Prijatý T12345</div>'
        page.goto(URL)
        assert adapter._inspect_receipt_modal()['ticket_id'] == 'T12345'
        html = html.replace('Prijatý T12345', 'Prijatý T123456')
        page.goto(URL)
        assert adapter._inspect_receipt_modal() is None
        browser.close()
        print('Synottip offline Chromium OK; audit steps:', len(audit.steps))


if __name__ == '__main__':
    run()
